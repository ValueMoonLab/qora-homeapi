"""局域网在网设备探测：读路由器 dnsmasq 租约，缓存 30s，失败回退上次结果。

数据源：SSH 到主路由 cat /tmp/dhcp.leases（行格式：expiry MAC IP 主机名 clientid）。
HOMEAPI_ROUTER 可覆盖路由器地址；HOMEAPI_LEASES_FILE 指向本地文件可完全脱机测试。
分类：按主机名/MAC 猜类型（手机/电脑/平板/电视/其他），IoT 名称归入 other 折叠显示。
"""
import ipaddress
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path

ROUTER = os.environ.get("HOMEAPI_ROUTER", "10.0.0.1")
LEASES_FILE = os.environ.get("HOMEAPI_LEASES_FILE", "")
CACHE_TTL = 30.0
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=3",
            "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null"]

_PHONE = re.compile(r"iphone|pixel|oneplus|honor|redmi[- ]?\d|mi[\s-]?1[0-9]|mi[\s-]?9|note\s?\d|xiaomi[- ]?\d|galaxy|find\s?x|mate\s?\d|p\s?ura|iqoo|vivo|x200|k70|k60", re.I)
_PC = re.compile(r"pc|laptop|workstation|desktop|windows|macbook|mac-|mac mini|imac|thinkpad|xps|zbook", re.I)
_TABLET = re.compile(r"pad|tab\b|tablet|ipad|matte|xiaoxin", re.I)
_TV = re.compile(r"tv|mi\s?box|bevel|le[\s-]?tv|xiaomi\s?elixiao|doctorcu|shield|fire[- ]?tv|rockchip", re.I)
_BRAND = re.compile(r"xiaomi|redmi|huawei|honor|apple|samsung|oppo|vivo|oneplus|realme|lenovo|asus|dell|hp\b|legion|mac", re.I)
_MAC_VENDORS = {"00:86:a6": "TV", "3c:bd:7e": "TV", "60:be:a5": "手机", "20:82:0e": "设备",
                "d8:fb:62": "设备", "f4:17:f8": "设备", "08:66:3a": "设备"}

_LOCK = threading.Lock()
_cache = {"ts": 0.0, "data": None}


def _guess_type(name, hostname, mac):
    blob = f"{name} {hostname}"
    if _TV.search(blob) or "elixiao" in hostname.lower():
        return "tv"
    if _TABLET.search(blob):
        return "tablet"
    if _PHONE.search(blob):
        return "phone"
    if _PC.search(blob):
        return "computer"
    vendor = _MAC_VENDORS.get((mac or "").lower()[:8], "")
    if vendor:
        return {"TV": "tv", "手机": "phone"}.get(vendor, "other")
    return "other"


def _pretty_name(hostname, ip, mtype):
    host = (hostname or "").strip()
    if host and host != "*":
        return host[:32]
    label = {"phone": "手机", "computer": "电脑", "tablet": "平板", "tv": "电视"}.get(mtype, "设备")
    return f"{label}-{ip.split('.')[-1]}"


def _parse_leases(text):
    out = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        try:
            expiry, mac, ip = parts[0], parts[1], parts[2]
        except IndexError:
            continue
        hostname = parts[3] if len(parts) > 3 else ""
        cand = parts[4] if len(parts) > 4 else ""
        # dnsmasq 第5列是 DHCP client-id（如 01:mac），不是名字
        name = "" if re.match(r"^[0-9a-f]{2}(:[0-9a-f]{2})+$", cand, re.I) else cand
        if hostname == "*":
            hostname = ""
        # 租约表里也有静态/保留条目：expiry=0 或已过期（<now）视为离线
        try:
            if int(expiry) not in (0,) and int(expiry) < time.time():
                continue
        except ValueError:
            continue
        try:
            if not ipaddress.ip_address(ip).version == 4:
                continue
        except ValueError:
            continue
        if ip.endswith(".1") or ip.startswith("127."):
            continue
        mtype = _guess_type(name, hostname, mac)
        out.append({"ip": ip, "mac": mac.lower(), "hostname": hostname if hostname != "*" else "",
                    "name": name or _pretty_name(hostname, ip, mtype), "type": mtype})
    out.sort(key=lambda d: tuple(int(p) for p in d["ip"].split(".")))
    return out


def _fetch_raw():
    if LEASES_FILE:
        return Path(LEASES_FILE).read_text(encoding="utf-8", errors="replace")
    r = subprocess.run(["ssh", *SSH_OPTS, f"root@{ROUTER}", "cat /tmp/dhcp.leases"],
                       capture_output=True, timeout=8)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.decode("utf-8", "replace")[:200])
    return r.stdout.decode("utf-8", "replace")


def _match_keys(devices):
    """交叉 issued_keys.json：给每台设备标注已领钥匙。"""
    try:
        store = json.loads(Path(__file__).with_name("issued_keys.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        store = {}
    by_ip = {}
    for name, rec in store.items():
        ip = rec.get("ip") or ""
        if ip:
            by_ip.setdefault(ip, []).append(name)
    for d in devices:
        d["keys"] = len(by_ip.get(d["ip"], []))
    return devices


def get_devices():
    now = time.time()
    with _LOCK:
        if _cache["data"] is not None and now - _cache["ts"] < CACHE_TTL:
            return _cache["data"]
    try:
        devices = _match_keys(_parse_leases(_fetch_raw()))
        result = {"ok": True, "updated": now, "devices": devices, "error": ""}
    except Exception as exc:  # 网络/SSH 抖动：回退旧缓存继续显示
        with _LOCK:
            stale = _cache["data"]
        if stale and stale.get("devices") is not None:
            result = {"ok": True, "updated": stale["updated"], "devices": stale["devices"],
                      "error": f"stale:{type(exc).__name__}", "stale": True}
        else:
            result = {"ok": False, "updated": now, "devices": [], "error": f"{type(exc).__name__}: {exc}"[:200]}
    with _LOCK:
        _cache["data"] = result
        if not result.get("stale"):
            _cache["ts"] = now
    return result
