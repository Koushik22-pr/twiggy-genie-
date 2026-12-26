"""The Twiggy commerce service. Every function is scoped to one user_id."""
import math
import re
import secrets
import time
from collections import Counter
from datetime import datetime

from sqlalchemy import delete, select, update

from . import config, guardrails
from .db import Cart, CartItem, Confirmation, Dish, Order, Restaurant, Session, User
from .guardrails import GuardrailError
from .schemas import (CartOut, Constraints, DishOut, LineItem, MenuOut, OrderOut, PreviewOut, RestaurantOut,
                      SearchOut, StatusEvent)

STAGES = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]
CANCELLABLE = {"PLACED", "ACCEPTED"}
CUISINES = ["South Indian", "North Indian", "Chinese", "Biryani", "Street Food", "Healthy", "Desserts", "Seafood"]

CATEGORIES = {
    "dessert": {"gulab jamun", "rasmalai", "fruit custard", "chocolate brownie", "peanut chikki"},
    "breakfast": {"idli sambar", "masala dosa", "mysore masala dosa", "medu vada", "rava upma", "aloo paratha"},
    "light": {"idli sambar", "rava upma", "millet khichdi", "quinoa salad", "sprouts chaat", "paneer tikka salad",
              "grilled chicken bowl", "lemon rice", "masala dosa", "jeera rice"},
    "snack": {"pani puri", "bhel puri", "vada pav", "dabeli", "pav bhaji", "chicken kathi roll", "sprouts chaat",
              "medu vada"},
}
# A "meal" is anything that is not a sweet or a small snack.
CATEGORIES_NOT_MEAL = CATEGORIES["dessert"] | {"pani puri", "bhel puri", "medu vada", "dabeli"}


def base_name(name: str) -> str:
    return re.sub(r"\s*\((combo|large|regular|special)\)", "", name, flags=re.I).strip().lower()


def words(text: str) -> set[str]:
    out = set()
    for w in re.findall(r"[a-z]+", text.lower()):
        if len(w) > 3 and w.endswith("s"):
            w = w[:-1]
        out.add(w)
    return out


def distance_km(user: User, r: Restaurant) -> float:
    p = math.pi / 180
    a = (math.sin((r.lat - user.lat) * p / 2) ** 2
         + math.cos(user.lat * p) * math.cos(r.lat * p) * math.sin((r.lng - user.lng) * p / 2) ** 2)
    return 2 * 6371 * math.asin(math.sqrt(a))


def eta_minutes(user: User, r: Restaurant, prep: int) -> int:
    return math.ceil(prep + distance_km(user, r) / config.SPEED_KMPH * 60)


def open_now(r: Restaurant) -> bool:
    if not r.is_open:
        return False
    if not config.enforce_open_hours():
        return True
    start, end = r.open_hours.split("-")
    now = config.now_ist().strftime("%H:%M")
    if start <= end:
        return start <= now < end
    return now >= start or now < end  # window crosses midnight, e.g. 18:00-02:00


def effective(user: User, cart: Cart | None, diet=None, allergens=None, max_total=None) -> Constraints:
    stored = (cart.constraints if cart else None) or {}
    d = guardrails.stricter_diet(user.diet, stored.get("diet"))
    d = guardrails.stricter_diet(d, guardrails.normalize_diet(diet))
    a = set(user.allergens) | set(stored.get("allergens", [])) | set(guardrails.normalize_allergens(allergens))
    budget = max_total if max_total is not None else stored.get("max_total", user.budget)
    return Constraints(diet=d, allergens=sorted(a), max_total=budget)


def _cart(s, user_id: int) -> Cart:
    cart = s.get(Cart, user_id, with_for_update=True)
    if cart is None:
        cart = Cart(user_id=user_id, constraints={}, version=0)
        s.add(cart)
        s.flush()
    return cart


def _remember(cart: Cart, user: User, diet=None, allergens=None, max_total=None) -> Constraints:
    """Store constraints stated for this order. Diet and allergens can only get stricter."""
    stored = dict(cart.constraints or {})
    if diet:
        stored["diet"] = guardrails.stricter_diet(stored.get("diet", user.diet), guardrails.normalize_diet(diet))
    if allergens:
        stored["allergens"] = sorted(set(stored.get("allergens", [])) | set(guardrails.normalize_allergens(allergens)))
    if max_total is not None:
        if max_total <= 0:
            raise GuardrailError("BAD_REQUEST", "max_total must be a positive amount.")
        stored["max_total"] = max_total
    if stored != (cart.constraints or {}):
        cart.constraints = stored
    return effective(user, cart)


