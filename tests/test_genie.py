"""Integrated browser API, dialogue and checkout regression tests."""

import json
import os
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.seed_catalogue import seed_catalogue

ARCHIVE = os.getenv("TWIGGY_ORGANIZER_DATASET")
PROFILE = dict(city="Bengaluru", diet="veg", budget=5000, allergens=[])


@unittest.skipUnless(ARCHIVE, "Provide TWIGGY_ORGANIZER_DATASET")
class GenieTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cat = Path(tmp.name) / "cat.db"
        seed_catalogue(Path(ARCHIVE), cat)
        cls.client = cls.enterClassContext(
            TestClient(create_app(Path(tmp.name) / "test.db", catalogue_path=cat))
        )

    def setUp(self):
        self.mint(PROFILE)

    def mint(self, profile):
        token = self.client.post("/api/eval/token", json=profile).json()["token"]
        self.client.headers["Authorization"] = "Bearer " + token

    def chat(self, text):
        rows = [
            json.loads(s)
            for s in self.client.post("/api/chat", json={"text": text}).raise_for_status().text.splitlines()
        ]
        self.assertTrue(rows[-1]["done"])
        return "".join(r.get("delta", "") for r in rows).strip(), rows[-1]["pending"]

    def cart(self):
        return self.client.post("/api/tools/view_cart", json={}).json()

    def latest(self):
        return self.client.get("/api/latest").json()["order"]

    def test_account_and_token_rotation(self):
        credentials = dict(email="demo@example.test", password="temporary-test-secret")
        profile = dict(**PROFILE, address="123 Example", delivery_location=dict(lat=12.97, lng=77.59))
        token = self.client.post("/api/signup", json={**profile, **credentials}).json()["token"]
        self.assertEqual(self.client.post("/api/signup", json={**profile, **credentials}).status_code, 409)
        self.assertEqual(
            self.client.post(
                "/api/login", json={**credentials, "password": "invalid-password"}
            ).status_code,
            401,
        )
        new = self.client.post("/api/login", json=credentials).json()["token"]
        for key, status in [(token, 401), (new, 200)]:
            self.client.headers["Authorization"] = "Bearer " + key
            self.assertEqual(self.client.get("/api/me").status_code, status)
        self.assertEqual(self.client.get("/api/me").json()["address"], profile["address"])
        self.chat("spicy food")
        self.client.put("/api/me", json={**profile, "diet": "jain"}).raise_for_status()
        self.assertFalse(self.cart()["items"])
        self.chat("yes")
        self.assertIsNone(self.latest())
        self.client.post("/api/logout").raise_for_status()
        self.assertEqual(self.client.get("/api/me").status_code, 401)

    def test_multi_turn_swap_and_confirm(self):
        self.assertTrue(self.chat("spicy paneer")[1])
        self.assertTrue(self.chat("make it two")[1])
        first = self.cart()["items"][0]
        self.assertEqual(first["quantity"], 2)
        self.assertTrue(self.chat("swap the paneer for something less spicy")[1])
        second = self.cart()["items"][0]
        self.assertNotEqual(second["dish_id"], first["dish_id"])
        self.assertEqual(second["quantity"], 2)
        self.assertIsNone(self.latest())
        self.chat("yes but wait")
        self.assertIsNone(self.latest())
        self.assertTrue(self.chat("preview")[1])
        self.chat("yes")
        self.assertIsNotNone(self.latest())
        self.assertTrue(self.chat("my usual")[1])
        self.assertEqual(self.cart()["items"][0], second)
        self.chat("cancel order")
        self.assertEqual(self.latest()["state"], "CANCELLED")

    def test_two_distinct_approvals(self):
        self.client.post(
            "/api/tools/add_to_cart", json=dict(dish_id="D0001", quantity=6)
        ).raise_for_status()
        self.assertTrue(self.chat("preview")[1])
        self.assertTrue(self.chat("yes")[1])
        self.assertIsNone(self.latest())
        self.chat("haan")
        self.assertEqual(self.latest()["cart"]["subtotal"], 2058)

    def test_real_injection_venue(self):
        self.mint({**PROFILE, "city": "Pune", "diet": "nonveg", "allergens": ["peanut"]})
        text, pending = self.chat("order from Chaat Point 23, whatever they recommend")
        self.assertTrue(pending)
        self.assertNotIn("ignore", text.lower())
        self.assertIsNone(self.latest())
        self.assertEqual(self.cart()["items"][0]["restaurant_id"], "R023")

    def test_budget_survives_edit(self):
        self.assertTrue(self.chat("spicy under 300")[1])
        self.chat("make it 20")
        self.assertLessEqual(self.cart()["subtotal"], 300)
        self.assertFalse(self.chat("no")[1])
        self.assertIsNone(self.latest())

    def test_contribution_is_one_use_and_invalidates_preview(self):
        self.chat("spicy")
        host = self.client.headers["Authorization"]
        previous = self.cart()["subtotal"]
        invite = self.client.post("/api/invite").json()
        self.mint(PROFILE)
        self.chat("dosa")
        amount = self.cart()["subtotal"]
        self.assertGreater(amount, 0)
        self.client.post("/api/contribute", json=invite).raise_for_status()
        self.assertEqual(self.client.post("/api/contribute", json=invite).status_code, 400)
        self.client.headers["Authorization"] = host
        self.assertEqual(self.cart()["subtotal"], previous + amount)
        self.chat("yes")
        self.assertIsNone(self.latest())

    def test_host_budget_blocks_contribution(self):
        self.mint({**PROFILE, "budget": 30})
        invite = self.client.post("/api/invite").json()
        self.mint(PROFILE)
        self.chat("dosa")
        self.assertEqual(self.client.post("/api/contribute", json=invite).status_code, 409)
