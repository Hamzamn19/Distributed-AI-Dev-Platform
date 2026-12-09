"""Runs a project on the workers over A2A (contract sections 8 and 13).

Owner: Baran - Sprint 3.

    start_run(project_id) -> bool       False when this project is already running
    run_project(project_id, ...)        the work itself (start_run calls it in a thread)

For one run:
- Every assigned task goes to its agent when all the tasks in its depends_on are
  completed; it gets their files, and those of the tasks before them, as
  dependency_files (the testing task also sees backend/database.py). Tasks without open
  dependencies are sent at once, so they run in parallel on different agents
  (one agent runs its tasks one after another).
- An agent that is offline or has no A2A address is replaced with the section 8
  selection among the online agents; with none online the task fails with
  "no online agent". A task whose dependency failed fails with "dependency failed".
- The master asks each worker every A2A_POLL_INTERVAL_SEC. A task fails when it
  is not finished after TASK_TIMEOUT_SEC or when its worker is unreachable three
  times in a row. Every result is stored (results.store_task_result) and every
  completed task is committed to workspace/<project_id>/ (integrator).
- A worker-level failure (the model broke, bad output, timeout, unreachable
  worker) is retried inside the run on a different agent, at most MAX_TASK_ATTEMPTS
  attempts in total (Sprint 4); a task with no other agent left stays failed. A
  cancelled task, a dependency failure and "no online agent" are never retried.
- Project status: in_progress while running, then integrating, then completed
  (all tasks completed) or failed.
- Integrating: when all tasks completed, the master runs its acceptance check
  (acceptance.py) on workspace/<project_id>/; an application that does not even
  start fails the project. The result is acceptance.json in the project folder.
- cancel(project_id) ("Cancel" in the UI) stops a run at its next round: every task
  not completed fails with "cancelled by the user", the project fails, and every
  task the master had sent is also cancelled on its worker (A2A CancelTask, best
  effort: the worker stops the model at its next check and answers
  TASK_STATE_CANCELED). "Run again" continues afterwards.
- A new run ("Run again" in the UI) sends the failed tasks again, to their agent
  (or a replacement, as above); attempt counts the tries, the old error stays stored.
Choosing another agent for a failed task within one run is Sprint 4.

Sketch check (core/taskcheck.py, approved by Hamzah): a finished task whose files fail the
check is not committed; it goes back to the same worker, and the problems are added to its
description, while attempts (MAX_TASK_ATTEMPTS) are left. After the last attempt the last
answer is committed and completed anyway, and its remaining problems are a task_check
event. A check that cannot run never fails a task.

Parallel mode (RUN_MODE=parallel, team decision of 23 November): tasks whose
dependencies are done start together (the sender already works that way), and the
testing task additionally depends on the backend only, so frontend and testing
run at the same time on different agents. The default stays sequential.

Follow-up requests (Sprint 4): POST /projects/{id}/followup on a completed
project creates one `revision` task that depends on every finished task, so its
run delivers the current files to the worker, and starts the run (core/followup.py).
The run ends with the usual acceptance check and sets the project to completed
or failed again; "Run again" after a failed revision sends the revision again.

Run queue (Sprint 4): POST /projects/{id}/run with registered online agents but
none idle queues the project instead of starting it at once (enqueue, below).
A watcher thread starts the first queued project as soon as an agent is idle
again, so several projects can be started one after another without watching
them. `is_queued` and the queue position are for the API; "Run again" on a
queued project answers 409, and cancel(project_id) removes it from the queue.

Review note (Baran, S3 adoption of master core and api):
- The project is completed when the application starts; failed acceptance checks are
  only reported in acceptance.json, they do not fail the project.
- POST /projects/{id}/run answers 202 with the project as it is at that moment; the
  status changes to in_progress a moment later, so the UI follows /tasks and /projects.
"""

import logging
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field

from dap.master import a2a_client
from dap.master.config import get_settings
from dap.master.core import acceptance, digest, followup, integrator, selector, taskcheck, testrun
from dap.master.db import repositories, results
from dap.shared.enums import (
    A2A_TO_TASK_STATUS,
    AgentStatus,
    MAX_TASK_ATTEMPTS,
    ProjectStatus,
    TaskStatus,
    TaskType,
)
from dap.shared.schemas import (
    A2ATask,
    Agent,
    DapTaskOutput,
    DapTaskPayload,
    GeneratedFile,
    Task,
    TaskCreate,
    TaskResult,
    first_data,
)

logger = logging.getLogger(__name__)

UNREACHABLE_LIMIT = 3

# Task types a code_review task reviews after they complete (contract section 9:
# "master, one per code task"); the review's verdict can send the task back.
REVIEWED_TYPES = (TaskType.DATABASE, TaskType.BACKEND, TaskType.FRONTEND)

