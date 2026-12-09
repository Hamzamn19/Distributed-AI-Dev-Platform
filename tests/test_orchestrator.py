"""Orchestrator, integrator and the run/results/files endpoints, with a fake A2A client."""

import subprocess
import threading
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from dap.master.a2a_client import A2AError
from dap.master.config import get_settings
from dap.master.core import acceptance, integrator, orchestrator, taskcheck
from dap.master.db import database, repositories, results
from dap.master.db.models import EventModel
from dap.master.main import app
from dap.shared.enums import (
    MAX_TASK_ATTEMPTS,
    A2ATaskState,
    AgentStatus,
    ProjectStatus,
    TaskStatus,
    TaskType,
)
from dap.shared.schemas import (
    A2ATask,
    AgentRegister,
    Artifact,
    Capabilities,
    DapTaskOutput,
    DapTaskPayload,
    GeneratedFile,
    Message,
    Part,
    ProjectCreate,
    TaskCreate,
    TaskStatusA2A,
)

REAL_CHECK = acceptance.check
STARTED = {"started": True, "error": None, "summary": "1 of 1 checks passed", "passed": 1,
           "failed": 0, "rules": 0, "checks": []}


@pytest.fixture
def db(tmp_path, monkeypatch):
    """A fresh database and workspace for each test; the acceptance check always passes
    (the fake files are no application), except where a test puts the real one back."""
    engine = create_engine(f"sqlite:///{(tmp_path / 'run.db').as_posix()}")

    @event.listens_for(engine, "connect")
    def foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    database.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(repositories, "SessionLocal", sessions)
    monkeypatch.setattr(results, "SessionLocal", sessions)
    monkeypatch.setattr(integrator, "WORKSPACE_ROOT", tmp_path / "workspace")
    monkeypatch.setattr(integrator, "TEMPLATE_DIR", tmp_path / "no-template")
    monkeypatch.setattr(acceptance, "check", lambda pid, records=(): dict(STARTED))
    # the testing task runs on the master; most tests do not need a real pytest
    monkeypatch.setattr(orchestrator.testrun, "run_tests", lambda pid: "3 passed, 0 failed")
    yield
    engine.dispose()


def agent(agent_id: str, role: TaskType | None = None, url: str | None = "auto"):
    return repositories.upsert_agent(AgentRegister(
        agent_id=agent_id, name=agent_id, owner="t", role_hint=role, model="m",
        capabilities=Capabilities(coding=60, reasoning=60, context=60),
        a2a_url=f"http://{agent_id}:9000" if url == "auto" else url,
    ))


def project(*specs):
    """specs: (key, type, [dependency keys], agent_id). Returns (project_id, {key: task_id})."""
    created = repositories.create_project(ProjectCreate(
        name="Library", requirement_text="A library where members borrow books."))
    ids = {key: str(uuid4()) for key, *_ in specs}
    repositories.create_tasks(created.id, [
        TaskCreate(id=ids[key], title=f"{kind.value} task", description="d", type=kind,
                   depends_on=[ids[d] for d in deps])
        for key, kind, deps, _ in specs])
    for key, _, _, agent_id in specs:
        if agent_id:
            repositories.assign_task(ids[key], agent_id, "test")
    return created.id, ids


APP = [("db", TaskType.DATABASE, [], "a1"), ("api", TaskType.BACKEND, ["db"], "a2"),
       ("ui", TaskType.FRONTEND, ["api"], "a1"), ("test", TaskType.TESTING, ["api", "ui"], "a2")]


# Files that pass the sketch check without records; BROKEN is not even Python.
GOOD = {
    "database": "def init_db():\n    pass\n",
    "backend": '@app.get("/api/stats")\ndef stats():\n    return {}\n',
    "frontend": "<html></html>\n",
    "testing": "def test_app():\n    assert True\n",
}
BROKEN = "def (:\n"


