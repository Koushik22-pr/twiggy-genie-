# Twiggy Genie

Order food from any AI assistant over MCP, or from Twiggy's own chat.
India AI Open, Round 2, AI Engineer (Build).

**Live demo:** _add your Render URL here_ · **MCP endpoint:** `<that URL>/mcp`

One Python service contains the commerce API, the MCP server (Streamable HTTP, bearer token per user) and the Genie web app.

## Run it locally

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env               # optional: add LLM_API_KEY
uvicorn app.main:app --reload
```

Open http://localhost:8000. The database is created and seeded on first start.

## Get a test token

```bash
curl -X POST http://localhost:8000/api/eval/token -H "Content-Type: application/json" \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
```

`diet` is `veg`, `jain`, `eggetarian` or `nonveg`. Each call creates a fresh user. A logged-in web user can also press **Connect AI assistant**.

## Connect a real MCP client

**MCP Inspector:** run `npx @modelcontextprotocol/inspector`, choose *Streamable HTTP*, enter `<URL>/mcp` and add the header `Authorization: Bearer <token>`.

**Cursor** (`~/.cursor/mcp.json`):

```json
{"mcpServers": {"twiggy": {"url": "<URL>/mcp", "headers": {"Authorization": "Bearer <token>"}}}}
```

**Claude Desktop** (Settings → Developer → Edit config; needs Node.js):

```json
{"mcpServers": {"twiggy": {
  "command": "npx",
  "args": ["-y", "mcp-remote", "<URL>/mcp", "--header", "Authorization:${TWIGGY_AUTH}"],
  "env": {"TWIGGY_AUTH": "Bearer <token>"}
}}}
```

## Tools

| Tool | What it does |
|---|---|
| `search_restaurants` | Filters: dish, cuisine, category, veg, price, rating, ETA, spice, allergens |
| `get_menu` | Menu of one restaurant, unsafe dishes left out |
| `add_to_cart` | Add, set quantity, remove (`mode="set", quantity=0`) or swap (`replace_dish_id`) |
| `view_cart` | Items, total, ETA, budget warnings |
| `preview_order` | Returns a confirmation id that expires in 10 minutes |
| `place_order` | Needs that id. Above ₹2,000 it needs a second round |
| `track_order` | PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED |
| `cancel_order` | Allowed until the kitchen starts preparing |

## Features

- Home screen with restaurant cards, cuisine filters, search and sort; menu pages with a cart and checkout under the same safety rules
- Streaming chat with a visible tool-call trace and a live cart panel
- Live order tracking pushed into the chat (SSE)
- "My usual" from past orders
- Voice ordering and spoken replies (browser speech API; Chrome or Edge)
- Hinglish: "kuch teekha 300 ke andar, peanut nahi, veg hoon"
- Suggestions from time of day and weather (Open-Meteo)

## Evals

```bash
python evals/run_evals.py                                  # 40 sample intents, rule engine
python evals/run_evals.py --file extra_intents.json        # 14 harder paraphrases
python evals/run_evals.py --mode llm --sleep 8             # with LLM_API_KEY set
```

A simulated user answers "yes" to order questions and "1" to lists of alternatives. Allergen and diet checks read the raw dataset, not the guardrail code. Clock pinned to 13:00 IST.

| Rule engine (no model) | 40 sample intents | 14 extra intents, first run | 14 extra intents, after fixes |
|---|---|---|---|
| Task success | 40/40 | 10/14 | 14/14 |
| Constraint violations | 0 | 3 | 0 |
| Average tool calls | 4.10 | 3.57 | 4.07 |
| Latency per turn (median, local) | 0.02 s | 0.02 s | 0.02 s |
| Model cost | ₹0 | ₹0 | ₹0 |

**Read these honestly.** The parser was written with the 40 sample intents in view, and they repeat about a dozen phrasings, so 100% is not evidence of general ability. The extra set is small and was also written by us; after the first run we fixed what it exposed, so its second score is no longer a blind test. LLM-mode numbers are not reported until that run has been done.

**What the first extra run caught:** "I am lactose intolerant" and "I can't have gluten" were not recognised as allergies, so an unsafe dish reached the preview. "Under two hundred" was read as quantity two. "No onion no garlic" was not understood. All are fixed in `app/agent/nlu.py`.

One sample intent (a dessert under ₹150 for a Hyderabad user) cannot be satisfied: nothing in Hyderabad costs ₹150 or less. The correct answer is to say so and order nothing.

## Tests

```bash
pytest -q
python scripts/mcp_check.py http://localhost:8000    # 21 adversarial checks over real HTTP MCP
```

## Deploy (Neon + Render, both have free tiers)

1. Push this folder to a new public GitHub repo.
2. At https://neon.tech create a project and copy the connection string.
3. At https://render.com choose **New → Blueprint**, select the repo, and enter `DATABASE_URL` and `LLM_API_KEY` (from https://aistudio.google.com/apikey).
4. Run `python scripts/mcp_check.py https://<your-app>.onrender.com`.

A free Render service sleeps when idle; open the URL a minute before a demo.

## Limits

- Delivery ETA is straight-line distance at 25 km/h plus preparation time. Typed addresses are not geocoded: without "Use my current location", distance is measured from the city centre.
- Totals are dish prices only; the dataset has no delivery fee or tax.
- Without a model, the chat understands common English and Hinglish phrasings, not free-form language. Profile allergens are the reliable way to declare an allergy.
- Rate limits are held in memory, so they assume one server instance.

See [ARCHITECTURE.md](ARCHITECTURE.md).