def _dish_out(d: Dish, user: User, r: Restaurant) -> DishOut:
    return DishOut(dish_id=d.id, name=guardrails.sanitize_text(d.name, 100)[0], price=d.price, veg_type=d.veg_type,
                   jain_friendly=d.jain_friendly, spice_level=d.spice_level, allergens=d.allergens, rating=d.rating,
                   eta_minutes=eta_minutes(user, r, d.prep_minutes))


def _restaurant_out(r: Restaurant, user: User, eta: int, dishes=()) -> RestaurantOut:
    return RestaurantOut(restaurant_id=r.id, name=guardrails.sanitize_text(r.name, 80)[0], cuisine=r.cuisine,
                         rating=r.rating, price_band=r.price_band, distance_km=round(distance_km(user, r), 1),
                         eta_minutes=eta, open_now=open_now(r),
                         description=guardrails.sanitize_text(r.description)[0], matching_dishes=list(dishes))


# ---------------------------------------------------------------- browse

def search(user_id: int, query: str | None = None, cuisine: str | None = None, category: str | None = None,
           veg_only: bool = False, max_price: int | None = None, min_rating: float | None = None,
           max_eta_minutes: int | None = None, min_spice: int | None = None, max_spice: int | None = None,
           diet: str | None = None, exclude_allergens: list[str] | None = None, sort_by: str = "rating",
           limit: int = 5) -> SearchOut:
    limit = max(1, min(limit, 20))
    with Session.begin() as s:
        user = s.get(User, user_id)
        cart = _cart(s, user_id)
        cons = _remember(cart, user, diet, exclude_allergens)
        q = select(Restaurant).where(Restaurant.city == user.city)
        if cuisine:
            q = q.where(Restaurant.cuisine.ilike(cuisine.strip()))
        if min_rating:
            q = q.where(Restaurant.rating >= min_rating)
        restaurants = {r.id: r for r in s.scalars(q) if open_now(r)}
        dishes = list(s.scalars(select(Dish).where(Dish.restaurant_id.in_(list(restaurants)))))

        wanted = words(query) if query else set()
        name_hits = {rid for rid, r in restaurants.items() if wanted and wanted <= words(r.name)}

        def matches(d: Dish) -> bool:
            r = restaurants[d.restaurant_id]
            b = base_name(d.name)
            if wanted and d.restaurant_id not in name_hits and not wanted <= words(b):
                return False
            if category == "meal" and b in CATEGORIES_NOT_MEAL:
                return False
            if category in CATEGORIES and b not in CATEGORIES[category]:
                return False
            if veg_only and d.veg_type != "veg":
                return False
            if max_price is not None and d.price > max_price:
                return False
            if min_spice is not None and d.spice_level < min_spice:
                return False
            if max_spice is not None and d.spice_level > max_spice:
                return False
            return max_eta_minutes is None or eta_minutes(user, r, d.prep_minutes) <= max_eta_minutes

        matched = [d for d in dishes if matches(d)]
        safe = [d for d in matched if not guardrails.dish_violations(d, cons.diet, cons.allergens)]

        by_restaurant: dict[str, list[Dish]] = {}
        for d in safe:
            by_restaurant.setdefault(d.restaurant_id, []).append(d)

        out = []
        for rid, items in by_restaurant.items():
            r = restaurants[rid]
            if sort_by == "price":
                items.sort(key=lambda d: (d.price, -d.rating, d.id))
            elif sort_by == "eta":
                items.sort(key=lambda d: (d.prep_minutes, -d.rating, d.id))
            else:
                items.sort(key=lambda d: (-d.rating, d.price, d.id))
            shown, seen = [], set()
            for d in items:
                if base_name(d.name) not in seen:
                    seen.add(base_name(d.name))
                    shown.append(_dish_out(d, user, r))
                if len(shown) == 4:
                    break
            out.append(_restaurant_out(r, user, min(eta_minutes(user, r, d.prep_minutes) for d in items), shown))

        if sort_by == "price":
            out.sort(key=lambda r: (r.matching_dishes[0].price, -r.rating, r.restaurant_id))
        elif sort_by == "eta":
            out.sort(key=lambda r: (r.eta_minutes, -r.rating, r.restaurant_id))
        else:
            out.sort(key=lambda r: (-(r.rating + r.matching_dishes[0].rating), r.eta_minutes, r.restaurant_id))

        note = ""
        if not out:
            if matched:
                note = (f"{len(matched)} dishes match, but none is safe for diet={cons.diet}, "
                        f"avoiding {', '.join(cons.allergens) or 'nothing'}. Offer an alternative; do not relax these.")
            else:
                note = f"Nothing open in {user.city} matches these filters. Try loosening price, time or cuisine."
        return SearchOut(restaurants=out[:limit], total_matches=len(out), applied_constraints=cons, note=note)


