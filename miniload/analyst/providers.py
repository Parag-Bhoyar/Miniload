"""LLM analyst providers: OpenAI-compatible HTTP client and offline deterministic fallback."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Protocol

import aiohttp

from miniload.config import Settings
from miniload.schemas import RunResultsResponse


@dataclass(frozen=True)
class RawAnalysis:
    provider: str
    summary: str
    likely_problem: str
    suggested_next_test: str
    raw_output: str


class AnalystProvider(Protocol):
    async def analyze(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        results: RunResultsResponse,
        thresholds: dict | None,
    ) -> RawAnalysis: ...


class DeterministicLocalProvider:
    """Safe offline analyst used when no external LLM API URL is configured.

    Only emits numbers taken verbatim from `results` and ignores untrusted
    target response bodies completely.
    """

    name = "local-deterministic"

    async def analyze(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        results: RunResultsResponse,
        thresholds: dict | None,
    ) -> RawAnalysis:
        err_pct = round(results.error_rate * 100.0, 2)
        p95_txt = f"{results.p95_ms:.2f} ms" if results.p95_ms is not None else "unavailable"
        p99_txt = f"{results.p99_ms:.2f} ms" if results.p99_ms is not None else "unavailable"
        p50_txt = f"{results.p50_ms:.2f} ms" if results.p50_ms is not None else "unavailable"

        summary = (
            f"Completed {results.total_requests} requests in {results.elapsed_sec} s "
            f"({results.achieved_rps:.2f} rps, mode {results.mode}) across "
            f"{results.reporting_workers} reporting worker(s) out of {results.expected_workers}. "
            f"Latency was p50 {p50_txt}, p95 {p95_txt}, p99 {p99_txt}, "
            f"with {results.error_count} errors ({err_pct:.2f}%)."
        )

        if results.incomplete:
            likely_problem = (
                f"Incomplete measurement: {results.incomplete_reason or 'worker outage detected'}. "
                f"Dead workers: {len(results.dead_workers)}."
            )
            suggested_next_test = (
                f"Re-run at {results.requested_rate_rps:.2f} rps for {results.duration_sec} s "
                f"with all {results.expected_workers} workers healthy to obtain complete percentiles."
            )
        elif results.timeout_count > 0 and results.timeout_count >= results.http_error_count:
            likely_problem = (
                f"Target stalls or slow responses triggered {results.timeout_count} timeout(s) "
                f"and pushed p99 to {p99_txt}."
            )
            suggested_next_test = (
                f"Repeat open-model test near {results.achieved_rps:.2f} rps while capturing "
                "server-side queue depth and event-loop lag."
            )
        elif results.http_error_count > 0:
            likely_problem = (
                f"Application returned {results.http_error_count} HTTP error(s) "
                f"({err_pct:.2f}% overall error rate)."
            )
            suggested_next_test = (
                f"Run a lower-rate check and inspect server logs for the {results.http_error_count} "
                "failing responses."
            )
        elif results.connect_error_count > 0:
            likely_problem = (
                f"Network or socket exhaustion caused {results.connect_error_count} connection error(s)."
            )
            suggested_next_test = (
                "Check target listen backlog and worker file-descriptor limits before raising rate."
            )
        else:
            likely_problem = (
                f"No error burst detected ({results.ok_count} ok responses, p95 {p95_txt}, p99 {p99_txt})."
            )
            suggested_next_test = (
                f"Use Find My Limit starting from {results.achieved_rps:.2f} rps to locate the "
                "saturation point."
            )

        raw = json.dumps(
            {
                "summary": summary,
                "likely_problem": likely_problem,
                "suggested_next_test": suggested_next_test,
            },
            indent=2,
        )
        return RawAnalysis(
            provider=self.name,
            summary=summary,
            likely_problem=likely_problem,
            suggested_next_test=suggested_next_test,
            raw_output=raw,
        )


class OpenAICompatibleProvider:
    """Calls any OpenAI-compatible `/chat/completions` endpoint."""

    def __init__(self, settings: Settings) -> None:
        self.url = settings.llm_api_url.rstrip("/")
        self.api_key = settings.llm_api_key
        self.model = settings.llm_model
        self.timeout_sec = settings.llm_timeout_sec
        self.name = f"openai-compatible:{self.model}"

    async def analyze(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        results: RunResultsResponse,
        thresholds: dict | None,
    ) -> RawAnalysis:
        endpoint = self.url if self.url.endswith("/chat/completions") else f"{self.url}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        body = {
            "model": self.model,
            "temperature": 0.0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        timeout = aiohttp.ClientTimeout(total=self.timeout_sec)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(endpoint, headers=headers, json=body) as resp:
                resp.raise_for_status()
                data = await resp.json()

        content = data["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        return RawAnalysis(
            provider=self.name,
            summary=str(parsed.get("summary", "")),
            likely_problem=str(parsed.get("likely_problem", "")),
            suggested_next_test=str(parsed.get("suggested_next_test", "")),
            raw_output=content,
        )


def select_provider(settings: Settings) -> AnalystProvider:
    if settings.llm_api_url.strip():
        return OpenAICompatibleProvider(settings)
    return DeterministicLocalProvider()
