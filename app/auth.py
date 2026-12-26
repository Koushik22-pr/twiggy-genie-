"""Passwords, bearer tokens and user creation. The logged-in user for a request lives in `current_user`."""
import contextvars
import hashlib
import hmac
import re
import secrets
import time

from sqlalchemy import delete, func, select

from . import guardrails
from .db import Cart, Restaurant, Session, Token, User
from .guardrails import GuardrailError

current_user: contextvars.ContextVar[int] = contextvars.ContextVar("current_user")

TOKEN_DAYS = {"web": 14, "mcp": 90, "eval": 7}
CITY_ALIASES = {"bangalore": "Bengaluru", "bombay": "Mumbai", "new delhi": "Delhi", "madras": "Chennai",
                "hyd": "Hyderabad", "poona": "Pune"}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str | None) -> bool:
    try:
        _, salt, digest = (stored or "").split("$")
        check = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1)
    except ValueError:
        return False
    return hmac.compare_digest(check.hex(), digest)


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue_token(user_id: int, kind: str) -> str:
    token = f"twg_{kind}_{secrets.token_urlsafe(32)}"
    with Session.begin() as s:
        s.execute(delete(Token).where(Token.expires_at < time.time()))
        s.add(Token(token_hash=_sha(token), user_id=user_id, kind=kind,
                    expires_at=time.time() + TOKEN_DAYS[kind] * 86400))
    return token


def user_from_token(token: str | None) -> int | None:
    if not token:
        return None
    with Session() as s:
        row = s.get(Token, _sha(token))
        return row.user_id if row and row.expires_at > time.time() else None


def revoke_token(token: str) -> None:
    with Session.begin() as s:
        s.execute(delete(Token).where(Token.token_hash == _sha(token)))


def cities() -> dict[str, tuple[float, float]]:
    """City name -> centre point, used when the user gives no exact location."""
    with Session() as s:
        rows = s.execute(select(Restaurant.city, func.avg(Restaurant.lat), func.avg(Restaurant.lng))
                         .group_by(Restaurant.city))
        return {c: (float(a), float(b)) for c, a, b in rows}


def profile_fields(city: str, diet: str, allergens, budget, address: str = "", lat=None, lng=None) -> dict:
    """Validate and normalise profile input."""
    known = cities()
    wanted = (city or "").strip().lower()
    name = CITY_ALIASES.get(wanted) or next((c for c in known if c.lower() == wanted), None)
    if not name:
        raise GuardrailError("BAD_REQUEST", f"We serve only: {', '.join(sorted(known))}.")
    if budget is not None and budget <= 0:
        raise GuardrailError("BAD_REQUEST", "Budget must be a positive number.")
    aliases = {**{c.lower(): c for c in known}, **CITY_ALIASES}
    named = {city_ for word, city_ in aliases.items() if re.search(rf"\b{word}\b", address or "", re.I)}
    if named and name not in named:
        raise GuardrailError("BAD_REQUEST", f"Your address mentions {', '.join(sorted(named))} but the city is "
                                            f"{name}. Make them match.")
    centre = known[name]
    # A point far from the city (e.g. the browser is somewhere else) is ignored.
    if lat is None or lng is None or abs(lat - centre[0]) > 0.5 or abs(lng - centre[1]) > 0.5:
        lat, lng = centre
    return dict(city=name, diet=guardrails.normalize_diet(diet) or "nonveg",
                allergens=guardrails.normalize_allergens(allergens), budget=budget,
                address=(address or f"Central {name}").strip()[:300], lat=lat, lng=lng)


def create_user(email: str | None = None, password: str | None = None, name: str = "Guest", **profile) -> int:
    fields = profile_fields(**profile)
    with Session.begin() as s:
        if email:
            email = email.strip().lower()
            if s.scalar(select(User).where(User.email == email)):
                raise GuardrailError("EMAIL_TAKEN", "That email is already registered.")
        user = User(email=email, password_hash=hash_password(password) if password else None,
                    name=name.strip()[:100] or "Guest", **fields)
        s.add(user)
        s.flush()
        s.add(Cart(user_id=user.id, constraints={}, version=0))
        return user.id


def login(email: str, password: str) -> int | None:
    with Session() as s:
        user = s.scalar(select(User).where(User.email == email.strip().lower()))
    # Hash even for unknown emails so timing does not reveal which emails exist.
    if user is None:
        hash_password(password)
        return None
    return user.id if verify_password(password, user.password_hash) else None
