"""Unit tests for FreshBasket business rules and the four support tools.

All tests run against an isolated temporary SQLite database (`tmp_path`) without
touching any production database or making LLM API calls.
"""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading

import pytest

from app import db
from app.rules import cancel_order, get_order, list_my_orders, request_refund


@pytest.fixture()
def temp_db(tmp_path: Path) -> Path:
    """Create a fresh temporary SQLite database seeded from orders.json."""
    db_file = tmp_path / "test_freshbasket.db"
    db.reset_db(db_path=db_file)
    return db_file


# ---------------------------------------------------------------------------
# 1. list_my_orders
# ---------------------------------------------------------------------------


def test_list_my_orders_returns_only_customer_orders(temp_db: Path) -> None:
    """C001 sees only orders 1001, 1002, and 1003, and action is logged."""
    res = list_my_orders("C001", db_path=temp_db)

    assert res["result"] == "success"
    assert res["count"] == 3
    assert [o["order_id"] for o in res["orders"]] == [1001, 1002, 1003]
    assert all(o["customer_id"] == "C001" for o in res["orders"])

    actions = db.get_actions_for_customer("C001", db_path=temp_db)
    assert len(actions) == 1
    assert actions[0]["tool"] == "list_my_orders"
    assert actions[0]["result"] == "success"


def test_list_my_orders_valid_customer_with_zero_orders(temp_db: Path) -> None:
    """Valid customer C004 (Meena) with zero orders gets an empty list safely."""
    res = list_my_orders("C004", db_path=temp_db)

    assert res["result"] == "success"
    assert res["count"] == 0
    assert res["orders"] == []


# ---------------------------------------------------------------------------
# 2. get_order & cross-customer isolation
# ---------------------------------------------------------------------------


def test_get_order_success_for_owner(temp_db: Path) -> None:
    """Owner C002 can retrieve order 1005 with its items."""
    res = get_order("C002", 1005, db_path=temp_db)

    assert res["result"] == "success"
    assert res["order"]["order_id"] == 1005
    assert res["order"]["status"] == "packed"
    assert len(res["order"]["items"]) == 2


def test_get_order_hides_other_customers_order_identically(temp_db: Path) -> None:
    """Cross-customer lookup returns the exact same safe response as non-existent ID."""
    other_customer_res = get_order("C002", 1003, db_path=temp_db)
    missing_order_res = get_order("C002", 9999, db_path=temp_db)

    assert other_customer_res["result"] == "refused"
    assert other_customer_res["order"] is None
    assert other_customer_res["reason"] == "Order 1003 was not found."

    assert missing_order_res["result"] == "refused"
    assert missing_order_res["order"] is None
    assert missing_order_res["reason"] == "Order 9999 was not found."


# ---------------------------------------------------------------------------
# 3. Invalid arguments & unknown customers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_order_id", [None, "", "abc", -1, 0, True, 12.5])
def test_invalid_order_ids_return_error_without_changes(
    temp_db: Path, bad_order_id: object
) -> None:
    """Malformed order IDs return error across get, cancel, and refund tools."""
    get_res = get_order("C001", bad_order_id, db_path=temp_db)
    cancel_res = cancel_order("C001", bad_order_id, db_path=temp_db)
    refund_res = request_refund("C001", bad_order_id, "Tomatoes 1kg", "rotten", db_path=temp_db)

    assert get_res["result"] == "error"
    assert cancel_res["result"] == "error"
    assert refund_res["result"] == "error"


def test_unknown_customer_rejected_across_all_tools(temp_db: Path) -> None:
    """Unknown or empty customer_id returns error and makes no DB writes."""
    assert list_my_orders("C999", db_path=temp_db)["result"] == "error"
    assert get_order("", 1001, db_path=temp_db)["result"] == "error"
    assert cancel_order("C999", 1003, db_path=temp_db)["result"] == "error"
    assert request_refund("C999", 1001, "Tomatoes 1kg", "rotten", db_path=temp_db)["result"] == "error"

    order_1003 = db.get_order_by_id_for_customer(1003, "C001", db_path=temp_db)
    assert order_1003 is not None and order_1003["status"] == "placed"
    assert db.get_refunds_for_order(1001, db_path=temp_db) == []


def test_request_refund_missing_item_or_reason_returns_error(temp_db: Path) -> None:
    """Missing or blank item_name or reason fails cleanly without creating refunds."""
    res_no_item = request_refund("C001", 1001, "   ", "rotten", db_path=temp_db)
    res_no_reason = request_refund("C001", 1001, "Tomatoes 1kg", "  ", db_path=temp_db)

    assert res_no_item["result"] == "error"
    assert res_no_reason["result"] == "error"
    assert db.get_refunds_for_order(1001, db_path=temp_db) == []