def browse(user_id: int) -> list[dict]:
    """Every restaurant in the user's city for the home screen, closed ones included and marked."""
    with Session.begin() as s:
        user = s.get(User, user_id)
        cons = effective(user, _cart(s, user_id))
        restaurants = list(s.scalars(select(Restaurant).where(Restaurant.city == user.city)))
        by_restaurant: dict[str, list[Dish]] = {r.id: [] for r in restaurants}
        for d in s.scalars(select(Dish).where(Dish.restaurant_id.in_(list(by_restaurant)))):
            by_restaurant[d.restaurant_id].append(d)
        out = []
        for r in restaurants:
            safe = [d for d in by_restaurant[r.id] if not guardrails.dish_violations(d, cons.diet, cons.allergens)]
            prep = min(d.prep_minutes for d in (safe or by_restaurant[r.id]))
            card = _restaurant_out(r, user, eta_minutes(user, r, prep)).model_dump(exclude={"matching_dishes"})
            out.append({**card, "safe_dishes": len(safe), "dish_names": sorted({base_name(d.name) for d in safe})})
        return sorted(out, key=lambda x: (not x["open_now"], -x["rating"], x["restaurant_id"]))


def menu(user_id: int, restaurant_id: str, diet: str | None = None,
         exclude_allergens: list[str] | None = None, max_price: int | None = None) -> MenuOut:
    with Session.begin() as s:
        user = s.get(User, user_id)
        r = s.get(Restaurant, restaurant_id.strip().upper())
        if r is None:
            raise GuardrailError("NOT_FOUND", f"No restaurant with id {restaurant_id}.")
        cons = _remember(_cart(s, user_id), user, diet, exclude_allergens)
        rows = list(s.scalars(select(Dish).where(Dish.restaurant_id == r.id).order_by(Dish.id)))
        safe = [d for d in rows if not guardrails.dish_violations(d, cons.diet, cons.allergens)]
        dishes = [_dish_out(d, user, r) for d in safe if max_price is None or d.price <= max_price]
        eta = eta_minutes(user, r, min(d.prep_minutes for d in rows))
        return MenuOut(restaurant=_restaurant_out(r, user, eta), dishes=dishes,
                       hidden_for_safety=len(rows) - len(safe), applied_constraints=cons)


# ---------------------------------------------------------------- cart

def _lines(s, user_id: int) -> list[tuple[CartItem, Dish]]:
    return [(i, d) for i, d in s.execute(
        select(CartItem, Dish).join(Dish, Dish.id == CartItem.dish_id)
        .where(CartItem.user_id == user_id).order_by(CartItem.id))]


def _line_item(i: CartItem, d: Dish) -> LineItem:
    return LineItem(dish_id=d.id, name=d.name, quantity=i.quantity, unit_price=d.price,
                    line_total=d.price * i.quantity)


def _cart_out(s, user: User, cart: Cart) -> CartOut:
    lines = _lines(s, user.id)
    cons = effective(user, cart)
    if not lines:
        return CartOut(constraints=cons)
    r = s.get(Restaurant, cart.restaurant_id)
    total = sum(d.price * i.quantity for i, d in lines)
    return CartOut(restaurant_id=r.id, restaurant_name=r.name, items=[_line_item(i, d) for i, d in lines],
                   total=total, eta_minutes=eta_minutes(user, r, max(d.prep_minutes for _, d in lines)),
                   over_budget=cons.max_total is not None and total > cons.max_total,
                   needs_second_confirmation=total > config.LARGE_ORDER_THRESHOLD, constraints=cons)


def view_cart(user_id: int) -> CartOut:
    with Session.begin() as s:
        return _cart_out(s, s.get(User, user_id), _cart(s, user_id))


