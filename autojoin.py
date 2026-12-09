"""HomeAPI 自动发钥匙：局域网设备自助领取 API key。
挂在 server.py 的 /join 路由上。默认放行本机与私有网段（10/8、172.16/12、192.168/16、100.64/10），
可用 HOMEAPI_LAN_CIDR（逗号分隔 CIDR）收紧。同一 IP 重复领取返回同一把钥匙（按 IP 绑定命名），新钥匙明文只出现一次。
"""
import ipaddress
import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

import envfile

envfile.load_env()

UPSTREAM = os.environ.get("HOMEAPI_UPSTREAM", "http://127.0.0.1:4003")
API_BASE = os.environ.get("HOMEAPI_API_BASE", "http://127.0.0.1:4000/v1")
MODELS = [item.strip() for item in os.environ.get(
    "HOMEAPI_MODELS", "example-chat,example-reasoner").split(",") if item.strip()]
TEAM_ID = 1
STORE = Path(__file__).with_name("issued_keys.json")
MAX_KEYS_PER_IP = 3
RATE_WINDOW = 600          # 10 分钟
RATE_MAX = 5               # 每 IP 最多 5 次领取尝试
_lock = threading.Lock()
_attempts = {}

# T3.2 join 防滥用：同一 IP 当日领完第 1 把后，领第 2 把起加 24h 冷却
# （幂等复用已有钥匙不受限，3 把/IP 限额语义不变）；
# 全 household（所有 IP 合计）每日新领 key 上限，默认 10，
# 可用 .env HOMEAPI_JOIN_DAILY_CAP 覆盖（0 = 不限制）。
JOIN_COOLDOWN_SECONDS = 24 * 3600
JOIN_STATE = Path(__file__).with_name("join_state.json")


def _daily_cap():
    try:
        return max(0, int(os.environ.get("HOMEAPI_JOIN_DAILY_CAP", "10") or "10"))
    except ValueError:
        return 10


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def _today_str():
    return datetime.now().astimezone().date().isoformat()


def _load_state():
    try:
        state = json.loads(JOIN_STATE.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            state = {}
    except (OSError, json.JSONDecodeError):
        state = {}
    state.setdefault("issuances", {})   # ip -> {"date": "YYYY-MM-DD", "count": n}
    state.setdefault("last_issue", {})  # ip -> ISO 时间戳（新发钥匙时刻）
    return state


def _save_state(state):
    tmp = JOIN_STATE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(JOIN_STATE)


def _state_count(state, ip):
    day = state["issuances"].get(ip)
    if isinstance(day, dict) and day.get("date") == _today_str():
        return int(day.get("count", 0) or 0)
    return 0


def _cooldown_locked(state, ip):
    """调用方需已持有 _lock。返回 (cooling, retry_after_seconds)。
    以 last_issue 时间戳为准（不依赖当日计数）：跨午夜重试同样被 24h 冷却覆盖。
    从未发放过的 IP 没有 last_issue → 直接放行。"""
    raw = state["last_issue"].get(ip)
    if raw is None:
        return False, 0
    try:
        last = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError, AttributeError):
        return False, 0
    wait = JOIN_COOLDOWN_SECONDS - (datetime.now(timezone.utc) - last).total_seconds()
    return wait > 0, max(0, int(wait) + 1)


def _record_locked(state, ip):
    """调用方需已持有 _lock。"""
    today = _today_str()
    day = state["issuances"].get(ip)
    if not isinstance(day, dict) or day.get("date") != today:
        day = {"date": today, "count": 0}
    day["count"] = int(day.get("count", 0) or 0) + 1
    state["issuances"][ip] = day
    state["last_issue"][ip] = now_iso()


def join_cooldown(ip):
    """返回 (cooling, retry_after_seconds)：当日已新发 ≥1 把且距上次发放不足 24h → 冷却中。"""
    with _lock:
        return _cooldown_locked(_load_state(), ip)


def household_issued_today():
    with _lock:
        state = _load_state()
        return sum(_state_count(state, ip) for ip in state["issuances"])


def record_join_issue(ip):
    with _lock:
        state = _load_state()
        _record_locked(state, ip)
        _save_state(state)


def _retry_hint(seconds):
    if seconds >= 3600:
        return f"约 {max(1, round(seconds / 3600))} 小时"
    return f"约 {max(1, seconds // 60)} 分钟"


