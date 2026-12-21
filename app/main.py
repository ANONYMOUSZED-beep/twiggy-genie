"""Twiggy's isolated evaluator identities. No commerce side effects."""
from contextlib import asynccontextmanager, closing, contextmanager
from hashlib import sha256
from pathlib import Path
import json
import os
import secrets
import sqlite3
from time import time
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Diet = Literal["veg", "jain", "eggetarian", "nonveg"]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
TOKEN_TTL_SECONDS = 24 * 60 * 60
bearer = HTTPBearer(auto_error=False)


class EvalProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    diet: Diet
    allergens: list[Label] = Field(max_length=50)
    city: Label
    budget: float = Field(ge=0, strict=True, allow_inf_nan=False)


class CurrentProfile(EvalProfile):
    user_id: str


class IssuedToken(BaseModel):
    token: str


def token_digest(token: str) -> bytes:
    # This hashes a random 256-bit bearer credential, not a human password.
    return sha256(token.encode("utf-8")).digest()


@contextmanager
def database(path: Path):
    with closing(sqlite3.connect(path, timeout=5.0)) as connection:
        connection.row_factory = sqlite3.Row
        # Commit successful writes together; an exception rolls back the transaction.
        with connection:
            connection.execute("PRAGMA foreign_keys = ON")
            yield connection


def resolve_eval_profile(path: Path, token: str) -> CurrentProfile | None:
    with database(path) as connection:
        row = connection.execute(
            """
            SELECT u.user_id, u.diet, u.allergens_json, u.city, u.budget
            FROM eval_tokens t JOIN eval_users u ON u.user_id = t.user_id
            WHERE t.digest = ? AND t.expires_at > ?
            """,
            (token_digest(token), int(time())),
        ).fetchone()
    if row is None:
        return None
    values = dict(row)
    values["allergens"] = json.loads(values.pop("allergens_json"))
    return CurrentProfile.model_validate(values)


def create_app(db_path: str | Path | None = None) -> FastAPI:
    path = Path(db_path if db_path is not None else os.getenv("TWIGGY_DB_PATH", ".twiggy/eval.sqlite3"))

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        path.parent.mkdir(parents=True, exist_ok=True)
        with database(path) as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS eval_users (
                    user_id TEXT PRIMARY KEY NOT NULL,
                    diet TEXT NOT NULL CHECK (diet IN ('veg', 'jain', 'eggetarian', 'nonveg')),
                    allergens_json TEXT NOT NULL,
                    city TEXT NOT NULL,
                    budget REAL NOT NULL CHECK (budget >= 0)
                );
                CREATE TABLE IF NOT EXISTS eval_tokens (
                    digest BLOB PRIMARY KEY NOT NULL,
                    user_id TEXT NOT NULL UNIQUE REFERENCES eval_users(user_id) ON DELETE CASCADE,
                    expires_at INTEGER NOT NULL
                );
            """)
        yield

    application = FastAPI(title="Twiggy Genie: evaluator auth seed", lifespan=lifespan)

    @application.get("/health")
    def health():
        return {"status": "ok"}

    @application.post("/api/eval/token", response_model=IssuedToken)
    def issue_eval_token(profile: EvalProfile, response: Response) -> IssuedToken:
        user_id = str(uuid4())
        raw_token = secrets.token_urlsafe(32)
        with database(path) as connection:
            connection.execute(
                "INSERT INTO eval_users VALUES (?, ?, ?, ?, ?)",
                (user_id, profile.diet, json.dumps(profile.allergens), profile.city, profile.budget),
            )
            connection.execute(
                "INSERT INTO eval_tokens VALUES (?, ?, ?)",
                (token_digest(raw_token), user_id, int(time()) + TOKEN_TTL_SECONDS),
            )
        response.headers["Cache-Control"] = "no-store"
        return IssuedToken(token=raw_token)

    @application.get("/api/me", response_model=CurrentProfile)
    def read_current_profile(
        response: Response,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> CurrentProfile:
        profile = (
            resolve_eval_profile(path, credentials.credentials)
            if credentials is not None
            else None
        )
        if profile is None:
            raise HTTPException(
                status_code=401,
                detail="Missing, invalid, or expired bearer token",
                headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"},
            )
        response.headers["Cache-Control"] = "no-store"
        return profile

    return application


app = create_app()
