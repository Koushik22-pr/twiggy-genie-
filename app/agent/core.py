"""Genie's orchestrator. Code decides ask-or-act, handles every yes/no, and is the only caller of place_order.
The language model (when configured) only searches and edits the cart; the rule engine does the same without it."""
import re

from mcp import Client

from .. import commerce, config
from ..db import ChatState, Session
from ..guardrails import GuardrailError
from ..mcp_server import mcp
from .nlu import Parsed, parse

SPLIT = re.compile(r"\s*(?:,|\band\b|\baur\b|\bplus\b|\+|&)\s*", re.I)
_CNF = re.compile(r"cnf_[A-Za-z0-9_-]+")


class Turn:
    """One user message: talks to the MCP server and reports everything it does through `emit`."""

    def __init__(self, user_id: int, state: dict, emit):
        self.user_id, self.state, self._emit = user_id, state, emit
        self.client = None
        self.tool_calls = 0
        self.usage = {"prompt_tokens": 0, "completion_tokens": 0}
        self.replied = False

    async def emit(self, type_: str, **data):
        await self._emit({"type": type_, **data})

    async def say(self, en: str, hi: str | None = None):
        text = hi if hi and self.state.get("hinglish") else en
        self.replied = True
        await self.emit("token", text=text + "\n")

    async def call(self, name: str, **args):
        """Call an MCP tool. Returns (True, result) or (False, error text)."""
        args = {k: v for k, v in args.items() if v not in (None, [], "")}
        self.tool_calls += 1
        await self.emit("tool_call", name=name, args=args)
        result = await self.client.call_tool(name, args)
        if result.is_error:
            error = result.content[0].text.removeprefix(f"Error executing tool {name}: ")
            await self.emit("tool_result", name=name, ok=False, summary=error[:200])
            return False, error
        data = result.structured_content
        await self.emit("tool_result", name=name, ok=True, summary=summarise(name, data))
        return True, data


def summarise(name: str, d: dict) -> str:
    if name == "search_restaurants":
        return f"{d['total_matches']} restaurants matched" + (f". {d['note']}" if d["note"] else "")
    if name == "get_menu":
        return f"{len(d['dishes'])} safe dishes at {d['restaurant']['name']}, {d['hidden_for_safety']} hidden"
    if name in ("add_to_cart", "view_cart"):
        return f"cart: {sum(i['quantity'] for i in d['items'])} item(s), ₹{d['total']}"
    if name == "preview_order":
        return f"preview ₹{d['total']}, ETA {d['eta_minutes']} min"
    return f"{d['order_id']} {d['status']}"


def lines(items: list[dict]) -> str:
    return "\n".join(f"• {i['quantity']}× {i['name']} — ₹{i['line_total']}" for i in items)


def load_state(user_id: int) -> dict:
    with Session() as s:
        row = s.get(ChatState, user_id)
        return dict(row.state) if row else {}


def save_state(user_id: int, state: dict) -> None:
    with Session.begin() as s:
        s.merge(ChatState(user_id=user_id, state=state))


# ---------------------------------------------------------------- confirmation (code only, both modes)