def _parse_cidrs(raw):
    return [ipaddress.ip_network(item.strip(), strict=False) for item in raw.split(",") if item.strip()]


_DEFAULT_NETS = ("10." "0.0.0/8", "172.16.0.0/12", "192." "168.0.0/16",
                 "100.64.0.0/10", "127.0.0.0/8", "::1/128")
ALLOWED_NETS = _parse_cidrs(os.environ.get("HOMEAPI_LAN_CIDR", "")) or [
    ipaddress.ip_network(cidr) for cidr in _DEFAULT_NETS]


def lan_ok(ip):
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if addr.version == 6 and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped  # Windows 双栈局域网连接常以 ::ffff:10.0.0.x 出现
    return addr.is_loopback or any(addr in net for net in ALLOWED_NETS)


def _norm_ip(ip):
    """IPv4-mapped IPv6 归一为 IPv4；去掉 IPv6 scope-id；非法值原样返回。"""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if addr.version == 6 and addr.ipv4_mapped is not None:
        return str(addr.ipv4_mapped)
    return str(addr)


def _ip_slug(ip):
    """IP → 钥匙名安全片段（IPv6 冒号/双冒号压成单横线，IPv4 行为与旧版一致）。"""
    return re.sub(r"[^0-9a-z]+", "-", ip.lower()).strip("-")


def _load():
    try:
        return json.loads(STORE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _save(data):
    tmp = STORE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STORE)


