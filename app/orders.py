"""Transactional checkout and lazy wall-clock simulation."""

from time import time
from time import time as now
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel

from app import cart

STATES = ("PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED")


class Order(BaseModel):
    id: str
    state: Literal["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED", "CANCELLED"]
    placed_at: int
    cart: cart.CartResult
    address: str


class Result(BaseModel):
    status: Literal[
        "ok",
        "invalid_confirmation",
        "confirmation_required",
        "extra_confirmation_required",
        "not_found",
        "cannot_cancel",
    ]
    order: Order | None = None


def initialize(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS dialogue(user_id TEXT REFERENCES eval_users, conversation TEXT, data TEXT, PRIMARY KEY(user_id,conversation));
    CREATE TABLE IF NOT EXISTS invites(user_id TEXT PRIMARY KEY REFERENCES eval_users, digest BLOB UNIQUE, expires INTEGER);
    CREATE TABLE IF NOT EXISTS orders (
        id TEXT PRIMARY KEY, user_id TEXT REFERENCES eval_users, placed INTEGER,
        snapshot TEXT NOT NULL, address TEXT, cancelled INTEGER DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS by_owner ON orders(user_id, placed DESC);
    CREATE TABLE IF NOT EXISTS approvals(user_id TEXT PRIMARY KEY REFERENCES eval_users, digest BLOB);
    CREATE TABLE IF NOT EXISTS accounts(user_id TEXT PRIMARY KEY REFERENCES eval_users,
        email TEXT UNIQUE, salt BLOB, password_hash BLOB, address TEXT, location TEXT);
    """)


def place(path, cat, identity, confirmation_id, confirmed, extra_confirmed):
    uid = identity.user_id
    invalid = Result(status="invalid_confirmation")
    with cart.cart_transaction(path, write=True) as db:
        proof = cart.digest_text(confirmation_id)
        row = db.execute(
            "SELECT * FROM cart_previews WHERE user_id=? AND digest=? AND expires_at>?",
            (uid, proof, int(time())),
        ).fetchone()
        if not row:
            return invalid
        rev, qty = cart.cart_state(db, uid)
        current = cart.price_cart(cart.load_dishes(cat, set(qty)), cart.latest(db, uid), rev, qty)
        if (
            current.status != "ok"
            or not qty
            or rev != row["revision"]
            or cart.cart_fingerprint(current) != row["cart_digest"]
        ):
            return invalid
        if not confirmed:
            return Result(status="confirmation_required")
        if current.subtotal > cart.EXTRA_CONFIRMATION_THRESHOLD:
            first = db.execute(
                "SELECT 1 FROM approvals WHERE user_id=? AND digest=?", (uid, proof)
            ).fetchone()
            if not first or not extra_confirmed:
                db.execute(
                    "INSERT INTO approvals VALUES (?,?) ON CONFLICT(user_id) DO UPDATE SET digest=excluded.digest",
                    (uid, proof),
                )
                return Result(status="extra_confirmation_required")
        address = db.execute("SELECT address FROM accounts WHERE user_id=?", (uid,)).fetchone()
        order = Order(
            id=uuid4().hex,
            state="PLACED",
            placed_at=int(now()),
            cart=current,
            address=address["address"] if address else identity.city,
        )
        db.execute(
            "INSERT INTO orders VALUES (?,?,?,?,?,0)",
            (order.id, uid, order.placed_at, current.model_dump_json(), order.address),
        )
        clear(db, uid)
        return Result(status="ok", order=order)


def clear(db, uid):
    for table in ("cart_lines", "cart_previews", "approvals", "invites"):
        db.execute(f"DELETE FROM {table} WHERE user_id=?", (uid,))
    db.execute("UPDATE cart_revisions SET revision=revision+1 WHERE user_id=?", (uid,))


def read(path, uid, order_id=None, cancel=False):
    with cart.cart_transaction(path, write=cancel) as db:
        if order_id is None:
            row = db.execute(
                "SELECT * FROM orders WHERE user_id=? ORDER BY placed DESC,id DESC LIMIT 1", (uid,)
            ).fetchone()
        else:
            row = db.execute("SELECT * FROM orders WHERE user_id=? AND id=?", (uid, order_id)).fetchone()
        if not row:
            return Result(status="not_found")
        state = (
            "CANCELLED" if row["cancelled"] else STATES[max(0, min(4, int(now() - row["placed"]) // 60))]
        )
        if cancel:
            if state not in STATES[:2]:
                return Result(status="cannot_cancel")
            db.execute("UPDATE orders SET cancelled=1 WHERE id=?", (order_id,))
            state = "CANCELLED"
        return Result(
            status="ok",
            order=Order(
                id=row["id"],
                state=state,
                placed_at=row["placed"],
                cart=cart.CartResult.model_validate_json(row["snapshot"]),
                address=row["address"],
            ),
        )
