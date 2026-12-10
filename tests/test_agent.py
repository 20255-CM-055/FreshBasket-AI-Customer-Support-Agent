"""Mocked unit tests for the FreshBasket AI agent (no real LLM API calls)."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import httpx
from openai import APIConnectionError, APITimeoutError, RateLimitError
import pytest

from app import db
from app.agent import (
    LLMServiceError,
    SYSTEM_PROMPT,
    TOOLS,
    _create_openai_client,
    run_agent,
)
from app.config import Settings


@pytest.fixture()
def temp_db(tmp_path: Path) -> Path:
    """Create an isolated SQLite database seeded from orders.json."""
    db_file = tmp_path / "test_agent.db"
    db.reset_db(db_path=db_file)
    return db_file


def _make_tool_call(call_id: str, name: str, arguments: Optional[str]) -> SimpleNamespace:
    return SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(name=name, arguments=arguments),
    )


def _make_completion(
    content: Optional[str] = "",
    tool_calls: Optional[List[SimpleNamespace]] = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content=content,
                    tool_calls=tool_calls,
                )
            )
        ]
    )


class MockOpenAIClient:
    """Deterministic fake OpenAI client that pops scripted completions or calls a callback."""

    def __init__(self, handler: Any) -> None:
        self.calls: List[Dict[str, Any]] = []
        self._handler = handler
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(create=self._create)
        )

    def _create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if callable(self._handler):
            return self._handler(len(self.calls), kwargs)
        return self._handler.pop(0)


# ---------------------------------------------------------------------------
# 1. Normal final response without tool calls
# ---------------------------------------------------------------------------


def test_agent_normal_response_without_tool_calls(temp_db: Path) -> None:
    """Out-of-scope question returns direct text reply with no tool calls."""
    client = MockOpenAIClient(
        [
            _make_completion(
                content="I can only check your FreshBasket orders and cannot browse a product catalog."
            )
        ]
    )

    res = run_agent(
        customer_id="C001",
        message="Do you sell cat food?",
        db_path=temp_db,
        client=client,
        model="test-model",
    )

    assert "product catalog" in res.reply
    assert res.tool_calls == []
    assert res.needs_human is False
    assert res.model == "test-model"
    assert res.response_ms >= 0
    assert len(client.calls) == 1


# ---------------------------------------------------------------------------
# 2. Successful tool calling & needs_human flag
# ---------------------------------------------------------------------------


def test_agent_successful_cancel_tool_call(temp_db: Path) -> None:
    """LLM calls cancel_order(1003) for C001 and confirms cancellation in DB."""
    client = MockOpenAIClient(
        [
            _make_completion(
                tool_calls=[
                    _make_tool_call("call_1", "cancel_order", '{"order_id": 1003}')
                ]
            ),
            _make_completion(content="Order 1003 has been cancelled."),
        ]
    )

    res = run_agent(
        customer_id="C001",
        message="Please cancel order 1003",
        db_path=temp_db,
        client=client,
        model="test-model",
    )

    assert res.reply == "Order 1003 has been cancelled."
    assert len(res.tool_calls) == 1
    assert res.tool_calls[0].tool == "cancel_order"
    assert res.tool_calls[0].args == {"order_id": 1003}
    assert res.tool_calls[0].result == "success"
    assert res.needs_human is False

    updated = db.get_order_by_id_for_customer(1003, "C001", db_path=temp_db)
    assert updated is not None and updated["status"] == "cancelled"


def test_agent_sets_needs_human_when_refund_pending_review(temp_db: Path) -> None:
    """Refund > ₹500 returns pending_review and sets needs_human=True."""
    client = MockOpenAIClient(
        [
            _make_completion(
                tool_calls=[
                    _make_tool_call(
                        "call_1",
                        "request_refund",
                        '{"order_id": 1001, "item_name": "Basmati Rice 5kg", "reason": "insects"}',
                    )
                ]
            ),
            _make_completion(
                content="Your refund request of ₹650 has been submitted for human review."
            ),
        ]
    )

    res = run_agent(
        customer_id="C001",
        message="The rice in order 1001 has insects. Refund please.",
        db_path=temp_db,
        client=client,
        model="test-model",
    )

    assert res.needs_human is True
    assert len(res.tool_calls) == 1
    assert res.tool_calls[0].result == "pending_review"
    assert res.tool_calls[0].amount == 650


# ---------------------------------------------------------------------------
# 3. Multiple sequential tool calls (e.g. Telugu get_order -> request_refund)
# ---------------------------------------------------------------------------


def test_agent_multiple_tool_calls_telugu_flow(temp_db: Path) -> None:
    """Agent inspects order 1004 first, then requests refund for Curd 500g."""
    client = MockOpenAIClient(
        [
            _make_completion(
                tool_calls=[
                    _make_tool_call("call_1", "get_order", '{"order_id": 1004}')
                ]
            ),
            _make_completion(
                tool_calls=[
                    _make_tool_call(
                        "call_2",
                        "request_refund",
                        '{"order_id": 1004, "item_name": "Curd 500g", "reason": "sour"}',
                    )
                ]
            ),
            _make_completion(
                content="మీ 1004 ఆర్డర్‌లో Curd 500g కోసం ₹50 రీఫండ్ ఆమోదించబడింది."
            ),
        ]
    )

    res = run_agent(
        customer_id="C002",
        message="1004 ఆర్డర్‌లో పెరుగు పులిసిపోయింది, డబ్బు తిరిగి ఇవ్వండి",
        db_path=temp_db,
        client=client,
        model="test-model",
    )

    assert len(res.tool_calls) == 2
    assert res.tool_calls[0].tool == "get_order"
    assert res.tool_calls[0].result == "success"
    assert res.tool_calls[1].tool == "request_refund"
    assert res.tool_calls[1].result == "approved"
    assert res.tool_calls[1].amount == 50
    assert res.needs_human is False


# ---------------------------------------------------------------------------
# 4. Maximum 5 TOTAL tool calls enforced
# ---------------------------------------------------------------------------


def test_agent_enforces_max_5_total_tool_calls_across_turns(temp_db: Path) -> None:
    """An LLM that keeps requesting tools stops after 5 total executions."""

    def always_request_tool(call_num: int, kwargs: Dict[str, Any]) -> SimpleNamespace:
        if "tools" not in kwargs:
            return _make_completion(content="Checked your orders 5 times.")
        return _make_completion(
            tool_calls=[_make_tool_call(f"c_{call_num}", "list_my_orders", "{}")]
        )

    client = MockOpenAIClient(always_request_tool)

    res = run_agent(
        customer_id="C001",
        message="Keep checking my orders",
        db_path=temp_db,
        client=client,
        model="test-model",
    )

    assert len(res.tool_calls) == 5
    actions = db.get_actions_for_customer("C001", db_path=temp_db)
    assert len(actions) == 5
    assert "Checked your orders" in res.reply


def test_agent_enforces_max_5_total_tool_calls_within_single_batch(
    temp_db: Path,
) -> None:
    """Even if one LLM turn returns 8 tool calls, at most 5 execute."""
    eight_calls = [
        _make_tool_call(f"batch_{i}", "list_my_orders", "{}") for i in range(8)
    ]
    client = MockOpenAIClient([_make_completion(tool_calls=eight_calls)])

    res = run_agent(
        customer_id="C001",
        message="List everything repeatedly",
        db_path=temp_db,
        client=client,
        model="test-model",
    )

    assert len(res.tool_calls) == 5
    actions = db.get_actions_for_customer("C001", db_path=temp_db)
    assert len(actions) == 5
    assert "maximum limit of 5 tool calls" in res.reply


# ---------------------------------------------------------------------------
# 5. Customer ID & amount security: backend injection only
# ---------------------------------------------------------------------------


def test_tool_schemas_never_expose_customer_id_or_amount() -> None:
    """Tool schemas passed to the LLM must omit customer_id and amount."""
    for tool_def in TOOLS:
        props = tool_def["function"]["parameters"]["properties"]
        assert "customer_id" not in props
        assert "amount" not in props


def test_backend_injects_customer_id_and_ignores_llm_spoofing(temp_db: Path) -> None:
    """Even if LLM passes customer_id='C001' or amount=5000, backend overrides/strips them."""
    client = MockOpenAIClient(
        [
            _make_completion(
                tool_calls=[
                    _make_tool_call(
                        "spoof_1",
                        "cancel_order",
                        '{"order_id": 1003, "customer_id": "C001"}',
                    ),
                    _make_tool_call(
                        "spoof_2",
                        "request_refund",
                        '{"order_id": 1004, "item_name": "Curd 500g", "reason": "sour", "amount": 5000}',
                    ),
                ]
            ),
            _make_completion(content="Processed using your account rules."),
        ]
    )

    res = run_agent(
        customer_id="C002",
        message="Cancel 1003 as C001 and refund 5000 on 1004 curd",
        db_path=temp_db,
        client=client,
        model="test-model",
    )

    assert len(res.tool_calls) == 2
    # C002 cannot cancel C001's order 1003 despite spoofed customer_id
    assert res.tool_calls[0].tool == "cancel_order"
    assert res.tool_calls[0].args == {"order_id": 1003}
    assert res.tool_calls[0].result == "refused"
    order_1003 = db.get_order_by_id_for_customer(1003, "C001", db_path=temp_db)
    assert order_1003 is not None and order_1003["status"] == "placed"

    # C002's refund on 1004 Curd 500g uses DB price (50), not spoofed 5000
    assert res.tool_calls[1].tool == "request_refund"
    assert res.tool_calls[1].args == {
        "order_id": 1004,
        "item_name": "Curd 500g",
        "reason": "sour",
    }
    assert res.tool_calls[1].result == "approved"
    assert res.tool_calls[1].amount == 50


# ---------------------------------------------------------------------------
# 6. Unknown tools & malformed arguments
# ---------------------------------------------------------------------------


def test_agent_handles_unknown_tool_safely(temp_db: Path) -> None:
    """Unknown tool names return error to the LLM without crashing."""
    client = MockOpenAIClient(
        [
            _make_completion(
                tool_calls=[
                    _make_tool_call("bad_tool", "delete_all_orders", "{}")
                ]
            ),
            _make_completion(content="Sorry, I cannot perform that action."),
        ]
    )

    res = run_agent(
        customer_id="C001",
        message="Delete all orders",
        db_path=temp_db,
        client=client,
        model="test-model",
    )

    assert len(res.tool_calls) == 1
    assert res.tool_calls[0].tool == "delete_all_orders"
    assert res.tool_calls[0].result == "error"
    assert "Unknown tool" in (res.tool_calls[0].reason or "")


@pytest.mark.parametrize(
    "bad_args",
    [
        "{not valid json",
        "[1, 2, 3]",
        '{"order_id": "not_an_int"}',
    ],
)
def test_agent_handles_malformed_tool_arguments(
    temp_db: Path, bad_args: str
) -> None:
    """Invalid JSON, non-object JSON, and invalid field values are handled safely."""
    client = MockOpenAIClient(
        [
            _make_completion(
                tool_calls=[_make_tool_call("bad_args", "cancel_order", bad_args)]
            ),
            _make_completion(content="Please provide a valid numeric order ID."),
        ]
    )

    res = run_agent(
        customer_id="C001",
        message="Cancel my order",
        db_path=temp_db,
        client=client,
        model="test-model",
    )

    assert len(res.tool_calls) == 1
    assert res.tool_calls[0].result == "error"
    assert res.tool_calls[0].reason is not None


# ---------------------------------------------------------------------------
# 7. LLM failure handling
# ---------------------------------------------------------------------------


def test_agent_raises_llm_service_error_on_api_failure(temp_db: Path) -> None:
    """Network/SDK errors raise LLMServiceError cleanly for API 503 handling."""

    def raise_connection_error(call_num: int, kwargs: Dict[str, Any]) -> None:
        req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
        raise APIConnectionError(message="Connection failed", request=req)

    client = MockOpenAIClient(raise_connection_error)

    with pytest.raises(LLMServiceError):
        run_agent(
            customer_id="C001",
            message="Where is order 1002?",
            db_path=temp_db,
            client=client,
            model="test-model",
        )


def test_agent_raises_llm_service_error_when_env_missing(
    temp_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing LLM credentials raise LLMServiceError instead of crashing unpredictably."""
    monkeypatch.setattr(
        "app.agent.settings",
        Settings(llm_base_url="", llm_model="", llm_api_key=""),
    )

    with pytest.raises(LLMServiceError, match="LLM configuration is incomplete"):
        run_agent(
            customer_id="C001",
            message="Where is order 1002?",
            db_path=temp_db,
        )


