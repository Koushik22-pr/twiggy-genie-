import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
# A throwaway database and a fixed lunchtime clock; must be set before the app is imported.
os.environ["DATABASE_URL"] = f"sqlite:///{Path(tempfile.mkdtemp()) / 'test.db'}"
os.environ["TWIGGY_NOW"] = "2026-12-25T13:00:00"
os.environ["ENFORCE_OPEN_HOURS"] = "true"
os.environ["LLM_API_KEY"] = ""

import pytest  # noqa: E402

from app import auth, db  # noqa: E402

db.init_db()


@pytest.fixture
def user():
    def make(city="Bengaluru", diet="nonveg", allergens=(), budget=None):
        return auth.create_user(city=city, diet=diet, allergens=list(allergens), budget=budget)
    return make
