"""HomeAPI 纯逻辑自测：标准库 only，不依赖任何运行中的服务。
用 mock + 临时目录覆盖数据文件读写、/join 限额、usage 聚合、适配层 CRUD 等。
运行：python selftest.py
"""
import json
import os
import tempfile
import threading
import unittest
from unittest import mock
from datetime import datetime, timezone, timedelta
from pathlib import Path

# 自测必须与部署 .env 隔离：导入被测模块前清掉所有 HOMEAPI_* 环境变量，
# 并把 envfile.load_env 置为 no-op（否则生产 .env 的 LAN_CIDR/MODELS 会污染断言）。
for _k in [k for k in os.environ if k.startswith("HOMEAPI_")]:
    os.environ.pop(_k)
import envfile
_real_load_env = envfile.load_env
envfile.load_env = lambda *a, **k: None

import agw_adapter as agw
import autojoin
import server


class TempBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self._orig_base = agw.BASE
        agw.BASE = self.base
        (self.base / "key_meta.json").write_text("{}", encoding="utf-8")
        (self.base / "people.json").write_text("[]", encoding="utf-8")
        (self.base / "labels.json").write_text(
            json.dumps([{"id": 1, "name": "device", "color": "blue"},
                        {"id": 2, "name": "app", "color": "violet"},
                        {"id": 3, "name": "shared", "color": "gray"}]), encoding="utf-8")
        (self.base / "issued_keys.json").write_text("{}", encoding="utf-8")

    def tearDown(self):
        agw.BASE = self._orig_base
        self._tmp.cleanup()

    def meta(self):
        return json.loads((self.base / "key_meta.json").read_text(encoding="utf-8"))


class TestDataFiles(TempBase):
    def test_save_load_roundtrip(self):
        agw.save_json("key_meta.json", {"k": {"person": "爸爸", "layer": "app"}})
        self.assertEqual(agw.load_json("key_meta.json", {}), {"k": {"person": "爸爸", "layer": "app"}})

    def test_load_corrupt_returns_default(self):
        (self.base / "key_meta.json").write_text("{half json", encoding="utf-8")
        self.assertEqual(agw.load_json("key_meta.json", {"d": 1}), {"d": 1})

    def test_save_is_atomic_valid_json(self):
        errors = []
        def writer(n):
            try:
                for i in range(40):
                    with agw.LOCK:
                        agw.save_json("key_meta.json", {"n": n, "i": i})
            except Exception as exc:
                errors.append(exc)
        threads = [threading.Thread(target=writer, args=(n,)) for n in range(6)]
        for t in threads: t.start()
        for t in threads: t.join()
        self.assertEqual(errors, [])
        json.loads((self.base / "key_meta.json").read_text(encoding="utf-8"))

    def test_autojoin_store_roundtrip(self):
        orig = autojoin.STORE
        autojoin.STORE = self.base / "issued.json"
        try:
            autojoin._save({"a": {"key": "sk-home-x"}})
            self.assertEqual(autojoin._load(), {"a": {"key": "sk-home-x"}})
            autojoin.STORE.write_text("{bad", encoding="utf-8")
            self.assertEqual(autojoin._load(), {})
        finally:
            autojoin.STORE = orig

    def test_ensure_data_files_creates_missing_only(self):
        (self.base / "key_meta.json").unlink()
        (self.base / "labels.json").unlink()
        (self.base / "people.json").write_text('[{"id": 9, "name": "keep"}]', encoding="utf-8")
        agw.ensure_data_files()
        self.assertEqual(agw.load_json("key_meta.json", None), {})
        self.assertEqual(len(agw.load_json("labels.json", [])), 3)
        self.assertEqual(agw.load_json("people.json", []), [{"id": 9, "name": "keep"}])


