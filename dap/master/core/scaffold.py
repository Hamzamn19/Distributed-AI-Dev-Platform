"""Deterministic scaffold generated from the build contract.

Owner: Baran - master core.

Before the first task of a run, the master writes the parts of
backend/database.py and backend/main.py that follow from the brief alone:
the CREATE TABLE statements, the five CRUD functions of every table and the
CRUD routes with their request models. The workers then only add what the
requirement adds on top: sample data, business rules, action routes and the
dashboard. A model that is handed a working skeleton writes far fewer wrong
names than one that must invent the whole file (the deterministic-template
plus LLM-holes pattern: the contract is the template, the rules are the holes).

    apply(project_id, brief) -> list of written paths

A file is scaffolded only while it is still the untouched template: once a
worker has written functions or routes there, the scaffold never overwrites
it, so a re-run of a project keeps the workers' work.
"""

import logging

from dap.master.core import integrator
from dap.master.core.plan import parse_field, table_ddl

logger = logging.getLogger(__name__)

MARKER = "# --- generated from the build contract ---"
DATABASE = "backend/database.py"
MAIN = "backend/main.py"

_PY_TYPES = {"int": "int", "real": "float", "text": "str", "date": "str",
             "timestamp": "str", "bool": "bool"}


def singular(name: str) -> str:
    """The function-name stem of a table: books -> book, categories -> category."""
    if name.endswith("ies") and len(name) > 3:
        return name[:-3] + "y"
    if name.endswith("ses"):
        return name[:-2]
    if name.endswith("s") and not name.endswith("ss"):
        return name[:-1]
    return name


def pascal(name: str) -> str:
    """BookIn style class stem of a table name."""
    return "".join(part.capitalize() for part in singular(name).split("_") if part)


def _typed_fields(record: dict) -> list[tuple[str, str]]:
    """(name, type) of the record's fields, id first when the brief has none."""
    fields = []
    for spec in record.get("fields") or []:
        name, kind, _constraint = parse_field(str(spec))
        if name and all(name != taken for taken, _ in fields):
            fields.append((name, kind))
    if all(name != "id" for name, _ in fields):
        fields.insert(0, ("id", "int"))
    return fields


def _records(brief: dict) -> list[dict]:
    return [record for record in (brief or {}).get("records") or []
            if isinstance(record, dict) and record.get("name")]


def database_scaffold(template: str, records: list[dict]) -> str:
    """The template header, then init_db() and the CRUD functions of the contract."""
    head = template.split("def init_db()")[0].rstrip() + "\n\n\n"
    known = {record["name"] for record in records}
    lines = [MARKER,
             f"# Tables and CRUD generated from the build contract "
             f"({', '.join(record['name'] for record in records)}).",
             "# Keep these functions; the database tasks add the business rules below.",
             "",
             "def init_db() -> None:",
             '    """Create the tables of the build contract. Safe to run more than once."""']
    for record in records:
        lines.append(f"    execute({table_ddl(record, known)!r})")
    lines.append("    # Sample data: the database schema task adds 3 to 5 rows to every "
                 "empty table here.")
    for record in records:
        lines.append("")
        lines.extend(_crud_lines(record))
    lines.append("")
    lines.append("# --- business functions below: the database tasks add the rules and "
                 "actions here ---")
    return head + "\n".join(lines) + "\n"


def _crud_lines(record: dict) -> list[str]:
    """list_/get_/add_/update_/delete_ of one table, over the template helpers."""
    table = record["name"]
    stem = singular(table)
    fields = [(name, kind) for name, kind in _typed_fields(record) if name != "id"]
    # The search filters on every column, not only the text ones: a table whose
    # fields are all numbers (order_items) must still answer an empty list for a
    # search that matches nothing instead of every record (SQLite LIKE converts
    # the numbers to text). With no columns at all search_rows ignores the search.
    text_columns = [name for name, _kind in fields]
    params = ", ".join(f"{name}: {_PY_TYPES[kind]} | None = None" for name, kind in fields)
    values = "{" + ", ".join(f'"{name}": {name}' for name, _ in fields) + "}"
    kept = f"{{key: value for key, value in {values}.items() if value is not None}}"
    return [
        f"def list_{table}(search: str | None = None) -> list[dict]:",
        f"    return search_rows({table!r}, {text_columns!r}, search)",
        "",
        f"def get_{stem}({stem}_id: int) -> dict | None:",
        f"    return fetch_one(\"SELECT * FROM {table} WHERE id = ?\", ({stem}_id,))",
        "",
        f"def add_{stem}({params}) -> dict:" if params else f"def add_{stem}() -> dict:",
        f"    return insert_row({table!r}, {kept})",
        "",
        (f"def update_{stem}({stem}_id: int, {params}) -> dict | None:"
         if params else f"def update_{stem}({stem}_id: int) -> dict | None:"),
        f"    return update_row({table!r}, {stem}_id, {kept})",
        "",
        f"def delete_{stem}({stem}_id: int) -> bool:",
        f"    return bool(execute(\"DELETE FROM {table} WHERE id = ?\", ({stem}_id,)))",
    ]


