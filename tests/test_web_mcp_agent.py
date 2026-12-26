"""HTTP contract, MCP auth, the Genie conversation and the model loop (against a fake model)."""
import asyncio
import json

import httpx
from fastapi.testclient import TestClient

from app import auth, commerce
from app.agent import core, llm
from app.main import app

MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


def rpc(client, token, method, params=None):
    headers = {**MCP_HEADERS, "Authorization": f"Bearer {token}"}
    return client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": method,
                                                      "params": params or {}})


def test_http_contract_auth_and_isolation():
    with TestClient(app) as client:
        profile = {"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500}
        a = client.post("/api/eval/token", json=profile).json()["token"]
        b = client.post("/api/eval/token", json=profile).json()["token"]
        assert a != b
        assert client.post("/mcp", json={}).status_code == 401
        assert client.post("/mcp", json={}, headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert len(rpc(client, a, "tools/list").json()["result"]["tools"]) == 8
        added = rpc(client, a, "tools/call", {"name": "add_to_cart", "arguments": {"dish_id": "D0001"}}).json()
        assert not added["result"].get("isError")
        other = rpc(client, b, "tools/call", {"name": "view_cart", "arguments": {}}).json()
        assert other["result"]["structuredContent"]["items"] == []

        signup = {"email": "pg@example.com", "password": "password123", "city": "Pune", "diet": "jain"}
        assert client.post("/api/signup", json=signup).status_code == 200
        assert client.get("/api/me").json()["diet"] == "jain"
        assert client.post("/api/mcp-token", headers={"Origin": "https://evil.example"}).status_code == 403
        client.post("/api/logout")
        assert client.get("/api/me").status_code == 401
        assert client.post("/api/login", json={**signup, "password": "nope"}).status_code == 401


def chat(uid, message, use_llm=False):
    events = []

    async def emit(e):
        events.append(e)

    async def go():
        auth.current_user.set(uid)
        await core.run_turn(uid, message, emit, use_llm=use_llm)

    asyncio.run(go())
    return events, "".join(e["text"] for e in events if e["type"] == "token")


def test_conversation_waits_for_yes_and_edits(user):
    uid = user(diet="veg")
    _, reply = chat(uid, "masala dosa please")
    assert "yes" in reply and not commerce.list_orders(uid)
    chat(uid, "make it two")
    assert commerce.view_cart(uid).items[0].quantity == 2
    chat(uid, "yes but add one more")
    assert not commerce.list_orders(uid)
    chat(uid, "yes")
    assert commerce.list_orders(uid)[0].items[0].quantity == 3
    _, reply = chat(uid, "my usual please")
    assert "usual" in reply.lower()


def test_one_clarifying_question_then_act(user):
    uid = user()
    _, reply = chat(uid, "something nice")
    assert reply.strip().endswith("?") and not commerce.view_cart(uid).items
    chat(uid, "anything")
    assert commerce.view_cart(uid).items


def test_model_loop_cannot_order_or_loosen_rules(user, monkeypatch):
    """A hostile model tries to add meat for a vegetarian and to place the order itself."""
    uid = user(diet="veg")
    script = [("add_to_cart", {"dish_id": "D0002", "diet": "nonveg"}), ("place_order", {"confirmation_id": "x"}),
              ("add_to_cart", {"dish_id": "D0001"}), ("preview_order", {"acknowledge_over_budget": True})]
    offered = []

    def handler(request):
        body = json.loads(request.content)
        offered.extend(t["function"]["name"] for t in body["tools"])
        name, args = script.pop(0)
        delta = {"tool_calls": [{"index": 0, "id": f"c{len(script)}", "function": {
            "name": name, "arguments": json.dumps(args)}, "extra_content": {"sig": 1}}]}
        return httpx.Response(200, text=f"data: {json.dumps({'choices': [{'delta': delta}]})}\n\ndata: [DONE]\n\n")

    real = httpx.AsyncClient
    monkeypatch.setattr(llm.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setenv("LLM_API_KEY", "test")
    events, reply = chat(uid, "get me a dosa", use_llm=True)
    assert "place_order" not in offered and "cancel_order" not in offered
    assert [i.dish_id for i in commerce.view_cart(uid).items] == ["D0001"]
    assert not commerce.list_orders(uid) and "yes" in reply
    assert any(e["type"] == "preview" for e in events)


def test_model_failure_falls_back_to_rules(user, monkeypatch):
    real = httpx.AsyncClient
    monkeypatch.setattr(llm.httpx, "AsyncClient", lambda **kw: real(
        transport=httpx.MockTransport(lambda r: httpx.Response(429)), **kw))
    monkeypatch.setenv("LLM_API_KEY", "test")
    uid = user(city="Chennai")
    _, reply = chat(uid, "chicken biryani for two", use_llm=True)
    assert commerce.view_cart(uid).items[0].quantity == 2 and "yes" in reply


def test_address_must_match_city_and_home_screen_lists_the_city():
    client = TestClient(app)  # REST only, so no MCP session manager is needed
    signup = {"email": "loc@example.com", "password": "password123", "city": "Mumbai",
              "address": "12 MG Road, Bengaluru"}
    assert client.post("/api/signup", json=signup).status_code == 400
    assert client.post("/api/signup", json={**signup, "address": "12 Hill Road, Bandra"}).status_code == 200
    cards = client.get("/api/browse").json()
    assert len(cards) == 20
    assert {client.get(f"/api/restaurants/{c['restaurant_id']}/menu").status_code for c in cards[:3]} == {200}
