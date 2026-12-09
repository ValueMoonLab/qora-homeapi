import html
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, parse_qs
from urllib.request import Request, urlopen

import autojoin
import envfile

envfile.load_env()

HOST = os.environ.get("HOMEAPI_BIND", "0.0.0.0")
PORT = int(os.environ.get("HOMEAPI_PORT", "8081"))
PORTAL_PORT = int(os.environ.get("HOMEAPI_PORTAL_PORT", "80"))
UPSTREAM = os.environ.get("HOMEAPI_UPSTREAM", "http://127.0.0.1:4003")
PUBLIC_URL = os.environ.get("HOMEAPI_PUBLIC_URL", "").rstrip("/")
KEY_FILE = envfile.path_from_env("HOMEAPI_MASTER_KEY_FILE", Path.home() / ".homeapi" / "master_key.txt")
INDEX_FILE = Path(__file__).with_name("index.html")
HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade", "host", "content-length",
}
MAX_BODY = 8 * 1024 * 1024


def load_master_key():
    key = KEY_FILE.read_text(encoding="utf-8-sig").strip()
    if not key:
        raise RuntimeError("MASTER_KEY 文件为空")
    return key


def protect_master_key(value, master_key):
    if isinstance(value, str):
        return value.replace(master_key, "[已隐藏]")
    if isinstance(value, list):
        return [protect_master_key(item, master_key) for item in value]
    if isinstance(value, dict):
        return {name: protect_master_key(item, master_key) for name, item in value.items()}
    return value