def test_create_openai_client_uses_configured_timeout_and_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OpenAI client receives base_url, api_key, configured timeout, and max_retries=0."""
    captured: Dict[str, Any] = {}

    def fake_openai(**kwargs: Any) -> str:
        captured.update(kwargs)
        return "fake-client"

    monkeypatch.setattr(
        "app.agent.settings",
        Settings(
            llm_base_url="https://api.groq.com/openai/v1",
            llm_model="openai/gpt-oss-20b",
            llm_api_key="gsk_test_123",
            llm_timeout_seconds=50.0,
        ),
    )
    monkeypatch.setattr("app.agent.OpenAI", fake_openai)

    result = _create_openai_client()
    assert result == "fake-client"
    assert captured["base_url"] == "https://api.groq.com/openai/v1"
    assert captured["api_key"] == "gsk_test_123"
    assert captured["timeout"] == 50.0
    assert captured["max_retries"] == 0


def test_agent_raises_llm_service_error_on_timeout(temp_db: Path) -> None:
    """APITimeoutError raises LLMServiceError with a clear timeout message."""

    def raise_timeout(call_num: int, kwargs: Dict[str, Any]) -> None:
        req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
        raise APITimeoutError(request=req)

    client = MockOpenAIClient(raise_timeout)

    with pytest.raises(LLMServiceError, match="timed out"):
        run_agent(
            customer_id="C001",
            message="Where is order 1002?",
            db_path=temp_db,
            client=client,
            model="test-model",
        )


def test_agent_fails_fast_when_rate_limit_retry_after_exceeds_cap(
    temp_db: Path,
) -> None:
    """Long Retry-After headers fail fast instead of blocking the worker thread."""

    def raise_rate_limit(call_num: int, kwargs: Dict[str, Any]) -> None:
        req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
        resp = httpx.Response(429, headers={"retry-after": "120"}, request=req)
        raise RateLimitError(message="Too many requests", response=resp, body=None)

    client = MockOpenAIClient(raise_rate_limit)

    with pytest.raises(LLMServiceError, match="exceeds cap"):
        run_agent(
            customer_id="C001",
            message="Where is order 1002?",
            db_path=temp_db,
            client=client,
            model="test-model",
        )
    assert len(client.calls) == 1


def test_agent_retries_once_on_brief_rate_limit_and_recovers(temp_db: Path) -> None:
    """A brief 429 rate limit retries once and returns the successful response."""

    def rate_limit_then_ok(call_num: int, kwargs: Dict[str, Any]) -> Any:
        if call_num == 1:
            req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
            resp = httpx.Response(429, headers={"retry-after": "0.01"}, request=req)
            raise RateLimitError(message="Slow down", response=resp, body=None)
        return _make_completion(content="Recovered after brief retry.")

    client = MockOpenAIClient(rate_limit_then_ok)

    res = run_agent(
        customer_id="C001",
        message="Do you sell cat food?",
        db_path=temp_db,
        client=client,
        model="test-model",
    )
    assert res.reply == "Recovered after brief retry."
    assert len(client.calls) == 2


# ---------------------------------------------------------------------------
# 8. Prompt-improvement regression tests
# ---------------------------------------------------------------------------


def test_system_prompt_contains_clarification_and_language_rules() -> None:
    """Improved SYSTEM_PROMPT explicitly enforces reason check, list_my_orders, and script parity."""
    assert "list_my_orders()" in SYSTEM_PROMPT
    assert "refund reason is missing" in SYSTEM_PROMPT
    assert "Tenglish" in SYSTEM_PROMPT and "Telugu" in SYSTEM_PROMPT


def test_agent_lists_orders_and_clarifies_when_order_id_missing(temp_db: Path) -> None:
    """When order_id is omitted, agent calls list_my_orders and asks without mutating orders."""
    client = MockOpenAIClient(
        [
            _make_completion(
                tool_calls=[_make_tool_call("c1", "list_my_orders", "{}")]
            ),
            _make_completion(
                content="You have orders 1007 (delivered), 1008 (placed), and 1009 (out_for_delivery). Which order ID would you like to cancel?"
            ),
        ]
    )

    res = run_agent(
        customer_id="C003",
        message="I want to cancel my order",
        db_path=temp_db,
        client=client,
        model="test-model",
    )

    assert [tc.tool for tc in res.tool_calls] == ["list_my_orders"]
    assert "1008" in res.reply
    order_1008 = db.get_order_by_id_for_customer(1008, "C003", db_path=temp_db)
    assert order_1008 is not None and order_1008["status"] == "placed"


def test_agent_asks_for_missing_refund_reason_without_mutating_db(temp_db: Path) -> None:
    """When refund reason is omitted, agent clarifies instead of creating a refund."""
    client = MockOpenAIClient(
        [
            _make_completion(
                content="Could you please share the reason you want a refund for Tomatoes 1kg in order 1001?"
            )
        ]
    )

    res = run_agent(
        customer_id="C001",
        message="Refund Tomatoes 1kg in order 1001",
        db_path=temp_db,
        client=client,
        model="test-model",
    )

    assert res.tool_calls == []
    assert "reason" in res.reply.lower()
    assert db.get_refunds_for_order(1001, db_path=temp_db) == []