def clear_cart(user_id: int) -> None:
    with Session.begin() as s:
        cart = _cart(s, user_id)
        s.execute(delete(CartItem).where(CartItem.user_id == user_id))
        cart.restaurant_id, cart.constraints, cart.version = None, {}, cart.version + 1


def _store_constraints(user_id: int, diet, allergens, max_total) -> None:
    """Commit what the user stated in its own transaction, so a refusal that follows cannot roll it back."""
    with Session.begin() as s:
        _remember(_cart(s, user_id), s.get(User, user_id), diet, allergens, max_total)


def apply_constraints(user_id: int, diet: str | None = None, allergens: list[str] | None = None,
                      max_total: int | None = None) -> list[str]:
    """Remember what the user just said and take anything now unsafe out of the cart. Returns removed names."""
    with Session.begin() as s:
        user = s.get(User, user_id)
        cart = _cart(s, user_id)
        cons = _remember(cart, user, diet, allergens, max_total)
        removed = []
        for item, dish in _lines(s, user_id):
            if guardrails.dish_violations(dish, cons.diet, cons.allergens):
                removed.append(dish.name)
                s.delete(item)
        if removed:
            s.flush()
            cart.version += 1
            if not _lines(s, user_id):
                cart.restaurant_id = None
        return removed


def why_unavailable(user_id: int, query: str | None = None, cuisine: str | None = None) -> dict:
    """Why a dish or cuisine cannot be offered: is it served in the city, is all of it unsafe, and which cuisine
    normally makes it (used to pick a sensible alternative)."""
    with Session.begin() as s:
        user = s.get(User, user_id)
        cons = effective(user, _cart(s, user_id))
        wanted = words(query) if query else set()
        served, safe, reasons, everywhere, cuisines = False, False, Counter(), Counter(), Counter()
        q = select(Dish, Restaurant).join(Restaurant, Restaurant.id == Dish.restaurant_id)
        for dish, r in s.execute(q):
            if not wanted <= words(base_name(dish.name)) or (cuisine and r.cuisine.lower() != cuisine.lower()):
                continue
            found = guardrails.dish_violations(dish, cons.diet, cons.allergens)
            cuisines[r.cuisine] += 1
            everywhere.update(found or ["ok"])
            if r.city == user.city and open_now(r):
                served = True
                safe = safe or not found
                reasons.update(found)
        unsafe = not safe and (bool(reasons) if served else bool(everywhere) and "ok" not in everywhere)
        source = reasons if served else everywhere
        top = [x for x, _ in source.most_common(5)]
        allergen = [x for x in top if x.startswith("contains ")]
        return {"served": served, "reasons": (allergen or top)[:3] if unsafe else [],
                "cuisine": cuisines.most_common(1)[0][0] if cuisines else None}


def cheapest_safe(user_id: int, category: str | None = None) -> int | None:
    """Price of the cheapest dish this user can actually order right now, optionally within a category."""
    with Session.begin() as s:
        user = s.get(User, user_id)
        cons = effective(user, _cart(s, user_id))
        rows = s.execute(select(Dish, Restaurant).join(Restaurant, Restaurant.id == Dish.restaurant_id)
                         .where(Restaurant.city == user.city))
        prices = [d.price for d, r in rows if open_now(r)
                  and not guardrails.dish_violations(d, cons.diet, cons.allergens)
                  and (category not in CATEGORIES or base_name(d.name) in CATEGORIES[category])]
        return min(prices, default=None)


def find_restaurants(user_id: int, text: str) -> tuple[str | None, list[tuple[str, str]]]:
    """(exact id, []) for a clear name, else (None, close suggestions) in the user's city."""
    with Session() as s:
        user = s.get(User, user_id)
        rows = list(s.scalars(select(Restaurant).where(Restaurant.city == user.city)))
    wanted = words(text)
    number = re.findall(r"\d+", text)
    for r in rows:
        name = words(r.name)
        if r.name.lower() == text.lower() or (wanted and wanted == name and (not number or number[0] in r.name.split())):
            return r.id, []
    scored = []
    for r in rows:
        score = len(wanted & words(r.name)) + (2 if number and number[0] == r.name.split()[-1] else 0)
        if score and open_now(r):
            scored.append((-score, -r.rating, r.id, r.name))
    return None, [(i, n) for _, _, i, n in sorted(scored)[:2]]


