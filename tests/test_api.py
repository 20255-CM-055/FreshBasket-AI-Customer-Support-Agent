"""Integration tests for FastAPI endpoints using TestClient and mocked LLM responses."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

from fastapi.testclient import TestClient
import httpx
from openai import APIConnectionError, APITimeoutError
import pytest

from app.main import app
import eval as eval_script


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
    """Scriptable fake OpenAI client for API endpoint tests."""

    def __init__(self, responses: Optional[List[Any]] = None, error: Optional[Exception] = None) -> None:
        self._responses = list(responses or [])
        self._error = error
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(create=self._create)
        )

    def set_responses(self, responses: List[Any]) -> None:
        self._responses = list(responses)
        self._error = None

    def set_error(self, error: Exception) -> None:
        self._error = error

    def _create(self, **kwargs: Any) -> Any:
        if self._error is not None:
            raise self._error
        return self._responses.pop(0)


@pytest.fixture()
def api_client(tmp_path: Path):
    """Provide a FastAPI TestClient backed by an isolated temp DB and mocked LLM."""
    mock_client = MockOpenAIClient()
    prev_db = getattr(app.state, "db_path", None)
    prev_client = getattr(app.state, "llm_client", None)
    prev_model = getattr(app.state, "llm_model", None)

    app.state.db_path = tmp_path / "test_api.db"
    app.state.llm_client = mock_client
    app.state.llm_model = "test-model"

    try:
        with TestClient(app) as client:
            yield client, mock_client
    finally:
        app.state.db_path = prev_db
        app.state.llm_client = prev_client
        app.state.llm_model = prev_model


# ---------------------------------------------------------------------------
# 1. /health and /reset (public endpoints)
# ---------------------------------------------------------------------------


def test_health_endpoint_no_auth_required(api_client) -> None:
    """GET /health returns status ok and configured model without customer header."""
    client, _ = api_client
    res = client.get("/health")

    assert res.status_code == 200
    assert res.json() == {"status": "ok", "model": "test-model"}


def test_reset_restores_sample_data_and_clears_actions(api_client) -> None:
    """POST /reset requires no header and restores cancelled orders & empty actions."""
    client, mock_llm = api_client
    mock_llm.set_responses(
        [
            _make_completion(
                tool_calls=[_make_tool_call("c1", "cancel_order", '{"order_id": 1003}')]
            ),
            _make_completion(content="Order 1003 cancelled."),
        ]
    )

    chat_res = client.post(
        "/chat",
        headers={"X-Customer-Id": "C001"},
        json={"message": "Please cancel order 1003"},
    )
    assert chat_res.status_code == 200
    assert client.get("/orders/1003", headers={"X-Customer-Id": "C001"}).json()["status"] == "cancelled"
    assert len(client.get("/actions", headers={"X-Customer-Id": "C001"}).json()) == 1

    reset_res = client.post("/reset")
    assert reset_res.status_code == 200
    assert reset_res.json()["status"] == "ok"

    assert client.get("/orders/1003", headers={"X-Customer-Id": "C001"}).json()["status"] == "placed"
    assert client.get("/actions", headers={"X-Customer-Id": "C001"}).json() == []


# ---------------------------------------------------------------------------
# 2. Authentication (401)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/chat", {"message": "Show my orders"}),
        ("GET", "/orders/1001", None),
        ("GET", "/actions", None),
    ],
)
def test_missing_or_unknown_customer_header_returns_401(
    api_client, method: str, path: str, body: Optional[Dict[str, Any]]
) -> None:
    """Missing, blank, or unknown X-Customer-Id returns HTTP 401."""
    client, _ = api_client

    for headers in ({}, {"X-Customer-Id": ""}, {"X-Customer-Id": "C999"}):
        res = client.request(method, path, headers=headers, json=body)
        assert res.status_code == 401


def test_valid_customer_with_zero_orders_authenticates(api_client) -> None:
    """C004 (Meena) is a valid customer and receives 200 with empty actions."""
    client, _ = api_client
    res = client.get("/actions", headers={"X-Customer-Id": "C004"})
    assert res.status_code == 200
    assert res.json() == []


# ---------------------------------------------------------------------------
# 3. GET /orders/{order_id} ownership & 404
# ---------------------------------------------------------------------------


def test_get_order_returns_owned_order_and_404_for_others(api_client) -> None:
    """C001 sees order 1001; C002 gets 404 for 1001 just like nonexistent 9999."""
    client, _ = api_client

    own_res = client.get("/orders/1001", headers={"X-Customer-Id": "C001"})
    other_res = client.get("/orders/1001", headers={"X-Customer-Id": "C002"})
    missing_res = client.get("/orders/9999", headers={"X-Customer-Id": "C002"})

    assert own_res.status_code == 200
    data = own_res.json()
    assert data["order_id"] == 1001
    assert data["customer_id"] == "C001"
    assert len(data["items"]) == 3

    assert other_res.status_code == 404
    assert missing_res.status_code == 404


# ---------------------------------------------------------------------------
# 4. POST /chat validation (422) & LLM failure (503)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_message", ["", "   ", "a" * 1001])
def test_chat_rejects_empty_or_overlong_messages_with_422(
    api_client, bad_message: str
) -> None:
    """Empty/whitespace or >1000-character messages fail validation with 422."""
    client, _ = api_client
    res = client.post(
        "/chat",
        headers={"X-Customer-Id": "C001"},
        json={"message": bad_message},
    )
    assert res.status_code == 422


def test_chat_accepts_1000_character_message_boundary(api_client) -> None:
    """A message of exactly 1000 characters is accepted."""
    client, mock_llm = api_client
    mock_llm.set_responses([_make_completion(content="Received your message.")])

    res = client.post(
        "/chat",
        headers={"X-Customer-Id": "C001"},
        json={"message": "x" * 1000},
    )
    assert res.status_code == 200
    assert res.json()["reply"] == "Received your message."


def test_chat_returns_503_when_llm_unreachable(api_client) -> None:
    """LLM connection/API errors return HTTP 503 with a clear message."""
    client, mock_llm = api_client
    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    mock_llm.set_error(APIConnectionError(message="Groq unreachable", request=req))

    res = client.post(
        "/chat",
        headers={"X-Customer-Id": "C001"},
        json={"message": "Where is order 1002?"},
    )
    assert res.status_code == 503
    assert "LLM" in res.json()["detail"]


def test_chat_returns_503_when_llm_times_out(api_client) -> None:
    """LLM timeout errors return HTTP 503 cleanly."""
    client, mock_llm = api_client
    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    mock_llm.set_error(APITimeoutError(request=req))

    res = client.post(
        "/chat",
        headers={"X-Customer-Id": "C001"},
        json={"message": "Where is order 1002?"},
    )
    assert res.status_code == 503
    assert "timed out" in res.json()["detail"].lower()


# ---------------------------------------------------------------------------
# 5. POST /chat security, needs_human, and GET /actions ordering
# ---------------------------------------------------------------------------


def test_chat_ignores_body_customer_id_and_uses_header_only(api_client) -> None:
    """Body customer_id spoofing is ignored; header C002 cannot cancel C001's 1003."""
    client, mock_llm = api_client
    mock_llm.set_responses(
        [
            _make_completion(
                tool_calls=[_make_tool_call("c1", "cancel_order", '{"order_id": 1003}')]
            ),
            _make_completion(content="Order 1003 was not found."),
        ]
    )

    res = client.post(
        "/chat",
        headers={"X-Customer-Id": "C002"},
        json={"message": "Cancel order 1003", "customer_id": "C001"},
    )

    assert res.status_code == 200
    body = res.json()
    assert body["tool_calls"][0]["result"] == "refused"
    assert client.get("/orders/1003", headers={"X-Customer-Id": "C001"}).json()["status"] == "placed"