def main_scaffold(template: str, records: list[dict]) -> str:
    """The template head, then the request models and CRUD routes of the contract."""
    head = template.split("# --- write below this line ---")[0]
    head += "# --- write below this line ---\n"
    mount = next((line for line in template.splitlines() if line.startswith("app.mount(")),
                 'app.mount("/", StaticFiles(directory=Path(__file__).resolve().parent.parent / "frontend", html=True))')
    lines = [MARKER,
             "# Generated from the build contract: the CRUD routes of every table.",
             "# The backend tasks add the action routes, GET /api/stats and validation."]
    for record in records:
        lines.append("")
        lines.extend(_route_lines(record))
    lines.append("")
    lines.append("# --- action routes and GET /api/stats: written by the backend tasks below ---")
    lines.append("")
    lines.append(mount)
    return head + "\n".join(lines) + "\n"


def _route_lines(record: dict) -> list[str]:
    """One <Thing>In model and the five CRUD routes of one table."""
    table = record["name"]
    stem = singular(table)
    model = f"{pascal(table)}In"
    fields = [(name, kind) for name, kind in _typed_fields(record) if name != "id"]
    lines = [f"class {model}(BaseModel):"]
    if fields:
        lines += [f"    {name}: {_PY_TYPES[kind]} | None = None" for name, kind in fields]
    else:
        lines.append("    pass")
    kwargs = ", ".join(f"{name}=body.{name}" for name, _ in fields)
    lines += [
        "",
        f'@app.get("/api/{table}")',
        f"def list_{table}(search: str | None = None):",
        f"    return database.list_{table}(search)",
        "",
        f'@app.get("/api/{table}/{{id}}")',
        f"def get_{stem}(id: int):",
        f"    return found(database.get_{stem}(id), {pascal(table)!r})",
        "",
        f'@app.post("/api/{table}", status_code=201)',
        f"def create_{stem}(body: {model}):",
        f"    return database.add_{stem}({kwargs})",
        "",
        f'@app.put("/api/{table}/{{id}}")',
        f"def update_{stem}(id: int, body: {model}):",
        f"    return found(database.update_{stem}(id{', ' if kwargs else ''}{kwargs}), {pascal(table)!r})",
        "",
        f'@app.delete("/api/{table}/{{id}}", status_code=204)',
        f"def delete_{stem}(id: int):",
        f"    found(database.delete_{stem}(id), {pascal(table)!r})",
    ]
    return lines


def _already_worked(path: str, text: str) -> bool:
    """Real code of a worker in the file (the template only shows it in comments)."""
    lines = [line.strip() for line in text.splitlines()]
    if path == DATABASE:
        return any(line.startswith("def list_") and "<things>" not in line for line in lines)
    return any(line.startswith(("@app.get(", "@app.post(", "@app.put(",
                                "@app.patch(", "@app.delete(")) for line in lines)


def apply(project_id: str, brief: dict) -> list[str]:
    """Write the scaffold files of a project that has no worker work in them yet."""
    records = _records(brief)
    if not records:
        return []
    folder = integrator.project_dir(project_id)
    written = []
    for path, generate in ((DATABASE, database_scaffold), (MAIN, main_scaffold)):
        target = folder / path
        template_file = integrator.TEMPLATE_DIR / path
        if not target.is_file() or not template_file.is_file():
            continue
        current = target.read_text(encoding="utf-8")
        if MARKER in current or _already_worked(path, current):
            continue  # already scaffolded, or a worker wrote this file already
        content = generate(template_file.read_text(encoding="utf-8"), records)
        integrator.commit_master_file(
            project_id, path, content,
            f"Scaffold from the build contract: {path} "
            f"({', '.join(record['name'] for record in records)})")
        logger.info("Scaffolded %s of project %s from the build contract", path, project_id)
        written.append(path)
    return written