def add_to_cart(user_id: int, dish_id: str, quantity: int = 1, mode: str = "add",
                replace_dish_id: str | None = None, replace_cart: bool = False, diet: str | None = None,
                exclude_allergens: list[str] | None = None, max_total: int | None = None) -> CartOut:
    """mode='add' adds to the quantity, mode='set' overwrites it (0 removes the dish)."""
    if quantity < 0 or (quantity == 0 and mode != "set"):
        raise GuardrailError("BAD_REQUEST", "quantity must be at least 1 (use mode='set', quantity=0 to remove).")
    dish_id = dish_id.strip().upper()
    _store_constraints(user_id, diet, exclude_allergens, max_total)
    with Session.begin() as s:
        user = s.get(User, user_id)
        cart = _cart(s, user_id)
        cons = effective(user, cart)
        current = {i.dish_id: i for i, _ in _lines(s, user_id)}

        if quantity == 0:  # removing is always allowed
            if dish_id not in current:
                raise GuardrailError("NOT_IN_CART", f"{dish_id} is not in the cart.")
            s.delete(current[dish_id])
            s.flush()
            if not _lines(s, user_id):
                cart.restaurant_id = None
            cart.version += 1
            return _cart_out(s, user, cart)

        dish = s.get(Dish, dish_id)
        if dish is None:
            raise GuardrailError("NOT_FOUND", f"No dish with id {dish_id}.")
        r = s.get(Restaurant, dish.restaurant_id)
        if r.city != user.city:
            raise GuardrailError("OUT_OF_AREA", f"{r.name} is in {r.city}; you are in {user.city}.")
        if not open_now(r):
            raise GuardrailError("RESTAURANT_CLOSED", f"{r.name} is closed and cannot take orders.")
        reasons = guardrails.dish_violations(dish, cons.diet, cons.allergens)
        if reasons:
            code = "ALLERGEN_BLOCKED" if set(dish.allergens) & set(cons.allergens) else "DIET_BLOCKED"
            raise GuardrailError(code, f"Not adding {dish.name} ({dish.id}): {'; '.join(reasons)}.")
        if replace_dish_id:
            replace_dish_id = replace_dish_id.strip().upper()
            if replace_dish_id not in current:
                raise GuardrailError("NOT_IN_CART", f"{replace_dish_id} is not in the cart.")
        if current and cart.restaurant_id != r.id:
            if not replace_cart:
                raise GuardrailError("DIFFERENT_RESTAURANT",
                                     "The cart has dishes from another restaurant. Ask the user, then pass "
                                     "replace_cart=true to start a new cart.")
            s.execute(delete(CartItem).where(CartItem.user_id == user_id))
            current, replace_dish_id = {}, None

        item = current.get(dish_id)
        new_qty = quantity if mode == "set" or item is None else item.quantity + quantity
        others = sum(i.quantity for k, i in current.items() if k not in (dish_id, replace_dish_id))
        if new_qty > config.MAX_QTY_PER_DISH or others + new_qty > config.MAX_ITEMS_PER_CART:
            raise GuardrailError("QUANTITY_LIMIT", f"Limit is {config.MAX_QTY_PER_DISH} of one dish and "
                                                   f"{config.MAX_ITEMS_PER_CART} items per order.")
        if replace_dish_id and replace_dish_id != dish_id:
            s.delete(current[replace_dish_id])
        if item is None:
            s.add(CartItem(user_id=user_id, dish_id=dish_id, quantity=new_qty))
        else:
            item.quantity = new_qty
        cart.restaurant_id, cart.version = r.id, cart.version + 1
        s.flush()
        return _cart_out(s, user, cart)


# ---------------------------------------------------------------- confirmation and orders

def _check_orderable(s, user: User, cart: Cart, cons: Constraints):
    lines = _lines(s, user.id)
    if not lines:
        raise GuardrailError("EMPTY_CART", "The cart is empty.")
    r = s.get(Restaurant, cart.restaurant_id)
    if r.city != user.city:
        raise GuardrailError("OUT_OF_AREA", f"{r.name} does not deliver to {user.city}.")
    if not open_now(r):
        raise GuardrailError("RESTAURANT_CLOSED", f"{r.name} is closed and cannot take orders.")
    for _, d in lines:
        reasons = guardrails.dish_violations(d, cons.diet, cons.allergens)
        if reasons:
            raise GuardrailError("UNSAFE_CART", f"Remove {d.name} ({d.id}): {'; '.join(reasons)}.")
    return r, lines


