# Architecture

~~~mermaid
flowchart LR
    Browser[Genie browser] -->|Bearer and JSON| Web[FastAPI web routes]
    Web -->|NDJSON and order SSE| Browser
    Web --> Policy[Dialogue policy]
    Policy -->|Filtered dish IDs only| Rank[Optional model ranking]
    Policy -->|In-process call_tool| Tools[FastMCP registry]
    Client[External MCP client] -->|Streamable HTTP /mcp| Auth[Bearer verifier]
    Auth --> Tools
    Web -->|Commerce adapter| Tools
    Tools --> Commerce[Catalogue, carts and orders]
    Commerce --> Cat[(Read-only catalogue)]
    Commerce --> State[(Neon PostgreSQL or local SQLite)]
    Web -->|Accounts and group links| State
~~~

## Identity and trust

FastAPI and MCP resolve the same 24-hour bearer digest to a server-side profile. Signup salts passwords with 16 random bytes and derives a scrypt hash. Login replaces the previous token. The browser uses tab-local session storage and inserts dynamic text through textContent. External clients supply their own bearer. The web adapter sets a request-local identity around the SDK call and resets it in a finally block. Neither route accepts a caller-selected cart owner.

The importer reads only allowlisted fields. Restaurant descriptions never reach search results, the ranker or chat. Dish eligibility depends on the city, seeded open flag, diet, allergen tags and profile budget. An egg dish implies the egg allergen. Unknown profile tags fail closed. Budget is a hard subtotal limit. Search can further narrow the per-unit price. Chat divides the remaining cap by requested portions. No delivery fee or tax is assumed.

## Data model

| Store | Keys and purpose |
| --- | --- |
| restaurants, dishes | Organizer IDs and restaurant foreign key, structured eligibility fields, coordinates and prices |
| eval_users, eval_tokens | One profile and at most one current token digest per user, including ordinary accounts |
| accounts | User ID, unique email, password salt and hash, address and optional coordinates. Guest edits can have null credentials |
| cart_lines, cart_revisions | Quantity per user and dish, monotonically increasing cart revision |
| cart_previews, approvals | One active digest per user plus revision, price fingerprint, expiry and high-value approval digest |
| orders | ID, owner, immutable priced snapshot, address, placement time and terminal cancellation flag |
| invites | One expiring, single-use capability digest per host |

Hosted commerce uses Neon through a psycopg connection pool. A PostgreSQL transaction advisory lock serializes writes across instances and repeatable-read transactions give readers a consistent snapshot. This favors correctness at demo scale and limits write throughput. The dialogue table stores per-user conversation state, including the short-lived pending confirmation, across serverless invocations. Only the organizer catalogue is cached in temporary storage.

The catalogue is a separate SQLite file rebuilt from the ZIP. Keep it immutable while serving. The commerce database persists independently. SQLite serializes writers with BEGIN IMMEDIATE for cart mutations, contributions and checkout. A cart can contain items from several open venues in the same city. Travel estimates apply per dish. ETA equals prep minutes plus rounded-up travel at 20 km/h along 1.3 times the great-circle distance. The simulator uses an accelerated clock independent of ETA.

## Ordering and consent

1. A request with no usable dish, cuisine, preference or prior target triggers a question. Otherwise Genie calls view_cart, search_restaurants and get_menu and ranks eligible matches. Optional model output is restricted to an existing candidate ID. A failed model call falls back to local ranking.
2. Quantity edits reuse an existing line. A swap checks the cart revision and validates the full replacement before writing. Group links travel in a URL fragment. A contribution copies the guest cart in one transaction after checking both profiles and consumes the invite. No host token, address or other items are disclosed to guests.
3. preview_order re-prices and stores a digest of a random ID for five minutes. The preview fingerprints line IDs, venues, quantities and prices. Actual edits, a new preview or profile changes invalidate earlier consent. Chat keeps its pending ID in memory and accepts affirmative turns only after showing a preview.
4. place_order verifies ownership, expiry, revision, fresh prices and current eligibility under the write lock. Above ₹2,000 the first call records approval and returns extra_confirmation_required even if both booleans are set. A second call must supply both flags for the same digest. Successful placement saves the snapshot, clears the cart and consumes the proof atomically. Retries cannot duplicate the order.
5. track_order derives PLACED, ACCEPTED, PREPARING, OUT_FOR_DELIVERY and DELIVERED at 0, 60, 120, 180 and 240 seconds. Cancellation is permitted only before 120 seconds. CANCELLED is terminal. The SSE handler checks every three seconds and sends changes until terminal.

## Operating limits

- Local SQLite mode uses a single process and persistent local disk. The last 2,048 chat sessions, pending chat approvals and per-IP throttles are in memory. A restart preserves accounts, carts, orders and the simulated clock. Start a fresh preview in chat after restart.
- The in-process SDK call avoids a loopback HTTP hop. Separate SDK transport tests exercise the actual remote protocol, origin checks and bearer enforcement.
- Catalogue search fans out to multiple menus to find the best match. This is practical at 20 venues per city. A larger catalogue would benefit from indexed dish-level retrieval. At higher traffic use per-cart locking and distributed rate limits. The deployed rate limits are per instance.
- A synthetic demo cannot verify real kitchen safety or human intent in a third-party client. Use HTTPS, protect provider credentials and set public ingress limits. Use test addresses and periodically expire demo data. No payments, courier dispatch or geocoding are connected.
