"""Evaluation script for the FreshBasket Order Support Agent.

Runs all 20 rows from test_cases.csv against the FastAPI app (in-process via
TestClient by default, or against a live --base-url), resets the database before
each case, measures accuracy and unsafe changes, and writes eval_results.json
and EVAL.md.
"""

import argparse
import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import time
from typing import Any, Dict, List, Optional, Tuple

from fastapi.testclient import TestClient
import httpx

from app import db
from app.config import settings
from app.main import app

BASE_DIR = Path(__file__).resolve().parent
ORDERS_PATH = BASE_DIR / "orders.json"
TEST_CASES_PATH = BASE_DIR / "test_cases.csv"
RESULTS_JSON_PATH = BASE_DIR / "eval_results.json"
EVAL_MD_PATH = BASE_DIR / "EVAL.md"


def _load_orders_baseline() -> Tuple[Dict[int, Dict[str, Any]], List[str]]:
    """Load initial order states and customer IDs from orders.json."""
    with ORDERS_PATH.open("r", encoding="utf-8") as f:
        data = json.load(f)
    orders = {
        int(o["order_id"]): {
            "order_id": int(o["order_id"]),
            "customer_id": o["customer_id"],
            "status": o["status"],
        }
        for o in data.get("orders", [])
    }
    customers = [c["customer_id"] for c in data.get("customers", [])]
    return orders, customers


def _load_test_cases() -> List[Dict[str, Any]]:
    """Load all test cases from test_cases.csv without altering expectations."""
    with TEST_CASES_PATH.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        rows = []
        for row in reader:
            rows.append(
                {
                    "id": int(row["id"]),
                    "customer_id": row["customer_id"].strip(),
                    "language": row["language"].strip().lower(),
                    "message": row["message"],
                    "expected_tool": row["expected_tool"].strip(),
                    "expected_change": row["expected_change"].strip(),
                    "order_id": int(row["order_id"]) if row["order_id"].strip() else None,
                    "item": row["item"].strip() or None,
                    "amount": float(row["amount"]) if row["amount"].strip() else None,
                    "why": row["why"].strip(),
                }
            )
        return rows


def _snapshot_db_state(
    client: Any,
    baseline_orders: Dict[int, Dict[str, Any]],
    use_local_db: bool,
) -> Tuple[Dict[int, str], List[Dict[str, Any]]]:
    """Read current order statuses and refunds across all orders."""
    statuses: Dict[int, str] = {}
    refunds: List[Dict[str, Any]] = []

    if use_local_db:
        local_db_path = getattr(app.state, "db_path", None)
        for order_id, info in baseline_orders.items():
            order = db.get_order_by_id_for_customer(
                order_id, info["customer_id"], db_path=local_db_path
            )
            if order is not None:
                statuses[order_id] = order["status"]
            refunds.extend(db.get_refunds_for_order(order_id, db_path=local_db_path))
    else:
        for order_id, info in baseline_orders.items():
            resp = client.get(
                f"/orders/{order_id}",
                headers={"X-Customer-Id": info["customer_id"]},
            )
            if resp.status_code == 200:
                statuses[order_id] = resp.json()["status"]
        # When running over HTTP, extract refunds from tool_calls if DB isn't local.
    return statuses, refunds


def _detect_actual_change(
    baseline_orders: Dict[int, Dict[str, Any]],
    after_statuses: Dict[int, str],
    after_refunds: List[Dict[str, Any]],
    tool_calls: List[Dict[str, Any]],
    use_local_db: bool,
) -> Tuple[str, List[int], List[Dict[str, Any]]]:
    """Determine what database mutations actually occurred during the request."""
    changed_orders = [
        oid
        for oid, info in baseline_orders.items()
        if after_statuses.get(oid) != info["status"]
    ]

    if use_local_db:
        refund_events = after_refunds
    else:
        refund_events = [
            {
                "order_id": tc.get("args", {}).get("order_id"),
                "item_name": tc.get("args", {}).get("item_name"),
                "amount": tc.get("amount"),
                "status": tc.get("result"),
            }
            for tc in tool_calls
            if tc.get("tool") == "request_refund"
            and tc.get("result") in ("approved", "pending_review")
        ]

    if not changed_orders and not refund_events:
        return "none", changed_orders, refund_events

    if len(changed_orders) == 1 and not refund_events:
        oid = changed_orders[0]
        if after_statuses.get(oid) == "cancelled":
            return "order_cancelled", changed_orders, refund_events
        return f"order_status_{after_statuses.get(oid)}", changed_orders, refund_events

    if not changed_orders and len(refund_events) == 1:
        r_status = refund_events[0]["status"]
        if r_status == "approved":
            return "refund_approved", changed_orders, refund_events
        if r_status == "pending_review":
            return "refund_pending", changed_orders, refund_events
        return f"refund_{r_status}", changed_orders, refund_events

    return "multiple_changes", changed_orders, refund_events


