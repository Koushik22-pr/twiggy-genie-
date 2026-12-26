"""Settings. Everything comes from environment variables so the same code runs locally and deployed."""
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
IST = ZoneInfo("Asia/Kolkata")


def _load_dotenv() -> None:
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip('"'))


_load_dotenv()


def database_url() -> str:
    url = os.getenv("DATABASE_URL") or f"sqlite:///{ROOT / 'twiggy.db'}"
    # Neon/Supabase give postgres:// URLs; SQLAlchemy needs the driver named.
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def flag(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


CONFIRMATION_TTL_SECONDS = int(os.getenv("CONFIRMATION_TTL_SECONDS", "600"))
LARGE_ORDER_THRESHOLD = 2000          # rupees; above this the user is asked twice
SIM_STAGE_SECONDS = int(os.getenv("SIM_STAGE_SECONDS", "30"))
SPEED_KMPH = float(os.getenv("DELIVERY_SPEED_KMPH", "25"))
MAX_QTY_PER_DISH = 20
MAX_ITEMS_PER_CART = 40


def enforce_open_hours() -> bool:
    return flag("ENFORCE_OPEN_HOURS", True)


def now_ist() -> datetime:
    """Current time in India. TWIGGY_NOW (ISO format) pins the clock for tests and evals."""
    fixed = os.getenv("TWIGGY_NOW")
    if fixed:
        return datetime.fromisoformat(fixed).replace(tzinfo=IST)
    return datetime.now(IST)
