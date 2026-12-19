"""Integration tests for Controller API, histogram merging, and ALL Milestone 2 failures."""

from __future__ import annotations

from datetime import timedelta

from fastapi.testclient import TestClient

from miniload.controller.app import create_app
from miniload.controller.lifecycle import on_controller_startup, reconcile_runs, utcnow
from miniload.histogram import MergeableHistogram
from miniload.models import RunAssignment, TestRun, Worker

HEADERS = {"X-API-Key": "test-secret-key"}


def _make_client(test_db, test_settings):
    _, sf = test_db
    app = create_app(session_factory=sf, settings_override=test_settings, enable_reaper=False)
    return TestClient(app), sf


def _register_workers(client: TestClient, ids: list[str]) -> None:
    for wid in ids:
        r = client.post("/internal/workers/register", json={"worker_id": wid, "hostname": wid})
        assert r.status_code == 200


def _create_test(client: TestClient, local_target_url: str, duration_sec: int = 10) -> dict:
    r = client.post(
        "/tests",
        headers=HEADERS,
        json={
            "name": "m2-test",
            "target_url": f"{local_target_url}/fast",
            "mode": "open",
            "rate_rps": 300.0,
            "duration_sec": duration_sec,
            "thresholds": {"p95_ms": 300.0, "error_rate": 0.01},
        },
    )
    assert r.status_code == 201
    return r.json()


def test_auth_required(test_db, test_settings):
    client, _ = _make_client(test_db, test_settings)
    with client:
        assert client.get("/tests").status_code == 401
        assert client.get("/tests", headers={"X-API-Key": "wrong"}).status_code == 401
        assert client.get("/tests", headers=HEADERS).status_code == 200


def test_idempotent_duplicate_start_creates_only_one_run(test_db, test_settings, local_target_url):
    client, _ = _make_client(test_db, test_settings)
    with client:
        _register_workers(client, ["w1", "w2", "w3"])
        cfg = _create_test(client, local_target_url)

        h = {**HEADERS, "Idempotency-Key": "same-key-123"}
        r1 = client.post(f"/tests/{cfg['id']}/runs", headers=h, json={})
        r2 = client.post(f"/tests/{cfg['id']}/runs", headers=h, json={})

        assert r1.status_code == 200 and r2.status_code == 200
        assert r1.json()["id"] == r2.json()["id"]
        assert r1.json()["idempotent_replay"] is False
        assert r2.json()["idempotent_replay"] is True
        assert r1.json()["expected_workers"] == 3


def test_multi_worker_histogram_merge_matches_true_p99(test_db, test_settings, local_target_url):
    client, _ = _make_client(test_db, test_settings)
    with client:
        _register_workers(client, ["w1", "w2"])
        cfg = _create_test(client, local_target_url)
        run_id = client.post(f"/tests/{cfg['id']}/runs", headers=HEADERS, json={}).json()["id"]

        h1 = MergeableHistogram()
        h1.record(10.0, 1000)
        h2 = MergeableHistogram()
        h2.record(500.0, 100)

        sec = 1_700_000_000
        for wid, hist, count in (("w1", h1, 1000), ("w2", h2, 100)):
            r = client.post(
                f"/internal/runs/{run_id}/metrics",
                json={
                    "worker_id": wid,
                    "epoch_sec": sec,
                    "total_requests": count,
                    "ok_count": count,
                    "http_error_count": 0,
                    "timeout_count": 0,
                    "connect_error_count": 0,
                    "other_error_count": 0,
                    "bytes_received": count * 30,
                    "status_counts": {"200": count},
                    "latency_min_ms": 10.0 if wid == "w1" else 500.0,
                    "latency_max_ms": 10.0 if wid == "w1" else 500.0,
                    "latency_sum_ms": count * (10.0 if wid == "w1" else 500.0),
                    "histogram_buckets": hist.to_dict(),
                },
            )
            assert r.status_code == 200

        res = client.get(f"/runs/{run_id}/results", headers=HEADERS).json()
        assert res["total_requests"] == 1100
        assert 490.0 <= res["p99_ms"] <= 510.0  # NOT naive average 255ms!


