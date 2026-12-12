"""演练台 HTTP 服务：静态页面 + JSON API。

单进程常驻；热修 / 回退只切换引擎内部策略，不重启进程、不重新监听端口。
"""

from __future__ import annotations

import json
import os
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from engine import TrackEngine

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

ENGINE = TrackEngine(tick_ms=int(os.environ.get("TICK_MS", "1000")))
_lock = threading.RLock()
_ticker = None
_ticker_stop = threading.Event()


def _ticker_loop():
    while not _ticker_stop.is_set():
        with _lock:
            interval = ENGINE.tick_ms / 1000.0
        if _ticker_stop.wait(interval):
            break
        try:
            with _lock:
                if ENGINE.running:
                    ENGINE.tick()
        except Exception:  # 调度故障不终止服务
            traceback.print_exc()


def start_ticker():
    global _ticker
    if _ticker is None or not _ticker.is_alive():
        _ticker_stop.clear()
        _ticker = threading.Thread(target=_ticker_loop, name="ticker", daemon=True)
        _ticker.start()


class Handler(BaseHTTPRequestHandler):
    server_version = "TrayDiversionDrill/1.0"

    def log_message(self, fmt, *args):
        if os.environ.get("HTTP_ACCESS_LOG"):
            super().log_message(fmt, *args)

    # ------------------------------------------------------------- utilities
    def _send_json(self, payload, status=200):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_file(self, path):
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except FileNotFoundError:
            self._send_json({"ok": False, "error": "not found"}, 404)
            return
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".svg": "image/svg+xml",
            ".ico": "image/x-icon",
        }.get(os.path.splitext(path)[1], "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}

    # ------------------------------------------------------------------- GET
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path == "/api/state":
                with _lock:
                    self._send_json({"ok": True, **ENGINE.snapshot()})
            elif path == "/api/diagnostics":
                with _lock:
                    self._send_json({"ok": True, "diagnostics": ENGINE.diagnostics()})
            elif path == "/api/health":
                with _lock:
                    self._send_json(
                        {
                            "ok": True,
                            "pid": os.getpid(),
                            "mode": ENGINE.mode,
                            "tick": ENGINE.tick_no,
                            "running": ENGINE.running,
                            "uptime": round(time.time() - ENGINE.started_at, 2),
                        }
                    )
            elif path == "/api/selfcheck":
                with _lock:
                    result = ENGINE.selfcheck_single_car()
                self._send_json({"ok": True, "result": result})
            elif path in ("/", "/index.html"):
                self._send_file(os.path.join(STATIC_DIR, "index.html"))
            else:
                safe = path.lstrip("/")
                full = os.path.normpath(os.path.join(STATIC_DIR, safe))
                if not full.startswith(STATIC_DIR):
                    self._send_json({"ok": False, "error": "forbidden"}, 403)
                else:
                    self._send_file(full)
        except Exception as exc:  # pragma: no cover - 防御
            traceback.print_exc()
            self._send_json({"ok": False, "error": str(exc)}, 500)

    # ------------------------------------------------------------------ POST
    def do_POST(self):
        path = urlparse(self.path).path
        body = self._body()
        try:
            if path == "/api/orders":
                with _lock:
                    origin = body.get("origin")
                    count = int(body.get("count", 1))
                    if origin in (0, 6):
                        orders = [ENGINE.enqueue_order(origin) for _ in range(max(1, count))]
                    else:
                        orders = [ENGINE.enqueue_order(o) for o in (0, 6) for _ in range(max(1, count))]
                    self._send_json(
                        {
                            "ok": True,
                            "pid": os.getpid(),
                            "created": [o["id"] for o in orders],
                            "received_total": ENGINE.orders_received,
                            "mode": ENGINE.mode,
                        }
                    )
            elif path == "/api/tick":
                with _lock:
                    tick = ENGINE.tick()
                    running = ENGINE.running
                self._send_json({"ok": True, "tick": tick, "running": running, "pid": os.getpid()})
            elif path == "/api/run":
                action = body.get("action", "start")
                with _lock:
                    if body.get("tick_ms"):
                        ENGINE.tick_ms = max(120, int(body["tick_ms"]))
                    if action == "start":
                        ENGINE.running = True
                    elif action == "stop":
                        ENGINE.running = False
                    elif action == "step":
                        ENGINE.tick()
                    pid = os.getpid()
                    running = ENGINE.running
                    tick_ms = ENGINE.tick_ms
                self._send_json({"ok": True, "running": running, "tick_ms": tick_ms, "pid": pid})
            elif path == "/api/hold":
                car = str(body.get("car", "")).upper()
                with _lock:
                    if car not in ENGINE.cars:
                        self._send_json({"ok": False, "error": f"未知车辆 {car}"}, 400)
                        return
                    hold = ENGINE.set_hold(car, bool(body.get("hold", True)))
                    self._send_json({"ok": True, "car": car, "hold": hold, "pid": os.getpid()})
            elif path == "/api/release":
                car = body.get("car")
                report_id = body.get("report_id")
                with _lock:
                    released = ENGINE.release_reports(
                        car_id=str(car).upper() if car else None,
                        report_id=report_id,
                    )
                    self._send_json(
                        {"ok": True, "released": released, "pid": os.getpid(), "tick": ENGINE.tick_no}
                    )
            elif path == "/api/hotfix":
                with _lock:
                    result = ENGINE.hotfix()
                self._send_json(result)
            elif path == "/api/rollback":
                with _lock:
                    result = ENGINE.rollback()
                self._send_json(result)
            elif path == "/api/auto":
                with _lock:
                    ENGINE.auto_orders = bool(body.get("enabled", True))
                    self._send_json({"ok": True, "auto_orders": ENGINE.auto_orders, "pid": os.getpid()})
            elif path == "/api/reset":
                with _lock:
                    ENGINE.running = False
                    ENGINE.reset()
                    self._send_json({"ok": True, "pid": os.getpid(), "state": ENGINE.snapshot()})
            elif path == "/api/selfcheck":
                with _lock:
                    result = ENGINE.selfcheck_single_car()
                self._send_json({"ok": True, "result": result})
            else:
                self._send_json({"ok": False, "error": "not found"}, 404)
        except Exception as exc:  # pragma: no cover - 防御
            traceback.print_exc()
            self._send_json({"ok": False, "error": str(exc)}, 500)


def main():
    port = int(os.environ.get("PORT", "8080"))
    start_ticker()
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    print(f"drill server pid={os.getpid()} listening on :{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
