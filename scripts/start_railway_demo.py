"""Railway Free-plan launcher: runs controller, 3 real worker processes, and Streamlit dashboard.

Why this exists:
- Local `docker compose up` runs 7 separate containers (Postgres, target, controller,
  worker-1, worker-2, worker-3, dashboard).
- Railway's Free plan limits the number of separate services per project.
- On Railway, `Postgres` and `target` run as separate managed/private services, while
  this launcher runs inside the `controller` service to start:
    1. Alembic database migrations (with retry while Postgres finishes booting)
    2. FastAPI controller on 127.0.0.1:8000 (private inside the container)
    3. 3 separate OS worker processes: worker-1, worker-2, worker-3
    4. Streamlit live dashboard on 0.0.0.0:$PORT (public Railway domain)
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
import urllib.request

PROCS: list[tuple[str, subprocess.Popen]] = []
SHUTTING_DOWN = False


def _stop_all() -> None:
    global SHUTTING_DOWN
    if SHUTTING_DOWN:
        return
    SHUTTING_DOWN = True
    for name, proc in PROCS:
        if proc.poll() is None:
            print(f"[launcher] Stopping {name} (pid={proc.pid})...", flush=True)
            proc.terminate()
    deadline = time.monotonic() + 5.0
    for name, proc in PROCS:
        if proc.poll() is None:
            remaining = max(0.2, deadline - time.monotonic())
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                print(f"[launcher] Killing {name} (pid={proc.pid})...", flush=True)
                proc.kill()


def _handle_signal(signum: int, _frame) -> None:
    print(f"[launcher] Received signal {signum}, shutting down...", flush=True)
    _stop_all()
    sys.exit(0)


def _run_migrations_with_retry(max_attempts: int = 20) -> None:
    for attempt in range(1, max_attempts + 1):
        print(f"[launcher] Running alembic upgrade head (attempt {attempt}/{max_attempts})...", flush=True)
        res = subprocess.run(["alembic", "upgrade", "head"], check=False)
        if res.returncode == 0:
            print("[launcher] Database migrations complete.", flush=True)
            return
        time.sleep(2.0)
    print("[launcher] ERROR: Failed to run migrations after retries.", flush=True)
    sys.exit(1)


def _wait_for_controller(url: str = "http://127.0.0.1:8000/health", timeout_sec: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.5) as resp:
                if resp.status == 200:
                    print("[launcher] Controller is healthy.", flush=True)
                    return
        except Exception:
            pass
        time.sleep(0.5)
    print("[launcher] ERROR: Controller did not become healthy in time.", flush=True)
    _stop_all()
    sys.exit(1)


def _spawn(name: str, cmd: list[str], extra_env: dict[str, str] | None = None) -> subprocess.Popen:
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    proc = subprocess.Popen(cmd, env=env)
    PROCS.append((name, proc))
    print(f"[launcher] Started {name} (pid={proc.pid})", flush=True)
    return proc


def main() -> None:
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    _run_migrations_with_retry()

    if os.getenv("MINILOAD_EMBED_TARGET", "false").lower() in ("1", "true", "yes"):
        _spawn(
            "target",
            ["uvicorn", "miniload.target.app:app", "--host", "127.0.0.1", "--port", "8080"],
        )
        _wait_for_controller("http://127.0.0.1:8080/health", timeout_sec=20.0)

    ctrl_env = {"MINILOAD_CONTROLLER_URL": "http://127.0.0.1:8000"}
    ctrl = _spawn(
        "controller",
        ["uvicorn", "miniload.controller.app:app", "--host", "127.0.0.1", "--port", "8000"],
        extra_env=ctrl_env,
    )
    _wait_for_controller()

    worker_count = int(os.getenv("MINILOAD_WORKER_COUNT", "3"))
    for i in range(1, worker_count + 1):
        wid = f"worker-{i}"
        _spawn(
            wid,
            [sys.executable, "-m", "miniload.worker.service"],
            extra_env={
                "MINILOAD_WORKER_ID": wid,
                "MINILOAD_CONTROLLER_URL": "http://127.0.0.1:8000",
            },
        )

    dash_port = os.getenv("PORT", "8501")
    dash = _spawn(
        "dashboard",
        [
            "streamlit",
            "run",
            "miniload/dashboard/app.py",
            "--server.address",
            "0.0.0.0",
            "--server.port",
            dash_port,
            "--server.headless",
            "true",
            "--server.enableCORS",
            "false",
            "--server.enableXsrfProtection",
            "false",
        ],
        extra_env={"MINILOAD_CONTROLLER_URL": "http://127.0.0.1:8000"},
    )

    # Monitor critical processes (controller, dashboard, and embedded target if enabled)
    critical = {"controller", "dashboard", "target"}
    try:
        while not SHUTTING_DOWN:
            for name, proc in ((n, p) for n, p in PROCS if n in critical):
                rc = proc.poll()
                if rc is not None:
                    print(f"[launcher] Critical process '{name}' exited with code {rc}.", flush=True)
                    _stop_all()
                    sys.exit(rc or 1)
            time.sleep(1.0)
    finally:
        _stop_all()


if __name__ == "__main__":
    main()