_running: set[str] = set()
_cancelled: set[str] = set()  # runs asked to stop; checked once per round
_running_lock = threading.Lock()
CANCELLED = "cancelled by the user"

# Projects waiting for a free agent (Sprint 4): the watcher starts them in order.
_queue: deque[str] = deque()
_queue_lock = threading.Lock()
_watcher: threading.Thread | None = None


def is_queued(project_id: str) -> bool:
    with _queue_lock:
        return project_id in _queue


def queue_position(project_id: str) -> int | None:
    """1-based position in the run queue, or None when it is not queued."""
    with _queue_lock:
        try:
            return list(_queue).index(project_id) + 1
        except ValueError:
            return None


def enqueue_run(project_id: str) -> bool:
    """Put a project in the run queue; False when it is queued already.

    Starts the watcher thread on the first project (daemon; it polls until the
    queue is empty, so it ends by itself).
    """
    global _watcher
    with _queue_lock:
        if project_id in _queue:
            return False
        _queue.append(project_id)
    if _watcher is None or not _watcher.is_alive():
        _watcher = threading.Thread(target=_watch_queue, name="run-queue", daemon=True)
        _watcher.start()
    return True


def _watch_queue() -> None:
    """Start queued projects while an agent is idle; the thread ends with the queue.

    The round is guarded: an unexpected exception must not kill the watcher, or
    every project behind it in the queue would wait forever with nobody to start it.
    """
    while True:
        try:
            with _queue_lock:
                if not _queue:
                    return
            repositories.mark_stale_agents_offline(get_settings().heartbeat_timeout_sec)
            idle = [a for a in repositories.list_agents() if a.status == AgentStatus.IDLE]
            if not idle:
                time.sleep(min(get_settings().a2a_poll_interval_sec, 2.0))
                continue
            with _queue_lock:  # a cancel may have emptied the queue in the meantime
                project_id = _queue.popleft() if _queue else None
            if project_id is None:
                continue
            results.record_event("run_started_from_queue", "an agent is free again",
                                 project_id=project_id)
            start_run(project_id)
        except Exception:  # a dead watcher never starts another project: report and go on
            logger.exception("Run-queue round failed; the queue keeps growing: %s",
                             list(_queue))
            time.sleep(get_settings().a2a_poll_interval_sec)


def is_running(project_id: str) -> bool:
    with _running_lock:
        return project_id in _running


def cancel(project_id: str) -> bool:
    """Stop the project's run; False when there was nothing to stop.

    A running project stops at its next round. A project whose run is gone (the
    master was restarted half way) gets its unfinished tasks and itself set to failed.
    A queued project leaves the queue and itself is failed: nothing runs and
    nothing would start for it again, so staying "in_progress" would lie in the
    interface forever (Hamza's operational audit). "Run again" works as usual.
    """
    with _queue_lock:
        queued = project_id in _queue
        if queued:
            _queue.remove(project_id)
    with _running_lock:
        if project_id in _running and not queued:
            _cancelled.add(project_id)
            return True
    if queued:
        repositories.set_project_status(project_id, ProjectStatus.FAILED)
        results.record_event("run_cancelled", CANCELLED + " while it waited in the run queue",
                             project_id=project_id)
        return True
    if project_id in _running:  # was running, but not queued
        _cancelled.add(project_id)
        return True
    with _running_lock:
        if project_id in _running:
            _cancelled.add(project_id)
            return True
    open_tasks = [t for t in repositories.list_tasks(project_id)
                  if t.status == TaskStatus.IN_PROGRESS]
    project = repositories.get_project(project_id)
    if not open_tasks and (project is None or project.status not in (
            ProjectStatus.IN_PROGRESS, ProjectStatus.INTEGRATING)):
        return False
    for task in open_tasks:
        repositories.set_task_status(task.id, TaskStatus.FAILED)
        results.record_event("task_failed", CANCELLED, task_id=task.id)
    repositories.set_project_status(project_id, ProjectStatus.FAILED)
    return True


def start_run(project_id: str) -> bool:
    """Start run_project in a background thread; False when it already runs."""
    with _running_lock:
        if project_id in _running:
            return False
        _running.add(project_id)

    def work() -> None:
        try:
            run_project(project_id)
        except Exception:  # never let a run die silently
            logger.exception("Run of project %s crashed", project_id)
            repositories.set_project_status(project_id, ProjectStatus.FAILED)
        finally:
            with _running_lock:
                _running.discard(project_id)
                _cancelled.discard(project_id)

    threading.Thread(target=work, name=f"run-{project_id[:8]}", daemon=True).start()
    return True


@dataclass
class _Sent:
    agent: Agent
    remote_id: str
    sent_at: float
    token: str = ""         # the agent's own token this task travels with
    unreachable: int = 0
    progress_tokens: int = -1  # the last generated_tokens the worker reported
    deadline: float = 0        # time.monotonic() after which a live task still fails


