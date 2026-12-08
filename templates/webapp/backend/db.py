"""Ready SQLite helpers of the generated application. Not written by the agents.

    from backend.db import connect, execute, fetch_all, fetch_one, search_rows, update_row

    fetch_all(sql, params) -> list[dict]     every row as a dict
    fetch_one(sql, params) -> dict | None    the first row, or None
    execute(sql, params) -> int              INSERT: the new id; UPDATE/DELETE: changed rows
    search_rows(table, columns, search)      the list of one table, newest first; a search
                                             keeps the rows whose text columns contain it
    update_row(table, row_id, values)        changes the given columns of one row; the row
                                             after it, or None when there is no such row
    connect()                                a connection (foreign keys on), for several
                                             statements in one transaction (init_db)

The tests point DB_PATH at a file of their own before the app starts.
"""

import sqlite3
from contextlib import closing
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "app.db"


def connect() -> sqlite3.Connection:
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def fetch_all(sql: str, params: tuple = ()) -> list[dict]:
    with closing(connect()) as connection:
        return [dict(row) for row in connection.execute(sql, params)]


def fetch_one(sql: str, params: tuple = ()) -> dict | None:
    with closing(connect()) as connection:
        row = connection.execute(sql, params).fetchone()
        return dict(row) if row else None


def execute(sql: str, params: tuple = ()) -> int:
    with closing(connect()) as connection, connection:  # commit, then close
        cursor = connection.execute(sql, params)
        return cursor.lastrowid if sql.lstrip().upper().startswith("INSERT") else cursor.rowcount


def search_rows(table: str, columns: list[str], search: str | None = None,
                order: str = "id DESC") -> list[dict]:
    """Every row of one table; with a search, the rows where a text column contains it.

    Builds the SQL in the right order (SELECT, WHERE, ORDER BY), the part small models
    most often get wrong. table, columns and order are names from the code, never
    user input; the search itself is passed as a parameter.
    """
    sql, params = f"SELECT * FROM {table}", ()
    if search and columns:
        sql += " WHERE " + " OR ".join(f"{column} LIKE ?" for column in columns)
        params = tuple(f"%{search}%" for _ in columns)
    return fetch_all(f"{sql} ORDER BY {order}", params)


def update_row(table: str, row_id: int, values: dict) -> dict | None:
    """Change the given columns of one row (a None value is left as it is).

    The row after the change, or None when the table has no row with that id. Builds
    "UPDATE <table> SET a = ?, b = ? WHERE id = ?", which small models kept writing as
    "SET a, b VALUES (...)" (trials 4 and 7 of 8 December). table and the keys of
    values are names from the code; the values are passed as parameters.
    """
    changes = {column: value for column, value in values.items() if value is not None}
    if changes:
        sets = ", ".join(f"{column} = ?" for column in changes)
        execute(f"UPDATE {table} SET {sets} WHERE id = ?", (*changes.values(), row_id))
    return fetch_one(f"SELECT * FROM {table} WHERE id = ?", (row_id,))
