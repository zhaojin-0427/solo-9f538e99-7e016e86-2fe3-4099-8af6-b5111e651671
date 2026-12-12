"""端到端验收：真实起 HTTP 服务，用 HTTP 走完整个值班流程。

验证的核心断言：
  1. 旧调度实时运行下复现互堵，PID 记录；
  2. 只读诊断给出互堵的单号 / 车号 / 位置；
  3. 热修后 PID 不变、车位不变、调度版本推进；
  4. 热修与回退期间，持续并发下单 100% 成功；
  5. 修复后新一轮（无回报延迟）12 拍内到齐；
  6. 扣住一车出站回报时另一车仍能到第 3 格，放行后各送达一次；
  7. 回退从下一轮生效并重现互堵。
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "app")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Server:
    def __init__(self, tick_ms=120):
        self.port = free_port()
        self.tick_ms = tick_ms
        self.proc = None
        self.log = None
        self.log_path = None
        self.out_dir = None

    def start(self):
        out_root = os.environ.get("SOLO_CHECK_OUTPUT_DIR") or tempfile.mkdtemp(prefix="solo-check.")
        os.makedirs(out_root, exist_ok=True)
        self.out_dir = out_root
        self.log_path = os.path.join(out_root, f"server-{self.port}.log")
        self.log = open(self.log_path, "w")
        env = dict(os.environ)
        env.update({"PORT": str(self.port), "TICK_MS": str(self.tick_ms), "PYTHONUNBUFFERED": "1"})
        self.proc = subprocess.Popen(
            [sys.executable, "api.py"],
            cwd=APP,
            env=env,
            stdout=self.log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                self.get("/api/health")
                return self
            except Exception:
                time.sleep(0.05)
        raise RuntimeError(f"服务未能启动，日志：{self.log_path}")

    def stop(self):
        if self.proc and self.proc.poll() is None:
            os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
        if self.log:
            self.log.close()

    def url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def get(self, path, timeout=8):
        with urllib.request.urlopen(self.url(path), timeout=timeout) as r:
            return json.loads(r.read().decode())

    def post(self, path, payload=None, timeout=8):
        data = json.dumps(payload or {}).encode()
        req = urllib.request.Request(
            self.url(path), data=data, headers={"Content-Type": "application/json"}, method="POST"
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())


class DrillE2ETest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = Server(tick_ms=120).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()

    def setUp(self):
        self.srv.post("/api/reset")
        self.srv.post("/api/run", {"action": "stop"})

    # --------------------------------------------------------------- helpers
    def state(self):
        return self.srv.get("/api/state")

    def wait_until(self, pred, timeout=15.0, interval=0.05):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            last = self.state()
            if pred(last):
                return last
            time.sleep(interval)
        raise AssertionError(f"等待超时，最后状态：{json.dumps(last, ensure_ascii=False)[:1200]}")

    def concurrent_orders(self, requests=60, workers=20):
        """持续并发下单，返回所有 HTTP 结果。"""

        def one(i):
            try:
                r = self.srv.post("/api/orders", {"origin": 0 if i % 2 == 0 else 6})
                return ("ok", r["pid"], r["created"])
            except Exception as exc:  # pragma: no cover
                return ("fail", str(exc), None)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(one, range(requests)))

    # ----------------------------------------------------------------- tests
    def test_full_drill(self):
        s = self.srv
        health0 = s.get("/api/health")
        pid0 = health0["pid"]

        # 持续并发下单贯穿旧调度 → 互堵 → 热修 → 回退
        with ThreadPoolExecutor(max_workers=8) as bg:
            flood = bg.submit(self.concurrent_orders, 120, 16)

            s.post("/api/run", {"action": "start", "tick_ms": 120})
            snap = self.wait_until(
                lambda x: x["diagnostics"]["verdict"] == "mutual_block", timeout=20
            )
            diag = snap["diagnostics"]
            self.assertIn("互堵", diag["summary"])
            items = diag["items"]
            self.assertEqual(len(items), 2, diag)
            self.assertEqual({i["from"] for i in items}, {2, 4})
            self.assertEqual({i["to"] for i in items}, {3})
            for item in items:
                self.assertTrue(item["order_id"])
                self.assertIn(item["car"], ("M", "E"))
                self.assertIn(item["position_label"], ("2格", "4格"))
            locked_positions = {i["car"]: i["position"] for i in items}

            # 只读诊断不改变状态
            before = self.state()
            for _ in range(3):
                self.srv.get("/api/diagnostics")
            after = self.state()
            self.assertEqual(
                [(c["id"], c["pos"]) for c in before["cars"]],
                [(c["id"], c["pos"]) for c in after["cars"]],
            )

            # 热修：车位不变、PID 不变、版本推进
            hot = s.post("/api/hotfix")
            self.assertEqual(hot["pid"], pid0)
            self.assertEqual(hot["mode"], "fixed")
            self.assertEqual(hot["positions"], locked_positions)
            self.assertEqual({r["car"] for r in hot["reconciled"]}, {"M", "E"})
            self.assertEqual(s.get("/api/health")["pid"], pid0)

            # 下一轮 12 拍内到齐
            snap = self.wait_until(
                lambda x: x["round"]["status"] == "completed"
                and x["round"]["no"] >= 2
                and x["mode"] == "fixed",
                timeout=30,
            )
            rounds = [r for r in snap["rounds"] if r["status"] == "completed"]
            fast = [r for r in rounds if r["elapsed"] <= 12]
            self.assertTrue(fast, f"没有 12 拍内到齐的轮次：{[(r['no'], r['elapsed']) for r in rounds]}")

            # 回退登记（下一轮生效），期间继续下单
            rb = s.post("/api/rollback")
            self.assertEqual(rb["effective"], "next_round")
            self.assertEqual(rb["pid"], pid0)
            mid_orders = self.concurrent_orders(40, 12)
            self.assertTrue(all(r[0] == "ok" for r in mid_orders))

            # 回退在下一轮生效 → 再次互堵
            snap = self.wait_until(
                lambda x: x["mode"] == "legacy" and x["diagnostics"]["verdict"] == "mutual_block",
                timeout=40,
            )
            self.assertEqual(s.get("/api/health")["pid"], pid0)
            self.assertTrue(snap["rollback_count"] >= 1)

            results = flood.result(timeout=30)

        self.assertTrue(all(r[0] == "ok" for r in results), "有下单请求失败")
        self.assertEqual(len(results), 120)
        final = self.state()
        self.assertEqual(final["pid"], pid0, "调度服务 PID 发生变化")
        # 初始 2 单（两端各一）+ 120 + 40 并发下单，全部必须计入
        self.assertEqual(final["stats"]["orders_received"], 2 + 120 + 40)
        self.assertEqual(
            final["stats"]["orders_delivered"], final["stats"]["delivery_records"]
        )
        self.assertEqual(final["stats"]["duplicate_deliveries"], 0)

        # 热修回来，关掉自动补单，把已接单全部跑完：所有下单请求都必须成功送达
        s.post("/api/hotfix")
        s.post("/api/auto", {"enabled": False})
        s.post("/api/run", {"action": "start", "tick_ms": 20})
        snap = self.wait_until(
            lambda x: x["orders"]["queued_count"] == 0
            and x["round"]["status"] == "completed"
            and x["stats"]["orders_delivered"] == x["stats"]["orders_received"],
            timeout=120,
        )
        self.assertEqual(snap["stats"]["orders_delivered"], snap["stats"]["orders_received"])
        self.assertEqual(snap["stats"]["duplicate_deliveries"], 0)
        self.assertEqual(snap["stats"]["orders_delivered"], snap["stats"]["delivery_records"])
        s.post("/api/run", {"action": "stop"})
        s.post("/api/auto", {"enabled": True})
        self.assertEqual(s.get("/api/health")["pid"], pid0)


class HeldReportE2ETest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = Server(tick_ms=100).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()

    def setUp(self):
        self.srv.post("/api/reset")
        self.srv.post("/api/hotfix")
        self.srv.post("/api/run", {"action": "stop"})

    def state(self):
        return self.srv.get("/api/state")

    def wait_until(self, pred, timeout=15.0):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            last = self.state()
            if pred(last):
                return last
            time.sleep(0.04)
        raise AssertionError(f"超时：{json.dumps(last, ensure_ascii=False)[:900]}")

    def _run_case(self, hold_car):
        other = "E" if hold_car == "M" else "M"
        self.srv.post("/api/hold", {"car": hold_car, "hold": True})
        self.srv.post("/api/run", {"action": "start", "tick_ms": 100})
        snap = self.wait_until(lambda x: x["diagnostics"]["verdict"] == "waiting_report")
        diag = snap["diagnostics"]
        self.assertIn("等回报", diag["summary"])
        item = diag["items"][0]
        self.assertEqual(item["car"], hold_car)
        self.assertTrue(item["order_id"])
        self.assertIn(item["position_label"], ("1格", "5格"))
        self.assertEqual(item["report_status"], "held")
        held_step = {item["from"], item["to"]}

        # 另一车能到第 3 格且不占用暂扣步骤的起止位置
        snap = self.wait_until(
            lambda x: any(c["id"] == other and c["pos"] == 3 for c in x["cars"])
        )
        viol = [
            (c["id"], c["pos"]) for c in snap["cars"] if c["id"] == other and c["pos"] in held_step
        ]
        self.assertEqual(viol, [])
        self.srv.post("/api/run", {"action": "stop"})

        # 放行后原单各送达一次
        held_report = self.wait_until(lambda x: any(
            r["status"] == "held" and r["car"] == hold_car for r in x["reports"]
        ))
        report_id = next(
            r["id"] for r in held_report["reports"] if r["status"] == "held" and r["car"] == hold_car
        )
        rel = self.srv.post("/api/release", {"car": hold_car, "report_id": report_id})
        self.assertEqual(rel["released"], [report_id])
        rel2 = self.srv.post("/api/release", {"car": hold_car})
        self.assertEqual(rel2["released"], [], "重复放行不应再次结算")

        self.srv.post("/api/run", {"action": "start", "tick_ms": 60})
        snap = self.wait_until(lambda x: x["round"]["status"] == "completed", timeout=25)
        self.srv.post("/api/run", {"action": "stop"})
        counts = {o["id"]: o["delivery_count"] for o in snap["orders"]["delivered_recent"]}
        for oid in snap["round"]["orders"].values():
            self.assertEqual(counts.get(oid), 1, f"{oid} 交付次数异常：{counts}")
        self.assertEqual(snap["stats"]["duplicate_deliveries"], 0)

    def test_hold_M(self):
        self._run_case("M")

    def test_hold_E(self):
        self._run_case("E")


if __name__ == "__main__":
    unittest.main(verbosity=2)