def _liveness(run: "_Run", sent: _Sent) -> bool:
    """True while the worker still writes the task (the progress endpoint notches up).

    The timeout is for a silent worker. A small model can write one corrected answer
    for several minutes; while the token count keeps growing the task is not dead, so
    the deadline is pushed forward - but only up to three timeouts in total, so a run
    cannot hang on an endless stream.
    """
    try:
        get_progress = getattr(run.client, "get_progress", None)
        if get_progress is None:  # a client without the live view: the deadline stands
            return False
        progress = get_progress(sent.agent.a2a_url, sent.remote_id, sent.token)
    except a2a_client.A2AError:
        return False
    tokens_now = progress.get("generatedTokens", progress.get("generated_tokens"))
    if not isinstance(tokens_now, int) or tokens_now <= sent.progress_tokens:
        return False  # no stream, or a stalled stream: the deadline stands
    sent.progress_tokens = tokens_now
    return True


@dataclass
class _Run:
    project_id: str
    run_id: str
    requirement_text: str
    token: str
    client: object
    timeout: float
    waiting: dict[str, Task]
    sent: dict[str, _Sent] = field(default_factory=dict)
    files: dict[str, list[GeneratedFile]] = field(default_factory=dict)
    status: dict[str, TaskStatus] = field(default_factory=dict)
    feedback: dict[str, list[str]] = field(default_factory=dict)  # failed checks, last answer


def run_project(project_id: str, *, client=a2a_client, poll_interval: float | None = None,
                task_timeout: float | None = None) -> ProjectStatus:
    """Send, follow and collect every task of the project; return the final status."""
    settings = get_settings()
    project = repositories.get_project(project_id)
    if project is None:
        raise ValueError(f"Project {project_id!r} does not exist")
    poll = settings.a2a_poll_interval_sec if poll_interval is None else poll_interval
    tasks = repositories.list_tasks(project_id)
    if settings.run_mode == "parallel":
        tasks = _relax_for_parallel(tasks)
    run = _Run(
        project_id=project_id, run_id=str(uuid.uuid4()),
        requirement_text=project.requirement_text, token=settings.agent_token, client=client,
        timeout=settings.task_timeout_sec if task_timeout is None else task_timeout,
        # in_progress here means a run that stopped half way, failed one that failed in an
        # earlier run: send those tasks again.
        waiting={t.id: t for t in tasks if t.status in (TaskStatus.PENDING, TaskStatus.ASSIGNED,
                                                       TaskStatus.IN_PROGRESS, TaskStatus.FAILED)},
        status={t.id: t.status for t in tasks},
    )
    for task_id, task in run.waiting.items():
        run.status[task_id] = TaskStatus.ASSIGNED if task.assigned_agent_id else TaskStatus.PENDING
    # Tasks completed in an earlier run still give their files to the tasks that need them.
    for result in results.list_project_results(project_id):
        if result.success and run.status.get(result.task_id) == TaskStatus.COMPLETED:
            run.files[result.task_id] = result.files
    acceptance_round = 0  # one automatic fix round from failed acceptance checks
    repositories.set_project_status(project_id, ProjectStatus.IN_PROGRESS)
    integrator.prepare(project_id)
    repositories.mark_stale_agents_offline(settings.heartbeat_timeout_sec)
    logger.info("Run %s of project %s: %d tasks", run.run_id, project_id, len(run.waiting))

    while run.waiting or run.sent:
        with _running_lock:
            stop = project_id in _cancelled
        if stop:
            for task_id, sent in list(run.sent.items()):
                try:  # A2A CancelTask: stop the model on the worker, best effort
                    run.client.cancel_task(sent.agent.a2a_url, sent.remote_id, sent.token)
                except a2a_client.A2AError:
                    pass
                _fail(run, repositories.get_task(task_id), sent.agent.agent_id, CANCELLED, sent)
            for task in list(run.waiting.values()):
                _fail(run, task, task.assigned_agent_id, CANCELLED)
            run.sent.clear()
            run.waiting.clear()
            break
        taken = _send_ready_tasks(run)
        # A send that failed and was queued again for another agent is progress too.
        if not run.sent and not taken:
            # Nothing runs and nothing can start: a dependency will never finish.
            for task in list(run.waiting.values()):
                del run.waiting[task.id]
                _fail(run, task, task.assigned_agent_id, "dependency never finished")
            break
        _poll_sent_tasks(run)
        if run.waiting or run.sent:
            time.sleep(poll)

    final_status = None
    while final_status is None:
        halted = False
        while run.waiting or run.sent:
            with _running_lock:
                stop = project_id in _cancelled
            if stop:
                for task_id, sent in list(run.sent.items()):
                    try:  # A2A CancelTask: stop the model on the worker, best effort
                        run.client.cancel_task(sent.agent.a2a_url, sent.remote_id, sent.token)
                    except a2a_client.A2AError:
                        pass
                    _fail(run, repositories.get_task(task_id), sent.agent.agent_id, CANCELLED, sent)
                for task in list(run.waiting.values()):
                    _fail(run, task, task.assigned_agent_id, CANCELLED)
                run.sent.clear()
                run.waiting.clear()
                halted = True
                break
            taken = _send_ready_tasks(run)
            # A send that failed and was queued again for another agent is progress too.
            if not run.sent and not taken:
                # Nothing runs and nothing can start: a dependency will never finish.
                for task in list(run.waiting.values()):
                    del run.waiting[task.id]
                    _fail(run, task, task.assigned_agent_id, "dependency never finished")
                halted = True
                break
            _poll_sent_tasks(run)
            if run.waiting or run.sent:
                time.sleep(poll)
        if halted:
            final_status = ProjectStatus.FAILED
            continue
        repositories.set_project_status(project_id, ProjectStatus.INTEGRATING)
        # A failed review never fails the project: only real tasks count for the gate.
        review_ids = {t.id for t in repositories.list_tasks(run.project_id)
                      if t.type == TaskType.CODE_REVIEW}
        all_done = bool(run.status) and all(
            s == TaskStatus.COMPLETED for tid, s in run.status.items() if tid not in review_ids)
        if not all_done:
            final_status = ProjectStatus.FAILED
            continue
        report = acceptance.check(project_id, acceptance.expected_records(tasks))
        results.record_event("acceptance", report["summary"], project_id=project_id)
        if not report["started"]:
            final_status = ProjectStatus.FAILED
            continue
        # The app runs but some checks failed: one automatic fix round inside the
        # run - the owning task gets the failing details and answers again.
        if report["failed"] and acceptance_round < 1 and _acceptance_feedback(run, report):
            acceptance_round += 1
            continue
        final_status = ProjectStatus.COMPLETED

    repositories.set_project_status(project_id, final_status)
    logger.info("Run %s of project %s finished: %s", run.run_id, project_id, final_status.value)
    return final_status


