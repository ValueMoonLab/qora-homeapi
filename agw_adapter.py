import hmac
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen

import envfile

envfile.load_env()

HOST = os.environ.get("HOMEAPI_ADAPTER_BIND", "127.0.0.1")
PORT = int(os.environ.get("HOMEAPI_ADAPTER_PORT", "4003"))
ADMIN = os.environ.get("HOMEAPI_AGW_ADMIN", "http://127.0.0.1:15001").rstrip("/")
UPSTREAM_MODELS = os.environ.get("HOMEAPI_LLAMA_URL", "http://127.0.0.1:8092").rstrip("/") + "/v1/models"
MASTER_FILE = envfile.path_from_env("HOMEAPI_MASTER_KEY_FILE", Path.home() / ".homeapi" / "master_key.txt")
LLAMA_KEY_FILE = envfile.path_from_env("HOMEAPI_LLAMA_KEY_FILE", Path.home() / ".homeapi" / "llama_key.txt")
BASE = Path(__file__).parent
HOME_MODELS = tuple(item.strip() for item in os.environ.get(
    "HOMEAPI_MODELS", "example-chat,example-reasoner").split(",") if item.strip())
LOCK = threading.RLock()
USAGE_CACHE = {"at": 0.0, "data": None}
SECRET_PATTERN = re.compile(r"sk-[A-Za-z0-9_-]{20,}")
# T1 配额：全部为面板侧记账（走 /api/keys、/api/usage 的缓存聚合），
# 推理转发热路径（dispatch 之外的 /v1 通路）不做任何同步计算。
QUOTA_PERIODS = ("daily", "monthly", "total")
DEFAULT_PRIORITY = 5
SETTINGS_DEFAULTS = {"auto_disable_over_quota": False}


