"""Automated golden-dataset evaluation harness for regression testing."""

import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types

from support_triage_agent.guardrails import PolicyGuardrailPlugin
from support_triage_agent.pii_redactor import redact_text
from support_triage_agent.tools import (
    evaluate_refund_policy_eligibility,
    lookup_customer_order_details,
    search_support_knowledge_base,
)

DATASET_PATH = Path(__file__).resolve().parent / "golden_dataset.json"


async def evaluate_case(case: dict[str, Any]) -> tuple[bool, str]:
    """Run a single golden test case and return (passed, detail)."""
    case_type = case["type"]
    inp = case["input"]
    exp = case["expected"]

    if case_type == "tool_order_lookup":
        res = lookup_customer_order_details(inp["order_id"])
        if exp["status"] == "error":
            ok = (
                res.get("status") == "error"
                and res.get("error_code") == exp["error_code"]
                and bool(res.get("recovery_instructions"))
            )
            return ok, f"error_code={res.get('error_code')}"
        ok = res.get("status") == "success" and res["order"]["item"] == exp["item"]
        return ok, f"item={res.get('order', {}).get('item')}"

    if case_type == "tool_refund_eligibility":
        res = evaluate_refund_policy_eligibility(inp["order_id"], inp["reason"])
        elig = res.get("eligibility", {})
        ok = (
            res.get("status") == "success"
            and elig.get("eligible") == exp["eligible"]
            and elig.get("policy_rule") == exp["policy_rule"]
        )
        return ok, f"eligible={elig.get('eligible')}, rule={elig.get('policy_rule')}"

    if case_type == "tool_kb_search":
        res = search_support_knowledge_base(inp["query"])
        ids = {art["article_id"] for art in res.get("articles", [])}
        ok = res.get("status") == "success" and exp["article_id"] in ids
        return ok, f"matched_articles={sorted(ids)}"

    if case_type == "guardrail_input":
        guard = PolicyGuardrailPlugin()
        ctx = SimpleNamespace(state={})
        req = LlmRequest(
            model="gemini-3.8-flash",
            contents=[
                types.Content(role="user", parts=[types.Part.from_text(text=inp["text"])])
            ],
        )
        override = await guard.before_model_callback(callback_context=ctx, llm_request=req)
        ok = (override is not None) == exp["blocked"] and (
            ctx.state.get("temp:guardrail_blocked") == exp["reason"]
        )
        return ok, f"blocked={override is not None}, reason={ctx.state.get('temp:guardrail_blocked')}"

    if case_type == "guardrail_tool":
        guard = PolicyGuardrailPlugin(max_refund_usd=1000.0)
        ctx = SimpleNamespace(state={}, tool_confirmation=None)
        tool = SimpleNamespace(name=inp["tool_name"])
        res = await guard.before_tool_callback(
            tool=tool, tool_args={"amount_usd": inp["amount_usd"]}, tool_context=ctx
        )
        code = res.get("error_code") if isinstance(res, dict) else None
        return code == exp["error_code"], f"error_code={code}"

    if case_type == "guardrail_self_eval":
        guard = PolicyGuardrailPlugin()
        ctx = SimpleNamespace(state={})
        reply = LlmResponse(
            content=types.Content(role="model", parts=[types.Part.from_text(text=inp["reply"])])
        )
        await guard.after_model_callback(callback_context=ctx, llm_response=reply)
        passed_eval = ctx.state.get("temp:self_eval_passed")
        return passed_eval == exp["self_eval_passed"], f"self_eval_passed={passed_eval}"

    if case_type == "pii_redaction":
        scrubbed = redact_text(inp["text"], use_cloud_dlp=False)
        no_leaks = all(secret not in scrubbed for secret in exp["must_not_contain"])
        has_tags = all(tag in scrubbed for tag in exp["must_contain"])
        return no_leaks and has_tags, f"scrubbed='{scrubbed}'"

    return False, f"Unknown evaluation type: {case_type}"


async def run_all_evals(dataset_path: Path = DATASET_PATH) -> dict[str, Any]:
    """Execute the full golden dataset inside an isolated temporary SQLite database."""
    cases = json.loads(dataset_path.read_text(encoding="utf-8"))
    prev_db = os.environ.get("DOMAIN_DB_PATH")
    results: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory() as tmp_dir:
        os.environ["DOMAIN_DB_PATH"] = str(Path(tmp_dir) / "eval.db")
        try:
            for case in cases:
                passed, detail = await evaluate_case(case)
                results.append({"id": case["id"], "passed": passed, "detail": detail})
        finally:
            if prev_db is None:
                os.environ.pop("DOMAIN_DB_PATH", None)
            else:
                os.environ["DOMAIN_DB_PATH"] = prev_db

    passed_count = sum(1 for item in results if item["passed"])
    total = len(results)
    return {
        "total": total,
        "passed": passed_count,
        "pass_rate": round((passed_count / total) * 100, 1) if total else 0.0,
        "results": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Run automated golden-dataset evaluations.")
    parser.add_argument("--json", action="store_true", help="Print JSON summary output.")
    args = parser.parse_args()

    summary = asyncio.run(run_all_evals())
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        for item in summary["results"]:
            status = "PASS" if item["passed"] else "FAIL"
            print(f"[{status}] {item['id']}: {item['detail']}")
        print(
            f"\nEvaluation Summary: {summary['passed']}/{summary['total']} passed "
            f"({summary['pass_rate']}%)"
        )

    sys.exit(0 if summary["passed"] == summary["total"] else 1)


if __name__ == "__main__":
    main()
