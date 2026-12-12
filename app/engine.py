"""料盘对开调度演练引擎。

纯 Python 标准库实现，不依赖外部服务。调度器（旧版 / 热修版）作为同一进程内的
可替换策略运行；热修与回退都不重启进程，也不重置车辆位置。
"""

from __future__ import annotations

import itertools
import os
import threading
import time
from collections import deque

# 站场拓扑：0 料库站，1..5 直轨格，6 产线站，S 第 3 格旁避车位。
STATIONS = {0: "料库站", 6: "产线站"}
CELL_LABELS = {
    0: "料库站",
    1: "1格",
    2: "2格",
    3: "3格",
    4: "4格",
    5: "5格",
    6: "产线站",
    "S": "避车位",
}
ADJACENT = {
    0: [1],
    1: [0, 2],
    2: [1, 3],
    3: [2, 4, "S"],
    4: [3, 5],
    5: [4, 6],
    6: [5],
    "S": [3],
}
SIDING = "S"
PASS_CELL = 3
ROUTE_LENGTH = 6  # 0 -> 6 共 6 拍

CAR_LABELS = {"M": "M 号车", "E": "E 号车"}


def pos_label(pos) -> str:
    return CELL_LABELS.get(pos, str(pos))


def _bfs_next(start, goal):
    """返回 start 到 goal 的下一跳（考虑避车位）。"""
    if start == goal:
        return None
    queue = deque([start])
    prev = {start: None}
    while queue:
        cur = queue.popleft()
        for nxt in ADJACENT[cur]:
            if nxt not in prev:
                prev[nxt] = cur
                if nxt == goal:
                    path = [goal]
                    while prev[path[-1]] is not None:
                        path.append(prev[path[-1]])
                    path.reverse()
                    return path[1] if len(path) > 1 else None
                queue.append(nxt)
    return None


