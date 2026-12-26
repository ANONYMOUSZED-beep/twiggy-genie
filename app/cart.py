"""Evaluator carts and non-ordering previews. All state is scoped to bearer identity."""

from contextlib import closing, contextmanager
from functools import partial
from hashlib import sha256
from hmac import compare_digest
import json
from pathlib import Path
import secrets
import sqlite3
from time import time
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from app import catalogue

MAX_ITEM_QUANTITY = 20
MAX_DISTINCT_ITEMS = 50
EXTRA_CONFIRMATION_THRESHOLD = 2000
CONFIRMATION_TTL_SECONDS = 300
Quantity = Annotated[int, Field(ge=0, le=MAX_ITEM_QUANTITY, strict=True)]
EditMode = Literal["increment", "set"]
CartStatus = Literal[
    "ok",
    "empty_cart",
    "catalogue_unseeded",
    "not_found",
    "closed",
    "diet",
    "allergen",
    "unsupported_allergen",
    "budget_exceeded",
    "stale_cart",
    "invalid_quantity",
    "quantity_limit",
    "cart_limit",
    "restaurant_mismatch",
]


class CartLine(BaseModel):
    dish_id: str
    restaurant_id: str
    name: str
    quantity: int
    unit_price: int
    line_total: int


class CartResult(BaseModel):
    status: CartStatus
    revision: int
    items: list[CartLine] = Field(default_factory=list)
    subtotal: int | None = None
    budget: float
    blocked_dish_id: str | None = None


class PreviewResult(BaseModel):
    status: CartStatus
    cart: CartResult
    confirmation_id: str | None = None
    expires_at: int | None = None
    requires_extra_confirmation: bool = False


