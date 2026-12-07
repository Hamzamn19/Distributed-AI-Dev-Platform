"""Storage of the generated application: SQLite through Python's sqlite3 module only.

Filled by: the DATABASE task.
Relied on by: backend/main.py imports this module as `from backend import database`.

Rules every agent follows (<thing> is a record name of the requirement, <things> its plural):
- Keep the import line and the signature of init_db(). Use the ready helpers of
  backend/db.py; do not write them again. Each opens its own connection:
      fetch_all(sql, params=()) -> list[dict]
      fetch_one(sql, params=()) -> dict | None
      execute(sql, params=()) -> int        INSERT: the new id; UPDATE/DELETE: changed rows
- init_db() creates every table with CREATE TABLE IF NOT EXISTS and may run any number
  of times: sample data only when the table is empty (or INSERT OR IGNORE).
  Add 3 to 5 realistic sample records per table, so the app is not empty at first start.
  Sample data must leave the app usable: when a rule limits something (an occupied
  table, a suspended member, a book with no copies, a loan limit), do not make every
  record hit the limit - keep at least one free table, one member who can borrow, one
  available dish - or the first form of the page answers 400 on a fresh database.
- Every table has an INTEGER PRIMARY KEY AUTOINCREMENT column named "id"; links between
  tables are <thing>_id INTEGER REFERENCES <things>(id); use NOT NULL, UNIQUE, CHECK
  and DEFAULT where the requirement implies them; dates as ISO text (YYYY-MM-DD).
- For EVERY table write all five functions, with exactly these names:
      list_<things>(search: str | None = None) -> list[dict]   newest first; search filters text columns
      get_<thing>(<thing>_id: int) -> dict | None
      add_<thing>(<field>, <field>, ...) -> dict                the new record, with its "id"
      update_<thing>(<thing>_id: int, <field>, ...) -> dict | None   None when missing
      delete_<thing>(<thing>_id: int) -> bool                   False when missing
  Records are dicts whose keys are the column names; a list may add the name of a linked
  record (JOIN), for example "customer_name".
- Business rules of the requirement (limits, states, dates, stock, duplicates) are checked
  here and raise ValueError("short English message"); the API turns it into HTTP 400.
  Actions of the requirement (for example complete_<thing>, assign_<thing>) are functions too.
- delete_<thing> undoes what add_<thing> did (frees a table, gives a copy back, ...) or
  raises ValueError while the record still matters (an active loan): a plain DELETE that
  leaves the app in a state its own rules forbid is wrong.
"""

from backend.db import connect, execute, fetch_all, fetch_one


def init_db() -> None:
    """Create the tables of the application and add sample data to empty tables."""
    # Call execute() directly, one complete statement at a time (it opens its own
    # connection; never write `with connect()` around the tables of init_db):
    #     execute(
    #         "CREATE TABLE IF NOT EXISTS <things> ("
    #         "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    #         "name TEXT NOT NULL, "
    #         "status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done')))"
    #     )
    # The last column ends with `)"`: the bracket of CREATE TABLE, then the quote.
    # A missing bracket is the most common error: sqlite3 answers "incomplete input".
    # Then the sample data, one table at a time:
    #     if not fetch_one("SELECT id FROM <things> LIMIT 1"):
    #         execute("INSERT INTO <things> (<field>, ...) VALUES (?, ...)", (<value>, ...))


# list_<things>, get_<thing>, add_<thing>, update_<thing>, delete_<thing> for every table,
# then the functions of the business rules and actions. A list with its search, for
# example (in SQL, WHERE comes before ORDER BY):
#     def list_<things>(search: str | None = None) -> list[dict]:
#         sql, params = "SELECT * FROM <things>", ()
#         if search:
#             sql += " WHERE <text column> LIKE ? OR <other text column> LIKE ?"
#             params = (f"%{search}%", f"%{search}%")
#         return fetch_all(sql + " ORDER BY id DESC", params)
