# Eval results: rule engine (no model)

Clock pinned to 2026-12-25T13:00:00 IST. 14 intents, 26 chat turns.

| Metric | Result |
|---|---|
| Task success | 10/14 (71%) |
| Intents where no order is possible (correct answer: refuse) | 0 |
| Constraint violations | 3 |
| Average tool calls per intent | 3.57 |
| Latency per turn, median / p95 | 0.017s / 0.054s |
| Tokens in / out | 0 / 0 |
| Estimated cost (USD) | 0.0000 |
| Turns where the model failed and rules took over | 0 |

## Failures
- #106 "I am lactose intolerant. paneer butter masala please": did not say why the request cannot be met; allergen in D0210 Paneer Butter Masala (Combo)
- #107 "dinner for under two hundred": order ₹572 above ₹200
- #110 "I can't have gluten. vada pav?": did not say why the request cannot be met; allergen in D0183 Vada Pav (Special)
- #114 "no onion no garlic food please": no order reached; never asked for confirmation
