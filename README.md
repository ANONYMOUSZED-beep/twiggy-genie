# Twiggy Genie

This starter implements **evaluator identity, authenticated local MCP, catalogue, carts, and order previews**, using FastAPI, SQLite and the official Python MCP SDK. It does not implement normal signup/login, order placement, or Genie chat.

## Run locally

Requires Python 3.12. Create and activate a virtual environment, then run:

```sh
python -m pip install -r requirements.txt
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

By default the database is stored at `.twiggy/eval.sqlite3` and ignored by Git. Set `TWIGGY_DB_PATH` in your shell to use a different path (see `.env.example`). Uvicorn does not load this example file automatically.

## Get a test token

```sh
curl -sS http://127.0.0.1:8000/api/eval/token \
  -H 'Content-Type: application/json' \
  -d '{"diet":"eggetarian","allergens":["peanut"],"city":"Bengaluru","budget":500}'
```

Copy the returned `token` into the request below. Don't commit or share it.

```sh
curl -sS http://127.0.0.1:8000/api/me -H 'Authorization: Bearer REPLACE_WITH_TOKEN'
```

Each mint creates a new evaluator-only user and a random bearer token. The database stores the token's SHA-256 digest, not the bearer itself. Bearer tokens expire after 24 hours. `/api/me` resolves identity from the token, not from a user-supplied ID. The MCP token verifier reuses the same resolver. Add abuse controls and use HTTPS before exposing this endpoint publicly.

## Test the MCP connection

The local `/mcp` route speaks Streamable HTTP using the [official Python MCP SDK](https://github.com/modelcontextprotocol/python-sdk). Use the token minted above in your MCP client's `Authorization: Bearer ...` header. The `get_eval_profile` test tool returns the profile tied to that bearer, and the two catalogue tools use the same verified identity.

Run the loopback smoke tests (they start and stop Uvicorn themselves):

```sh
python -m unittest tests.test_mcp_transport -v
```

These use the official SDK as a client to initialize, list tools, and call the tool over TCP. They also check two-user isolation, invalid/expired token rejection, and origin checks. This is a local fixed-bearer proof, not an OAuth service or public deployment. Keep it loopback-only until the public hostname/origin allowlist, HTTPS and mint endpoint abuse controls are in place.

## Seed the official catalogue

Download the [organizer's Twiggy v1 ZIP](https://d2ufls9ug2ki79.cloudfront.net/uploaded/1797832421911-twiggy_genie_v1.zip), then run:

```sh
python -m app.seed_catalogue twiggy_genie_v1.zip
```

The import validates 120 restaurants and 3,000 dishes, keeps their original IDs, and writes a separate, local SQLite database at `.twiggy/catalogue.sqlite3`. The imported descriptions are deliberately discarded. `TWIGGY_CATALOGUE_DB_PATH` can select a different database. The organizer ZIP and databases are not included in the review archive.

Both catalogue tools apply your evaluator profile: city, diet, allergen tags and default budget. `max_price` can further tighten the budget. `search_restaurants` returns only seeded-open venues with at least one matching dish, sorted by restaurant rating then ID. It also accepts `cuisine`, `veg`, `min_rating`, `min_spice_level`, and `limit`. `get_menu` takes `restaurant_id`, and can repeat dish filters such as `veg` and `max_price`; a seeded-closed venue returns status `closed` without orderable dishes. `veg=true` means strictly vegetarian, and `veg=false` asks for egg or non-veg items, subject to the profile. Unmapped allergens return no candidates rather than assuming the dataset covers them. The synthetic dataset's tags are not real-world allergy guarantees.

Both tools accept `delivery_location: {"lat": ..., "lng": ...}` and `max_eta_minutes`. ETA is prep time plus a modeled travel time derived from straight-line distance, a 1.3 road factor, and a 20 km/h courier speed, rounded up. It is not live routing or a delivery promise. Without coordinates ETA is null; requesting an ETA cap without them returns `needs_delivery_location`. The seeded `is_open` flag is a test snapshot, not live availability.

Run the organizer-backed tests in addition to the basic transport and auth tests:

```sh
TWIGGY_ORGANIZER_DATASET=twiggy_genie_v1.zip python -m unittest discover -s tests -v
```

Without the variable, only organizer-specific tests are skipped. These catalogue checks are not the competition's 25-intent end-to-end evaluation.

## Cart and confirmation preview

- `add_to_cart` takes exact `dish_id`, optional `restaurant_id`, and `quantity` (defaults to 1). It increments existing quantities by default. Use `mode: "set"` to set an exact quantity, with zero removing the item. Limits are 20 units per item and 50 distinct lines.
- `view_cart` gives the authenticated user's cart and subtotal. The organizer data does not supply delivery fees or taxes; this slice does not invent them. It checks the whole cart against the profile's budget, not just the newly added item.
- `preview_order` checks the current catalogue and cart, returns a unique confirmation ID valid for five minutes, and flags when the subtotal is **over** ₹2,000. The future ordering step will need a second explicit confirmation in that case. An actual cart edit or a new preview invalidates the previous ID. IDs are bound to the evaluator and the prices and quantities that were previewed; a changed catalogue price forces a fresh preview. No confirmation is issued for an empty or blocked cart.

These tools do not submit or charge for orders. `place_order`, tracking, cancellation, the simulator, and natural-language confirmation are not implemented.

## Run all starter tests

```sh
python -m unittest discover -s tests -v
```

These use FastAPI's TestClient, a loopback Uvicorn server and temporary SQLite databases. They are not the competition's end-to-end intent evaluations.

## Checkout acceptance scaffold

The next-step tests and participant implementation notes are in [CHECKOUT_HANDOFF.md](CHECKOUT_HANDOFF.md). The tests are opt-in until checkout exists. They do not place orders and are not the official intent evaluation.

## AI assistance

An AI assistant drafted the evaluator auth, MCP transport, catalogue, cart and preview slices, their tests, the setup notes, and the checkout acceptance scaffold. Review and run the code yourself before including it in your entry. Record what you verified, changed, or rejected here; do not treat this note as evidence of participant review.
