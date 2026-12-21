"""Isolated API tests; no external services or real user data."""
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import TOKEN_TTL_SECONDS, create_app

SAMPLE = {"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500}


def headers(token):
    return {"Authorization": f"Bearer {token}"}


class EvalAuthTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "tests.sqlite3"
        self.client = self.enterContext(TestClient(create_app(self.path)))

    def mint(self, profile=None):
        response = self.client.post("/api/eval/token", json=SAMPLE if profile is None else profile)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(set(response.json()), {"token"})
        return response.json()["token"]

    def read(self, token):
        response = self.client.get("/api/me", headers=headers(token))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        return response.json()

    def test_health(self):
        self.assertEqual(self.client.get("/health").json(), {"status": "ok"})

    def test_identical_inputs_create_distinct_identities(self):
        first, second = self.mint(), self.mint()
        self.assertNotEqual(first, second)
        self.assertNotEqual(self.read(first)["user_id"], self.read(second)["user_id"])

    def test_token_is_bound_to_its_own_profile(self):
        other = {**SAMPLE, "diet": "jain", "allergens": ["sesame"], "budget": 125}
        first, second = self.mint(), self.mint(other)
        for data, token in [(SAMPLE, first), (other, second)]:
            profile = self.read(token)
            self.assertEqual({key: profile[key] for key in data}, data)
        ignored = self.client.get(
            "/api/me",
            params={"user_id": self.read(second)["user_id"]},
            headers=headers(first),
        )
        self.assertEqual(ignored.json()["user_id"], self.read(first)["user_id"])

    def test_exact_evaluator_diet_vocabulary(self):
        for diet in ("veg", "jain", "eggetarian", "nonveg"):
            with self.subTest(diet=diet):
                self.assertEqual(self.read(self.mint({**SAMPLE, "diet": diet}))["diet"], diet)
        for invalid in (
            {**SAMPLE, "diet": "non-veg"},
            {**SAMPLE, "city": "  "},
            {**SAMPLE, "budget": -1},
            {**SAMPLE, "budget": True},
            {**SAMPLE, "user_id": "cannot-choose-a-user-id"},
        ):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.client.post("/api/eval/token", json=invalid).status_code, 422)

    def test_missing_invalid_and_non_bearer_are_rejected(self):
        real = self.mint()
        for authorization in (None, "Bearer wrong", f"Basic {real}"):
            with self.subTest(authorization=authorization):
                request_headers = {} if authorization is None else {"Authorization": authorization}
                response = self.client.get("/api/me", headers=request_headers)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.headers["www-authenticate"], "Bearer")

    def test_token_expires_at_exact_boundary(self):
        with patch("app.main.time", return_value=100):
            token = self.mint()
        with patch("app.main.time", return_value=100 + TOKEN_TTL_SECONDS - 1):
            self.read(token)
        with patch("app.main.time", return_value=100 + TOKEN_TTL_SECONDS):
            self.assertEqual(self.client.get("/api/me", headers=headers(token)).status_code, 401)

    def test_persists_across_apps_without_storing_raw_token(self):
        token = self.mint()
        original = self.read(token)
        with TestClient(create_app(self.path)) as restarted:
            self.assertEqual(restarted.get("/api/me", headers=headers(token)).json(), original)
        with closing(sqlite3.connect(self.path)) as connection:
            digest = connection.execute("SELECT digest FROM eval_tokens").fetchone()[0]
        self.assertEqual(len(digest), 32)
        self.assertNotIn(token.encode(), self.path.read_bytes())
