# -*- coding: utf-8 -*-
"""iPadMirror - Windows 端近实时 iPad 镜像与操控（QtScrcpy 风格）。

设备端：TrollStore 永久签名的 WebDriverAgent Runner（ldid 假签，免 7 天重签）
电脑端：pymobiledevice3 挂载 DDI + usbmux 端口转发 + 启动 xcuitest +
        本地 MJPEG 画面流 + 浏览器操作台（鼠标/快捷键映射到 WDA 手势）

启动：python server.py  然后浏览器打开 http://127.0.0.1:8766
"""
import base64
import io
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests
from PIL import Image

WDA_BUNDLE = "com.facebook.WebDriverAgentRunner.xctrunner"
LOCAL_WDA_PORT = 8100
WEB_PORT = 8766
ROOT = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(ROOT, "logs")
os.makedirs(LOG_DIR, exist_ok=True)


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


class Bridge:
    """管理 WDA 连接、抓帧与手势转发。"""

    def __init__(self):
        self.lock = threading.RLock()
        self.session = requests.Session()
        self.base = f"http://127.0.0.1:{LOCAL_WDA_PORT}"
        self.session_id = None
        self.win_w, self.win_h = 768, 1024
        self.rotation = 0            # 顺时针显示角度：0/90/180/270
        self.target_fps = 8.0
        self.latest_jpeg = None
        self.latest_time = 0.0
        self.frame_count = 0
        self.fps = 0.0
        self.latency_ms = 0
        self.connected = False
        self.status_text = "初始化中"
        self.procs = []
        self.running = True
        self._fps_t0 = time.time()
        self._fps_n0 = 0
        self._last_hash = None

    # ---------- 设备侧启动 ----------

    def _run(self, args, timeout=60, check=False):
        try:
            return subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        except Exception as e:
            log(f"命令失败 {args[:3]}: {e}")
            return None

    def _start_child(self, name, args):
        logf = open(os.path.join(LOG_DIR, name + ".log"), "ab")
        p = subprocess.Popen(args, stdout=logf, stderr=subprocess.STDOUT)
        self.procs.append((name, p, logf))
        log(f"启动子进程 {name} pid={p.pid}")
        return p

    def _stop_children(self):
        for name, p, logf in self.procs:
            try:
                p.terminate()
                p.wait(timeout=3)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
            try:
                logf.close()
            except Exception:
                pass
        self.procs.clear()

    def _wda_alive(self):
        try:
            r = self.session.get(self.base + "/status", timeout=1.5)
            return r.status_code == 200 and "status" in r.json()
        except Exception:
            return False

    def _wda_installed(self):
        r = self._run([sys.executable, "-m", "pymobiledevice3", "developer", "dvt", "applist"], timeout=40)
        if not r or r.returncode != 0:
            return True  # 无法确认时不阻断
        try:
            apps = json.loads(r.stdout)
            return any(x.get("CFBundleIdentifier") == WDA_BUNDLE for x in apps if isinstance(x, dict))
        except Exception:
            return True

    def _ensure_mount(self):
        r = self._run([sys.executable, "-m", "pymobiledevice3", "mounter", "auto-mount"], timeout=90)
        if r and r.returncode == 0:
            log("DeveloperDiskImage 已就绪")
        else:
            log("DDI 挂载返回异常（若已挂载可忽略）: " + ((r.stderr or r.stdout or "")[-180:] if r else "none"))

    def connect(self):
        with self.lock:
            self.status_text = "连接中"
            self._stop_children()
            self.session_id = None
            self.connected = False
            self._ensure_mount()

            if not self._wda_installed():
                self.status_text = "请先扫码安装 WDA Runner（TrollStore），装完点「重连」"
                log(self.status_text)
                return False

            # 端口转发（如已有可用转发则复用）
            if not self._wda_alive():
                self._start_child("usbmux-forward", [
                    sys.executable, "-m", "pymobiledevice3", "usbmux", "forward",
                    str(LOCAL_WDA_PORT), str(LOCAL_WDA_PORT), "--serial", self._udid(),
                ])
                time.sleep(1.5)

            if not self._wda_alive():
                self.status_text = "启动 WDA 运行环境"
                self._start_child("wda-xctest", [
                    sys.executable, "-m", "pymobiledevice3", "developer", "dvt",
                    "xcuitest", WDA_BUNDLE,
                ])
                deadline = time.time() + 75
                while time.time() < deadline:
                    if self._wda_alive():
                        break
                    time.sleep(1.5)
                else:
                    self.status_text = "WDA 未响应，请确认已用 TrollStore 安装 WDA Runner"
                    log(self.status_text)
                    return False

            # 创建 WDA session
            payload = {"capabilities": {"alwaysMatch": {}}, "desiredCapabilities": {}}
            r = self.session.post(self.base + "/session", json=payload, timeout=15)
            data = r.json()
            sid = data.get("sessionId") or (data.get("value") or {}).get("sessionId")
            if not sid:
                self.status_text = "WDA session 创建失败: " + str(data)[:160]
                log(self.status_text)
                return False
            self.session_id = sid
            try:
                sz = self.session.get(f"{self.base}/session/{sid}/window/size", timeout=5).json().get("value", {})
                self.win_w, self.win_h = int(sz.get("width", 768)), int(sz.get("height", 1024))
            except Exception:
                pass
            self.connected = True
            self.status_text = f"已连接 · {self.win_w}×{self.win_h} pt"
            log(self.status_text + f" session={sid[:8]}")
            return True

    @staticmethod
    def _udid():
        r = subprocess.run([sys.executable, "-m", "pymobiledevice3", "usbmux", "list"],
                           capture_output=True, text=True, timeout=20)
        try:
            d = json.loads(r.stdout)
            if isinstance(d, list) and d:
                return d[0].get("UniqueDeviceID") or d[0].get("Identifier") or ""
        except Exception:
            pass
        return ""

    # ---------- 请求封装 ----------

    def _post(self, path, payload):
        if not self.session_id:
            raise RuntimeError("WDA 尚未连接")
        r = self.session.post(f"{self.base}/session/{self.session_id}{path}", json=payload, timeout=8)
        d = r.json()
        if d.get("status") not in (None, 0, "0"):
            raise RuntimeError(str(d.get("value"))[:180])
        return d

    def capture(self):
        t0 = time.time()
        r = self.session.get(self.base + "/screenshot", timeout=10)
        b64 = r.json()["value"]
        im = Image.open(io.BytesIO(base64.b64decode(b64))).convert("RGB")
        if self.rotation:
            im = im.rotate(-self.rotation, expand=True)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=82, optimize=False)
        jpeg = buf.getvalue()
        self.latency_ms = int((time.time() - t0) * 1000)
        return jpeg

    def frame_loop(self):
        while self.running:
            if not self.connected:
                time.sleep(0.5)
                continue
            try:
                jpeg = self.capture()
                h = hash(jpeg)
                if h != self._last_hash:
                    self._last_hash = h
                    with self.lock:
                        self.latest_jpeg = jpeg
                        self.latest_time = time.time()
                    self.frame_count += 1
                    now = time.time()
                    if now - self._fps_t0 >= 1.0:
                        self.fps = round((self.frame_count - self._fps_n0) / (now - self._fps_t0), 1)
                        self._fps_t0, self._fps_n0 = now, self.frame_count
            except Exception as e:
                self.connected = False
                self.status_text = "画面中断: " + str(e)[:100]
                log(self.status_text)
            interval = 1.0 / max(1.0, self.target_fps)
            time.sleep(max(0.02, interval - self.latency_ms / 1000.0))

    # ---------- 坐标映射与手势 ----------

    def _map(self, u, v):
        """显示图归一化坐标 (u,v) -> WDA 逻辑点坐标（逆旋转）。"""
        r = self.rotation
        if r == 90:
            u, v = v, 1.0 - u
        elif r == 180:
            u, v = 1.0 - u, 1.0 - v
        elif r == 270:
            u, v = 1.0 - v, u
        return int(max(0, min(1, u)) * self.win_w), int(max(0, min(1, v)) * self.win_h)

    def tap(self, u, v):
        x, y = self._map(u, v)
        self._post("/wda/tap", {"x": x, "y": y})
        return x, y

    def swipe(self, u1, v1, u2, v2, duration=0.25):
        x1, y1 = self._map(u1, v1)
        x2, y2 = self._map(u2, v2)
        self._post("/wda/dragfromtoforduration", {
            "fromX": x1, "fromY": y1, "toX": x2, "toY": y2, "duration": duration,
        })
        return x1, y1, x2, y2

    def button(self, name):
        if name == "home":
            try:
                self._post("/wda/pressButton", {"name": "home"})
                return
            except Exception:
                return self.session.post(self.base + "/wda/homescreen", json={}, timeout=8)
        return self._post("/wda/pressButton", {"name": name})

    def keys(self, text):
        return self._post("/wda/keys", {"value": list(text)})