class TrackEngine:
    """一局演练的状态机。

    每拍流程：
      1. 若上一轮已结束，登记下一轮并取单；
      2. 当前调度策略给空闲车辆下达一步指令；
      3. 解决同拍冲突（旧调度会盲目对开，导致互堵）；
      4. 执行位移并生成到位回报；被暂扣的回报不确认，车辆保持锁定。
    """

    def __init__(self, car_ids=("M", "E"), auto_orders=True, tick_ms=1000):
        self.car_ids = tuple(car_ids)
        self.auto_orders = auto_orders
        self.tick_ms = tick_ms
        self.lock = threading.RLock()
        self.started_at = time.time()
        self._order_seq = itertools.count(1)
        self._report_seq = itertools.count(1)
        self._command_seq = itertools.count(1)
        self._event_seq = itertools.count(1)
        self.reset()

    # ------------------------------------------------------------------ reset
    def reset(self):
        with self.lock:
            self.tick_no = 0
            self.round_no = 0
            self.running = False
            self.cars = {}
            for idx, cid in enumerate(self.car_ids):
                self.cars[cid] = {
                    "id": cid,
                    "label": CAR_LABELS.get(cid, cid),
                    "pos": 0 if idx == 0 else 6,
                    "status": "idle",
                    "pending": None,
                    "hold": False,
                    "order_id": None,
                    "reached": [],
                    "moves": 0,
                }
            self.orders = {}
            self.order_queue = {0: deque(), 6: deque()}
            self.orders_received = 0
            self.orders_delivered = 0
            self.delivery_records = []
            self.commands = []
            self.reports = []
            self.events = []
            self.round = {
                "no": 0,
                "status": "idle",
                "start_tick": None,
                "completed_tick": None,
                "orders": {},
                "arrivals": {},
                "deadline": 12,
            }
            self.rounds = []
            self.mode = "legacy"
            self.scheduler_version = 1
            self.pending_rollback = False
            self.hotfix_count = 0
            self.rollback_count = 0
            self.scheduler_events = []
            self._event("reset", "演练已重置：旧调度 v1（只许直行），车辆位于两端站台。")
            self._ensure_initial_orders()

    def _ensure_initial_orders(self):
        # 演练台初始给两端各一张单，保证点击开始即可复现。
        self.enqueue_order(0)
        self.enqueue_order(6)

    # ----------------------------------------------------------------- orders
    def enqueue_order(self, origin, dest=None, source="api"):
        with self.lock:
            origin = int(origin)
            if origin not in (0, 6):
                raise ValueError("origin 只能为 0（料库站）或 6（产线站）")
            if dest is None:
                dest = 6 if origin == 0 else 0
            dest = int(dest)
            if dest == origin:
                raise ValueError("起终点不能相同")
            seq = next(self._order_seq)
            prefix = "F" if origin == 0 else "E"
            oid = f"{prefix}-{seq:05d}"
            order = {
                "id": oid,
                "origin": origin,
                "dest": dest,
                "origin_label": pos_label(origin),
                "dest_label": pos_label(dest),
                "kind": "满盘出库" if origin == 0 else "空盘回库",
                "status": "queued",
                "created_tick": self.tick_no,
                "created_at": time.time(),
                "assigned_car": None,
                "assigned_round": None,
                "delivered_tick": None,
                "delivery_count": 0,
                "steps": 0,
                "source": source,
            }
            self.orders[oid] = order
            self.order_queue[origin].append(oid)
            self.orders_received += 1
            return order

    def enqueue_both(self, source="api"):
        return [self.enqueue_order(0, source=source), self.enqueue_order(6, source=source)]

    def _next_queued(self, origin):
        q = self.order_queue.get(origin)
        while q:
            oid = q.popleft()
            order = self.orders.get(oid)
            if order and order["status"] == "queued":
                return order
        if self.auto_orders:
            return self.enqueue_order(origin, source="auto")
        return None

    # -------------------------------------------------------------- round/tick
    def _can_start_round(self):
        if self.round["status"] == "active":
            return False
        for car in self.cars.values():
            if car["pending"] is not None:
                return False
            if car["pos"] not in (0, 6):
                return False
        return True

    def _start_round(self):
        if not self._can_start_round():
            return False
        # 回退在轮次边界生效。
        if self.pending_rollback:
            self.pending_rollback = False
            self.mode = "legacy"
            self.scheduler_version += 1
            self.rollback_count += 1
            self._scheduler_event(
                "rollback_effective",
                f"回退已从新一轮生效：调度切回旧版 v{self.scheduler_version}（只许直行）。",
            )
        assignments = {}
        for car in self.cars.values():
            origin = car["pos"]
            order = self._next_queued(origin)
            if order is None:
                # 没有可跑的单，本轮不启动；等有单再发。
                for oid in assignments.values():
                    self.orders[oid]["status"] = "queued"
                    self.orders[oid]["assigned_car"] = None
                    self.orders[oid]["assigned_round"] = None
                    self.order_queue[self.orders[oid]["origin"]].appendleft(oid)
                return False
            order["status"] = "assigned"
            order["assigned_car"] = car["id"]
            order["assigned_round"] = self.round_no + 1
            order["steps"] = 0
            car["order_id"] = order["id"]
            car["status"] = "idle"
            assignments[car["id"]] = order["id"]
        self.round_no += 1
        self.round = {
            "no": self.round_no,
            "status": "active",
            # 本轮在 tick_no-1 时刻发车，本拍执行第一步；这样单车 6 步即 6 拍。
            "start_tick": max(0, self.tick_no - 1),
            "completed_tick": None,
            "orders": assignments,
            "arrivals": {},
            "deadline": 12,
        }
        self._event(
            "round_start",
            f"第 {self.round_no} 轮发车："
            + "；".join(f"{cid} 车执行 {oid}" for cid, oid in assignments.items()),
        )
        return True

    def tick(self):
        with self.lock:
            self.tick_no += 1
            if self.round["status"] != "active":
                self._start_round()
            if self.round["status"] == "active":
                if self.mode == "legacy":
                    commands = self._plan_legacy()
                else:
                    commands = self._plan_fixed()
                self._execute_commands(commands)
                self._check_round_complete()
            return self.tick_no

    # --------------------------------------------------------------- planning
    def _car_has_work(self, car):
        return (
            car["status"] == "idle"
            and car["pending"] is None
            and car["order_id"] is not None
            and self.orders[car["order_id"]]["status"] != "delivered"
        )

    def _next_hop(self, car):
        order = self.orders[car["order_id"]]
        return _bfs_next(car["pos"], order["dest"])

    def _straight_hop(self, car):
        """旧调度唯一允许的动作：沿直轨向目的站走一格，绝不进避车位。"""
        order = self.orders[car["order_id"]]
        pos = car["pos"]
        if pos == SIDING:
            return None  # 旧调度不认避车位，绝不主动进出
        if pos == order["dest"]:
            return None
        if order["dest"] == 6:
            return pos + 1 if pos < 6 else None
        return pos - 1 if pos > 0 else None

    def _plan_legacy(self):
        """旧调度：只看自己的方向，一味直行；不检查对向目标冲突。"""
        commands = []
        for car in self.cars.values():
            if not self._car_has_work(car):
                continue
            nxt = self._straight_hop(car)
            if nxt is None:
                continue
            commands.append(
                {
                    "car": car["id"],
                    "order_id": car["order_id"],
                    "from": car["pos"],
                    "to": nxt,
                    "strategy": "legacy-straight",
                }
            )
        return commands

    def _is_adjacent(self, a, b):
        return b in ADJACENT.get(a, [])

    def _head_on_pair(self, a, b, intents):
        """判断两车是否迎面顶死（互指对方所在格，或一方被另一方堵住）。"""
        if a["pending"] or b["pending"]:
            return False
        if not self._is_adjacent(a["pos"], b["pos"]):
            return False
        na, nb = intents.get(a["id"]), intents.get(b["id"])
        if na is None and nb is None:
            return False
        return (na == b["pos"] and (nb == a["pos"] or nb is None)) or (
            nb == a["pos"] and na is None
        )

    def _yielder(self, a, b):
        """迎面时谁退让：右行（去产线）优先，左行让；同向则离终点更远者让。"""
        da = self.orders[a["order_id"]]["dest"] if a["order_id"] else None
        db = self.orders[b["order_id"]]["dest"] if b["order_id"] else None
        if da == 0 and db == 6:
            return a["id"]
        if da == 6 and db == 0:
            return b["id"]
        # 同向：还剩格数多的一方退让，仍相同则按车号稳定排序
        ra = abs(a["pos"] - da) if isinstance(a["pos"], int) and da is not None else 0
        rb = abs(b["pos"] - db) if isinstance(b["pos"], int) and db is not None else 0
        if ra != rb:
            return a["id"] if ra > rb else b["id"]
        return max(a["id"], b["id"])

    def _retreat_cell(self, pos):
        """退让方向：朝第 3 格（避车位所在格）方向退一格。"""
        if not isinstance(pos, int):
            return None
        if pos > PASS_CELL:
            return pos - 1
        if pos < PASS_CELL:
            return pos + 1
        return None

    def _opponent_past_meet(self, order, other):
        """对向车是否已越过第 3 格、处在我前进方向那一侧。"""
        if other is None or not isinstance(other["pos"], int) or other["pos"] == PASS_CELL:
            return False
        if order["dest"] == 6:
            return other["pos"] > PASS_CELL
        return other["pos"] < PASS_CELL

    def _plan_fixed(self):
        """热修调度：直行 + 第 3 格避让 + 迎面退让。"""
        cars = list(self.cars.values())
        occupied = {car["pos"]: car["id"] for car in cars}
        reserved = set()
        for car in cars:
            p = car.get("pending")
            if p:
                reserved.update((p["from"], p["to"]))

        intents = {}
        for car in cars:
            if self._car_has_work(car):
                intents[car["id"]] = self._next_hop(car)

        def other_of(car):
            return next((o for o in cars if o["id"] != car["id"]), None)

        def blocked(car, target):
            if target is None:
                return True
            if target in occupied and occupied[target] != car["id"]:
                return True
            return target in reserved

        def siding_free():
            return SIDING not in occupied and SIDING not in reserved

        # 迎面顶死：指定退让方。
        yielders = set()
        for i, a in enumerate(cars):
            for b in cars[i + 1:]:
                if self._head_on_pair(a, b, intents):
                    yielders.add(self._yielder(a, b))

        commands = []
        for car in cars:
            if not self._car_has_work(car):
                continue
            order = self.orders[car["order_id"]]
            other = other_of(car)
            other_frozen = bool(other and other.get("pending"))
            nxt = intents.get(car["id"])

            # 已在避车位：等对向车越过后再出来。
            if car["pos"] == SIDING:
                if blocked(car, PASS_CELL) or PASS_CELL in occupied:
                    continue
                if other is not None and not other_frozen:
                    passed = other["pos"] in ((4, 5, 6) if order["dest"] == 0 else (0, 1, 2))
                    if not passed:
                        continue
                elif other_frozen and self._opponent_past_meet(order, other):
                    continue
                commands.append(
                    {"car": car["id"], "order_id": car["order_id"], "from": SIDING,
                     "to": PASS_CELL, "strategy": "leave-siding"}
                )
                continue

            # 到达第 3 格：只要对向车还在我前方、或它被暂扣回报锁着，就进避车位等它过去。
            if car["pos"] == PASS_CELL and siding_free() and (
                self._opponent_past_meet(order, other) or other_frozen
            ):
                commands.append(
                    {"car": car["id"], "order_id": car["order_id"], "from": PASS_CELL,
                     "to": SIDING, "strategy": "yield-siding"}
                )
                continue

            # 退让方：对方占着我唯一的前进方向 → 朝第 3 格退一步让路。
            if car["id"] in yielders and blocked(car, nxt):
                back = self._retreat_cell(car["pos"])
                if back is not None and not blocked(car, back):
                    commands.append(
                        {"car": car["id"], "order_id": car["order_id"], "from": car["pos"],
                         "to": back, "strategy": "retreat"}
                    )
                continue

            if blocked(car, nxt):
                continue

            commands.append(
                {"car": car["id"], "order_id": car["order_id"], "from": car["pos"],
                 "to": nxt, "strategy": "fixed"}
            )

        # 同拍同目标：右行优先，其次按车号；每格只留一车。
        def prio(cmd):
            order = self.orders[cmd["order_id"]]
            if cmd["strategy"] == "leave-siding":
                return 3
            if cmd["strategy"] == "retreat":
                return 2
            return 0 if order["dest"] == 6 else 1

        by_target = {}
        for cmd in commands:
            by_target.setdefault(cmd["to"], []).append(cmd)
        keep = []
        for target, group in by_target.items():
            group.sort(key=prio)
            keep.append(group[0])
        return keep

    # -------------------------------------------------------------- execution
    def _execute_commands(self, raw_commands):
        if not raw_commands:
            return
        # 旧调度可能把两辆车同时指进同一格：判定为迎面互堵。
        by_target = {}
        for cmd in raw_commands:
            by_target.setdefault(cmd["to"], []).append(cmd)

        conflict_targets = {t for t, group in by_target.items() if len(group) > 1}
        normal_cmds = [c for c in raw_commands if c["to"] not in conflict_targets]

        # 同目标互堵：两车都不动，指令挂起，回报永不到达。
        for target in conflict_targets:
            group = by_target[target]
            for cmd in group:
                car = self.cars[cmd["car"]]
                command = self._record_command(cmd, status="conflict", note="迎面互堵：同拍争用同一格")
                report = self._make_report(
                    car, cmd, status="missing", note="冲突指令无到位回报", command_id=command["id"]
                )
                car["pending"] = {
                    "command_id": command["id"],
                    "report_id": report["id"],
                    "from": cmd["from"],
                    "to": cmd["to"],
                    "order_id": cmd["order_id"],
                    "issued_tick": self.tick_no,
                    "kind": "conflict",
                }
                car["status"] = "pending"
            self._event(
                "conflict",
                f"第 {self.tick_no} 拍互堵："
                + "、".join(f"{c['car']} 车 {pos_label(c['from'])}→{pos_label(c['to'])}" for c in group)
                + f" 同时争用 {pos_label(target)}，两边均未收到回单。",
            )

        occupied_at_start = {car["pos"]: car["id"] for car in self.cars.values()}
        reserved_all = set()
        for car in self.cars.values():
            if car.get("pending"):
                reserved_all.add(car["pending"]["from"])
                reserved_all.add(car["pending"]["to"])

        for cmd in normal_cmds:
            car = self.cars[cmd["car"]]
            target = cmd["to"]
            if target in occupied_at_start and occupied_at_start[target] != car["id"]:
                self._record_command(cmd, status="blocked", note="目标格拍初有车")
                continue
            if target in reserved_all:
                self._record_command(cmd, status="blocked", note="目标格被未回报的起止位置保留")
                continue
            command = self._record_command(cmd, status="issued")
            order = self.orders[cmd["order_id"]]
            car["pos"] = target
            car["moves"] += 1
            order["steps"] += 1
            car["reached"].append({"tick": self.tick_no, "pos": target})
            if target == order["dest"]:
                # 到位后仍需回报确认，交付在回报到达时结算。
                pass
            held = car["hold"]
            report = self._make_report(
                car,
                cmd,
                status="held" if held else "delivered",
                note="操作员暂扣回报" if held else "到位回报已确认",
                command_id=command["id"],
                command_tick=self.tick_no,
            )
            if held:
                car["pending"] = {
                    "command_id": command["id"],
                    "report_id": report["id"],
                    "from": cmd["from"],
                    "to": cmd["to"],
                    "order_id": cmd["order_id"],
                    "issued_tick": self.tick_no,
                    "kind": "report",
                }
                car["status"] = "pending"
                report["held_since"] = self.tick_no
                self._event(
                    "report_held",
                    f"第 {self.tick_no} 拍 {car['id']} 车到位回报被暂扣："
                    f"{pos_label(cmd['from'])}→{pos_label(cmd['to'])}，车辆锁定，起止格保留。",
                )
            else:
                self._on_report_delivered(report)

    def _record_command(self, cmd, status, note=""):
        command = {
            "id": f"C-{next(self._command_seq):05d}",
            "tick": self.tick_no,
            "car": cmd["car"],
            "order_id": cmd["order_id"],
            "from": cmd["from"],
            "to": cmd["to"],
            "strategy": cmd.get("strategy", ""),
            "status": status,
            "note": note,
        }
        self.commands.append(command)
        self.commands = self.commands[-500:]
        return command

    def _make_report(self, car, cmd, status, note="", command_id=None, command_tick=None):
        report = {
            "id": f"R-{next(self._report_seq):05d}",
            "tick": command_tick if command_tick is not None else self.tick_no,
            "arrived_tick": None if status in ("held", "missing", "voided") else self.tick_no,
            "car": car["id"],
            "order_id": cmd["order_id"],
            "from": cmd["from"],
            "to": cmd["to"],
            "command_id": command_id,
            "status": status,
            "note": note,
            "held_since": None,
        }
        self.reports.append(report)
        self.reports = self.reports[-500:]
        return report

    # --------------------------------------------------------------- reports
    def set_hold(self, car_id, hold=True):
        with self.lock:
            car = self.cars[car_id]
            car["hold"] = bool(hold)
            self._event(
                "hold_toggle",
                f"{car_id} 车回报暂扣已{'开启' if hold else '关闭'}。",
            )
            return car["hold"]

    def release_reports(self, car_id=None, report_id=None):
        """放行暂扣回报；放行后按原单结算，且只结算一次。"""
        with self.lock:
            released = []
            for car in self.cars.values():
                if car_id is not None and car["id"] != car_id:
                    continue
                if car_id is not None:
                    # 「放行」同时解除该车的暂扣闸门，避免后续回报继续被扣。
                    car["hold"] = False
                p = car.get("pending")
                if not p or p["kind"] != "report":
                    continue
                report = next((r for r in self.reports if r["id"] == p["report_id"]), None)
                if report is None or report["status"] != "held":
                    continue
                if report_id is not None and report["id"] != report_id:
                    continue
                report["status"] = "delivered"
                report["arrived_tick"] = self.tick_no
                report["note"] = "操作员放行，到位回报确认"
                car["pending"] = None
                car["status"] = "idle"
                if car_id is not None:
                    car["hold"] = False
                self._on_report_delivered(report)
                released.append(report["id"])
                self._event(
                    "report_released",
                    f"{car['id']} 车回报放行：{pos_label(report['from'])}→{pos_label(report['to'])}。",
                )
            self._check_round_complete()
            return released

    def _on_report_delivered(self, report):
        if report["status"] == "voided":
            return
        order = self.orders.get(report["order_id"])
        car = self.cars[report["car"]]
        if order is None:
            return
        if order["status"] == "delivered":
            return
        if car["pos"] == order["dest"]:
            self._deliver(order, car)

    def _deliver(self, order, car):
        if order["status"] == "delivered":
            return False
        order["status"] = "delivered"
        order["delivered_tick"] = self.tick_no
        order["delivery_count"] += 1
        self.orders_delivered += 1
        self.delivery_records.append(
            {
                "order_id": order["id"],
                "car": car["id"],
                "tick": self.tick_no,
                "round": self.round["no"],
            }
        )
        self.round["arrivals"][car["id"]] = self.tick_no
        self._event(
            "delivered",
            f"第 {self.tick_no} 拍 {car['id']} 车送达 {order['id']}（{order['origin_label']}→{order['dest_label']}）。",
        )
        return True

    def _check_round_complete(self):
        if self.round["status"] != "active":
            return
        order_ids = list(self.round["orders"].values())
        if order_ids and all(self.orders[oid]["status"] == "delivered" for oid in order_ids):
            self.round["status"] = "completed"
            self.round["completed_tick"] = self.tick_no
            elapsed = self.tick_no - self.round["start_tick"]
            record = dict(self.round)
            record["elapsed"] = elapsed
            self.rounds.append(record)
            for car in self.cars.values():
                car["order_id"] = None
                car["status"] = "idle"
                car["pending"] = None
                # 保留操作员的暂扣开关，跨轮生效，便于下一轮复现闸门场景。
            self._event(
                "round_complete",
                f"第 {self.round['no']} 轮到齐：历时 {elapsed} 拍"
                f"（{', '.join(f'{c}@{t}' for c, t in self.round['arrivals'].items())}）。",
            )

    # ------------------------------------------------------------ diagnostics
    def diagnostics(self):
        """只读诊断：互堵 / 等回报 / 畅通。"""
        with self.lock:
            pending_cars = []
            for car in self.cars.values():
                p = car.get("pending")
                if p:
                    report = next((r for r in self.reports if r["id"] == p["report_id"]), None)
                    pending_cars.append(
                        {
                            "car": car["id"],
                            "order_id": p["order_id"],
                            "position": car["pos"],
                            "position_label": pos_label(car["pos"]),
                            "from": p["from"],
                            "to": p["to"],
                            "step": f"{pos_label(p['from'])}→{pos_label(p['to'])}",
                            "pending_since": p["issued_tick"],
                            "kind": p["kind"],
                            "report_status": report["status"] if report else "missing",
                            "report_id": p["report_id"],
                        }
                    )

            mutual = False
            groups = []
            for i, a in enumerate(pending_cars):
                for b in pending_cars[i + 1:]:
                    if a["to"] == b["to"] or {a["from"], a["to"]} & {b["from"], b["to"]}:
                        mutual = True
                        groups.append([a, b])

            blocked = []
            for car in self.cars.values():
                if car.get("pending"):
                    continue
                if car["order_id"] is None:
                    continue
                oid = car["order_id"]
                if self.orders[oid]["status"] == "delivered":
                    continue
                nxt = _bfs_next(car["pos"], self.orders[oid]["dest"])
                if nxt is None:
                    continue
                for p in pending_cars:
                    if nxt in (p["from"], p["to"]):
                        blocked.append(
                            {
                                "car": car["id"],
                                "order_id": oid,
                                "position": car["pos"],
                                "position_label": pos_label(car["pos"]),
                                "wants": pos_label(nxt),
                                "waiting_on": p["car"],
                            }
                        )
                        break

            if mutual:
                verdict = "mutual_block"
                label = "互堵"
                if len(groups) >= 1 and len({x["car"] for x in groups[0]}) == 2:
                    a, b = groups[0]
                    summary = (
                        f"互堵：{a['car']} 车（{a['order_id']}）在 {a['position_label']}，"
                        f"{b['car']} 车（{b['order_id']}）在 {b['position_label']}，"
                        f"同拍争用 {pos_label(a['to'])}，两边回报均未到达。"
                    )
                else:
                    summary = "互堵：检测到未回报指令的起止位置相互占用。"
            elif pending_cars:
                verdict = "waiting_report"
                label = "等回报"
                p = pending_cars[0]
                summary = (
                    f"等回报：{p['car']} 车（{p['order_id']}）在 {p['position_label']}，"
                    f"步骤 {p['step']} 的回报状态为 {p['report_status']}，车辆不能接令。"
                )
            else:
                verdict = "clear"
                label = "畅通"
                summary = "当前无未回报指令，调度可继续发车。"

            return {
                "verdict": verdict,
                "label": label,
                "summary": summary,
                "items": pending_cars,
                "blocked": blocked,
                "conflict_groups": groups,
                "mode": self.mode,
                "tick": self.tick_no,
                "positions": {cid: car["pos"] for cid, car in self.cars.items()},
                "read_only": True,
            }

    # --------------------------------------------------------- hotfix/rollback
    def hotfix(self):
        """立即热修：同一进程内切换策略并回收互堵指令，车辆位置不变。"""
        with self.lock:
            previous = self.mode
            reconciled = []
            for car in self.cars.values():
                p = car.get("pending")
                if not p or p.get("kind") != "conflict":
                    continue
                for cmd in self.commands:
                    if cmd["id"] == p["command_id"]:
                        cmd["status"] = "voided"
                        cmd["note"] = "热修回收互堵指令，车辆未位移"
                for report in self.reports:
                    if report["id"] == p["report_id"]:
                        report["status"] = "voided"
                        report["note"] = "互堵指令作废，不产生重复交付"
                reconciled.append(
                    {
                        "car": car["id"],
                        "order_id": p["order_id"],
                        "position": car["pos"],
                        "from": p["from"],
                        "to": p["to"],
                    }
                )
                car["pending"] = None
                car["status"] = "idle"
            self.mode = "fixed"
            if previous != "fixed":
                self.scheduler_version += 1
            self.hotfix_count += 1
            self._scheduler_event(
                "hotfix",
                "热修完成：切换为含避让的调度策略，"
                + (
                    "回收互堵指令 "
                    + "、".join(f"{r['car']} 车 {r['order_id']}（{pos_label(r['position'])} 未动）" for r in reconciled)
                    if reconciled
                    else "当前无互堵指令可回收"
                )
                + "。车位未重置。",
            )
            return {
                "ok": True,
                "pid": os.getpid(),
                "previous_mode": previous,
                "mode": self.mode,
                "scheduler_version": self.scheduler_version,
                "reconciled": reconciled,
                "tick": self.tick_no,
                "positions": {cid: car["pos"] for cid, car in self.cars.items()},
            }

    def rollback(self):
        """回退从下一轮生效：当前轮继续用热修策略跑完。"""
        with self.lock:
            self.pending_rollback = True
            self._scheduler_event(
                "rollback_requested",
                "已登记回退：当前轮继续运行，下一轮起切回旧调度（只许直行）。",
            )
            return {
                "ok": True,
                "pid": os.getpid(),
                "mode": self.mode,
                "pending_rollback": self.pending_rollback,
                "effective": "next_round",
                "tick": self.tick_no,
            }

    # ----------------------------------------------------------------- events
    def _event(self, kind, message):
        self.events.append(
            {"id": next(self._event_seq), "tick": self.tick_no, "kind": kind, "message": message}
        )
        self.events = self.events[-300:]

    def _scheduler_event(self, kind, message):
        self.scheduler_events.append(
            {
                "id": next(self._event_seq),
                "tick": self.tick_no,
                "kind": kind,
                "message": message,
                "pid": os.getpid(),
            }
        )
        self.scheduler_events = self.scheduler_events[-100:]
        self._event(kind, message)

    # --------------------------------------------------------------- snapshot
    def snapshot(self):
        with self.lock:
            diag = self.diagnostics()
            cars = []
            for car in self.cars.values():
                order = self.orders.get(car["order_id"]) if car["order_id"] else None
                cars.append(
                    {
                        "id": car["id"],
                        "label": car["label"],
                        "pos": car["pos"],
                        "pos_label": pos_label(car["pos"]),
                        "status": car["status"],
                        "status_label": "待回报" if car["status"] == "pending" else "空闲",
                        "pending": car["pending"],
                        "hold": car["hold"],
                        "order_id": car["order_id"],
                        "order": order,
                        "moves": car["moves"],
                    }
                )
            active = [o for o in self.orders.values() if o["status"] in ("assigned", "in_transit")]
            queued = [o for o in self.orders.values() if o["status"] == "queued"]
            delivered = [o for o in self.orders.values() if o["status"] == "delivered"]
            return {
                "pid": os.getpid(),
                "now": time.time(),
                "uptime": round(time.time() - self.started_at, 3),
                "tick": self.tick_no,
                "running": self.running,
                "tick_ms": self.tick_ms,
                "mode": self.mode,
                "mode_label": "旧调度 v1 · 只许直行" if self.mode == "legacy" else "热修调度 v2 · 含避让",
                "scheduler_version": self.scheduler_version,
                "pending_rollback": self.pending_rollback,
                "hotfix_count": self.hotfix_count,
                "rollback_count": self.rollback_count,
                "scheduler_events": list(reversed(self.scheduler_events[-20:])),
                "round": self.round,
                "rounds": self.rounds[-20:],
                "cars": cars,
                "track": {
                    "stations": STATIONS,
                    "cells": [1, 2, 3, 4, 5],
                    "siding": SIDING,
                    "siding_at": PASS_CELL,
                    "adjacent": ADJACENT,
                    "labels": CELL_LABELS,
                },
                "orders": {
                    "active": active,
                    "queued_count": len(queued),
                    "queued_next": queued[:8],
                    "delivered_count": len(delivered),
                    "delivered_recent": delivered[-10:],
                },
                "reports": list(reversed(self.reports[-80:])),
                "commands": list(reversed(self.commands[-80:])),
                "events": list(reversed(self.events[-60:])),
                "diagnostics": diag,
                "calibration": self.calibration(),
                "stats": {
                    "orders_received": self.orders_received,
                    "orders_delivered": self.orders_delivered,
                    "delivery_records": len(self.delivery_records),
                    "duplicate_deliveries": self.orders_delivered - len({d["order_id"] for d in self.delivery_records}),
                    "commands": len(self.commands),
                    "reports": len(self.reports),
                },
            }

    # ------------------------------------------------------------- calibration
    def calibration(self):
        """实时校核三条硬指标：单车 6 拍、修复轮 ≤12 拍、无重复交付。"""
        single = self.selfcheck_single_car()
        fixed_rounds = [r for r in self.rounds if r.get("elapsed") is not None]
        last_fixed = fixed_rounds[-1]["elapsed"] if fixed_rounds else None
        return {
            "single_car_ticks": single["simulated_ticks"],
            "single_car_passed": single["passed"],
            "last_round_elapsed": last_fixed,
            "last_round_within_12": (last_fixed is not None and last_fixed <= 12),
            "duplicate_deliveries": self.orders_delivered
            - len({d["order_id"] for d in self.delivery_records}),
        }

    # ------------------------------------------------------------- self-check
    def selfcheck_single_car(self):
        """单车 0→6 基准：无对向车时正好 6 拍。"""
        sim = TrackEngine(car_ids=("M",), auto_orders=False, tick_ms=self.tick_ms)
        sim.auto_orders = False
        with sim.lock:
            sim.enqueue_order(0)
        for _ in range(20):
            sim.tick()
            if sim.round["status"] == "completed":
                break
        elapsed = sim.round["completed_tick"] - sim.round["start_tick"]
        return {
            "route": "料库站→1→2→3→4→5→产线站",
            "shortest_path_cells": ROUTE_LENGTH,
            "simulated_ticks": elapsed,
            "passed": elapsed == ROUTE_LENGTH,
            "delivered": [o["id"] for o in sim.orders.values() if o["status"] == "delivered"],
        }
