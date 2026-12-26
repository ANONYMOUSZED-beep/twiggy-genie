import asyncio
import hmac
import json
import secrets
import sqlite3
from collections import defaultdict, deque
from hashlib import scrypt
from pathlib import Path
from time import time
from uuid import uuid4

from fastapi import Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field

from app import catalogue, genie, group, orders, storage
from app.main import (
    TOKEN_TTL_SECONDS,
    EvalProfile,
    Label,
    database,
    local_identity,
    token_digest,
)


class Credentials(BaseModel):
    email: str = Field(pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$", max_length=254)
    password: str = Field(min_length=10, max_length=256)


class Profile(EvalProfile):
    address: Label
    delivery_location: catalogue.DeliveryPoint | None = None


class Signup(Credentials, Profile):
    pass


class Message(BaseModel):
    text: str = Field(min_length=1, max_length=500)
    conversation: str = Field(default="default", max_length=64)


def derive(password, salt):
    return scrypt(password.encode(), salt=salt, n=32768, r=8, p=1, maxmem=64 * 1024 * 1024)


def issue(db, uid):
    raw = secrets.token_urlsafe(32)
    db.execute(
        "INSERT INTO eval_tokens VALUES (?,?,?) ON CONFLICT(user_id) DO UPDATE SET digest=excluded.digest,expires_at=excluded.expires_at",
        (token_digest(raw), uid, int(time()) + TOKEN_TTL_SECONDS),
    )
    return {"token": raw}


def location(data):
    return data.delivery_location.model_dump_json() if data.delivery_location else None


class Invite(BaseModel):
    code: str = Field(max_length=64)


def register(app, path, cat_path, mcp, current):
    static = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=static))
    sessions = {}
    attempts = defaultdict(deque)

    @app.middleware("http")
    async def limit(request: Request, call_next):
        route = request.url.path
        if route in ["/api/login", "/api/signup", "/api/eval/token", "/api/chat"]:
            key = (route, request.client.host if request.client else "test")
            hits = attempts[key]
            while hits and hits[0] < time() - 60:
                hits.popleft()
            if len(hits) >= (20 if route in ["/api/login", "/api/signup"] else 180):
                return Response(
                    '{"detail":"Please try again in a minute."}', 429, media_type="application/json"
                )
            hits.append(time())
        response = await call_next(request)
        if route.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/")
    def index():
        return FileResponse(static / "index.html")

    @app.post("/api/signup")
    def signup(data: Signup):
        uid = str(uuid4())
        salt = secrets.token_bytes(16)
        digest = derive(data.password, salt)
        try:
            with database(path) as db:
                db.execute(
                    "INSERT INTO eval_users VALUES (?,?,?,?,?)",
                    (uid, data.diet, json.dumps(data.allergens), data.city, data.budget),
                )
                db.execute(
                    "INSERT INTO accounts VALUES (?,?,?,?,?,?)",
                    (uid, data.email.casefold(), salt, digest, data.address, location(data)),
                )
                return issue(db, uid)
        except sqlite3.IntegrityError:
            raise HTTPException(409, "This email is already registered.")

    @app.post("/api/login")
    def login(data: Credentials):
        with database(path) as db:
            row = db.execute("SELECT * FROM accounts WHERE email=?", (data.email.casefold(),)).fetchone()
            digest = derive(data.password, row["salt"] if row else bytes(16))
            if not row or not hmac.compare_digest(row["password_hash"], digest):
                raise HTTPException(401, "Check your email and password.")
            return issue(db, row["user_id"])

    @app.post("/api/logout")
    def logout(request: Request, user=Depends(current)):
        with database(path) as db:
            db.execute(
                "DELETE FROM eval_tokens WHERE user_id=? AND digest=?",
                (user.user_id, token_digest(request.headers["authorization"].split()[-1])),
            )
        return {"status": "ok"}

    @app.put("/api/me")
    def update(data: Profile, user=Depends(current)):
        uid = user.user_id
        with database(path) as db:
            db.execute(
                "UPDATE eval_users SET diet=?,allergens_json=?,city=?,budget=? WHERE user_id=?",
                (data.diet, json.dumps(data.allergens), data.city, data.budget, uid),
            )
            db.execute(
                """INSERT INTO accounts(user_id,address,location) VALUES (?,?,?)
              ON CONFLICT(user_id) DO UPDATE SET address=excluded.address,location=excluded.location""",
                (uid, data.address, location(data)),
            )
            orders.clear(db, uid)
        return {"status": "ok"}

    async def invoke(user, name, args):
        token = local_identity.set(user)
        try:
            _, result = await mcp.call_tool(name, args)
            return result
        except ToolError:
            raise HTTPException(422, "Unknown tool or invalid arguments.")
        finally:
            local_identity.reset(token)

    @app.post("/api/tools/{name}")
    async def tool(name: str, args: dict, user=Depends(current)):
        return await invoke(user, name, args)

    @app.post("/api/invite")
    def invite(user=Depends(current)):
        return group.invite(path, user.user_id)

    @app.post("/api/contribute")
    def contribute(invite: Invite, user=Depends(current)):
        return group.contribute(path, cat_path, user.user_id, invite.code)

    @app.get("/api/latest")
    def latest(user=Depends(current)):
        return orders.read(path, user.user_id)

    @app.get("/api/events/{oid}")
    async def events(oid: str, user=Depends(current)):
        async def stream():
            last = None
            while True:
                result = await invoke(user, "track_order", {"order_id": oid})
                order = result["order"]
                if not order:
                    break
                if order["state"] != last:
                    last = order["state"]
                    yield "data: " + json.dumps(order) + "\n\n"
                if last in ("DELIVERED", "CANCELLED"):
                    break
                await asyncio.sleep(3)

        return StreamingResponse(
            stream(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"}
        )

    def restore(key, session):
        with database(path, write=False) as db:
            row = db.execute("SELECT data FROM dialogue WHERE user_id=? AND conversation=?", key).fetchone()
        state = json.loads(row["data"]) if row else {}
        session.pending = state.get("pending")
        session.extra = state.get("extra", False)
        session.constraints = state.get("constraints", {})

    def remember(key, session):
        state = json.dumps(
            dict(pending=session.pending, extra=session.extra, constraints=session.constraints),
            default=list,
        )
        with database(path) as db:
            db.execute(
                "INSERT INTO dialogue VALUES(?,?,?) ON CONFLICT(user_id,conversation) DO UPDATE SET data=excluded.data",
                (*key, state),
            )

    @app.post("/api/chat")
    async def chat(message: Message, user=Depends(current)):
        key = (user.user_id, message.conversation)
        if len(sessions) >= 2048 and key not in sessions:
            sessions.pop(next(iter(sessions)))
        session = sessions.setdefault(key, genie.Session())

        async def stream():
            queue = asyncio.Queue()

            async def call(name, **args):
                result = await invoke(user, name, args)
                await queue.put({"tool": name, "status": result["status"]})
                return result

            async def run():
                async with session.lock:
                    if storage.hosted():
                        await asyncio.to_thread(restore, key, session)
                    last = await asyncio.to_thread(orders.read, path, user.user_id)
                    reply = await session.respond(message.text, user, call, last.order)
                    if storage.hosted():
                        await asyncio.to_thread(remember, key, session)
                    for word in reply.split(" "):
                        await queue.put({"delta": word + " "})
                        await asyncio.sleep(0.012)
                    await queue.put({"done": True, "pending": bool(session.pending)})

            async def produce():
                try:
                    await run()
                except Exception:
                    session.pending = None
                    await queue.put(
                        {"error": "I couldn’t complete that turn. Check your cart and try again."}
                    )
                    raise
                finally:
                    await queue.put(None)

            task = asyncio.create_task(produce())
            try:
                while (event := await queue.get()) is not None:
                    yield json.dumps(event) + "\n"
                await task
            finally:
                if not task.done():
                    task.cancel()

        return StreamingResponse(
            stream(), media_type="application/x-ndjson", headers={"X-Accel-Buffering": "no"}
        )