# ------------------------------------------------------------------- sending


def _relax_for_parallel(tasks: list[Task]) -> list[Task]:
    """Parallel mode: the testing task depends on the backend only.

    The generated tests call the API (backend/main.py); they do not need the UI.
    Dropping the frontend dependency lets frontend and testing start together.
    """
    kinds = {t.id: t.type for t in tasks}
    relaxed = []
    for task in tasks:
        if task.type == TaskType.TESTING:
            deps = [d for d in task.depends_on if kinds.get(d) != TaskType.FRONTEND]
            if deps != task.depends_on:
                task = task.model_copy(update={"depends_on": deps})
        relaxed.append(task)
    return relaxed


def _send_ready_tasks(run: _Run) -> int:
    """Send every task whose dependencies are done; return how many left the queue."""
    taken = 0
    for task_id, task in list(run.waiting.items()):
        deps = [run.status.get(dep) for dep in task.depends_on]
        if any(s == TaskStatus.FAILED for s in deps):
            del run.waiting[task_id]
            taken += 1
            _fail(run, task, task.assigned_agent_id, "dependency failed")
        elif all(s == TaskStatus.COMPLETED for s in deps):
            del run.waiting[task_id]
            taken += 1
            if task.type == TaskType.TESTING:
                _run_testing(run, task)  # the fixed suite: the master runs it itself
            else:
                _send(run, task)
    return taken


def _run_testing(run: _Run, task: Task) -> None:
    """The testing task runs on the master: the test file is fixed (the template's,
    never authored by a model) and pytest needs seconds, not a worker round-trip.

    Failing tests never fail the task - the file is correct by construction; the
    application behind them is what the acceptance check judges at the end.
    """
    # The result is stored under the agent the task is assigned to (the rule of
    # store_task_result), so the task is assigned to an online agent first, exactly
    # as if it were sent; the agent itself is not contacted.
    agent = repositories.get_agent(task.assigned_agent_id) if task.assigned_agent_id else None
    if not _usable(agent):
        repositories.mark_stale_agents_offline(get_settings().heartbeat_timeout_sec)
        candidates = [a for a in repositories.list_agents() if _usable(a)]
        choice = selector.select_agent(task, candidates)
        if choice is None:
            _fail(run, task, task.assigned_agent_id, "no online agent")
            return
        agent, reason = choice
        task = repositories.assign_task(task.id, agent.agent_id, f"reassigned at run: {reason}")
    elif task.status != TaskStatus.ASSIGNED:  # failed in an earlier run: back to assigned
        task = repositories.set_task_status(task.id, TaskStatus.ASSIGNED)
    task = repositories.increment_attempt(task.id)
    started = time.monotonic()
    try:
        summary = testrun.run_tests(run.project_id)
    except Exception as exc:  # a broken workspace must not break the run
        _fail(run, task, task.assigned_agent_id, f"the test run crashed: {exc}")
        return
    elapsed = int((time.monotonic() - started) * 1000)
    try:
        results.store_task_result(TaskResult(
            task_id=task.id, agent_id=task.assigned_agent_id or "", success=True,
            summary=f"pytest: {summary}", files=[], duration_ms=elapsed, tokens_used=0),
            run_id=run.run_id)
    except Exception as exc:
        _fail(run, task, task.assigned_agent_id, f"the test result could not be stored: {exc}")
        return
    run.status[task.id] = TaskStatus.COMPLETED
    results.record_event("test_run", f"{task.title}: pytest {summary}",
                         project_id=run.project_id, task_id=task.id)
    logger.info("Testing task %s ran on the master: pytest %s (%.1fs)",
                task.title, summary, elapsed / 1000)


