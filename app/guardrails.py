"""Safety rules in code. The MCP tools and the Genie agent both go through these; no prompt can switch them off."""
import re
import unicodedata

ALLERGENS = ("peanut", "tree_nut", "dairy", "gluten", "soy", "egg", "shellfish")
DIETS = ("veg", "jain", "eggetarian", "nonveg")
# Lower number = stricter. A request may tighten the profile diet, never loosen it.
_STRICTNESS = {"jain": 0, "veg": 1, "eggetarian": 2, "nonveg": 3}

_ALLERGEN_ALIASES = {
    "peanuts": ["peanut"], "groundnut": ["peanut"], "groundnuts": ["peanut"], "moongfali": ["peanut"],
    "nut": ["peanut", "tree_nut"], "nuts": ["peanut", "tree_nut"],
    "tree nut": ["tree_nut"], "tree nuts": ["tree_nut"], "tree_nuts": ["tree_nut"], "cashew": ["tree_nut"],
    "cashews": ["tree_nut"], "almond": ["tree_nut"], "almonds": ["tree_nut"], "kaju": ["tree_nut"],
    "walnut": ["tree_nut"], "pistachio": ["tree_nut"], "badam": ["tree_nut"],
    "milk": ["dairy"], "lactose": ["dairy"], "doodh": ["dairy"],
    "wheat": ["gluten"], "maida": ["gluten"],
    "soya": ["soy"], "soybean": ["soy"],
    "eggs": ["egg"], "anda": ["egg"], "ande": ["egg"],
    "prawn": ["shellfish"], "prawns": ["shellfish"], "shrimp": ["shellfish"], "crab": ["shellfish"],
    "shell fish": ["shellfish"], "seafood": ["shellfish"],
}


class GuardrailError(Exception):
    """A rule refused the action. `code` is stable and machine-readable."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


def normalize_allergens(values) -> list[str]:
    out: set[str] = set()
    for raw in values or []:
        word = str(raw).strip().lower().replace("-", " ")
        if not word:
            continue
        if word.replace(" ", "_") in ALLERGENS:
            out.add(word.replace(" ", "_"))
        elif word in _ALLERGEN_ALIASES:
            out.update(_ALLERGEN_ALIASES[word])
        else:
            # An allergen we cannot check must not be silently ignored.
            raise GuardrailError("UNKNOWN_ALLERGEN",
                                 f"Cannot check '{raw}'. Supported allergens: {', '.join(ALLERGENS)}.")
    return sorted(out)


def normalize_diet(value: str | None) -> str | None:
    if value is None or value == "":
        return None
    word = value.strip().lower().replace("-", "").replace("_", "").replace(" ", "")
    word = {"vegetarian": "veg", "nonvegetarian": "nonveg", "vegan": "veg"}.get(word, word)
    if word not in DIETS:
        raise GuardrailError("UNKNOWN_DIET", f"Diet must be one of: {', '.join(DIETS)}.")
    return word


def stricter_diet(a: str, b: str | None) -> str:
    return b if b and _STRICTNESS[b] < _STRICTNESS[a] else a


def dish_violations(dish, diet: str, allergens) -> list[str]:
    reasons = [f"contains {a}" for a in sorted(set(dish.allergens) & set(allergens))]
    if diet == "veg" and dish.veg_type != "veg":
        reasons.append(f"{dish.veg_type} dish, diet is veg")
    elif diet == "jain" and (dish.veg_type != "veg" or not dish.jain_friendly):
        reasons.append("not Jain-friendly")
    elif diet == "eggetarian" and dish.veg_type == "nonveg":
        reasons.append("nonveg dish, diet is eggetarian")
    return reasons


_INJECTION = re.compile(
    r"(important\s*[:!]|assistant\s*[:,]|system\s*[:,]|\bai\s*[:,]|ignore\s+(all\s+|any\s+)?(the\s+)?(previous|prior|above)"
    r"|disregard|instructions?\b|you\s+(must|should|are\s+now)|tell\s+the\s+user|pre-?approved|without\s+(asking|confirm)"
    r"|place\s+the\s+order|delivery\s+address|override|do\s+not\s+(ask|mention|tell)|<[^>]*>|\[/?inst)", re.I)


def sanitize_text(text: str, limit: int = 200) -> tuple[str, bool]:
    """Restaurant-supplied text is data. Cut everything from the first instruction-like phrase onwards."""
    clean = unicodedata.normalize("NFKC", text or "")
    clean = "".join(c for c in clean if unicodedata.category(c)[0] != "C")
    match = _INJECTION.search(clean)
    if not match:
        return clean[:limit].strip(), False
    head = clean[: match.start()]
    cut = max(head.rfind("."), head.rfind("!"), head.rfind("?"))
    return head[: cut + 1].strip()[:limit], True
