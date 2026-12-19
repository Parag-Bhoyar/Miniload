"""Streamlit live dashboard for MiniLoad (updates every 1 second)."""

from __future__ import annotations

import os
import time
import uuid

import httpx
import pandas as pd
import streamlit as st

CONTROLLER_URL = os.getenv("MINILOAD_CONTROLLER_URL", "http://localhost:8000").rstrip("/")
DEFAULT_API_KEY = os.getenv("MINILOAD_API_KEYS", "dev-api-key-change-me").split(",")[0].strip()
DEFAULT_TARGET_URL = os.getenv("MINILOAD_DEFAULT_TARGET_URL", "http://target:8080/fast")

st.set_page_config(page_title="MiniLoad Dashboard", layout="wide")
st.title("MiniLoad — Distributed Load Testing Dashboard")

with st.sidebar:
    st.header("Connection")
    ctrl_url = st.text_input("Controller URL", CONTROLLER_URL)
    api_key = st.text_input("API Key", DEFAULT_API_KEY, type="password")
    auto_refresh = st.checkbox("Auto-refresh every 1s", value=True)

headers = {"X-API-Key": api_key}


def api_get(path: str):
    with httpx.Client(timeout=10.0) as c:
        r = c.get(f"{ctrl_url.rstrip('/')}{path}", headers=headers)
        r.raise_for_status()
        return r.json()


def api_post(path: str, payload: dict | None = None, extra_headers: dict | None = None):
    h = dict(headers)
    if extra_headers:
        h.update(extra_headers)
    with httpx.Client(timeout=30.0) as c:
        r = c.post(f"{ctrl_url.rstrip('/')}{path}", headers=h, json=payload or {})
        r.raise_for_status()
        return r.json()


# ---- Worker Fleet Status ----
col_w, col_launch = st.columns([1, 1])
with col_w:
    st.subheader("Worker Fleet")
    try:
        workers = api_get("/workers")
        if workers:
            st.dataframe(pd.DataFrame(workers), use_container_width=True, hide_index=True)
        else:
            st.info("No workers registered yet.")
    except Exception as exc:
        st.error(f"Could not reach controller: {exc}")

with col_launch:
    st.subheader("Start a New Test")
    with st.form("start_test"):
        target_url = st.text_input("Target URL", DEFAULT_TARGET_URL)
        mode = st.selectbox("Mode", ["open", "closed"])
        rate_rps = st.number_input("Rate (RPS, open mode)", min_value=1.0, value=150.0, step=10.0)
        vus = st.number_input("Virtual Users (closed mode)", min_value=1, value=20, step=1)
        duration = st.number_input("Duration (sec)", min_value=1, value=20, step=5)
        p95_thresh = st.number_input("Threshold p95 (ms)", min_value=1.0, value=300.0)
        err_thresh = st.number_input("Threshold error rate (0-1)", min_value=0.0, max_value=1.0, value=0.01)
        submitted = st.form_submit_button("Launch Run")
        if submitted:
            try:
                cfg = api_post(
                    "/tests",
                    {
                        "name": f"ui-{mode}-{int(time.time())}",
                        "target_url": target_url,
                        "mode": mode,
                        "rate_rps": rate_rps,
                        "virtual_users": int(vus),
                        "duration_sec": int(duration),
                        "thresholds": {"p95_ms": p95_thresh, "error_rate": err_thresh},
                    },
                )
                run = api_post(
                    f"/tests/{cfg['id']}/runs",
                    {},
                    extra_headers={"Idempotency-Key": str(uuid.uuid4())},
                )
                st.session_state["selected_run_id"] = run["id"]
                st.success(f"Started run {run['id']} across {run['expected_workers']} workers.")
            except Exception as exc:
                st.error(f"Failed to start run: {exc}")

st.divider()

# ---- Run Selector & Live View ----
try:
    runs = api_get("/runs?limit=25")
except Exception:
    runs = []

if not runs:
    st.info("No runs yet. Start one above.")
    st.stop()

run_ids = [r["id"] for r in runs]
default_idx = 0
if st.session_state.get("selected_run_id") in run_ids:
    default_idx = run_ids.index(st.session_state["selected_run_id"])

selected_id = st.selectbox("Select Run", run_ids, index=default_idx)
st.session_state["selected_run_id"] = selected_id

results = api_get(f"/runs/{selected_id}/results")
run_info = api_get(f"/runs/{selected_id}")

if results["incomplete"]:
    st.warning(
        f"INCOMPLETE DATA: {results.get('incomplete_reason') or 'A worker died during the run.'} "
        f"(Dead workers: {', '.join(results.get('dead_workers', []))})"
    )

m1, m2, m3, m4, m5, m6 = st.columns(6)
m1.metric("Status", results["status"].upper())
m2.metric("Verdict (Code)", results.get("verdict") or "RUNNING")
m3.metric("Achieved RPS", f"{results['achieved_rps']:.1f}")
m4.metric("Error Rate", f"{results['error_rate'] * 100:.2f}%")
m5.metric("p95 (ms)", f"{results['p95_ms']:.2f}" if results["p95_ms"] is not None else "-")
m6.metric("p99 (ms)", f"{results['p99_ms']:.2f}" if results["p99_ms"] is not None else "-")

b1, b2, _ = st.columns([1, 1, 4])
if b1.button("Stop Run", type="primary"):
    api_post(f"/runs/{selected_id}/stop")
    st.toast("Stop requested — ending traffic within 3s.")
if b2.button("Run AI Analyst"):
    report = api_post(f"/runs/{selected_id}/analyze")
    st.session_state["latest_report"] = report

ts = results.get("timeseries") or []
if ts:
    df = pd.DataFrame(ts)
    df["time"] = pd.to_datetime(df["epoch_sec"], unit="s")
    df = df.set_index("time")

    c1, c2 = st.columns(2)
    with c1:
        st.subheader("Requests / sec & Errors / sec")
        st.line_chart(df[["requests", "errors"]])
    with c2:
        st.subheader("Merged Latency Percentiles (ms)")
        st.line_chart(df[["p50_ms", "p95_ms", "p99_ms"]])
else:
    st.info("Waiting for first per-second aggregate bucket...")

# ---- Error Breakdown & AI Analysis ----
st.subheader("Error Breakdown")
st.json(
    {
        "ok_count": results["ok_count"],
        "http_error_count": results["http_error_count"],
        "timeout_count": results["timeout_count"],
        "connect_error_count": results["connect_error_count"],
        "other_error_count": results["other_error_count"],
        "status_counts": results["status_counts"],
        "verdict_reasons": results["verdict_reasons"],
    }
)

analyses = api_get(f"/runs/{selected_id}/analysis")
if analyses:
    latest = analyses[0]
    st.subheader("AI Report Analyst")
    badge = "VERIFIED" if latest["verified"] else "UNVERIFIED (HALLUCINATED NUMBERS FLAGGED)"
    st.write(f"**Provider:** `{latest['provider']}` | **Grounding:** `{badge}` | **Code Verdict:** `{latest['code_verdict']}`")
    if latest["injection_detected"]:
        st.error("Prompt-injection attempt detected in target response text and quarantined.")
    if latest["flagged_numbers"]:
        st.warning(f"Flagged ungrounded numbers: {latest['flagged_numbers']}")
    st.write(f"**Summary:** {latest['summary']}")
    st.write(f"**Likely problem:** {latest['likely_problem']}")
    st.write(f"**Suggested next test:** {latest['suggested_next_test']}")

if auto_refresh and results["status"] in ("pending", "running", "stopping"):
    time.sleep(1.0)
    st.rerun()