def initialize_schema(connection: sqlite3.Connection) -> None:
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS cart_revisions (
            user_id TEXT PRIMARY KEY NOT NULL REFERENCES eval_users(user_id) ON DELETE CASCADE,
            revision INTEGER NOT NULL CHECK (revision > 0)
        );
        CREATE TABLE IF NOT EXISTS cart_lines (
            user_id TEXT NOT NULL REFERENCES eval_users(user_id) ON DELETE CASCADE,
            dish_id TEXT NOT NULL,
            quantity INTEGER NOT NULL CHECK (quantity BETWEEN 1 AND 20),
            PRIMARY KEY (user_id, dish_id)
        );
        CREATE TABLE IF NOT EXISTS cart_previews (
            user_id TEXT PRIMARY KEY NOT NULL REFERENCES eval_users(user_id) ON DELETE CASCADE,
            digest BLOB NOT NULL UNIQUE,
            revision INTEGER NOT NULL,
            cart_digest BLOB NOT NULL,
            expires_at INTEGER NOT NULL,
            requires_extra_confirmation INTEGER NOT NULL CHECK (requires_extra_confirmation IN (0, 1))
        );
    """)


@contextmanager
def cart_transaction(path: Path, *, write: bool):
    with closing(sqlite3.connect(path, timeout=5.0)) as db:
        db.row_factory = sqlite3.Row
        with db:
            db.execute("PRAGMA foreign_keys = ON")
            # Serialize edits and previews; reads see one consistent cart version.
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db


def cart_state(db: sqlite3.Connection, user_id: str) -> tuple[int, dict[str, int]]:
    revision = db.execute("SELECT revision FROM cart_revisions WHERE user_id = ?", (user_id,)).fetchone()
    lines = db.execute(
        "SELECT dish_id, quantity FROM cart_lines WHERE user_id = ? ORDER BY dish_id",
        (user_id,),
    )
    return (revision["revision"] if revision else 0), {r["dish_id"]: r["quantity"] for r in lines}


def load_dishes(path: Path, ids: set[str]) -> dict[str, sqlite3.Row] | None:
    if not ids:
        return {}
    if not path.is_file():
        return None
    with catalogue.open_catalogue(path) as db:
        slots = ", ".join("?" * len(ids))
        rows = db.execute(
            f"""
            SELECT d.*, r.city_key AS city_key, r.is_open AS is_open
            FROM dishes d JOIN restaurants r ON r.id = d.restaurant_id
            WHERE d.id IN ({slots})
            """,
            tuple(sorted(ids)),
        )
        return {r["id"]: r for r in rows}


def price_cart(
    dishes: dict[str, sqlite3.Row] | None,
    profile: catalogue.SafetyProfile,
    revision: int,
    quantities: dict[str, int],
) -> CartResult:
    fail = partial(CartResult, revision=revision, budget=profile.budget)
    if dishes is None:
        return fail(status="catalogue_unseeded")
    if not catalogue.profile_allergens(profile) <= catalogue.ALLERGENS:
        return fail(status="unsupported_allergen")
    lines = []
    for dish_id, quantity in sorted(quantities.items()):
        row = dishes.get(dish_id)
        if row is None or row["city_key"] != profile.city.strip().casefold():
            return fail(status="not_found", blocked_dish_id=dish_id)
        if not row["is_open"]:
            return fail(status="closed", blocked_dish_id=dish_id)
        tags = catalogue.dish_allergen_tags(row)
        blocked = catalogue.food_block_reason(profile, row, tags)
        if blocked is not None:
            return fail(status=blocked, blocked_dish_id=dish_id)
        lines.append(
            CartLine(
                dish_id=dish_id,
                restaurant_id=row["restaurant_id"],
                name=row["name"],
                quantity=quantity,
                unit_price=row["price"],
                line_total=row["price"] * quantity,
            )
        )
    subtotal = sum(line.line_total for line in lines)
    if subtotal > profile.budget:
        return fail(status="budget_exceeded", items=lines, subtotal=subtotal)
    return CartResult(status="ok", revision=revision, budget=profile.budget, items=lines, subtotal=subtotal)


def view(
    db_path: Path,
    catalogue_path: Path,
    user_id: str,
    profile: catalogue.SafetyProfile,
) -> CartResult:
    with cart_transaction(db_path, write=False) as db:
        profile = latest(db, user_id)
        revision, quantities = cart_state(db, user_id)
        return price_cart(load_dishes(catalogue_path, set(quantities)), profile, revision, quantities)


def edit(
    db_path: Path,
    catalogue_path: Path,
    user_id: str,
    profile: catalogue.SafetyProfile,
    dish_id: str,
    quantity: Quantity,
    mode: EditMode,
    restaurant_id: str | None = None,
) -> CartResult:
    dish_id = dish_id.strip().upper()
    with cart_transaction(db_path, write=True) as db:
        profile = latest(db, user_id)
        revision, quantities = cart_state(db, user_id)
        before = quantities.get(dish_id, 0)
        after = before + quantity if mode == "increment" else quantity
        items = load_dishes(catalogue_path, set(quantities) | ({dish_id} if after else set()))
        snapshot = price_cart(items, profile, revision, quantities)

        def rejected(status: CartStatus, blocked: str | None = dish_id) -> CartResult:
            return snapshot.model_copy(update={"status": status, "blocked_dish_id": blocked})

        if mode == "increment" and quantity == 0:
            return rejected("invalid_quantity")
        if after > MAX_ITEM_QUANTITY:
            return rejected("quantity_limit")
        if restaurant_id is not None and after:
            selected = items.get(dish_id) if items is not None else None
            if selected is not None and selected["restaurant_id"] != restaurant_id.strip().upper():
                return rejected("restaurant_mismatch")
        if after == before:
            return snapshot
        proposed = dict(quantities)
        if after:
            proposed[dish_id] = after
        else:
            proposed.pop(dish_id)
        if len(proposed) > MAX_DISTINCT_ITEMS:
            return rejected("cart_limit")
        candidate = price_cart(items if proposed else {}, profile, revision + 1, proposed)
        # Removing/decreasing a line must remain possible even if a separate
        # stale item makes the cart temporarily unpreviewable.
        if candidate.status != "ok" and after >= before:
            return rejected(candidate.status, candidate.blocked_dish_id)
        if after == 0:
            db.execute("DELETE FROM cart_lines WHERE user_id = ? AND dish_id = ?", (user_id, dish_id))
        else:
            db.execute(
                """
                INSERT INTO cart_lines (user_id, dish_id, quantity) VALUES (?, ?, ?)
                ON CONFLICT (user_id, dish_id) DO UPDATE SET quantity = excluded.quantity
                """,
                (user_id, dish_id, after),
            )
        db.execute(
            """
            INSERT INTO cart_revisions (user_id, revision) VALUES (?, ?)
            ON CONFLICT (user_id) DO UPDATE SET revision = excluded.revision
            """,
            (user_id, revision + 1),
        )
        db.execute("DELETE FROM cart_previews WHERE user_id = ?", (user_id,))
        return candidate


def digest_text(value: str) -> bytes:
    return sha256(value.encode("utf-8")).digest()


def cart_fingerprint(cart: CartResult) -> bytes:
    # The ordered line IDs, quantities and prices prevent a preview silently
    # drifting if the catalogue is re-seeded without a cart edit.
    values = [(line.dish_id, line.restaurant_id, line.quantity, line.unit_price) for line in cart.items]
    return digest_text(json.dumps(values, separators=(",", ":")))


def preview(
    db_path: Path,
    catalogue_path: Path,
    user_id: str,
    profile: catalogue.SafetyProfile,
) -> PreviewResult:
    with cart_transaction(db_path, write=True) as db:
        profile = latest(db, user_id)
        revision, quantities = cart_state(db, user_id)
        cart = price_cart(load_dishes(catalogue_path, set(quantities)), profile, revision, quantities)
        if cart.status != "ok":
            return PreviewResult(status=cart.status, cart=cart)
        if not cart.items:
            return PreviewResult(status="empty_cart", cart=cart)
        confirmation_id = secrets.token_urlsafe(32)
        expires_at = int(time()) + CONFIRMATION_TTL_SECONDS
        # The dataset supplies only line prices; the threshold uses that subtotal.
        assert cart.subtotal is not None
        extra = cart.subtotal > EXTRA_CONFIRMATION_THRESHOLD
        db.execute(
            """
            INSERT INTO cart_previews VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (user_id) DO UPDATE SET
                digest = excluded.digest, revision = excluded.revision,
                cart_digest = excluded.cart_digest, expires_at = excluded.expires_at,
                requires_extra_confirmation = excluded.requires_extra_confirmation
            """,
            (user_id, digest_text(confirmation_id), revision, cart_fingerprint(cart), expires_at, extra),
        )
        return PreviewResult(
            status="ok",
            cart=cart,
            confirmation_id=confirmation_id,
            expires_at=expires_at,
            requires_extra_confirmation=extra,
        )


def active_preview(
    db_path: Path,
    catalogue_path: Path,
    user_id: str,
    profile: catalogue.SafetyProfile,
    confirmation_id: str,
) -> bool:
    """Internal read-only validity check; deliberately does not authorize or place orders."""
    with cart_transaction(db_path, write=False) as db:
        confirmation = db.execute(
            "SELECT * FROM cart_previews WHERE user_id = ? AND digest = ? AND expires_at > ?",
            (user_id, digest_text(confirmation_id), int(time())),
        ).fetchone()
        if confirmation is None:
            return False
        profile = latest(db, user_id)
        revision, quantities = cart_state(db, user_id)
        if revision != confirmation["revision"]:
            return False
        cart = price_cart(load_dishes(catalogue_path, set(quantities)), profile, revision, quantities)
        return cart.status == "ok" and compare_digest(cart_fingerprint(cart), confirmation["cart_digest"])


def latest(db, uid):
    row = db.execute("SELECT * FROM eval_users WHERE user_id=?", (uid,)).fetchone()
    return catalogue.SafetyProfile(**dict(row), allergens=json.loads(row["allergens_json"]))


def swap(path, cat, uid, dish_id, replacement_id, revision):
    with cart_transaction(path, write=True) as db:
        rev, qty = cart_state(db, uid)
        profile = latest(db, uid)
        rows = load_dishes(cat, set(qty) | {replacement_id})
        before = price_cart(rows, profile, rev, qty)
        if rev != revision or dish_id not in qty or dish_id == replacement_id:
            return before.model_copy(update={"status": "stale_cart"})
        count = qty.pop(dish_id) + qty.get(replacement_id, 0)
        if count > MAX_ITEM_QUANTITY:
            return before.model_copy(update={"status": "quantity_limit"})
        qty[replacement_id] = count
        result = price_cart(rows, profile, rev + 1, qty)
        if result.status != "ok":
            return before.model_copy(update={"status": result.status})
        db.execute("DELETE FROM cart_lines WHERE user_id=? AND dish_id=?", (uid, dish_id))
        db.execute("INSERT OR REPLACE INTO cart_lines VALUES (?,?,?)", (uid, replacement_id, count))
        db.execute("UPDATE cart_revisions SET revision=revision+1 WHERE user_id=?", (uid,))
        db.execute("DELETE FROM cart_previews WHERE user_id=?", (uid,))
        return result
