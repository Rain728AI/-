# -*- coding: utf-8 -*-
"""星图启动器：一个页面管理多个笔记库。

用法：双击 启动器.bat（或 python launcher.py）。
 already running -> 直接打开页面退出；否则自己起在 8765 端口。
每个笔记库 = 一个命名的文件夹 + 一个固定端口；点「启动」就拉起 serve.py，
之后一直跑着，切换库 = 切浏览器标签，不重新加载。
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import http.server

HERE = os.path.dirname(os.path.abspath(__file__))
LIBS = os.path.join(HERE, "libraries.json")
LAUNCH_PORT = 8765


def load_libs():
    try:
        with open(LIBS, encoding="utf-8") as f:
            libs = json.load(f).get("libraries", [])
    except Exception:
        libs = []
    # 相对路径按程序所在目录解析：发布包里写的就是 "demo-notes"，
    #   换台机器、换个位置都不用改文件
    for l in libs:
        r = (l.get("root") or "").strip()
        if r and not os.path.isabs(r):
            l["root"] = os.path.normpath(os.path.join(HERE, r))
    if not libs:
        # 第一次运行（或 libraries.json 被删）：先给一个示例库，别让人对着空页面
        demo = os.path.join(HERE, "demo-notes")
        if os.path.isdir(demo):
            libs = [{"name": "示例库", "root": demo, "port": 8777}]
    return libs


def save_libs(libs):
    with open(LIBS, "w", encoding="utf-8") as f:
        json.dump({"libraries": libs}, f, ensure_ascii=False, indent=1)


def norm(p):
    return os.path.normcase(os.path.normpath(os.path.abspath(p)))


def probe(port):
    """这个端口上现在的星图状态。返回 (status, pid, root)"""
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/api/version" % port,
                                    timeout=0.4) as r:
            d = json.loads(r.read().decode("utf-8"))
        if d.get("app") == "xingtu":
            return "xingtu", d.get("pid", 0), d.get("root", "")
        return "other", 0, ""
    except Exception:
        pass
    # 有东西在听但不是星图（连得上 HTTP 与否不重要，探测 TCP 即可）
    s = socket.socket()
    s.settimeout(0.2)
    try:
        s.connect(("127.0.0.1", port))
        return "other", 0, ""
    except OSError:
        return "free", 0, ""
    finally:
        s.close()


def status_of(lib):
    st, pid, root = probe(lib["port"])
    if st == "xingtu" and norm(root) == norm(lib["root"]):
        return {"state": "running", "pid": pid}
    if st == "xingtu":
        return {"state": "port-other-lib", "pid": pid}
    if st == "other":
        return {"state": "port-busy"}
    return {"state": "stopped"}


def spawn(root, port):
    log = open(os.path.join(HERE, "_cache", "serve-%d.log" % port), "ab")
    return subprocess.Popen(
        [sys.executable, os.path.join(HERE, "serve.py"),
         "--root", root, "--port", str(port), "--multi"],
        cwd=HERE, stdout=log, stderr=subprocess.STDOUT)


def io_open_page():
    with open(os.path.join(HERE, "launcher.html"), encoding="utf-8") as f:
        return f.read()


def page_build():
    """页面版本的指纹：改过 launcher.html，指纹就变。
    用它判断 8765 上那个启动器是不是旧版（旧版进程把页面读进内存，改了文件它也不知道）。"""
    p = os.path.join(HERE, "launcher.html")
    try:
        st = os.stat(p)
        return "%d-%d" % (int(st.st_mtime), st.st_size)
    except OSError:
        return "0-0"


def pid_on_port(port):
    """谁在监听这个端口（Windows: netstat -ano）"""
    try:
        out = subprocess.run(["netstat", "-ano"], capture_output=True,
                             text=True, encoding="utf-8", errors="ignore").stdout
    except Exception:
        return 0
    key = "127.0.0.1:%d " % port
    for line in out.splitlines():
        if "LISTENING" in line and key in line:
            parts = line.split()
            try:
                return int(parts[-1])
            except ValueError:
                return 0
    return 0


def looks_like_python(pid):
    try:
        out = subprocess.run(["tasklist", "/FI", "PID eq %d" % pid, "/FO", "CSV"],
                             capture_output=True, text=True,
                             encoding="utf-8", errors="ignore").stdout.lower()
    except Exception:
        return False
    return "python" in out or "py.exe" in out

class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            # 每次请求都重新读文件：改完 launcher.html 刷新一下就能看到，
            # 不用关掉这个黑窗口重开（以前读一次存内存，改了也不生效）
            try:
                body = io_open_page()
            except OSError:
                body = "<h1>launcher.html 不见了</h1>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store, must-revalidate")
            self.send_header("Content-Length", str(len(body.encode("utf-8"))))
            self.end_headers()
            self.wfile.write(body.encode("utf-8"))
            return
        if self.path == "/api/build":
            self._send(200, json.dumps({"build": page_build()}))
            return
        if self.path == "/api/libs":
            out = []
            for l in load_libs():
                st = status_of(l)
                item = dict(l)
                item.update(st)
                item["url"] = "http://127.0.0.1:%d" % l["port"]
                out.append(item)
            self._send(200, json.dumps(out, ensure_ascii=False))
            return
        self._send(404, json.dumps({"error": "not found"}))

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except Exception:
            self._send(400, json.dumps({"ok": False, "error": "请求解析失败"}))
            return
        libs = load_libs()
        root = body.get("root", "")

        if self.path == "/api/launch":
            lib = next((x for x in libs if norm(x["root"]) == norm(root)), None)
            if not lib:
                self._send(404, json.dumps({"ok": False, "error": "列表里没有这个库"}))
                return
            st = status_of(lib)
            url = "http://127.0.0.1:%d" % lib["port"]
            if st["state"] == "running":
                self._send(200, json.dumps({"ok": True, "url": url, "already": True}))
                return
            if st["state"] != "stopped":
                self._send(409, json.dumps({"ok": False,
                                            "error": "端口 %d 被占用，先释放端口或换个端口" % lib["port"]}))
                return
            os.makedirs(os.path.join(HERE, "_cache"), exist_ok=True)
            spawn(lib["root"], lib["port"])
            for _ in range(60):                       # 最多等 15 秒
                time.sleep(0.25)
                st2 = status_of(lib)
                if st2["state"] == "running":
                    self._send(200, json.dumps({"ok": True, "url": url}))
                    return
            self._send(200, json.dumps({"ok": True, "url": url, "slow": True}))
            return

        if self.path == "/api/stop":
            lib = next((x for x in libs if norm(x["root"]) == norm(root)), None)
            if lib:
                st = status_of(lib)
                if st["state"] == "running" and st.get("pid"):
                    try:
                        import signal
                        os.kill(st["pid"], signal.SIGTERM)
                    except Exception:
                        pass
            self._send(200, json.dumps({"ok": True}))
            return

        if self.path == "/api/rename":
            for x in libs:
                if norm(x["root"]) == norm(root):
                    x["name"] = (body.get("name") or "").strip() or x["name"]
            save_libs(libs)
            self._send(200, json.dumps({"ok": True}))
            return

        if self.path == "/api/remove":
            libs = [x for x in libs if norm(x["root"]) != norm(root)]
            save_libs(libs)
            self._send(200, json.dumps({"ok": True}))
            return

        if self.path == "/api/pick_folder":
            # 弹 Windows 原生文件夹选择窗口（浏览器没权限直接选本地目录，走后端）。
            # 用 Shell.Application COM（不需要 Add-Type 编译）；输出走 base64 防中文乱码。
            import base64
            ps = (
                "$sh = New-Object -ComObject Shell.Application;"
                "$f = $sh.BrowseForFolder(0, '选择笔记库文件夹', 0x41, 0);"
                "if ($f) { [Console]::Out.Write("
                "[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($f.Self.Path))) }"
            )
            try:
                r = subprocess.run(["powershell", "-NoProfile", "-Sta", "-Command", ps],
                                   capture_output=True, timeout=180)
                out = (r.stdout or b"").strip()
                path = base64.b64decode(out).decode("utf-8") if out else ""
                if path and os.path.isdir(path):
                    self._send(200, json.dumps({"ok": True, "path": path}, ensure_ascii=False))
                elif r.returncode == 0:
                    self._send(200, json.dumps({"ok": False, "cancelled": True}))
                else:
                    self._send(200, json.dumps({"ok": False,
                        "error": "选择窗口没能打开，请直接把文件夹路径粘贴到输入框"},
                        ensure_ascii=False))
            except subprocess.TimeoutExpired:
                self._send(200, json.dumps({"ok": False, "cancelled": True}))
            except Exception as e:
                self._send(200, json.dumps({"ok": False,
                    "error": "选择窗口不可用（%s），请直接粘贴路径" % e}, ensure_ascii=False))
            return

        if self.path == "/api/add":
            name = (body.get("name") or "").strip()
            root2 = os.path.abspath((body.get("root") or "").strip().strip('"'))
            if not name:
                self._send(400, json.dumps({"ok": False, "error": "名字不能为空"}))
                return
            if not os.path.isdir(root2):
                self._send(400, json.dumps({"ok": False, "error": "文件夹不存在：%s" % root2}))
                return
            if any(norm(x["root"]) == norm(root2) for x in libs):
                self._send(409, json.dumps({"ok": False, "error": "这个文件夹已经在列表里了"}))
                return
            port = max([8776] + [x["port"] for x in libs]) + 1
            while probe(port)[0] != "free":
                port += 1
                if port > 9000:
                    self._send(500, json.dumps({"ok": False, "error": "找不到空闲端口"}))
                    return
            libs.append({"name": name, "root": root2, "port": port})
            save_libs(libs)
            self._send(200, json.dumps({"ok": True, "port": port}))
            return

        self._send(404, json.dumps({"ok": False, "error": "not found"}))


def port_free(p):
    return probe(p)[0] == "free"


def running_build(port):
    """8765 上那个启动器的页面指纹；旧版没有 /api/build，返回空串"""
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/api/build" % port,
                                    timeout=0.6) as r:
            return json.loads(r.read().decode("utf-8")).get("build", "")
    except Exception:
        return ""


def main():
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    if not port_free(LAUNCH_PORT):
        if running_build(LAUNCH_PORT) == page_build():
            # 已经是这一版：打开页面就退，双击两次不会起两个
            import webbrowser
            webbrowser.open("http://127.0.0.1:%d" % LAUNCH_PORT)
            print("启动器已在运行，已打开页面。")
            return
        # 8765 上是个旧版启动器：它把页面读进内存了，launcher.html 改了它也不会变。
        # 关掉它、起新的。笔记库各自跑在自己的端口，不受影响。
        print("8765 上还是旧版启动器，正在关掉它换新的…")
        pid = pid_on_port(LAUNCH_PORT)
        if pid and looks_like_python(pid):
            subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                           capture_output=True)
            for _ in range(30):
                if port_free(LAUNCH_PORT):
                    break
                time.sleep(0.15)
        if not port_free(LAUNCH_PORT):
            print("  关不掉（PID %s）。请手动关掉那个黑窗口，再双击 启动器.bat。" % pid)
            return
    os.makedirs(os.path.join(HERE, "_cache"), exist_ok=True)
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", LAUNCH_PORT), H)
    import webbrowser
    threading.Timer(0.4, webbrowser.open,
                    args=("http://127.0.0.1:%d" % LAUNCH_PORT,)).start()
    print("星图启动器: http://127.0.0.1:%d" % LAUNCH_PORT)
    print("这个窗口关掉了启动器就停（已经在跑的笔记库不受影响）。")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