class FakeA2A:
    """Answers like workers: each task is completed after `polls` status requests.
    `answers` gives the file text of the first answers for a task type, in order;
    later answers are GOOD."""

    def __init__(self, polls=1, fail=(), never=(), unreachable=(), answers=None):
        self.polls, self.fail, self.never, self.unreachable = polls, fail, never, unreachable
        self.answers = answers or {}
        self.tasks: dict[str, list] = {}
        self.events: list[tuple[str, str]] = []
        self.sent = []
        self.cancelled: list[str] = []

    def send_task(self, url, payload, token):
        remote_id = f"remote-{len(self.sent)}"
        self.sent.append((url, payload, token))
        self.tasks[remote_id] = [payload, 0]
        self.events.append(("send", payload.type.value))
        return A2ATask(id=remote_id, status=TaskStatusA2A(state=A2ATaskState.SUBMITTED))

    def cancel_task(self, url, remote_id, token):
        self.cancelled.append(remote_id) if hasattr(self, "cancelled") else None

    def get_task(self, url, remote_id, token):
        payload, asked = self.tasks[remote_id]
        self.tasks[remote_id][1] += 1
        if payload.type.value in self.unreachable:
            raise A2AError("worker not reachable")
        if payload.type.value in self.never or asked + 1 < self.polls:
            return A2ATask(id=remote_id, status=TaskStatusA2A(state=A2ATaskState.WORKING))
        self.events.append(("done", payload.type.value))
        if payload.type.value in self.fail:
            return A2ATask(id=remote_id, status=TaskStatusA2A(
                state=A2ATaskState.FAILED,
                message=Message(message_id="m", role="ROLE_AGENT", parts=[Part(text="model broke")])))
        if payload.type.value == "code_review":  # a review answers text, no files
            output = DapTaskOutput(summary="OK: the files follow the sketch.", files=[],
                                   prompt_tokens=5, completion_tokens=7, duration_ms=9)
            return A2ATask(id=remote_id, status=TaskStatusA2A(state=A2ATaskState.COMPLETED),
                           artifacts=[Artifact(artifact_id="a", name="result",
                                               parts=[Part(data=output.to_wire())])])
        text = GOOD[payload.type.value]
        answers = self.answers.get(payload.type.value, [])
        sends = sum(1 for _, sent, _ in self.sent if sent.task_id == payload.task_id)
        if sends <= len(answers):
            text = answers[sends - 1]
        output = DapTaskOutput(summary=f"{payload.type.value} done", files=[
            GeneratedFile(path=p, content=text) for p in payload.target_files],
            prompt_tokens=5, completion_tokens=7, duration_ms=9)
        return A2ATask(id=remote_id, status=TaskStatusA2A(state=A2ATaskState.COMPLETED),
                       artifacts=[Artifact(artifact_id="a", name="result",
                                           parts=[Part(data=output.to_wire())])])


def statuses(pid):
    return {t.type.value: t.status for t in repositories.list_tasks(pid)}


def git_log(pid):
    folder = integrator.project_dir(pid)
    return subprocess.run(["git", "log", "--format=%s"], cwd=folder, capture_output=True,
                          text=True).stdout.splitlines()


def test_dependencies_decide_the_order_and_files_are_passed_on(db):
    agent("a1"), agent("a2")
    pid, _ = project(*APP)
    fake = FakeA2A()
    assert orchestrator.run_project(pid, client=fake, poll_interval=0) == ProjectStatus.COMPLETED
    code = [p for _, p, _ in fake.sent if p.type != TaskType.CODE_REVIEW]  # reviews ride along
    # the testing task never travels: the master runs the fixed suite itself
    assert [p.type.value for p in code] == ["database", "backend", "frontend"]
    backend = code[1]
    assert [f.path for f in backend.dependency_files] == ["backend/database.py"]
    assert backend.target_files == ["backend/main.py"]
    assert "library" in backend.requirement_text
    assert set(statuses(pid).values()) == {TaskStatus.COMPLETED}
    assert repositories.get_project(pid).status == ProjectStatus.COMPLETED
    assert len(results.list_project_results(pid)) == 7  # 4 tasks (testing local) + 3 reviews
    page = integrator.read_file(pid, "frontend/index.html")
    assert page.startswith('<!-- Written by a1 (a1, model m) - frontend task "frontend task", ')
    assert page.endswith(" -->\n" + GOOD["frontend"])
    log = git_log(pid)
    assert len(log) == 3  # no testing commit: the master changed no file
    assert log[-1] == "database: database task (by a1)"
    assert all(t.attempt == 1 for t in repositories.list_tasks(pid))


def test_a_task_failing_the_check_every_time_is_kept_after_its_attempts(db):
    agent("a1"), agent("a2")
    pid, ids = project(*APP)
    # The database and backend answers are not Python, so the sketch check fails
    # them every time: each is sent MAX_TASK_ATTEMPTS times, then kept.
    broken = [BROKEN] * MAX_TASK_ATTEMPTS
    fake = FakeA2A(answers={"database": broken, "backend": broken})
    assert orchestrator.run_project(pid, client=fake, poll_interval=0) == ProjectStatus.COMPLETED
    sent = [p.type.value for _, p, _ in fake.sent]
    assert sent.count("database") == sent.count("backend") == MAX_TASK_ATTEMPTS
    assert sent.count("frontend") == 1  # no records: the frontend has nothing to check
    assert set(statuses(pid).values()) == {TaskStatus.COMPLETED}
    assert len(results.list_project_results(pid)) == 7  # 4 tasks + 3 code reviews
    with results.SessionLocal() as session:
        events = session.scalars(select(EventModel).where(EventModel.type == "task_check")).all()
    database = [e.message for e in events if e.task_id == ids["db"]]
    assert "backend/database.py is not valid Python" in database[0]
    assert database[-1].endswith(f"kept after {MAX_TASK_ATTEMPTS} attempts")
    frontend = [e.message for e in events if e.task_id == ids["ui"]]
    assert frontend == ["frontend task: the output matches the sketch"]


