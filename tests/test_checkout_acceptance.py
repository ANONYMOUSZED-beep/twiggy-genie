"""Simulated checkout through the MCP SDK.

No requests leave localhost.
"""

import asyncio
import unittest
from unittest.mock import patch

from tests.test_mcp_transport import ORGANIZER_ARCHIVE, PROFILE, StreamableHTTPFixture

REQUIRED = {"place_order", "track_order", "cancel_order"}
HIGH_BUDGET_PROFILE = {**PROFILE, "budget": 5000}
PLACED_AT = 1_900_000_000  # Fixed synthetic epoch; never uses real waiting.


@unittest.skipUnless(ORGANIZER_ARCHIVE, "set TWIGGY_ORGANIZER_DATASET to run checkout")
class CheckoutAcceptanceTests(StreamableHTTPFixture, unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        if not ORGANIZER_ARCHIVE:
            raise RuntimeError(
                "Set TWIGGY_ORGANIZER_DATASET to the organizer archive for checkout acceptance."
            )
        super().setUpClass()

        async def registered_tools():
            async with cls.connect_mcp(await cls.mint(HIGH_BUDGET_PROFILE)) as session:
                return {t.name for t in (await session.list_tools()).tools}

        missing = REQUIRED - asyncio.run(registered_tools())
        if missing:
            raise AssertionError(f"Checkout tools not implemented yet: {', '.join(sorted(missing))}")

    async def ok(self, token, tool, args=None):
        result = await self.call_mcp_tool(token, tool, {} if args is None else args)
        self.assertFalse(result.isError, result.content)
        self.assertIsNotNone(result.structuredContent)
        body = result.structuredContent
        self.assertEqual(body["status"], "ok", body)
        return body

    async def refused(self, token, tool, args, reason, *, schema_error_allowed=False):
        result = await self.call_mcp_tool(token, tool, args)
        if schema_error_allowed and result.isError:
            return
        self.assertFalse(result.isError, result.content)
        self.assertIsNotNone(result.structuredContent)
        body = result.structuredContent
        self.assertEqual(body["status"], reason, body)
        self.assertIsNone(body.get("order"), body)

    async def preview_cart(self, token, quantity=1):
        await self.ok(token, "add_to_cart", {"dish_id": "D0001", "quantity": quantity})
        return await self.ok(token, "preview_order")

    async def place(self, token, preview, **additional):
        args = {"confirmation_id": preview["confirmation_id"], "confirmed": True, **additional}
        body = await self.ok(token, "place_order", args)
        self.assertEqual(body["order"]["state"], "PLACED")
        self.assertTrue(body["order"]["id"])
        return body["order"]["id"]

    async def track(self, token, order_id):
        body = await self.ok(token, "track_order", {"order_id": order_id})
        self.assertEqual(body["order"]["id"], order_id)
        return body["order"]["state"]

    async def test_place_requires_id_and_first_explicit_yes(self):
        token = await self.mint(HIGH_BUDGET_PROFILE)
        preview = await self.preview_cart(token)
        await self.refused(
            token,
            "place_order",
            {"confirmed": True},
            "invalid_confirmation",
            schema_error_allowed=True,
        )
        await self.refused(
            token,
            "place_order",
            {"confirmation_id": preview["confirmation_id"], "confirmed": False},
            "confirmation_required",
        )
        cart = await self.ok(token, "view_cart")
        self.assertEqual(cart["subtotal"], 343)
        await self.place(token, preview)

    async def test_threshold_exactly_2000_vs_extra_explicit_yes(self):
        exact = await self.mint(HIGH_BUDGET_PROFILE)
        await self.ok(exact, "add_to_cart", {"dish_id": "D0004", "quantity": 2})
        await self.ok(exact, "add_to_cart", {"dish_id": "D0915", "quantity": 7})
        at_limit = await self.ok(exact, "preview_order")
        self.assertEqual(at_limit["cart"]["subtotal"], 2000)
        self.assertFalse(at_limit["requires_extra_confirmation"])
        await self.place(exact, at_limit)

        over = await self.mint(HIGH_BUDGET_PROFILE)
        above_limit = await self.preview_cart(over, quantity=6)
        self.assertEqual(above_limit["cart"]["subtotal"], 2058)
        self.assertTrue(above_limit["requires_extra_confirmation"])
        args = {"confirmation_id": above_limit["confirmation_id"], "confirmed": True}
        await self.refused(over, "place_order", args, "extra_confirmation_required")
        await self.place(over, above_limit, extra_confirmed=True)

    async def test_cart_edit_invalidates_old_preview(self):
        token = await self.mint(HIGH_BUDGET_PROFILE)
        stale = await self.preview_cart(token)
        await self.ok(token, "add_to_cart", {"dish_id": "D0001", "quantity": 2, "mode": "set"})
        await self.refused(
            token,
            "place_order",
            {"confirmation_id": stale["confirmation_id"], "confirmed": True},
            "invalid_confirmation",
        )
        fresh = await self.ok(token, "preview_order")
        self.assertEqual(fresh["cart"]["subtotal"], 686)
        await self.place(token, fresh)

    async def test_expired_preview_and_consumed_preview_are_rejected(self):
        token = await self.mint(HIGH_BUDGET_PROFILE)
        with patch("app.cart.time", return_value=100):
            expired = await self.preview_cart(token)
        await self.refused(
            token,
            "place_order",
            {"confirmation_id": expired["confirmation_id"], "confirmed": True},
            "invalid_confirmation",
        )
        fresh = await self.ok(token, "preview_order")
        await self.place(token, fresh)
        await self.refused(
            token,
            "place_order",
            {"confirmation_id": fresh["confirmation_id"], "confirmed": True},
            "invalid_confirmation",
        )

    async def test_simultaneous_checkout_consumes_confirmation_only_once(self):
        token = await self.mint(HIGH_BUDGET_PROFILE)
        preview = await self.preview_cart(token)
        args = {"confirmation_id": preview["confirmation_id"], "confirmed": True}
        replies = await asyncio.gather(*(self.call_mcp_tool(token, "place_order", args) for _ in range(2)))
        for reply in replies:
            self.assertFalse(reply.isError, reply.content)
            self.assertIsNotNone(reply.structuredContent)
        statuses = sorted(reply.structuredContent["status"] for reply in replies)
        self.assertEqual(statuses, ["invalid_confirmation", "ok"])
        created = [
            reply.structuredContent["order"]["id"]
            for reply in replies
            if reply.structuredContent["status"] == "ok"
        ]
        self.assertEqual(len(created), 1)
        self.assertEqual(await self.track(token, created[0]), "PLACED")

    async def test_preview_and_order_belong_to_one_user(self):
        owner, other = await asyncio.gather(self.mint(HIGH_BUDGET_PROFILE), self.mint(HIGH_BUDGET_PROFILE))
        own_preview = await self.preview_cart(owner)
        # The other user also has the same cart contents, but that must not
        # let their authenticated request act on the owner's confirmation.
        await self.preview_cart(other)
        await self.refused(
            other,
            "place_order",
            {"confirmation_id": own_preview["confirmation_id"], "confirmed": True},
            "invalid_confirmation",
        )
        order_id = await self.place(owner, own_preview)
        for tool in ("track_order", "cancel_order"):
            await self.refused(other, tool, {"order_id": order_id}, "not_found")
        self.assertEqual(await self.track(owner, order_id), "PLACED")

    async def test_clock_drives_simulated_delivery_states(self):
        token = await self.mint(HIGH_BUDGET_PROFILE)
        preview = await self.preview_cart(token)
        # Draft seam: the orders module should expose an injectable clock.
        # Only order lifecycle time is frozen; confirmation expiry uses real UTC time.
        with patch("app.orders.now", return_value=PLACED_AT) as simulated:
            order_id = await self.place(token, preview)
            for seconds, state in (
                (0, "PLACED"),
                (60, "ACCEPTED"),
                (120, "PREPARING"),
                (180, "OUT_FOR_DELIVERY"),
                (240, "DELIVERED"),
                (1000, "DELIVERED"),
            ):
                with self.subTest(offset=seconds):
                    simulated.return_value = PLACED_AT + seconds
                    self.assertEqual(await self.track(token, order_id), state)

    async def test_early_cancellation_is_terminal_and_late_cancellation_is_refused(self):
        token = await self.mint(HIGH_BUDGET_PROFILE)
        other = await self.mint(HIGH_BUDGET_PROFILE)
        early = await self.preview_cart(token)
        late = await self.preview_cart(other)
        with patch("app.orders.now", return_value=PLACED_AT) as simulated:
            first_id = await self.place(token, early)
            second_id = await self.place(other, late)
            canceled = await self.ok(token, "cancel_order", {"order_id": first_id})
            self.assertEqual(canceled["order"]["state"], "CANCELLED")
            simulated.return_value = PLACED_AT + 180
            self.assertEqual(await self.track(token, first_id), "CANCELLED")
            self.assertEqual(await self.track(other, second_id), "OUT_FOR_DELIVERY")
            await self.refused(other, "cancel_order", {"order_id": second_id}, "cannot_cancel")
            self.assertEqual(await self.track(other, second_id), "OUT_FOR_DELIVERY")