class HomeAPIHandler(BaseHTTPRequestHandler):
    server_version = "HomeAPI/1.0"

    def do_GET(self):
        self.handle_request()

    def do_HEAD(self):
        self.handle_request()

    def do_POST(self):
        self.handle_request()

    def do_PUT(self):
        self.handle_request()

    def do_PATCH(self):
        self.handle_request()

    def do_DELETE(self):
        self.handle_request()

    def do_OPTIONS(self):
        self.handle_request()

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

    def serve_index(self):
        try:
            body = INDEX_FILE.read_bytes()
        except OSError:
            self.send_json(500, {"error": "面板文件读取失败，请检查 index.html。"})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def proxy(self, path):
        if self.headers.get("Transfer-Encoding"):
            self.send_json(411, {"error": "不支持分块传输的请求体。"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0:
                raise ValueError
        except ValueError:
            self.send_json(400, {"error": "请求长度无效。"})
            return
        if length > MAX_BODY:
            self.send_json(413, {"error": "请求体过大。"})
            return
        body = self.rfile.read(length) if length else None
        headers = {
            name: value for name, value in self.headers.items()
            if name.lower() not in HOP_HEADERS
            and name.lower() not in ("authorization", "accept-encoding")
        }
        headers["Accept-Encoding"] = "identity"
        headers["Authorization"] = f"Bearer {self.server.master_key}"
        request = Request(
            UPSTREAM + path,
            data=body,
            headers=headers,
            method=self.command,
        )
        try:
            response = urlopen(request, timeout=60)
        except HTTPError as error:
            response = error
        except (URLError, TimeoutError, OSError):
            self.send_json(502, {"error": "暂时无法连接家庭模型服务，请稍后重试。"})
            return

        with response:
            raw = response.read()
            status = response.status
            if self.command == "HEAD":
                self.send_json(status, {})
                return
            try:
                payload = protect_master_key(json.loads(raw), self.server.master_key)
            except (json.JSONDecodeError, UnicodeDecodeError):
                text = raw.decode("utf-8", errors="replace")
                payload = {
                    "error": "后端返回了无法识别的响应。" if response.status >= 400 else "请求已完成。",
                    "status": response.status,
                    "detail": protect_master_key(text[:4000], self.server.master_key),
                }
                if response.status < 400:
                    status = 502
            self.send_json(status, payload)

    def serve_join_page(self):
        body = JOIN_PAGE.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def handle_join(self):
        ip = self.client_address[0]
        if self.command == "GET":
            self.serve_join_page()
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0 or length > MAX_BODY:
                raise ValueError
            raw = self.rfile.read(length) if length else b"{}"
            req = json.loads(raw or b"{}")
            if not isinstance(req, dict):
                raise ValueError
        except (ValueError, json.JSONDecodeError):
            self.send_json(400, {"error": "请求体必须是 JSON。"})
            return
        status, payload = autojoin.join(ip, req.get("device", ""), self.server.master_key,
                                        person=req.get("person"), layer=req.get("layer"),
                                        app=req.get("app"))
        self.send_json(status, payload)

    def handle_request(self):
        parsed = urlsplit(self.path)
        # Captive portal 探测应答：手机连 WiFi 时系统自动探测这些路径，
        # 返回非预期内容 → 系统判定"需要登录" → 自动弹出领取页。
        probe_paths = ("/generate_204", "/gen_204", "/generate204",
                       "/hotspot-detect.html", "/library/test/success.html",
                       "/success.txt", "/canonical.html", "/redirect",
                       "/ncsi.txt", "/connecttest.txt", "/fwlink/")
        if parsed.path in probe_paths or parsed.path.startswith("/connecttest"):
            body = portal_page(self.headers.get("Host")).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        elif parsed.path == "/":
            self.serve_index()
        elif parsed.path in ("/join", "/join/"):
            self.handle_join()
        elif parsed.path in ("/api/lan/devices", "/api/lan/devices/"):
            import lan_devices
            self.send_json(200, lan_devices.get_devices())
        elif parsed.path.startswith("/api/"):
            path = parsed.path
            if parsed.query:
                path += "?" + parsed.query
            self.proxy(path)
        else:
            self.send_json(404, {"error": "没有找到这个页面。"})


JOIN_PAGE = """<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>🏠 领取家庭 API 钥匙</title><style>
body{background:#0c110e;color:#dce7df;font-family:system-ui,"Microsoft YaHei",sans-serif;
max-width:640px;margin:40px auto;padding:0 20px}
h1{font-size:22px}input{width:100%;padding:12px;border-radius:8px;border:1px solid #314039;
background:#141a16;color:#dce7df;font-size:16px;box-sizing:border-box}
button{margin-top:12px;width:100%;padding:12px;border:0;border-radius:8px;background:#72e2a2;
color:#0c110e;font-size:16px;font-weight:600;cursor:pointer}
pre{background:#141a16;border:1px solid #314039;border-radius:8px;padding:14px;
white-space:pre-wrap;word-break:break-all;font-size:13px}
.hint{color:#8fa398;font-size:13px}</style></head><body>
<h1>🏠 Home API · 领取设备钥匙</h1>
<p class="hint">三层模型：家庭成员 → 设备 → 应用/智能体；共用设备不挂成员。</p>
<input id="dev" placeholder="设备名（如：小米手机 / 客厅电视）">
<input id="person" placeholder="家庭成员（如：男主人 / 女主人 / 孩子；共用设备留空）" style="margin-top:10px">
<input id="app" placeholder="应用/智能体名（如：Qoder / 小月月；可留空）" style="margin-top:10px">
<button onclick="claim()">领取钥匙</button>
<pre id="out">等待领取…</pre>
<script>
async function claim(){
 const out=document.getElementById('out');out.textContent='发放中…';
 const person=document.getElementById('person').value.trim();
 const app=document.getElementById('app').value.trim();
 const layer=person?'app':(app?'app':'device');
 try{
  const r=await fetch('/join',{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({device:document.getElementById('dev').value,
    person:person||null, app:app||null, layer:person?layer:'device'})});
  const j=await r.json();
  out.textContent=r.ok?('归属: '+(j.person?j.person+'（成员）':'家庭共用')+'\\n接口地址: '+j.base_url+'\\nAPI Key: '+j.api_key+'\\n模型: '+j.models.join(', ')
   +'\\n\\n'+(j.reused?'（这是你之前领过的钥匙）':'（新钥匙，请保存）')):('领取失败: '+(j.error||r.status));
 }catch(e){out.textContent='网络错误: '+e}
}
const qs=new URLSearchParams(location.search);
if(qs.get('device'))document.getElementById('dev').value=qs.get('device');
if(qs.get('person'))document.getElementById('person').value=qs.get('person');
</script></body></html>"""


PORTAL_TEMPLATE = """<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="0;url=__JOIN_URL__">
<title>🏠 家庭 AI 已备好</title><style>
body{background:#0c110e;color:#dce7df;font-family:system-ui,"Microsoft YaHei",sans-serif;
text-align:center;padding-top:80px}a{color:#72e2a2;font-size:18px}</style></head><body>
<h1>🏠 家庭 AI 已备好 · Home API is ready</h1>
<p>正在打开领取页…</p>
<p><a href="__JOIN_URL__">点这里领取设备钥匙</a></p>
</body></html>"""


def join_url(host_header=None):
    if PUBLIC_URL:
        return PUBLIC_URL + "/join"
    value = (host_header or "").strip()
    if value.startswith("["):
        host = value[1:value.index("]")] if "]" in value else ""
    elif value.count(":") == 1:
        host = value.split(":", 1)[0]
    else:
        host = value
    host = host or "127.0.0.1"
    if ":" in host:
        host = "[" + host + "]"
    return f"http://{host}:{PORT}/join"


def portal_page(host_header=None):
    return PORTAL_TEMPLATE.replace("__JOIN_URL__", html.escape(join_url(host_header), quote=True))


def main():
    try:
        master_key = load_master_key()
        index = INDEX_FILE.read_text(encoding="utf-8")
    except (OSError, RuntimeError) as error:
        print(f"HomeAPI 启动失败：{error}", file=sys.stderr)
        return 1
    server = ThreadingHTTPServer((HOST, PORT), HomeAPIHandler)
    server.daemon_threads = True
    server.master_key = master_key
    # 门户端口：与面板同进程同 Handler，探测路径直接应答门户页。
    # 绑定失败（被占用/无权限）只警告，不影响面板主服务。
    portal = None
    if PORTAL_PORT > 0:
        try:
            portal = ThreadingHTTPServer((HOST, PORTAL_PORT), HomeAPIHandler)
            portal.daemon_threads = True
            portal.master_key = master_key
            threading.Thread(target=portal.serve_forever, daemon=True).start()
            print("HOMEAPI_PORTAL80_READY", flush=True)
        except OSError as error:
            print(f"警告：门户端口 {PORTAL_PORT} 未启动（{error}），面板 {PORT} 不受影响", file=sys.stderr)
    del index, master_key
    print(f"HOMEAPI_PANEL_READY http://{HOST}:{PORT}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