def test_a_failed_check_sends_the_task_back_with_the_problems_and_keeps_the_fixed_answer(db):
    agent("a1")
    pid, ids = project(("db", TaskType.DATABASE, [], "a1"))
    fake = FakeA2A(answers={"database": [BROKEN]})
    assert orchestrator.run_project(pid, client=fake, poll_interval=0) == ProjectStatus.COMPLETED
    # The same worker gets the task again; the problems are in the second description.
    # (A third send is the code_review task the master queues once the task is kept.)
    code_sends = [(url, p) for url, p, _ in fake.sent if p.type != TaskType.CODE_REVIEW]
    assert [url for url, _ in code_sends] == ["http://a1:9000"] * 2
    first, second = (payload for _, payload in code_sends)
    assert first.description == "d"
    assert second.description.startswith("d\n\nThe previous answer failed these checks.")
    assert "- backend/database.py is not valid Python" in second.description
    assert repositories.get_task(ids["db"]).attempt == 2
    assert integrator.read_file(pid, "backend/database.py").endswith(GOOD["database"])
    assert len([r for r in results.list_project_results(pid) if r.files]) == 1
    with results.SessionLocal() as session:
        events = session.scalars(select(EventModel).where(EventModel.type == "task_check")).all()
    assert "sent back to a1 (attempt 2 of 3)" in events[0].message
    assert "the output matches the sketch" in events[-1].message  # task or its review


def test_a_check_that_crashes_does_not_fail_the_task(db, monkeypatch):
    agent("a1"), agent("a2")
    pid, _ = project(*APP)

    def broken(task_type, files, records):
        raise OSError("disk full")

    monkeypatch.setattr(taskcheck, "check_task", broken)
    assert orchestrator.run_project(pid, client=FakeA2A(), poll_interval=0) == ProjectStatus.COMPLETED
    assert len(results.list_project_results(pid)) == 7  # 4 tasks + 3 code reviews


def test_an_application_that_does_not_start_fails_the_project(db, monkeypatch):
    agent("a1"), agent("a2")
    pid, _ = project(*APP)
    monkeypatch.setattr(acceptance, "check", REAL_CHECK)  # the fake files cannot start
    assert orchestrator.run_project(pid, client=FakeA2A(), poll_interval=0) == ProjectStatus.FAILED
    assert set(statuses(pid).values()) == {TaskStatus.COMPLETED}
    report = integrator.read_file(pid, acceptance.ACCEPTANCE_FILE)
    assert '"started": false' in report
    assert git_log(pid)[0] == "master: acceptance check (the application does not start)"


def test_independent_tasks_on_different_agents_run_in_parallel(db):
    agent("a1"), agent("a2")
    pid, _ = project(("db", TaskType.DATABASE, [], "a1"), ("ui", TaskType.FRONTEND, [], "a2"))
    fake = FakeA2A(polls=3)
    orchestrator.run_project(pid, client=fake, poll_interval=0)
    assert fake.events[:2] == [("send", "database"), ("send", "frontend")]


def test_a_second_run_sends_the_failed_tasks_again(db):
    agent("a1"), agent("a2")
    pid, _ = project(*APP)
    assert orchestrator.run_project(pid, client=FakeA2A(fail=("database",)), poll_interval=0) \
        == ProjectStatus.FAILED
    again = FakeA2A()
    assert orchestrator.run_project(pid, client=again, poll_interval=0) == ProjectStatus.COMPLETED
    assert [p.type.value for _, p, _ in again.sent if p.type != TaskType.CODE_REVIEW] \
        == ["database", "backend", "frontend"]
    assert set(statuses(pid).values()) == {TaskStatus.COMPLETED}
    tries = {t.type.value: t.attempt for t in repositories.list_tasks(pid)}
    # Sprint 4: the first run retried the database task within the run (attempts 1-3,
    # always the same failure), so "Run again" makes attempt 4. The testing task runs
    # on the master in both runs: it stays at attempt 1.
    assert {k: v for k, v in tries.items() if k != "code_review"} \
        == {"database": 4, "backend": 1, "frontend": 1, "testing": 1}


