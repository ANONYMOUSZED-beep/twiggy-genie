"""One-use cart contributions. Invitees never get the owner's bearer or cart."""

import secrets
from time import time

from fastapi import HTTPException

from app import cart


def invite(path, uid):
    key = secrets.token_urlsafe(32)
    with cart.cart_transaction(path, write=True) as db:
        db.execute(
            "INSERT OR REPLACE INTO invites VALUES (?,?,?)", (uid, cart.digest_text(key), int(time()) + 900)
        )
    return {"code": key}


def contribute(path, cat, uid, key):
    with cart.cart_transaction(path, write=True) as db:
        row = db.execute(
            "SELECT user_id FROM invites WHERE digest=? AND expires>?", (cart.digest_text(key), int(time()))
        ).fetchone()
        if not row or row[0] == uid:
            raise HTTPException(400, "Invite expired, already used or belongs to you.")
        owner = row[0]
        rev, qty = cart.cart_state(db, owner)
        guest_rev, share = cart.cart_state(db, uid)
        if not share:
            raise HTTPException(400, "Add a dish to your own cart first.")
        dishes = cart.load_dishes(cat, set(qty) | set(share))
        if cart.price_cart(dishes, cart.latest(db, uid), guest_rev, share).status != "ok":
            raise HTTPException(409, "Please check your cart.")
        for item, count in share.items():
            qty[item] = qty.get(item, 0) + count
        if (
            max(qty.values()) > cart.MAX_ITEM_QUANTITY
            or len(qty) > cart.MAX_DISTINCT_ITEMS
            or cart.price_cart(dishes, cart.latest(db, owner), rev + 1, qty).status != "ok"
        ):
            raise HTTPException(
                409, "Items do not fit the host’s city, preferences, budget or cart limits."
            )
        db.executemany(
            "INSERT OR REPLACE INTO cart_lines VALUES (?,?,?)", [(owner, d, n) for d, n in qty.items()]
        )
        db.execute("INSERT OR REPLACE INTO cart_revisions VALUES (?,?)", (owner, rev + 1))
        db.execute("DELETE FROM cart_previews WHERE user_id=?", (owner,))
        db.execute("DELETE FROM invites WHERE user_id=?", (owner,))
    return {"status": "ok"}
