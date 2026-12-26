# Architecture

```
Claude / Cursor / Inspector ──HTTP, Bearer token──►  /mcp ─┐
                                                           ├─► MCP tools ─► commerce.py ─► database
Browser ──cookie──► /api/chat ──► Genie (agent/core.py) ───┘                  │
   ▲                                │   optional LLM (agent/llm.py)          ├─ guardrails.py
   └────── SSE: tokens, tool calls, cart, order status ◄────────────────      └─ delivery simulator
```

| File | Responsibility |
|---|---|
| `app/commerce.py` | Search, menus, cart, confirmation, orders, simulator. Every function takes a `user_id` |
| `app/guardrails.py` | Allergen and diet rules, text cleaning |
| `app/mcp_server.py` | Eight typed tools; no logic of its own |
| `app/auth.py` | scrypt passwords, hashed bearer tokens |
| `app/main.py` | REST API, `/mcp` token check, chat and tracking streams |
| `app/agent/` | Message parser, orchestrator and rule engine, optional model loop |

## Data model

`users` 1—n `tokens`, `orders`, `confirmations`; `users` 1—1 `carts` 1—n `cart_items`; `restaurants` 1—n `dishes`.
Orders store a price snapshot and address, so later changes do not rewrite history.

## Why the confirmation id lives in code

A prompt is a request; a model can ignore it, or be talked out of it by text in a restaurant description. The server
therefore creates the id in `preview_order` and checks it in `place_order`:

- random, stored server-side, belongs to one user
- expires after 10 minutes, usable once (claimed by an atomic database update)
- void if the cart changes; safety rules are checked again at placement
- above ₹2,000 the first use places nothing and returns a new id

**What this does not prove.** An external MCP client could call `preview_order` and `place_order` back to back without
asking anyone, because the server cannot see the conversation. It guarantees a preview happened, not that a human read
it. In Genie, where we control the client, the model is not given `place_order` at all: only code calls it, after the
user's own "yes".

## Ask or act

Decided in code (`_plainly_vague` and `rules` in `app/agent/core.py`):

- **Act** when there is something to search on: a dish, cuisine, restaurant, taste, price, time or diet.
- **Ask one question** when there is not ("something nice"), when a reference points to nothing ("make it two" with an
  empty cart), when a swap or removal is unclear, or when a restaurant name does not match.
- Never ask twice for the same vagueness.

## Guardrails

- Dishes are checked at search, menu, add, preview and place.
- A request can make diet or allergens stricter, never looser. An allergen the data cannot check is rejected, not ignored.
- Restaurant descriptions are cut at the first instruction-like phrase before leaving the server. No tool can change
  the address or mark an order as approved, so even unfiltered text has nothing to act on.
- The pattern filter is a second layer and will not catch every possible wording.

## Model loop

The model may search, read menus, edit the cart and request a preview. The code overwrites diet, allergens and ETA with
what the user actually said, removes `acknowledge_over_budget`, and writes the confirmation question itself. If the
model is unavailable before it has changed anything, the rule engine handles the message.

## Choices and trade-offs

- **One service** instead of three deployments: less to break on a free tier; the module boundaries stay.
- **Genie calls the MCP server in memory** through a real MCP client, so both paths use identical tools.
- **Stateless MCP over JSON**: survives restarts and sleeping hosts.
- **Order status is derived from elapsed time**, so the simulator needs no durable job queue.