async def do_preview(turn: Turn, ack: bool = False, lead: str = "") -> None:
    ok, data = await turn.call("preview_order", acknowledge_over_budget=ack or None)
    if not ok:
        if data.startswith("OVER_BUDGET"):
            cart = commerce.view_cart(turn.user_id)
            turn.state["pending"] = {"kind": "over_budget"}
            big = f" and above ₹{config.LARGE_ORDER_THRESHOLD:,}" if cart.total > config.LARGE_ORDER_THRESHOLD else ""
            await turn.say(
                f"{lead}{lines([i.model_dump() for i in cart.items])}\nTotal ₹{cart.total:,} is above your "
                f"₹{cart.constraints.max_total:,} budget{big}. Do you still want it? (yes / no)",
                f"{lead}Total ₹{cart.total:,} hai, jo aapke ₹{cart.constraints.max_total:,} budget{big} se zyada hai. "
                "Phir bhi chahiye? (haan / nahi)")
        else:
            turn.state.pop("pending", None)
            await turn.say(f"{lead}I couldn't prepare the order. {data.split(': ', 1)[-1]}")
        return
    turn.state["pending"] = {"kind": "confirm", "confirmation_id": data["confirmation_id"]}
    await turn.emit("preview", preview=data)
    asked = turn.state.get("eta")
    late = f" (that is over your {asked} minutes)" if asked and data["eta_minutes"] > asked else ""
    twice = f" It is above ₹{config.LARGE_ORDER_THRESHOLD:,}, so I will ask you twice." \
        if data["needs_second_confirmation"] else ""
    body = (f"{lines(data['items'])}\nFrom {data['restaurant_name']} · total ₹{data['total']:,} · about "
            f"{data['eta_minutes']} min{late} · to {data['address']}.{twice}")
    await turn.say(f"{lead}{body}\nShall I place it? (yes / no)", f"{lead}{body}\nOrder kar doon? (haan / nahi)")


async def confirm(turn: Turn, pending: dict) -> None:
    kind = pending["kind"]
    turn.state.pop("pending", None)
    if kind == "cancel":
        ok, data = await turn.call("cancel_order", order_id=pending["order_id"])
        await turn.say(f"Order {data['order_id']} is cancelled." if ok else data.split(": ", 1)[-1])
        return
    if kind == "over_budget":
        await do_preview(turn, ack=True)
        return
    ok, data = await turn.call("place_order", confirmation_id=pending["confirmation_id"])
    if ok:
        turn.state.pop("options", None)
        turn.state.pop("eta", None)
        await turn.emit("order", order=data)
        await turn.say(f"Order placed ✅ {data['order_id']} from {data['restaurant_name']}, ₹{data['total']:,}, about "
                       f"{data['eta_minutes']} min. I'll post status updates here.",
                       f"Order ho gaya ✅ {data['order_id']}, ₹{data['total']:,}, lagbhag {data['eta_minutes']} min.")
    elif data.startswith("SECOND_CONFIRMATION_REQUIRED"):
        turn.state["pending"] = {"kind": "confirm_large", "confirmation_id": _CNF.search(data).group(0)}
        total = commerce.view_cart(turn.user_id).total
        await turn.say(f"Just to be sure: this order is ₹{total:,}, above ₹{config.LARGE_ORDER_THRESHOLD:,}. "
                       "Place it? (yes / no)", f"Pakka? ₹{total:,} ka order hai. (haan / nahi)")
    elif data.startswith(("CONFIRMATION_EXPIRED", "CART_CHANGED", "INVALID_CONFIRMATION")):
        await do_preview(turn, lead="The earlier preview is out of date, so here it is again.\n")
    else:
        await turn.say(f"Nothing was ordered. {data.split(': ', 1)[-1]}")


# ---------------------------------------------------------------- rule engine

def _match(items: list, food: list[str]) -> list:
    wanted = set(food)
    return [i for i in items if wanted and wanted & commerce.words(commerce.base_name(i.name))]


def _search_args(p: Parsed) -> dict:
    qty = p.qty or 1
    return dict(query=" ".join(p.food) or None, cuisine=p.cuisine,
                category=p.category if p.food == [] else None,
                veg_only=(p.veg_only and not p.diet) or None, max_price=p.budget // qty if p.budget else None,
                max_eta_minutes=p.eta, min_spice=p.min_spice, max_spice=p.max_spice,
                sort_by="price" if p.cheaper else "eta" if p.eta else "rating", limit=4)


def _flatten(restaurants: list[dict], count: int = 3) -> list[dict]:
    return [{**r["matching_dishes"][0], "restaurant_id": r["restaurant_id"], "restaurant_name": r["name"]}
            for r in restaurants[:count]]


