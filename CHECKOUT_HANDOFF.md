# Checkout verification

The original checkout handoff has been implemented. See [Architecture](ARCHITECTURE.md) for confirmation, expiry, concurrency and cancellation behavior. See [README](README.md) for the dataset and evaluation commands.

With TWIGGY_ORGANIZER_DATASET pointing to the organizer archive, run:

~~~sh
python -m unittest tests.test_checkout_acceptance tests.test_genie -v
~~~

The checkout suite connects the official MCP client over loopback. The web tests cover account rotation, cart changes, two approvals, group contributions and an injected venue. All orders are simulated.
