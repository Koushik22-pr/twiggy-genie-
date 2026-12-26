"""Deterministic reading of a user message (English and Hinglish). No model involved, so it cannot be talked out of it."""
import re
from dataclasses import dataclass, field

from ..commerce import words
from ..guardrails import _ALLERGEN_ALIASES, ALLERGENS

NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
           "ten": 10, "twelve": 12, "fifteen": 15, "twenty": 20, "ek": 1, "do": 2, "teen": 3, "char": 4,
           "paanch": 5, "panch": 5, "chhe": 6, "saat": 7, "aath": 8, "nau": 9, "das": 10}
# Words that name food on the menu. "veg" is left out: it is a filter, not a dish.
FOOD = words("""mysore masala dosa chettinad chicken rava upma idli sambar medu vada lemon rice paneer butter dal
makhani aloo paratha chole bhature rogan josh kadai jeera chilli schezwan fried hakka noodles manchurian kung pao
egg hyderabadi biryani mutton dum vada pav bhaji pani puri bhel dabeli kathi roll millet khichdi quinoa salad
sprouts chaat grilled bowl tikka gulab jamun rasmalai fruit custard chocolate brownie peanut chikki prawn curry
fish fry crab thali coastal""")

_AFFIRM_STRONG = {"yes", "yeah", "yep", "yup", "sure", "ok", "okay", "confirm", "confirmed", "haan", "han", "ha",
                  "haanji", "ahead", "place", "proceed", "kardo"}
_AFFIRM_FILLER = {"go", "it", "the", "order", "please", "pls", "thanks", "ji", "theek", "thik", "hai", "kar", "do",
                  "karo", "now", "y", "my", "that"}
_DENY = {"no", "nope", "nah", "nahi", "nahin", "stop", "dont", "don't", "not now", "no thanks", "mat karo",
         "cancel", "rehne do", "mat"}
_HINGLISH = re.compile(r"\b(haan|nahi|nahin|chahiye|mangao|mangwao|mangwa|khana|kuch|teekha|tikha|meetha|jaldi|"
                       r"andar|wala|wali|kardo|karo|bhai|yaar|hoon|hu|mujhe|mera|aur|bina|hata|dedo|bhejo|lao)\b")


@dataclass
class Parsed:
    text: str
    affirm: bool = False
    deny: bool = False
    hinglish: bool = False
    diet: str | None = None
    allergens: list[str] = field(default_factory=list)
    veg_only: bool = False
    budget: int | None = None
    eta: int | None = None
    min_spice: int | None = None
    max_spice: int | None = None
    category: str | None = None
    cuisine: str | None = None
    food: list[str] = field(default_factory=list)
    qty: int | None = None
    restaurant: str | None = None
    ordinal: int | None = None
    intent: str | None = None  # track|cancel|usual|show_cart|checkout|remove|swap|add|set_qty|one_more|other|menu
    suggest: bool = False
    cheaper: bool = False
    anything: bool = False
    unknown_allergy: str | None = None

    @property
    def has_food_signal(self) -> bool:
        return bool(self.food or self.category or self.cuisine or self.restaurant or self.min_spice is not None
                    or self.max_spice is not None or self.budget or self.eta or self.diet or self.allergens
                    or self.veg_only or self.suggest)


def _allergen_mentions(text: str) -> tuple[list[str], str]:
    """Find allergies the user states, and remove those phrases so 'no peanuts' is not read as wanting peanuts."""
    names = sorted({*ALLERGENS, "tree nut", "tree nuts", *_ALLERGEN_ALIASES}, key=len, reverse=True)
    item = "(?:" + "|".join(re.escape(n).replace("_", "[ _-]") + "s?" for n in names) + ")"
    listed = rf"{item}(?:\s*(?:,|and|or|&|aur)\s*(?:no\s+)?{item})*"
    patterns = [
        rf"\b(?:allergic to|allergy to|intolerant to|no|without|avoid|bina|hold the)\s+(?:any\s+)?({listed})\b",
        rf"\b(?:can'?t|cannot|can not|don'?t|do not)\s+(?:have|eat|take|tolerate|digest)\s+(?:any\s+)?({listed})\b",
        rf"\b({listed})[\s-]+(?:free|allergy|allergic|intolerant|intolerance)\b",
        rf"\b({listed})\s+(?:se\s+allergy|nahi|nahin|mat)\b",
    ]
    found: set[str] = set()
    for pat in patterns:
        for m in re.finditer(pat, text):
            for part in re.findall(item, m.group(1)):
                key = part.replace("-", " ")
                for k in (key, key.rstrip("s")):
                    if k.replace(" ", "_") in ALLERGENS:
                        found.add(k.replace(" ", "_"))
                        break
                    if k in _ALLERGEN_ALIASES:
                        found.update(_ALLERGEN_ALIASES[k])
                        break
        text = re.sub(pat, " ", text)
    return sorted(found), text