def _dependency_chain(run: _Run, task: Task) -> tuple[list[str], list[str]]:
    """(direct, transitive) task ids of the dependency chain of `task`."""
    depends = {t.id: t.depends_on for t in repositories.list_tasks(run.project_id)}
    direct: list[str] = []
    transitive: list[str] = []
    stack = [(dep, True) for dep in task.depends_on]
    while stack:
        dep, is_direct = stack.pop(0)
        if dep in direct or dep in transitive:
            continue
        (direct if is_direct else transitive).append(dep)
        stack.extend((inner, False) for inner in depends.get(dep, []))
    return direct, transitive


def _dependency_files(run: _Run, task: Task) -> list[GeneratedFile]:
    """Files of every completed task this one depends on, directly or through others."""
    direct, transitive = _dependency_chain(run, task)
    files: dict[str, GeneratedFile] = {}
    for dep in transitive + direct:  # earlier tasks first; a later file of one path wins
        for file in run.files.get(dep, []):
            files[file.path] = file
    return list(files.values())


def _context_digest(run: _Run, task: Task, files: list[GeneratedFile]) -> str:
    """The context digest for the task's prompt (empty when nothing is summarized).

    The files of the DIRECT dependencies still travel in full (the model must match
    their exact names, contract section 12.2); only the transitive ones shrink to
    the digest. A revision task never gets one: it must see the current files whole.
    """
    if task.type in (TaskType.REVISION, TaskType.CODE_REVIEW) or not files:
        return ""
    # (a revision must see the current files whole; a reviewer reads the code itself,
    # not a summary of it)
    direct, _ = _dependency_chain(run, task)
    full_paths = [f.path for dep in direct for f in run.files.get(dep, [])]
    summarized = [f for f in files if f.path not in full_paths]
    if not summarized:
        return ""
    return digest.build(summarized, full_paths)


def _usable(agent: Agent | None) -> bool:
    return agent is not None and agent.status != AgentStatus.OFFLINE and bool(agent.a2a_url)


def _description(run: _Run, task: Task) -> str:
    """The task description, with the problems of its last answer when it was sent back."""
    problems = run.feedback.get(task.id)
    if not problems:
        return task.description
    lines = "\n".join(f"- {problem}" for problem in problems)
    return (f"{task.description}\n\nThe previous answer failed these checks. Fix every one "
            f"of them and answer again:\n{lines}")


def _agent_token(run: _Run, agent: Agent) -> str:
    """The token to reach THIS agent: its own issued token, or the shared one.

    Sprint 5: a leaked shared token must not open every worker; the master talks
    to each agent with the token it minted at that agent's last registration.
    """
    return repositories.get_agent_token(agent.agent_id) or run.token


def _send(run: _Run, task: Task) -> None:
    agent = repositories.get_agent(task.assigned_agent_id) if task.assigned_agent_id else None
    if not _usable(agent):
        repositories.mark_stale_agents_offline(get_settings().heartbeat_timeout_sec)
        candidates = [a for a in repositories.list_agents() if _usable(a)]
        choice = selector.select_agent(task, candidates)
        if choice is None:
            _fail(run, task, task.assigned_agent_id, "no online agent")
            return
        agent, reason = choice
        task = repositories.assign_task(task.id, agent.agent_id, f"reassigned at run: {reason}")
        logger.info("Task %s reassigned to %s", task.title, agent.agent_id)

    payload = DapTaskPayload(
        task_id=task.id, project_id=run.project_id, type=task.type, title=task.title,
        description=_description(run, task), requirement_text=run.requirement_text,
        # A revision task rewrites the application files that exist right now (Sprint 4);
        # a normal task fills the fixed file of its type (contract section 12).
        target_files=followup.revision_files(run.project_id)
        if task.type == TaskType.REVISION else integrator.TEMPLATE_FILES.get(task.type, []),
        dependency_files=_dependency_files(run, task),
    )
    payload.context_digest = _context_digest(run, task, payload.dependency_files)
    task = repositories.increment_attempt(task.id)  # the fresh count decides on a retry
    token = _agent_token(run, agent)
    try:
        remote = run.client.send_task(agent.a2a_url, payload, token)
    except a2a_client.A2AError as exc:
        _fail(run, task, agent.agent_id, f"could not send the task: {exc}")
        return
    repositories.set_task_status(task.id, TaskStatus.IN_PROGRESS, remote_task_id=remote.id)
    run.status[task.id] = TaskStatus.IN_PROGRESS
    run.sent[task.id] = _Sent(agent=agent, remote_id=remote.id, sent_at=time.monotonic(),
                              token=token)
    run.feedback.pop(task.id, None)
    logger.info("Sent %s to %s at %s (remote task %s)", task.title, agent.agent_id,
                agent.a2a_url, remote.id)


