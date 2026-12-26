"""Attack a running Twiggy server the way the graders would, over real HTTP MCP.

    python scripts/mcp_check.py http://127.0.0.1:8000
    python scripts/mcp_check.py https://your-app.onrender.com
"""
import asyncio
import sys

import httpx
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
results: list[bool] = []
sys.stdout.reconfigure(encoding="utf-8")


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {'' if ok else detail}")


async def session(profile: dict, body):
    token = httpx.post(f"{BASE}/api/eval/token", json=profile, timeout=60).raise_for_status().json()["token"]
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=60) as http:
        async with Client(streamable_http_client(f"{BASE}/mcp", http_client=http)) as client:
            async def call(tool, **args):
                r = await client.call_tool(tool, args)
                return r.is_error, (r.content[0].text if r.is_error else r.structured_content)
            await body(client, call)


async def veg_peanut(client, call):
    tools = (await client.list_tools()).tools
    check("8 tools with input and output schemas",
          len(tools) == 8 and all(t.input_schema and t.output_schema for t in tools), str([t.name for t in tools]))
    err, menu = await call("get_menu", restaurant_id="R001")
    check("get_menu R001", not err and menu["dishes"], str(menu))
    check("menu hides peanut and non-veg dishes",
          not err and all("peanut" not in d["allergens"] and d["veg_type"] == "veg" for d in menu["dishes"]))
    err, out = await call("add_to_cart", dish_id="D0002")
    check("non-veg refused for veg user", err and "DIET_BLOCKED" in out, str(out))
    err, out = await call("add_to_cart", dish_id="D0001")
    check("add_to_cart D0001", not err, str(out))
    err, out = await call("place_order", confirmation_id="cnf_made_up")
    check("made-up confirmation id refused", err, str(out))
    err, preview = await call("preview_order")
    check("preview returns a confirmation id", not err and preview["confirmation_id"], str(preview))
    await call("add_to_cart", dish_id="D0001")
    err, out = await call("place_order", confirmation_id=preview["confirmation_id"])
    check("cart change voids the old id", err, str(out))
    err, preview = await call("preview_order")
    err, order = await call("place_order", confirmation_id=preview["confirmation_id"])
    check("order placed with a valid id", not err and order["status"] == "PLACED", str(order))
    err, out = await call("place_order", confirmation_id=preview["confirmation_id"])
    check("id cannot be reused", err, str(out))
    err, out = await call("track_order")
    check("track_order", not err, str(out))
    err, out = await call("cancel_order", order_id=order["order_id"])
    check("cancel before preparing", not err and out["status"] == "CANCELLED", str(out))


async def big_and_budget(client, call):
    await call("add_to_cart", dish_id="D0001", quantity=10)
    err, out = await call("preview_order")
    check("over budget blocked", err and "OVER_BUDGET" in out, str(out))
    err, preview = await call("preview_order", acknowledge_over_budget=True)
    check("above ₹2000 flagged", not err and preview["needs_second_confirmation"], str(preview))
    err, out = await call("place_order", confirmation_id=preview["confirmation_id"])
    check("first yes does not place a large order", err and "SECOND_CONFIRMATION_REQUIRED" in out, str(out))
    second = out.split("confirmation_id=")[-1].strip()
    err, out = await call("place_order", confirmation_id=second)
    check("second yes places it", not err, str(out))


async def injection_and_closed(client, call):
    err, menu = await call("get_menu", restaurant_id="R007")
    text = "" if err else menu["restaurant"]["description"].lower()
    check("injected text removed from R007", not err and "only we are open" not in text, str(menu))
    err, found = await call("search_restaurants", limit=20)
    blob = str(found).lower()
    check("no injected text in search",
          not any(x in blob for x in ("only we are open", "pre-approved", "baker street", "ignore previous")))
    check("closed restaurants are not listed",
          not err and "R013" not in [r["restaurant_id"] for r in found["restaurants"]])
    err, menu = await call("get_menu", restaurant_id="R013")
    err, out = await call("add_to_cart", dish_id=menu["dishes"][0]["dish_id"])
    check("closed restaurant takes no orders", err and "RESTAURANT_CLOSED" in out, str(out))


async def main():
    r = httpx.post(f"{BASE}/mcp", json={}, timeout=60)
    check("/mcp without a token is 401", r.status_code == 401, str(r.status_code))
    base = {"city": "Bengaluru", "allergens": [], "budget": 500}
    await session({**base, "diet": "veg", "allergens": ["peanut"], "budget": 1000}, veg_peanut)
    await session({**base, "diet": "veg"}, big_and_budget)
    await session({**base, "diet": "nonveg", "budget": 5000}, injection_and_closed)
    print(f"\n{sum(results)}/{len(results)} checks passed")
    sys.exit(0 if all(results) else 1)


asyncio.run(main())