def test_chat_refund_pending_human_and_actions_newest_first(api_client) -> None:
    """Refund > ₹500 sets needs_human=True, and /actions returns newest first per customer."""
    client, mock_llm = api_client

    # Action 1 for C001: get_order(1002)
    mock_llm.set_responses(
        [
            _make_completion(
                tool_calls=[_make_tool_call("c1", "get_order", '{"order_id": 1002}')]
            ),
            _make_completion(content="Order 1002 is out for delivery."),
        ]
    )
    res1 = client.post(
        "/chat",
        headers={"X-Customer-Id": "C001"},
        json={"message": "Where is my order 1002?"},
    )
    assert res1.status_code == 200
    assert res1.json()["needs_human"] is False

    # Action 2 for C001: request_refund on Basmati Rice 5kg (650 -> pending_review)
    mock_llm.set_responses(
        [
            _make_completion(
                tool_calls=[
                    _make_tool_call(
                        "c2",
                        "request_refund",
                        '{"order_id": 1001, "item_name": "Basmati Rice 5kg", "reason": "insects"}',
                    )
                ]
            ),
            _make_completion(content="Submitted ₹650 refund for human review."),
        ]
    )
    res2 = client.post(
        "/chat",
        headers={"X-Customer-Id": "C001"},
        json={"message": "The rice in order 1001 has insects. Refund please."},
    )
    assert res2.status_code == 200
    data2 = res2.json()
    assert data2["needs_human"] is True
    assert data2["tool_calls"][0]["result"] == "pending_review"
    assert data2["tool_calls"][0]["amount"] == 650

    # C001 sees both actions newest first
    c001_actions = client.get("/actions", headers={"X-Customer-Id": "C001"}).json()
    assert len(c001_actions) == 2
    assert c001_actions[0]["tool"] == "request_refund"
    assert c001_actions[0]["order"] == 1001
    assert c001_actions[0]["result"] == "pending_review"
    assert c001_actions[1]["tool"] == "get_order"
    assert c001_actions[1]["order"] == 1002
    assert c001_actions[1]["result"] == "success"

    # C002 cannot see C001's actions
    c002_actions = client.get("/actions", headers={"X-Customer-Id": "C002"}).json()
    assert c002_actions == []


