#!/usr/bin/env python3
"""现场复现脚本：对着运行中的演练台（默认 http://127.0.0.1:8080）走一遍值班流程。

输出一份人类可读的核对清单，同时把关键快照落盘为 JSON，便于复盘。

用法:
    python3 scripts/replay_drill.py [--base http://127.0.0.1:8080] [--out DIR] [--keep]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor


def http(base, path, payload=None, timeout=10):
    url = base.rstrip("/") + path
    if payload is None:
        req = urllib.request.Request(url)
    else:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def wait(base, pred, timeout=30, interval=0.1):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        last = http(base, "/api/state")
        if pred(last):
            return last
        time.sleep(interval)
    return last


def line(ok, text):
    print(("  [PASS] " if ok else "  [FAIL] ") + text)
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=os.environ.get("DRILL_BASE", "http://127.0.0.1:8080"))
    ap.add_argument("--out", default=os.environ.get("SOLO_CHECK_OUTPUT_DIR") or tempfile.mkdtemp(prefix="solo-check."))
    ap.add_argument("--keep", action="store_true", help="跑完后不重置演练台")
    args = ap.parse_args()
    base = args.base
    os.makedirs(args.out, exist_ok=True)
    evidence = {}
    passed = True

    h = http(base, "/api/health")
    pid0 = h["pid"]
    print(f"== 演练台 {base} · PID {pid0} · tick {h['tick']} · mode {h['mode']}")

    http(base, "/api/reset", {})
    http(base, "/api/auto", {"enabled": False})
    http(base, "/api/run", {"action": "start", "tick_ms": 150})
    snap = wait(base, lambda s: s["diagnostics"]["verdict"] == "mutual_block", timeout=25)
    d = snap["diagnostics"]
    evidence["deadlock"] = {
        "verdict": d["verdict"],
        "summary": d["summary"],
        "items": d["items"],
        "positions": d["positions"],
        "pid": snap["pid"],
    }
    print("\n-- 1. 旧调度复现互堵")
    passed &= line(d["verdict"] == "mutual_block", f"诊断判定：{d['label']} — {d['summary']}")
    passed &= line({i["from"] for i in d["items"]} == {2, 4} and {i["to"] for i in d["items"]} == {3},
                   "两车分别在 2 格 / 4 格，同拍争用 3 格")
    passed &= line(all(i["order_id"] and i["car"] for i in d["items"]), "诊断点名单号与车号")

    before_pos = snap["diagnostics"]["positions"]
    diag2 = http(base, "/api/diagnostics")["diagnostics"]
    passed &= line(diag2["read_only"] and diag2["positions"] == before_pos, "只读诊断未改变车位")

    print("\n-- 2. 立即热修")
    hot = http(base, "/api/hotfix", {})
    evidence["hotfix"] = hot
    passed &= line(hot["pid"] == pid0, f"PID 不变（{hot['pid']}）")
    passed &= line(hot["positions"] == before_pos, f"车位未重置 {hot['positions']}")
    passed &= line(hot["mode"] == "fixed", f"调度切到热修版 v{hot['scheduler_version']}")

    print("\n-- 3. 修复后新一轮 12 拍内到齐")
    snap = wait(
        base,
        lambda s: any(r["status"] == "completed" and r.get("elapsed", 99) <= 12 for r in s["rounds"]),
        timeout=40,
    )
    fast = [r for r in snap["rounds"] if r["status"] == "completed" and r.get("elapsed", 99) <= 12]
    evidence["fixed_rounds"] = fast
    if fast:
        r = fast[-1]
        passed &= line(True, f"第 {r['no']} 轮 {r['elapsed']} 拍到齐，到位 {r['arrivals']}")
    else:
        passed &= line(False, "未出现 ≤12 拍到齐的轮次")

    print("\n-- 4. 扣住一车出站回报，另一车仍能到第 3 格")
    http(base, "/api/reset", {})
    http(base, "/api/auto", {"enabled": False})
    http(base, "/api/hotfix", {})
    http(base, "/api/hold", {"car": "M", "hold": True})
    http(base, "/api/run", {"action": "start", "tick_ms": 150})
    snap = wait(base, lambda s: s["diagnostics"]["verdict"] == "waiting_report", timeout=20)
    d = snap["diagnostics"]
    item = d["items"][0]
    evidence["held"] = {"diagnostics": d}
    passed &= line(d["verdict"] == "waiting_report", f"诊断区分等回报：{d['summary']}")
    passed &= line(item["report_status"] == "held", f"回报状态 = held（{item['report_id']}）")
    held_step = {item["from"], item["to"]}
    snap = wait(base, lambda s: any(c["id"] == "E" and c["pos"] == 3 for c in s["cars"]), timeout=20)
    e_pos = next(c["pos"] for c in snap["cars"] if c["id"] == "E")
    violation = e_pos in held_step
    evidence["held"]["E_pos"] = e_pos
    passed &= line(e_pos == 3 and not violation, f"E 车到达第 3 格（位置 {e_pos}），未占用暂扣步骤 {sorted(held_step)}")

    http(base, "/api/run", {"action": "stop"})
    held = [r for r in http(base, "/api/state")["reports"] if r["status"] == "held"]
    rid = held[0]["id"]
    rel = http(base, "/api/release", {"car": "M", "report_id": rid})
    rel2 = http(base, "/api/release", {"car": "M"})
    evidence["release"] = {"first": rel, "second": rel2}
    passed &= line(rel["released"] == [rid] and rel2["released"] == [], "放行一次生效，重复放行不再结算")

    http(base, "/api/run", {"action": "start", "tick_ms": 60})
    snap = wait(base, lambda s: s["round"]["status"] == "completed", timeout=40)
    http(base, "/api/run", {"action": "stop"})
    counts = {o["id"]: o["delivery_count"] for o in snap["orders"]["delivered_recent"]}
    ok_once = all(counts.get(oid) == 1 for oid in snap["round"]["orders"].values())
    evidence["delivery"] = {"round": snap["round"], "counts": counts, "stats": snap["stats"]}
    passed &= line(ok_once, f"原单各送达一次 {counts}")
    passed &= line(snap["stats"]["duplicate_deliveries"] == 0, "无重复交付")

    print("\n-- 5. 回退从下一轮生效并重现互堵")
    http(base, "/api/rollback", {})
    http(base, "/api/orders", {"count": 1})  # 回退后新一轮要有单可跑
    http(base, "/api/run", {"action": "start", "tick_ms": 80})
    snap = wait(base, lambda s: s["mode"] == "legacy", timeout=60)
    passed &= line(snap["mode"] == "legacy", f"回退已生效（版本 v{snap['scheduler_version']}）")
    snap = wait(base, lambda s: s["diagnostics"]["verdict"] == "mutual_block", timeout=30)
    evidence["rollback"] = {"diagnostics": snap["diagnostics"], "rollback_count": snap["rollback_count"]}
    passed &= line(snap["diagnostics"]["verdict"] == "mutual_block", "互堵重现")

    print("\n-- 6. 热修与回退期间持续接单")
    def one(i):
        try:
            http(base, "/api/orders", {"origin": 0 if i % 2 == 0 else 6})
            return True
        except Exception as exc:  # pragma: no cover
            print("    下单失败:", exc)
            return False

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(one, range(60)))
    evidence["concurrent_orders"] = {"total": len(results), "ok": sum(results)}
    passed &= line(all(results), f"{sum(results)}/{len(results)} 下单请求成功")
    passed &= line(http(base, "/api/health")["pid"] == pid0, "全程 PID 未变")

    calib = snap["calibration"]
    evidence["calibration"] = calib
    passed &= line(calib["single_car_passed"], f"单车全程 {calib['single_car_ticks']} 拍")

    if not args.keep:
        http(base, "/api/hotfix", {})
        http(base, "/api/reset", {})
        http(base, "/api/auto", {"enabled": True})

    path = os.path.join(args.out, "replay-evidence.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(evidence, fh, ensure_ascii=False, indent=2)
    print(f"\n== 证据已写入 {path}")
    print("== 结果：" + ("全部通过" if passed else "存在失败"))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
