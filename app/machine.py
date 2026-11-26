"""Executor machine node: locally entered data + real read accounting + runs.

A *machine node* represents one of M1 / M2.  In the docker-compose deployment
each node runs in its own process (see :mod:`app.machine_server`) and talks to
its peer over real HTTP.  In unit tests / single-process mode two nodes are
wired together with direct in-process peer calls; every cross-machine read
still goes through the peer transport boundary and is billed per row, so the
accounting code paths are identical.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from .stateio import dump_json_atomic, load_json

MACHINES = ("M1", "M2")

# Execution phases (machine side).
PH_PREPARED = "prepared"
PH_LOADING = "loading"
PH_LOADED = "loaded"
PH_RUNNING = "running"
PH_SUCCEEDED = "succeeded"
PH_FAILED = "failed"
TERMINAL_PHASES = (PH_SUCCEEDED, PH_FAILED)

READ_KEYS = ("cross", "alarm_cross", "ledger_cross", "load_cross", "query_cross")


def zero_reads() -> Dict[str, int]:
    return {k: 0 for k in READ_KEYS}


class PeerTransport:
    """Boundary through which a node really reads from another machine."""

    def read_alarm(self, machine: str, order_id: str, alarm_id: str) -> Dict[str, Any]:
        raise NotImplementedError

    def read_ledger(self, machine: str, order_id: str, device_id: str) -> Dict[str, Any]:
        raise NotImplementedError

    def peer_view(self, machine: str, order_id: str) -> Dict[str, Any]:
        raise NotImplementedError


class MachineNode:
    """One executor's persistent entries and per-order execution state."""

    def __init__(
        self,
        machine: str,
        data_path: Optional[str] = None,
        peer: Optional[PeerTransport] = None,
    ):
        if machine not in MACHINES:
            raise ValueError(f"未知执行器：{machine}")
        self.machine = machine
        self.data_path = data_path
        self.peer = peer
        self._lock = threading.RLock()
        # order_id -> {"alarms": [...], "ledger": [...]}  (本机录入数据)
        self.entries: Dict[str, Dict[str, List[Dict[str, str]]]] = {}
        # order_id -> exec state dict
        self.exec: Dict[str, Dict[str, Any]] = {}
        # live runner threads (not persisted)
        self._runners: Dict[str, threading.Thread] = {}
        if data_path:
            self._restore()

    # ------------------------------------------------------------ persistence
    def _restore(self) -> None:
        data = load_json(self.data_path, default=None)
        if not isinstance(data, dict):
            return
        self.entries = data.get("entries", {}) or {}
        self.exec = data.get("exec", {}) or {}

    def _persist_locked(self) -> None:
        if not self.data_path:
            return
        dump_json_atomic(self.data_path, {
            "machine": self.machine,
            "entries": self.entries,
            "exec": self.exec,
        })

    # ----------------------------------------------------------- local entries
    def save_entries(
        self,
        order_id: str,
        alarms: List[Dict[str, str]],
        ledger: List[Dict[str, str]],
    ) -> Dict[str, Any]:
        with self._lock:
            self.entries[order_id] = {
                "alarms": [dict(a) for a in alarms],
                "ledger": [dict(r) for r in ledger],
            }
            self._persist_locked()
            return {"ok": True, "machine": self.machine, "saved": {
                "alarms": len(alarms), "ledger": len(ledger)}}

    def get_entries(self, order_id: str) -> Dict[str, List[Dict[str, str]]]:
        with self._lock:
            entry = self.entries.get(order_id)
            if entry is None:
                return {"alarms": [], "ledger": []}
            return {"alarms": list(entry["alarms"]), "ledger": list(entry["ledger"])}

    # ------------------------------------------------- real local data reads
    def read_local_alarm(self, order_id: str, alarm_id: str) -> Dict[str, Any]:
        """The source-of-truth read of one locally entered alarm row."""
        with self._lock:
            entry = self.entries.get(order_id, {"alarms": []})
            for alarm in entry.get("alarms", []):
                if alarm.get("alarm_id") == alarm_id:
                    return {
                        "alarm_id": alarm["alarm_id"],
                        "device_id": alarm["device_id"],
                        "source": self.machine,
                    }
        raise KeyError(f"{self.machine} 无告警 {alarm_id}")

    def read_local_ledger(self, order_id: str, device_id: str) -> Dict[str, Any]:
        """The source-of-truth read of one locally entered ledger row."""
        with self._lock:
            entry = self.entries.get(order_id, {"ledger": []})
            for row in entry.get("ledger", []):
                if row.get("device_id") == device_id:
                    return {
                        "device_id": row["device_id"],
                        "team": row.get("team", ""),
                        "source": self.machine,
                    }
        raise KeyError(f"{self.machine} 无台账 {device_id}")

    # ------------------------------------------------------------- prepare
    def prepare(self, order_id: str, spec: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            existing = self.exec.get(order_id)
            if existing is not None:
                # Idempotent re-delivery after web restart.  An armed failure
                # made before the runner starts may still be refreshed.
                if spec.get("fail_machine") == self.machine and \
                        existing.get("phase") in (PH_PREPARED, PH_LOADING, PH_LOADED):
                    existing["fail_armed"] = True
                    self._persist_locked()
                return self._view_locked(order_id)

            batch = list(spec.get("batch", []))
            dispatches = list(spec.get("dispatches", []))
            state: Dict[str, Any] = {
                "order_id": order_id,
                "phase": PH_PREPARED,
                "batch": batch,
                "dispatches": dispatches,
                "ledger_sources": dict(spec.get("ledger_sources", {})),
                "loaded_devices": list(spec.get("loaded_devices", [])),
                "loaded_rows": [],   # materialized rows after batch load
                "reads": zero_reads(),
                "rows": [],
                "error": None,
                "fail_armed": bool(spec.get("fail_machine") == self.machine),
            }
            self.exec[order_id] = state
            self._persist_locked()
            return self._view_locked(order_id)

    def arm_failure(self, order_id: str) -> Dict[str, Any]:
        with self._lock:
            state = self._require_exec(order_id)
            state["fail_armed"] = True
            self._persist_locked()
            return self._view_locked(order_id)

    # ---------------------------------------------------------------- load
    def load(self, order_id: str) -> Dict[str, Any]:
        """Load this machine's single batch, really reading remote rows once."""
        with self._lock:
            state = self._require_exec(order_id)
            if state.get("loaded_done") or state["phase"] in (
                    PH_RUNNING, PH_SUCCEEDED, PH_FAILED):
                # idempotent: never re-read / re-bill after web restart
                return self._view_locked(order_id)
            if state["phase"] == PH_LOADING:
                loading = True
            else:
                loading = False
                state["phase"] = PH_LOADING
                self._persist_locked()

        if loading:
            # Another caller is already performing the batch load; wait for it
            # instead of reading the source rows a second time.
            deadline = time.time() + 60.0
            while time.time() < deadline:
                with self._lock:
                    st = self._require_exec(order_id)
                    if st.get("loaded_done") or st["phase"] in (
                            PH_LOADED, PH_RUNNING, PH_SUCCEEDED, PH_FAILED):
                        return self._view_locked(order_id)
                time.sleep(0.02)
            raise TimeoutError(f"{self.machine} 等待批次装载完成超时：{order_id}")

        # Simulate one batch load step (timing patched via app.store constants).
        time.sleep(_timing("LOAD_STEP", 0.35))

        with self._lock:
            state = self._require_exec(order_id)
            if state.get("loaded_done"):
                return self._view_locked(order_id)
            reads = state["reads"]
            loaded_rows: List[Dict[str, Any]] = []
            for item in state["batch"]:
                device = item["device_id"]
                source = item.get("source")
                if source == self.machine or source is None:
                    row = self.read_local_ledger(order_id, device)
                else:
                    # 跨机装载：实读来源机，按行计费
                    row = self.peer.read_ledger(source, order_id, device)
                    self._bump(reads, "load_cross", 1)
                    self._bump(reads, "ledger_cross", 1)
                    self._bump(reads, "cross", 1)
                loaded_rows.append({
                    "device_id": device,
                    "team": row.get("team", ""),
                    "source": source or self.machine,
                })
            state["loaded_rows"] = loaded_rows
            state["loaded_done"] = True
            state["phase"] = PH_LOADED
            self._persist_locked()
            return self._view_locked(order_id)

    # ----------------------------------------------------------------- run
    def start(self, order_id: str) -> Dict[str, Any]:
        with self._lock:
            state = self._require_exec(order_id)
            if state["phase"] in TERMINAL_PHASES:
                # A finished side keeps its persisted result; never recompute.
                return self._view_locked(order_id)
            live = self._runners.get(order_id)
            if state.get("runner_started") and live is not None and live.is_alive():
                return self._view_locked(order_id)
            if state.get("runner_started") and live is None:
                # Persisted "started" but no live thread (e.g. this machine
                # process restarted): fall through and re-attach a runner.
                pass
            state["runner_started"] = True
            # Leave phase as-is (prepared/loaded/loading); the runner itself
            # claims the prepared -> loading transition inside load().
            self._persist_locked()
            thread = threading.Thread(
                target=self._run_safely, args=(order_id,),
                daemon=True, name=f"{self.machine}-exec-{order_id}",
            )
            self._runners[order_id] = thread
            thread.start()
            return self._view_locked(order_id)

    def _run_safely(self, order_id: str) -> None:
        try:
            state = self.exec[order_id]
            if not state.get("loaded_done"):
                self.load(order_id)
            self._execute(order_id)
        except Exception as exc:  # pragma: no cover - defensive guard
            with self._lock:
                st = self.exec.get(order_id)
                if st is not None and st["phase"] not in TERMINAL_PHASES:
                    st["phase"] = PH_FAILED
                    st["error"] = f"{self.machine} 内部异常：{exc}"
                    self._persist_locked()

    def _execute(self, order_id: str) -> None:
        with self._lock:
            state = self._require_exec(order_id)

        if state.get("fail_armed"):
            # Simulated failure: let the healthy peer finish first, then fail.
            self._wait_peer_healthy(order_id)
            time.sleep(_timing("FAIL_DELAY", _timing("LOAD_STEP", 0.35) / 2))
            with self._lock:
                state = self._require_exec(order_id)
                state["phase"] = PH_FAILED
                state["error"] = (
                    f"模拟失败：{self.machine} 在另一台算完后处理失败，整单无结果"
                )
                self._persist_locked()
            return

        with self._lock:
            state = self._require_exec(order_id)
            state["phase"] = PH_RUNNING
            self._persist_locked()
            dispatches = list(state["dispatches"])
            ledger_sources = dict(state["ledger_sources"])
            loaded_devices = set(state["loaded_devices"])
            loaded_by_device = {
                r["device_id"]: r for r in state["loaded_rows"]
            }

        # Resume support: rows already persisted were billed and must not be
        # re-read / re-computed if the runner is re-attached.
        with self._lock:
            rows: List[Dict[str, Any]] = [
                dict(r) for r in self._require_exec(order_id).get("rows", [])
            ]
        done_ids = {r["alarm_id"] for r in rows}

        for ref in dispatches:
            alarm_id = ref["alarm_id"]
            if alarm_id in done_ids:
                continue
            with self._lock:
                if self.exec[order_id].get("fail_armed"):
                    state = self._require_exec(order_id)
                    state["phase"] = PH_FAILED
                    state["error"] = (
                        f"模拟失败：{self.machine} 在执行过程中被标记失败，整单无结果"
                    )
                    self._persist_locked()
                    return
            time.sleep(_timing("ASSOC_STEP", 0.12))
            device_id = ref["device_id"]
            source = ref.get("source")

            alarm_cross = False
            ledger_cross = False
            ledger_loaded = device_id in loaded_devices
            team: Optional[str] = None

            # 改派告警：处理机不是来源机时，向来源机实读告警行。
            if source and source != self.machine:
                alarm = self.peer.read_alarm(source, order_id, alarm_id)
                alarm_cross = True
                with self._lock:
                    self._bump(self.exec[order_id]["reads"], "alarm_cross", 1)
                    self._bump(self.exec[order_id]["reads"], "cross", 1)
            else:
                alarm = self.read_local_alarm(order_id, alarm_id)
            # The dispatch only carries alarm_id/device_id/source; verify the
            # real read agrees on the device.
            if alarm.get("device_id") != device_id:
                raise RuntimeError(
                    f"告警 {alarm_id} 实读设备号与分派不一致"
                )

            lh = ledger_sources.get(device_id)
            if ledger_loaded:
                row = loaded_by_device.get(device_id)
                team = row.get("team") if row else None
            elif lh is None:
                team = None  # 无匹配台账 -> 班组留空，不产生读取
            elif lh == self.machine:
                row = self.read_local_ledger(order_id, device_id)
                team = row.get("team")
            else:
                # 远查原机台账：实读来源机，按行计费（不复用）。
                row = self.peer.read_ledger(lh, order_id, device_id)
                team = row.get("team")
                ledger_cross = True
                with self._lock:
                    reads = self.exec[order_id]["reads"]
                    self._bump(reads, "query_cross", 1)
                    self._bump(reads, "ledger_cross", 1)
                    self._bump(reads, "cross", 1)

            rows.append({
                "alarm_id": alarm_id,
                "device_id": device_id,
                "machine": self.machine,
                "source": source,
                "team": team or None,
                "alarm_cross": alarm_cross,
                "ledger_cross": ledger_cross,
                "ledger_query": ledger_cross,
                "ledger_loaded": ledger_loaded,
            })
            with self._lock:
                st = self._require_exec(order_id)
                st["rows"] = list(rows)
                self._persist_locked()

        with self._lock:
            state = self._require_exec(order_id)
            state["rows"] = rows
            state["phase"] = PH_SUCCEEDED
            state["error"] = None
            self._persist_locked()

    def _wait_peer_healthy(self, order_id: str, timeout: float = 60.0) -> None:
        peer_machine = next(m for m in MACHINES if m != self.machine)
        deadline = time.time() + timeout
        poll = _timing("PAUSE_POLL", 0.2)
        while time.time() < deadline:
            try:
                view = self.peer.peer_view(peer_machine, order_id)
                if view.get("phase") in TERMINAL_PHASES:
                    return
            except Exception:
                pass
            time.sleep(poll)

    # ----------------------------------------------------------------- views
    def _require_exec(self, order_id: str) -> Dict[str, Any]:
        if order_id not in self.exec:
            raise KeyError(f"{self.machine} 无工单执行状态：{order_id}")
        return self.exec[order_id]

    @staticmethod
    def _bump(reads: Dict[str, int], key: str, amount: int = 1) -> None:
        reads[key] = reads.get(key, 0) + amount

    def _view_locked(self, order_id: str) -> Dict[str, Any]:
        state = self._require_exec(order_id)
        return {
            "order_id": order_id,
            "machine": self.machine,
            "phase": state["phase"],
            "loaded_rows": len(state.get("loaded_rows", [])),
            "batch_devices": [d["device_id"] for d in state.get("batch", [])],
            "reads": dict(state["reads"]),
            "rows": [dict(r) for r in state.get("rows", [])],
            "error": state.get("error"),
            "fail_armed": bool(state.get("fail_armed")),
        }

    def view(self, order_id: str) -> Dict[str, Any]:
        with self._lock:
            return self._view_locked(order_id)


def _timing(name: str, default: float) -> float:
    """Read timing constants from app.store at call time.

    Tests monkey-patch ``app.store.LOAD_STEP`` / ``ASSOC_STEP`` /
    ``PAUSE_POLL``; resolving dynamically makes the patches take effect even
    though execution happens inside machine nodes.
    """
    try:
        from . import store as store_mod
        return float(getattr(store_mod, name, default))
    except Exception:
        try:
            return float(os.environ.get(name, default))
        except (TypeError, ValueError):
            return default


# ------------------------------------------------------- local cluster wiring
class LocalPeerRouter(PeerTransport):
    """Direct in-process peer calls between two :class:`MachineNode` objects."""

    def __init__(self) -> None:
        self.nodes: Dict[str, MachineNode] = {}

    def bind(self, node: MachineNode) -> None:
        self.nodes[node.machine] = node
        node.peer = self

    def read_alarm(self, machine: str, order_id: str, alarm_id: str) -> Dict[str, Any]:
        return self.nodes[machine].read_local_alarm(order_id, alarm_id)

    def read_ledger(self, machine: str, order_id: str, device_id: str) -> Dict[str, Any]:
        return self.nodes[machine].read_local_ledger(order_id, device_id)

    def peer_view(self, machine: str, order_id: str) -> Dict[str, Any]:
        return self.nodes[machine].view(order_id)


class LocalExecutorClient:
    """Store-side client backed by an in-process :class:`MachineNode`."""

    def __init__(self, node: MachineNode):
        self.node = node
        self.machine = node.machine

    def save_entries(self, order_id, alarms, ledger):
        return self.node.save_entries(order_id, alarms, ledger)

    def prepare(self, order_id, spec):
        return self.node.prepare(order_id, spec)

    def load(self, order_id):
        return self.node.load(order_id)

    def arm_failure(self, order_id):
        return self.node.arm_failure(order_id)

    def start(self, order_id):
        return self.node.start(order_id)

    def fetch(self, order_id):
        return self.node.view(order_id)

    def get_entries(self, order_id):
        return self.node.get_entries(order_id)

    def health(self):
        return {"status": "ok", "machine": self.machine, "mode": "local"}


class LocalCluster:
    """Two co-located executor nodes with independent persisted data files."""

    def __init__(self, root: Optional[str] = None):
        self.root = root
        self.router = LocalPeerRouter()
        self.nodes: Dict[str, MachineNode] = {}
        for m in MACHINES:
            path = os.path.join(root, f"{m}-state.json") if root else None
            node = MachineNode(machine=m, data_path=path, peer=self.router)
            self.router.bind(node)
            self.nodes[m] = node
        self.clients: Dict[str, LocalExecutorClient] = {
            m: LocalExecutorClient(node) for m, node in self.nodes.items()
        }


_CLUSTERS: Dict[str, LocalCluster] = {}
_CLUSTER_LOCK = threading.Lock()


def get_local_cluster(data_dir: Optional[str] = None) -> LocalCluster:
    """Return a process-live cluster for ``data_dir`` (simulates executors
    surviving a web-process restart when the same volume is reattached)."""
    if data_dir:
        key = os.path.abspath(data_dir)
        with _CLUSTER_LOCK:
            cluster = _CLUSTERS.get(key)
            if cluster is None:
                cluster = LocalCluster(key)
                _CLUSTERS[key] = cluster
            return cluster
    # No persistence dir: isolated throw-away cluster per Store.
    return LocalCluster(None)