def test_worker_killed_during_run_marks_incomplete_and_never_stuck(test_db, test_settings, local_target_url):
    client, sf = _make_client(test_db, test_settings)
    with client:
        _register_workers(client, ["w1", "w2", "w3"])
        cfg = _create_test(client, local_target_url, duration_sec=5)
        run_id = client.post(f"/tests/{cfg['id']}/runs", headers=HEADERS, json={}).json()["id"]

        # Simulate w2 dying (heartbeat went stale) while w1 & w3 complete normally
        with sf() as db:
            old = utcnow() - timedelta(seconds=test_settings.worker_stale_sec + 5)
            a2 = db.query(RunAssignment).filter_by(run_id=run_id, worker_id="w2").one()
            a2.last_heartbeat_at = old
            w2 = db.get(Worker, "w2")
            w2.last_heartbeat_at = old
            db.commit()
            reconcile_runs(db, test_settings)

        # w1 and w3 report finish
        for wid in ("w1", "w3"):
            client.post(f"/internal/runs/{run_id}/finish", json={"worker_id": wid, "status": "completed"})

        res = client.get(f"/runs/{run_id}/results", headers=HEADERS).json()
        assert res["status"] == "incomplete"
        assert res["incomplete"] is True
        assert "w2" in res["dead_workers"]
        assert "w2" in (res["incomplete_reason"] or "")
        assert res["verdict"] == "INCOMPLETE"


def test_controller_restart_recovers_expired_run(test_db, test_settings, local_target_url):
    client, sf = _make_client(test_db, test_settings)
    with client:
        _register_workers(client, ["w1"])
        cfg = _create_test(client, local_target_url, duration_sec=2)
        run_id = client.post(f"/tests/{cfg['id']}/runs", headers=HEADERS, json={}).json()["id"]

        # Force run deadline into the past, simulating controller downtime during run
        with sf() as db:
            run = db.get(TestRun, run_id)
            run.deadline_at = utcnow() - timedelta(seconds=30)
            a = db.query(RunAssignment).filter_by(run_id=run_id).one()
            a.last_heartbeat_at = utcnow() - timedelta(seconds=30)
            db.commit()

            epoch = on_controller_startup(db, test_settings)
            assert epoch >= 2

        cur = client.get(f"/runs/{run_id}", headers=HEADERS).json()
        assert cur["status"] != "running"  # Never stuck in running!
        assert cur["incomplete"] is True


def test_stop_request_sends_stop_and_finalizes_within_3s(test_db, test_settings, local_target_url):
    client, sf = _make_client(test_db, test_settings)
    with client:
        _register_workers(client, ["w1", "w2"])
        cfg = _create_test(client, local_target_url, duration_sec=60)
        run_id = client.post(f"/tests/{cfg['id']}/runs", headers=HEADERS, json={}).json()["id"]

        # Press stop
        stop_resp = client.post(f"/runs/{run_id}/stop", headers=HEADERS)
        assert stop_resp.json()["status"] == "stopping"

        # Worker heartbeats must receive STOP immediately
        hb = client.post(
            "/internal/workers/w1/heartbeat",
            json={"active_run_id": run_id},
        ).json()
        assert hb["command"] == "STOP"
        assert hb["run_id"] == run_id

        # Even if a worker fails to ack, reconcile finalizes once stop_timeout_sec (3s) elapses
        with sf() as db:
            run = db.get(TestRun, run_id)
            run.stop_requested_at = utcnow() - timedelta(seconds=test_settings.stop_timeout_sec + 0.5)
            db.commit()
            reconcile_runs(db, test_settings)

        final = client.get(f"/runs/{run_id}", headers=HEADERS).json()
        assert final["status"] == "stopped"