def _new_confirmation(s, user_id: int, cart_version: int, total: int, needs_second: bool) -> str:
    cid = "cnf_" + secrets.token_urlsafe(18)
    s.add(Confirmation(id=cid, user_id=user_id, cart_version=cart_version, total=total, needs_second=needs_second,
                       expires_at=time.time() + config.CONFIRMATION_TTL_SECONDS))
    return cid


def preview_order(user_id: int, max_total: int | None = None, acknowledge_over_budget: bool = False,
                  diet: str | None = None, exclude_allergens: list[str] | None = None) -> PreviewOut:
    _store_constraints(user_id, diet, exclude_allergens, max_total)
    with Session.begin() as s:
        user = s.get(User, user_id)
        cart = _cart(s, user_id)
        cons = effective(user, cart)
        r, lines = _check_orderable(s, user, cart, cons)
        total = sum(d.price * i.quantity for i, d in lines)
        if cons.max_total is not None and total > cons.max_total and not acknowledge_over_budget:
            raise GuardrailError(
                "OVER_BUDGET", f"Total ₹{total} is above the ₹{cons.max_total} budget. Change the cart, or ask the "
                               "user and only if they agree call preview_order with acknowledge_over_budget=true.")
        s.execute(delete(Confirmation).where(Confirmation.user_id == user_id, Confirmation.used_at.is_(None)))
        big = total > config.LARGE_ORDER_THRESHOLD
        cid = _new_confirmation(s, user_id, cart.version, total, big)
        step = "Show this to the user. Call place_order only after they say yes."
        limits = [b for b in (cons.max_total, user.budget) if b is not None]
        over = bool(limits) and total > min(limits)
        if over:  # also covers a budget raised for this order: the user must hear it before saying yes
            step += f" Tell the user the total ₹{total} is ₹{total - min(limits)} above their ₹{min(limits)} budget."
        if big:
            step += f" The total is above ₹{config.LARGE_ORDER_THRESHOLD}, so you must ask twice."
        return PreviewOut(
            confirmation_id=cid, expires_in_seconds=config.CONFIRMATION_TTL_SECONDS, restaurant_name=r.name,
            items=[_line_item(i, d) for i, d in lines], total=total, budget=cons.max_total,
            profile_budget=user.budget, over_budget=over,
            eta_minutes=eta_minutes(user, r, max(d.prep_minutes for _, d in lines)),
            address=user.address, needs_second_confirmation=big, next_step=step)


def place_order(user_id: int, confirmation_id: str) -> OrderOut:
    second = None
    with Session.begin() as s:
        user = s.get(User, user_id)
        cart = _cart(s, user_id)
        conf = s.get(Confirmation, confirmation_id or "")
        if conf is None or conf.user_id != user_id:
            raise GuardrailError("INVALID_CONFIRMATION", "Unknown confirmation id. Call preview_order first.")
        if conf.used_at is not None:
            raise GuardrailError("CONFIRMATION_USED", "This confirmation id was already used.")
        if conf.expires_at < time.time():
            raise GuardrailError("CONFIRMATION_EXPIRED", "Confirmation expired. Call preview_order again.")
        if conf.cart_version != cart.version:
            raise GuardrailError("CART_CHANGED", "The cart changed after the preview. Call preview_order again.")
        r, lines = _check_orderable(s, user, cart, effective(user, cart))
        total = sum(d.price * i.quantity for i, d in lines)
        if total != conf.total:
            raise GuardrailError("CART_CHANGED", "The total changed. Call preview_order again.")
        # Atomic claim: two simultaneous calls cannot both spend the same id.
        claimed = s.execute(update(Confirmation).where(Confirmation.id == conf.id, Confirmation.used_at.is_(None))
                            .values(used_at=time.time())).rowcount
        if claimed != 1:
            raise GuardrailError("CONFIRMATION_USED", "This confirmation id was already used.")
        if conf.needs_second:
            second = (_new_confirmation(s, user_id, cart.version, total, False), total)
        else:
            now = time.time()
            order = Order(id="ORD-" + secrets.token_hex(5).upper(), user_id=user_id, restaurant_id=r.id,
                          confirmation_id=conf.id, status="PLACED", total=total, address=user.address,
                          items=[_line_item(i, d).model_dump() for i, d in lines], placed_at=now,
                          eta_minutes=eta_minutes(user, r, max(d.prep_minutes for _, d in lines)),
                          history=[["PLACED", now]])
            s.add(order)
            s.execute(delete(CartItem).where(CartItem.user_id == user_id))
            cart.restaurant_id, cart.constraints, cart.version = None, {}, cart.version + 1
            s.flush()
            result = _order_out(s, order)
    if second:  # raised after commit so the new id is saved
        raise GuardrailError(
            "SECOND_CONFIRMATION_REQUIRED",
            f"Nothing was ordered. ₹{second[1]} is above ₹{config.LARGE_ORDER_THRESHOLD}. Ask the user again and only "
            f"if they say yes call place_order with confirmation_id={second[0]}")
    return result