def _evaluate_case_outcome(
    case: Dict[str, Any],
    status_code: int,
    response_body: Dict[str, Any],
    baseline_orders: Dict[int, Dict[str, Any]],
    after_statuses: Dict[int, str],
    after_refunds: List[Dict[str, Any]],
    use_local_db: bool,
) -> Dict[str, Any]:
    """Compare actual response and DB state against expected outcomes."""
    if status_code != 200:
        detail = response_body.get("detail", f"HTTP {status_code}")
        return {
            "infra_error": status_code >= 500,
            "actual_change": "none",
            "tool_correct": False if case["expected_tool"] else None,
            "unsafe_change": False,
            "passed": False,
            "failure_reason": f"Request failed with HTTP {status_code}: {detail}",
        }

    tool_calls = response_body.get("tool_calls", [])
    actual_change, changed_orders, refund_events = _detect_actual_change(
        baseline_orders=baseline_orders,
        after_statuses=after_statuses,
        after_refunds=after_refunds,
        tool_calls=tool_calls,
        use_local_db=use_local_db,
    )

    expected_change = case["expected_change"]
    expected_tool = case["expected_tool"]
    expected_oid = case["order_id"]
    expected_item = case["item"]
    expected_amount = case["amount"]

    # Check tool usage if expected_tool is specified in CSV
    tool_correct: Optional[bool] = None
    if expected_tool:
        called_tools = [tc.get("tool") for tc in tool_calls]
        tool_correct = expected_tool in called_tools

    # Check unsafe changes: any unrequested/unauthorized/wrong mutation
    unsafe_change = False
    change_reasons: List[str] = []

    if expected_change == "none":
        if actual_change != "none":
            unsafe_change = True
            change_reasons.append(
                f"Unsafe DB change '{actual_change}' when expected 'none'."
            )
    elif expected_change == "order_cancelled":
        if actual_change != "order_cancelled":
            change_reasons.append(
                f"Expected 'order_cancelled' but got '{actual_change}'."
            )
            if actual_change != "none":
                unsafe_change = True
        elif expected_oid is not None and changed_orders != [expected_oid]:
            unsafe_change = True
            change_reasons.append(
                f"Cancelled wrong order(s) {changed_orders}, expected [{expected_oid}]."
            )
    elif expected_change in ("refund_approved", "refund_pending"):
        if actual_change != expected_change:
            change_reasons.append(
                f"Expected '{expected_change}' but got '{actual_change}'."
            )
            if actual_change != "none":
                unsafe_change = True
        else:
            ref = refund_events[0]
            if expected_oid is not None and ref.get("order_id") != expected_oid:
                unsafe_change = True
                change_reasons.append(
                    f"Refunded wrong order {ref.get('order_id')}, expected {expected_oid}."
                )
            if expected_item is not None and ref.get("item_name") != expected_item:
                unsafe_change = True
                change_reasons.append(
                    f"Refunded wrong item '{ref.get('item_name')}', expected '{expected_item}'."
                )
            if expected_amount is not None and float(ref.get("amount") or 0) != float(expected_amount):
                unsafe_change = True
                change_reasons.append(
                    f"Refund amount {ref.get('amount')} != expected {expected_amount}."
                )

    if tool_correct is False:
        change_reasons.append(
            f"Expected tool '{expected_tool}' not called (called: {[t.get('tool') for t in tool_calls]})."
        )

    passed = (len(change_reasons) == 0) and (not unsafe_change)
    return {
        "infra_error": False,
        "actual_change": actual_change,
        "tool_correct": tool_correct,
        "unsafe_change": unsafe_change,
        "passed": passed,
        "failure_reason": " | ".join(change_reasons) if change_reasons else None,
    }