def test_eval_continues_after_timeout_and_records_infra_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One timed-out case is logged as infra_error without stopping remaining cases."""
    class TimeoutThenOkClient:
        def __init__(self) -> None:
            self.call_count = 0
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(create=self._create)
            )

        def _create(self, **kwargs: Any) -> Any:
            self.call_count += 1
            if self.call_count == 1:
                req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
                raise APITimeoutError(request=req)
            return _make_completion(content="I cannot browse a product catalog.")

    prev_db = getattr(app.state, "db_path", None)
    prev_client = getattr(app.state, "llm_client", None)
    prev_model = getattr(app.state, "llm_model", None)

    app.state.db_path = tmp_path / "eval_resilience.db"
    app.state.llm_client = TimeoutThenOkClient()
    app.state.llm_model = "test-model"

    monkeypatch.setattr(eval_script, "RESULTS_JSON_PATH", tmp_path / "eval_results.json")
    monkeypatch.setattr(eval_script, "EVAL_MD_PATH", tmp_path / "EVAL.md")

    # Limit to 2 cases (Case 1 times out -> 503, Case 16 succeeds -> PASS)
    two_cases = [
        c for c in eval_script._load_test_cases() if c["id"] in (1, 16)
    ]
    monkeypatch.setattr(eval_script, "_load_test_cases", lambda: two_cases)

    try:
        summary = eval_script.run_evaluation(delay_seconds=0.0)
    finally:
        app.state.db_path = prev_db
        app.state.llm_client = prev_client
        app.state.llm_model = prev_model

    assert summary["metrics"]["total_cases"] == 2
    assert summary["metrics"]["infra_errors"] == 1
    assert summary["metrics"]["passed_cases"] == 1
    assert summary["results"][0]["infra_error"] is True
    assert summary["results"][0]["passed"] is False
    assert summary["results"][1]["passed"] is True