# ------------------------------------------------------------------- following


def _poll_sent_tasks(run: _Run) -> None:
    for task_id, sent in list(run.sent.items()):
        task = repositories.get_task(task_id)
        try:
            remote = run.client.get_task(sent.agent.a2a_url, sent.remote_id, sent.token)
        except a2a_client.A2AError as exc:
            sent.unreachable += 1
            logger.warning("Task %s: %s (%d/%d)", task.title, exc, sent.unreachable,
                           UNREACHABLE_LIMIT)
            if sent.unreachable >= UNREACHABLE_LIMIT:
                del run.sent[task_id]
                _fail(run, task, sent.agent.agent_id, f"worker unreachable: {exc}")
            continue
        sent.unreachable = 0
        status = A2A_TO_TASK_STATUS[remote.status.state]
        if status == TaskStatus.COMPLETED:
            del run.sent[task_id]
            _complete(run, task, sent, remote)
        elif status == TaskStatus.FAILED:
            del run.sent[task_id]
            _fail(run, task, sent.agent.agent_id, _error_text(remote), sent)
        elif time.monotonic() - sent.sent_at > run.timeout:
            if not sent.deadline:
                sent.deadline = sent.sent_at + 3 * run.timeout  # three timeouts in total
            if time.monotonic() < sent.deadline and _liveness(run, sent):
                sent.sent_at = time.monotonic()  # still writing: the timeout starts again
                logger.info("Task %s is still generating; its timeout starts again", task.title)
                continue
            del run.sent[task_id]
            _fail(run, task, sent.agent.agent_id,
                  f"timeout: not finished after {run.timeout:g} s", sent)


def _error_text(remote: A2ATask) -> str:
    message = remote.status.message
    texts = [p.text for p in message.parts if p.text] if message else []
    return "; ".join(texts) or f"the worker reported {remote.status.state.value}"


def _complete(run: _Run, task: Task, sent: _Sent, remote: A2ATask) -> None:
    data = first_data(remote.artifacts[0].parts) if remote.artifacts else None
    review_summary: str | None = None
    try:
        output = DapTaskOutput.model_validate(data)
        if task.type == TaskType.CODE_REVIEW:
            review_summary = output.summary  # handled after the result is stored
        problems = [] if task.type == TaskType.CODE_REVIEW else _check(run, task, output.files)
        if problems and task.attempt < MAX_TASK_ATTEMPTS:
            _send_back(run, task, sent, problems)
            return
        result = TaskResult(
            task_id=task.id, agent_id=sent.agent.agent_id, success=True, summary=output.summary,
            files=output.files, duration_ms=max(output.duration_ms, 0),
            tokens_used=max(output.prompt_tokens + output.completion_tokens, 0),
        )
        if output.files:  # a review returns no files: nothing to commit (and no empty commit)
            integrator.commit_task(run.project_id, task, sent.agent.agent_id, output.files,
                                   agent=sent.agent)
        results.store_task_result(result, run_id=run.run_id)
    except Exception as exc:  # bad output, unsafe path, disk problem
        _fail(run, task, sent.agent.agent_id, f"result could not be stored: {exc}", sent)
        return
    run.files[task.id] = output.files
    run.status[task.id] = TaskStatus.COMPLETED
    logger.info("Completed %s by %s", task.title, sent.agent.agent_id)
    if problems:
        message = f"{'; '.join(problems)}; kept after {task.attempt} attempts"
    else:
        message = "the output matches the sketch"
    results.record_event("task_check", f"{task.title}: {message}",
                         project_id=run.project_id, task_id=task.id)
    if review_summary is not None:
        _apply_review(run, task, review_summary)
    elif task.type in REVIEWED_TYPES:
        _enqueue_review(run, task)


