"""High-level analysis service combining prompts, provider, verifier, and code-only verdict."""

from __future__ import annotations

from sqlalchemy.orm import Session

from miniload.analyst.prompts import build_safe_prompt, detect_prompt_injection
from miniload.analyst.providers import AnalystProvider, select_provider
from miniload.analyst.verifier import verify_report_numbers
from miniload.config import Settings
from miniload.controller.aggregator import aggregate_run_results
from miniload.controller.thresholds import evaluate_thresholds
from miniload.models import AnalysisReport, TestConfig, TestRun


async def generate_and_store_analysis(
    db: Session,
    run: TestRun,
    settings: Settings,
    provider_override: AnalystProvider | None = None,
) -> AnalysisReport:
    cfg = db.get(TestConfig, run.test_config_id)
    thresholds = dict(cfg.thresholds or {}) if cfg else {}
    results = aggregate_run_results(db, run)

    # Pass/fail is ALWAYS computed by deterministic Python code—never the LLM.
    verdict_obj = evaluate_thresholds(
        thresholds=thresholds,
        p95_ms=results.p95_ms,
        p99_ms=results.p99_ms,
        error_rate=results.error_rate,
        achieved_rps=results.achieved_rps,
        total_requests=results.total_requests,
        incomplete=results.incomplete,
        incomplete_reason=results.incomplete_reason,
    )
    code_verdict = verdict_obj.verdict

    # Detect prompt-injection attempts inside untrusted target responses.
    injection_hits = detect_prompt_injection(results.untrusted_samples)
    injection_detected = len(injection_hits) > 0

    system_prompt, user_prompt = build_safe_prompt(results, thresholds=thresholds)
    provider = provider_override or select_provider(settings)
    raw = await provider.analyze(
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        results=results,
        thresholds=thresholds,
    )

    combined_text = "\n".join([raw.summary, raw.likely_problem, raw.suggested_next_test])
    grounding = verify_report_numbers(combined_text, results, thresholds=thresholds)

    summary = raw.summary
    if not grounding.verified:
        summary = (
            f"[REJECTED: UNGROUNDED NUMBERS {grounding.flagged_numbers}] " + summary
        )
    if injection_detected:
        summary = (
            "[SECURITY NOTE: Prompt-injection attempt detected in target response and ignored; "
            f"code verdict remains {code_verdict}.] " + summary
        )

    report = AnalysisReport(
        run_id=run.id,
        provider=raw.provider,
        summary=summary,
        likely_problem=raw.likely_problem,
        suggested_next_test=raw.suggested_next_test,
        raw_output=raw.raw_output,
        verified=grounding.verified,
        flagged_numbers=grounding.flagged_numbers,
        injection_detected=injection_detected,
        code_verdict=code_verdict,
    )
    db.add(report)
    db.commit()
    db.refresh(report)
    return report