def test_a_failed_dependency_fails_the_tasks_after_it(db):
    agent("a1"), agent("a2")
    pid, _ = project(*APP)
    fake = FakeA2A(fail=("database",))
    assert orchestrator.run_project(pid, client=fake, poll_interval=0) == ProjectStatus.FAILED
    # Sprint 4: the run retries the database task on the other agent, 3 attempts in total.
    assert [p.type.value for _, p, _ in fake.sent] == ["database"] * 3
    assert set(statuses(pid).values()) == {TaskStatus.FAILED}
    errors = {r.error for r in results.list_project_results(pid)}
    assert errors == {"model broke", "dependency failed"}


def test_a_task_that_never_finishes_times_out(db):
    agent("a1")
    pid, _ = project(("db", TaskType.DATABASE, [], "a1"))
    orchestrator.run_project(pid, client=FakeA2A(never=("database",)), poll_interval=0,
                             task_timeout=0)
    assert statuses(pid)["database"] == TaskStatus.FAILED
    assert results.list_project_results(pid)[0].error.startswith("timeout")


def test_an_unreachable_worker_fails_the_task_after_three_tries(db):
    agent("a1")
    pid, _ = project(("db", TaskType.DATABASE, [], "a1"))
    fake = FakeA2A(unreachable=("database",))
    orchestrator.run_project(pid, client=fake, poll_interval=0)
    assert statuses(pid)["database"] == TaskStatus.FAILED
    assert results.list_project_results(pid)[0].error.startswith("worker unreachable")
    assert fake.tasks["remote-0"][1] == 3


def test_an_offline_agent_is_replaced_by_an_online_one(db):
    agent("gone"), agent("here")
    repositories.touch_heartbeat("gone", AgentStatus.OFFLINE, None)
    pid, ids = project(("db", TaskType.DATABASE, [], "gone"))
    fake = FakeA2A()
    assert orchestrator.run_project(pid, client=fake, poll_interval=0) == ProjectStatus.COMPLETED
    assert fake.sent[0][0] == "http://here:9000"
    task = repositories.get_task(ids["db"])
    assert task.assigned_agent_id == "here"
    assert task.assignment_reason.startswith("reassigned at run")


def test_an_agent_without_a2a_address_is_replaced_and_none_online_fails(db):
    agent("old-inventory", url=None)
    pid, _ = project(("db", TaskType.DATABASE, [], "old-inventory"), ("api", TaskType.BACKEND, [], None))
    assert orchestrator.run_project(pid, client=FakeA2A(), poll_interval=0) == ProjectStatus.FAILED
    assert set(statuses(pid).values()) == {TaskStatus.FAILED}
    assert {r.error for r in results.list_project_results(pid)} == {"no online agent"}


def test_one_agent_can_take_several_tasks(db):
    agent("only")
    pid, _ = project(*[(k, t, d, "only") for k, t, d, _ in APP])
    fake = FakeA2A()
    assert orchestrator.run_project(pid, client=fake, poll_interval=0) == ProjectStatus.COMPLETED
    assert {url for url, _, _ in fake.sent} == {"http://only:9000"}


