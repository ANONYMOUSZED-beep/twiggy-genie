"""Twiggy authentication, FastMCP tools and ASGI application."""

import json
import os
import secrets
from contextlib import asynccontextmanager
from contextvars import ContextVar
from functools import partial
from hashlib import sha256
from pathlib import Path
from time import time
from typing import Annotated, Literal
from uuid import uuid4

from anyio import to_thread
from fastapi import Depends, FastAPI, HTTPException, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import (
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
)

from app import cart, catalogue, orders, storage
from app.storage import transaction as database

local_identity = ContextVar("identity", default=None)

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
    address: str = ""
    delivery_location: catalogue.DeliveryPoint | None = None


class IssuedToken(BaseModel):
    token: str


def token_digest(token: str) -> bytes:
    # This hashes a random 256-bit bearer credential, not a human password.
    return sha256(token.encode("utf-8")).digest()


def resolve_eval_profile(path: Path, token: str) -> CurrentProfile | None:
    with database(path, write=False) as connection:
        row = connection.execute(
            """
            SELECT u.user_id, u.diet, u.allergens_json, u.city, u.budget, COALESCE(a.address,'') address,a.location
            FROM eval_tokens t JOIN eval_users u ON u.user_id = t.user_id
            LEFT JOIN accounts a ON a.user_id=u.user_id
            WHERE t.digest = ? AND t.expires_at > ?
            """,
            (token_digest(token), int(time())),
        ).fetchone()
    if row is None:
        return None
    values = dict(row)
    values["delivery_location"] = json.loads(values.pop("location") or "null")
    values["allergens"] = json.loads(values.pop("allergens_json"))
    return CurrentProfile.model_validate(values)


EVALUATOR_READ_SCOPE = "eval:read"


class EvalTokenVerifier(TokenVerifier):
    """The SDK checks the bearer header; our existing resolver binds it to a user."""

    def __init__(self, path: Path):
        self.path = path

    async def verify_token(self, token: str) -> AccessToken | None:
        profile = await to_thread.run_sync(resolve_eval_profile, self.path, token)
        if profile is None:
            return None
        return AccessToken(
            token=token,
            client_id="twiggy-evaluator",
            subject=profile.user_id,
            scopes=[EVALUATOR_READ_SCOPE],
            claims=profile.model_dump(mode="json"),
        )


