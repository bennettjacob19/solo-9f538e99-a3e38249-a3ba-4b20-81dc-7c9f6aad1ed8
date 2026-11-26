"""Launch the real three-process drill on one machine (for development/e2e).

Starts two independent executor processes (M1 on :5101, M2 on :5102) and the
web process on :5000, each with its own persisted data directory under
``./.local-cluster`` (override with ``CLUSTER_DATA``).  Ctrl-C stops all.

This exercises exactly the same HTTP cross-machine reads and volume restart
paths as ``docker compose up --build``.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.environ.get("CLUSTER_DATA", os.path.join(ROOT, ".local-cluster"))

PROCS = [
    {
        "name": "m1",
        "args": [sys.executable, "-m", "app.machine_server",
                 "--machine", "M1", "--port", "5101"],
        "env": {
            "MACHINE_ID": "M1", "PORT": "5101",
            "M1_URL": "http://127.0.0.1:5101",
            "M2_URL": "http://127.0.0.1:5102",
            "MACHINE_DATA_DIR": os.path.join(DATA, "m1"),
        },
    },
    {
        "name": "m2",
        "args": [sys.executable, "-m", "app.machine_server",
                 "--machine", "M2", "--port", "5102"],
        "env": {
            "MACHINE_ID": "M2", "PORT": "5102",
            "M1_URL": "http://127.0.0.1:5101",
            "M2_URL": "http://127.0.0.1:5102",
            "MACHINE_DATA_DIR": os.path.join(DATA, "m2"),
        },
    },
    {
        "name": "web",
        "args": [sys.executable, "-m", "app.server",
                 "--host", "0.0.0.0", "--port", "5000"],
        "env": {
            "WEB_DATA_DIR": os.path.join(DATA, "web"),
            "M1_URL": "http://127.0.0.1:5101",
            "M2_URL": "http://127.0.0.1:5102",
        },
    },
]


def main() -> int:
    os.makedirs(DATA, exist_ok=True)
    children = []
    base_env = dict(os.environ)
    try:
        for spec in PROCS:
            env = {**base_env, **spec["env"]}
            proc = subprocess.Popen(spec["args"], cwd=ROOT, env=env)
            children.append((spec["name"], proc))
            print(f"[cluster] started {spec['name']} pid={proc.pid}", flush=True)
        print("[cluster] web UI: http://127.0.0.1:5000", flush=True)

        stop = False

        def _term(_signum, _frame):
            nonlocal stop
            stop = True

        signal.signal(signal.SIGINT, _term)
        signal.signal(signal.SIGTERM, _term)

        while not stop:
            for name, proc in children:
                code = proc.poll()
                if code is not None:
                    print(f"[cluster] {name} exited code={code}; stopping rest",
                          flush=True)
                    stop = True
                    break
            time.sleep(0.3)
        return 0
    finally:
        for _name, proc in children:
            if proc.poll() is None:
                proc.terminate()
        deadline = time.time() + 5
        while time.time() < deadline:
            if all(proc.poll() is not None for _n, proc in children):
                break
            time.sleep(0.1)
        for _name, proc in children:
            if proc.poll() is None:
                proc.kill()
        print("[cluster] stopped", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
