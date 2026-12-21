# Twiggy Genie

This starter implements **evaluator identity only**, using FastAPI and SQLite. It does not implement normal signup/login, commerce, MCP, or Genie chat.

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

Each mint creates a new evaluator-only user and a random bearer token. The database stores the token's SHA-256 digest, not the bearer itself. Bearer tokens expire after 24 hours. `/api/me` resolves identity from the token, not from a user-supplied ID. The future MCP server will need to call the same resolver; it is not wired up in this starter. Add abuse controls and use HTTPS before exposing this endpoint publicly.

## Test

```sh
python -m unittest discover -s tests -v
```

These use FastAPI's TestClient and temporary SQLite databases. They are not the competition's end-to-end intent evaluations.

## AI assistance

An AI assistant drafted this isolated evaluator-auth starter, its tests, and setup notes. Review and run the code yourself before including it in your entry. Record what you verified, changed, or rejected here; do not treat this note as evidence of participant review.