class APIError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def load_json(name, default):
    try:
        return json.loads((BASE / name).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def save_json(name, value):
    path = BASE / name
    tmp = BASE / (name + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


DATA_DEFAULTS = {
    "key_meta.json": {},
    "people.json": [],
    "labels.json": [{"id": 1, "name": "device", "color": "blue"},
                    {"id": 2, "name": "app", "color": "violet"},
                    {"id": 3, "name": "shared", "color": "gray"}],
    "issued_keys.json": {},
    "settings.json": dict(SETTINGS_DEFAULTS),
}


def ensure_data_files():
    for name, default in DATA_DEFAULTS.items():
        if not (BASE / name).exists():
            save_json(name, default)


def request_json(method, url, payload=None, headers=None, timeout=30):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    all_headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
    if data is not None:
        all_headers["Content-Type"] = "application/json"
    all_headers.update(headers or {})
    request = Request(url, data=data, headers=all_headers, method=method)
    try:
        response = urlopen(request, timeout=timeout)
    except HTTPError as error:
        response = error
    except (URLError, TimeoutError, OSError) as error:
        raise APIError(502, "暂时无法连接模型服务，请稍后重试。") from error
    with response:
        raw = response.read()
        try:
            body = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            body = {"error": raw.decode("utf-8", errors="replace")[:1000]}
    if response.status >= 400:
        message = body.get("error") or body.get("message") or "模型服务请求失败。"
        raise APIError(response.status, str(message))
    return body


def admin(method, path, payload=None):
    return request_json(method, ADMIN + path, payload, timeout=30)


def resources(kind):
    body = admin("GET", "/api/config/resources/" + kind)
    items = body.get("resources", []) if isinstance(body, dict) else body
    return items if isinstance(items, list) else []


def resource_name(resource):
    value = resource.get("value") or {}
    return (value.get("metadata") or {}).get("name") or resource.get("name") or ""


def key_resources():
    return [item for item in resources("llm.apiKey") if resource_name(item)]


def public_id(name, resource):
    meta = load_json("key_meta.json", {}).get(name, {})
    return meta.get("legacy_id") or (resource or {}).get("id")


def find_resource(identifier):
    identifier = str(identifier)
    for resource in key_resources():
        name = resource_name(resource)
        if resource.get("id") == identifier or str(public_id(name, resource)) == identifier:
            return resource
    return None


def people():
    return load_json("people.json", [])


def labels():
    return load_json("labels.json", [])


def person_by_id(identifier):
    return next((item for item in people() if item["id"] == identifier), None)


def person_id(name):
    return next((item["id"] for item in people() if item["name"] == name), None)


def label_by_id(identifier):
    return next((item for item in labels() if item["id"] == identifier), None)


def label_by_name(name):
    return next((item for item in labels() if item["name"] == name), None)


def infer_meta(name, payload):
    meta = load_json("key_meta.json", {})
    if name in meta:
        return meta[name]
    label_ids = payload.get("label_ids") or payload.get("labels") or []
    if label_ids and isinstance(label_ids[0], dict):
        label_ids = [item.get("id") for item in label_ids]
    label_names = [label_by_id(item).get("name") for item in label_ids if label_by_id(item)]
    layer = next((item for item in ("app", "shared", "device") if item in label_names), None)
    if not layer:
        layer = "app" if payload.get("person_id") else "device"
    person = person_by_id(payload.get("person_id"))
    parts = name.split("-")
    device = payload.get("device")
    app = payload.get("app")
    if device is None and len(parts) > 5 and parts[0] == "lan":
        device = parts[5]
        app = app or ("-".join(parts[6:]) or None)
    return {
        "person": person["name"] if person else payload.get("person_name"),
        "layer": layer,
        "app": app or (name if layer == "app" else None),
        "device": device or ("computer" if layer == "app" else "device"),
    }


def empty_usage():
    return {
        "cost_usd": 0.0, "requests": 0, "failed_requests": 0,
        "prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0,
        "latency_ms": 0, "last_used": None,
    }


def add_usage(total, log):
    usage = log.get("usage") or {}
    attrs = log.get("attributes") or {}
    total["requests"] += 1
    if log.get("error") or int(log.get("httpStatus") or 0) >= 400:
        total["failed_requests"] += 1
    total["prompt_tokens"] += int(usage.get("inputTokens") or attrs.get("gen_ai.usage.input_tokens") or 0)
    total["completion_tokens"] += int(usage.get("outputTokens") or attrs.get("gen_ai.usage.output_tokens") or 0)
    total["cached_tokens"] += int(attrs.get("gen_ai.usage.cache_read.input_tokens") or 0)
    total["latency_ms"] += int(log.get("durationMs") or 0)
    total["cost_usd"] += float(log.get("cost") or 0)
    started_at = log.get("startedAt")
    if started_at and (not total.get("last_used") or started_at > total["last_used"]):
        total["last_used"] = started_at


def fetch_logs():
    logs = []
    cursor = None
    for _ in range(100):
        payload = {"limit": 500, "includeAttributes": True}
        if cursor:
            payload["cursor"] = cursor
        body = admin("POST", "/api/logs/search", payload)
        logs.extend(body.get("logs") or [])
        cursor = body.get("nextCursor")
        if not cursor:
            return logs
    raise APIError(502, "日志页数过多，请缩小统计范围。")


def _aware(value):
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def parse_iso(value):
    """ISO/日期字符串 → aware datetime；无效或缺省返回 None。"""
    if not value:
        return None
    try:
        return _aware(datetime.fromisoformat(str(value).replace("Z", "+00:00")))
    except (ValueError, TypeError):
        return None


def log_tokens(log):
    usage = log.get("usage") or {}
    attrs = log.get("attributes") or {}
    return (int(usage.get("inputTokens") or attrs.get("gen_ai.usage.input_tokens") or 0)
            + int(usage.get("outputTokens") or attrs.get("gen_ai.usage.output_tokens") or 0))


def quota_fields(name, meta, qstats):
    """T1 面板侧配额记账：used/pct/exceeded/expired。全部可选字段，缺省=不限。"""
    meta = meta or {}
    q = qstats or {}
    quota = meta.get("quota_tokens")
    try:
        quota = int(quota) if quota else None
    except (TypeError, ValueError):
        quota = None
    period = meta.get("quota_period") if meta.get("quota_period") in QUOTA_PERIODS else "monthly"
    used = q.get("total", 0) if period == "total" else q.get("day", 0) if period == "daily" else q.get("month", 0)
    used = int(used or 0)
    expired_at = parse_iso(meta.get("expires_at"))
    expired = bool(expired_at and expired_at <= datetime.now(timezone.utc))
    try:
        priority = int(meta.get("priority") if meta.get("priority") is not None else DEFAULT_PRIORITY)
    except (TypeError, ValueError):
        priority = DEFAULT_PRIORITY
    return {
        "quota_tokens": quota,
        "quota_period": period if quota else None,
        "quota_used": used if quota else None,
        "quota_pct": round(used * 100.0 / quota, 1) if quota else None,
        "quota_exceeded": bool(quota and used >= quota),
        "expires_at": meta.get("expires_at"),
        "expired": expired,
        "priority": priority,
        "auto_disabled": bool(meta.get("auto_disabled")),
    }


def get_settings():
    stored = load_json("settings.json", {})
    out = dict(SETTINGS_DEFAULTS)
    for key in SETTINGS_DEFAULTS:
        if key in stored:
            out[key] = bool(stored[key])
    return out


def _coerce_bool(value):
    """严格布尔解析：字符串 "false"/"0"/"off"/"no"/"" 一律 False，"true"/"1"/"on"/"yes" 才 True。
    BUG-8：裸 bool() 会把 "false" 判成 True，而这个开关会批量删除超配额钥匙资源。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def set_settings(payload):
    with LOCK:
        current = get_settings()
        if "auto_disable_over_quota" in payload:
            current["auto_disable_over_quota"] = _coerce_bool(payload["auto_disable_over_quota"])
        save_json("settings.json", current)
    return current


def validate_quota_updates(payload):
    """校验 key_meta 配额字段（quota_tokens/quota_period/expires_at/priority）。"""
    out = {}
    if "quota_tokens" in payload:
        value = payload["quota_tokens"]
        if value is None or value == "":
            out["quota_tokens"] = None
        else:
            try:
                value = int(value)
            except (TypeError, ValueError):
                raise APIError(400, "配额必须是整数 token 数。")
            if value <= 0:
                raise APIError(400, "配额必须大于 0（留空表示不限）。")
            out["quota_tokens"] = value
    if "quota_period" in payload:
        period = payload["quota_period"]
        if period in (None, ""):
            out["quota_period"] = None
        elif period not in QUOTA_PERIODS:
            raise APIError(400, "配额周期仅支持 daily / monthly / total。")
        else:
            out["quota_period"] = period
    if "expires_at" in payload:
        raw = payload["expires_at"]
        if raw in (None, ""):
            out["expires_at"] = None
        elif parse_iso(raw) is None:
            raise APIError(400, "到期日格式无效（YYYY-MM-DD 或 ISO 8601）。")
        else:
            out["expires_at"] = str(raw)
    if "priority" in payload:
        try:
            priority = int(payload["priority"])
        except (TypeError, ValueError):
            raise APIError(400, "优先级必须是 1-9 的整数。")
        if not 1 <= priority <= 9:
            raise APIError(400, "优先级范围是 1-9（1 最高）。")
        out["priority"] = priority
    return out


def meta_name_for(identifier):
    resource = find_resource(identifier)
    if resource:
        return resource_name(resource)
    with LOCK:
        meta = load_json("key_meta.json", {})
        return next((key for key, value in meta.items()
                     if str(value.get("legacy_id")) == str(identifier)
                     or value.get("resource_id") == str(identifier)), None)


def update_key_meta(identifier, payload):
    """面板侧修改钥匙的配额/优先级元数据（不动网关资源，不触推理路径）。"""
    updates = validate_quota_updates(payload)
    if not updates:
        raise APIError(400, "没有可更新的配额字段。")
    name = meta_name_for(identifier)
    if not name:
        raise APIError(404, "设备钥匙不存在。")
    with LOCK:
        meta = load_json("key_meta.json", {})
        values = meta.setdefault(name, {})
        values.update(updates)
        save_json("key_meta.json", meta)
    return {"ok": True, "name": name, **updates}


def maybe_auto_disable(usage_data):
    """开关开启时：超配额/过期的钥匙走现有 revoke 通道停用，并标 auto_disabled。
    幂等：已 revoked 或已 auto_disabled 的钥匙跳过 → 重复触发只发一次 admin 调用。"""
    if not get_settings().get("auto_disable_over_quota"):
        return []
    qstats = (usage_data or {}).get("quota_stats", {})
    done = []
    meta = load_json("key_meta.json", {})
    for name, values in meta.items():
        if values.get("revoked") or values.get("auto_disabled"):
            continue
        fields = quota_fields(name, values, qstats.get(name))
        if not (fields["quota_exceeded"] or fields["expired"]):
            continue
        identifier = values.get("resource_id") or values.get("legacy_id") or name
        try:
            block_key(identifier, True)
        except APIError:
            continue
        with LOCK:
            fresh = load_json("key_meta.json", {})
            if name in fresh:
                fresh[name]["auto_disabled"] = True
                save_json("key_meta.json", fresh)
        done.append(name)
    return done


def collect_usage():
    now = datetime.now(timezone.utc)
    local_now = now.astimezone()
    # 面板是 UTC+8 家庭语境：月份过滤与按日分桶都走本地时区，
    # 否则 UTC 日界 = 早 8 点翻日，"今日请求数"会跨两天。
    month_start = local_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    meta = load_json("key_meta.json", {})
    id_map = {resource_name(item): public_id(resource_name(item), item) for item in key_resources()}
    for name, values in meta.items():
        id_map.setdefault(name, values.get("legacy_id"))
    totals = empty_usage()
    by_key = {}
    by_model = {}
    by_person = {}
    daily = {}
    # T1 配额记账：per-key 的 day/month（本地时区口径）/total（全量）token 和。
    # 与月度面板口径不同——quota total 需要跨月日志，所以在月份过滤之前累加。
    quota_stats = {}
    today = local_now.date()
    for log in fetch_logs():
        try:
            started = datetime.fromisoformat(str(log.get("startedAt")).replace("Z", "+00:00"))
        except (ValueError, TypeError):
            continue
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        attrs = log.get("attributes") or {}
        key_name = attrs.get("agw.api_key.name") or attrs.get("agentgateway.user") or "unknown"
        qs = quota_stats.setdefault(key_name, {"day": 0, "month": 0, "total": 0})
        tokens = log_tokens(log)
        local_started = started.astimezone()
        qs["total"] += tokens
        if local_started >= month_start:
            qs["month"] += tokens
        if local_started.date() == today:
            qs["day"] += tokens
        # 月份过滤与按日分桶按本地时区（家庭面板是 UTC+8 语境，UTC 日界=早8点翻日，违反直觉）
        if local_started < month_start:
            continue
        gen_ai = log.get("genAi") or {}
        model = gen_ai.get("requestModel") or attrs.get("gen_ai.request.model") or "unknown"
        key_meta = meta.get(key_name) or {}
        person = key_meta.get("person") or "未归属"
        add_usage(totals, log)
        for bucket, identity in ((by_key, key_name), (by_model, model), (by_person, person)):
            if identity not in bucket:
                bucket[identity] = empty_usage()
            add_usage(bucket[identity], log)
        day = started.astimezone().date().isoformat()
        if day not in daily:
            daily[day] = empty_usage()
        add_usage(daily[day], log)
    by_key_rows = []
    issued = load_json("issued_keys.json", {})
    for name, values in sorted(by_key.items()):
        hint = meta.get(name, {}).get("key_hint") or (issued.get(name) or {}).get("key_hint") or "sk-...????"
        by_key_rows.append({"key_id": id_map.get(name), "key_name": name, "key_hint": hint, **values})
    by_person_rows = []
    for name, values in sorted(by_person.items()):
        by_person_rows.append({"person_id": person_id(name), "person_name": name, **values})
    return {
        "from": month_start.date().isoformat(),
        "to": local_now.date().isoformat(),
        "totals": totals,
        "previous": empty_usage(),
        "series": [],
        "daily": [{"day": day, **values} for day, values in sorted(daily.items())],
        "by_team": [{"team_id": 1, "team_name": "home", **totals}],
        "by_key": by_key_rows,
        "by_person": by_person_rows,
        "by_model": [{"model_name": name, **values} for name, values in sorted(by_model.items())],
        "by_end_user": [],
        "by_tag": [],
        "quota_stats": quota_stats,
    }


USAGE_LOCK = threading.Lock()  # 只保护缓存结构本身，不覆盖网络 I/O（BUG-7）
_usage_inflight = [False]


def usage():
    # BUG-7：collect_usage() 最多 100 页 admin 拉取 + maybe_auto_disable 逐钥匙调用，
    # 绝不能在全局写锁 LOCK 内执行——否则面板每 5s 刷新会把 create/block/patch 全部排死。
    # 缓存读写用独立小锁；重算期间其他线程直接返回旧缓存（可容忍的陈旧值）。
    with USAGE_LOCK:
        fresh = USAGE_CACHE["data"] is not None and time.monotonic() - USAGE_CACHE["at"] <= 5
        if not fresh and not _usage_inflight[0]:
            _usage_inflight[0] = True
        else:
            return USAGE_CACHE["data"]
    try:
        data = collect_usage()
        # T1：超配额自动停用只挂在这条面板刷新路径上（5s 缓存），
        # 开关默认关；推理 /v1 转发热路径完全不经过这里。
        try:
            maybe_auto_disable(data)
        except (OSError, KeyError, TypeError, ValueError, APIError):
            pass
        with USAGE_LOCK:
            USAGE_CACHE["data"] = data
            USAGE_CACHE["at"] = time.monotonic()
        return data
    finally:
        with USAGE_LOCK:
            _usage_inflight[0] = False


def key_public(resource, stats=None, quota_stats=None):
    name = resource_name(resource)
    value = resource.get("value") or {}
    meta = load_json("key_meta.json", {}).get(name, {})
    stat = (stats or {}).get(name, {})
    person = meta.get("person")
    layer = meta.get("layer") or "device"
    label = label_by_name(layer)
    allowed = value.get("allowedModels")
    models = allowed if allowed else list(HOME_MODELS)
    budgets = value.get("budgets") or []
    usd_budget = next((item.get("limit", {}).get("amount") for item in budgets if item.get("limit", {}).get("unit") == "USD"), None)
    secret = value.get("key") or ""
    hint = meta.get("key_hint")
    if not hint:
        hint = (load_json("issued_keys.json", {}).get(name) or {}).get("key_hint")
    if not hint and secret.startswith("sk-") and len(secret) > 20:
        hint = "sk-..." + secret[-4:]
    return {
        "id": public_id(name, resource),
        "resource_id": resource.get("id"),
        "name": name,
        "prefix": "sk-home",
        "key_hint": hint or "sk-...????",
        "team_id": 1,
        "person_id": person_id(person),
        "person_name": person,
        "label_ids": [label["id"]] if label else [],
        "labels": [label] if label else [],
        "layer": layer,
        "app": meta.get("app"),
        "device": meta.get("device"),
        "models": [{"id": index, "name": model} for index, model in enumerate(models, 1)],
        "requests": stat.get("requests", 0),
        "tokens": stat.get("prompt_tokens", 0) + stat.get("completion_tokens", 0),
        "last_used": stat.get("last_used"),
        "last_used_at": stat.get("last_used"),
        "spend_usd": stat.get("cost_usd", 0.0),
        "max_budget_usd": usd_budget,
        "blocked": bool(meta.get("revoked")),
        "status": "blocked" if meta.get("revoked") else "active",
        "created_at": resource.get("createdAt"),
        "rpm_limit": meta.get("rpm_limit"),
        "max_parallel_requests": meta.get("max_parallel_requests"),
        **quota_fields(name, meta, (quota_stats or {}).get(name)),
    }


def list_keys():
    data = usage() or {}  # 冷启动瞬间可能无缓存
    stats = {item["key_name"]: item for item in data.get("by_key", [])}
    qstats = data.get("quota_stats", {})
    rows = [key_public(resource, stats, qstats) for resource in key_resources()]
    meta = load_json("key_meta.json", {})
    active_names = {resource_name(resource) for resource in key_resources()}
    for name, values in meta.items():
        if values.get("revoked") and name not in active_names:
            label = label_by_name(values.get("layer"))
            rows.append({
                "id": values.get("legacy_id") or values.get("resource_id"),
                "resource_id": values.get("resource_id"), "name": name,
                "prefix": "sk-home", "key_hint": values.get("key_hint") or "sk-...????", "team_id": 1,
                "person_id": person_id(values.get("person")), "person_name": values.get("person"),
                "label_ids": [label["id"]] if label else [],
                "labels": [label] if label else [],
                "layer": values.get("layer"), "app": values.get("app"), "device": values.get("device"),
                "models": [{"id": i, "name": model} for i, model in enumerate(HOME_MODELS, 1)],
                "requests": stats.get(name, {}).get("requests", 0),
                "tokens": stats.get(name, {}).get("prompt_tokens", 0) + stats.get(name, {}).get("completion_tokens", 0),
                "spend_usd": stats.get(name, {}).get("cost_usd", 0.0),
                "blocked": True, "status": "blocked", "created_at": values.get("created_at"),
                **quota_fields(name, values, qstats.get(name)),
            })
    rows.sort(key=lambda item: (item.get("created_at") or "", str(item["id"])))
    return {"data": rows, "total": len(rows), "page": 1, "per_page": max(len(rows), 1)}


def create_key(payload):
    name = str(payload.get("name") or "").strip()
    if not name or len(name) > 128 or not all(c.isascii() and (c.isalnum() or c in "-_.") for c in name):
        # BUG-9：钥匙名限 [A-Za-z0-9._-]，杜绝空格/中文/%2F 造成的按名寻址不可达
        raise APIError(400, "钥匙名称无效（仅限字母、数字、-_.）。")
    quota_updates = validate_quota_updates(payload)  # BUG-3：先校验后建资源，非法配额不再留孤儿钥匙
    secret = "sk-home-" + secrets.token_hex(24)
    value = {"key": secret, "metadata": {"name": name}}
    models = payload.get("models") or []
    if models:
        value["allowedModels"] = [item if isinstance(item, str) else item.get("name") for item in models]
    if payload.get("max_budget_usd") is not None:
        value["budgets"] = [{
            "name": "daily", "limit": {"unit": "USD", "amount": float(payload["max_budget_usd"])},
            "window": {"rolling": "24h"}, "onBudgetExceeded": "Block",
        }]
    with LOCK:
        if any(resource_name(item) == name for item in key_resources()):
            raise APIError(409, "同名设备钥匙已存在。")
        body = admin("PUT", "/api/config/resources/llm.apiKey", {"resources": [{"name": name, "value": value}]})
        resource = body["resources"][0]
        meta = infer_meta(name, payload)
        meta.update({"resource_id": resource["id"], "created_at": resource.get("createdAt"),
                     "key_hint": "sk-..." + secret[-4:],
                     "rpm_limit": payload.get("rpm_limit"), "max_parallel_requests": payload.get("max_parallel_requests")})
        meta.update(quota_updates)  # BUG-3：复用入口处已校验的结果
        all_meta = load_json("key_meta.json", {})
        all_meta[name] = meta
        try:
            save_json("key_meta.json", all_meta)
        except OSError:
            admin("DELETE", "/api/config/resources/llm.apiKey/" + resource["id"])
            raise APIError(500, "钥匙元数据保存失败。")
    result = key_public(resource)
    result["key"] = secret
    return 201, result


def delete_key(identifier, remove_meta=True):
    resource = find_resource(identifier)
    if resource:
        admin("DELETE", "/api/config/resources/llm.apiKey/" + resource["id"])
    if remove_meta:
        with LOCK:
            meta = load_json("key_meta.json", {})
            name = resource_name(resource) if resource else str(identifier)
            if not resource:
                name = next((key for key, value in meta.items() if str(value.get("legacy_id")) == str(identifier) or value.get("resource_id") == str(identifier)), name)
            meta.pop(name, None)
            save_json("key_meta.json", meta)
    return {"ok": True}


def block_key(identifier, blocked):
    resource = find_resource(identifier)
    name = resource_name(resource) if resource else None
    if not name:
        with LOCK:
            meta = load_json("key_meta.json", {})
            name = next((key for key, value in meta.items() if str(value.get("legacy_id")) == str(identifier) or value.get("resource_id") == str(identifier)), None)
    if not name:
        raise APIError(404, "设备钥匙不存在。")
    if blocked:
        with LOCK:
            meta = load_json("key_meta.json", {})
            values = meta.setdefault(name, {})
            if resource:
                values["resource_id"] = resource["id"]
            values["revoked"] = True
            save_json("key_meta.json", meta)
        if resource:
            admin("DELETE", "/api/config/resources/llm.apiKey/" + resource["id"])
    else:
        with LOCK:
            meta = load_json("key_meta.json", {})
            values = meta.get(name) or {}
            issued = load_json("issued_keys.json", {}).get(name)
            if resource is None and not (issued and issued.get("key")):
                raise APIError(409, "停用的钥匙未保存明文，无法重新启用。")
            if resource is None:
                value = {"key": issued["key"], "metadata": {"name": name}}
                body = admin("PUT", "/api/config/resources/llm.apiKey",
                             {"resources": [{"name": name, "value": value}]})
                resource = body["resources"][0]
                values["resource_id"] = resource["id"]
                values.setdefault("created_at", resource.get("createdAt"))
                values.setdefault("key_hint", issued.get("key_hint") or ("sk-..." + issued["key"][-4:]))
            values["revoked"] = False
            values["auto_disabled"] = False
            meta[name] = values
            save_json("key_meta.json", meta)
    return {"ok": True, "blocked": blocked}


def local_list(name):
    rows = people() if name == "people" else labels()
    return {"data": rows, "total": len(rows), "page": 1, "per_page": 100}


def local_create(name, payload):
    filename = "people.json" if name == "people" else "labels.json"
    value = str(payload.get("name") or "").strip()
    if not value:
        raise APIError(400, "名称不能为空。")
    with LOCK:
        rows = people() if name == "people" else labels()
        if any(item["name"] == value for item in rows):
            raise APIError(409, "同名记录已存在。")
        row = {"id": max((item["id"] for item in rows), default=0) + 1, "name": value}
        if name == "people":
            row["team_id"] = 1
        else:
            row["color"] = payload.get("color") or "gray"
        rows.append(row)
        save_json(filename, rows)
    return 201, row


def model_list():
    key = LLAMA_KEY_FILE.read_text(encoding="utf-8-sig").strip()
    body = request_json("GET", UPSTREAM_MODELS, headers={"Authorization": "Bearer " + key})
    available = {item.get("id") for item in body.get("data", [])}
    names = [name for name in HOME_MODELS if name in available]
    return {"data": [{"id": i, "name": name, "provider": "openai_compatible", "is_active": True} for i, name in enumerate(names, 1)], "total": len(names)}


def _redact_secrets(body):
    """纵深防御：agentgateway /api/runtime 若回显任何配置密钥，一律打码后再出面板。"""
    if isinstance(body, str):
        return SECRET_PATTERN.sub("[已隐藏]", body)
    if isinstance(body, list):
        return [_redact_secrets(item) for item in body]
    if isinstance(body, dict):
        return {name: _redact_secrets(item) for name, item in body.items()}
    return body


def dispatch(method, target, payload):
    parsed = urlsplit(target)
    path = parsed.path
    if path == "/api/runtime":
        return 200, _redact_secrets(admin("GET", "/api/runtime"))
    if path == "/api/keys":
        if method == "GET":
            return 200, list_keys()
        if method == "POST":
            return create_key(payload or {})
    match = re.fullmatch(r"/api/keys/([^/]+)(?:/(block|unblock))?", path)
    if match:
        identifier, action = match.groups()
        identifier = unquote(identifier)  # BUG-9 纵深：历史遗留的编码名也可按名寻址
        if method == "DELETE" and not action:
            return 200, delete_key(identifier)
        if method == "PATCH" and not action:
            body = payload or {}
            quota_keys = set(body) & {"quota_tokens", "quota_period", "expires_at", "priority"}
            status_keys = set(body) & {"blocked", "status"}
            if set(body) - quota_keys - status_keys:
                raise APIError(400, "当前仅支持停用/启用设备钥匙或更新配额字段。")
            if not quota_keys and not status_keys:
                raise APIError(400, "没有可更新的字段。")  # BUG-4：空 PATCH 不再静默 unblock
            result = {}
            if quota_keys:
                result.update(update_key_meta(identifier, {k: body[k] for k in quota_keys}))
            if status_keys:
                if "blocked" in body and body["blocked"] is None:
                    raise APIError(400, "blocked 不能为空。")
                if "blocked" in body and not isinstance(body["blocked"], bool):
                    raise APIError(400, "blocked 需要布尔值。")
                blocked = body["blocked"] if "blocked" in body else body.get("status") in ("blocked", "revoked")
                block_key(identifier, bool(blocked))
                result.update({"ok": True, "blocked": bool(blocked)})
            return 200, result  # BUG-2：配额与停用字段同 body 时都生效，不再静默丢弃
        if method == "POST" and action:
            return 200, block_key(identifier, action == "block")
    if path == "/api/settings" and method in ("GET", "PUT", "POST"):
        if method == "GET":
            return 200, get_settings()
        return 200, set_settings(payload or {})
    if path in ("/api/usage", "/api/usage/summary") and method == "GET":
        return 200, usage()
    if path == "/api/models" and method == "GET":
        return 200, model_list()
    if path == "/api/providers" and method == "GET":
        return 200, [{"id": "openai_compatible", "name": "OpenAI 兼容"}]
    if path in ("/api/people", "/api/labels"):
        name = path.rsplit("/", 1)[1]
        if method == "GET":
            return 200, local_list(name)
        if method == "POST":
            return local_create(name, payload or {})
    raise APIError(404, "适配层没有这个接口。")


class AdapterHandler(BaseHTTPRequestHandler):
    server_version = "HomeAPI-AGW-Adapter/1.0"

    def send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def handle_api(self):
        authorization = self.headers.get("Authorization", "")
        if not hmac.compare_digest(authorization, "Bearer " + self.server.master_key):
            self.send_json(401, {"error": "适配层鉴权失败。"})
            return
        if self.headers.get("Transfer-Encoding"):
            self.send_json(411, {"error": "不支持分块传输的请求体。"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0 or length > 8 * 1024 * 1024:
                raise ValueError
            payload = json.loads(self.rfile.read(length) or b"{}") if length else {}
            if not isinstance(payload, dict):
                raise ValueError
        except (ValueError, json.JSONDecodeError):
            self.send_json(400, {"error": "请求体必须是 JSON。"})
            return
        try:
            status, body = dispatch(self.command, self.path, payload)
        except APIError as error:
            status, body = error.status, {"error": error.message}
        except (OSError, KeyError, TypeError, ValueError):
            status, body = 500, {"error": "适配层处理失败，请检查服务日志。"}
        if status >= 400:
            text = json.dumps(body, ensure_ascii=False)
            text = SECRET_PATTERN.sub("[已隐藏]", text)
            body = json.loads(text)
        self.send_json(status, body)

    def do_GET(self):
        self.handle_api()

    def do_HEAD(self):
        self.handle_api()

    def do_POST(self):
        self.handle_api()

    def do_PUT(self):
        self.handle_api()

    def do_PATCH(self):
        self.handle_api()

    def do_DELETE(self):
        self.handle_api()

    def do_OPTIONS(self):
        self.handle_api()


def main():
    ensure_data_files()
    master_key = MASTER_FILE.read_text(encoding="utf-8-sig").strip()
    if not master_key:
        raise RuntimeError("MASTER_KEY 文件为空")
    server = ThreadingHTTPServer((HOST, PORT), AdapterHandler)
    server.daemon_threads = True
    server.master_key = master_key
    print(f"AGW_ADAPTER_READY http://{HOST}:{PORT}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