def test_start_run_refuses_a_second_run_of_the_same_project(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(orchestrator, "run_project", lambda pid: release.wait(5))
    assert orchestrator.start_run("p-1")
    assert not orchestrator.start_run("p-1")
    release.set()
    for _ in range(100):
        if not orchestrator.is_running("p-1"):
            break
        threading.Event().wait(0.02)
    assert orchestrator.start_run("p-1")
    release.set()


# ------------------------------------------------------------------- integrator


def _task(kind=TaskType.DATABASE):
    from datetime import datetime, timezone

    from dap.shared.schemas import Task

    now = datetime.now(timezone.utc)
    return Task(id="t", project_id="p", title="Schema", description="", type=kind,
                status=TaskStatus.IN_PROGRESS, created_at=now, updated_at=now)


def test_integrator_copies_the_template_writes_files_and_commits(db, tmp_path, monkeypatch):
    template = tmp_path / "template"
    (template / "backend").mkdir(parents=True)
    (template / "README.md").write_text("how to run", encoding="utf-8")
    monkeypatch.setattr(integrator, "TEMPLATE_DIR", template)
    integrator.commit_task("p-1", _task(), "a1", [GeneratedFile(path="backend/database.py",
                                                               content="import sqlite3\n")])
    assert integrator.list_files("p-1") == ["README.md", "backend/database.py"]
    assert git_log("p-1") == ["database: Schema (by a1)"]


def test_integrator_refuses_paths_outside_the_project(db, tmp_path):
    with pytest.raises(ValueError):
        integrator.commit_task("p-1", _task(), "a1", [GeneratedFile(path="../escape.py", content="x")])
    with pytest.raises(ValueError):
        integrator.commit_task("p-1", _task(), "a1", [GeneratedFile(path="C:/x.py", content="x")])
    assert not (tmp_path / "workspace" / "escape.py").exists()
    with pytest.raises(ValueError):
        integrator.read_file("p-1", "../../run.db")


def test_integrator_without_git_still_writes_the_files(db, monkeypatch, caplog):
    monkeypatch.setattr(integrator.shutil, "which", lambda name: None)
    integrator.commit_task("p-2", _task(), "a1", [GeneratedFile(path="backend/database.py",
                                                               content="x")])
    assert integrator.read_file("p-2", "backend/database.py").endswith(" UTC\nx")
    assert not (integrator.project_dir("p-2") / ".git").exists()
    assert "git is not installed" in caplog.text


# -------------------------------------------------------------------- endpoints


def test_run_results_and_files_endpoints(db, monkeypatch):
    client = TestClient(app)
    agent("a1"), agent("a2")
    pid, _ = project(*APP)
    started = []
    monkeypatch.setattr(orchestrator, "start_run", lambda p: not started.append(p) and len(started) == 1)

    answer = client.post(f"/api/v1/projects/{pid}/run")
    assert answer.status_code == 202
    assert answer.json()["id"] == pid
    assert client.post(f"/api/v1/projects/{pid}/run").status_code == 409

    orchestrator.run_project(pid, client=FakeA2A(), poll_interval=0)
    listed = client.get(f"/api/v1/projects/{pid}/results").json()
    assert len(listed) == 7 and all(r["success"] for r in listed)  # 4 tasks + 3 reviews
    files = client.get(f"/api/v1/projects/{pid}/files").json()
    assert "backend/main.py" in files and not any(f.startswith(".git") for f in files)
    content = client.get(f"/api/v1/projects/{pid}/files/backend/main.py")
    assert content.status_code == 200
    assert content.text.startswith("# Written by a2 (a2, model m) - backend task")
    assert content.text.endswith(GOOD["backend"])
    assert client.get(f"/api/v1/projects/{pid}/files/..%2F..%2Frun.db").status_code == 404
    assert client.get(f"/api/v1/projects/{pid}/files/.git/config").status_code == 404
    assert client.get(f"/api/v1/projects/{pid}/files/missing.py").status_code == 404


def test_run_without_tasks_gives_409(db):
    client = TestClient(app)
    created = repositories.create_project(ProjectCreate(
        name="Empty", requirement_text="A library where members borrow books."))
    assert client.post(f"/api/v1/projects/{created.id}/run").status_code == 409
    assert client.post("/api/v1/projects/unknown/run").status_code == 404


def test_a_task_gets_the_files_of_every_earlier_task_in_its_chain(db):
    agent("a1"), agent("a2")
    pid, _ = project(*APP)
    fake = FakeA2A()
    orchestrator.run_project(pid, client=fake, poll_interval=0)
    frontend = [p for _, p, _ in fake.sent if p.type.value == "frontend"][0]
    # the whole chain travels with the task: database.py through the backend task
    assert sorted(f.path for f in frontend.dependency_files) == [
        "backend/database.py", "backend/main.py"]


def test_parallel_mode_finishes_the_tests_while_the_frontend_still_runs(db, monkeypatch):
    """RUN_MODE=parallel: the testing task only needs the backend, so the master runs
    the fixed suite (seconds) while the frontend is still being written by a worker."""
    monkeypatch.setenv("RUN_MODE", "parallel")
    agent("a1"), agent("a2")
    pid, _ = project(*APP)
    # The frontend never finishes: a sequential run would keep the tests waiting.
    fake = FakeA2A(never=("frontend",))
    status = orchestrator.run_project(pid, client=fake, poll_interval=0, task_timeout=0.1)
    sent_types = [p.type.value for _, p, _ in fake.sent if p.type != TaskType.CODE_REVIEW]
    assert sent_types.count("frontend") == 3  # the timeouts are retried, 3 attempts
    assert "testing" not in sent_types  # the tests never travel to a worker
    # the backend finished -> the tests ran on the master while the frontend hung
    assert statuses(pid)["testing"] == TaskStatus.COMPLETED
    assert statuses(pid)["frontend"] == TaskStatus.FAILED
    assert status == ProjectStatus.FAILED


def test_sequential_mode_still_waits_for_the_frontend(db, monkeypatch):
    """Default RUN_MODE: nothing changes; the testing task waits for the frontend."""
    monkeypatch.delenv("RUN_MODE", raising=False)
    agent("a1"), agent("a2")
    pid, _ = project(*APP)
    fake = FakeA2A(never=("frontend",))
    status = orchestrator.run_project(pid, client=fake, poll_interval=0, task_timeout=0.1)
    sent_types = [p.type.value for _, p, _ in fake.sent]
    assert "testing" not in sent_types
    assert status == ProjectStatus.FAILED
    assert statuses(pid)["testing"] == TaskStatus.FAILED
def test_cancel_stops_a_running_project_and_run_again_finishes_it(db):
    agent("a1"), agent("a2")
    pid, _ = project(*APP)
    orchestrator._running.add(pid)  # as start_run does, without its thread
    try:
        threading.Timer(0.3, orchestrator.cancel, args=(pid,)).start()
        final = orchestrator.run_project(pid, client=FakeA2A(never=("database",)),
                                         poll_interval=0.05, task_timeout=60)
    finally:
        orchestrator._running.discard(pid)
        orchestrator._cancelled.discard(pid)
    assert final == ProjectStatus.FAILED
    assert set(statuses(pid).values()) == {TaskStatus.FAILED}
    assert {r.error for r in results.list_project_results(pid)} == {orchestrator.CANCELLED}
    assert orchestrator.run_project(pid, client=FakeA2A(), poll_interval=0) == ProjectStatus.COMPLETED


def test_cancel_closes_a_run_the_master_lost_and_refuses_an_idle_project(db):
    agent("a1")
    pid, ids = project(("db", TaskType.DATABASE, [], "a1"))
    assert orchestrator.cancel(pid) is False  # never ran: nothing to stop
    repositories.set_task_status(ids["db"], TaskStatus.IN_PROGRESS)
    repositories.set_project_status(pid, ProjectStatus.IN_PROGRESS)
    assert orchestrator.cancel(pid) is True
    assert statuses(pid) == {"database": TaskStatus.FAILED}
    assert repositories.get_project(pid).status == ProjectStatus.FAILED
    client = TestClient(app)
    assert client.post(f"/api/v1/projects/{pid}/cancel").status_code == 409
    assert client.post("/api/v1/projects/nope/cancel").status_code == 404


# ------------------------------------------------------- (9) the context digest


def test_the_payload_carries_a_digest_of_the_transitive_files(db):
    """Sprint 5: the files of the DIRECT dependencies travel in full; the transitive
    ones are summarized in payload.context_digest (Aider's repo-map idea)."""
    REAL_DB = ('from backend.db import execute\n'
               'def init_db():\n'
               '    execute("CREATE TABLE IF NOT EXISTS items '
               '(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL)")\n'
               'def list_items(search=None):\n    return []\n'
               'def get_item(item_id):\n    return {}\n'
               'def add_item(name):\n    return {}\n'
               'def update_item(item_id, name):\n    return {}\n'
               'def delete_item(item_id):\n    return True\n')
    agent("a1"), agent("a2")
    pid, _ = project(*APP)
    fake = FakeA2A(answers={"database": [REAL_DB]})
    orchestrator.run_project(pid, client=fake, poll_interval=0)
    sent = {p.type.value: p for _, p, _ in fake.sent if p.type != TaskType.CODE_REVIEW}
    assert sent["backend"].context_digest == ""  # its only dependency is direct
    digest = sent["frontend"].context_digest  # database.py is transitive here
    assert "table items(id, name)" in digest
    assert "Full files also attached: backend/main.py" in digest
    assert "AUTOINCREMENT" not in digest  # the digest names names, not the whole file


def test_the_worker_prompt_shows_the_digest_instead_of_transitive_files():
    from dap.worker import prompts
    payload = DapTaskPayload(
        task_id="t", project_id="p", type=TaskType.TESTING, title="t", description="d",
        requirement_text="r", target_files=["tests/test_app.py"],
        dependency_files=[GeneratedFile(path="backend/main.py", content="MAIN"),
                          GeneratedFile(path="backend/database.py", content="DB")],
        context_digest="Context summary of the earlier tasks:\n- table items(id, name)\n"
                       "Full files also attached: backend/main.py")
    messages = prompts.build_messages(payload)
    user = messages[1]["content"]
    assert "MAIN" in user  # a direct dependency stays in full
    assert "DB" not in user  # the transitive file is summarized instead
    assert "table items(id, name)" in user
    # no digest: every dependency file is attached as before
    payload.context_digest = ""
    assert "DB" in prompts.build_messages(payload)[1]["content"]


# ------------------------------------------------------- (10) the code_review task


def test_a_code_review_is_created_and_sent_for_every_code_task(db):
    agent("a1"), agent("a2")
    pid, _ = project(*APP)
    fake = FakeA2A()
    assert orchestrator.run_project(pid, client=fake, poll_interval=0) == ProjectStatus.COMPLETED
    reviews = [p for _, p, _ in fake.sent if p.type == TaskType.CODE_REVIEW]
    assert len(reviews) == 3  # one per database/backend/frontend task (contract section 9)
    assert all(p.target_files == [] for p in reviews)
    assert reviews[0].dependency_files  # the reviewer sees the files it reviews
    assert {t.type.value: t.status for t in repositories.list_tasks(pid)
            if t.type == TaskType.CODE_REVIEW} == {"code_review": TaskStatus.COMPLETED}


def test_a_review_with_problems_sends_the_task_back(db):
    agent("a1")
    pid, ids = project(("db", TaskType.DATABASE, [], "a1"))

    class ReviewingFake(FakeA2A):
        def get_task(self, url, remote_id, token):
            payload, asked = self.tasks[remote_id]
            self.tasks[remote_id][1] += 1
            if payload.type == TaskType.CODE_REVIEW and asked == 0:
                output = DapTaskOutput(
                    summary="PROBLEMS:\n- the delete route is missing", files=[])
                return A2ATask(id=remote_id, status=TaskStatusA2A(state=A2ATaskState.COMPLETED),
                               artifacts=[Artifact(artifact_id="a", name="result",
                                                   parts=[Part(data=output.to_wire())])])
            return super().get_task(url, remote_id, token)

    fake = ReviewingFake()
    assert orchestrator.run_project(pid, client=fake, poll_interval=0) == ProjectStatus.COMPLETED
    sends = [p for _, p, _ in fake.sent if p.type == TaskType.DATABASE]
    assert len(sends) == 2  # the review sent the database task back once
    assert "the delete route is missing" in sends[1].description
    assert repositories.get_task(ids["db"]).attempt == 2
    with results.SessionLocal() as session:
        events = session.scalars(
            select(EventModel).where(EventModel.type == "code_review")).all()
    assert any("sent back" in e.message for e in events)


def test_a_failing_review_never_fails_the_project(db):
    agent("a1"), agent("a2")
    pid, _ = project(*APP)
    fake = FakeA2A(fail=("code_review",))  # every review fails on the worker
    assert orchestrator.run_project(pid, client=fake, poll_interval=0) == ProjectStatus.COMPLETED
    real = [t.status for t in repositories.list_tasks(pid)
            if t.type != TaskType.CODE_REVIEW]
    assert set(real) == {TaskStatus.COMPLETED}
    assert repositories.get_project(pid).status == ProjectStatus.COMPLETED


def test_tasks_travel_with_the_agent_s_own_token(db):
    """Sprint 5: the master reaches every agent with the token it minted for that
    agent, falling back to the shared token for agents registered before the change."""
    from dap.master.db import repositories as repo
    agent("a1"), agent("a2")
    repo.set_agent_token("a1", "token-for-a1")
    pid, _ = project(*APP)
    fake = FakeA2A()
    orchestrator.run_project(pid, client=fake, poll_interval=0)
    tokens = {}
    for agent_url, payload, token in fake.sent:
        tokens.setdefault(agent_url.split("//")[1].split(":")[0], set()).add(token)
    assert tokens["a1"] == {"token-for-a1"}
    assert tokens["a2"] == {get_settings().agent_token}  # no issued token: the shared one


def test_a_review_sends_back_even_when_the_first_answer_was_stored(db):
    """The reviewed attempt already stored its result; the fixed re-answer is a
    different result for the same task/run and must replace it, not collide
    ("a different result already exists" once failed a live run this way)."""
    agent("a1")
    pid, ids = project(("db", TaskType.DATABASE, [], "a1"))

    class ReviewingFake(FakeA2A):
        def get_task(self, url, remote_id, token):
            payload, asked = self.tasks[remote_id]
            self.tasks[remote_id][1] += 1
            if payload.type == TaskType.CODE_REVIEW and asked == 0:
                output = DapTaskOutput(
                    summary="PROBLEMS:\n- the delete route is missing", files=[])
                return A2ATask(id=remote_id, status=TaskStatusA2A(state=A2ATaskState.COMPLETED),
                               artifacts=[Artifact(artifact_id="a", name="result",
                                                   parts=[Part(data=output.to_wire())])])
            return super().get_task(url, remote_id, token)

    fixed = GOOD["database"] + "\n# review fix: added the delete route\n"
    fake = ReviewingFake(answers={"database": [GOOD["database"], fixed]})
    assert orchestrator.run_project(pid, client=fake, poll_interval=0) == ProjectStatus.COMPLETED
    assert repositories.get_task(ids["db"]).attempt == 2
    stored = results.list_task_results(ids["db"])
    assert len(stored) == 1  # the fixed answer replaced the reviewed one
    assert stored[0].files[0].content == fixed
    with results.SessionLocal() as session:
        failures = session.scalars(select(EventModel).where(
            EventModel.project_id == pid, EventModel.type == "task_failed")).all()
    assert failures == []


# ------------------------------------------- (11) acceptance failures are fixed in-run


def _report(started=True, fails=()):
    """An acceptance.check answer: fails is a list of (record, step, detail)."""
    checks = ([{"record": None, "step": "page", "result": "pass", "detail": "GET / -> 200"}]
              + [{"record": r, "step": s,
                  "result": "fail" if any(f[0] == r and f[1] == s for f in fails) else "pass",
                  "detail": d} for r, s, d in fails])
    return {"started": started, "error": None, "checks": checks,
            "passed": len(checks) - len(fails), "failed": len(fails),
            "rules": 0, "summary": f"{len(checks) - len(fails)} of {len(checks)} checks passed"}


def test_an_acceptance_failure_sends_the_owner_back_once(db, monkeypatch):
    """A live run finished 'completed' while every PUT returned 500: the app ran,
    so the old gate shrugged. Now the owning task gets the failing details and
    answers again inside the same run - exactly one automatic round."""
    agent("a1"), agent("a2")
    pid, ids = project(*APP)
    reports = iter([
        _report(fails=[("books", "update", "PUT /api/books/5 -> 500 Internal Server Error"),
                       (None, "page", "GET / -> 200")]),  # a failed page check + a failed API
        _report(),  # the fixed answers pass
    ])
    seen = []

    def fake_check(project_id, records):
        report = next(reports)
        seen.append(report)
        return report

    monkeypatch.setattr(orchestrator.acceptance, "check", fake_check)
    fake = FakeA2A()
    assert orchestrator.run_project(pid, client=fake, poll_interval=0) == ProjectStatus.COMPLETED
    assert len(seen) == 2  # acceptance ran again after the fixes
    # the PUT failure belongs to the database task (the CRUD functions live in
    # backend/database.py); the page failure belongs to the frontend task
    assert repositories.get_task(ids["db"]).attempt == 2
    assert repositories.get_task(ids["ui"]).attempt == 2
    assert repositories.get_task(ids["api"]).attempt == 1
    with results.SessionLocal() as session:
        events = session.scalars(select(EventModel).where(
            EventModel.project_id == pid, EventModel.type == "acceptance_retry")).all()
    assert any("sent back" in e.message for e in events)


def test_acceptance_failures_stay_recorded_when_attempts_are_spent(db, monkeypatch):
    agent("a1"), agent("a2")
    pid, ids = project(*APP)
    repositories.set_task_status(ids["api"], TaskStatus.COMPLETED)
    task = repositories.get_task(ids["api"])
    for _ in range(MAX_TASK_ATTEMPTS):  # the attempts are spent
        task = repositories.increment_attempt(task.id)
    monkeypatch.setattr(orchestrator.acceptance, "check",
                        lambda project_id, records: _report(
                            fails=[("books", "update", "PUT /api/books/5 -> 500")]))
    assert orchestrator.run_project(pid, client=FakeA2A(), poll_interval=0) == ProjectStatus.COMPLETED
    assert repositories.get_task(ids["api"]).status == TaskStatus.COMPLETED


def test_the_database_checker_accepts_plural_function_names():
    """A live run sent a correct database file back three times: it wrote
    list_members (the table is members) but the checker demanded list_member."""
    from dap.master.core import taskcheck
    source = ('def init_db():\n'
              '    execute("CREATE TABLE IF NOT EXISTS members (id INTEGER PRIMARY KEY, name TEXT)")\n'
              'def list_members(search=None):\n    return []\n'
              'def get_members(member_id):\n    return {}\n'
              'def add_members(name):\n    return {}\n'
              'def update_members(member_id, name):\n    return {}\n'
              'def delete_members(member_id):\n    return True\n')
    assert taskcheck.check_task(TaskType.DATABASE,
                                [GeneratedFile(path="backend/database.py", content=source)],
                                ["members"]) == []