BRIDGE = Bridge()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            return self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        if self.path == "/status":
            with BRIDGE.lock:
                return self._json({
                    "connected": BRIDGE.connected,
                    "status": BRIDGE.status_text,
                    "fps": BRIDGE.fps,
                    "latency_ms": BRIDGE.latency_ms,
                    "rotation": BRIDGE.rotation,
                    "window": [BRIDGE.win_w, BRIDGE.win_h],
                    "frame_age": round(time.time() - BRIDGE.latest_time, 2) if BRIDGE.latest_time else -1,
                })
        if self.path == "/stream":
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            last = None
            last_sent = 0
            try:
                while BRIDGE.running:
                    cur = BRIDGE.latest_jpeg
                    now = time.time()
                    if cur and (cur is not last or now - last_sent > 0.4):
                        chunk = (b"--frame\r\nContent-Type: image/jpeg\r\n"
                                 + f"Content-Length: {len(cur)}\r\n\r\n".encode()
                                 + cur + b"\r\n")
                        self.wfile.write(chunk)
                        self.wfile.flush()
                        last, last_sent = cur, now
                    else:
                        time.sleep(0.03)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return
        if self.path == "/snapshot":
            with BRIDGE.lock:
                data = BRIDGE.latest_jpeg
            if not data:
                return self._json({"error": "暂无画面"}, 404)
            return self._send(200, data, "image/jpeg")
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        if self.path != "/action":
            return self._json({"error": "not found"}, 404)
        try:
            n = int(self.headers.get("Content-Length", 0))
            req = json.loads(self.rfile.read(n).decode("utf-8"))
            typ = req.get("type")
            with BRIDGE.lock:
                if typ == "tap":
                    res = BRIDGE.tap(float(req["u"]), float(req["v"]))
                elif typ == "swipe":
                    res = BRIDGE.swipe(float(req["u1"]), float(req["v1"]),
                                       float(req["u2"]), float(req["v2"]),
                                       float(req.get("duration", 0.25)))
                elif typ == "button":
                    BRIDGE.button(req["name"])
                    res = "ok"
                elif typ == "keys":
                    BRIDGE.keys(req["text"])
                    res = "ok"
                elif typ == "rotate":
                    BRIDGE.rotation = (BRIDGE.rotation + int(req.get("delta", 90))) % 360
                    BRIDGE._last_hash = None
                    res = {"rotation": BRIDGE.rotation}
                elif typ == "fps":
                    BRIDGE.target_fps = max(1.0, min(20.0, float(req["value"])))
                    res = {"fps_target": BRIDGE.target_fps}
                elif typ == "reconnect":
                    res = {"ok": BRIDGE.connect()}
                else:
                    return self._json({"error": "unknown action"}, 400)
            return self._json({"ok": True, "result": res})
        except Exception as e:
            return self._json({"ok": False, "error": str(e)[:200]}, 500)