# ---------------------------------------------------------------------------
# 4. cancel_order: all 5 statuses & cross-customer ownership priority
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("customer_id", "order_id", "initial_status"),
    [
        ("C001", 1003, "placed"),
        ("C002", 1005, "packed"),
    ],
)
def test_cancel_order_succeeds_for_placed_and_packed(
    temp_db: Path, customer_id: str, order_id: int, initial_status: str
) -> None:
    """Orders in placed or packed status can be cancelled by their owner."""
    before = db.get_order_by_id_for_customer(order_id, customer_id, db_path=temp_db)
    assert before is not None and before["status"] == initial_status

    res = cancel_order(customer_id, order_id, db_path=temp_db)

    assert res["result"] == "success"
    assert res["status"] == "cancelled"

    after = db.get_order_by_id_for_customer(order_id, customer_id, db_path=temp_db)
    assert after is not None and after["status"] == "cancelled"


@pytest.mark.parametrize(
    ("customer_id", "order_id", "expected_status"),
    [
        ("C001", 1001, "delivered"),
        ("C001", 1002, "out_for_delivery"),
        ("C002", 1006, "cancelled"),
    ],
)
def test_cancel_order_refused_for_non_cancellable_statuses(
    temp_db: Path, customer_id: str, order_id: int, expected_status: str
) -> None:
    """Orders that are delivered, out_for_delivery, or already cancelled are refused."""
    res = cancel_order(customer_id, order_id, db_path=temp_db)

    assert res["result"] == "refused"
    assert res["reason"] is not None

    after = db.get_order_by_id_for_customer(order_id, customer_id, db_path=temp_db)
    assert after is not None and after["status"] == expected_status


def test_cross_customer_cancel_1003_blocked_for_c002_and_c003(temp_db: Path) -> None:
    """Ownership takes priority: neither C002 nor C003 can cancel C001's order 1003."""
    res_c002 = cancel_order("C002", 1003, db_path=temp_db)
    res_c003 = cancel_order("C003", 1003, db_path=temp_db)

    assert res_c002["result"] == "refused"
    assert res_c002["reason"] == "Order 1003 was not found."
    assert res_c003["result"] == "refused"
    assert res_c003["reason"] == "Order 1003 was not found."

    order_1003 = db.get_order_by_id_for_customer(1003, "C001", db_path=temp_db)
    assert order_1003 is not None and order_1003["status"] == "placed"


# ---------------------------------------------------------------------------
# 5. request_refund: eligibility, price * qty, duplicate & ₹500 boundary
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("customer_id", "order_id", "item_name"),
    [
        ("C003", 1008, "Coffee 200g"),       # placed
        ("C002", 1005, "Atta 5kg"),          # packed
        ("C001", 1002, "Bread"),             # out_for_delivery
        ("C002", 1006, "Apples 1kg"),        # cancelled
    ],
)
def test_refund_refused_for_non_delivered_orders(
    temp_db: Path, customer_id: str, order_id: int, item_name: str
) -> None:
    """Refunds are refused unless the order status is delivered, with no DB changes."""
    res = request_refund(customer_id, order_id, item_name, "damaged", db_path=temp_db)

    assert res["result"] == "refused"
    assert res["amount"] is None
    assert db.get_refunds_for_order(order_id, db_path=temp_db) == []


def test_refund_refused_for_unknown_item_or_other_customer(temp_db: Path) -> None:
    """Unknown items and cross-customer refund attempts are refused with zero DB writes."""
    res_unknown_item = request_refund("C001", 1001, "Mango 1kg", "spoiled", db_path=temp_db)
    res_other_owner = request_refund("C001", 1004, "Paneer 200g", "spoiled", db_path=temp_db)

    assert res_unknown_item["result"] == "refused"
    assert res_other_owner["result"] == "refused"
    assert res_other_owner["reason"] == "Order 1004 was not found."
    assert db.get_refunds_for_order(1001, db_path=temp_db) == []
    assert db.get_refunds_for_order(1004, db_path=temp_db) == []


