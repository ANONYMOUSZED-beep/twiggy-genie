"""Shared transactions for local SQLite and hosted Neon PostgreSQL."""

import os
import sqlite3
from contextlib import closing, contextmanager
from functools import lru_cache


def hosted():
    return bool(os.getenv("VERCEL") or os.getenv("TWIGGY_POSTGRES"))


@lru_cache(maxsize=1)
def pool():
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    return ConnectionPool(
        os.environ["DATABASE_URL"],
        min_size=0,
        max_size=5,
        timeout=20,
        kwargs={"row_factory": dict_row, "prepare_threshold": None, "connect_timeout": 10},
        check=ConnectionPool.check_connection,
    )


class Postgres:
    """Adapt the application's static SQL placeholders and schema to PostgreSQL."""

    def __init__(self, connection):
        self.connection = connection

    def execute(self, query, params=()):
        return self.connection.execute(query.replace("?", "%s"), params)

    def executemany(self, query, params):
        with self.connection.cursor() as cursor:
            cursor.executemany(query.replace("?", "%s"), params)

    def executescript(self, script):
        for statement in script.replace(" BLOB", " BYTEA").replace(" REAL", " DOUBLE PRECISION").split(";"):
            if statement.strip():
                self.connection.execute(statement)


@contextmanager
def transaction(path, *, write=True):
    if hosted():
        import psycopg

        try:
            with pool().connection() as connection:
                if write:
                    # Preserve SQLite's single-writer semantics across function instances.
                    connection.execute("SELECT pg_advisory_xact_lock(7712231)")
                else:
                    connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                yield Postgres(connection)
        except psycopg.IntegrityError as exc:
            raise sqlite3.IntegrityError from exc
        return
    with closing(sqlite3.connect(path, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        with db:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