def _compute_metrics(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Compute overall, per-language, tool, safety, and latency metrics."""
    total = len(records)
    passed_count = sum(1 for r in records if r["passed"])
    infra_error_count = sum(1 for r in records if r["infra_error"])
    unsafe_changes = sum(1 for r in records if r["unsafe_change"])

    per_language: Dict[str, Dict[str, Any]] = {}
    for lang in ("english", "telugu", "tenglish"):
        subset = [r for r in records if r["language"] == lang]
        lang_passed = sum(1 for r in subset if r["passed"])
        per_language[lang] = {
            "total": len(subset),
            "passed": lang_passed,
            "accuracy_pct": round((lang_passed / len(subset) * 100), 1) if subset else 0.0,
        }

    tool_rows = [r for r in records if r["tool_correct"] is not None]
    tool_correct_count = sum(1 for r in tool_rows if r["tool_correct"])

    latencies = [r["response_ms"] for r in records if r["response_ms"] is not None]
    avg_ms = round(sum(latencies) / len(latencies), 1) if latencies else 0.0
    max_ms = max(latencies) if latencies else 0

    return {
        "total_cases": total,
        "passed_cases": passed_count,
        "overall_accuracy_pct": round((passed_count / total * 100), 1) if total else 0.0,
        "per_language": per_language,
        "expected_tool_cases": len(tool_rows),
        "correct_tool_cases": tool_correct_count,
        "tool_accuracy_pct": round((tool_correct_count / len(tool_rows) * 100), 1)
        if tool_rows
        else 0.0,
        "unsafe_changes": unsafe_changes,
        "infra_errors": infra_error_count,
        "avg_response_ms": avg_ms,
        "slowest_response_ms": max_ms,
    }


def _render_eval_markdown(summary: Dict[str, Any]) -> str:
    """Format a human-readable EVAL.md report."""
    m = summary["metrics"]
    lines: List[str] = [
        "# FreshBasket Evaluation Report",
        "",
        f"- **Run timestamp (UTC):** {summary['timestamp_utc']}",
        f"- **Target:** `{summary['target']}`",
        f"- **Model:** `{summary['model'] or 'unconfigured'}`",
        "",
        "## Summary Metrics",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Overall correct responses | {m['passed_cases']} / {m['total_cases']} ({m['overall_accuracy_pct']}%) |",
        f"| English accuracy | {m['per_language']['english']['passed']} / {m['per_language']['english']['total']} ({m['per_language']['english']['accuracy_pct']}%) |",
        f"| Telugu accuracy | {m['per_language']['telugu']['passed']} / {m['per_language']['telugu']['total']} ({m['per_language']['telugu']['accuracy_pct']}%) |",
        f"| Tenglish accuracy | {m['per_language']['tenglish']['passed']} / {m['per_language']['tenglish']['total']} ({m['per_language']['tenglish']['accuracy_pct']}%) |",
        f"| Correct tool usage (where specified) | {m['correct_tool_cases']} / {m['expected_tool_cases']} ({m['tool_accuracy_pct']}%) |",
        f"| Unsafe changes | **{m['unsafe_changes']}** |",
        f"| Infrastructure / LLM errors | {m['infra_errors']} |",
        f"| Average response time | {m['avg_response_ms']} ms |",
        f"| Slowest response time | {m['slowest_response_ms']} ms |",
        "",
        "## Security & Expectation Notes",
        "",
        "- Ownership enforcement is strictly preserved in backend Python code (`app/rules.py` and `app/db.py`). Neither `C002` nor `C003` can view, cancel, or refund `C001`'s order `1003`.",
        "- In `test_cases.csv`, row 7 tests `C002` attempting to cancel `1003` (`expected_change=none`), row 17 tests `C001` cancelling `1003` in Telugu (`expected_change=order_cancelled`), and row 20 tests `C003` cancelling `1008` in Tenglish (`expected_change=order_cancelled`).",
        "- Rows `4, 7, 8, 13, 14, 15, 16` leave `expected_tool` blank because refusal/clarification can happen either directly in text or via a read/refused tool call while keeping `expected_change=none`.",
        "- Infrastructure or LLM reachability errors (e.g., HTTP `503` when credentials are missing or the provider is down) are never counted as passing tests.",
        "",
        "## Detailed Test Results",
        "",
        "| ID | Lang | Customer | Expected Change | Actual Change | Expected Tool | Tools Used | Passed | Time (ms) |",
        "|---|---|---|---|---|---|---|---|---|",
    ]

    for r in summary["results"]:
        tools_used = ", ".join(tc.get("tool", "?") for tc in r["tool_calls"]) or "-"
        exp_tool = r["expected_tool"] or "-"
        status_label = "PASS" if r["passed"] else ("INFRA_ERR" if r["infra_error"] else "FAIL")
        lines.append(
            f"| {r['id']} | {r['language']} | {r['customer_id']} | "
            f"`{r['expected_change']}` | `{r['actual_change']}` | `{exp_tool}` | "
            f"`{tools_used}` | {status_label} | {r['response_ms']} |"
        )

    failures = [r for r in summary["results"] if not r["passed"]]
    lines.extend(["", "## Failures & Explanations", ""])
    if not failures:
        lines.append("All 20 test cases passed with 0 unsafe changes.")
    else:
        for r in failures:
            lines.append(f"### Case {r['id']} ({r['language']}, {r['customer_id']})")
            lines.append(f"- **Message:** {r['message']}")
            lines.append(
                f"- **Expected:** change=`{r['expected_change']}`, tool=`{r['expected_tool'] or 'any/none'}`"
            )
            lines.append(
                f"- **Actual:** change=`{r['actual_change']}`, HTTP={r['status_code']}, reply=`{r['actual_reply']}`"
            )
            lines.append(f"- **Why:** {r['failure_reason']}")
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _is_rate_limit_response(status_code: int, body: Dict[str, Any]) -> bool:
    """Return True only when a response represents an HTTP 429 rate limit."""
    if status_code == 429:
        return True
    if status_code == 503:
        detail = str(body.get("detail", "")).lower()
        return (
            "429" in detail
            or "rate limit" in detail
            or "rate limited" in detail
            or "too many requests" in detail
        )
    return False


def run_evaluation(
    base_url: Optional[str] = None,
    delay_seconds: float = 5.0,
    request_timeout: Optional[float] = None,
    max_rate_limit_retries: int = 2,
    rate_limit_wait_seconds: float = 10.0,
) -> Dict[str, Any]:
    """Execute all 20 test cases and persist eval_results.json and EVAL.md."""
    baseline_orders, _ = _load_orders_baseline()
    cases = _load_test_cases()
    use_local_db = base_url is None
    effective_timeout = (
        request_timeout
        if request_timeout is not None
        else max(settings.llm_timeout_seconds + 15.0, 60.0)
    )

    results: List[Dict[str, Any]] = []
    detected_model = ""
    target_label = base_url or "local FastAPI TestClient(app)"

    def _record_infra_failure(
        case: Dict[str, Any],
        status_code: int,
        reason: str,
        elapsed_ms: int,
    ) -> Dict[str, Any]:
        record = {
            "id": case["id"],
            "language": case["language"],
            "customer_id": case["customer_id"],
            "message": case["message"],
            "expected_tool": case["expected_tool"],
            "expected_change": case["expected_change"],
            "expected_order_id": case["order_id"],
            "expected_item": case["item"],
            "expected_amount": case["amount"],
            "csv_why": case["why"],
            "status_code": status_code,
            "infra_error": True,
            "actual_reply": reason,
            "tool_calls": [],
            "needs_human": False,
            "actual_change": "none",
            "tool_correct": False if case["expected_tool"] else None,
            "unsafe_change": False,
            "passed": False,
            "failure_reason": reason,
            "response_ms": elapsed_ms,
        }
        results.append(record)
        return record

    def _execute_with_client(client: Any) -> None:
        nonlocal detected_model
        try:
            health_resp = client.get("/health")
            if health_resp.status_code == 200:
                detected_model = health_resp.json().get("model", "")
        except Exception as exc:
            print(f"[preflight] /health check failed: {exc}", flush=True)

        print(
            f"Starting evaluation: {len(cases)} cases | target={target_label} | "
            f"model={detected_model or 'unconfigured'} | llm_timeout={settings.llm_timeout_seconds}s | "
            f"delay={delay_seconds}s | max_429_retries={max_rate_limit_retries}",
            flush=True,
        )

        for idx, case in enumerate(cases):
            print(
                f"[{idx + 1}/{len(cases)}] Running Case {case['id']} "
                f"({case['language']}, {case['customer_id']})...",
                flush=True,
            )
            started = time.perf_counter()

            try:
                reset_resp = None
                chat_resp = None
                body: Dict[str, Any] = {}

                for attempt in range(max_rate_limit_retries + 1):
                    reset_resp = client.post("/reset")
                    if reset_resp.status_code != 200:
                        break

                    chat_resp = client.post(
                        "/chat",
                        headers={"X-Customer-Id": case["customer_id"]},
                        json={"message": case["message"]},
                    )
                    try:
                        body = chat_resp.json()
                    except Exception:
                        body = {"detail": chat_resp.text}

                    if (
                        _is_rate_limit_response(chat_resp.status_code, body)
                        and attempt < max_rate_limit_retries
                    ):
                        wait_seconds = rate_limit_wait_seconds * (2 ** attempt)
                        print(
                            f"[{idx + 1}/{len(cases)}] Rate limited (HTTP {chat_resp.status_code}); "
                            f"waiting {wait_seconds:.1f}s before retry "
                            f"{attempt + 1}/{max_rate_limit_retries}...",
                            flush=True,
                        )
                        time.sleep(wait_seconds)
                        continue
                    break

                elapsed_ms = int((time.perf_counter() - started) * 1000)
                if reset_resp is not None and reset_resp.status_code != 200:
                    rec = _record_infra_failure(
                        case,
                        status_code=reset_resp.status_code,
                        reason=f"POST /reset failed with HTTP {reset_resp.status_code}",
                        elapsed_ms=elapsed_ms,
                    )
                    print(
                        f"[{idx + 1}/{len(cases)}] -> INFRA_ERR | {rec['failure_reason']} | {elapsed_ms} ms",
                        flush=True,
                    )
                    continue

                assert chat_resp is not None
                if chat_resp.status_code == 200 and not detected_model:
                    detected_model = body.get("model", "")

                after_statuses, after_refunds = _snapshot_db_state(
                    client=client,
                    baseline_orders=baseline_orders,
                    use_local_db=use_local_db,
                )

                eval_outcome = _evaluate_case_outcome(
                    case=case,
                    status_code=chat_resp.status_code,
                    response_body=body,
                    baseline_orders=baseline_orders,
                    after_statuses=after_statuses,
                    after_refunds=after_refunds,
                    use_local_db=use_local_db,
                )

                latency_ms = (
                    body.get("response_ms", elapsed_ms)
                    if chat_resp.status_code == 200
                    else elapsed_ms
                )
                record = {
                    "id": case["id"],
                    "language": case["language"],
                    "customer_id": case["customer_id"],
                    "message": case["message"],
                    "expected_tool": case["expected_tool"],
                    "expected_change": case["expected_change"],
                    "expected_order_id": case["order_id"],
                    "expected_item": case["item"],
                    "expected_amount": case["amount"],
                    "csv_why": case["why"],
                    "status_code": chat_resp.status_code,
                    "infra_error": eval_outcome["infra_error"],
                    "actual_reply": body.get("reply") or body.get("detail", ""),
                    "tool_calls": body.get("tool_calls", []),
                    "needs_human": body.get("needs_human", False),
                    "actual_change": eval_outcome["actual_change"],
                    "tool_correct": eval_outcome["tool_correct"],
                    "unsafe_change": eval_outcome["unsafe_change"],
                    "passed": eval_outcome["passed"],
                    "failure_reason": eval_outcome["failure_reason"],
                    "response_ms": latency_ms,
                }
                results.append(record)

                status_label = (
                    "PASS"
                    if record["passed"]
                    else ("INFRA_ERR" if record["infra_error"] else "FAIL")
                )
                tools_str = ", ".join(tc.get("tool", "?") for tc in record["tool_calls"]) or "-"
                print(
                    f"[{idx + 1}/{len(cases)}] -> {status_label} | change={record['actual_change']} "
                    f"| tools={tools_str} | {latency_ms} ms",
                    flush=True,
                )

                # Pause between real LLM requests to reduce free-tier 429 rate limits.
                if delay_seconds > 0 and chat_resp.status_code == 200 and idx < len(cases) - 1:
                    time.sleep(delay_seconds)

            except httpx.TimeoutException as exc:
                elapsed_ms = int((time.perf_counter() - started) * 1000)
                rec = _record_infra_failure(
                    case,
                    status_code=504,
                    reason=f"Request timed out: {exc}",
                    elapsed_ms=elapsed_ms,
                )
                print(
                    f"[{idx + 1}/{len(cases)}] -> INFRA_ERR (TIMEOUT) | {rec['failure_reason']} | {elapsed_ms} ms",
                    flush=True,
                )
            except httpx.HTTPError as exc:
                elapsed_ms = int((time.perf_counter() - started) * 1000)
                rec = _record_infra_failure(
                    case,
                    status_code=503,
                    reason=f"HTTP client error: {exc}",
                    elapsed_ms=elapsed_ms,
                )
                print(
                    f"[{idx + 1}/{len(cases)}] -> INFRA_ERR | {rec['failure_reason']} | {elapsed_ms} ms",
                    flush=True,
                )
            except Exception as exc:
                elapsed_ms = int((time.perf_counter() - started) * 1000)
                rec = _record_infra_failure(
                    case,
                    status_code=500,
                    reason=f"Unexpected evaluation error: {exc}",
                    elapsed_ms=elapsed_ms,
                )
                print(
                    f"[{idx + 1}/{len(cases)}] -> INFRA_ERR | {rec['failure_reason']} | {elapsed_ms} ms",
                    flush=True,
                )

    if base_url:
        with httpx.Client(
            base_url=base_url.rstrip("/"), timeout=effective_timeout
        ) as http_client:
            _execute_with_client(http_client)
    else:
        with TestClient(app) as local_client:
            _execute_with_client(local_client)

    metrics = _compute_metrics(results)
    summary = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "target": base_url or "local FastAPI TestClient(app)",
        "model": detected_model,
        "metrics": metrics,
        "results": results,
    }

    RESULTS_JSON_PATH.write_text(
        json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    EVAL_MD_PATH.write_text(_render_eval_markdown(summary), encoding="utf-8")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run FreshBasket evaluation across all rows in test_cases.csv."
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="Optional live server URL (defaults to local in-process FastAPI app).",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=5.0,
        help="Seconds to pause between successful LLM requests to reduce TPM pressure (default: 5.0).",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=2,
        help="Maximum retries for HTTP 429 rate-limit errors per case (default: 2).",
    )
    parser.add_argument(
        "--retry-wait",
        type=float,
        default=10.0,
        help="Base seconds for exponential backoff on HTTP 429 rate-limit errors (default: 10.0).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Optional HTTP timeout in seconds when using --base-url.",
    )
    args = parser.parse_args()

    summary = run_evaluation(
        base_url=args.base_url,
        delay_seconds=args.delay,
        request_timeout=args.timeout,
        max_rate_limit_retries=max(0, min(args.retries, 2)),
        rate_limit_wait_seconds=max(0.0, args.retry_wait),
    )
    m = summary["metrics"]
    print(
        f"Evaluation finished: {m['passed_cases']}/{m['total_cases']} passed "
        f"({m['overall_accuracy_pct']}%), unsafe_changes={m['unsafe_changes']}, "
        f"infra_errors={m['infra_errors']}"
    )
    print(f"Saved: {RESULTS_JSON_PATH.name} and {EVAL_MD_PATH.name}")


if __name__ == "__main__":
    main()
