"""Flask entry point: drill web UI + JSON API + restart/volume support."""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Dict, Optional

from flask import Flask, jsonify, render_template, request

from .engine import MACHINES
from .store import Store

DEFAULT_CAP = int(os.environ.get("DEFAULT_LEDGER_CAP", "20"))


def _resolve_data_dir(explicit: Optional[str]) -> Optional[str]:
    if explicit is not None:
        return explicit or None
    for key in ("WEB_DATA_DIR", "STORE_DATA_DIR", "DATA_DIR",
                "PERSIST_DIR", "STATE_DIR"):
        value = os.environ.get(key)
        if value:
            return value
    return None


def _resolve_machine_urls(explicit: Optional[Dict[str, str]]):
    if explicit is not None:
        return explicit
    if os.environ.get("M1_URL") and os.environ.get("M2_URL"):
        return {"M1": os.environ["M1_URL"], "M2": os.environ["M2_URL"]}
    return None


def create_app(
    initial_capacity: Optional[int] = None,
    data_dir: Optional[str] = None,
    machine_urls: Optional[Dict[str, str]] = None,
    *,
    store: Optional[Store] = None,
    **kwargs: Any,
) -> Flask:
    # Accept common naming variants a test harness may use for the volume.
    state_file = kwargs.pop("state_file", None)
    if data_dir is None and state_file is None:
        for alias in ("persist_dir", "state_dir", "volume_dir",
                      "storage_dir", "data_path", "persist_path", "dir",
                      "state_path", "db_path", "state_json"):
            value = kwargs.get(alias)
            if isinstance(value, str) and value:
                if value.endswith(".json"):
                    state_file = value
                else:
                    data_dir = value
                break
    if machine_urls is None:
        for alias in ("machines", "executor_urls", "urls"):
            value = kwargs.get(alias)
            if isinstance(value, dict):
                machine_urls = value
                break
    app = Flask(__name__)
    cap = DEFAULT_CAP if initial_capacity is None else initial_capacity
    if store is None:
        resolved_dir = _resolve_data_dir(data_dir) if state_file is None else data_dir
        urls = _resolve_machine_urls(machine_urls)
        store = Store(
            {m: cap for m in MACHINES},
            data_dir=resolved_dir,
            machine_urls=urls,
            state_file=state_file,
        )
    app.config["STORE"] = store

    # ---------------------------------------------------------------- pages
    @app.get("/")
    def index():
        return render_template("index.html", machines=MACHINES, default_cap=cap)

    @app.get("/healthz")
    def healthz():
        return jsonify({"status": "ok"})

    # ---------------------------------------------------------------- state
    @app.get("/api/state")
    def api_state():
        return jsonify(store.snapshot())

    @app.get("/api/orders/<order_id>")
    def api_order(order_id: str):
        try:
            order = store.get_order(order_id)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404
        return jsonify({"ok": True, "order": order.to_dict(public=True)})

    # --------------------------- independent executor nodes / local entries
    @app.get("/api/nodes")
    def api_nodes():
        nodes = {}
        for m in MACHINES:
            client = store.clients[m]
            try:
                info = client.health()
                info["reachable"] = True
            except Exception as exc:
                info = {"reachable": False, "error": str(exc)}
            nodes[m] = info
        return jsonify({"ok": True, "nodes": nodes})

    @app.get("/api/nodes/<machine>/entries/<order_id>")
    def api_node_entries(machine: str, order_id: str):
        if machine not in MACHINES:
            return jsonify({"ok": False, "error": f"未知执行器：{machine}"}), 400
        try:
            return jsonify({"ok": True, "machine": machine,
                            **store.clients[machine].get_entries(order_id)})
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 502

    # -------------------------------------------------------------- capacity
    @app.post("/api/capacity")
    def api_capacity():
        data = request.get_json(force=True, silent=True) or {}
        machine = data.get("machine")
        try:
            value = int(data.get("capacity"))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "容量必须为整数"}), 400
        try:
            store.set_capacity(machine, value)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "state": store.snapshot()})

    # ---------------------------------------------------------------- orders
    @app.post("/api/orders")
    def api_submit_order():
        data = request.get_json(force=True, silent=True) or {}
        try:
            quota = int(data.get("quota"))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "跨机额度必须为整数"}), 400
        if quota < 0:
            return jsonify({"ok": False, "error": "跨机额度不能为负"}), 400

        alarms_text = {
            m: (data.get("alarms") or {}).get(m, "") for m in MACHINES
        }
        ledger_text = {
            m: (data.get("ledger") or {}).get(m, "") for m in MACHINES
        }
        pause = bool(data.get("pause_after_load"))

        order = store.submit(quota, alarms_text, ledger_text, pause)
        return jsonify(
            {
                "ok": order.status != "rejected",
                "order_id": order.order_id,
                "status": order.status,
                "reject_reason": order.reject_reason,
                "state": store.snapshot(),
            }
        ), (200 if order.status != "rejected" else 409)

    @app.post("/api/orders/<order_id>/resume")
    def api_resume(order_id: str):
        try:
            store.resume(order_id)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "state": store.snapshot()})

    @app.post("/api/orders/<order_id>/fail")
    def api_fail(order_id: str):
        data = request.get_json(force=True, silent=True) or {}
        machine = data.get("machine")
        try:
            store.arm_failure(order_id, machine)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "state": store.snapshot()})

    # ------------------------- crash drill: terminate the web process on purpose
    def _schedule_exit(delay: float = 0.25, code: int = 0) -> None:
        def _die():
            time.sleep(delay)
            # os._exit mimics a hard web-process/container exit; executor
            # processes (or the docker services) keep running independently.
            os._exit(code)
        threading.Thread(target=_die, daemon=True).start()

    @app.post("/api/admin/exit")
    @app.get("/api/admin/exit")
    def api_admin_exit():
        data = request.get_json(force=True, silent=True) or {}
        delay = float(request.args.get("delay", data.get("delay", 0.25)))
        _schedule_exit(delay=delay)
        return jsonify({"ok": True, "message": f"web process exits in {delay}s"})

    # Convenience aliases for drill scripts.
    @app.post("/api/exit")
    @app.get("/api/exit")
    def api_exit_alias():
        delay = float(request.args.get("delay", 0.25))
        _schedule_exit(delay=delay)
        return jsonify({"ok": True})

    return app


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Alarm dispatch web process")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "5000")))
    parser.add_argument("--data-dir", default=None)
    args = parser.parse_args()

    app = create_app(data_dir=args.data_dir)
    app.run(host=args.host, port=args.port, threaded=True)


if __name__ == "__main__":
    main()
