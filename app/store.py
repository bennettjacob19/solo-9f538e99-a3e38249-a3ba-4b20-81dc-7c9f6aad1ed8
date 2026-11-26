"""Order store, orchestration and persistence / restart reconciliation.

The web process owns order acceptance, capacity reservation and the order
state machine.  The actual ledger/alarm reads and association run on two
executor *clients* (see :mod:`app.machine` for the in-process implementation
and :class:`app.httpclient.HttpExecutorClient` for real remote processes).

Accepting an order immediately reserves ledger capacity on both machines
according to the chosen placement.  Reservations are released when the order
finishes, succeeds or fails.  All web state needed to survive a web-process
restart (order ids, placements, live reservations, pause status and cumulative
actual read counts) is atomically persisted to a data volume.
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional

from .engine import (
    MAX_DEVICES,
    MACHINES,
    Alarm,
    Assignment,
    LedgerRow,
    evaluate_plan,
    parse_alarms,
    parse_ledger,
)
from .machine import get_local_cluster
from .stateio import dump_json_atomic, load_json

# Timing of the simulated pipeline (seconds). Env overridable for e2e drills.
LOAD_STEP = float(os.environ.get("LOAD_STEP", "0.35"))
ASSOC_STEP = float(os.environ.get("ASSOC_STEP", "0.12"))
PAUSE_POLL = float(os.environ.get("PAUSE_POLL", "0.2"))
RESULT_POLL = float(os.environ.get("RESULT_POLL", "0.15"))
RPC_RETRY_POLL = float(os.environ.get("RPC_RETRY_POLL", "0.5"))
ORDER_TIMEOUT = float(os.environ.get("ORDER_TIMEOUT", "300"))

# Order lifecycle.
STATUS_REJECTED = "rejected"
STATUS_LOADING = "loading"
STATUS_PAUSED = "paused"
STATUS_RUNNING = "running"
STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"
FINAL_STATUSES = (STATUS_REJECTED, STATUS_SUCCEEDED, STATUS_FAILED)

MACHINE_PHASE_TERMINAL = ("succeeded", "failed")


def _now() -> str:
    return datetime.now().strftime("%H:%M:%S")


@dataclass
class Order:
    order_id: str
    quota: int
    per_machine_alarms: Dict[str, List[Alarm]]
    per_machine_ledger: Dict[str, List[LedgerRow]]
    pause_after_load: bool
    fail_machine: Optional[str] = None

    status: str = STATUS_LOADING
    created_at: str = field(default_factory=_now)
    finished_at: Optional[str] = None
    reject_reason: Optional[str] = None
    fail_reason: Optional[str] = None

    # reservation / accounting
    reserved: Dict[str, int] = field(default_factory=lambda: {m: 0 for m in MACHINES})
    loaded_rows: Dict[str, int] = field(default_factory=lambda: {m: 0 for m in MACHINES})
    planned_cross: int = 0
    cross_detail: Dict[str, int] = field(default_factory=dict)
    actual_cross: int = 0
    actual_detail: Dict[str, int] = field(default_factory=lambda: {
        "alarm_cross": 0, "ledger_cross": 0, "load_cross": 0, "query_cross": 0,
    })
    assignments: List[Assignment] = field(default_factory=list)
    events: List[Dict[str, str]] = field(default_factory=list)

    # placement-aware extensions
    placements: Dict[str, List[str]] = field(
        default_factory=lambda: {m: [] for m in MACHINES})
    load_cross_by_machine: Dict[str, int] = field(
        default_factory=lambda: {m: 0 for m in MACHINES})
    ledger_sources: Dict[str, Optional[str]] = field(default_factory=dict)
    machine_reads: Dict[str, Dict[str, int]] = field(default_factory=dict)
    side_status: Dict[str, str] = field(
        default_factory=lambda: {m: "idle" for m in MACHINES})
    side_views: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    released: bool = False

    # threading controls for the pause gate / orchestrator
    _go: threading.Event = field(default_factory=threading.Event)
    _fail_armed: threading.Event = field(default_factory=threading.Event)
    _worker: Optional[threading.Thread] = None
    _fail_applied: bool = False

    def log(self, message: str) -> None:
        self.events.append({"time": _now(), "message": message})

    # Naming aliases for the "装载位置" concept.
    @property
    def placement(self) -> Dict[str, List[str]]:
        return self.placements

    @property
    def load_plan(self) -> Dict[str, List[str]]:
        return self.placements

    # ------------------------------------------------------------ serialization
    def to_dict(self, public: bool = False) -> Dict[str, Any]:
        assignment_dicts = [dict(vars(a)) for a in self.assignments]
        results: List[Dict[str, Any]] = []
        if self.status == STATUS_SUCCEEDED:
            results = [dict(row) for row in assignment_dicts]
        if public and self.status not in (STATUS_SUCCEEDED,):
            # "整单成功才显示班组": never expose planned team names while the
            # order is still active.  Dispatch descriptors stay visible.
            safe: List[Dict[str, Any]] = []
            for row in assignment_dicts:
                row = dict(row)
                row["team"] = None
                safe.append(row)
            assignment_dicts = safe
        return {
            "order_id": self.order_id,
            "quota": self.quota,
            "status": self.status,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "reject_reason": self.reject_reason,
            "fail_reason": self.fail_reason,
            "pause_after_load": self.pause_after_load,
            "fail_machine": self.fail_machine,
            "reserved": dict(self.reserved),
            "loaded_rows": dict(self.loaded_rows),
            "planned_cross": self.planned_cross,
            "cross_detail": dict(self.cross_detail),
            "actual_cross": self.actual_cross,
            "actual_detail": dict(self.actual_detail),
            "assignments": assignment_dicts,
            # Final result rows: populated only after whole-order success.
            "results": results,
            "events": list(self.events),
            "placements": {m: list(self.placements.get(m, [])) for m in MACHINES},
            "loads": {m: len(self.placements.get(m, [])) for m in MACHINES},
            "load_cross_by_machine": dict(self.load_cross_by_machine),
            "ledger_sources": dict(self.ledger_sources),
            "machine_reads": {m: dict(v) for m, v in self.machine_reads.items()},
            "actual_cross_by_machine": {
                m: int((self.machine_reads.get(m) or {}).get("cross", 0))
                for m in MACHINES
            },
            "side_status": dict(self.side_status),
            "released": self.released,
            "inputs": {
                m: {
                    "alarms": [dict(vars(a)) for a in self.per_machine_alarms[m]],
                    "ledger": [dict(vars(r)) for r in self.per_machine_ledger[m]],
                }
                for m in MACHINES
            },
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Order":
        inputs = d.get("inputs", {})
        per_alarms: Dict[str, List[Alarm]] = {}
        per_ledger: Dict[str, List[LedgerRow]] = {}
        for m in MACHINES:
            mi = inputs.get(m, {})
            per_alarms[m] = [Alarm(a["alarm_id"], a["device_id"])
                             for a in mi.get("alarms", [])]
            per_ledger[m] = [LedgerRow(r["device_id"], r["team"])
                             for r in mi.get("ledger", [])]

        known_assignment = {
            "alarm_id", "device_id", "machine", "team", "ledger_cross",
            "alarm_cross", "source", "ledger_source", "ledger_loaded",
            "ledger_query",
        }
        assignments = [
            Assignment(**{k: v for k, v in a.items() if k in known_assignment})
            for a in d.get("assignments", [])
        ]
        order = cls(
            order_id=d["order_id"],
            quota=int(d.get("quota", 0)),
            per_machine_alarms=per_alarms,
            per_machine_ledger=per_ledger,
            pause_after_load=bool(d.get("pause_after_load")),
            fail_machine=d.get("fail_machine"),
        )
        for key in (
            "status", "created_at", "finished_at", "reject_reason",
            "fail_reason", "planned_cross", "cross_detail", "actual_cross",
            "actual_detail", "events", "placements", "load_cross_by_machine",
            "ledger_sources", "machine_reads", "side_status", "released",
            "loaded_rows",
        ):
            if key in d:
                setattr(order, key, d[key])
        order.assignments = assignments
        # restored live reservations
        if isinstance(d.get("reserved"), dict):
            order.reserved = {m: int(d["reserved"].get(m, 0)) for m in MACHINES}
        order.side_views = {}
        # A restored paused order must wait for a fresh resume event.
        order._go = threading.Event()
        order._fail_armed = threading.Event()
        if order.fail_machine:
            order._fail_armed.set()
        return order


class Store:
    """Thread-safe holder of machine capacities, orders and executor clients."""

    def __init__(
        self,
        initial_capacities: Optional[Dict[str, int]] = None,
        data_dir: Optional[str] = None,
        *,
        machine_urls: Optional[Dict[str, str]] = None,
        clients: Optional[Dict[str, Any]] = None,
        state_file: Optional[str] = None,
        **kwargs: Any,
    ):
        self._lock = threading.RLock()
        cap = dict(initial_capacities or {m: 20 for m in MACHINES})
        self.capacities: Dict[str, int] = {m: int(cap.get(m, 20)) for m in MACHINES}
        self.reserved: Dict[str, int] = {m: 0 for m in MACHINES}
        self.orders: Dict[str, Order] = {}
        self._seq = 0

        # Accept common naming variants for file-vs-directory persistence.
        if state_file is None:
            for alias in ("state_path", "persist_path", "db_path", "state_json"):
                value = kwargs.get(alias)
                if isinstance(value, str) and value:
                    state_file = value
                    break
        if data_dir is None:
            for alias in ("persist_dir", "volume_dir", "storage_dir"):
                value = kwargs.get(alias)
                if isinstance(value, str) and value:
                    data_dir = value
                    break

        self.data_dir = data_dir or os.environ.get("WEB_DATA_DIR") \
            or os.environ.get("STORE_DATA_DIR")
        if state_file:
            # A caller may pass a directory-looking "persist_path"; normalise.
            if os.path.isdir(state_file) or not state_file.endswith(".json"):
                self.state_file = os.path.join(state_file, "web-state.json")
                self.data_dir = state_file
            else:
                self.state_file = state_file
                if not self.data_dir:
                    # Co-locate local executor persistence with the state file
                    # so same-path app restarts re-attach to the same cluster.
                    self.data_dir = os.path.dirname(os.path.abspath(state_file)) or None
        elif self.data_dir:
            self.state_file = os.path.join(self.data_dir, "web-state.json")
        elif os.environ.get("DATA_DIR") or os.environ.get("PERSIST_DIR") \
                or os.environ.get("STATE_DIR"):
            base = (os.environ.get("WEB_DATA_DIR") or os.environ.get("STORE_DATA_DIR")
                    or os.environ.get("DATA_DIR") or os.environ.get("PERSIST_DIR")
                    or os.environ.get("STATE_DIR"))
            self.data_dir = base
            self.state_file = os.path.join(base, "web-state.json")
        else:
            self.state_file = None

        # Executor clients: injected > remote HTTP > local co-located cluster.
        if clients is not None:
            self.clients = dict(clients)
        elif machine_urls:
            from .httpclient import HttpExecutorClient
            self.clients = {
                m: HttpExecutorClient(m, machine_urls[m]) for m in MACHINES
            }
        else:
            cluster = get_local_cluster(self.data_dir)
            self.clients = dict(cluster.clients)

        self._restore_state()
        self._reconcile_active_orders()

    # ------------------------------------------------------------ persistence
    def _persist(self) -> None:
        if not self.state_file:
            return
        with self._lock:
            payload = {
                "version": 1,
                "seq": self._seq,
                "capacities": self.capacities,
                "reserved": self.reserved,
                "orders": [o.to_dict() for o in self.orders.values()],
            }
            dump_json_atomic(self.state_file, payload)

    def _restore_state(self) -> None:
        if not self.state_file:
            return
        data = load_json(self.state_file, default=None)
        if not isinstance(data, dict):
            return
        self._seq = int(data.get("seq", 0))
        caps = data.get("capacities")
        if isinstance(caps, dict):
            for m in MACHINES:
                if m in caps:
                    self.capacities[m] = int(caps[m])
        for d in data.get("orders", []):
            try:
                order = Order.from_dict(d)
            except Exception:
                continue
            self.orders[order.order_id] = order
        # Live reservations are derived from active orders' persisted slots.
        self.reserved = {m: 0 for m in MACHINES}
        for order in self.orders.values():
            if order.status not in FINAL_STATUSES:
                for m in MACHINES:
                    self.reserved[m] += int(order.reserved.get(m, 0))
            else:
                order.reserved = {m: 0 for m in MACHINES}
                order.released = True
        # Make seq robust to a missing/corrupt envelope value.
        for oid in self.orders:
            digits = "".join(ch for ch in oid if ch.isdigit())
            if digits:
                self._seq = max(self._seq, int(digits))

    def _reconcile_active_orders(self) -> None:
        """Re-attach orchestrators after a web-process restart."""
        with self._lock:
            active = [
                o for o in self.orders.values()
                if o.status not in FINAL_STATUSES
            ]
            for order in active:
                if order.status == STATUS_PAUSED:
                    order.log("网页进程已重启：恢复暂停状态、装载位置、预留与实读数，等待继续")
                else:
                    order.log("网页进程已重启：重新接续两台执行器，已算完一侧直接取回结果")
                self._start_worker_locked(order)
        self._persist()

    # ------------------------------------------------------------------ state
    def remaining(self) -> Dict[str, int]:
        with self._lock:
            return {
                m: max(0, self.capacities[m] - self.reserved[m])
                for m in MACHINES
            }

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            active = [
                o.order_id for o in self.orders.values()
                if o.status not in FINAL_STATUSES
            ]
            return {
                "machines": {
                    m: {
                        "capacity": self.capacities[m],
                        "reserved": self.reserved[m],
                        "remaining": max(0, self.capacities[m] - self.reserved[m]),
                    }
                    for m in MACHINES
                },
                "orders": [o.to_dict(public=True) for o in self.orders.values()],
                "active_order_ids": active,
                "persisted": bool(self.state_file),
            }

    # ------------------------------------------------------------- config cap
    def set_capacity(self, machine: str, value: int) -> None:
        if machine not in MACHINES:
            raise ValueError(f"未知执行器：{machine}")
        if value < 0:
            raise ValueError("容量不能为负")
        with self._lock:
            active = [
                o.order_id for o in self.orders.values()
                if o.status not in FINAL_STATUSES
            ]
            if active:
                raise ValueError(f"有进行中的工单（{', '.join(active)}），暂不能调整容量")
            if value < self.reserved[machine]:
                raise ValueError(
                    f"容量不能小于已预留行数 {self.reserved[machine]}"
                )
            self.capacities[machine] = value
            self._persist()

    # ------------------------------------------------------------ submission
    def submit(
        self,
        quota: int,
        alarms_text: Dict[str, str],
        ledger_text: Dict[str, str],
        pause_after_load: bool,
    ) -> Order:
        """Parse, validate and accept (or reject) one order."""
        if quota < 0:
            raise ValueError("跨机行数额度必须为非负整数")

        per_machine_alarms: Dict[str, List[Alarm]] = {}
        per_machine_ledger: Dict[str, List[LedgerRow]] = {}
        errors: List[str] = []
        all_alarm_ids: set = set()
        all_ledger_devices: set = set()

        for machine in MACHINES:
            alarms, errs = parse_alarms(alarms_text.get(machine, ""))
            for e in errs:
                errors.append(f"{machine} 告警：{e}")
            rows, lerrs = parse_ledger(ledger_text.get(machine, ""))
            for e in lerrs:
                errors.append(f"{machine} 台账：{e}")

            for alarm in alarms:
                if alarm.alarm_id in all_alarm_ids:
                    errors.append(f"告警号在两台之间重复：{alarm.alarm_id}")
                all_alarm_ids.add(alarm.alarm_id)
            for row in rows:
                if row.device_id in all_ledger_devices:
                    errors.append(f"台账设备号在两台之间重复：{row.device_id}")
                all_ledger_devices.add(row.device_id)

            per_machine_alarms[machine] = alarms
            per_machine_ledger[machine] = rows

        if not all_alarm_ids:
            errors.append("至少需要录入一条告警")

        alarm_devices = {
            a.device_id for alarms in per_machine_alarms.values() for a in alarms
        }
        all_devices = alarm_devices | all_ledger_devices
        if len(all_devices) > MAX_DEVICES:
            errors.append(f"最多涉及 {MAX_DEVICES} 个设备，当前涉及 {len(all_devices)} 个")

        worker_to_start: Optional[Order] = None
        with self._lock:
            self._seq += 1
            order_id = f"O{self._seq:04d}"

            order = Order(
                order_id=order_id,
                quota=quota,
                per_machine_alarms=per_machine_alarms,
                per_machine_ledger=per_machine_ledger,
                pause_after_load=pause_after_load,
            )
            self.orders[order_id] = order

            if errors:
                order.status = STATUS_REJECTED
                order.reserved = {m: 0 for m in MACHINES}
                order.released = True
                order.reject_reason = "；".join(errors)
                order.finished_at = _now()
                order.log("录入校验失败：" + order.reject_reason)
                self._persist()
                return order

            plan: Any = evaluate_plan(
                per_machine_alarms,
                per_machine_ledger,
                quota,
                self.capacities,
                self.remaining(),
            )
            order.planned_cross = plan.cross_rows
            order.cross_detail = dict(plan.detail)
            order.placements = {m: list(plan.placements.get(m, [])) for m in MACHINES}
            order.load_cross_by_machine = dict(plan.load_cross_by_machine)
            order.ledger_sources = self._build_ledger_sources(per_machine_ledger)
            order.machine_reads = {m: {} for m in MACHINES}

            if not plan.feasible:
                order.status = STATUS_REJECTED
                order.reserved = {m: 0 for m in MACHINES}
                order.released = True
                order.reject_reason = plan.reason
                order.finished_at = _now()
                order.log("接单判定：" + plan.reason)
                self._persist()
                return order

            # Accept: reserve ledger capacity immediately by placement.
            order.reserved = dict(plan.loads)
            order.assignments = list(plan.assignments)
            for machine in MACHINES:
                self.reserved[machine] += plan.loads[machine]
            order.log(
                "接单成功并按装载位置立即预留："
                + "，".join(
                    f"{m} 装 {len(order.placements[m])} 行"
                    f"（{', '.join(order.placements[m]) or '空批'}）"
                    for m in MACHINES
                )
                + f"；预计跨机 {plan.cross_rows} 行 / 额度 {quota} 行"
            )
            self._persist()
            worker_to_start = order

        # Start outside the lock.
        if worker_to_start is not None:
            self._start_worker(worker_to_start)
        return order

    @staticmethod
    def _build_ledger_sources(per_machine_ledger) -> Dict[str, Optional[str]]:
        sources: Dict[str, Optional[str]] = {}
        for m in MACHINES:
            for row in per_machine_ledger[m]:
                sources[row.device_id] = m
        return sources

    # --------------------------------------------------------- pause / fail
    def resume(self, order_id: str) -> None:
        with self._lock:
            order = self._require_order(order_id)
            if order.status != STATUS_PAUSED:
                raise ValueError("工单不在暂停状态")
            order.status = STATUS_RUNNING
            order.log("人工继续执行")
            self._persist()
            order._go.set()

    def arm_failure(self, order_id: str, machine: str) -> None:
        """Arm a failure for ``machine`` (typically while paused).

        Arming while loading/running is also accepted: the orchestrator
        propagates the flag to the executor as soon as possible.
        """
        with self._lock:
            order = self._require_order(order_id)
            if machine not in MACHINES:
                raise ValueError(f"未知执行器：{machine}")
            if order.status in FINAL_STATUSES:
                raise ValueError("工单已结束，不能再设置失败模拟")
            order.fail_machine = machine
            order._fail_armed.set()
            order._fail_applied = False
            order.log(f"已设置失败模拟：{machine} 将在另一台完成后失败")
            self._persist()

    def _require_order(self, order_id: str) -> Order:
        if order_id not in self.orders:
            raise ValueError(f"工单不存在：{order_id}")
        return self.orders[order_id]

    def get_order(self, order_id: str) -> Order:
        with self._lock:
            return self._require_order(order_id)

    # ------------------------------------------------------------- workers
    def _start_worker_locked(self, order: Order) -> None:
        if order._worker is not None and order._worker.is_alive():
            return
        worker = threading.Thread(
            target=self._orchestrate_safely, args=(order,), daemon=True,
            name=f"web-order-{order.order_id}",
        )
        order._worker = worker
        worker.start()

    def _start_worker(self, order: Order) -> None:
        with self._lock:
            self._start_worker_locked(order)

    # Backwards-compatible private entry point name from the baseline store.
    def _run_order(self, order: Order) -> None:
        self._orchestrate_safely(order)

    def _orchestrate_safely(self, order: Order) -> None:
        try:
            self._orchestrate(order)
        except Exception as exc:  # pragma: no cover - defensive guard
            with self._lock:
                if order.status not in FINAL_STATUSES:
                    order.status = STATUS_FAILED
                    order.finished_at = _now()
                    order.fail_reason = f"网页编排内部异常：{exc}"
                    order.log(order.fail_reason)
                    self._persist()
        finally:
            self._release_reservation(order)

    # ------------------------------------------------- client invocation
    def _client(self, machine: str):
        return self.clients[machine]

    def _call_with_retry(self, order: Order, machine: str, method: str,
                         *args, retries: int = 120) -> Any:
        last_exc: Optional[Exception] = None
        for attempt in range(retries):
            try:
                return getattr(self._client(machine), method)(*args)
            except Exception as exc:  # transport / executor not ready
                last_exc = exc
                if attempt == 0:
                    with self._lock:
                        order.log(f"{machine} 暂不可用（{method}），持续重试中：{exc}")
                time.sleep(RPC_RETRY_POLL)
        raise RuntimeError(f"调用 {machine}.{method} 失败：{last_exc}")

    def _maybe_arm_failure(self, order: Order) -> None:
        with self._lock:
            fail_machine = order.fail_machine
            applied = order._fail_applied
        if not fail_machine or applied:
            return
        try:
            self._client(fail_machine).arm_failure(order.order_id)
            with self._lock:
                order._fail_applied = True
        except Exception as exc:  # retried on the next poll iteration
            with self._lock:
                order.log(f"{fail_machine} 失败模拟标记暂未送达：{exc}")

    def _spec_for(self, order: Order, machine: str) -> Dict[str, Any]:
        batch = [
            {"device_id": device, "source": order.ledger_sources.get(device)}
            for device in order.placements.get(machine, [])
        ]
        mine = [a for a in order.assignments if a.machine == machine]
        dispatches = [a.dispatch_ref() for a in mine]
        ledger_sources = {a.device_id: a.ledger_source for a in mine}
        # Include sources for every batch device too (for completeness).
        for item in batch:
            ledger_sources.setdefault(item["device_id"], item["source"])
        return {
            "batch": batch,
            "dispatches": dispatches,
            "ledger_sources": ledger_sources,
            "loaded_devices": list(order.placements.get(machine, [])),
            "fail_machine": order.fail_machine,
        }

    def _orchestrate(self, order: Order) -> None:
        oid = order.order_id

        # A web restart after resume restores RUNNING: continue without the
        # pause gate.  Capture this before any phase touches the status.
        with self._lock:
            resume_immediately = order.status == STATUS_RUNNING

        # 1) Persist local entry data on each machine + register execution spec.
        for machine in MACHINES:
            alarms_payload = [
                {"alarm_id": a.alarm_id, "device_id": a.device_id}
                for a in order.per_machine_alarms[machine]
            ]
            ledger_payload = [
                {"device_id": r.device_id, "team": r.team}
                for r in order.per_machine_ledger[machine]
            ]
            self._call_with_retry(
                order, machine, "save_entries", oid,
                alarms_payload, ledger_payload,
            )
            self._call_with_retry(
                order, machine, "prepare", oid, self._spec_for(order, machine),
            )

        # 2) Load each machine's single batch (idempotent after restart).
        #    Do not regress a restored RUNNING/PAUSED status to LOADING.
        with self._lock:
            if order.status not in (STATUS_RUNNING, STATUS_PAUSED):
                order.status = STATUS_LOADING
            order.log("两台执行器开始各装本单唯一一批台账")
            self._persist()

        for machine in MACHINES:
            view = self._call_with_retry(order, machine, "load", oid)
            with self._lock:
                self._merge_view(order, machine, view)
                order.log(
                    f"{machine} 本批装载完成：{view.get('loaded_rows', 0)} 行；"
                    f"该机累计跨机实读 {view.get('reads', {}).get('cross', 0)} 行"
                )
                self._persist()

        # 3) Pause gate.  A restored RUNNING order skips the gate.
        if order.pause_after_load and not resume_immediately:
            with self._lock:
                order.status = STATUS_PAUSED
                order.log("台账已按装载位置装完，工单暂停；期间其他工单可按余量接入")
                self._persist()
            while not order._go.wait(timeout=PAUSE_POLL):
                pass
            with self._lock:
                if order.status == STATUS_PAUSED:
                    order.status = STATUS_RUNNING
                self._persist()
        else:
            with self._lock:
                order.status = STATUS_RUNNING
                self._persist()

        # 4) Arm simulated failure then start both executors (idempotent).
        self._maybe_arm_failure(order)
        for machine in MACHINES:
            self._call_with_retry(order, machine, "start", oid)

        # 5) Poll both sides; finished sides keep serving persisted results.
        deadline = time.time() + ORDER_TIMEOUT
        while True:
            self._maybe_arm_failure(order)
            all_terminal = True
            for machine in MACHINES:
                try:
                    view = self._client(machine).fetch(oid)
                except Exception as exc:
                    view = None
                    with self._lock:
                        order.log(f"{machine} 结果取回失败，将重试：{exc}")
                if view is not None:
                    with self._lock:
                        self._merge_view(order, machine, view)
                with self._lock:
                    phase = order.side_status.get(machine)
                if phase not in MACHINE_PHASE_TERMINAL:
                    all_terminal = False
            with self._lock:
                self._persist()
            if all_terminal:
                break
            if time.time() > deadline:
                raise TimeoutError("等待两台执行器结果超时")
            time.sleep(RESULT_POLL)

        # 6) Settle the whole order under the store lock.
        with self._lock:
            self._settle(order)
            self._persist()

    def _merge_view(self, order: Order, machine: str, view: Dict[str, Any]) -> None:
        order.loaded_rows[machine] = int(view.get("loaded_rows", 0))
        reads = view.get("reads") or {}
        order.machine_reads[machine] = {
            k: int(reads.get(k, 0)) for k in
            ("cross", "alarm_cross", "ledger_cross", "load_cross", "query_cross")
        }
        order.side_status[machine] = view.get("phase", order.side_status.get(machine))
        order.side_views[machine] = view

        agg = {"alarm_cross": 0, "ledger_cross": 0, "load_cross": 0, "query_cross": 0}
        cross_total = 0
        for m in MACHINES:
            mr = order.machine_reads.get(m) or {}
            for k in agg:
                agg[k] += int(mr.get(k, 0))
            cross_total += int(mr.get("cross", 0))
        order.actual_detail = agg
        order.actual_cross = cross_total

    def _settle(self, order: Order) -> None:
        oid = order.order_id
        failed = []
        for m in MACHINES:
            view = order.side_views.get(m) or {}
            if view.get("phase") == STATUS_FAILED:
                failed.append((m, view.get("error") or f"{m} 执行失败"))

        if failed:
            messages = "；".join(f"[{m}] {err}" for m, err in failed)
            order.status = STATUS_FAILED
            order.finished_at = _now()
            order.fail_reason = messages
            # One side failed -> the whole order yields no result rows.
            order.assignments = []
            order.log("一台失败导致整单无结果；已实际发生的跨机读取照常计入："
                      f"{order.actual_cross} 行。{messages}")
            return

        rows_by_alarm: Dict[str, Dict[str, Any]] = {}
        for m in MACHINES:
            view = order.side_views.get(m) or {}
            for row in view.get("rows", []):
                rows_by_alarm[row["alarm_id"]] = row

        results: List[Assignment] = []
        for planned in order.assignments:
            row = rows_by_alarm.get(planned.alarm_id)
            if row is None:
                # Defensive: an alarm without a side result is a failure.
                order.status = STATUS_FAILED
                order.finished_at = _now()
                order.fail_reason = f"告警 {planned.alarm_id} 缺少执行结果"
                order.assignments = []
                order.log(order.fail_reason)
                return
            results.append(Assignment(
                alarm_id=planned.alarm_id,
                device_id=planned.device_id,
                machine=row.get("machine") or planned.machine,
                team=row.get("team"),
                ledger_cross=bool(row.get("ledger_cross", planned.ledger_cross)),
                alarm_cross=bool(row.get("alarm_cross", planned.alarm_cross)),
                source=planned.source,
                ledger_source=planned.ledger_source,
                ledger_loaded=bool(row.get("ledger_loaded", planned.ledger_loaded)),
                ledger_query=bool(row.get("ledger_query", planned.ledger_query)),
            ))

        order.assignments = results
        order.status = STATUS_SUCCEEDED
        order.finished_at = _now()
        order.log(
            f"整单成功：每个告警一行共 {len(results)} 行，"
            f"跨机实读 {order.actual_cross} 行（额度 {order.quota} 行）"
        )

    def _release_reservation(self, order: Order) -> None:
        with self._lock:
            if order.released:
                return
            for machine in MACHINES:
                self.reserved[machine] = max(
                    0, self.reserved[machine] - int(order.reserved.get(machine, 0))
                )
            order.reserved = {m: 0 for m in MACHINES}
            order.released = True
            if order.status in FINAL_STATUSES and order.status != STATUS_REJECTED:
                order.log("成功/失败均已释放两台预留的台账容量")
            self._persist()
