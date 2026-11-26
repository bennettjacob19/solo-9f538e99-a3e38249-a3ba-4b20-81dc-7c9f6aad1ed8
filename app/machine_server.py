"""Independent executor-machine HTTP process (one instance per M1 / M2).

Each machine owns its locally entered data and per-order execution state,
persisted on its own data volume.  Peer reads (alarm re-dispatch, remote
ledger query / cross-machine load) are real HTTP calls to the source machine.

Run locally::

    MACHINE_ID=M1 PORT=5101 python -m app.machine_server
    MACHINE_ID=M2 PORT=5102 python -m app.machine_server
"""

from __future__ import annotations

import argparse
import os
from typing import Any, Dict, Optional

from flask import Flask, jsonify, request

from .httpclient import HttpPeer
from .machine import MACHINES, MachineNode


def _machine_urls_from_env() -> Dict[str, str]:
    urls: Dict[str, str] = {}
    for m in MACHINES:
        env_key = f"{m}_URL"
        default_port = "5101" if m == "M1" else "5102"
        urls[m] = os.environ.get(env_key, f"http://127.0.0.1:{default_port}")
    return urls


def create_machine_app(
    machine_id: Optional[str] = None,
    data_dir: Optional[str] = None,
    urls: Optional[Dict[str, str]] = None,
) -> Flask:
    machine_id = machine_id or os.environ.get("MACHINE_ID", "M1")
    if machine_id not in MACHINES:
        raise ValueError(f"未知执行器：{machine_id}")
    data_dir = data_dir or os.environ.get("MACHINE_DATA_DIR") \
        or os.environ.get("DATA_DIR")
    if data_dir:
        os.makedirs(data_dir, exist_ok=True)
    data_path = os.path.join(data_dir, f"{machine_id}-state.json") if data_dir else None

    peer = HttpPeer(urls or _machine_urls_from_env(), self_machine=machine_id)
    node = MachineNode(machine=machine_id, data_path=data_path, peer=peer)

    app = Flask(__name__)
    app.config["NODE"] = node

    def body() -> Dict[str, Any]:
        return request.get_json(force=True, silent=True) or {}

    @app.get("/healthz")
    def healthz():
        return jsonify({"status": "ok", "machine": machine_id})

    # ------------------------------------------------- local entry data CRUD
    @app.put("/local/entries/<order_id>")
    @app.post("/local/entries/<order_id>")
    def put_entries(order_id: str):
        data = body()
        result = node.save_entries(
            order_id, data.get("alarms") or [], data.get("ledger") or [])
        return jsonify({"ok": True, **result})

    @app.get("/local/entries/<order_id>")
    def get_entries(order_id: str):
        return jsonify({"ok": True, **node.get_entries(order_id)})

    # ------------------------------------------- real source-machine RPC reads
    @app.get("/rpc/alarm")
    def rpc_alarm():
        order_id = request.args.get("order_id", "")
        alarm_id = request.args.get("alarm_id", "")
        try:
            return jsonify(node.read_local_alarm(order_id, alarm_id))
        except KeyError as exc:
            return jsonify({"error": str(exc)}), 404

    @app.get("/rpc/ledger")
    def rpc_ledger():
        order_id = request.args.get("order_id", "")
        device_id = request.args.get("device_id", "")
        try:
            return jsonify(node.read_local_ledger(order_id, device_id))
        except KeyError as exc:
            return jsonify({"error": str(exc)}), 404

    # ------------------------------------------------- execution control plane
    @app.post("/internal/orders/<order_id>/prepare")
    def prepare(order_id: str):
        return jsonify({"ok": True, "view": node.prepare(order_id, body())})

    @app.post("/internal/orders/<order_id>/load")
    def load(order_id: str):
        try:
            return jsonify({"ok": True, "view": node.load(order_id)})
        except KeyError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404

    @app.post("/internal/orders/<order_id>/arm-failure")
    def arm_failure(order_id: str):
        try:
            return jsonify({"ok": True, "view": node.arm_failure(order_id)})
        except KeyError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404

    @app.post("/internal/orders/<order_id>/start")
    def start(order_id: str):
        try:
            return jsonify({"ok": True, "view": node.start(order_id)})
        except KeyError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 404

    @app.get("/internal/orders/<order_id>/view")
    def view(order_id: str):
        try:
            return jsonify(node.view(order_id))
        except KeyError as exc:
            return jsonify({"error": str(exc)}), 404

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Alarm dispatch executor node")
    parser.add_argument("--machine", default=os.environ.get("MACHINE_ID", "M1"))
    parser.add_argument("--port", type=int,
                        default=int(os.environ.get("PORT", "5101")))
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--data-dir", default=None)
    args = parser.parse_args()

    app = create_machine_app(machine_id=args.machine, data_dir=args.data_dir)
    app.run(host=args.host, port=args.port, threaded=True)


if __name__ == "__main__":
    main()