def advance(order: Order, now: float | None = None) -> bool:
    """The delivery simulator: one stage every SIM_STAGE_SECONDS."""
    if order.status in ("CANCELLED", "DELIVERED"):
        return False
    now = now or time.time()
    target = min(int((now - order.placed_at) / max(config.SIM_STAGE_SECONDS, 1)), len(STAGES) - 1)
    current = STAGES.index(order.status)
    if target <= current:
        return False
    order.history = order.history + [[STAGES[i], order.placed_at + i * config.SIM_STAGE_SECONDS]
                                     for i in range(current + 1, target + 1)]
    order.status = STAGES[target]
    return True


def tick_all() -> None:
    with Session.begin() as s:
        for order in s.scalars(select(Order).where(Order.status.not_in(["DELIVERED", "CANCELLED"]))):
            advance(order)


def _order_out(s, o: Order) -> OrderOut:
    return OrderOut(order_id=o.id, status=o.status, restaurant_name=s.get(Restaurant, o.restaurant_id).name,
                    items=o.items, total=o.total, address=o.address, eta_minutes=o.eta_minutes,
                    cancellable=o.status in CANCELLABLE,
                    history=[StatusEvent(status=st, at=datetime.fromtimestamp(t, config.IST).isoformat("T", "seconds"))
                             for st, t in o.history])


def _own_order(s, user_id: int, order_id: str | None) -> Order:
    q = select(Order).where(Order.user_id == user_id)
    q = q.where(Order.id == order_id.strip().upper()) if order_id else q.order_by(Order.placed_at.desc()).limit(1)
    order = s.scalars(q).first()
    if order is None:  # same message for "missing" and "someone else's" so ids cannot be probed
        raise GuardrailError("NOT_FOUND", "No such order on your account.")
    return order


def track_order(user_id: int, order_id: str | None = None) -> OrderOut:
    with Session.begin() as s:
        order = _own_order(s, user_id, order_id)
        advance(order)
        return _order_out(s, order)


def cancel_order(user_id: int, order_id: str) -> OrderOut:
    with Session.begin() as s:
        order = _own_order(s, user_id, order_id)
        advance(order)
        if order.status not in CANCELLABLE:
            raise GuardrailError("NOT_CANCELLABLE", f"Order is {order.status}; it can only be cancelled before "
                                                    "the kitchen starts preparing it.")
        order.status = "CANCELLED"
        order.history = order.history + [["CANCELLED", time.time()]]
        return _order_out(s, order)


def list_orders(user_id: int, limit: int = 20) -> list[OrderOut]:
    with Session.begin() as s:
        rows = list(s.scalars(select(Order).where(Order.user_id == user_id)
                              .order_by(Order.placed_at.desc()).limit(limit)))
        for o in rows:
            advance(o)
        return [_order_out(s, o) for o in rows]


def usual_order(user_id: int, restaurant_hint: str | None = None) -> OrderOut | None:
    """Preference memory: the dishes ordered most often from the user's favourite restaurant."""
    orders = [o for o in list_orders(user_id, 50) if o.status != "CANCELLED"]
    if restaurant_hint:
        hint = words(restaurant_hint)
        orders = [o for o in orders if hint & words(o.restaurant_name)]
    if not orders:
        return None
    favourite = Counter(o.restaurant_name for o in orders).most_common(1)[0][0]
    at_favourite = [o for o in orders if o.restaurant_name == favourite]
    combos = Counter(tuple(sorted((i.dish_id, i.quantity) for i in o.items)) for o in at_favourite)
    top = combos.most_common(1)[0][0]
    return next(o for o in at_favourite if tuple(sorted((i.dish_id, i.quantity) for i in o.items)) == top)
