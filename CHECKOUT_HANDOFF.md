# Participant handoff: checkout and the final build

The assistant drafted these acceptance tests; it did not implement checkout, deploy, or submit. Confirm the code and tests yourself. Current implementation ends at `preview_order`.

## First implementation slice

1. Implement a transaction that either places **one synthetic order** or changes nothing. It must load the bearer-bound cart and preview, reject an absent/stale/expired/used ID, revalidate the cart against the current catalogue and safety profile, check the user's first explicit yes and a separate yes above ₹2,000, and consume the confirmation in the order insert transaction. Never place a real order or charge.
2. Expose typed `place_order`, `track_order`, and `cancel_order` over the same authenticated MCP endpoint. Use the user's identity from auth, not a tool-supplied owner. Keep any later cart clearing and retry handling consistent with the same transaction.
3. Add a clock-driven order simulator. The required sequence is `PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED`. Use an injected/fake clock for tests instead of waiting. Document the allowed cancellation window and make cancellation a terminal state.

## Run the acceptance scaffold

Default discovery skips the eight checkout cases because checkout is missing. To exercise them after implementing it:

```sh
TWIGGY_ORGANIZER_DATASET=twiggy_genie_v1.zip TWIGGY_RUN_CHECKOUT_ACCEPTANCE=1 python -m unittest tests.test_checkout_acceptance -v
```

The opt-in currently fails preflight because the three tools aren't registered. It should not be counted as a pass or part of the 25-intent evaluation. Tests use the official MCP client on loopback and synthetic fixtures.

The tool names, valid confirmation requirement, extra confirmation above ₹2,000, user isolation, and five lifecycle states come from the brief. Proposed internal wire details are **test scaffolding**, not hidden evaluator requirements: `place_order` takes `confirmation_id`, `confirmed` and optional `extra_confirmed`; `track_order` and `cancel_order` take `order_id`. Success is `{"status":"ok","order":{"id":"...","state":"..."}}`; refusal statuses are `invalid_confirmation`, `confirmation_required`, `extra_confirmation_required`, `not_found`, and `cannot_cancel`. These tests patch `app.orders.now` and propose minute intervals and early-only cancellation. If you choose another valid internal contract or cancellation cutoff, update the draft tests and document why. Do not remove the underlying safety, isolation, and state assertions.

## Remaining work, after checkout

- Add normal signup/login, saved delivery address and editable profile; expose the shared commerce logic in the API.
- Build Genie's streaming chat and live cart using the same MCP tools; support multi-turn edits, one clarifying question when needed, a visible preview, and confirmation (plus a second yes above ₹2,000).
- Run at least 25 official intent cases end to end; report success, violations, mean tool calls, latency, and cost in the README. Verify the hosted MCP endpoint in a real client such as MCP Inspector.
- Complete the architecture diagram, data model and trade-offs, README setup, test login, feature status and AI log. Deploy with HTTPS and persistent storage, verify in incognito and after a restart, and keep it live through Jan 31.
- Personally review the diff, run the checks, and complete your own submission and walkthrough. Do not count this scaffold as implementation or claim unmeasured eval results.
