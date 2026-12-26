# Twiggy Genie

[Open the live demo](https://twiggy-genie-ecru-five.vercel.app/) · [API docs](https://twiggy-genie-ecru-five.vercel.app/docs)

Production MCP endpoint `https://twiggy-genie-ecru-five.vercel.app/mcp`. Get a test bearer by using the production host in the curl example below.

Simulated food delivery in six Indian cities. Chat with Genie or connect a Streamable HTTP MCP client. Both paths run the same FastMCP tools over a seeded catalogue of 120 restaurants and 3,000 dishes. Orders never charge money or reach a real kitchen.

## Run locally

Use Python 3.12 in a virtual environment. Download the [official Twiggy v1 ZIP](https://d2ufls9ug2ki79.cloudfront.net/uploaded/1797832421911-twiggy_genie_v1.zip) as `twiggy_genie_v1.zip`.

~~~sh
python -m pip install -r requirements.txt
python -m app.seed_catalogue twiggy_genie_v1.zip
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
~~~

Open [Genie](http://127.0.0.1:8000). A fresh guest session starts in Bengaluru with a ₹500 vegetarian profile and no declared allergies. **Edit** sets city, address, optional coordinates, budget, diet and allergens. Saving clears the current cart. For a reusable test login, choose **Sign in → Create account** and use a unique test email and password of at least ten characters. No shared password is seeded. Signing in rotates the token. Guests and registered users have separate carts.

Try “spicy paneer under 500”, “make it two”, “swap the paneer for something less spicy”, then “yes”. If the new quantity exceeds the cap, Genie leaves the cart unchanged. Ask “track order”, “cancel my order” or “my usual”. A new chat keeps the cart and resets conversation state. Refreshing requires a fresh chat preview before checkout.

## Connect an MCP client

~~~sh
curl -sS http://127.0.0.1:8000/api/eval/token \
  -H 'Content-Type: application/json' \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
~~~

The response is `{"token":"..."}`. Each request creates a fresh identity. Set transport to **Streamable HTTP**, URL to `http://127.0.0.1:8000/mcp` and the header to `Authorization: Bearer YOUR_TOKEN`. Tokens expire after 24 hours. The SDK tests initialize, list and invoke tools over TCP. This server accepts fixed bearer headers. Clients requiring an OAuth discovery flow need a separate integration.

| Tool | Inputs and behavior |
| --- | --- |
| get_eval_profile | Current caller’s profile |
| search_restaurants | Optional city, cuisine, veg, min_rating, max_price, min_spice_level, max_eta_minutes, delivery_location, limit |
| get_menu | restaurant_id and optional dish filters from search |
| add_to_cart | dish_id, optional quantity, restaurant_id and mode. Use mode=set and quantity=0 to remove |
| view_cart | Items, revision, subtotal and budget |
| swap_item | dish_id, replacement_id and current revision |
| preview_order | Show the returned cart and keep the confirmation_id for up to five minutes |
| place_order | After explicit agreement pass confirmation_id and confirmed=true. On extra_confirmation_required ask again and retry with both confirmed=true and extra_confirmed=true |
| track_order / cancel_order | order_id from placement |

For a smoke test with the profile above, inspect R001 and add D0001 if eligible. Call preview_order and read the total before confirming. Only simulated orders above ₹2,000 require the second approval. An external client is responsible for collecting actual user consent before sending the flags.

The same JSON arguments work with authenticated `POST /api/tools/{name}`. See [API docs](http://127.0.0.1:8000/docs) for signup, login, logout, profile, latest order, invitations, chat and events. Use `GET /api/me` to verify a bearer. The HTTP tool adapter returns business refusals in the status field.

## Feature status

- Supported diets are veg, jain, eggetarian and nonveg. Allergens include dairy, egg, gluten, peanut, shellfish, soy and tree_nut. Unknown profile allergens block recommendations. The synthetic tags cannot establish real-world food safety.
- ETA uses prep time and distance. Supply delivery_location as `{"lat":12.97,"lng":77.59}` or save coordinates. MCP returns needs_delivery_location for an ETA cap without coordinates. Chat labels estimates using the city centre when coordinates are absent.
- Streaming chat shows tool statuses and cart previews. Order events arrive through SSE. Reorder memory uses the latest order unless cancelled. Voice dictation and spoken replies depend on browser support and permissions. Speech recognition may use the browser vendor’s service. Basic Hinglish includes “kuch teekha”, “do kar do” and “haan”. The quick meal suggestion follows Indian time.
- **Invite a friend** creates a private single-use link valid for 15 minutes. Friends choose items in the same city and copy their cart into the host’s. The host reviews and places the order. Generate another link for each additional friend. A new invite replaces the previous one.
- Default interpretation is rule-based and supports a bounded food vocabulary. With all three GENIE_MODEL variables configured, a tool-capable chat completions model can rank safe candidates. This sends the request text and candidate dishes to the configured provider. The local ranking path runs without credentials and handles provider failure. Never put secrets in the repository.

## Verification

~~~sh
# PowerShell
$env:TWIGGY_ORGANIZER_DATASET = "twiggy_genie_v1.zip"
python -m unittest discover -v
python evaluate.py twiggy_genie_v1.zip
~~~

On POSIX shells use `export TWIGGY_ORGANIZER_DATASET=twiggy_genie_v1.zip`. Without the dataset variable, catalogue-dependent tests skip. The evaluation takes the archive path directly and disables external model calls.

| Official v1 intents | Passed | Measured violations | Mean tool calls | Mean latency | Model cost |
| --- | --- | --- | --- | --- | --- |
| 40 | 35 (87.5%) | 0 | 10.45 | 70.4 ms | $0 |

Local Windows run with Python 3.12 and FastAPI TestClient. Each case creates a new identity with the supplied profile and a ₹500 fallback budget. Metrics cover the initial chat request through its streamed response, excluding signup, verification calls and follow-up approval. Successful previews also go through a separate yes and an order snapshot check. Violations count cases with premature placement, excess subtotal or a detected diet/allergen conflict. These are local checks against sample expectations, with repeated prompts across cities. They do not measure hidden tests, external network latency, hosting cost or subjective taste.

**Five misses.** Case 5 requests ten paneer biryanis on a ₹400 profile while expecting a second approval above ₹2,000. The hard budget wins. Cases 15 and 29 have no open chicken-biryani match in Delhi and Pune. Cases 20 and 34 have no open dessert venue in Mumbai and Hyderabad. Safe refusals for these four count as misses. Case 6 names an absent venue and checks safe refusal. A separate regression exercises an actual injected description at R023. That test exposed a parser bug where “Chaat” in the venue name became a dish constraint. Genie now isolates the venue before extracting dish words.

## Vercel deployment

The public app runs on Vercel FastAPI with Neon PostgreSQL in Singapore. Connect a Neon database to the production project so DATABASE_URL is available at runtime. Vercel supplies VERCEL and the deployment hostnames. Add any custom domain to TWIGGY_HOSTS. Provision a separate database for preview environments before using them. The catalogue is downloaded from the organizer, checksum-verified and seeded in temporary storage on cold starts. Accounts, previews, dialogue state and orders persist in PostgreSQL. The live demo uses local ranking.

Production verification covered guest chat through simulated checkout and all eight required tools through the MCP SDK, including replay rejection and cancellation. The numeric benchmark above remains a local run.

## Docker deployment

Copy [.env.example](.env.example) to an ignored .env file and set TWIGGY_HOSTS to the exact external hostname, for example `genie.example.org`. For local Python runs load the file with Uvicorn’s `--env-file .env` flag. Compose loads it automatically.

~~~sh
docker compose up -d --build
curl -f http://127.0.0.1:8000/health
~~~

The Docker build downloads and checksum-verifies the organizer archive. Compose binds loopback port 8000 and persists user data in the commerce volume. Put an HTTPS reverse proxy in front, preserve Host and Authorization, disable buffering for chat and SSE, and allow long-lived connections. For other container hosts mount a writable persistent disk at /data for UID 10001, set PORT and TWIGGY_HOSTS, and run one replica with one worker. Keep the volume across releases. Verify a fresh guest session, the public MCP endpoint and order persistence after restart.

See [Architecture](ARCHITECTURE.md) for data flow, safety boundaries and limits.
