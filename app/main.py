"""One web service: REST commerce API, the MCP endpoint at /mcp, the Genie chat API and the web app."""
import asyncio
import json
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from typing import Literal
from urllib.parse import urlsplit

from fastapi import Cookie, Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.routing import Route

from . import auth, commerce, config, db, suggest
from .agent import core, llm
from .guardrails import GuardrailError
from .mcp_server import mcp

STATIC = config.ROOT / "app" / "static"
# host="0.0.0.0" turns off the localhost-only Host check; every request still needs a bearer token.
mcp_asgi = mcp.streamable_http_app(streamable_http_path="/mcp", json_response=True, stateless_http=True,
                                   host="0.0.0.0")


async def simulator() -> None:
    while True:
        try:
            await asyncio.to_thread(commerce.tick_all)
        except Exception as e:  # keep ticking if the database blips
            print(f"simulator: {e}")
        await asyncio.sleep(5)


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    async with mcp.session_manager.run():
        task = asyncio.create_task(simulator())
        try:
            yield
        finally:
            task.cancel()


app = FastAPI(title="Twiggy Genie", version="1.0.0", lifespan=lifespan)


class McpEndpoint:
    """Bearer-token check in front of the MCP transport."""

    async def __call__(self, scope, receive, send):
        headers = dict(scope["headers"])
        scheme, _, token = headers.get(b"authorization", b"").decode("latin-1").partition(" ")
        user_id = await asyncio.to_thread(auth.user_from_token, token.strip()) if scheme.lower() == "bearer" else None
        if user_id is None:
            response = JSONResponse({"error": "Missing or invalid bearer token"}, status_code=401,
                                    headers={"WWW-Authenticate": "Bearer"})
            await response(scope, receive, send)
            return
        reset = auth.current_user.set(user_id)
        try:
            await mcp_asgi(scope, receive, send)
        finally:
            auth.current_user.reset(reset)


app.router.routes.append(Route("/mcp", endpoint=McpEndpoint()))


# ---------------------------------------------------------------- helpers

@app.exception_handler(GuardrailError)
async def refused(_: Request, e: GuardrailError):
    status = {"NOT_FOUND": 404, "BAD_REQUEST": 400, "UNKNOWN_DIET": 400, "UNKNOWN_ALLERGEN": 400,
              "EMAIL_TAKEN": 409}.get(e.code, 422)
    return JSONResponse({"error": e.code, "message": e.message}, status_code=status)


_hits: dict[str, deque] = defaultdict(deque)


def limit(request: Request, bucket: str, per_minute: int) -> None:
    ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0]
    window = _hits[f"{bucket}:{ip}"]
    now = time.time()
    while window and window[0] < now - 60:
        window.popleft()
    if len(window) >= per_minute:
        raise HTTPException(429, "Too many requests, please wait a minute.")
    window.append(now)


def current(request: Request, authorization: str | None = Header(None), session: str | None = Cookie(None)) -> int:
    """The logged-in user, from a bearer header or the web session cookie."""
    bearer = authorization[7:] if authorization and authorization.lower().startswith("bearer ") else None
    if not bearer and request.method not in ("GET", "HEAD"):
        origin = request.headers.get("origin")  # block cross-site form posts that would ride on the cookie
        if origin and urlsplit(origin).netloc != request.headers.get("host"):
            raise HTTPException(403, "Cross-site request refused.")
    user_id = auth.user_from_token(bearer or session)
    if user_id is None:
        raise HTTPException(401, "Please log in.")
    return user_id


def start_session(request: Request, response: Response, user_id: int) -> None:
    secure = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    response.set_cookie("session", auth.issue_token(user_id, "web"), httponly=True, samesite="lax", secure=secure,
                        max_age=auth.TOKEN_DAYS["web"] * 86400)


# ---------------------------------------------------------------- auth and profile

class Profile(BaseModel):
    city: str
    diet: str = "nonveg"
    allergens: list[str] = []
    budget: int | None = None
    address: str = ""
    lat: float | None = None
    lng: float | None = None


class Signup(Profile):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=200)
    password: str = Field(min_length=8, max_length=128)
    name: str = "Guest"


class Login(BaseModel):
    email: str
    password: str = Field(max_length=128)


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/api/meta")
def meta():
    centres = auth.cities()
    return {"cities": sorted(centres), "centres": centres, "llm": llm.settings()[1] if llm.configured() else None}


@app.post("/api/eval/token")
def eval_token(profile: Profile, request: Request):
    """Contract used by the graders: a fresh user with this profile, token usable on /mcp."""
    limit(request, "eval", 120)
    user_id = auth.create_user(name="Eval user", **profile.model_dump())
    return {"token": auth.issue_token(user_id, "eval")}


@app.post("/api/signup")
def signup(body: Signup, request: Request, response: Response):
    limit(request, "signup", 10)
    start_session(request, response, auth.create_user(**body.model_dump()))
    return {"ok": True}


@app.post("/api/login")
def login(body: Login, request: Request, response: Response):
    limit(request, "login", 10)
    user_id = auth.login(body.email, body.password)
    if user_id is None:
        raise HTTPException(401, "Wrong email or password.")
    start_session(request, response, user_id)
    return {"ok": True}


