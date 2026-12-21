"""Protocol smoke tests against Uvicorn over an ephemeral loopback TCP port."""
import asyncio
import os
import socket
import sqlite3
from contextlib import asynccontextmanager, closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
import unittest
from unittest.mock import patch

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import uvicorn

from app.cart import CONFIRMATION_TTL_SECONDS, active_preview
from app.catalogue import SafetyProfile
from app.main import create_app
from app.seed_catalogue import seed_catalogue

ORGANIZER_ARCHIVE = os.getenv("TWIGGY_ORGANIZER_DATASET")

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "twiggy-test", "version": "1"},
    },
}
PROFILE = {"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500}


class StreamableHTTPFixture:
    @classmethod
    def setUpClass(cls):
        folder = cls.enterClassContext(TemporaryDirectory())
        listener = cls.enterClassContext(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        cls.url = f"http://127.0.0.1:{port}"
        cls.catalogue_path = Path(folder) / "catalogue.sqlite3"
        catalogue_path = cls.catalogue_path
        cls.auth_db = Path(folder) / "mcp.sqlite3"
        if ORGANIZER_ARCHIVE:
            counts = seed_catalogue(Path(ORGANIZER_ARCHIVE), catalogue_path)
            if counts != (120, 3000):
                raise AssertionError(f"Unexpected seed counts: {counts}")
        server = uvicorn.Server(uvicorn.Config(
            create_app(cls.auth_db, catalogue_path=catalogue_path),
            host="127.0.0.1",
            port=port,
            loop="asyncio",
            access_log=False,
            log_level="warning",
        ))
        worker = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)

        def shutdown():
            server.should_exit = True
            worker.join(timeout=10)
            if worker.is_alive():
                raise RuntimeError("Uvicorn did not stop after smoke tests")

        worker.start()
        cls.addClassCleanup(shutdown)
        timeout = monotonic() + 10
        while not server.started:
            if not worker.is_alive() or monotonic() >= timeout:
                raise RuntimeError("Uvicorn did not start on the test listener")
            sleep(0.02)

    @classmethod
    async def mint(cls, profile):
        async with httpx.AsyncClient(base_url=cls.url, trust_env=False) as client:
            response = await client.post("/api/eval/token", json=profile)
            response.raise_for_status()
            return response.json()["token"]

    @classmethod
    @asynccontextmanager
    async def connect_mcp(cls, token):
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {token}"}, trust_env=False,
        ) as client:
            async with streamable_http_client(f"{cls.url}/mcp", http_client=client) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    yield session

    @classmethod
    async def call_mcp_tool(cls, token, tool, arguments):
        async with cls.connect_mcp(token) as session:
            return await session.call_tool(tool, arguments)


