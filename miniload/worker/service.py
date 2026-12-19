"""Distributed MiniLoad worker daemon.

Lifecycle:
1. Register with controller (`POST /internal/workers/register`).
2. Loop every `command_poll_sec` (default 0.5s):
   - Heartbeat (`POST /internal/workers/{worker_id}/heartbeat`).
   - On `START`: launch LoadEngine in a background task streaming per-second
     buckets to `POST /internal/runs/{run_id}/metrics`.
   - On `STOP`: immediately trigger `stop_event` so all traffic ends well
     within 3 seconds, then ack via `POST /internal/runs/{run_id}/ack-stop`.
3. Cleanly handles controller restarts by retrying heartbeats/reports with backoff.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
import uuid

import aiohttp

from miniload.worker.engine import EngineConfig, LoadEngine

logger = logging.getLogger("miniload.worker")


class WorkerDaemon:
    def __init__(
        self,
        controller_url: str,
        worker_id: str,
        poll_interval_sec: float = 0.5,
        allowed_hosts: list[str] | None = None,
    ) -> None:
        self.controller_url = controller_url.rstrip("/")
        self.worker_id = worker_id
        self.poll_interval_sec = poll_interval_sec
        self.allowed_hosts = allowed_hosts

        self._shutdown = asyncio.Event()
        self._active_run_id: str | None = None
        self._active_stop_event: asyncio.Event | None = None
        self._active_task: asyncio.Task[None] | None = None

    async def _register(self, session: aiohttp.ClientSession) -> None:
        payload = {
            "worker_id": self.worker_id,
            "hostname": socket.gethostname(),
            "capabilities": {"modes": ["open", "closed"], "histogram": "log-linear-64"},
        }
        async with session.post(f"{self.controller_url}/internal/workers/register", json=payload) as resp:
            resp.raise_for_status()
        logger.info("Registered worker '%s' with %s", self.worker_id, self.controller_url)

    async def _post_metric_bucket(self, session: aiohttp.ClientSession, run_id: str, payload: dict) -> None:
        url = f"{self.controller_url}/internal/runs/{run_id}/metrics"
        for attempt in range(3):
            try:
                async with session.post(url, json=payload) as resp:
                    if resp.status < 300:
                        return
            except Exception:
                pass
            await asyncio.sleep(0.15 * (attempt + 1))

    async def _notify_finish(self, session: aiohttp.ClientSession, run_id: str, status: str) -> None:
        url = f"{self.controller_url}/internal/runs/{run_id}/finish"
        try:
            async with session.post(url, json={"worker_id": self.worker_id, "status": status}) as resp:
                if resp.status >= 400:
                    logger.warning("Finish report returned %s for run %s", resp.status, run_id)
        except Exception as exc:
            logger.warning("Failed to notify finish for run %s: %s", run_id, exc)

    async def _ack_stop(self, session: aiohttp.ClientSession, run_id: str) -> None:
        url = f"{self.controller_url}/internal/runs/{run_id}/ack-stop"
        try:
            async with session.post(url, json={"worker_id": self.worker_id, "status": "stopped"}) as resp:
                if resp.status >= 400:
                    logger.warning("Stop ack returned %s for run %s", resp.status, run_id)
        except Exception as exc:
            logger.warning("Failed to ack stop for run %s: %s", run_id, exc)

    async def _run_job(self, session: aiohttp.ClientSession, cmd: dict) -> None:
        run_id = cmd["run_id"]
        stop_evt = asyncio.Event()
        self._active_run_id = run_id
        self._active_stop_event = stop_evt

        cfg = EngineConfig(
            target_url=cmd["target_url"],
            method=cmd.get("method", "GET"),
            headers=cmd.get("headers") or {},
            body=cmd.get("body"),
            mode=cmd.get("mode", "open"),
            rate_rps=max(0.01, float(cmd.get("assigned_rate_rps", 1.0))),
            virtual_users=max(1, int(cmd.get("assigned_vus", 1))),
            duration_sec=max(1, int(cmd.get("duration_sec", 10))),
            timeout_sec=float(cmd.get("timeout_sec", 5.0)),
            follow_redirects=bool(cmd.get("follow_redirects", False)),
            pinned_ip=cmd.get("pinned_ip"),
            allowed_hosts=self.allowed_hosts,
            worker_id=self.worker_id,
        )

        logger.info(
            "Starting run %s (mode=%s rate=%.2f vus=%d dur=%ds pinned_ip=%s)",
            run_id,
            cfg.mode,
            cfg.rate_rps,
            cfg.virtual_users,
            cfg.duration_sec,
            cfg.pinned_ip,
        )

        async def flush(bucket_payload: dict) -> None:
            await self._post_metric_bucket(session, run_id, bucket_payload)

        try:
            summary = await LoadEngine(cfg, on_bucket_flush=flush).run(stop_event=stop_evt)
            final_status = "stopped" if summary.stopped_early else "completed"
            logger.info(
                "Finished run %s (status=%s total=%d achieved_rps=%.1f p95=%s p99=%s)",
                run_id,
                final_status,
                summary.total_requests,
                summary.achieved_rps,
                summary.p95_ms,
                summary.p99_ms,
            )
            if final_status == "stopped":
                await self._ack_stop(session, run_id)
            else:
                await self._notify_finish(session, run_id, "completed")
        except asyncio.CancelledError:
            await self._ack_stop(session, run_id)
            raise
        except Exception as exc:
            logger.exception("Run %s crashed on worker %s: %s", run_id, self.worker_id, exc)
            await self._notify_finish(session, run_id, "dead")
        finally:
            if self._active_run_id == run_id:
                self._active_run_id = None
                self._active_stop_event = None
                self._active_task = None

    async def _stop_active(self) -> None:
        if self._active_stop_event is not None:
            self._active_stop_event.set()
        if self._active_task is not None and not self._active_task.done():
            try:
                await asyncio.wait_for(self._active_task, timeout=2.0)
            except asyncio.TimeoutError:
                self._active_task.cancel()
                try:
                    await self._active_task
                except asyncio.CancelledError:
                    pass

    async def run_forever(self) -> None:
        timeout = aiohttp.ClientTimeout(total=5.0)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            registered = False
            while not self._shutdown.is_set():
                if not registered:
                    try:
                        await self._register(session)
                        registered = True
                    except Exception as exc:
                        logger.warning("Controller unavailable (%s); retrying in 1s...", exc)
                        await asyncio.sleep(1.0)
                        continue

                try:
                    async with session.post(
                        f"{self.controller_url}/internal/workers/{self.worker_id}/heartbeat",
                        json={"active_run_id": self._active_run_id},
                    ) as resp:
                        if resp.status == 404:
                            registered = False
                            continue
                        resp.raise_for_status()
                        cmd = await resp.json()
                except Exception as exc:
                    logger.warning("Heartbeat failed (%s); will keep retrying...", exc)
                    await asyncio.sleep(0.5)
                    continue

                action = cmd.get("command", "IDLE")
                if action == "START" and self._active_run_id is None:
                    self._active_task = asyncio.create_task(self._run_job(session, cmd))
                elif action == "STOP" and self._active_run_id == cmd.get("run_id"):
                    logger.info("Received STOP for run %s; aborting traffic immediately.", self._active_run_id)
                    asyncio.create_task(self._stop_active())

                try:
                    await asyncio.wait_for(self._shutdown.wait(), timeout=self.poll_interval_sec)
                except asyncio.TimeoutError:
                    pass

            await self._stop_active()

    def request_shutdown(self) -> None:
        self._shutdown.set()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    controller_url = os.getenv("MINILOAD_CONTROLLER_URL", "http://controller:8000")
    worker_id = os.getenv("MINILOAD_WORKER_ID") or f"{socket.gethostname()}-{uuid.uuid4().hex[:6]}"
    poll_sec = float(os.getenv("MINILOAD_COMMAND_POLL_SEC", "0.5"))
    allowed_raw = os.getenv("MINILOAD_ALLOWED_HOSTS", "target,127.0.0.1,localhost")
    allowed_hosts = [h.strip().lower() for h in allowed_raw.split(",") if h.strip()]

    daemon = WorkerDaemon(
        controller_url=controller_url,
        worker_id=worker_id,
        poll_interval_sec=poll_sec,
        allowed_hosts=allowed_hosts,
    )

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, daemon.request_shutdown)
        except NotImplementedError:
            pass
    try:
        loop.run_until_complete(daemon.run_forever())
    finally:
        loop.close()


if __name__ == "__main__":
    main()