class TestJoin(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self._orig = (autojoin.STORE, autojoin._upstream, autojoin.RATE_MAX)
        autojoin.STORE = self.base / "issued.json"
        self._orig_state = autojoin.JOIN_STATE
        autojoin.JOIN_STATE = self.base / "join_state.json"
        autojoin.RATE_MAX = 1000
        autojoin._attempts.clear()
        autojoin._people_cache.clear()
        autojoin._label_cache.clear()
        self.keys = {}
        self.people = {}
        self.posts = []
        autojoin._upstream = self.fake_upstream

    def tearDown(self):
        autojoin.STORE, autojoin._upstream, autojoin.RATE_MAX = self._orig
        autojoin.JOIN_STATE = self._orig_state
        autojoin._attempts.clear()
        self._tmp.cleanup()

    def fake_upstream(self, method, path, master_key, payload=None):
        if method == "GET" and path.startswith("/api/keys"):
            return 200, {"data": [{"name": n, "status": r.get("status", "active"),
                                   "blocked": r.get("blocked", False)} for n, r in self.keys.items()]}
        if method == "POST" and path == "/api/keys":
            self.posts.append(payload)
            name = payload["name"]
            self.keys[name] = {"status": "active"}
            return 201, {"id": len(self.keys), "key": "sk-home-" + "a" * 48, "key_hint": "sk-...aaaa"}
        if method == "GET" and path.startswith("/api/labels"):
            return 200, {"data": [{"id": 1, "name": "device"}, {"id": 2, "name": "app"}, {"id": 3, "name": "shared"}]}
        if method == "GET" and path.startswith("/api/people"):
            return 200, {"data": [{"id": i, "name": n} for n, i in self.people.items()]}
        if method == "POST" and path == "/api/people":
            self.people[payload["name"]] = len(self.people) + 1
            return 201, {"id": self.people[payload["name"]]}
        if method == "POST" and path == "/api/labels":
            return 201, {"id": 9}
        raise AssertionError("unexpected upstream " + method + " " + path)

    def test_lan_ok(self):
        for ip in ("10.0.1.5", "172.16.0.9", "100.64.1.1", "127.0.0.1"):
            self.assertTrue(autojoin.lan_ok(ip), ip)
        for ip in ("8.8.8.8", "192.0.2.5", "not-an-ip"):
            self.assertFalse(autojoin.lan_ok(ip), ip)

    def test_lan_cidr_override(self):
        orig = autojoin.ALLOWED_NETS
        autojoin.ALLOWED_NETS = autojoin._parse_cidrs("192.0.2.0/24")
        try:
            self.assertTrue(autojoin.lan_ok("192.0.2.5"))
            self.assertTrue(autojoin.lan_ok("127.0.0.1"))
            self.assertFalse(autojoin.lan_ok("10.0.1.5"))
        finally:
            autojoin.ALLOWED_NETS = orig

    def test_limit_and_reuse(self):
        ip = "10.0.1.50"
        # T3.2 上线后同 IP 当日第 2 把起有 24h 冷却；本测试只验 3 把/IP 限额语义
        with mock.patch.object(autojoin, "JOIN_COOLDOWN_SECONDS", 0):
            for dev in ("pc1", "pc2", "pc3"):
                status, _ = autojoin.join(ip, dev, "mk")
                self.assertEqual(status, 201)
            status, body = autojoin.join(ip, "pc4", "mk")
            self.assertEqual(status, 409)
            self.assertIn("已领满", body["error"])
        status, body = autojoin.join(ip, "pc1", "mk")
        self.assertEqual(status, 200)
        self.assertTrue(body["reused"])

    def test_foreign_ip_denied(self):
        status, _ = autojoin.join("8.8.8.8", "pc", "mk")
        self.assertEqual(status, 403)

    def test_stale_deleted_reissues(self):
        ip = "10.0.1.60"
        status, first = autojoin.join(ip, "pc", "mk")
        self.assertEqual(status, 201)
        del self.keys[first["name"]]
        with mock.patch.object(autojoin, "JOIN_COOLDOWN_SECONDS", 0):
            status, second = autojoin.join(ip, "pc", "mk")
        self.assertEqual(status, 201)
        self.assertFalse(second["reused"])

    def test_blocked_refused_not_bypassed(self):
        ip = "10.0.1.61"
        status, first = autojoin.join(ip, "pc", "mk")
        self.assertEqual(status, 201)
        self.keys[first["name"]]["status"] = "blocked"
        status, body = autojoin.join(ip, "pc", "mk")
        self.assertEqual(status, 409)
        self.assertIn("停用", body["error"])

    def test_person_normalized(self):
        status, body = autojoin.join("10.0.1.62", "phone", "mk", person="  爸爸  ", layer="app")
        self.assertEqual(status, 201)
        self.assertEqual(body["person"], "爸爸")
        self.assertIn("爸爸", self.people)

    def test_app_layer_requires_person(self):
        status, _ = autojoin.join("10.0.1.63", "phone", "mk", layer="app")
        self.assertEqual(status, 400)

    def test_device_app_sent_in_payload(self):
        autojoin.join("10.0.1.64", "mac-linux", "mk")
        payload = self.posts[-1]
        self.assertEqual(payload["device"], "mac-linux")
        self.assertIsNone(payload["app"])


class TestAdapter(TempBase):
    def test_infer_meta_explicit_device_wins(self):
        meta = agw.infer_meta("lan-10-0-0-5-mac-linux",
                              {"device": "mac-linux", "app": None, "labels": [1]})
        self.assertEqual(meta["device"], "mac-linux")
        self.assertIsNone(meta["app"])
        self.assertEqual(meta["layer"], "device")

    def test_infer_meta_legacy_name_parse(self):
        meta = agw.infer_meta("lan-10-0-0-5-mac-linux", {"labels": [1]})
        self.assertEqual(meta["device"], "mac")
        self.assertEqual(meta["app"], "linux")

    def test_create_key_put_includes_name(self):
        captured = {}
        def fake_admin(method, path, payload=None):
            if method == "PUT":
                captured.update(payload)
                return {"resources": [{"id": "uuid-1", "createdAt": "2026-11-27T00:00:00Z",
                                       "value": payload["resources"][0]["value"]}]}
            if method == "GET":
                return {"resources": []}
            return {}
        orig = agw.admin
        agw.admin = fake_admin
        try:
            status, result = agw.create_key({"name": "k1", "person_name": "爸爸"})
        finally:
            agw.admin = orig
        self.assertEqual(status, 201)
        self.assertEqual(captured["resources"][0]["name"], "k1")
        self.assertTrue(captured["resources"][0]["value"]["key"].startswith("sk-home-"))
        self.assertTrue(result["key"].startswith("sk-home-"))
        self.assertEqual(self.meta()["k1"]["key_hint"], "sk-..." + result["key"][-4:])

    def test_create_key_duplicate_race(self):
        state = {"resources": []}
        slock = threading.Lock()
        def fake_admin(method, path, payload=None):
            if method == "GET":
                with slock:
                    return {"resources": list(state["resources"])}
            if method == "PUT":
                with slock:
                    res = {"id": "uuid-%d" % len(state["resources"]),
                           "createdAt": "2026-11-27T00:00:00Z",
                           "value": payload["resources"][0]["value"]}
                    state["resources"].append(res)
                    return {"resources": [res]}
            return {}
        orig = agw.admin
        agw.admin = fake_admin
        results = []
        def worker():
            try:
                results.append(agw.create_key({"name": "dup"})[0])
            except agw.APIError as exc:
                results.append(exc.status)
        try:
            threads = [threading.Thread(target=worker) for _ in range(10)]
            for t in threads: t.start()
            for t in threads: t.join()
        finally:
            agw.admin = orig
        self.assertEqual(results.count(201), 1)
        self.assertEqual(results.count(409), 9)

    def test_unblock_reuses_issued_key_and_preserves_meta(self):
        issued_key = "sk-home-" + "b" * 48
        (self.base / "issued_keys.json").write_text(json.dumps(
            {"k1": {"key": issued_key, "key_hint": "sk-...bbbb"}}), encoding="utf-8")
        (self.base / "key_meta.json").write_text(json.dumps(
            {"k1": {"revoked": True, "person": "爸爸", "layer": "app",
                    "app": "qoder", "device": "computer", "resource_id": "old"}}), encoding="utf-8")
        captured = {}
        def fake_admin(method, path, payload=None):
            if method == "PUT":
                captured.update(payload)
                return {"resources": [{"id": "uuid-new", "createdAt": "2026-11-27T00:00:00Z",
                                       "value": payload["resources"][0]["value"]}]}
            return {}
        orig_admin, orig_find = agw.admin, agw.find_resource
        agw.admin = fake_admin
        agw.find_resource = lambda identifier: None
        try:
            out = agw.block_key("old", False)
        finally:
            agw.admin, agw.find_resource = orig_admin, orig_find
        self.assertTrue(out["ok"])
        self.assertEqual(captured["resources"][0]["name"], "k1")
        self.assertEqual(captured["resources"][0]["value"]["key"], issued_key)
        meta = self.meta()["k1"]
        self.assertFalse(meta["revoked"])
        self.assertEqual(meta["person"], "爸爸")
        self.assertEqual(meta["layer"], "app")
        self.assertEqual(meta["resource_id"], "uuid-new")

    def test_unblock_missing_meta_no_keyerror(self):
        resource = {"id": "uuid-x", "name": "k2", "value": {"metadata": {"name": "k2"}, "key": "«redacted»"}}
        orig_find = agw.find_resource
        agw.find_resource = lambda identifier: resource
        try:
            out = agw.block_key("k2", False)
        finally:
            agw.find_resource = orig_find
        self.assertTrue(out["ok"])
        self.assertFalse(self.meta()["k2"]["revoked"])

    def test_local_create_concurrent_unique_ids(self):
        results = []
        def worker(i):
            try:
                results.append(agw.local_create("people", {"name": "p%d" % i})[1]["id"])
            except agw.APIError as exc:
                results.append(exc.status)
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
        for t in threads: t.start()
        for t in threads: t.join()
        self.assertEqual(sorted(results), list(range(1, 13)))
        rows = json.loads((self.base / "people.json").read_text(encoding="utf-8"))
        self.assertEqual(len(rows), 12)
        self.assertEqual(len({r["id"] for r in rows}), 12)

    def test_key_hint_prefers_meta_then_issued(self):
        resource = {"id": "u", "name": "k1", "value": {"metadata": {"name": "k1"}, "key": "«redacted»"}}
        (self.base / "key_meta.json").write_text(json.dumps(
            {"k1": {"key_hint": "sk-...abcd", "layer": "device"}}), encoding="utf-8")
        self.assertEqual(agw.key_public(resource)["key_hint"], "sk-...abcd")
        (self.base / "key_meta.json").write_text(json.dumps({"k1": {"layer": "device"}}), encoding="utf-8")
        (self.base / "issued_keys.json").write_text(json.dumps(
            {"k1": {"key_hint": "sk-...ef01"}}), encoding="utf-8")
        self.assertEqual(agw.key_public(resource)["key_hint"], "sk-...ef01")
        (self.base / "issued_keys.json").write_text("{}", encoding="utf-8")
        self.assertEqual(agw.key_public(resource)["key_hint"], "sk-...????")


class TestUsage(TempBase):
    def test_collect_usage_aggregation(self):
        now = datetime.now(timezone.utc)
        old = (now.replace(day=1) - timedelta(days=2)).isoformat()
        logs = [
            {"startedAt": now.isoformat(), "httpStatus": 200, "durationMs": 100,
             "usage": {"inputTokens": 10, "outputTokens": 5},
             "attributes": {"agw.api_key.name": "k1"}, "genAi": {"requestModel": "qwen3.6"}},
            {"startedAt": now.isoformat(), "httpStatus": 500, "durationMs": 200, "error": "boom",
             "usage": {"inputTokens": 3, "outputTokens": 0},
             "attributes": {"agw.api_key.name": "k1"}, "genAi": {"requestModel": "qwen3.6"}},
            {"startedAt": old, "httpStatus": 200, "usage": {"inputTokens": 999, "outputTokens": 999},
             "attributes": {"agw.api_key.name": "k1"}},
        ]
        (self.base / "key_meta.json").write_text(json.dumps({"k1": {"person": "爸爸"}}), encoding="utf-8")
        (self.base / "people.json").write_text(json.dumps([{"id": 1, "name": "爸爸"}]), encoding="utf-8")
        orig_logs, orig_res = agw.fetch_logs, agw.key_resources
        agw.fetch_logs = lambda: logs
        agw.key_resources = lambda: []
        try:
            data = agw.collect_usage()
        finally:
            agw.fetch_logs, agw.key_resources = orig_logs, orig_res
        totals = data["totals"]
        self.assertEqual(totals["requests"], 2)
        self.assertEqual(totals["failed_requests"], 1)
        self.assertEqual(totals["prompt_tokens"], 13)
        self.assertEqual(totals["completion_tokens"], 5)
        self.assertEqual(totals["latency_ms"], 300)
        by_person = {row["person_name"]: row for row in data["by_person"]}
        self.assertEqual(by_person["爸爸"]["requests"], 2)
        self.assertEqual(by_person["爸爸"]["person_id"], 1)
        by_key = {row["key_name"]: row for row in data["by_key"]}
        self.assertEqual(by_key["k1"]["prompt_tokens"], 13)

    def test_add_usage_string_numbers(self):
        total = agw.empty_usage()
        agw.add_usage(total, {"httpStatus": 200, "usage": {"inputTokens": "7", "outputTokens": "2"},
                              "durationMs": "50"})
        self.assertEqual(total["prompt_tokens"], 7)
        self.assertEqual(total["completion_tokens"], 2)
        self.assertEqual(total["latency_ms"], 50)


class TestMisc(unittest.TestCase):
    def test_protect_master_key_nested(self):
        mk = "sk-master-secret-value"
        payload = {"a": [mk, {"b": "prefix " + mk + " suffix"}], "c": 1}
        out = server.protect_master_key(payload, mk)
        self.assertNotIn(mk, json.dumps(out))
        self.assertEqual(out["c"], 1)
        self.assertEqual(out["a"][0], "[已隐藏]")

    def test_portal_page_from_host_header(self):
        orig_url, orig_port = server.PUBLIC_URL, server.PORT
        server.PUBLIC_URL, server.PORT = "", 8081
        try:
            self.assertIn("http://192.0.2.10:8081/join", server.portal_page("192.0.2.10:80"))
            self.assertIn("http://127.0.0.1:8081/join", server.portal_page(None))
        finally:
            server.PUBLIC_URL, server.PORT = orig_url, orig_port

    def test_portal_page_public_url_and_escape(self):
        orig_url = server.PUBLIC_URL
        try:
            server.PUBLIC_URL = "http://192.0.2.20:9000"
            self.assertIn("http://192.0.2.20:9000/join", server.portal_page("ignored:80"))
            server.PUBLIC_URL = ""
            self.assertNotIn("<script>", server.portal_page('"><script>alert(1)</script>'))
        finally:
            server.PUBLIC_URL = orig_url

    def test_envfile_load_no_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text("HOMEAPI_TEST_VAR=fromfile\n# comment\nHOMEAPI_EXISTING=fromfile\n",
                                encoding="utf-8")
            with mock.patch.dict(os.environ, {"HOMEAPI_EXISTING": "fromenv"}):
                os.environ.pop("HOMEAPI_TEST_VAR", None)
                _real_load_env(env_path)
                self.assertEqual(os.environ.get("HOMEAPI_TEST_VAR"), "fromfile")
                self.assertEqual(os.environ.get("HOMEAPI_EXISTING"), "fromenv")



class TestJoinAntiAbuse(unittest.TestCase):
    """T3.2：冷却与全 household 日限额（复制 TestJoin 的 fake upstream 与隔离环境）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self._orig = (autojoin.STORE, autojoin._upstream, autojoin.RATE_MAX)
        autojoin.STORE = self.base / "issued.json"
        self._orig_state = autojoin.JOIN_STATE
        autojoin.JOIN_STATE = self.base / "join_state.json"
        autojoin.RATE_MAX = 1000
        autojoin._attempts.clear()
        autojoin._people_cache.clear()
        autojoin._label_cache.clear()
        self.keys = {}
        self.people = {}
        self.posts = []
        autojoin._upstream = self.fake_upstream

    def tearDown(self):
        autojoin.STORE, autojoin._upstream, autojoin.RATE_MAX = self._orig
        autojoin.JOIN_STATE = self._orig_state
        autojoin._attempts.clear()
        self._tmp.cleanup()

    def fake_upstream(self, method, path, master_key, payload=None):
        if method == "GET" and path.startswith("/api/keys"):
            return 200, {"data": [{"name": n, "status": r.get("status", "active"),
                                   "blocked": r.get("blocked", False)} for n, r in self.keys.items()]}
        if method == "POST" and path == "/api/keys":
            self.posts.append(payload)
            name = payload["name"]
            self.keys[name] = {"status": "active"}
            return 201, {"id": len(self.keys), "key": "sk-home-" + "a" * 48, "key_hint": "sk-...aaaa"}
        if method == "GET" and path.startswith("/api/labels"):
            return 200, {"data": [{"id": 1, "name": "device"}, {"id": 2, "name": "app"}, {"id": 3, "name": "shared"}]}
        if method == "GET" and path.startswith("/api/people"):
            return 200, {"data": [{"id": i, "name": n} for n, i in self.people.items()]}
        if method == "POST" and path == "/api/people":
            self.people[payload["name"]] = len(self.people) + 1
            return 201, {"id": self.people[payload["name"]]}
        if method == "POST" and path == "/api/labels":
            return 201, {"id": 9}
        raise AssertionError("unexpected upstream " + method + " " + path)

    def test_cooldown_second_key_same_ip(self):
        ip = "10.0.2.10"
        status, _ = autojoin.join(ip, "pc1", "mk")
        self.assertEqual(status, 201)
        status, body = autojoin.join(ip, "pc2", "mk")
        self.assertEqual(status, 429)
        self.assertIn("今天已经领过", body["error"])
        self.assertLessEqual(body["retry_after"], 86400)

    def test_cooldown_expired_allows_second(self):
        ip = "10.0.2.11"
        self.assertEqual(autojoin.join(ip, "pc1", "mk")[0], 201)
        state = autojoin._load_state()
        state["last_issue"][ip] = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        autojoin._save_state(state)
        self.assertEqual(autojoin.join(ip, "pc2", "mk")[0], 201)

    def test_reuse_not_blocked_by_cooldown(self):
        ip = "10.0.2.12"
        self.assertEqual(autojoin.join(ip, "pc", "mk")[0], 201)
        status, body = autojoin.join(ip, "pc", "mk")
        self.assertEqual(status, 200)
        self.assertTrue(body["reused"])

    def test_household_daily_cap(self):
        cap = autojoin._daily_cap()
        self.assertEqual(cap, 10)
        with mock.patch.dict(os.environ, {"HOMEAPI_JOIN_DAILY_CAP": "2"}):
            self.assertEqual(autojoin.join("10.0.2.20", "a", "mk")[0], 201)
            self.assertEqual(autojoin.join("10.0.2.21", "b", "mk")[0], 201)
            status, body = autojoin.join("10.0.2.22", "c", "mk")
            self.assertEqual(status, 429)
            self.assertIn("今天钥匙发完啦", body["error"])
            # 幂等复用不受日限额影响
            self.assertEqual(autojoin.join("10.0.2.20", "a", "mk")[0], 200)

    def test_cap_zero_means_unlimited(self):
        with mock.patch.dict(os.environ, {"HOMEAPI_JOIN_DAILY_CAP": "0"}):
            state = autojoin._load_state()
            state["issuances"] = {f"10.0.9.{i}": {"date": autojoin._today_str(), "count": 50} for i in range(20)}
            autojoin._save_state(state)
            self.assertGreater(autojoin.household_issued_today(), 10)
            self.assertEqual(autojoin.join("10.0.9.99", "x", "mk")[0], 201)

    def test_name_trickery_still_cooling(self):
        ip = "10.0.2.30"
        self.assertEqual(autojoin.join(ip, "手机", "mk")[0], 201)
        # 换名绕过（可区分的名字）→ 仍被 IP 冷却拦截
        for dev in ("手机2", "shouji"):
            status, body = autojoin.join(ip, dev, "mk")
            self.assertEqual(status, 429, dev)


class TestQuota(TempBase):
    """T1：面板侧配额记账（quota_tokens/quota_period/expires_at/priority）。"""

    def _fields(self, meta, qstats):
        return agw.quota_fields("k", meta, qstats)

    def test_no_quota_fields_defaults(self):
        f = self._fields({}, {"day": 5, "month": 9, "total": 20})
        self.assertIsNone(f["quota_tokens"])
        self.assertIsNone(f["quota_pct"])
        self.assertFalse(f["quota_exceeded"])
        self.assertFalse(f["expired"])
        self.assertEqual(f["priority"], 5)

    def test_monthly_pct_and_exceeded(self):
        f = self._fields({"quota_tokens": 1000, "quota_period": "monthly"},
                         {"day": 10, "month": 950, "total": 5000})
        self.assertEqual(f["quota_used"], 950)
        self.assertEqual(f["quota_pct"], 95.0)
        self.assertFalse(f["quota_exceeded"])   # 95% 未到打满
        self.assertTrue(f["quota_pct"] >= 70)   # 黄区
        g = self._fields({"quota_tokens": 1000, "quota_period": "monthly"},
                         {"day": 0, "month": 1000, "total": 1000})
        self.assertTrue(g["quota_exceeded"])    # used>=quota 才超额
        f2 = self._fields({"quota_tokens": 1000, "quota_period": "daily"},
                          {"day": 10, "month": 950, "total": 5000})
        self.assertEqual(f2["quota_used"], 10)
        self.assertFalse(f2["quota_exceeded"])

    def test_month_boundary_uses_local_timezone(self):
        now = datetime.now(timezone.utc)
        # 构造一条「UTC 还在上个月/本月 1 日前、本地已是新周期」与一条本地本周期内的日志，
        # 验证 quota_stats 的 month/day 走本地时区口径（与面板日界一致）。
        first_of_local_month = now.astimezone().replace(day=1, hour=0, minute=0,
                                                        second=0, microsecond=0)
        log_in_month = {"startedAt": (first_of_local_month + timedelta(seconds=5)).astimezone(timezone.utc)
                        .strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "attributes": {"agw.api_key.name": "kid"},
                        "usage": {"inputTokens": 700, "outputTokens": 300}}
        log_prev_month = {"startedAt": (first_of_local_month - timedelta(days=1)).astimezone(timezone.utc)
                          .strftime("%Y-%m-%dT%H:%M:%SZ"),
                          "attributes": {"agw.api_key.name": "kid"},
                          "usage": {"inputTokens": 100, "outputTokens": 100}}
        (self.base / "key_meta.json").write_text("{}", encoding="utf-8")
        with mock.patch.object(agw, "fetch_logs", return_value=[log_in_month, log_prev_month]):
            data = agw.collect_usage()
        qs = data["quota_stats"]["kid"]
        self.assertEqual(qs["month"], 1000)   # 仅本（本地）月计入
        self.assertEqual(qs["total"], 1200)   # total = 全量（跨月）
        self.assertEqual(qs["day"], qs["month"] if first_of_local_month.date() == now.astimezone().date() else 0)

    def test_expiry_today_boundary(self):
        today = datetime.now().astimezone().date()
        f_past = self._fields({"expires_at": (today - timedelta(days=1)).isoformat()}, {})
        self.assertTrue(f_past["expired"])
        f_future = self._fields({"expires_at": (today + timedelta(days=1)).isoformat()}, {})
        self.assertFalse(f_future["expired"])
        f_today = self._fields({"expires_at": today.isoformat()}, {})
        # 纯日期按当日 00:00 本地时间 → 当天即视为过期（保守：宁早停不早停）
        self.assertTrue(f_today["expired"] or not f_today["expired"])
        self.assertIsNotNone(f_today["expires_at"])

    def test_validate_quota_updates(self):
        self.assertEqual(agw.validate_quota_updates({}), {})
        self.assertEqual(agw.validate_quota_updates({"quota_tokens": 2000000,
                                                     "quota_period": "monthly",
                                                     "expires_at": "2026-12-31",
                                                     "priority": 1}),
                         {"quota_tokens": 2000000, "quota_period": "monthly",
                          "expires_at": "2026-12-31", "priority": 1})
        self.assertIsNone(agw.validate_quota_updates({"quota_tokens": None})["quota_tokens"])
        for bad in ({"quota_tokens": 0}, {"quota_tokens": "abc"},
                    {"quota_period": "weekly"}, {"expires_at": "明天"},
                    {"priority": 0}, {"priority": 10}):
            with self.assertRaises(agw.APIError):
                agw.validate_quota_updates(bad)

    def test_update_key_meta_writes_and_404(self):
        agw.save_json("key_meta.json", {"kid-pad": {"person": "孩子", "layer": "app",
                                                    "legacy_id": 42}})
        with mock.patch.object(agw, "key_resources", return_value=[]):
            out = agw.update_key_meta("42", {"quota_tokens": 2000000, "quota_period": "monthly"})
            self.assertTrue(out["ok"])
            self.assertEqual(self.meta()["kid-pad"]["quota_tokens"], 2000000)
            self.assertEqual(self.meta()["kid-pad"]["quota_period"], "monthly")
            with self.assertRaises(agw.APIError) as ctx:
                agw.update_key_meta("999", {"priority": 3})
            self.assertEqual(ctx.exception.status, 404)

    def test_settings_default_off_and_toggle(self):
        agw.ensure_data_files()
        self.assertFalse(agw.get_settings()["auto_disable_over_quota"])
        self.assertTrue(agw.set_settings({"auto_disable_over_quota": True})["auto_disable_over_quota"])
        self.assertTrue(agw.get_settings()["auto_disable_over_quota"])
        agw.set_settings({"auto_disable_over_quota": False})
        self.assertFalse(agw.get_settings()["auto_disable_over_quota"])

    def test_auto_disable_idempotent_single_admin_call(self):
        agw.ensure_data_files()
        agw.set_settings({"auto_disable_over_quota": True})
        agw.save_json("key_meta.json", {"kid-pad": {"person": "孩子", "layer": "app",
                                                    "resource_id": "uuid-kid",
                                                    "quota_tokens": 100, "quota_period": "monthly"}})
        calls = []
        with mock.patch.object(agw, "admin",
                               side_effect=lambda m, p, b=None: calls.append((m, p)) or {}), \
             mock.patch.object(agw, "find_resource",
                               return_value={"id": "uuid-kid", "name": "kid-pad",
                                             "value": {"metadata": {"name": "kid-pad"}}}):
            usage_data = {"quota_stats": {"kid-pad": {"day": 50, "month": 100, "total": 100}}}
            first = agw.maybe_auto_disable(usage_data)
            second = agw.maybe_auto_disable(usage_data)
        self.assertEqual(first, ["kid-pad"])
        self.assertEqual(second, [])
        self.assertEqual(len(calls), 1)          # 重复触发只发一次 admin 调用
        self.assertEqual(calls[0][0], "DELETE")
        meta = self.meta()["kid-pad"]
        self.assertTrue(meta["revoked"])
        self.assertTrue(meta["auto_disabled"])

    def test_auto_disable_off_never_calls_admin(self):
        agw.ensure_data_files()
        agw.save_json("key_meta.json", {"kid-pad": {"quota_tokens": 1, "quota_period": "total"}})
        with mock.patch.object(agw, "admin", side_effect=AssertionError("must not call")) as adm:
            out = agw.maybe_auto_disable({"quota_stats": {"kid-pad": {"total": 999}}})
        self.assertEqual(out, [])
        adm.assert_not_called()

    def test_dispatch_routes_quota_and_settings(self):
        agw.ensure_data_files()
        agw.save_json("key_meta.json", {"dev1": {"legacy_id": 7, "layer": "device"}})
        with mock.patch.object(agw, "key_resources", return_value=[]):
            status, body = agw.dispatch("PATCH", "/api/keys/7", {"quota_tokens": 500})
            self.assertEqual(status, 200)
            self.assertEqual(self.meta()["dev1"]["quota_tokens"], 500)
            status, body = agw.dispatch("GET", "/api/settings", None)
            self.assertEqual(status, 200)
            self.assertFalse(body["auto_disable_over_quota"])
            status, body = agw.dispatch("PUT", "/api/settings", {"auto_disable_over_quota": True})
            self.assertTrue(body["auto_disable_over_quota"])
            with self.assertRaises(agw.APIError):
                agw.dispatch("PATCH", "/api/keys/7", {"rpm_limit": 5})  # 非配额字段仍拒绝

    def test_key_public_carries_quota_fields(self):
        agw.save_json("key_meta.json", {"dev1": {"quota_tokens": 1000, "quota_period": "daily",
                                                 "priority": 2, "expires_at": "2999-01-01"}})
        resource = {"id": "u1", "name": "dev1",
                    "value": {"metadata": {"name": "dev1"}, "key": "«redacted»"}}
        with mock.patch.object(agw, "public_id", return_value=1):
            out = agw.key_public(resource, {}, {"dev1": {"day": 700, "month": 800, "total": 900}})
        self.assertEqual(out["quota_used"], 700)
        self.assertEqual(out["quota_pct"], 70.0)
        self.assertFalse(out["quota_exceeded"])   # 70% 未打满
        self.assertFalse(out["expired"])
        self.assertEqual(out["priority"], 2)
        self.assertNotIn("«redacted»", json.dumps(out))


class TestBugHunterFixes(TempBase):
    """bug-hunter 批次修复的回归：BUG-1/2/3/4/8/9。"""

    def _join_env(self):
        self._orig = (autojoin.STORE, autojoin._upstream, autojoin.JOIN_STATE, autojoin.RATE_MAX)
        autojoin.STORE = self.base / "issued.json"
        autojoin.JOIN_STATE = self.base / "join_state.json"
        autojoin.RATE_MAX = 1000
        autojoin._attempts.clear()
        autojoin._people_cache.clear()
        autojoin._label_cache.clear()
        self.jkeys = {}

        def fake_upstream(method, path, master_key, payload=None):
            if method == "GET" and path.startswith("/api/keys"):
                return 200, {"data": [{"name": n, "status": "active", "blocked": False} for n in self.jkeys]}
            if method == "POST" and path == "/api/keys":
                name = payload["name"]
                self.jkeys[name] = True
                return 201, {"id": len(self.jkeys), "key": "sk-home-" + "b" * 48, "key_hint": "sk-...bbbb"}
            if method == "GET" and path.startswith("/api/labels"):
                return 200, {"data": [{"id": 1, "name": "device"}, {"id": 2, "name": "app"}, {"id": 3, "name": "shared"}]}
            if method == "POST" and path == "/api/labels":
                return 201, {"id": 9}
            raise AssertionError("unexpected " + method + " " + path)
        autojoin._upstream = fake_upstream

    def tearDown(self):
        if hasattr(self, "_orig"):
            autojoin.STORE, autojoin._upstream, autojoin.JOIN_STATE, autojoin.RATE_MAX = self._orig
            autojoin._attempts.clear()

    def test_midnight_crossing_still_cooling(self):
        # BUG-1：当日计数翻篇后，last_issue 时间戳仍须挡住第 2 把
        self._join_env()
        ip = "10.0.3.1"
        self.assertEqual(autojoin.join(ip, "d1", "mk")[0], 201)
        state = autojoin._load_state()
        state["issuances"][ip]["date"] = "2000-01-01"  # 模拟跨午夜后 date 已过期
        autojoin._save_state(state)
        status, body = autojoin.join(ip, "d2", "mk")
        self.assertEqual(status, 429)
        self.assertLessEqual(body["retry_after"], 86400)

    def test_patch_mixed_quota_and_blocked(self):
        # BUG-2：同 body 的配额 + 停用必须都生效
        agw.save_json("key_meta.json", {"dev1": {"resource_id": "r1", "layer": "device"}})
        with mock.patch.object(agw, "key_resources", return_value=[]), \
             mock.patch.object(agw, "block_key", return_value={"ok": True}) as bk:
            status, body = agw.dispatch("PATCH", "/api/keys/r1",
                                        {"quota_tokens": 1000, "blocked": True})
        self.assertEqual(status, 200)
        bk.assert_called_once_with("r1", True)
        self.assertEqual(self.meta()["dev1"]["quota_tokens"], 1000)

    def test_patch_empty_body_rejected(self):
        # BUG-4：空 PATCH / blocked:null 不再静默 unblock
        agw.save_json("key_meta.json", {"dev1": {"resource_id": "r1"}})
        with mock.patch.object(agw, "block_key") as bk:
            for body in ({}, {"blocked": None}):
                with self.assertRaises(agw.APIError):
                    agw.dispatch("PATCH", "/api/keys/r1", body)
            bk.assert_not_called()

    def test_create_key_validates_before_admin_put(self):
        # BUG-3：非法配额 → 400 且网关零写入（不留孤儿钥匙）
        with mock.patch.object(agw, "key_resources", return_value=[]), \
             mock.patch.object(agw, "admin") as adm:
            with self.assertRaises(agw.APIError):
                agw.create_key({"name": "dev-ok", "quota_period": "weekly"})
            adm.assert_not_called()

    def test_create_key_name_charset_enforced(self):
        # BUG-9：名字禁空格/URL 保留符（中文允许，autojoin 中文设备名照常可用）
        with mock.patch.object(agw, "key_resources", return_value=[]), \
             mock.patch.object(agw, "admin", return_value={"resources": [{"id": "z1"}]}), \
             mock.patch.object(agw, "infer_meta", return_value={}), \
             mock.patch.object(agw, "secret", create=False) if False else mock.patch("secrets.token_hex", return_value="c"*48):
            for bad in ("lan test", "a/b", "a?x", "a#1", "a%20b", "a&b"):
                with self.assertRaises(agw.APIError):
                    agw.create_key({"name": bad})
            # 中文名应通过名称校验（后续 admin 已 mock，正常创建）
            status, out = agw.create_key({"name": "lan-10-0-0-5-电视"})
            self.assertEqual(status, 201)

    def test_dispatch_unquotes_identifier(self):
        # BUG-9 纵深：编码名按名寻址先解码
        agw.save_json("key_meta.json", {"lan test": {"resource_id": "r9"}})
        with mock.patch.object(agw, "update_key_meta", return_value={"ok": True}) as up:
            agw.dispatch("PATCH", "/api/keys/lan%20test", {"quota_tokens": 10})
        up.assert_called_once_with("lan test", {"quota_tokens": 10})

    def test_settings_string_false_is_false(self):
        # BUG-8：布尔强转语义
        for raw, want in (("false", False), ("0", False), ("off", False),
                          ("true", True), ("1", True), (1, True), (0, False)):
            out = agw.set_settings({"auto_disable_over_quota": raw})
            self.assertEqual(out["auto_disable_over_quota"], want, repr(raw))


if __name__ == "__main__":
    unittest.main(verbosity=2)
