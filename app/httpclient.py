"""JSON-over-HTTP helpers and clients for the multi-process deployment."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional

from .machine import PeerTransport

DEFAULT_TIMEOUT = 20.0


def json_request(
    url: str,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> Dict[str, Any]:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(detail)
            raise RuntimeError(parsed.get("error") or detail) from exc
        except (json.JSONDecodeError, AttributeError):
            raise RuntimeError(f"HTTP {exc.code}: {detail}") from exc


class HttpPeer(PeerTransport):
    """MachineNode peer transport calling another executor process."""

    def __init__(self, urls: Dict[str, str], self_machine: Optional[str] = None):
        self.urls = {m: u.rstrip("/") for m, u in urls.items()}
        self.self_machine = self_machine

    def _rpc(self, machine: str, path: str, query: Dict[str, str]) -> Dict[str, Any]:
        qs = urllib.parse.urlencode(query)
        base = self.urls[machine]
        return json_request(f"{base}{path}?{qs}", timeout=30.0)

    def read_alarm(self, machine, order_id, alarm_id):
        return self._rpc(machine, "/rpc/alarm", {
            "order_id": order_id, "alarm_id": alarm_id})

    def read_ledger(self, machine, order_id, device_id):
        return self._rpc(machine, "/rpc/ledger", {
            "order_id": order_id, "device_id": device_id})

    def peer_view(self, machine, order_id):
        return json_request(
            f"{self.urls[machine]}/internal/orders/{order_id}/view", timeout=10.0)


class HttpExecutorClient:
    """Web-side client for one remote executor process."""

    def __init__(self, machine: str, base_url: str):
        self.machine = machine
        self.base_url = base_url.rstrip("/")

    def _post(self, path: str, payload: Optional[Dict[str, Any]] = None):
        return json_request(f"{self.base_url}{path}", method="POST",
                            payload=payload or {}, timeout=60.0)

    @staticmethod
    def _view(resp: Dict[str, Any]) -> Dict[str, Any]:
        # Control endpoints respond with {"ok": true, "view": {...}}; unwrap
        # while tolerating a raw view payload as well.
        if isinstance(resp, dict) and "view" in resp and \
                isinstance(resp["view"], dict):
            return resp["view"]
        return resp

    def save_entries(self, order_id, alarms, ledger):
        return self._post(f"/local/entries/{order_id}",
                          {"alarms": alarms, "ledger": ledger})

    def prepare(self, order_id, spec):
        return self._view(self._post(f"/internal/orders/{order_id}/prepare", spec))

    def load(self, order_id):
        return self._view(self._post(f"/internal/orders/{order_id}/load"))

    def arm_failure(self, order_id):
        return self._view(self._post(f"/internal/orders/{order_id}/arm-failure"))

    def start(self, order_id):
        return self._view(self._post(f"/internal/orders/{order_id}/start"))

    def fetch(self, order_id):
        return json_request(
            f"{self.base_url}/internal/orders/{order_id}/view", timeout=15.0)

    def get_entries(self, order_id):
        return json_request(
            f"{self.base_url}/local/entries/{order_id}", timeout=15.0)

    def health(self):
        return json_request(f"{self.base_url}/healthz", timeout=5.0)
