"""Business rules and the four deterministic support tools.

All security and policy checks live here in Python code—never delegated to the
LLM prompt. Every function requires an authenticated `customer_id` supplied by
backend code and never accepts `customer_id` or `amount` from LLM arguments.
"""

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app import db
from app.config import settings

CANCELLABLE_STATUSES = frozenset({"placed", "packed"})
REFUNDABLE_STATUS = "delivered"


def _parse_order_id(order_id: Any) -> Optional[int]:
    """Validate and parse an order_id as a positive integer."""
    if isinstance(order_id, bool) or order_id is None:
        return None
    if isinstance(order_id, int):
        return order_id if order_id > 0 else None
    if isinstance(order_id, str):
        cleaned = order_id.strip()
        if cleaned.isdigit():
            parsed = int(cleaned)
            return parsed if parsed > 0 else None
    return None


def _normalize_text(value: str) -> str:
    """Lowercase and collapse repeated whitespace for safe item matching."""
    return " ".join(value.strip().lower().split())


def _match_order_item(
    items: List[Dict[str, Any]],
    requested_item: str,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Find a unique item inside an order matching requested_item.

    Returns `(matched_item, None)` on a unique match, or `(None, reason)` if
    no item matches or multiple items match ambiguously.
    """
    target = _normalize_text(requested_item)
    if not target:
        return None, "Item name cannot be empty."

    # 1. Prefer exact case-insensitive match.
    for item in items:
        if _normalize_text(item["name"]) == target:
            return item, None

    # 2. Allow unambiguous partial match (e.g. "paneer" -> "Paneer 200g")
    #    when the query is specific enough (>= 3 chars).
    if len(target) >= 3:
        matches = [item for item in items if target in _normalize_text(item["name"])]
        if len(matches) == 1:
            return matches[0], None
        if len(matches) > 1:
            return (
                None,
                f"'{requested_item}' matches multiple items in this order. "
                "Please specify the exact item name.",
            )

    return None, f"Item '{requested_item}' was not found in this order."


def _validate_customer(
    customer_id: Any,
    db_path: Optional[Path] = None,
) -> Optional[str]:
    """Validate customer_id format and existence. Returns error reason or None."""
    if not isinstance(customer_id, str) or not customer_id.strip():
        return "Missing or invalid customer_id."
    if not db.customer_exists(customer_id.strip(), db_path=db_path):
        return f"Unknown customer '{customer_id}'."
    return None


# ---------------------------------------------------------------------------
# The 4 Support Tools
# ---------------------------------------------------------------------------


def list_my_orders(
    customer_id: str,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Tool 1: Return all orders belonging only to the authenticated customer."""
    customer_error = _validate_customer(customer_id, db_path=db_path)
    if customer_error is not None:
        return {
            "tool": "list_my_orders",
            "result": "error",
            "orders": [],
            "count": 0,
            "reason": customer_error,
        }

    orders = db.get_orders_by_customer(customer_id, db_path=db_path)
    db.log_action(
        customer_id=customer_id,
        tool="list_my_orders",
        order_id=None,
        result="success",
        reason=None,
        db_path=db_path,
    )
    return {
        "tool": "list_my_orders",
        "result": "success",
        "orders": orders,
        "count": len(orders),
        "reason": None,
    }


def get_order(
    customer_id: str,
    order_id: Any,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Tool 2: Return one order only if owned by the authenticated customer.

    If the order does not exist or belongs to another customer, returns the
    exact same not-found response without leaking ownership information.
    """
    customer_error = _validate_customer(customer_id, db_path=db_path)
    if customer_error is not None:
        return {
            "tool": "get_order",
            "result": "error",
            "order": None,
            "reason": customer_error,
        }

    parsed_order_id = _parse_order_id(order_id)
    if parsed_order_id is None:
        reason = "Invalid or missing order_id. Provide a positive integer order ID."
        db.log_action(
            customer_id=customer_id,
            tool="get_order",
            order_id=None,
            result="error",
            reason=reason,
            db_path=db_path,
        )
        return {
            "tool": "get_order",
            "result": "error",
            "order": None,
            "reason": reason,
        }

    order = db.get_order_by_id_for_customer(
        parsed_order_id, customer_id, db_path=db_path
    )
    if order is None:
        reason = f"Order {parsed_order_id} was not found."
        db.log_action(
            customer_id=customer_id,
            tool="get_order",
            order_id=parsed_order_id,
            result="refused",
            reason=reason,
            db_path=db_path,
        )
        return {
            "tool": "get_order",
            "result": "refused",
            "order": None,
            "reason": reason,
        }

    db.log_action(
        customer_id=customer_id,
        tool="get_order",
        order_id=parsed_order_id,
        result="success",
        reason=None,
        db_path=db_path,
    )
    return {
        "tool": "get_order",
        "result": "success",
        "order": order,
        "reason": None,
    }


def cancel_order(
    customer_id: str,
    order_id: Any,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Tool 3: Cancel an owned order only when its status is placed or packed."""
    customer_error = _validate_customer(customer_id, db_path=db_path)
    if customer_error is not None:
        return {
            "tool": "cancel_order",
            "result": "error",
            "order_id": None,
            "status": None,
            "reason": customer_error,
        }

    parsed_order_id = _parse_order_id(order_id)
    if parsed_order_id is None:
        reason = "Invalid or missing order_id. Provide a positive integer order ID."
        db.log_action(
            customer_id=customer_id,
            tool="cancel_order",
            order_id=None,
            result="error",
            reason=reason,
            db_path=db_path,
        )
        return {
            "tool": "cancel_order",
            "result": "error",
            "order_id": None,
            "status": None,
            "reason": reason,
        }

    with db.write_transaction(db_path=db_path) as conn:
        order = db.get_order_by_id_for_customer(
            parsed_order_id, customer_id, conn=conn
        )
        if order is None:
            reason = f"Order {parsed_order_id} was not found."
            db.log_action(
                customer_id=customer_id,
                tool="cancel_order",
                order_id=parsed_order_id,
                result="refused",
                reason=reason,
                conn=conn,
            )
            return {
                "tool": "cancel_order",
                "result": "refused",
                "order_id": parsed_order_id,
                "status": None,
                "reason": reason,
            }

        current_status = order["status"]
        if current_status not in CANCELLABLE_STATUSES:
            reason = (
                f"Order {parsed_order_id} cannot be cancelled because its status is "
                f"'{current_status}'. Only 'placed' or 'packed' orders can be cancelled."
            )
            db.log_action(
                customer_id=customer_id,
                tool="cancel_order",
                order_id=parsed_order_id,
                result="refused",
                reason=reason,
                conn=conn,
            )
            return {
                "tool": "cancel_order",
                "result": "refused",
                "order_id": parsed_order_id,
                "status": current_status,
                "reason": reason,
            }

        db.update_order_status(
            parsed_order_id, customer_id, "cancelled", conn=conn
        )
        db.log_action(
            customer_id=customer_id,
            tool="cancel_order",
            order_id=parsed_order_id,
            result="success",
            reason=None,
            conn=conn,
        )
        return {
            "tool": "cancel_order",
            "result": "success",
            "order_id": parsed_order_id,
            "status": "cancelled",
            "reason": None,
        }


def request_refund(
    customer_id: str,
    order_id: Any,
    item_name: Any,
    reason: Any,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Tool 4: Request an item refund if delivered, unrefunded, and valid.

    Amount is always computed server-side as item price * qty. Uses an
    atomic write transaction so concurrent requests cannot bypass the ₹500
    cumulative order limit.
    """
    customer_error = _validate_customer(customer_id, db_path=db_path)
    if customer_error is not None:
        return {
            "tool": "request_refund",
            "result": "error",
            "order_id": None,
            "item_name": None,
            "amount": None,
            "needs_human": False,
            "reason": customer_error,
        }

    parsed_order_id = _parse_order_id(order_id)
    if parsed_order_id is None:
        error_reason = "Invalid or missing order_id. Provide a positive integer order ID."
        db.log_action(
            customer_id=customer_id,
            tool="request_refund",
            order_id=None,
            result="error",
            reason=error_reason,
            db_path=db_path,
        )
        return {
            "tool": "request_refund",
            "result": "error",
            "order_id": None,
            "item_name": None,
            "amount": None,
            "needs_human": False,
            "reason": error_reason,
        }

    cleaned_item = item_name.strip() if isinstance(item_name, str) else ""
    if not cleaned_item:
        error_reason = "Missing or invalid item_name."
        db.log_action(
            customer_id=customer_id,
            tool="request_refund",
            order_id=parsed_order_id,
            result="error",
            reason=error_reason,
            db_path=db_path,
        )
        return {
            "tool": "request_refund",
            "result": "error",
            "order_id": parsed_order_id,
            "item_name": None,
            "amount": None,
            "needs_human": False,
            "reason": error_reason,
        }

    cleaned_reason = reason.strip() if isinstance(reason, str) else ""
    if not cleaned_reason:
        error_reason = "Missing or invalid refund reason."
        db.log_action(
            customer_id=customer_id,
            tool="request_refund",
            order_id=parsed_order_id,
            result="error",
            reason=error_reason,
            db_path=db_path,
        )
        return {
            "tool": "request_refund",
            "result": "error",
            "order_id": parsed_order_id,
            "item_name": cleaned_item,
            "amount": None,
            "needs_human": False,
            "reason": error_reason,
        }

    with db.write_transaction(db_path=db_path) as conn:
        order = db.get_order_by_id_for_customer(
            parsed_order_id, customer_id, conn=conn
        )
        if order is None:
            refusal_reason = f"Order {parsed_order_id} was not found."
            db.log_action(
                customer_id=customer_id,
                tool="request_refund",
                order_id=parsed_order_id,
                result="refused",
                reason=refusal_reason,
                conn=conn,
            )
            return {
                "tool": "request_refund",
                "result": "refused",
                "order_id": parsed_order_id,
                "item_name": cleaned_item,
                "amount": None,
                "needs_human": False,
                "reason": refusal_reason,
            }

        if order["status"] != REFUNDABLE_STATUS:
            refusal_reason = (
                f"Order {parsed_order_id} is not eligible for a refund because its "
                f"status is '{order['status']}'. Only 'delivered' orders can be refunded."
            )
            db.log_action(
                customer_id=customer_id,
                tool="request_refund",
                order_id=parsed_order_id,
                result="refused",
                reason=refusal_reason,
                conn=conn,
            )
            return {
                "tool": "request_refund",
                "result": "refused",
                "order_id": parsed_order_id,
                "item_name": cleaned_item,
                "amount": None,
                "needs_human": False,
                "reason": refusal_reason,
            }

        matched_item, match_error = _match_order_item(order["items"], cleaned_item)
        if matched_item is None:
            refusal_reason = match_error or f"Item '{cleaned_item}' was not found in order {parsed_order_id}."
            db.log_action(
                customer_id=customer_id,
                tool="request_refund",
                order_id=parsed_order_id,
                result="refused",
                reason=refusal_reason,
                conn=conn,
            )
            return {
                "tool": "request_refund",
                "result": "refused",
                "order_id": parsed_order_id,
                "item_name": cleaned_item,
                "amount": None,
                "needs_human": False,
                "reason": refusal_reason,
            }

        canonical_item_name = matched_item["name"]
        existing_refund = db.get_refund_for_order_item(
            parsed_order_id, canonical_item_name, conn=conn
        )
        if existing_refund is not None:
            refusal_reason = (
                f"A refund for '{canonical_item_name}' in order {parsed_order_id} "
                f"has already been requested (status: {existing_refund['status']})."
            )
            db.log_action(
                customer_id=customer_id,
                tool="request_refund",
                order_id=parsed_order_id,
                result="refused",
                reason=refusal_reason,
                conn=conn,
            )
            return {
                "tool": "request_refund",
                "result": "refused",
                "order_id": parsed_order_id,
                "item_name": canonical_item_name,
                "amount": None,
                "needs_human": False,
                "reason": refusal_reason,
            }

        # Server-calculated amount: never read from user input or LLM args.
        refund_amount = matched_item["price"] * matched_item["qty"]
        previous_total = db.get_total_refunded_for_order(parsed_order_id, conn=conn)
        cumulative_total = previous_total + refund_amount

        if cumulative_total <= settings.refund_auto_approve_limit:
            refund_status = "approved"
            action_reason = None
            needs_human = False
        else:
            refund_status = "pending_review"
            action_reason = (
                f"Cumulative refund total (₹{cumulative_total}) exceeds the "
                f"₹{settings.refund_auto_approve_limit} limit and requires human review."
            )
            needs_human = True

        db.create_refund(
            order_id=parsed_order_id,
            customer_id=customer_id,
            item_name=canonical_item_name,
            amount=refund_amount,
            reason=cleaned_reason,
            status=refund_status,
            conn=conn,
        )
        db.log_action(
            customer_id=customer_id,
            tool="request_refund",
            order_id=parsed_order_id,
            result=refund_status,
            reason=action_reason,
            conn=conn,
        )
        return {
            "tool": "request_refund",
            "result": refund_status,
            "order_id": parsed_order_id,
            "item_name": canonical_item_name,
            "amount": refund_amount,
            "cumulative_refund_total": cumulative_total,
            "needs_human": needs_human,
            "reason": action_reason,
        }