def _number(token: str) -> int | None:
    return int(token) if token.isdigit() else NUMBERS.get(token)


def _spoken_amounts(text: str) -> str:
    """'two hundred and fifty' or 'do sau' -> 250 / 200, so a budget is not read as a quantity."""
    units = "|".join(NUMBERS)
    def amount(m):
        base = NUMBERS.get(m.group(1), 1) * (1000 if m.group(2) in ("thousand", "hazaar", "hazar") else 100)
        return str(base + (50 if m.group(3) else 0))
    return re.sub(rf"\b(?:({units}|a)\s+)?(hundred|sau|thousand|hazaar|hazar)\b(\s+(?:and\s+)?fifty\b)?", amount, text)


def parse(message: str) -> Parsed:
    raw = message.strip()
    t = re.sub(r"[₹]|\brs\.?\s*|\binr\s*", " rs ", raw.lower()).replace("’", "'")
    t = re.sub(r"(\d),(\d{3})", r"\1\2", t)
    t = _spoken_amounts(t)
    p = Parsed(text=raw, hinglish=bool(_HINGLISH.search(t)))

    plain = re.sub(r"[^a-z' ]", " ", t).split()
    joined = " ".join(plain)
    p.affirm = bool(plain) and len(plain) <= 6 and any(w in _AFFIRM_STRONG for w in plain) \
        and all(w in _AFFIRM_STRONG | _AFFIRM_FILLER for w in plain)
    p.affirm = p.affirm or joined in ("kar do", "order kar do", "mangwa do", "go ahead", "do it")
    p.deny = joined in _DENY or bool(re.match(r"^(no|nope|nahi)( (thanks|thank you|don't|cancel|mat karo))?$", joined))

    p.allergens, t = _allergen_mentions(t)
    other = re.search(r"\ballerg(?:ic|y) to (?:the )?([a-z]+)", t)
    if other and other.group(1) not in ("and", "a", "an", "some"):
        p.unknown_allergy = other.group(1)

    eta = re.search(r"\b(?:in|within|under|less than)?\s*(\d{1,3})\s*(?:min|mins|minutes|minute)\b(?:\s*(?:me|mein))?", t)
    if eta:
        p.eta, t = int(eta.group(1)), t[:eta.start()] + " " + t[eta.end():]
    elif re.search(r"\bhalf (an )?hour\b|aadhe ghante", t):
        p.eta = 30

    for pat in (r"\b(?:under|below|within|less than|max(?:imum)?|budget(?: of| is)?|up ?to|not more than)\s*(?:rs\s*)?(\d{2,6})",
                r"(?:rs\s*)?\b(\d{2,6})\s*(?:rs\s*)?(?:rupees?\s*)?(?:ke andar|se kam|tak|or less|max|budget)",
                r"\brs\s*(\d{2,6})"):
        m = re.search(pat, t)
        if m:
            p.budget, t = int(m.group(1)), t[:m.start()] + " " + t[m.end():]
            break

    if re.search(r"\bjain\b|\bno onion\W+(and )?(no )?garlic\b|\bwithout onion (and|or) garlic\b", t):
        p.diet = "jain"
    elif re.search(r"\b(vegetarian|vegan|shakahari)\b|\b(i am|i'm|im|main|mai)\s+(pure\s+)?veg\b|\bveg\s+(hoon|hu)\b", t):
        p.diet = "veg"
    elif re.search(r"\beggetarian\b", t):
        p.diet = "eggetarian"
    if re.search(r"\bvegan\b", t):  # no dairy either; egg is already excluded by the veg diet
        p.allergens = sorted(set(p.allergens) | {"dairy"})
    p.veg_only = bool(re.search(r"(?<!non[\s-])\bveg\b", t))

    if re.search(r"\b(less spicy|not (too |very )?spicy|mild|kam (teekha|tikha|spicy|mirch))\b", t):
        p.max_spice = 2
    elif re.search(r"\b(spicy|teekha|tikha|chatpata|fiery|hot and spicy)\b", t):
        p.min_spice = 4

    if re.search(r"\b(dessert|desserts|sweet|sweets|meetha|mithai)\b", t):
        p.category = "dessert"
    elif re.search(r"\b(light|halka)\b", t):
        p.category = "light"
    elif re.search(r"\b(breakfast|nashta)\b", t):
        p.category = "breakfast"
    elif re.search(r"\bsnacks?\b", t):
        p.category = "snack"
    elif re.search(r"\b(lunch|dinner|meal|khana)\b", t):
        p.category = "meal"

    for name in ("south indian", "north indian", "chinese", "seafood", "street food", "healthy"):
        if re.search(rf"\b{name}\b", t):
            p.cuisine = name.title()

    m = re.search(r"\bfrom\s+(?:the\s+)?([a-z][a-z' ]*?(?:\s+\d{1,3})?)(?=$|[,.!?]|\s+(?:whatever|please|for|under|in|and|with)\b)", t)
    if m and m.group(1).strip() not in ("there", "them", "the same place", "same place", "here"):
        p.restaurant, t = m.group(1).strip(), t[:m.start()] + " " + t[m.end():]

    for word, n in (("first", 1), ("second", 2), ("third", 3), ("pehla", 1), ("dusra", 2)):
        if re.search(rf"\b{word}\b", t):
            p.ordinal = n

    num = r"(\d{1,3}|" + "|".join(k for k in NUMBERS if k not in ("do", "das")) + r")"
    m = (re.search(rf"\bfor\s+{num}\b(?!\s*(?:rs|rupees))", t)
         or re.search(rf"\bmake (?:it|that|them)\s+{num}\b", t)
         or re.search(rf"\b{num}\s*(?:x\s+)?(?:plates?\s+(?:of\s+)?)?(?=[a-z])", t)
         or re.search(r"\b(do|das)\s+(?=plate|biryani|dosa|roll|vada|idli|naan|roti)", t)
         or re.search(r"\b(do|teen|char)\s+(?:kar|kardo)\b", t))
    if m and not (m.group(1) in ("one",) and re.search(r"\b(the|that|this|first|second|third)\s+one\b", t)):
        p.qty = _number(m.group(1))

    p.food = [w for w in re.findall(r"[a-z]+", t) if (w[:-1] if len(w) > 3 and w.endswith("s") else w) in FOOD]
    p.food = [w[:-1] if len(w) > 3 and w.endswith("s") else w for w in p.food]

    p.suggest = bool(re.search(r"\b(suggest|recommend|what should i (eat|order)|surprise me)\w*", t))
    p.anything = bool(re.search(r"\b(anything|whatever|you (choose|pick|decide)|kuch bhi|koi bhi)\b", t))
    p.cheaper = bool(re.search(r"\b(cheaper|sasta)\b", t))

    checks = [
        ("track", r"\b(track|where('s| is)? my (order|food)|order status|status of|kahan (hai|tak)|kab aayega)\b"),
        ("cancel", r"\bcancel\b.*\border\b|\border\b.*\bcancel\b"),
        ("usual", r"\b(my usual|the usual|same as (last time|before)|reorder|order again|last time wala|hamesha wala)\b"),
        ("show_cart", r"\b(show|view|see|what'?s in)\b.*\bcart\b"),
        ("swap", r"\b(swap|replace|change|instead of|badal)\b"),
        ("remove", r"\b(remove|delete|take out|drop|hata)\b"),
        ("set_qty", r"\bmake (it|that|them)\b|\b(do|teen|char) kar ?do\b|\bquantity\b"),
        ("one_more", r"\b(one more|another one|ek aur)\b"),
        ("other", r"\b(something else|other options?|different|kuch aur|show more|cheaper|sasta)\b"),
        ("add", r"\b(add|also|aur ek|saath me|as well|too)\b"),
        ("menu", r"\bmenu\b"),
        ("checkout", r"^(checkout|check out|preview|place (the |my )?order|order it|bill)\W*$"),
    ]
    p.intent = next((name for name, pat in checks if re.search(pat, t)), None)
    if p.intent == "set_qty" and p.qty is None:
        p.intent = None
    return p