PAGE = r"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>iPadMirror · 实时镜像操控</title>
<style>
:root{--bg:#12151b;--panel:#1c2029;--line:#2c3240;--text:#e8ecf4;--muted:#98a2b3;--accent:#0a84ff;--ok:#30d158;--err:#ff453a}
*{box-sizing:border-box}html,body{margin:0;height:100%;background:var(--bg);color:var(--text);font:14px/1.4 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;overflow:hidden}
.bar{height:52px;background:var(--panel);border-bottom:1px solid var(--line);display:flex;align-items:center;gap:8px;padding:0 14px}
.title{font-weight:700;font-size:15px;letter-spacing:.3px;margin-right:12px;white-space:nowrap}
.dot{width:9px;height:9px;border-radius:50%;background:var(--err);display:inline-block;margin-right:6px;box-shadow:0 0 8px currentColor}
.dot.on{background:var(--ok)}
.status{color:var(--muted);font-size:12px;white-space:nowrap;max-width:280px;overflow:hidden;text-overflow:ellipsis}
.spacer{flex:1}
button{background:#282e3b;color:var(--text);border:1px solid var(--line);border-radius:7px;padding:7px 11px;font-size:12px;cursor:pointer;white-space:nowrap}
button:hover{background:#343c4d;border-color:#465066}
button:active{transform:translateY(1px)}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff;font-weight:600}
select{background:#282e3b;color:var(--text);border:1px solid var(--line);border-radius:7px;padding:6px 8px;font-size:12px}
.metrics{color:var(--muted);font-size:12px;font-variant-numeric:tabular-nums;white-space:nowrap}
.stage{height:calc(100vh - 52px - 30px);display:flex;align-items:center;justify-content:center;padding:14px;position:relative;overflow:hidden;
 background:radial-gradient(ellipse at center,#1b202b 0%,#0d1015 100%)}
#screen{max-width:100%;max-height:100%;object-fit:contain;border-radius:12px;box-shadow:0 12px 46px rgba(0,0,0,.6);cursor:crosshair;user-select:none;-webkit-user-drag:none;touch-action:none}
.footer{height:30px;background:var(--panel);border-top:1px solid var(--line);display:flex;align-items:center;gap:18px;padding:0 14px;color:var(--muted);font-size:11px}
.hint{position:absolute;bottom:24px;left:50%;transform:translateX(-50%);background:rgba(20,24,32,.85);border:1px solid var(--line);padding:5px 12px;border-radius:20px;font-size:11px;color:var(--muted);pointer-events:none;opacity:0;transition:opacity .15s}
.hint.show{opacity:1}
</style></head><body>
<div class="bar">
  <div class="title"><span id="dot" class="dot"></span>iPadMirror</div>
  <div id="status" class="status">连接中…</div>
  <div class="spacer"></div>
  <div class="metrics" id="metrics">-- fps · -- ms</div>
  <button onclick="act('button',{name:'home'})" title="Home (H)">⌂ Home</button>
  <button onclick="act('button',{name:'lock'})" title="锁屏/唤醒">🔒 锁屏</button>
  <button onclick="act('button',{name:'volumeUp'})">🔊+</button>
  <button onclick="act('button',{name:'volumeDown'})">🔊−</button>
  <button onclick="act('rotate',{delta:90})" title="旋转画面 (R)">⟳ 旋转</button>
  <select id="fps" onchange="act('fps',{value:+this.value})" title="抓取帧率">
    <option value="5">5 fps</option><option value="8" selected>8 fps</option>
    <option value="12">12 fps</option><option value="16">16 fps</option>
  </select>
  <button onclick="saveSnap()" title="保存截图 (S)">📷 截图</button>
  <button class="primary" onclick="act('reconnect',{})">重连</button>
</div>
<div class="stage">
  <img id="screen" src="/stream" alt="iPad 画面" draggable="false">
  <div id="hint" class="hint"></div>
</div>
<div class="footer">
  <span>左键点按 / 拖动滑动 · 快捷键：H=Home · R=旋转 · S=截图</span>
  <span class="spacer"></span>
  <span id="coords">WDA 就绪后显示触控坐标</span>
</div>
<script>
const img=document.getElementById('screen'), statusEl=document.getElementById('status'),
      dot=document.getElementById('dot'), metrics=document.getElementById('metrics'),
      coords=document.getElementById('coords'), hint=document.getElementById('hint');
let down=null, hintTimer=null;
async function act(type,extra={}){
  try{
    const r=await fetch('/action',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({type,...extra})});
    const d=await r.json();
    if(!d.ok) showHint('操作失败: '+d.error);
    else if(extra.u!==undefined||extra.u1!==undefined) coords.textContent='触控点: '+JSON.stringify(d.result);
    return d;
  }catch(e){showHint('连接异常: '+e.message);return null}
}
function showHint(t){hint.textContent=t;hint.classList.add('show');clearTimeout(hintTimer);hintTimer=setTimeout(()=>hint.classList.remove('show'),1600)}
function norm(e){const r=img.getBoundingClientRect();return {u:Math.max(0,Math.min(1,(e.clientX-r.left)/r.width)),v:Math.max(0,Math.min(1,(e.clientY-r.top)/r.height))}}
img.addEventListener('pointerdown',e=>{if(e.button!==0)return;img.setPointerCapture(e.pointerId);down={...norm(e),t:performance.now()}});
img.addEventListener('pointerup',e=>{
  if(!down)return;const p=norm(e),dt=(performance.now()-down.t)/1000;
  const dist=Math.hypot(p.u-down.u,p.v-down.v);
  if(dist>0.018) act('swipe',{u1:down.u,v1:down.v,u2:p.u,v2:p.v,duration:Math.min(0.6,Math.max(0.12,dt))});
  else act('tap',{u:p.u,v:p.v});
  down=null;
});
function saveSnap(){const a=document.createElement('a');a.href='/snapshot?t='+Date.now();a.download='ipad_'+Date.now()+'.jpg';a.click();showHint('已保存截图')}
document.addEventListener('keydown',e=>{
  if(e.target.tagName==='INPUT'||e.target.tagName==='SELECT')return;
  const k=e.key.toLowerCase();
  if(k==='h')act('button',{name:'home'});
  else if(k==='r')act('rotate',{delta:90});
  else if(k==='s')saveSnap();
  else if(k.length===1||k==='enter'||k==='backspace')act('keys',{text:e.key});
});
setInterval(async()=>{try{const d=await(await fetch('/status')).json();
  dot.className='dot'+(d.connected?' on':'');statusEl.textContent=d.status;
  metrics.textContent=d.connected?`${d.fps} fps · ${d.latency_ms} ms`:'未连接';
}catch(e){dot.className='dot';statusEl.textContent='服务异常'}},1000);
</script></body></html>"""


def main():
    log("iPadMirror 启动中…")
    t = threading.Thread(target=BRIDGE.frame_loop, daemon=True)
    t.start()
    if BRIDGE.connect():
        # 首帧立即预热
        try:
            BRIDGE.latest_jpeg = BRIDGE.capture()
            BRIDGE.latest_time = time.time()
        except Exception as e:
            log("首帧预热失败: " + str(e)[:120])
    else:
        log("WDA 未就绪；服务仍会启动，可在界面点「重连」后再试。")
    srv = ThreadingHTTPServer(("127.0.0.1", WEB_PORT), Handler)
    log(f"操作台已就绪：http://127.0.0.1:{WEB_PORT}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        BRIDGE.running = False
        BRIDGE._stop_children()
        srv.server_close()


if __name__ == "__main__":
    main()
