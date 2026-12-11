"""The deterministic scaffold: the build contract becomes working skeleton files.

scaffold.database_scaffold / main_scaffold generate the DDL, the CRUD functions
and the CRUD routes of every contract record over the template helpers;
scaffold.apply writes them into a project folder only while the files are still
the untouched template (a worker's own work is never overwritten).
"""

import subprocess
import sys
from pathlib import Path

from dap.master.core import integrator, scaffold
from dap.master.core.plan import normalize_brief

ROOT = Path(__file__).parent.parent
TEMPLATE = ROOT / "templates" / "webapp"

BRIEF = normalize_brief({
    "records": [
        {"name": "customers", "fields": [
            {"name": "id", "type": "int"},
            {"name": "name", "type": "text", "constraint": "NOT NULL"}]},
        {"name": "orders", "fields": [
            {"name": "id", "type": "int"},
            {"name": "customer_id", "type": "int"},
            {"name": "total", "type": "real", "constraint": "CHECK (total > 0)"},
            {"name": "status", "type": "text", "constraint": "NOT NULL DEFAULT 'open'"}]},
        {"name": "parcels", "fields": [
            {"name": "id", "type": "int"},
            {"name": "weight", "type": "int"}]},
    ],
    "endpoints": [],
})


def test_singular_and_pascal():
    assert scaffold.singular("books") == "book"
    assert scaffold.singular("categories") == "category"
    assert scaffold.singular("statuses") == "status"
    assert scaffold.singular("order_items") == "order_item"
    assert scaffold.pascal("order_items") == "OrderItem"
    assert scaffold.pascal("books") == "Book"


def test_generated_files_run_crud_and_http(tmp_path):
    (tmp_path / "backend").mkdir()
    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend" / "index.html").write_text("<html></html>", encoding="utf-8")
    (tmp_path / "backend" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "backend" / "db.py").write_text(
        (TEMPLATE / "backend" / "db.py").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "backend" / "database.py").write_text(
        scaffold.database_scaffold(
            (TEMPLATE / "backend" / "database.py").read_text(encoding="utf-8"),
            BRIEF["records"]), encoding="utf-8")
    (tmp_path / "backend" / "main.py").write_text(
        scaffold.main_scaffold(
            (TEMPLATE / "backend" / "main.py").read_text(encoding="utf-8"),
            BRIEF["records"]), encoding="utf-8")
    script = (
        "from backend import database\n"
        "database.init_db(); database.init_db()\n"
        "ada = database.add_customer(name='Ada')\n"
        "assert ada['name'] == 'Ada', ada\n"
        "order = database.add_order(customer_id=ada['id'], total=12.5)\n"
        "assert order['status'] == 'open', order\n"
        "assert database.list_customers(search='Ad') == [ada]\n"
        "assert database.list_customers(search='zzz-nomatch') == []\n"
        "database.add_parcel(weight=3)\n"
        "assert database.list_parcels(search='zzz-nomatch') == [], database.list_parcels()\n"
        "assert database.get_order(order['id'])['total'] == 12.5\n"
        "from backend.main import app\n"
        "from fastapi.testclient import TestClient\n"
        "client = TestClient(app)\n"
        "reply = client.get('/api/orders')\n"
        "assert reply.status_code == 200 and reply.json() == [order], reply.text\n"
        "reply = client.post('/api/customers', json={'name': 'Bo'})\n"
        "assert reply.status_code == 201, reply.text\n"
        "assert client.delete(f\"/api/orders/{order['id']}\").status_code == 204\n"
        "print('SMOKE OK')\n"
    )
    result = subprocess.run([sys.executable, "-c", script], cwd=tmp_path,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "SMOKE OK" in result.stdout


def test_apply_never_overwrites_a_workers_file(tmp_path, monkeypatch):
    monkeypatch.setattr(integrator, "WORKSPACE_ROOT", tmp_path)
    folder = integrator.project_dir("project-1")
    (folder / "backend").mkdir(parents=True)
    (folder / "frontend").mkdir()
    worker_database = "def list_customers(search=None):\n    return []\n"
    (folder / "backend" / "database.py").write_text(worker_database, encoding="utf-8")
    (folder / "backend" / "main.py").write_text(
        (TEMPLATE / "backend" / "main.py").read_text(encoding="utf-8"), encoding="utf-8")

    written = scaffold.apply("project-1", BRIEF)

    assert written == ["backend/main.py"]
    assert (folder / "backend" / "database.py").read_text(encoding="utf-8") == worker_database
    assert scaffold.MARKER in (folder / "backend" / "main.py").read_text(encoding="utf-8")
    # A second run scaffolds nothing more.
    assert scaffold.apply("project-1", BRIEF) == []


def test_http_probe_accepts_the_bare_list_of_a_standard_route(tmp_path):
    # Regression: the probe demanded the envelope object of a contract endpoint
    # that is the standard list route, while the backend sheet demanded the
    # bare list of the same route - a worker could not pass both.
    import json as _json

    from dap.worker import executor as _executor

    (tmp_path / "backend").mkdir()
    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend" / "index.html").write_text("<html></html>", encoding="utf-8")
    (tmp_path / "backend" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "backend" / "db.py").write_text(
        (TEMPLATE / "backend" / "db.py").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "backend" / "database.py").write_text(
        scaffold.database_scaffold(
            (TEMPLATE / "backend" / "database.py").read_text(encoding="utf-8"),
            BRIEF["records"]), encoding="utf-8")
    (tmp_path / "backend" / "main.py").write_text(
        scaffold.main_scaffold(
            (TEMPLATE / "backend" / "main.py").read_text(encoding="utf-8"),
            BRIEF["records"]), encoding="utf-8")
    contract = {"records": {"customers": ["id", "name"]}, "error_format": "",
                "endpoints": [{"method": "GET", "path": "/api/customers",
                               "response": '{"count": 1, "customers": [...]}',
                               "example": ""}]}
    script = _executor._CHECK_HTTP_PROBE.replace(
        "__DAP_CONTRACT_JSON__", repr(_json.dumps(contract)))
    result = subprocess.run([sys.executable, "-c", script], cwd=tmp_path,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr + result.stdout
    assert "http probe ok" in result.stdout


def test_apply_without_records_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(integrator, "WORKSPACE_ROOT", tmp_path)
    assert scaffold.apply("project-2", {"records": []}) == []
    assert scaffold.apply("project-2", {}) == []