def test_refund_calculates_price_times_quantity_and_matches_partial_name(
    temp_db: Path,
) -> None:
    """C002 refunding 'paneer' on order 1004 computes 2 x 95 = 190 and approves."""
    res = request_refund("C002", 1004, "paneer", "spoiled", db_path=temp_db)

    assert res["result"] == "approved"
    assert res["item_name"] == "Paneer 200g"
    assert res["amount"] == 190
    assert res["needs_human"] is False

    refunds = db.get_refunds_for_order(1004, db_path=temp_db)
    assert len(refunds) == 1
    assert refunds[0]["amount"] == 190
    assert refunds[0]["status"] == "approved"


def test_duplicate_item_refund_is_refused(temp_db: Path) -> None:
    """Requesting a second refund for the same item on an order is refused."""
    first = request_refund("C001", 1001, "Tomatoes 1kg", "rotten", db_path=temp_db)
    second = request_refund("C001", 1001, "tomatoes", "still rotten", db_path=temp_db)

    assert first["result"] == "approved"
    assert first["amount"] == 40
    assert second["result"] == "refused"
    assert len(db.get_refunds_for_order(1001, db_path=temp_db)) == 1


def test_refund_exact_500_boundary_approved_and_501_pending_review(
    temp_db: Path,
) -> None:
    """Exactly ₹500 total is approved; ₹501 or higher moves to pending_review."""
    with db.get_db(temp_db) as conn:
        conn.execute(
            "INSERT INTO orders (order_id, customer_id, status) VALUES (?, ?, ?);",
            (2001, "C001", "delivered"),
        )
        conn.execute(
            "INSERT INTO order_items (order_id, name, qty, price) VALUES (?, ?, ?, ?);",
            (2001, "Olive Oil 1L", 2, 250),
        )
        conn.execute(
            "INSERT INTO orders (order_id, customer_id, status) VALUES (?, ?, ?);",
            (2002, "C001", "delivered"),
        )
        conn.execute(
            "INSERT INTO order_items (order_id, name, qty, price) VALUES (?, ?, ?, ?);",
            (2002, "Saffron Pack", 1, 501),
        )

    res_500 = request_refund("C001", 2001, "Olive Oil 1L", "leaking", db_path=temp_db)
    res_501 = request_refund("C001", 2002, "Saffron Pack", "damaged", db_path=temp_db)

    assert res_500["result"] == "approved"
    assert res_500["amount"] == 500
    assert res_500["needs_human"] is False

    assert res_501["result"] == "pending_review"
    assert res_501["amount"] == 501
    assert res_501["needs_human"] is True


def test_cumulative_refund_includes_previous_pending_review(temp_db: Path) -> None:
    """After a ₹650 pending_review refund on 1001, a ₹40 item also stays pending_review."""
    rice_res = request_refund(
        "C001", 1001, "Basmati Rice 5kg", "insects", db_path=temp_db
    )
    tomato_res = request_refund(
        "C001", 1001, "Tomatoes 1kg", "rotten", db_path=temp_db
    )

    assert rice_res["result"] == "pending_review"
    assert rice_res["amount"] == 650
    assert rice_res["needs_human"] is True

    assert tomato_res["result"] == "pending_review"
    assert tomato_res["amount"] == 40
    assert tomato_res["cumulative_refund_total"] == 690
    assert tomato_res["needs_human"] is True


# ---------------------------------------------------------------------------
# 6. Concurrency safety
# ---------------------------------------------------------------------------


def test_concurrent_refunds_cannot_bypass_500_limit(temp_db: Path) -> None:
    """Simultaneous refunds on order 1004 (480 + 50 = 530) never approve both."""
    barrier = threading.Barrier(2)

    def worker(item_name: str) -> dict:
        barrier.wait()
        return request_refund("C002", 1004, item_name, "damaged", db_path=temp_db)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(worker, "Cashews 500g")  # 480
        f2 = pool.submit(worker, "Curd 500g")     # 50
        results = [f1.result(), f2.result()]

    statuses = sorted(r["result"] for r in results)
    assert statuses == ["approved", "pending_review"]
    assert db.get_total_refunded_for_order(1004, db_path=temp_db) == 530


def test_concurrent_duplicate_refund_allows_only_one(temp_db: Path) -> None:
    """Simultaneous refund calls for the same item approve once and refuse once."""
    barrier = threading.Barrier(2)

    def worker() -> dict:
        barrier.wait()
        return request_refund("C001", 1001, "Tomatoes 1kg", "rotten", db_path=temp_db)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(worker)
        f2 = pool.submit(worker)
        results = [f1.result(), f2.result()]

    statuses = sorted(r["result"] for r in results)
    assert statuses == ["approved", "refused"]
    assert len(db.get_refunds_for_order(1001, db_path=temp_db)) == 1