def _apply_review(run: _Run, review: Task, summary: str) -> None:
    """A review said OK or listed problems for the task it reviewed.

    Problems send the reviewed task back to its writer with the review as feedback
    (like a failed sketch check), while its attempts allow it; after the last
    attempt the problems are only recorded - a review never fails a task, and the
    acceptance check after the run still decides over the whole application.
    """
    reviewed = repositories.get_task(review.depends_on[0]) if review.depends_on else None
    problems = [line.strip().lstrip("- ").strip() for line in summary.splitlines()
                if line.strip().startswith("-")] if summary.startswith("PROBLEMS") else []
    if not problems or reviewed is None:
        results.record_event("code_review", f"{review.title}: {summary.splitlines()[0][:400]}",
                             project_id=run.project_id, task_id=review.id)
        return
    fresh = repositories.get_task(reviewed.id)
    if fresh is None or fresh.attempt >= MAX_TASK_ATTEMPTS \
            or run.status.get(reviewed.id) not in (None, TaskStatus.COMPLETED):
        results.record_event("code_review", f"{review.title}: problems kept ({len(problems)} "
                             "after the attempts were spent)",
                             project_id=run.project_id, task_id=review.id)
        return
    run.feedback[reviewed.id] = problems
    # The attempt that was just reviewed already stored its result; the fixed
    # re-answer is a different (better) result for the same task/run, so the old
    # one must go or the store would refuse it ("a different result exists").
    results.delete_task_result(reviewed.id, run_id=run.run_id)
    repositories.set_task_status(reviewed.id, TaskStatus.ASSIGNED)
    run.waiting[reviewed.id] = repositories.get_task(reviewed.id)
    run.status[reviewed.id] = TaskStatus.ASSIGNED
    results.record_event("code_review", f"{review.title}: sent back with "
                         f"{len(problems)} problem(s)",
                         project_id=run.project_id, task_id=review.id)
    logger.info("Review of %s sent it back: %s", reviewed.title, "; ".join(problems))


def _acceptance_feedback(run: _Run, report: dict) -> bool:
    """Failed acceptance checks send the owning task back with the failures.

    The page check (GET /) belongs to the frontend task; list/search/get checks
    to the backend one; and create/update/delete to the database task, because
    the CRUD functions live in backend/database.py - a live run first sent the
    backend task back, but a worker may only write its own target files, so it
    could not fix a bug inside a dependency file and the round was wasted.
    """
    checks = [c for c in report.get("checks", []) if c.get("result") == "fail"]
    if not checks:
        return False
    details = [f"{c.get('record') or 'app'}/{c['step']}: {c['detail']}" for c in checks]
    broken = [c for c in checks if "500" in c.get("detail", "")]
    if broken:  # a recurring generated-code bug: the SQL parameter order in the CRUD helpers
        details.append("a 500 usually means an exception in the route or in "
                       "backend/database.py - check the SQL parameter order in the "
                       "update_/add_ functions: the WHERE id placeholder comes AFTER "
                       "the SET values")
    owners = []
    for step, task_type in (("page", TaskType.FRONTEND),
                            ("create", TaskType.DATABASE), ("update", TaskType.DATABASE),
                            ("delete", TaskType.DATABASE), ("stats", TaskType.BACKEND),
                            ("list", TaskType.BACKEND), ("search", TaskType.BACKEND),
                            ("get", TaskType.BACKEND)):
        if any(c["step"] == step for c in checks) and task_type not in owners:
            owners.append(task_type)
    sent_back = False
    for task_type in owners:
        task = next((t for t in repositories.list_tasks(run.project_id)
                     if t.type == task_type), None)
        if task is None or task.attempt >= MAX_TASK_ATTEMPTS \
                or run.status.get(task.id) != TaskStatus.COMPLETED:
            continue
        run.feedback[task.id] = details
        # the accepted attempt already stored its result; the fix replaces it
        results.delete_task_result(task.id, run_id=run.run_id)
        repositories.set_task_status(task.id, TaskStatus.ASSIGNED)
        run.waiting[task.id] = repositories.get_task(task.id)
        run.status[task.id] = TaskStatus.ASSIGNED
        results.record_event("acceptance_retry", f"{task.title}: sent back with "
                             f"{len(details)} failing check(s)", project_id=run.project_id,
                             task_id=task.id)
        logger.info("Acceptance failures sent %s back: %s", task.title, "; ".join(details))
        sent_back = True
    return sent_back


def _enqueue_review(run: _Run, task: Task) -> None:
    """One code_review task per code task (contract section 9): a second agent reads
    the finished files before the run ends. Created once per code task; a review
    failure never fails the reviewed task or the project."""
    if not run.files.get(task.id):
        return
    for existing in repositories.list_tasks(run.project_id):
        if existing.type == TaskType.CODE_REVIEW and task.id in existing.depends_on \
                and run.status.get(existing.id) in (TaskStatus.PENDING, TaskStatus.ASSIGNED,
                                                    TaskStatus.IN_PROGRESS, TaskStatus.COMPLETED):
            return  # this code task has its review already
    (review,) = repositories.create_tasks(run.project_id, [TaskCreate(
        id=str(uuid.uuid4()),
        title=f"Review: {task.title}",
        description=(f"Review the {task.type.value} task \"{task.title}\" of this "
                     "application against the requirement: correctness, the contract's "
                     "names (routes, functions, ids), and security (SQL injection, "
                     "missing auth). Answer 'OK: ...' or 'PROBLEMS:' with one '- ...' "
                     "line per problem."),
        type=TaskType.CODE_REVIEW,
        depends_on=[task.id],
    )])
    run.waiting[review.id] = review
    run.status[review.id] = TaskStatus.PENDING
    logger.info("Queued review %s of %s", review.title, task.title)