def build_mcp(path: Path, catalogue_path: Path) -> FastMCP:
    mcp = FastMCP(
        "Twiggy Genie",
        instructions="Simulated food delivery. Show the preview and obtain explicit consent before placement.",
        host="127.0.0.1",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[
                "127.0.0.1:*",
                "localhost:*",
                "[::1]:*",
                *os.getenv("TWIGGY_HOSTS", "").split(","),
            ],
            allowed_origins=[
                "http://localhost:*",
                "http://127.0.0.1:*",
                *["https://" + h for h in os.getenv("TWIGGY_HOSTS", "").split(",") if h],
            ],
        ),
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        token_verifier=EvalTokenVerifier(path),
        # Judge-issued bearer only. Do not advertise a discovery endpoint for an OAuth server we don't have.
        auth=AuthSettings(
            issuer_url=AnyHttpUrl("http://127.0.0.1:8000"),
            resource_server_url=None,
            required_scopes=[EVALUATOR_READ_SCOPE],
        ),
    )

    @mcp.tool()
    def get_eval_profile() -> CurrentProfile:
        """Return the evaluator profile bound to your bearer. Takes no user ID."""
        if local_identity.get() is not None:
            return local_identity.get()
        access = get_access_token()
        if access is None or access.claims is None:
            raise PermissionError("Evaluator bearer required")
        return CurrentProfile.model_validate(access.claims)

    @mcp.tool()
    async def search_restaurants(
        city: str | None = None,
        cuisine: str | None = None,
        veg: bool | None = None,
        max_price: catalogue.PriceCap = None,
        min_rating: catalogue.RatingFloor = None,
        min_spice_level: catalogue.SpiceFloor = None,
        max_eta_minutes: catalogue.ETACap = None,
        delivery_location: catalogue.DeliveryPoint | None = None,
        limit: catalogue.SearchLimit = 20,
    ) -> catalogue.SearchResult:
        """Find open restaurants in your city with at least one eligible dish."""
        profile = catalogue.SafetyProfile.model_validate(get_eval_profile().model_dump())
        filters = catalogue.DishFilters(
            veg=veg,
            max_price=max_price,
            min_spice_level=min_spice_level,
            max_eta_minutes=max_eta_minutes,
            delivery_location=delivery_location or get_eval_profile().delivery_location,
        )
        return await to_thread.run_sync(
            partial(
                catalogue.search,
                catalogue_path,
                profile,
                filters,
                city=city,
                cuisine=cuisine,
                min_rating=min_rating,
                limit=limit,
            )
        )

    @mcp.tool()
    async def get_menu(
        restaurant_id: Annotated[str, Field(min_length=1, max_length=32)],
        veg: bool | None = None,
        max_price: catalogue.PriceCap = None,
        min_spice_level: catalogue.SpiceFloor = None,
        max_eta_minutes: catalogue.ETACap = None,
        delivery_location: catalogue.DeliveryPoint | None = None,
    ) -> catalogue.MenuResult:
        """Read safe menu candidates by restaurant ID, within your profile's city and budget."""
        profile = catalogue.SafetyProfile.model_validate(get_eval_profile().model_dump())
        filters = catalogue.DishFilters(
            veg=veg,
            max_price=max_price,
            min_spice_level=min_spice_level,
            max_eta_minutes=max_eta_minutes,
            delivery_location=delivery_location or get_eval_profile().delivery_location,
        )
        return await to_thread.run_sync(catalogue.menu, catalogue_path, profile, restaurant_id, filters)

    @mcp.tool()
    async def add_to_cart(
        dish_id: Annotated[str, Field(min_length=1, max_length=32)],
        quantity: cart.Quantity = 1,
        mode: cart.EditMode = "increment",
        restaurant_id: Annotated[str | None, Field(min_length=1, max_length=32)] = None,
    ) -> cart.CartResult:
        """Add an exact menu item; use mode=set to set quantity, or 0 to remove it."""
        identity = get_eval_profile()
        profile = catalogue.SafetyProfile.model_validate(identity.model_dump())
        return await to_thread.run_sync(
            cart.edit,
            path,
            catalogue_path,
            identity.user_id,
            profile,
            dish_id,
            quantity,
            mode,
            restaurant_id,
        )

    @mcp.tool()
    async def view_cart() -> cart.CartResult:
        """Read the active cart for the authenticated evaluator."""
        identity = get_eval_profile()
        profile = catalogue.SafetyProfile.model_validate(identity.model_dump())
        return await to_thread.run_sync(cart.view, path, catalogue_path, identity.user_id, profile)

    @mcp.tool()
    async def preview_order() -> cart.PreviewResult:
        """Preview the cart and return a short-lived confirmation ID. Does not order or charge."""
        identity = get_eval_profile()
        profile = catalogue.SafetyProfile.model_validate(identity.model_dump())
        return await to_thread.run_sync(cart.preview, path, catalogue_path, identity.user_id, profile)

    @mcp.tool()
    async def place_order(
        confirmation_id: str, confirmed: StrictBool = False, extra_confirmed: StrictBool = False
    ) -> orders.Result:
        """After explicit approval send confirmed=true. If extra_confirmation_required, ask again before retrying with extra_confirmed=true."""
        return await to_thread.run_sync(
            orders.place,
            path,
            catalogue_path,
            get_eval_profile(),
            confirmation_id,
            confirmed,
            extra_confirmed,
        )

    @mcp.tool()
    async def track_order(order_id: str) -> orders.Result:
        """Track your simulated order."""
        return await to_thread.run_sync(orders.read, path, get_eval_profile().user_id, order_id)

    @mcp.tool()
    async def cancel_order(order_id: str) -> orders.Result:
        """Cancel your order before preparation starts."""
        return await to_thread.run_sync(orders.read, path, get_eval_profile().user_id, order_id, True)

    @mcp.tool()
    async def swap_item(dish_id: str, replacement_id: str, revision: int) -> cart.CartResult:
        """Replace a line atomically using the latest view_cart revision."""
        return await to_thread.run_sync(
            cart.swap, path, catalogue_path, get_eval_profile().user_id, dish_id, replacement_id, revision
        )

    return mcp


def create_app(
    db_path: str | Path | None = None,
    *,
    catalogue_path: str | Path | None = None,
) -> FastAPI:
    path = Path(db_path if db_path is not None else os.getenv("TWIGGY_DB_PATH", ".twiggy/eval.sqlite3"))

    cat_path = Path(catalogue_path) if catalogue_path is not None else catalogue.catalogue_db_path()
    if os.getenv("VERCEL"):
        cat_path = Path("/tmp/catalogue-v1.sqlite3")
        os.environ["TWIGGY_HOSTS"] = ",".join(
            filter(
                None,
                [
                    os.getenv("TWIGGY_HOSTS"),
                    os.getenv("VERCEL_URL"),
                    os.getenv("VERCEL_PROJECT_PRODUCTION_URL"),
                    "twiggy-genie-ecru-five.vercel.app",
                ],
            )
        )
    mcp = build_mcp(path, cat_path)
    mcp_http_app = mcp.streamable_http_app()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if os.getenv("VERCEL"):
            from app.bootstrap import ensure_catalogue

            await to_thread.run_sync(ensure_catalogue, cat_path)
        if not storage.hosted():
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
            cart.initialize_schema(connection)
            orders.initialize(connection)
        async with mcp.session_manager.run():
            yield

    application = FastAPI(title="Twiggy Genie", lifespan=lifespan)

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
        profile = resolve_eval_profile(path, credentials.credentials) if credentials is not None else None
        if profile is None:
            raise HTTPException(
                status_code=401,
                detail="Missing, invalid, or expired bearer token",
                headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"},
            )
        response.headers["Cache-Control"] = "no-store"
        return profile

    from app.web import register

    register(application, path, cat_path, mcp, read_current_profile)
    # Mount after the existing API routes so the MCP app does not shadow them.
    application.mount("/", mcp_http_app)
    return application


app = create_app()