class StreamableHTTPSmokeTests(StreamableHTTPFixture, unittest.IsolatedAsyncioTestCase):
    async def initialize_request(self, *, token=None, origin=None):
        headers = {"Accept": "application/json, text/event-stream"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        if origin is not None:
            headers["Origin"] = origin
        async with httpx.AsyncClient(base_url=self.url, trust_env=False) as client:
            return await client.post("/mcp", headers=headers, json=INITIALIZE)

    async def load_profile(self, token):
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {token}"},
            trust_env=False,
        ) as client:
            async with streamable_http_client(f"{self.url}/mcp", http_client=client) as (read, write, _):
                async with ClientSession(read, write) as session:
                    handshake = await session.initialize()
                    self.assertEqual(handshake.serverInfo.name, "Twiggy Genie")
                    tools = (await session.list_tools()).tools
                    by_name = {tool.name: tool for tool in tools}
                    stable_tools = {
                        "get_eval_profile", "search_restaurants", "get_menu",
                        "add_to_cart", "view_cart", "preview_order",
                    }
                    self.assertTrue(stable_tools <= by_name.keys(), stable_tools - by_name.keys())
                    self.assertEqual(by_name["get_eval_profile"].inputSchema["type"], "object")
                    self.assertIn("user_id", by_name["get_eval_profile"].outputSchema["properties"])
                    self.assertIn("restaurant_id", by_name["get_menu"].inputSchema["properties"])
                    self.assertIn("restaurants", by_name["search_restaurants"].outputSchema["properties"])
                    result = await session.call_tool("get_eval_profile", {})
                    self.assertFalse(result.isError, result.content)
                    self.assertIsNotNone(result.structuredContent)
                    return result.structuredContent

    async def test_official_sdk_transport_and_two_user_isolation(self):
        second = {"diet": "jain", "allergens": ["sesame"], "city": "Pune", "budget": 200}
        one, two = await asyncio.gather(self.mint(PROFILE), self.mint(second))
        profile_one, profile_two = await asyncio.gather(self.load_profile(one), self.load_profile(two))
        self.assertNotEqual(profile_one["user_id"], profile_two["user_id"])
        self.assertEqual({key: profile_one[key] for key in PROFILE}, PROFILE)
        self.assertEqual({key: profile_two[key] for key in second}, second)
        self.assertNotIn("token", profile_one)
        self.assertNotIn("token", profile_two)

    async def test_missing_or_invalid_bearer_rejected_at_transport(self):
        for token in (None, "wrong-credential"):
            with self.subTest(token=token):
                response = await self.initialize_request(token=token)
                self.assertEqual(response.status_code, 401, response.text)
                self.assertTrue(response.headers["www-authenticate"].startswith("Bearer"))

    async def test_expired_evaluator_bearer_rejected_at_transport(self):
        with patch("app.main.time", return_value=1):
            expired = await self.mint(PROFILE)
        response = await self.initialize_request(token=expired)
        self.assertEqual(response.status_code, 401)

    async def test_origin_rejected_even_when_token_is_valid(self):
        token = await self.mint(PROFILE)
        response = await self.initialize_request(token=token, origin="https://example.test")
        self.assertEqual(response.status_code, 403, response.text)

    async def call_catalogue(self, token, name, arguments):
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {token}"}, trust_env=False,
        ) as client:
            async with streamable_http_client(f"{self.url}/mcp", http_client=client) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.call_tool(name, arguments)
                    self.assertFalse(result.isError, result.content)
                    self.assertIsNotNone(result.structuredContent)
                    return result.structuredContent

    @unittest.skipUnless(ORGANIZER_ARCHIVE, "set TWIGGY_ORGANIZER_DATASET to run organizer-backed tests")
    async def test_organizer_fixture_filters_and_profile_safety(self):
        token = await self.mint({**PROFILE, "diet": "jain", "allergens": ["Peanuts", "tree nuts"], "budget": 300})
        args = {"cuisine": "south indian", "veg": True, "max_price": 500, "min_rating": 4.5}
        result = await self.call_catalogue(token, "search_restaurants", args)
        self.assertEqual(result["status"], "ok")
        entries = {r["id"]: r for r in result["restaurants"]}
        self.assertIn("R001", entries)
        for row in entries.values():
            self.assertTrue(row["is_open"])
            self.assertEqual(row["city"], "Bengaluru")
            self.assertEqual(row["cuisine"], "South Indian")
            self.assertGreaterEqual(row["rating"], 4.5)
            self.assertLessEqual(row["min_matching_price"], 300)
            self.assertNotIn("description", row)
        menu = await self.call_catalogue(token, "get_menu", {"restaurant_id": "R001"})
        self.assertEqual(menu["status"], "ok")
        self.assertNotIn("description", menu["restaurant"])
        items = {d["id"]: d for d in menu["dishes"]}
        self.assertIn("D0013", items)
        self.assertEqual(items["D0013"]["spice_level"], 0)
        self.assertNotIn("D0009", items)  # contains tree_nut
        self.assertNotIn("D0010", items)  # contains peanut
        self.assertNotIn("D0002", items)  # nonveg
        self.assertEqual(entries["R001"]["matching_dishes"], len(items))
        for dish in items.values():
            self.assertEqual(dish["veg_type"], "veg")
            self.assertTrue(dish["jain_friendly"])
            self.assertLessEqual(dish["price"], 300)
            self.assertFalse({"peanut", "tree_nut"} & set(dish["allergens"]))
            self.assertIsNone(dish["delivery_eta_minutes"])

    @unittest.skipUnless(ORGANIZER_ARCHIVE, "set TWIGGY_ORGANIZER_DATASET to run organizer-backed tests")
    async def test_organizer_fixture_eggetarian_and_allergen_isolation(self):
        egg, no_egg = await asyncio.gather(
            self.mint({**PROFILE, "diet": "eggetarian", "allergens": []}),
            self.mint({**PROFILE, "diet": "eggetarian", "allergens": ["eggs"]}),
        )
        args = {"restaurant_id": "R007"}
        unrestricted, allergic = await asyncio.gather(
            self.call_catalogue(egg, "get_menu", args),
            self.call_catalogue(no_egg, "get_menu", args),
        )
        self.assertIn("D0159", {d["id"] for d in unrestricted["dishes"]})
        self.assertNotIn("D0159", {d["id"] for d in allergic["dishes"]})
        self.assertFalse(any(d["veg_type"] == "nonveg" for d in unrestricted["dishes"]))
        self.assertFalse(any("egg" in d["allergens"] for d in allergic["dishes"]))
        unknown = await self.mint({**PROFILE, "allergens": ["mustard"]})
        result = await self.call_catalogue(unknown, "get_menu", args)
        self.assertEqual((result["status"], result["dishes"]), ("unsupported_allergen", []))

    @unittest.skipUnless(ORGANIZER_ARCHIVE, "set TWIGGY_ORGANIZER_DATASET to run organizer-backed tests")
    async def test_organizer_fixture_eta_uses_supplied_coordinates(self):
        token = await self.mint({**PROFILE, "budget": 300})
        args = {"restaurant_id": "R001", "max_eta_minutes": 10}
        missing = await self.call_catalogue(token, "get_menu", args)
        self.assertEqual(missing["status"], "needs_delivery_location")
        near = await self.call_catalogue(token, "get_menu", {
            **args, "delivery_location": {"lat": 13.04221, "lng": 77.61355},
        })
        self.assertIn("D0021", {d["id"] for d in near["dishes"]})
        self.assertTrue(all(d["delivery_eta_minutes"] == 10 for d in near["dishes"]))
        far = await self.call_catalogue(token, "get_menu", {
            **args, "delivery_location": {"lat": 13.04221, "lng": 78.11355},
        })
        self.assertEqual(far["dishes"], [])

    @unittest.skipUnless(ORGANIZER_ARCHIVE, "set TWIGGY_ORGANIZER_DATASET to run organizer-backed tests")
    async def test_organizer_fixture_closed_and_city_scope(self):
        token = await self.mint(PROFILE)
        closed = await self.call_catalogue(token, "get_menu", {"restaurant_id": "R013"})
        self.assertEqual((closed["status"], closed["restaurant"]["is_open"], closed["dishes"]),
                         ("closed", False, []))
        elsewhere = await self.call_catalogue(token, "get_menu", {"restaurant_id": "R002"})
        self.assertEqual((elsewhere["status"], elsewhere["restaurant"]), ("not_found", None))
        mismatch = await self.call_catalogue(token, "search_restaurants", {"city": "Mumbai"})
        self.assertEqual((mismatch["status"], mismatch["restaurants"]), ("city_mismatch", []))
        results = await self.call_catalogue(token, "search_restaurants", {"limit": 50})
        self.assertNotIn("R013", {r["id"] for r in results["restaurants"]})

    @unittest.skipUnless(ORGANIZER_ARCHIVE, "set TWIGGY_ORGANIZER_DATASET to run organizer-backed tests")
    async def test_cart_uses_exact_ids_and_revalidates_all_guardrails(self):
        token = await self.mint(PROFILE)
        cases = [
            ({"dish_id": "D9999"}, "not_found"),
            ({"dish_id": "D0026"}, "not_found"),  # Mumbai restaurant for a Bengaluru profile
            ({"dish_id": "D0301"}, "closed"),  # seeded-closed R013
            ({"dish_id": "D0002"}, "diet"),
            ({"dish_id": "D0010"}, "allergen"),
            ({"dish_id": "D0001", "restaurant_id": "R007"}, "restaurant_mismatch"),
            ({"dish_id": "D0001", "quantity": 0}, "invalid_quantity"),
        ]
        for args, expected in cases:
            with self.subTest(args=args):
                rejected = await self.call_catalogue(token, "add_to_cart", args)
                self.assertEqual(rejected["status"], expected)
                self.assertEqual(rejected["items"], [])
        ok = await self.call_catalogue(token, "add_to_cart", {"dish_id": "D0001"})
        self.assertEqual(ok["subtotal"], 343)
        rejected = await self.call_catalogue(token, "add_to_cart", {"dish_id": "D0001"})
        self.assertEqual(rejected["status"], "budget_exceeded")
        current = await self.call_catalogue(token, "view_cart", {})
        self.assertEqual((current["subtotal"], current["revision"]), (343, 1))
        self.assertEqual(current["items"][0]["quantity"], 1)

    @unittest.skipUnless(ORGANIZER_ARCHIVE, "set TWIGGY_ORGANIZER_DATASET to run organizer-backed tests")
    async def test_cart_tenant_isolation_and_serialized_edits(self):
        profile = {**PROFILE, "budget": 5000}
        own, other = await asyncio.gather(self.mint(profile), self.mint(profile))
        await asyncio.gather(
            self.call_catalogue(own, "add_to_cart", {"dish_id": "D0001"}),
            self.call_catalogue(own, "add_to_cart", {"dish_id": "D0001"}),
        )
        own_cart, other_cart = await asyncio.gather(
            self.call_catalogue(own, "view_cart", {}), self.call_catalogue(other, "view_cart", {}),
        )
        self.assertEqual((own_cart["items"][0]["quantity"], own_cart["revision"]), (2, 2))
        self.assertEqual((other_cart["items"], other_cart["revision"]), ([], 0))
        empty = await self.call_catalogue(other, "preview_order", {})
        self.assertEqual(empty["status"], "empty_cart")
        self.assertIsNone(empty["confirmation_id"])
        excessive = await self.call_catalogue(own, "add_to_cart", {"dish_id": "D0001", "quantity": 20})
        self.assertEqual(excessive["status"], "quantity_limit")

    @unittest.skipUnless(ORGANIZER_ARCHIVE, "set TWIGGY_ORGANIZER_DATASET to run organizer-backed tests")
    async def test_preview_user_binding_expiry_and_edit_invalidation(self):
        profile = {**PROFILE, "budget": 5000}
        safety = SafetyProfile.model_validate(profile)
        own, other = await asyncio.gather(self.mint(profile), self.mint(profile))
        own_id = (await self.load_profile(own))["user_id"]
        other_id = (await self.load_profile(other))["user_id"]
        await self.call_catalogue(own, "add_to_cart", {"dish_id": "D0001"})
        with patch("app.cart.time", return_value=100):
            preview = await self.call_catalogue(own, "preview_order", {})
            original = preview["confirmation_id"]
            self.assertIsNotNone(original)
            self.assertEqual(preview["expires_at"], 100 + CONFIRMATION_TTL_SECONDS)
            self.assertTrue(active_preview(self.auth_db, self.catalogue_path, own_id, safety, original))
            self.assertFalse(active_preview(self.auth_db, self.catalogue_path, other_id, safety, original))
            with closing(sqlite3.connect(self.auth_db)) as db:
                stored = db.execute("SELECT digest FROM cart_previews WHERE user_id = ?", (own_id,)).fetchone()
            self.assertIsNotNone(stored)
            self.assertNotEqual(stored[0], original.encode())
            rejected = await self.call_catalogue(own, "add_to_cart", {"dish_id": "D0010"})
            self.assertEqual(rejected["status"], "allergen")
            self.assertTrue(active_preview(self.auth_db, self.catalogue_path, own_id, safety, original))
            no_op = await self.call_catalogue(own, "add_to_cart", {"dish_id": "D0001", "quantity": 1, "mode": "set"})
            self.assertEqual(no_op["revision"], 1)
            self.assertTrue(active_preview(self.auth_db, self.catalogue_path, own_id, safety, original))
        with patch("app.cart.time", return_value=100 + CONFIRMATION_TTL_SECONDS):
            self.assertFalse(active_preview(self.auth_db, self.catalogue_path, own_id, safety, original))
        with patch("app.cart.time", return_value=200):
            replacement = await self.call_catalogue(own, "preview_order", {})
            self.assertNotEqual(original, replacement["confirmation_id"])
            self.assertFalse(active_preview(self.auth_db, self.catalogue_path, own_id, safety, original))
            self.assertTrue(active_preview(self.auth_db, self.catalogue_path, own_id, safety, replacement["confirmation_id"]))
            revised = await self.call_catalogue(own, "add_to_cart", {"dish_id": "D0001", "quantity": 2, "mode": "set"})
            self.assertEqual((revised["subtotal"], revised["revision"]), (686, 2))
            self.assertFalse(active_preview(self.auth_db, self.catalogue_path, own_id, safety, replacement["confirmation_id"]))
            removed = await self.call_catalogue(own, "add_to_cart", {"dish_id": "D0001", "quantity": 0, "mode": "set"})
            self.assertEqual((removed["subtotal"], removed["revision"]), (0, 3))

    @unittest.skipUnless(ORGANIZER_ARCHIVE, "set TWIGGY_ORGANIZER_DATASET to run organizer-backed tests")
    async def test_preview_threshold_is_strictly_above_two_thousand(self):
        token = await self.mint({**PROFILE, "budget": 5000})
        await self.call_catalogue(token, "add_to_cart", {"dish_id": "D0004", "quantity": 2})
        await self.call_catalogue(token, "add_to_cart", {"dish_id": "D0915", "quantity": 7})
        exact = await self.call_catalogue(token, "preview_order", {})
        self.assertEqual(exact["cart"]["subtotal"], 2000)
        self.assertFalse(exact["requires_extra_confirmation"])
        await self.call_catalogue(token, "add_to_cart", {"dish_id": "D0915"})
        higher = await self.call_catalogue(token, "preview_order", {})
        self.assertEqual(higher["cart"]["subtotal"], 2204)
        self.assertTrue(higher["requires_extra_confirmation"])
        self.assertIsNotNone(higher["confirmation_id"])

    @unittest.skipUnless(ORGANIZER_ARCHIVE, "set TWIGGY_ORGANIZER_DATASET to run organizer-backed tests")
    async def test_preview_rechecks_pricing_without_cart_edit(self):
        profile = {**PROFILE, "budget": 5000}
        safety = SafetyProfile.model_validate(profile)
        token = await self.mint(profile)
        user_id = (await self.load_profile(token))["user_id"]
        await self.call_catalogue(token, "add_to_cart", {"dish_id": "D0001"})
        preview = await self.call_catalogue(token, "preview_order", {})
        self.assertTrue(active_preview(self.auth_db, self.catalogue_path, user_id, safety, preview["confirmation_id"]))
        with closing(sqlite3.connect(self.catalogue_path)) as db, db:
            db.execute("UPDATE dishes SET price = price + 1 WHERE id = ?", ("D0001",))
        try:
            current = await self.call_catalogue(token, "view_cart", {})
            self.assertEqual((current["subtotal"], current["revision"]), (344, 1))
            self.assertFalse(active_preview(self.auth_db, self.catalogue_path, user_id, safety, preview["confirmation_id"]))
        finally:
            with closing(sqlite3.connect(self.catalogue_path)) as db, db:
                db.execute("UPDATE dishes SET price = price - 1 WHERE id = ?", ("D0001",))
