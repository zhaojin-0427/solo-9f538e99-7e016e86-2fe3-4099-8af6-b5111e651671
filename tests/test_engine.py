"""引擎级验收测试：直接驱动 TrackEngine，不需要网络。

覆盖：
  * 旧调度复现迎面互堵（互堵诊断给出单号 / 车号 / 位置）
  * 只读诊断区分互堵与等回报
  * 热修立即生效、车位不重置
  * 扣住出站回报时另一车仍能到第 3 格；放行后原单各送达一次
  * 单车 6 拍；无延迟的新一轮 12 拍内到齐
  * 回退从下一轮生效并重现互堵
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

from engine import TrackEngine  # noqa: E402


def advance(engine, limit=60, until=None):
    for _ in range(limit):
        engine.tick()
        if until and until(engine):
            return True
    return False


class LegacyDeadlockTest(unittest.TestCase):
    def test_deadlock_at_cell3(self):
        e = TrackEngine(tick_ms=1)
        e.running = False
        advance(e, 6, lambda x: x.diagnostics()["verdict"] == "mutual_block")
        diag = e.diagnostics()
        self.assertEqual(diag["verdict"], "mutual_block")
        self.assertEqual(len(diag["items"]), 2)
        # 两车都应停在 3 格两侧，指令起止位置都指向 3 格
        self.assertEqual({item["from"] for item in diag["items"]}, {2, 4})
        self.assertEqual({item["to"] for item in diag["items"]}, {3})
        # 诊断必须点名单号、车号、位置
        for item in diag["items"]:
            self.assertTrue(item["order_id"].startswith(("F-", "E-")))
            self.assertIn(item["car"], ("M", "E"))
            self.assertIn(item["position_label"], ("2格", "4格"))
        self.assertIn("互堵", diag["summary"])
        # 位置始终未动
        self.assertEqual({c["id"]: c["pos"] for c in e.cars.values()}, {"M": 2, "E": 4})

    def test_diagnostics_read_only(self):
        e = TrackEngine(tick_ms=1)
        e.running = False
        advance(e, 6, lambda x: x.diagnostics()["verdict"] == "mutual_block")
        before = (
            e.tick_no,
            tuple(sorted((cid, c["pos"], c["status"]) for cid, c in e.cars.items())),
            len(e.commands),
            len(e.reports),
        )
        for _ in range(5):
            e.diagnostics()
        after = (
            e.tick_no,
            tuple(sorted((cid, c["pos"], c["status"]) for cid, c in e.cars.items())),
            len(e.commands),
            len(e.reports),
        )
        self.assertEqual(before, after)


class HotfixTest(unittest.TestCase):
    def _deadlock(self):
        e = TrackEngine(tick_ms=1)
        e.running = False
        advance(e, 6, lambda x: x.diagnostics()["verdict"] == "mutual_block")
        return e

    def test_hotfix_keeps_positions_and_pid(self):
        e = self._deadlock()
        pid = os.getpid()
        positions = {cid: c["pos"] for cid, c in e.cars.items()}
        result = e.hotfix()
        self.assertEqual(result["pid"], pid)
        self.assertEqual({cid: c["pos"] for cid, c in e.cars.items()}, positions)
        self.assertEqual(e.mode, "fixed")
        # 互堵指令被回收，车辆解锁
        self.assertTrue(all(c["pending"] is None for c in e.cars.values()))
        self.assertEqual(e.diagnostics()["verdict"], "clear")

    def test_fixed_round_completes_within_12_ticks(self):
        e = self._deadlock()
        e.hotfix()
        advance(e, 30, lambda x: x.round["status"] == "completed")
        self.assertEqual(e.round["status"], "completed")
        # 互堵那一轮先收尾
        advance(e, 40, lambda x: x.round["status"] == "completed" and e.round["no"] >= 2)
        last = e.rounds[-1]
        self.assertLessEqual(last["elapsed"], 12, f"新一轮耗时 {last['elapsed']} 拍")
        self.assertEqual(len(last["arrivals"]), 2)

    def test_single_car_six_ticks(self):
        result = TrackEngine(tick_ms=1).selfcheck_single_car()
        self.assertEqual(result["simulated_ticks"], 6)
        self.assertTrue(result["passed"])

    def test_hotfix_while_waiting_report_keeps_hold(self):
        e = TrackEngine(tick_ms=1)
        e.running = False
        e.hotfix()
        e.set_hold("M", True)
        advance(e, 6, lambda x: x.cars["M"]["pending"] is not None)
        self.assertEqual(e.diagnostics()["verdict"], "waiting_report")
        pos = {cid: c["pos"] for cid, c in e.cars.items()}
        e.hotfix()
        self.assertEqual({cid: c["pos"] for cid, c in e.cars.items()}, pos)
        self.assertIsNotNone(e.cars["M"]["pending"], "热修不应吞掉已暂扣的回报")
        self.assertEqual(e.diagnostics()["verdict"], "waiting_report")


class HeldReportTest(unittest.TestCase):
    """修复后扣住一车出站回报：另一车仍能到第 3 格，放行后各送达一次。"""

    def _trial(self, hold_car):
        e = TrackEngine(tick_ms=1)
        e.running = False
        e.hotfix()
        e.set_hold(hold_car, True)
        other = "E" if hold_car == "M" else "M"
        # 第一拍该车出站，回报即被暂扣
        e.tick()
        self.assertEqual(e.cars[hold_car]["pos"], 1 if hold_car == "M" else 5)
        pending = e.cars[hold_car]["pending"]
        self.assertIsNotNone(pending)
        self.assertEqual(pending["kind"], "report")
        self.assertEqual(e.diagnostics()["verdict"], "waiting_report")
        # 暂扣期间另一车不得占用起止位置，且能推进到第 3 格
        violations = []
        reached3 = None
        for _ in range(10):
            e.tick()
            p = e.cars[hold_car]["pending"]
            self.assertIsNotNone(p)
            if e.cars[other]["pos"] in (p["from"], p["to"]):
                violations.append((e.tick_no, e.cars[other]["pos"]))
            if e.cars[other]["pos"] == 3:
                reached3 = e.tick_no
                break
        self.assertEqual(violations, [], "另一车占用了暂扣步骤的起止位置")
        self.assertIsNotNone(reached3, "另一车未能到达第 3 格")
        # 放行并跑完：原单各送达一次
        e.release_reports(car_id=hold_car)
        advance(e, 30, lambda x: x.round["status"] == "completed")
        self.assertEqual(e.round["status"], "completed")
        delivered = [d for d in e.delivery_records]
        self.assertEqual(len(delivered), 2)
        self.assertEqual(len({d["order_id"] for d in delivered}), 2)
        for oid in e.round["orders"].values():
            self.assertEqual(e.orders[oid]["delivery_count"], 1)
        self.assertEqual(e.orders_delivered, 2)

    def test_hold_M_outbound(self):
        self._trial("M")

    def test_hold_E_outbound(self):
        self._trial("E")

    def test_release_is_idempotent(self):
        e = TrackEngine(tick_ms=1)
        e.running = False
        e.hotfix()
        e.set_hold("M", True)
        e.tick()
        self.assertEqual(len(e.release_reports(car_id="M")), 1)
        self.assertEqual(len(e.release_reports(car_id="M")), 0)
        advance(e, 20, lambda x: x.round["status"] == "completed")
        self.assertEqual(e.orders_delivered, len({d["order_id"] for d in e.delivery_records}))
        self.assertEqual(e.orders_delivered, 2)


class RollbackTest(unittest.TestCase):
    def test_rollback_effective_next_round(self):
        e = TrackEngine(tick_ms=1)
        e.running = False
        e.hotfix()
        advance(e, 6)  # 让热修轮跑起来
        round_before = e.round["no"]
        result = e.rollback()
        self.assertEqual(result["effective"], "next_round")
        self.assertEqual(e.mode, "fixed", "回退不应影响当前轮")
        # 当前轮仍按热修策略跑完
        advance(e, 30, lambda x: x.round["status"] == "completed" and e.round["no"] == round_before)
        self.assertEqual(e.round["status"], "completed")
        self.assertEqual(e.mode, "fixed")
        # 下一轮开始才切换
        advance(e, 5)
        self.assertEqual(e.round["no"], round_before + 1)
        self.assertEqual(e.mode, "legacy")
        # 旧调度再次互堵
        advance(e, 8, lambda x: x.diagnostics()["verdict"] == "mutual_block")
        self.assertEqual(e.diagnostics()["verdict"], "mutual_block")

    def test_rollback_does_not_lose_orders(self):
        e = TrackEngine(tick_ms=1)
        e.running = False
        e.hotfix()
        for _ in range(4):
            e.tick()
        e.rollback()
        received = e.orders_received
        for _ in range(3):
            e.enqueue_both()
        self.assertEqual(e.orders_received, received + 6)
        # 所有单最终都会被送达：逐轮跑 + 遇到互堵就热修
        for _ in range(10):
            if e.round["status"] == "completed":
                if e.diagnostics()["verdict"] == "clear" and e.mode == "fixed":
                    e.tick()
                    if e.round["status"] != "active":
                        break
            e.tick()
            if e.diagnostics()["verdict"] == "mutual_block":
                e.hotfix()
        self.assertEqual(
            e.orders_delivered, len({d["order_id"] for d in e.delivery_records})
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