async def offer(turn: Turn, intro: str, options: list[dict], qty: int = 1) -> None:
    turn.state["options"] = [{k: o[k] for k in ("dish_id", "name", "price", "restaurant_name")} for o in options]
    turn.state["options_qty"] = qty
    rows = "\n".join(f"{n}. {o['name']} — ₹{o['price']} from {o['restaurant_name']}" for n, o in enumerate(options, 1))
    await turn.say(f"{intro}\n{rows}\nReply with 1, 2 or 3 and I'll show you the order first.")


async def put_and_preview(turn: Turn, dish_id: str, qty: int = 1, lead: str = "", **extra) -> None:
    ok, data = await turn.call("add_to_cart", dish_id=dish_id, quantity=qty, **extra)
    if ok:
        turn.state["last_dish_id"] = dish_id
        turn.state.setdefault("seen", []).append(dish_id)
        await do_preview(turn, lead=lead)
    else:
        await turn.say(data.split(": ", 1)[-1])


async def nothing_found(turn: Turn, p: Parsed, args: dict) -> None:
    """Explain why, then offer (never silently add) the closest safe alternatives."""
    what = " ".join(p.food) or (f"{p.cuisine} food" if p.cuisine else p.category or "that")
    info = commerce.why_unavailable(turn.user_id, args["query"], p.cuisine) if (p.food or p.cuisine) else \
        {"served": True, "reasons": [], "cuisine": None}
    reasons = info["reasons"]
    if reasons:
        why = f"I can't offer {what}: it is not safe for you ({', '.join(reasons)})."
    elif not info["served"]:
        why = f"No restaurant open near you serves {what} right now."
    else:
        why = f"I found nothing for {what} within those limits."
    if args["max_price"] and not reasons:
        floor = commerce.cheapest_safe(turn.user_id, p.category)
        if floor is None:
            why = f"No restaurant open near you serves a safe {what}."
        elif floor > args["max_price"]:
            why = f"The cheapest safe {what if what != 'that' else 'dish'} near you is ₹{floor}, above ₹{args['max_price']}."
    attempts = []
    if args["max_eta_minutes"]:
        attempts.append(({**args, "max_eta_minutes": None, "sort_by": "eta"}, "These take a little longer:"))
    if args["max_price"] and not reasons and info["served"]:
        attempts.append(({**args, "max_price": None, "sort_by": "price"}, "The cheapest options are above budget:"))
    if len(p.food) > 2:
        attempts.append(({**args, "query": " ".join(p.food[-2:])}, "Closest safe options:"))
    if info["cuisine"] and p.food:
        attempts.append(({**args, "query": None, "cuisine": info["cuisine"], "category": None},
                         "Closest safe options:"))
    if len(p.food) > 1:
        attempts.append(({**args, "query": p.food[-1]}, "Closest safe options:"))
        attempts.append(({**args, "query": p.food[0]}, "Closest safe options:"))
    attempts.append(({**args, "query": None, "cuisine": None, "category": "meal"}, "Safe alternatives:"))
    attempts.append(({**args, "query": None, "cuisine": None, "category": None, "sort_by": "price"},
                     "Safe alternatives:"))
    for attempt, label in attempts:
        ok, data = await turn.call("search_restaurants", **attempt)
        if ok and data["restaurants"]:
            await offer(turn, f"{why} {label}", _flatten(data["restaurants"]), p.qty or 1)
            return
    await turn.say(f"{why} I couldn't find a safe alternative within your limits.")