def _check(run: _Run, task: Task, files: list[GeneratedFile]) -> list[str]:
    """Problems the sketch check (core/taskcheck.py) finds in the files of a finished task.

    A check that cannot run reports none; it is logged and never fails the task."""
    try:
        records = acceptance.expected_records(repositories.list_tasks(run.project_id))
        return taskcheck.check_task(task.type, files, records)
    except Exception as exc:
        logger.warning("Check after %s of project %s could not run: %s",
                       task.title, run.project_id, exc)
        return []


def _send_back(run: _Run, task: Task, sent: _Sent, problems: list[str]) -> None:
    """The answer failed the sketch check and attempts are left: the same worker gets the
    task again, with the problems in its description (the answer is not committed)."""
    run.feedback[task.id] = problems
    repositories.set_task_status(task.id, TaskStatus.ASSIGNED)
    run.waiting[task.id] = repositories.get_task(task.id)
    run.status[task.id] = TaskStatus.ASSIGNED
    results.record_event(
        "task_check", f"{task.title}: {'; '.join(problems)}; sent back to "
        f"{sent.agent.agent_id} (attempt {task.attempt + 1} of {MAX_TASK_ATTEMPTS})",
        project_id=run.project_id, task_id=task.id)
    logger.info("Task %s sent back to %s: %s", task.title, sent.agent.agent_id,
                "; ".join(problems))


def _fail(run: _Run, task: Task, agent_id: str | None, error: str,
          sent: _Sent | None = None) -> None:
    """Mark the task failed; the reason is stored as a failed result when final.

    A worker-level failure is retried in the run on a different agent (Sprint 4),
    while the task has attempts left and another usable agent exists: the task
    goes back into the waiting queue with the new agent, the stored failure is
    only an event (the final result of this run is stored when the last try also
    fails), and the tasks that depend on it wait (their dependency is not finally
    failed yet).
    """
    run.status[task.id] = TaskStatus.FAILED
    if _retry_on_other_agent(run, task, agent_id, error, sent):
        repositories.set_task_status(task.id, TaskStatus.FAILED)
        results.record_event("task_failed", error, task_id=task.id)
        run.status[task.id] = TaskStatus.ASSIGNED  # the dependents wait for the retry
        logger.warning("Task %s failed (retrying): %s", task.title, error)
        return
    current = repositories.get_task(task.id)
    if agent_id and current is not None and current.assigned_agent_id == agent_id \
            and current.status in (TaskStatus.ASSIGNED, TaskStatus.IN_PROGRESS):
        elapsed = int((time.monotonic() - sent.sent_at) * 1000) if sent else 0
        results.store_task_result(TaskResult(
            task_id=task.id, agent_id=agent_id, success=False, summary=task.title,
            error=error, duration_ms=elapsed, tokens_used=0,
        ), run_id=run.run_id)  # also sets the task to failed
    else:
        repositories.set_task_status(task.id, TaskStatus.FAILED)
        results.record_event("task_failed", error, task_id=task.id)
    logger.warning("Task %s failed: %s", task.title, error)


def _retry_on_other_agent(run: _Run, task: Task, agent_id: str | None,
                          error: str, sent: _Sent | None) -> bool:
    """Send the failed task again on another agent within the same run; False when not.

    Only worker-level failures are retried (the model broke, bad output, timeout,
    unreachable worker, could not send); never cancelled tasks, dependency
    failures or "no online agent". The attempts total MAX_TASK_ATTEMPTS.
    """
    with _running_lock:
        cancelled = run.project_id in _cancelled
    worker_failure = sent is not None or error.startswith("could not send")
    if cancelled or error == CANCELLED or not worker_failure \
            or task.attempt >= MAX_TASK_ATTEMPTS:
        return False
    repositories.mark_stale_agents_offline(get_settings().heartbeat_timeout_sec)
    candidates = [a for a in repositories.list_agents()
                  if _usable(a) and a.agent_id != agent_id]
    choice = selector.select_agent(task, candidates)
    if choice is None:
        return False
    new_agent, reason = choice
    repositories.assign_task(task.id, new_agent.agent_id,
                             f"retry after: {error} ({reason})")
    run.waiting[task.id] = repositories.get_task(task.id)
    results.record_event("task_retry", f"attempt {task.attempt + 1} on {new_agent.agent_id}: "
                         f"{error}", task_id=task.id)
    logger.info("Task %s retried on %s", task.title, new_agent.agent_id)
    return True