def _upstream(method, path, master_key, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = Request(UPSTREAM + path, data=data, method=method, headers={
        "Authorization": f"Bearer {master_key}",
        "Content-Type": "application/json",
        "Accept-Encoding": "identity",
    })
    try:
        # BUG-6：join() 全程持 _lock，最坏 4 次上游调用都发生在此期间；
        # 30s 超时会让上游半挂起时拖死整条 /join 链，收紧到 10s。
        with urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except HTTPError as e:
        try:
            return e.code, json.loads(e.read())
        except Exception:
            return e.code, {"error": str(e)}
    except (URLError, OSError, json.JSONDecodeError) as e:
        return 502, {"error": str(e)}


def join(ip, device, master_key, person=None, layer=None, app=None):
    """返回 (http_status, payload)。
    三层模型：成员(person) → 设备(device) → 应用/智能体(app)。
    layer='app' 必须带 person（挂到成员名下）；layer='device'/'shared' 不挂成员（共用）。
    """
    if not lan_ok(ip):
        return 403, {"error": "仅限家庭局域网设备领取。"}
    ip = _norm_ip(ip)  # ::ffff:10.0.0.5 → 10.0.0.5：配额/命名/限流统一按规范 IP
    now = time.time()
    with _lock:
        hist = [t for t in _attempts.get(ip, []) if now - t < RATE_WINDOW]
        if len(hist) >= RATE_MAX:
            return 429, {"error": "领取太频繁，请稍后再试。"}
        hist.append(now)
        _attempts[ip] = hist

        device = (device or "").strip()[:24] or "device"
        safe = "".join(c for c in device if c.isalnum() or c in "-_") or "device"
        app = (app or "").strip()[:24]
        safe_app = "".join(c for c in app if c.isalnum() or c in "-_")
        person = (person or "").strip()[:24] or None
        layer = layer if layer in ("app", "device", "shared") else ("app" if person else "device")
        if layer == "app" and not person:
            return 400, {"error": "应用层钥匙必须指定家庭成员（person）。"}
        suffix = f"-{safe_app}" if safe_app else ""
        name = f"lan-{_ip_slug(ip)}-{safe}{suffix}"

        store = _load()
        rec = store.get(name)
        if rec:
            status, body = _upstream("GET", "/api/keys", master_key)
            if status == 200:
                match = next((k for k in body.get("data", []) if k.get("name") == name), None)
                if match is None:
                    del store[name]
                    rec = None
                elif match.get("blocked") or match.get("status") == "blocked":
                    return 409, {"error": "本设备钥匙已停用，请联系管理员。"}
                else:
                    return 200, _public(rec, reused=True)
            else:
                return 200, _public(rec, reused=True)

        ip_keys = [k for k in store if k.startswith(f"lan-{_ip_slug(ip)}-")]
        if len(ip_keys) >= MAX_KEYS_PER_IP:
            return 409, {"error": f"本设备已领满 {MAX_KEYS_PER_IP} 把钥匙，请复用已有钥匙。"}

        # T3.2：新钥匙才受冷却/日限额约束（幂等复用已在上面返回，不受影响）。
        state = _load_state()
        cooling, retry_after = _cooldown_locked(state, ip)
        if cooling:
            return 429, {"error": f"本台设备今天已经领过一把钥匙啦，换设备领取请 {_retry_hint(retry_after)}后再来。",
                         "retry_after": retry_after}
        cap = _daily_cap()
        if cap and sum(_state_count(state, item) for item in state["issuances"]) >= cap:
            return 429, {"error": "今天钥匙发完啦，明天再来。"}

        person_id = None
        if layer == "app":
            person_id = _ensure_person(person, master_key)
            if person_id is None:
                return 502, {"error": "创建家庭成员失败，请稍后重试。"}
        label_id = _ensure_label({"app": "app", "device": "device", "shared": "shared"}[layer], master_key)

        payload = {
            "team_id": TEAM_ID, "name": name, "models": [],
            "rpm_limit": 60, "max_parallel_requests": 4,
            "device": device, "app": app or None,
        }
        if person_id:
            payload["person_id"] = person_id
        if label_id:
            payload["labels"] = [label_id]
        status, body = _upstream("POST", "/api/keys", master_key, payload)
        if status != 201 or "key" not in body:
            return 502, {"error": "发钥匙失败，请稍后重试。", "upstream_status": status}
        rec = {
            "name": name, "ip": ip, "key_id": body["id"],
            "key": body["key"], "key_hint": body.get("key_hint", ""),
            "layer": layer, "person": person if layer == "app" else None,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        store[name] = rec
        # BUG-5：先持久化冷却/日限计数，再写钥匙记录。崩溃窗口从"丢节流
        # （fail-open，可白嫖钥匙）"翻转为"丢钥匙记录（fail-closed，重试撞
        # 409 同名已存在，管理员可见可修）"——限流器宁严勿松。
        _record_locked(state, ip)
        _save_state(state)
        _save(store)
        return 201, _public(rec, reused=False)


_people_cache = {}
_label_cache = {}


def _ensure_person(name, master_key):
    name = (name or "").strip()[:24]
    if not name:
        return None
    if name in _people_cache:
        return _people_cache[name]
    status, body = _upstream("GET", "/api/people?per_page=100", master_key)
    if status == 200:
        for p in body.get("data", []):
            _people_cache[p["name"]] = p["id"]
    if name in _people_cache:
        return _people_cache[name]
    status, body = _upstream("POST", "/api/people", master_key, {"team_id": TEAM_ID, "name": name})
    if status == 201:
        _people_cache[name] = body["id"]
        return body["id"]
    return None


def _ensure_label(name, master_key):
    if name in _label_cache:
        return _label_cache[name]
    status, body = _upstream("GET", "/api/labels?per_page=100", master_key)
    if status == 200:
        for l in body.get("data", []):
            _label_cache[l["name"]] = l["id"]
    if name in _label_cache:
        return _label_cache[name]
    colors = {"app": "violet", "device": "blue", "shared": "gray"}
    status, body = _upstream("POST", "/api/labels", master_key,
                             {"name": name, "color": colors.get(name, "gray")})
    if status == 201:
        _label_cache[name] = body["id"]
        return body["id"]
    return None


def _public(rec, reused):
    return {
        "ok": True, "reused": reused,
        "name": rec["name"], "key_hint": rec["key_hint"],
        "layer": rec.get("layer", "device"), "person": rec.get("person"),
        "api_key": rec["key"],
        "base_url": API_BASE,
        "models": list(MODELS),
        "usage": "OpenAI 兼容：Authorization: Bearer <api_key>，POST {base_url}/chat/completions",
        "note": "钥匙与本机 IP 绑定，重复领取返回同一把；请妥善保管。",
    }


def revoke_ip(ip, master_key):
    """停用某 IP 领过的所有钥匙（管理用）。"""
    store = _load()
    prefix = f"lan-{_ip_slug(_norm_ip(ip))}-"
    done = []
    for name, rec in list(store.items()):
        if name.startswith(prefix):
            status, _ = _upstream("POST", f"/api/keys/{rec['key_id']}/block", master_key)
            done.append({"name": name, "block_status": status})
    return done