@app.post("/api/logout")
def logout(response: Response, session: str | None = Cookie(None)):
    if session:
        auth.revoke_token(session)
    response.delete_cookie("session")
    return {"ok": True}


def _profile(user_id: int) -> dict:
    with db.Session() as s:
        u = s.get(db.User, user_id)
        return {k: getattr(u, k) for k in ("name", "email", "city", "address", "diet", "allergens", "budget",
                                           "lat", "lng")}


@app.get("/api/me")
def me(user_id: int = Depends(current)):
    return _profile(user_id)


@app.put("/api/me")
def update_me(body: Profile, user_id: int = Depends(current)):
    fields = auth.profile_fields(**body.model_dump())
    with db.Session.begin() as s:
        user = s.get(db.User, user_id)
        for key, value in fields.items():
            setattr(user, key, value)
    commerce.clear_cart(user_id)  # the old cart may not fit the new profile
    core.save_state(user_id, {})
    return _profile(user_id)


@app.post("/api/mcp-token")
def mcp_token(user_id: int = Depends(current)):
    return {"token": auth.issue_token(user_id, "mcp")}


# ---------------------------------------------------------------- commerce API

@app.get("/api/restaurants")
def restaurants(user_id: int = Depends(current), query: str | None = None, cuisine: str | None = None,
                veg_only: bool = False, max_price: int | None = None, min_rating: float | None = None,
                max_eta_minutes: int | None = None, sort_by: Literal["rating", "eta", "price"] = "rating",
                limit: int = 20):
    return commerce.search(user_id, query=query, cuisine=cuisine, veg_only=veg_only, max_price=max_price,
                           min_rating=min_rating, max_eta_minutes=max_eta_minutes, sort_by=sort_by, limit=limit)


@app.get("/api/browse")
def browse(user_id: int = Depends(current)):
    return commerce.browse(user_id)


@app.get("/api/restaurants/{restaurant_id}/menu")
def menu(restaurant_id: str, user_id: int = Depends(current), max_price: int | None = None):
    return commerce.menu(user_id, restaurant_id, max_price=max_price)


class CartChange(BaseModel):
    dish_id: str
    quantity: int = Field(1, ge=0, le=20)
    mode: Literal["add", "set"] = "add"
    replace_cart: bool = False


@app.get("/api/cart")
def cart(user_id: int = Depends(current)):
    return commerce.view_cart(user_id)


@app.post("/api/cart")
def change_cart(body: CartChange, user_id: int = Depends(current)):
    return commerce.add_to_cart(user_id, **body.model_dump())


class Preview(BaseModel):
    max_total: int | None = Field(None, gt=0)
    acknowledge_over_budget: bool = False


class Place(BaseModel):
    confirmation_id: str


@app.post("/api/orders/preview")
def preview(body: Preview, user_id: int = Depends(current)):
    return commerce.preview_order(user_id, **body.model_dump())


@app.post("/api/orders")
def place(body: Place, user_id: int = Depends(current)):
    return commerce.place_order(user_id, body.confirmation_id)


@app.get("/api/orders")
def orders(user_id: int = Depends(current)):
    return commerce.list_orders(user_id)


@app.get("/api/orders/{order_id}")
def order(order_id: str, user_id: int = Depends(current)):
    return commerce.track_order(user_id, order_id)


@app.post("/api/orders/{order_id}/cancel")
def cancel(order_id: str, user_id: int = Depends(current)):
    return commerce.cancel_order(user_id, order_id)


def sse(event: dict) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


@app.get("/api/orders/{order_id}/stream")
def order_stream(order_id: str, user_id: int = Depends(current)):
    commerce.track_order(user_id, order_id)  # 404 before the stream starts if it is not yours

    async def events():
        last = None
        while True:
            o = await asyncio.to_thread(commerce.track_order, user_id, order_id)
            if o.status != last:
                last = o.status
                yield sse({"type": "status", "order_id": o.order_id, "status": o.status})
            if o.status in ("DELIVERED", "CANCELLED"):
                return
            await asyncio.sleep(2)

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ---------------------------------------------------------------- Genie chat

class Chat(BaseModel):
    message: str = Field(min_length=1, max_length=500)


_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


@app.post("/api/chat")
async def chat(body: Chat, request: Request, user_id: int = Depends(current)):
    limit(request, "chat", 40)

    async def events():
        queue: asyncio.Queue = asyncio.Queue()

        async def work():
            auth.current_user.set(user_id)
            try:
                async with _locks[user_id]:  # one message at a time per user
                    await core.run_turn(user_id, body.message, queue.put)
            except Exception as e:
                print(f"chat failed: {type(e).__name__}: {e}")
                await queue.put({"type": "token", "text": "Something went wrong. Nothing was ordered."})
            finally:
                await queue.put(None)

        task = asyncio.create_task(work())
        while (event := await queue.get()) is not None:
            yield sse(event)
        await task

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/chat/reset")
def reset(user_id: int = Depends(current)):
    core.save_state(user_id, {})
    commerce.clear_cart(user_id)
    return {"ok": True}


@app.get("/api/suggestions")
async def suggestions(user_id: int = Depends(current)):
    return await suggest.suggestions(user_id)


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


app.mount("/static", StaticFiles(directory=STATIC), name="static")