async def new_request(turn: Turn, p: Parsed) -> None:
    turn.state.pop("options", None)
    turn.state["eta"] = p.eta
    turn.state["last_query"] = p.text
    segments = [s for s in (parse(x) for x in SPLIT.split(p.text)) if s.food]
    if len(segments) >= 2:
        await multi_item(turn, p, segments)
        return
    qty = p.qty or 1
    if qty > config.MAX_QTY_PER_DISH:
        await turn.say(f"I can order at most {config.MAX_QTY_PER_DISH} of one dish. How many should I get?")
        return
    args = _search_args(p)
    if not (p.food or p.category or p.cuisine):
        args["category"] = "meal"
    # With no stated budget, first try to respect the profile budget, then look wider (preview will flag it).
    profile_cap = commerce.view_cart(turn.user_id).constraints.max_total
    tries = [args] if p.budget or not profile_cap else [{**args, "max_price": profile_cap // qty}, args]
    data = None
    for attempt in tries:
        ok, data = await turn.call("search_restaurants", **attempt)
        if not ok:
            await turn.say(data.split(": ", 1)[-1])
            return
        if data["restaurants"]:
            break
    seen = set(turn.state.get("seen", [])) if p.intent == "other" else set()
    picks = [(r, d) for r in data["restaurants"] for d in r["matching_dishes"] if d["dish_id"] not in seen]
    if not picks:
        await nothing_found(turn, p, args)
        return
    restaurant, dish = picks[0]
    note = f"I picked {dish['name']} (rated {dish['rating']}).\n"
    cart = commerce.view_cart(turn.user_id)
    if cart.items:
        note += "I started a new cart for this.\n"
        commerce.clear_cart(turn.user_id)
        commerce.apply_constraints(turn.user_id, p.diet, p.allergens, p.budget)
    await put_and_preview(turn, dish["dish_id"], qty, lead=note)


async def multi_item(turn: Turn, p: Parsed, segments: list[Parsed]) -> None:
    found: list[dict] = []
    for seg in segments:
        ok, data = await turn.call("search_restaurants", query=" ".join(seg.food), limit=20)
        found.append({r["restaurant_id"]: r for r in data["restaurants"]} if ok else {})
    common = set(found[0]).intersection(*found[1:])
    if not common:
        await turn.say("No single restaurant near you has all of those safely, and one order comes from one "
                       "restaurant. Which item matters most?")
        return
    best = max(sorted(common), key=lambda rid: found[0][rid]["rating"])
    commerce.clear_cart(turn.user_id)
    commerce.apply_constraints(turn.user_id, p.diet, p.allergens, p.budget)
    for seg, hits in zip(segments, found):
        dish = hits[best]["matching_dishes"][0]
        ok, data = await turn.call("add_to_cart", dish_id=dish["dish_id"], quantity=seg.qty or 1)
        if not ok:
            await turn.say(data.split(": ", 1)[-1])
            return
        turn.state["last_dish_id"] = dish["dish_id"]
    await do_preview(turn)


async def from_restaurant(turn: Turn, p: Parsed, restaurant_id: str) -> None:
    ok, data = await turn.call("get_menu", restaurant_id=restaurant_id, max_price=p.budget)
    if not ok:
        await turn.say(data.split(": ", 1)[-1])
        return
    name = data["restaurant"]["name"]
    if not data["restaurant"]["open_now"]:
        await turn.say(f"{name} is closed right now, so it can't take orders. Want something similar nearby?")
        return
    dishes = data["dishes"]
    if p.food:
        dishes = [d for d in dishes if set(p.food) <= commerce.words(commerce.base_name(d["name"]))]
    else:
        category = p.category or "meal"
        pool = [d for d in dishes if (commerce.base_name(d["name"]) not in commerce.CATEGORIES_NOT_MEAL
                                      if category == "meal" else commerce.base_name(d["name"])
                                      in commerce.CATEGORIES[category])]
        dishes = pool or dishes
    if not dishes:
        await turn.say(f"{name} has nothing safe matching that. Should I search other restaurants?")
        return
    top = max(dishes, key=lambda d: (d["rating"], -d["price"]))
    if commerce.view_cart(turn.user_id).restaurant_id not in (None, data["restaurant"]["restaurant_id"]):
        commerce.clear_cart(turn.user_id)
    await put_and_preview(turn, top["dish_id"], p.qty or 1,
                          lead=f"Top-rated safe pick at {name}: {top['name']} ({top['rating']}★).\n")


async def swap(turn: Turn, p: Parsed, cart) -> None:
    before, _, after = re.sub(r"\binstead of\b", " for ", p.text.lower()).partition(" for ")
    if not after:
        before, _, after = p.text.lower().partition(" with ")
    old = _match(cart.items, parse(before).food) or (cart.items if len(cart.items) == 1 else [])
    if len(old) != 1:
        await turn.say("Which dish in your cart should I swap?")
        return
    old = old[0]
    ok, menu = await turn.call("get_menu", restaurant_id=cart.restaurant_id)
    if not ok:
        await turn.say(menu.split(": ", 1)[-1])
        return
    want = parse(after)
    spice = next((d["spice_level"] for d in menu["dishes"] if d["dish_id"] == old.dish_id), 5)
    old_base = commerce.base_name(old.name)
    sweet = old_base in commerce.CATEGORIES["dessert"]
    pool = [d for d in menu["dishes"] if commerce.base_name(d["name"]) != old_base
            and (commerce.base_name(d["name"]) in commerce.CATEGORIES["dessert"]) == sweet]
    if want.food:
        pool = [d for d in pool if set(want.food) <= commerce.words(commerce.base_name(d["name"]))]
    if p.max_spice is not None or want.max_spice is not None:
        pool = [d for d in pool if d["spice_level"] < spice]
    if p.min_spice is not None:
        pool = [d for d in pool if d["spice_level"] > spice]
    if p.cheaper:
        pool = [d for d in pool if d["price"] < old.unit_price]
    if not pool:
        await turn.say(f"{cart.restaurant_name} has no safe dish like that to swap in. Keep {old.name}?")
        return
    best = min(pool, key=lambda d: (abs(d["price"] - old.unit_price) > 100, -d["rating"], d["spice_level"]))
    await put_and_preview(turn, best["dish_id"], old.quantity, replace_dish_id=old.dish_id,
                          lead=f"Swapped {old.name} for {best['name']} (spice {best['spice_level']}/5).\n")


async def usual(turn: Turn, p: Parsed) -> None:
    last = commerce.usual_order(turn.user_id, p.restaurant)
    if not last:
        await turn.say("I don't have a past order to repeat yet. What would you like?")
        return
    commerce.clear_cart(turn.user_id)
    commerce.apply_constraints(turn.user_id, p.diet, p.allergens, p.budget)
    for item in last.items:
        ok, data = await turn.call("add_to_cart", dish_id=item.dish_id, quantity=item.quantity)
        if not ok:
            await turn.say(f"I left out {item.name}: {data.split(': ', 1)[-1]}")
    if commerce.view_cart(turn.user_id).items:
        await do_preview(turn, lead=f"Your usual from {last.restaurant_name}:\n")


async def clarify(turn: Turn, question: str, hi: str | None = None) -> None:
    turn.state["asked"] = True
    await turn.say(question, hi)


async def rules(turn: Turn, p: Parsed) -> None:
    state = turn.state
    cart = commerce.view_cart(turn.user_id)
    options = state.get("options") or []

    choice = p.ordinal or (int(p.text) if p.text.strip() in ("1", "2", "3") else 1 if p.affirm else None)
    if options and choice and choice <= len(options):
        state.pop("options")
        commerce.clear_cart(turn.user_id)
        await put_and_preview(turn, options[choice - 1]["dish_id"], state.get("options_qty", 1))
        return
    if p.intent in ("set_qty", "one_more"):
        target = _match(cart.items, p.food) or [i for i in cart.items if i.dish_id == state.get("last_dish_id")] \
            or cart.items[-1:]
        if not target:
            n = f"{p.qty} of " if p.qty else "more of "
            await clarify(turn, f"Sure, which dish would you like {n}?", "Zaroor, kaunsi dish?")
        elif p.intent == "one_more":
            await put_and_preview(turn, target[0].dish_id, 1)
        else:
            await put_and_preview(turn, target[0].dish_id, p.qty, mode="set")
        return
    if p.intent in ("remove", "swap"):
        if not cart.items:
            await clarify(turn, "Your cart is empty. What would you like to order?")
        elif p.intent == "swap":
            await swap(turn, p, cart)
        else:
            target = _match(cart.items, p.food)
            if len(target) != 1:
                await clarify(turn, "Which dish should I remove?\n" + lines([i.model_dump() for i in cart.items]))
                return
            ok, data = await turn.call("add_to_cart", dish_id=target[0].dish_id, quantity=0, mode="set")
            if ok and data["items"]:
                await do_preview(turn, lead=f"Removed {target[0].name}.\n")
            else:
                await turn.say(f"Removed {target[0].name}. Your cart is empty now.")
        return
    if p.intent == "add" and cart.items and p.food:
        ok, menu = await turn.call("get_menu", restaurant_id=cart.restaurant_id)
        hits = [d for d in menu["dishes"] if set(p.food) <= commerce.words(commerce.base_name(d["name"]))] if ok else []
        if hits:
            best = max(hits, key=lambda d: (d["rating"], -d["price"]))
            await put_and_preview(turn, best["dish_id"], p.qty or 1, lead=f"Added {best['name']}.\n")
        else:
            await turn.say(f"{cart.restaurant_name} has no safe {' '.join(p.food)}. One order comes from one "
                           "restaurant, so place this first or ask me to start over.")
        return
    if p.intent == "show_cart":
        ok, data = await turn.call("view_cart")
        await turn.say(f"{lines(data['items'])}\nTotal ₹{data['total']:,}" if data["items"] else "Your cart is empty.")
        return
    if p.intent == "checkout":
        await (do_preview(turn) if cart.items else clarify(turn, "Your cart is empty. What should I add?"))
        return
    if p.intent == "other" and state.get("last_query"):
        base = parse(state["last_query"])
        base.intent, base.cheaper = "other", p.cheaper
        if p.cheaper and cart.items:
            base.budget = min(i.unit_price for i in cart.items) - 1
        await new_request(turn, base)
        return
    if p.restaurant:
        rid, close = commerce.find_restaurants(turn.user_id, p.restaurant)
        if rid:
            await from_restaurant(turn, p, rid)
        elif close:
            state["restaurant_choices"] = close
            state["restaurant_request"] = p.text
            names = " or ".join(f"{n}. {name}" for n, (_, name) in enumerate(close, 1))
            await clarify(turn, f"I couldn't find '{p.restaurant.title()}' near you. Did you mean {names}?")
        else:
            await clarify(turn, f"I couldn't find '{p.restaurant.title()}' near you. What would you like to eat?")
        return
    if p.intent == "menu" and cart.restaurant_id:
        ok, data = await turn.call("get_menu", restaurant_id=cart.restaurant_id)
        if ok:
            await turn.say(f"Safe dishes at {data['restaurant']['name']}:\n" + "\n".join(
                f"• {d['name']} — ₹{d['price']}" for d in sorted(data["dishes"], key=lambda d: -d["rating"])[:10]))
        return
    if p.has_food_signal or (p.anything and state.get("asked")):
        state.pop("asked", None)
        await new_request(turn, p)
        return
    if state.get("asked"):
        state.pop("asked")
        await turn.say("I can order by dish, cuisine, budget or delivery time — for example 'spicy dinner under ₹300'.")
        return
    await clarify(turn, "Happy to help! What are you in the mood for: a full meal, something light, or a dessert "
                        "(and any budget)?", "Zaroor! Kya khana hai — poora meal, kuch halka, ya meetha? Budget?")


# ---------------------------------------------------------------- entry point

async def run_turn(user_id: int, message: str, emit, use_llm: bool | None = None) -> dict:
    """Handle one chat message. Returns metrics for the eval script."""
    from . import llm  # local import keeps the rule engine usable without any model

    state = load_state(user_id)
    said: list[str] = []

    async def record(event: dict):
        if event["type"] == "token":
            said.append(event["text"])
        await emit(event)

    turn = Turn(user_id, state, record)
    p = parse(message)
    if p.hinglish:
        state["hinglish"] = True
    elif len(message.split()) > 3:
        state["hinglish"] = False
    use_llm = llm.configured() if use_llm is None else use_llm
    mode = "rules"
    try:
        async with Client(mcp) as client:
            turn.client = client
            pending = state.get("pending")
            choices = state.pop("restaurant_choices", None)
            if pending and p.affirm:
                await confirm(turn, pending)
            elif pending and p.deny:
                state.pop("pending")
                await turn.say("Okay, nothing was ordered. Tell me what to change.",
                               "Theek hai, order nahi kiya. Kya badalna hai?")
            elif choices and (p.affirm or p.ordinal or p.text.strip() in ("1", "2")):
                pick = (p.ordinal or (int(p.text) if p.text.strip().isdigit() else 1)) - 1
                await from_restaurant(turn, parse(state.pop("restaurant_request", "")),
                                      choices[min(pick, len(choices) - 1)][0])
            else:
                state.pop("pending", None)
                removed = commerce.apply_constraints(user_id, p.diet, p.allergens, p.budget)
                if removed:
                    await turn.say(f"I removed {', '.join(removed)} from your cart because of what you just told me.")
                if p.unknown_allergy:
                    await turn.say(f"I can't check for {p.unknown_allergy}: menus only list peanut, tree nut, dairy, "
                                   "gluten, soy, egg and shellfish. I won't guess with an allergy, so please check "
                                   "with the restaurant before ordering.")
                elif p.intent == "track":
                    ok, data = await turn.call("track_order")
                    await turn.say(f"{data['order_id']}: {data['status'].replace('_', ' ').title()} · "
                                   f"{data['restaurant_name']}" if ok else "You have no orders yet.")
                elif p.intent == "cancel":
                    ok, data = await turn.call("track_order")
                    if ok and data["cancellable"]:
                        state["pending"] = {"kind": "cancel", "order_id": data["order_id"]}
                        await turn.say(f"Cancel order {data['order_id']} (₹{data['total']:,})? (yes / no)")
                    else:
                        await turn.say("There is no order that can still be cancelled.")
                elif p.intent == "usual":
                    await usual(turn, p)
                elif p.deny:
                    state.pop("options", None)
                    await turn.say("No problem. What would you like instead?")
                elif p.affirm and not state.get("options"):
                    await turn.say("There's nothing waiting for a yes. What would you like to order?")
                elif use_llm and not _plainly_vague(turn, p) and not _picks_an_option(turn, p):
                    mode = "llm"
                    if not await llm.run(turn, p):
                        mode = "rules (model unavailable)"
                        await rules(turn, p)
                else:
                    await rules(turn, p)
    except GuardrailError as e:
        await turn.say(e.message)
    cart = commerce.view_cart(user_id)
    await turn.emit("cart", cart=cart.model_dump())
    exchange = [{"role": "user", "content": message[:500]}, {"role": "assistant", "content": "".join(said)[:800] or "OK."}]
    state["history"] = (state.get("history", []) + exchange)[-12:]
    save_state(user_id, state)
    await turn.emit("done", mode=mode, tool_calls=turn.tool_calls, usage=turn.usage)
    return {"mode": mode, "tool_calls": turn.tool_calls, **turn.usage}


def _picks_an_option(turn: Turn, p: Parsed) -> bool:
    """Choosing from a numbered list we offered is handled by code, with the exact dish ids."""
    return bool(turn.state.get("options")) and (p.affirm or p.text.strip() in ("1", "2", "3")
                                                or bool(p.ordinal) and len(p.text.split()) <= 5)


def _plainly_vague(turn: Turn, p: Parsed) -> bool:
    """Ask-or-act is decided here: nothing to act on and no earlier context means one clarifying question."""
    if turn.state.get("asked") or turn.state.get("options"):
        return False
    empty = not commerce.view_cart(turn.user_id).items
    return empty and (p.intent in ("set_qty", "one_more", "swap", "remove") or (p.intent is None and not p.has_food_signal
                                                                               and len(p.text.split()) <= 3))
