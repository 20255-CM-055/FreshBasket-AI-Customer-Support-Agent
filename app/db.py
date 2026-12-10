"""SQLite database access layer for FreshBasket Order Support Agent.

This module manages schema creation, idempotent sample-data seeding/resetting
from orders.json, and parameterized CRUD operations. Business-rule checks
(ownership policies, cancellation/refund eligibility, and caps) live separately
in app/rules.py.
"""

from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any, Dict, Iterator, List, Optional, Union

from app.config import settings

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS customers (
    customer_id TEXT PRIMARY KEY,
    name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    order_id INTEGER PRIMARY KEY,
    customer_id TEXT NOT NULL,
    status TEXT NOT NULL,
    FOREIGN KEY (customer_id) REFERENCES customers(customer_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS order_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    qty INTEGER NOT NULL,
    price NUMERIC NOT NULL,
    FOREIGN KEY (order_id) REFERENCES orders(order_id) ON DELETE CASCADE,
    UNIQUE (order_id, name)
);

CREATE TABLE IF NOT EXISTS refunds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL,
    customer_id TEXT NOT NULL,
    item_name TEXT NOT NULL,
    amount NUMERIC NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (order_id) REFERENCES orders(order_id) ON DELETE CASCADE,
    FOREIGN KEY (customer_id) REFERENCES customers(customer_id) ON DELETE CASCADE,
    UNIQUE (order_id, item_name)
);

CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id TEXT NOT NULL,
    tool TEXT NOT NULL,
    order_id INTEGER,
    result TEXT NOT NULL,
    reason TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (customer_id) REFERENCES customers(customer_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_orders_customer_id
    ON orders(customer_id);

CREATE INDEX IF NOT EXISTS idx_order_items_order_id
    ON order_items(order_id);

CREATE INDEX IF NOT EXISTS idx_refunds_order_id
    ON refunds(order_id);

CREATE INDEX IF NOT EXISTS idx_actions_customer_created
    ON actions(customer_id, created_at DESC, id DESC);
"""


def _resolve_db_path(db_path: Optional[Path] = None) -> Path:
    return Path(db_path) if db_path is not None else settings.database_path


def _resolve_orders_path(orders_path: Optional[Path] = None) -> Path:
    return Path(orders_path) if orders_path is not None else settings.orders_file_path


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_connection(
    db_path: Optional[Path] = None,
    isolation_level: Optional[str] = "",
) -> sqlite3.Connection:
    """Open a SQLite connection with foreign keys enabled and dict-like rows."""
    resolved = _resolve_db_path(db_path)
    resolved.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(resolved),
        timeout=15.0,
        isolation_level=isolation_level,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


@contextmanager
def get_db(db_path: Optional[Path] = None) -> Iterator[sqlite3.Connection]:
    """Yield a managed SQLite connection that commits, rolls back, and closes."""
    conn = get_connection(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextmanager
def write_transaction(db_path: Optional[Path] = None) -> Iterator[sqlite3.Connection]:
    """Yield a SQLite connection inside an atomic BEGIN IMMEDIATE transaction.

    Acquiring the write lock up front serializes concurrent writers so check-then-act
    operations (such as cumulative refund checks) cannot race past limits.
    """
    conn = get_connection(db_path, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE;")
        yield conn
        conn.execute("COMMIT;")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()


@contextmanager
def _use_conn(
    db_path: Optional[Path] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> Iterator[sqlite3.Connection]:
    """Reuse an existing transaction connection or open a scoped get_db session."""
    if conn is not None:
        yield conn
    else:
        with get_db(db_path) as scoped_conn:
            yield scoped_conn


def _create_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)


def _seed_from_json(conn: sqlite3.Connection, orders_path: Path) -> None:
    """Insert customers, orders, and line items from orders.json."""
    with orders_path.open("r", encoding="utf-8") as f:
        data = json.load(f)

    for customer in data.get("customers", []):
        conn.execute(
            "INSERT INTO customers (customer_id, name) VALUES (?, ?);",
            (customer["customer_id"], customer["name"]),
        )

    for order in data.get("orders", []):
        conn.execute(
            "INSERT INTO orders (order_id, customer_id, status) VALUES (?, ?, ?);",
            (order["order_id"], order["customer_id"], order["status"]),
        )
        for item in order.get("items", []):
            conn.execute(
                """
                INSERT INTO order_items (order_id, name, qty, price)
                VALUES (?, ?, ?, ?);
                """,
                (order["order_id"], item["name"], item["qty"], item["price"]),
            )


def init_db(
    db_path: Optional[Path] = None,
    orders_path: Optional[Path] = None,
) -> None:
    """Create schema and seed sample data only if the database is empty.

    Safe to call repeatedly or on cloud restarts (e.g. Render ephemeral storage):
    if tables are already populated, existing state is preserved without duplicates.
    """
    resolved_orders = _resolve_orders_path(orders_path)
    with get_db(db_path) as conn:
        _create_tables(conn)
        customer_count = conn.execute("SELECT COUNT(*) FROM customers;").fetchone()[0]
        order_count = conn.execute("SELECT COUNT(*) FROM orders;").fetchone()[0]
        if customer_count == 0 and order_count == 0:
            _seed_from_json(conn, resolved_orders)


def reset_db(
    db_path: Optional[Path] = None,
    orders_path: Optional[Path] = None,
) -> None:
    """Wipe all data and reload clean sample data from orders.json."""
    resolved_orders = _resolve_orders_path(orders_path)
    with get_db(db_path) as conn:
        _create_tables(conn)
        conn.execute("DELETE FROM actions;")
        conn.execute("DELETE FROM refunds;")
        conn.execute("DELETE FROM order_items;")
        conn.execute("DELETE FROM orders;")
        conn.execute("DELETE FROM customers;")
        _seed_from_json(conn, resolved_orders)


# ---------------------------------------------------------------------------
# Customer queries
# ---------------------------------------------------------------------------


def get_customer(
    customer_id: str,
    db_path: Optional[Path] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> Optional[Dict[str, Any]]:
    """Return a customer record by ID, or None if not found."""
    with _use_conn(db_path, conn) as active_conn:
        row = active_conn.execute(
            "SELECT customer_id, name FROM customers WHERE customer_id = ?;",
            (customer_id,),
        ).fetchone()
        return dict(row) if row is not None else None


def customer_exists(
    customer_id: str,
    db_path: Optional[Path] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> bool:
    """Return True when the customer_id exists in the customers table."""
    return get_customer(customer_id, db_path=db_path, conn=conn) is not None


# ---------------------------------------------------------------------------
# Order and order-item queries / updates
# ---------------------------------------------------------------------------


def _fetch_items_by_order_ids(
    conn: sqlite3.Connection,
    order_ids: List[int],
) -> Dict[int, List[Dict[str, Any]]]:
    """Fetch order_items for a list of order IDs in one parameterized query."""
    if not order_ids:
        return {}
    placeholders = ",".join("?" for _ in order_ids)
    rows = conn.execute(
        f"""
        SELECT order_id, name, qty, price
        FROM order_items
        WHERE order_id IN ({placeholders})
        ORDER BY id ASC;
        """,
        tuple(order_ids),
    ).fetchall()

    grouped: Dict[int, List[Dict[str, Any]]] = {oid: [] for oid in order_ids}
    for row in rows:
        grouped[row["order_id"]].append(
            {
                "name": row["name"],
                "qty": row["qty"],
                "price": row["price"],
            }
        )
    return grouped


def get_orders_by_customer(
    customer_id: str,
    db_path: Optional[Path] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> List[Dict[str, Any]]:
    """Return all orders (with items) belonging to customer_id."""
    with _use_conn(db_path, conn) as active_conn:
        order_rows = active_conn.execute(
            """
            SELECT order_id, customer_id, status
            FROM orders
            WHERE customer_id = ?
            ORDER BY order_id ASC;
            """,
            (customer_id,),
        ).fetchall()

        if not order_rows:
            return []

        order_ids = [row["order_id"] for row in order_rows]
        items_map = _fetch_items_by_order_ids(active_conn, order_ids)

        return [
            {
                "order_id": row["order_id"],
                "customer_id": row["customer_id"],
                "status": row["status"],
                "items": items_map.get(row["order_id"], []),
            }
            for row in order_rows
        ]


def get_order_by_id_for_customer(
    order_id: int,
    customer_id: str,
    db_path: Optional[Path] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> Optional[Dict[str, Any]]:
    """Return one order (with items) only if it belongs to customer_id."""
    with _use_conn(db_path, conn) as active_conn:
        row = active_conn.execute(
            """
            SELECT order_id, customer_id, status
            FROM orders
            WHERE order_id = ? AND customer_id = ?;
            """,
            (order_id, customer_id),
        ).fetchone()

        if row is None:
            return None

        items_map = _fetch_items_by_order_ids(active_conn, [order_id])
        return {
            "order_id": row["order_id"],
            "customer_id": row["customer_id"],
            "status": row["status"],
            "items": items_map.get(order_id, []),
        }


def update_order_status(
    order_id: int,
    customer_id: str,
    new_status: str,
    db_path: Optional[Path] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> bool:
    """Update the status of an order owned by customer_id.

    Returns True if a matching row was updated, False otherwise.
    """
    with _use_conn(db_path, conn) as active_conn:
        cursor = active_conn.execute(
            """
            UPDATE orders
            SET status = ?
            WHERE order_id = ? AND customer_id = ?;
            """,
            (new_status, order_id, customer_id),
        )
        return cursor.rowcount > 0


# ---------------------------------------------------------------------------
# Refund queries / inserts
# ---------------------------------------------------------------------------


def get_refunds_for_order(
    order_id: int,
    db_path: Optional[Path] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> List[Dict[str, Any]]:
    """Return all refund records recorded for order_id."""
    with _use_conn(db_path, conn) as active_conn:
        rows = active_conn.execute(
            """
            SELECT id, order_id, customer_id, item_name, amount, reason, status, created_at
            FROM refunds
            WHERE order_id = ?
            ORDER BY id ASC;
            """,
            (order_id,),
        ).fetchall()
        return [dict(row) for row in rows]


def get_refund_for_order_item(
    order_id: int,
    item_name: str,
    db_path: Optional[Path] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> Optional[Dict[str, Any]]:
    """Return an existing refund for (order_id, item_name), or None."""
    with _use_conn(db_path, conn) as active_conn:
        row = active_conn.execute(
            """
            SELECT id, order_id, customer_id, item_name, amount, reason, status, created_at
            FROM refunds
            WHERE order_id = ? AND item_name = ?;
            """,
            (order_id, item_name),
        ).fetchone()
        return dict(row) if row is not None else None


def get_total_refunded_for_order(
    order_id: int,
    db_path: Optional[Path] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> Union[int, float]:
    """Return the sum of all recorded refund amounts for order_id."""
    with _use_conn(db_path, conn) as active_conn:
        row = active_conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS total FROM refunds WHERE order_id = ?;",
            (order_id,),
        ).fetchone()
        return row["total"] if row is not None else 0


def create_refund(
    order_id: int,
    customer_id: str,
    item_name: str,
    amount: Union[int, float],
    reason: str,
    status: str,
    db_path: Optional[Path] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> Dict[str, Any]:
    """Insert a new refund record and return it."""
    created_at = _utc_now_iso()
    with _use_conn(db_path, conn) as active_conn:
        cursor = active_conn.execute(
            """
            INSERT INTO refunds (
                order_id, customer_id, item_name, amount, reason, status, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?);
            """,
            (order_id, customer_id, item_name, amount, reason, status, created_at),
        )
        return {
            "id": cursor.lastrowid,
            "order_id": order_id,
            "customer_id": customer_id,
            "item_name": item_name,
            "amount": amount,
            "reason": reason,
            "status": status,
            "created_at": created_at,
        }


# ---------------------------------------------------------------------------
# Action history queries / inserts
# ---------------------------------------------------------------------------


def log_action(
    customer_id: str,
    tool: str,
    result: str,
    order_id: Optional[int] = None,
    reason: Optional[str] = None,
    db_path: Optional[Path] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> Dict[str, Any]:
    """Record a tool execution in the action history table."""
    created_at = _utc_now_iso()
    with _use_conn(db_path, conn) as active_conn:
        cursor = active_conn.execute(
            """
            INSERT INTO actions (customer_id, tool, order_id, result, reason, created_at)
            VALUES (?, ?, ?, ?, ?, ?);
            """,
            (customer_id, tool, order_id, result, reason, created_at),
        )
        return {
            "id": cursor.lastrowid,
            "customer_id": customer_id,
            "tool": tool,
            "order": order_id,
            "result": result,
            "reason": reason,
            "time": created_at,
        }


def get_actions_for_customer(
    customer_id: str,
    db_path: Optional[Path] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> List[Dict[str, Any]]:
    """Return action history for customer_id ordered newest first."""
    with _use_conn(db_path, conn) as active_conn:
        rows = active_conn.execute(
            """
            SELECT tool, order_id AS "order", result, reason, created_at AS time
            FROM actions
            WHERE customer_id = ?
            ORDER BY created_at DESC, id DESC;
            """,
            (customer_id,),
        ).fetchall()
        return [dict(row) for row in rows]
