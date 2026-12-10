"""FastAPI entrypoint for the FreshBasket Order Support Agent."""

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status

from app import db
from app.agent import LLMServiceError, run_agent
from app.config import settings
from app.schemas import (
    ActionRecord,
    ChatRequest,
    ChatResponse,
    HealthResponse,
    OrderResponse,
    ResetResponse,
)


def get_db_path(request: Request) -> Optional[Path]:
    """Return optional per-app database override (used by isolated tests)."""
    return getattr(request.app.state, "db_path", None)


def get_llm_client(request: Request) -> Optional[Any]:
    """Return optional per-app LLM client override (used by mocked tests)."""
    return getattr(request.app.state, "llm_client", None)


def get_llm_model(request: Request) -> Optional[str]:
    """Return optional per-app model override, falling back to settings."""
    override = getattr(request.app.state, "llm_model", None)
    return override if override is not None else settings.llm_model


def require_customer_id(
    x_customer_id: Optional[str] = Header(default=None, alias="X-Customer-Id"),
    db_path: Optional[Path] = Depends(get_db_path),
) -> str:
    """Authenticate customer strictly from X-Customer-Id header (never body/LLM)."""
    cleaned = x_customer_id.strip() if x_customer_id else ""
    if not cleaned or not db.customer_exists(cleaned, db_path=db_path):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or unknown X-Customer-Id header.",
        )
    return cleaned


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Initialize SQLite schema and seed sample data on startup if empty."""
    db_path = getattr(app.state, "db_path", None)
    db.init_db(db_path=db_path)
    yield


app = FastAPI(
    title="FreshBasket Order Support Agent",
    description="AI order support API with deterministic backend rule enforcement.",
    version="1.0.0",
    lifespan=lifespan,
)


@app.get("/", tags=["System"])
def root() -> Dict[str, str]:
    """Return service overview and links to docs and health check."""
    return {
        "message": "Welcome to FreshBasket AI Customer Support Agent",
        "status": "running",
        "docs": "/docs",
        "health": "/health",
    }


@app.get("/health", response_model=HealthResponse, tags=["System"])
def health(request: Request) -> HealthResponse:
    """Return service health and configured model name."""
    model_name = get_llm_model(request) or ""
    return HealthResponse(status="ok", model=model_name)


@app.post("/reset", response_model=ResetResponse, tags=["System"])
def reset_data(db_path: Optional[Path] = Depends(get_db_path)) -> ResetResponse:
    """Reload sample data from orders.json and clear action/refund history."""
    db.reset_db(db_path=db_path)
    return ResetResponse(
        status="ok",
        message="Sample data reloaded and action/refund history cleared.",
    )


@app.get("/orders/{order_id}", response_model=OrderResponse, tags=["Orders"])
def get_order_endpoint(
    order_id: int,
    customer_id: str = Depends(require_customer_id),
    db_path: Optional[Path] = Depends(get_db_path),
) -> OrderResponse:
    """Return one order owned by the authenticated customer, or 404."""
    order = db.get_order_by_id_for_customer(order_id, customer_id, db_path=db_path)
    if order is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Order {order_id} not found.",
        )
    return OrderResponse(**order)


@app.get("/actions", response_model=List[ActionRecord], tags=["Actions"])
def get_actions_endpoint(
    customer_id: str = Depends(require_customer_id),
    db_path: Optional[Path] = Depends(get_db_path),
) -> List[ActionRecord]:
    """Return the authenticated customer's action history, newest first."""
    actions = db.get_actions_for_customer(customer_id, db_path=db_path)
    return [ActionRecord(**row) for row in actions]


@app.post("/chat", response_model=ChatResponse, tags=["Agent"])
def chat_endpoint(
    payload: ChatRequest,
    request: Request,
    customer_id: str = Depends(require_customer_id),
    db_path: Optional[Path] = Depends(get_db_path),
) -> ChatResponse:
    """Process a customer message through the tool-calling support agent."""
    try:
        return run_agent(
            customer_id=customer_id,
            message=payload.message,
            db_path=db_path,
            client=get_llm_client(request),
            model=get_llm_model(request),
        )
    except LLMServiceError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
