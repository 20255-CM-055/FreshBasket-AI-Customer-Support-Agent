"""Pydantic schemas for request validation and API responses."""

from typing import Any, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, Field, field_validator

from app.config import settings

ActionResult = Literal["success", "approved", "pending_review", "refused", "error"]


class ChatRequest(BaseModel):
    """Request body for POST /chat."""

    message: str

    @field_validator("message")
    @classmethod
    def validate_message(cls, value: str) -> str:
        """Reject empty/whitespace-only messages or messages exceeding 1000 chars."""
        if len(value) > settings.max_message_length:
            raise ValueError(
                f"Message must be {settings.max_message_length} characters or fewer."
            )
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Message cannot be empty.")
        return cleaned


class ToolCallRecord(BaseModel):
    """Details of a single tool invocation returned inside ChatResponse."""

    tool: str
    args: Dict[str, Any] = Field(default_factory=dict)
    result: ActionResult
    amount: Optional[Union[int, float]] = None
    reason: Optional[str] = None


class ChatResponse(BaseModel):
    """Response body for POST /chat."""

    reply: str
    tool_calls: List[ToolCallRecord] = Field(default_factory=list)
    needs_human: bool = False
    model: str
    response_ms: int


class OrderItemSchema(BaseModel):
    """Line item belonging to an order."""

    name: str
    qty: int
    price: Union[int, float]


class OrderResponse(BaseModel):
    """Response body for GET /orders/{order_id}."""

    order_id: int
    customer_id: str
    status: str
    items: List[OrderItemSchema]


class ActionRecord(BaseModel):
    """Single action history entry for GET /actions."""

    tool: str
    order: Optional[int] = None
    result: ActionResult
    reason: Optional[str] = None
    time: str


class HealthResponse(BaseModel):
    """Response body for GET /health."""

    status: str = "ok"
    model: str


class ResetResponse(BaseModel):
    """Response body for POST /reset."""

    status: str = "ok"
    message: str
