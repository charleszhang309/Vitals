from datetime import datetime
import json
import os
from pathlib import Path
from threading import Event, Thread
from time import perf_counter_ns

import pytest

from mac_agent import ai_tasks


NOW = 1_790_000_000


def write(path, *records, append=False, mtime=NOW):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab" if append else "wb") as stream:
        for record in records:
            stream.write(json.dumps(record).encode() + b"\n")
    os.utime(path, (mtime, mtime))
    return path


def codex_path(home, name, day=NOW):
    date = datetime.fromtimestamp(day).strftime("%Y/%m/%d")
    return home / "sessions" / date / f"rollout-{name}.jsonl"


def codex_meta(name="one", source="cli", originator="Codex Desktop"):
    return {"type": "session_meta", "payload": {"id": name, "cwd": "C:/synthetic/project",
                                               "source": source, "originator": originator}}


def event(kind, stamp=NOW, **payload):
    return {"type": "event_msg", "timestamp": stamp, "payload": {"type": kind, **payload}}


def response(kind, stamp=NOW, **payload):
    return {"type": "response_item", "timestamp": stamp, "payload": {"type": kind, **payload}}


def claude(kind, stamp=NOW, *, session="one", **options):
    return {"type": kind, "timestamp": stamp, "sessionId": session, "entrypoint": "jetbrains",
            "cwd": "/synthetic/project", **options}


def hook(kind, stamp=NOW, *, session="one", **options):
    return {"event": kind, "ts": stamp, "session_id": session, "cwd": "project", **options}


@pytest.fixture
def local(tmp_path):
    now = [NOW]
    codex_home, claude_home, hooks = tmp_path / "codex", tmp_path / "claude", tmp_path / "hooks.jsonl"
    collector = ai_tasks.AiTaskCollector(device_id="test-mac", device_name="Test Mac", codex_home=codex_home,
                                         claude_home=claude_home, hook_events_path=hooks, clock=lambda: now[0])
    yield collector, now, codex_home, claude_home, hooks
    collector.close()


def test_vitals_rollout_does_not_resume_on_restart(local):
    collector, _, home, _, _ = local
    write(codex_path(home, "one"), codex_meta(source="vscode", originator="vitals"), event("task_started"))
    assert collector.poll()
    row, = collector.snapshot()
    assert row["client"] == "vitals" and "managed" not in row
    assert (row["state"], row["detail"]) == ("error", "interrupted")


def test_codex_root_lifecycle_and_ages(local):
    collector, now, codex_home, _, _ = local
    path = write(codex_path(codex_home, "one"), codex_meta(), event("task_started", turn_id="root"))
    assert collector.poll()
    assert collector.snapshot() == [{
        "id": "codex:test-mac:one", "tool": "codex", "device_id": "test-mac", "device_name": "Test Mac",
        "project": "project", "client": "desktop", "title": None, "state": "running", "detail": None,
        "confidence": "confirmed", "turn_started_at": NOW * 1000, "last_activity_at": NOW * 1000, "ended_at": None,
    }]
    now[0] = NOW + 120
    assert not collector.poll()
    now[0] += 1
    assert collector.poll()
    assert (collector.snapshot()[0]["detail"], collector.snapshot()[0]["confidence"]) == ("quiet", "inferred")
    now[0] = NOW + 1801
    assert collector.poll()
    assert (collector.snapshot()[0]["state"], collector.snapshot()[0]["detail"]) == ("error", "stale")
    write(path, event("task_complete", now[0], turn_id="root"), append=True)
    assert collector.poll() and collector.snapshot()[0]["state"] == "completed"
    write(path, event("task_started", now[0], turn_id="new"),
          event("turn_aborted", now[0], turn_id="child", root_turn_id="new"),
          event("turn_aborted", now[0], turn_id="root"), append=True)
    assert collector.poll() and collector.snapshot()[0]["state"] == "running"
    write(path, event("turn_aborted", now[0], root_turn_id="new"), append=True)
    assert collector.poll()
    assert (collector.snapshot()[0]["detail"], collector.snapshot()[0]["confidence"]) == ("interrupted", "confirmed")


def test_codex_exec_takes_precedence_over_desktop_originator(local):
    collector, _, home, _, _ = local
    write(codex_path(home, "one"), codex_meta(source="exec", originator="Codex Desktop"),
          event("task_started"))
    assert collector.poll()
    assert collector.snapshot()[0]["client"] == "exec"


def test_codex_question_calls_and_agent_message(local):
    collector, _, codex_home, _, _ = local
    path = write(codex_path(codex_home, "one"), codex_meta(), event("task_started"),
                 response("function_call", call_id="a", name="request_user_input", arguments="secret"),
                 response("custom_tool_call", call_id="b", name="project_question"))
    assert collector.poll()
    assert collector.snapshot()[0]["state"] == "needs_user"
    write(path, response("function_call_output", call_id="a", output="private"), append=True)
    assert collector.poll() and collector.snapshot()[0]["state"] == "running"
    write(path, response("custom_tool_call_output", call_id="b"), append=True)
    assert not collector.poll()
    write(path, response("custom_tool_call", call_id="c", name="AskUserQuestion"), append=True)
    assert collector.poll() and collector.snapshot()[0]["detail"] == "question"
    write(path, response("custom_tool_call_output", call_id="c"), append=True)
    assert collector.poll() and collector.snapshot()[0]["state"] == "running"
    write(path, event("item_completed", item={"type": "AgentMessage", "questions": ["question text"]}), append=True)
    assert collector.poll() and collector.snapshot()[0]["detail"] == "question"
    write(path, event("user_message", message="<environment_context>Fake answer"), append=True)
    assert not collector.poll()
    write(path, event("user_message", message="Actual answer"), append=True)
    assert collector.poll() and collector.snapshot()[0]["state"] == "running"


def test_codex_title_archive_children_and_home(local, monkeypatch):
    _, _, codex_home, _, hooks = local
    long_title = "A  genuine\nuser message " + "x" * 45
    path = write(codex_path(codex_home, "one"), codex_meta(originator="vscode", source="vscode"),
                 event("item_completed", item={"type": "UserMessage", "text": "# AGENTS.md\nPrivate"}),
                 event("user_message", message="<user_instructions private"),
                 response("message", role="user", content=[{"text": "Legacy fallback"}]),
                 event("item_completed", item={"type": "UserMessage", "text": long_title}),
                 event("item_completed", item={"type": "UserMessage", "text": "Later prompt"}),
                 event("task_started"))
    write(path.with_suffix(".jsonl.zst"), codex_meta("archive"), event("task_started"))
    write(codex_path(codex_home, "child"), codex_meta("child", {"subagent": {"thread_spawn": {}}}),
          event("task_started"))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    collector = ai_tasks.AiTaskCollector(device_id="d", device_name="Device", claude_code=False,
                                         hook_events_path=hooks, clock=lambda: NOW)
    assert collector.poll()
    task, = collector.snapshot()
    assert task["title"] == " ".join(long_title.split())[:40] + "…"
    assert task["client"] == "ide"
    collector.close()


def test_codex_wrappers_do_not_supply_titles(local):
    collector, _, home, _, _ = local
    path = write(
        codex_path(home, "one"), codex_meta(), event("task_started"),
        event("item_completed", item={"type": "UserMessage", "text":
                                      '\n <codex_internal_context source="goal">Injected</codex_internal_context>'}),
        event("user_message", message=" <agent-instructions>Injected</agent-instructions>"),
        response("message", role="user", content=[{"text": " <_context2 />"}]),
    )
    assert collector.poll()
    assert collector.snapshot()[0]["title"] is None

    write(path, event("item_completed", item={"type": "UserMessage", "text": "Fix the collector"}), append=True)
    assert collector.poll()
    assert collector.snapshot()[0]["title"] == "Fix the collector"


def test_claude_harness_users_do_not_supply_titles_or_start_turns(local):
    collector, _, _, home, _ = local
    path = home / "projects" / "encoded" / "one.jsonl"
    write(path, claude("user", NOW - 1, message={"content": " <task-notification>Injected</task-notification>"}),
          claude("user", message={"content": "Fix the collector"}))
    assert collector.poll()
    assert collector.snapshot()[0]["title"] == "Fix the collector"

    tags = ("task-notification", "command-name", "command-message", "local-command-stdout",
            "local-command-caveat", "system-reminder", "bash-input", "bash-stdout", "nested-bash-stdout")
    for offset, tag in enumerate(tags, start=1):
        text = f'\n <{tag} source="test">Injected</{tag}>'
        content = text if offset % 2 else [{"type": "text", "text": text},
                                          {"type": "text", "text": "More harness output"}]
        write(path, claude("user", NOW + offset, message={"content": content},
                           origin="harness", promptSource="harness"), append=True)
        assert collector.poll()
        task, = collector.snapshot()
        assert task["turn_started_at"] == NOW * 1000
        assert task["last_activity_at"] == (NOW + offset) * 1000


@pytest.mark.parametrize("question", ["AskUserQuestion", "ExitPlanMode"])
def test_claude_transcript_lifecycle(local, question):
    collector, now, _, home, _ = local
    path = home / "projects" / "encoded" / "one.jsonl"
    write(path, claude("user", message={"content": "Side chain"}, isSidechain=True),
          claude("user", message={"content": "<command-name>/compact</command-name>"}),
          claude("user", message={"content": "Summary"}, isCompactSummary=True),
          claude("user", message={"content": "Internal"}, isMeta=True),
          claude("user", message={"content": [{"type": "text", "text": "Synthetic title"}]}),
          claude("assistant", message={"content": [{"type": "tool_use", "name": question, "id": "a"}]}))
    write(path.parent / "one" / "subagents" / "agent-a.jsonl",
          claude("user", session="child", message={"content": "Nested"}))
    assert collector.poll()
    task, = collector.snapshot()
    assert (task["title"], task["client"], task["detail"]) == ("Synthetic title", "ide", "question")
    write(path, claude("user", message={"content": [{"type": "tool_result", "tool_use_id": "a"}]}),
          claude("assistant", message={"content": [{"type": "tool_use", "name": "Read", "id": "b"}]}), append=True)
    now[0] += 121
    assert collector.poll() and collector.snapshot()[0]["detail"] == "quiet"
    write(path, claude("assistant", now[0], message={"stop_reason": "end_turn"}), append=True)
    assert collector.poll() and collector.snapshot()[0]["state"] == "completed"
    write(path, claude("user", now[0], message={"content": "Next turn"}),
          claude("assistant", now[0], isApiErrorMessage=True), append=True)
    assert collector.poll() and collector.snapshot()[0]["detail"] == "failed"
    write(path, claude("assistant", now[0] + 1, message={"stop_reason": "end_turn"}), append=True)
    assert collector.poll() and collector.snapshot()[0]["state"] == "completed"
    for flag in ("interruptedByCancel", "interruptedByShutdown"):
        now[0] += 2
        write(path, claude("user", now[0], message={"content": "Try again"}),
              claude("user", now[0], **{flag: True}), append=True)
        assert collector.poll() and collector.snapshot()[0]["detail"] == "interrupted"


@pytest.mark.parametrize(("assistant", "marker", "open_state"), [
    ({"content": "Partial response"}, " [Request interrupted by user]", "running"),
    ({"content": [{"type": "tool_use", "name": "AskUserQuestion", "id": "a"}]},
     [{"type": "text", "text": "\n[Request interrupted by user for tool use]\nExtra text"}], "needs_user"),
])
def test_claude_escape_finishes_open_turn(local, assistant, marker, open_state):
    collector, _, _, home, _ = local
    path = write(home / "projects" / "encoded" / "one.jsonl",
                 claude("user", message={"content": "First prompt"}),
                 claude("assistant", NOW + 1, message=assistant))
    assert collector.poll() and collector.snapshot()[0]["state"] == open_state

    write(path, claude("user", NOW + 2, message={"content": marker}), append=True)
    assert collector.poll()
    task, = collector.snapshot()
    assert (task["state"], task["detail"], task["confidence"]) == ("error", "interrupted", "confirmed")
    assert task["title"] == "First prompt"
    assert task["turn_started_at"] == NOW * 1000
    assert task["ended_at"] == task["last_activity_at"] == (NOW + 2) * 1000


def test_claude_escape_without_open_turn_only_updates_activity(local):
    collector, _, _, home, _ = local
    marker = {"content": "[Request interrupted by user]"}
    path = write(home / "projects" / "encoded" / "one.jsonl", claude("user", message=marker))
    collector.poll()
    assert collector.snapshot() == []

    write(path, claude("user", NOW + 1, message={"content": "First prompt"}),
          claude("assistant", NOW + 2, message={"stop_reason": "end_turn"}), append=True)
    assert collector.poll() and collector.snapshot()[0]["state"] == "completed"
    write(path, claude("user", NOW + 3, message=marker), append=True)
    assert collector.poll()
    task, = collector.snapshot()
    assert (task["state"], task["detail"], task["title"]) == ("completed", None, "First prompt")
    assert task["turn_started_at"] == (NOW + 1) * 1000
    assert task["ended_at"] == (NOW + 2) * 1000
    assert task["last_activity_at"] == (NOW + 3) * 1000


def test_claude_new_prompt_after_escape_starts_new_turn(local):
    collector, _, _, home, _ = local
    path = write(home / "projects" / "encoded" / "one.jsonl",
                 claude("user", message={"content": "First prompt"}),
                 claude("user", NOW + 1, message={"content": "[Request interrupted by user]"}))
    assert collector.poll() and collector.snapshot()[0]["state"] == "error"
    write(path, claude("user", NOW + 2, message={"content": "Try again"}), append=True)
    assert collector.poll()
    task, = collector.snapshot()
    assert (task["state"], task["detail"], task["title"]) == ("running", None, "First prompt")
    assert task["turn_started_at"] == task["last_activity_at"] == (NOW + 2) * 1000
    assert task["ended_at"] is None


def test_claude_dead_sidecar_and_hook_precedence(local, monkeypatch):
    collector, now, _, home, hooks = local
    path = write(home / "projects" / "encoded" / "one.jsonl", claude("user", message={"content": "First"}))
    assert collector.poll() and collector.snapshot()[0]["state"] == "running"
    write(hooks, hook("PermissionRequest", NOW + 1))
    assert collector.poll() and collector.snapshot()[0]["detail"] == "approval"
    assert collector.snapshot()[0]["confidence"] == "confirmed"
    write(path, claude("user", NOW + 2, message={"content": [{"type": "tool_result", "tool_use_id": "t"}]}),
          append=True)
    assert collector.poll() and collector.snapshot()[0]["state"] == "running"
    write(hooks, hook("Notification", NOW + 3, notification_type="idle_prompt"), append=True)
    assert not collector.poll()
    write(hooks, hook("Notification", NOW + 4, notification_type="permission_prompt"), append=True)
    assert collector.poll() and collector.snapshot()[0]["detail"] == "approval"
    write(hooks, hook("Stop", NOW + 5), hook("SessionEnd", NOW + 6), append=True)
    assert collector.poll() and collector.snapshot()[0]["state"] == "completed"
    write(hooks, hook("UserPromptSubmit", NOW + 7), hook("StopFailure", NOW + 8), append=True)
    assert collector.poll() and collector.snapshot()[0]["detail"] == "failed"
    assert collector.snapshot()[0]["turn_started_at"] == (NOW + 7) * 1000
    write(hooks, hook("UserPromptSubmit", NOW + 9), hook("SessionEnd", NOW + 10), append=True)
    assert collector.poll() and collector.snapshot()[0]["detail"] == "interrupted"
    write(hooks, hook("UserPromptSubmit", NOW + 11), append=True)
    write(home / "sessions" / "one.json", {"pid": 1234})
    monkeypatch.setattr(ai_tasks, "_pid_alive", lambda pid: False)
    assert collector.poll()
    assert (collector.snapshot()[0]["detail"], collector.snapshot()[0]["confidence"]) == ("interrupted", "inferred")
    monkeypatch.setattr(ai_tasks, "_pid_alive", lambda pid: True)
    assert collector.poll() and collector.snapshot()[0]["state"] == "running"
    now[0] += 1812
    assert collector.poll() and collector.snapshot()[0]["detail"] == "stale"


def test_partial_line_truncation_and_replacement(local):
    collector, _, codex_home, _, _ = local
    path = write(codex_path(codex_home, "one"), codex_meta(), event("task_started"))
    assert collector.poll()
    original_offset = path.stat().st_size
    terminal = json.dumps(event("task_complete")).encode()
    with path.open("ab") as stream:
        stream.write(terminal[:15])
    assert not collector.poll()
    reader = collector._files[path].tail
    assert reader.offset == original_offset + 15
    assert reader.partial == terminal[:15]
    with path.open("ab") as stream:
        stream.write(terminal[15:] + b"\n")
    assert collector.poll() and collector.snapshot()[0]["state"] == "completed"
    write(path, codex_meta("truncated"), event("task_started"))
    assert collector.poll() and collector.snapshot()[0]["id"].endswith(":truncated")
    replacement = write(path.with_suffix(".tmp"), codex_meta("replacement"), event("task_started"))
    replacement.replace(path)
    assert collector.poll() and collector.snapshot()[0]["id"].endswith(":replacement")
    prior_size = path.stat().st_size
    write(path, codex_meta("regrown"), event("task_started", extra="x" * 2048))
    assert path.stat().st_size > prior_size
    assert collector.poll() and collector.snapshot()[0]["id"].endswith(":regrown")


def test_large_file_reads_only_head_and_tail(local, monkeypatch):
    collector, _, codex_home, _, _ = local
    path = write(codex_path(codex_home, "large"), codex_meta(),
                 event("item_completed", item={"type": "UserMessage", "text": "Head title"}))
    with path.open("ab") as stream:
        for _ in range(1600):
            stream.write(b'{"type":"unknown","payload":"' + b"x" * 1000 + b'"}\n')
    write(path, event("task_started"), event("task_complete"), append=True)
    real_open = Path.open
    reads = []

    class Reader:
        def __init__(self, file):
            self.file = file

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.file.close()

        def __getattr__(self, name):
            return getattr(self.file, name)

        def read(self, size):
            reads.append((self.file.tell(), size))
            return self.file.read(size)

    def tracked_open(self, *args, **kwargs):
        file = real_open(self, *args, **kwargs)
        return Reader(file) if self == path else file

    monkeypatch.setattr(Path, "open", tracked_open)
    assert collector.poll()
    task, = collector.snapshot()
    assert task["title"] == "Head title" and task["state"] == "completed"
    assert sum(size for _, size in reads) == 64 * 1024 + 512 * 1024
    assert reads[0] == (0, 64 * 1024)
    assert reads[1][0] == path.stat().st_size - 512 * 1024
    reads.clear()
    assert not collector.poll() and not reads
    size = path.stat().st_size
    write(path, event("task_started", NOW + 1), append=True, mtime=NOW + 1)
    assert collector.poll() and collector.snapshot()[0]["state"] == "running"
    assert reads[0][0] == size - 64
    assert reads[1][0] == size


def test_retention_sort_cap_and_config(local):
    collector, _, codex_home, _, _ = local
    collector.configure(codex=True, claude_code=False, retention_hours=1)
    for i in range(55):
        write(codex_path(codex_home, f"done-{i}"), codex_meta(f"done-{i}"), event("task_complete", NOW - i))
    write(codex_path(codex_home, "old"), codex_meta("old"), event("task_complete", NOW - 3601))
    write(codex_path(codex_home, "old-error"), codex_meta("old-error"), event("turn_aborted", NOW - 3601))
    write(codex_path(codex_home, "question"), codex_meta("question"), event("task_started"),
          response("function_call", call_id="a", name="ask_user"))
    write(codex_path(codex_home, "run"), codex_meta("run"), event("task_started"))
    write(codex_path(codex_home, "error"), codex_meta("error"), event("turn_aborted"))
    assert collector.poll()
    tasks = collector.snapshot()
    assert len(tasks) == 50
    assert [task["state"] for task in tasks[:4]] == ["needs_user", "running", "error", "completed"]
    assert tasks[-1]["id"].endswith(":done-46")
    collector.configure(codex=False, claude_code=False, retention_hours=1)
    assert collector.poll() and collector.snapshot() == []


def test_discovery_limits_rescan_and_no_change_benchmark(local, monkeypatch):
    collector, now, codex_home, _, _ = local
    collector.configure(codex=True, claude_code=False, retention_hours=12)
    for i in range(300):
        write(codex_path(codex_home, f"{i:03}"), codex_meta(f"x-{i}"), event("task_started"),
              mtime=NOW if i >= 280 else NOW - 86400)
    write(codex_path(codex_home, "outside-folder", NOW - 2 * 86400),
          codex_meta("outside-folder"), event("task_started"))
    real_stat = ai_tasks._file_stat
    stats = []

    def count(path):
        stats.append(path)
        return real_stat(path)

    monkeypatch.setattr(ai_tasks, "_file_stat", count)
    assert collector.poll() and len(collector.snapshot()) == 20
    assert len(stats) == 200
    monkeypatch.setattr(ai_tasks, "_file_stat", real_stat)
    started = perf_counter_ns()
    for _ in range(100):
        assert not collector.poll()
    mean_us = (perf_counter_ns() - started) / 100 / 1000
    print(f"300 rollouts, 20 recent, 100 unchanged polls: {mean_us:.1f} µs mean per poll")
    new = write(codex_path(codex_home, "000"), codex_meta("new"), event("task_started", NOW + 1))
    write(codex_path(codex_home, "yesterday", NOW - 86400), codex_meta("yesterday"), event("task_started"))
    assert not collector.poll()
    now[0] += 60
    assert collector.poll()
    assert new in collector._files and len(collector.snapshot()) == 22


def test_runner_starts_once_and_stop_joins(local):
    collector, _, codex_home, _, _ = local
    write(codex_path(codex_home, "one"), codex_meta(), event("task_started"))
    notified = Event()
    changes = []

    def change(tasks):
        changes.append(tasks)
        notified.set()

    runner = ai_tasks.AiTaskRunner(collector, change)
    runner.start()
    thread = runner._thread
    try:
        runner.start()
        assert thread is runner._thread and thread.daemon
        assert notified.wait(2)
    finally:
        runner.stop()
    assert not thread.is_alive() and len(changes) == 1


@pytest.mark.parametrize(("title", "sanitized"), [
    (r"See /private/a.txt ~/hidden/b.txt C:\private\c.txt \\host\share\d.txt", "See a.txt b.txt c.txt d.txt"),
    ('Read "C:\\Private Folder\\report.txt"', "Read report.txt"),
    (r"Read C:\Very Private Folder\report.txt", "Read report.txt"),
    ("Read (/private/archive(old)/draft[2]/report.txt)", "Read (report.txt)"),
    ("Read C://private/report.txt", "Read report.txt"),
    ("Read file:///private/space%20here.txt?token=hidden", "Read space here.txt"),
    ("Go https://alice:secret@host/a?token=hidden#fragment", "Go https://host/a"),
    ("Go https://alice:secret,with;punctuation@host/a?token=hidden", "Go https://host/a"),
    ("Read /" + "private/" * 20 + "report", "Read report"),
])
def test_titles_hide_paths_and_credentials_before_truncation(local, title, sanitized):
    collector, _, codex_home, claude_home, _ = local
    write(codex_path(codex_home, "one"), codex_meta(), event("user_message", message=title), event("task_started"))
    write(claude_home / "projects" / "one" / "one.jsonl", claude("user", message={"content": title}))
    assert collector.poll()
    assert [task["title"] for task in collector.snapshot()] == [sanitized, sanitized]


def test_child_turn_cannot_change_root_title_question_or_age(local):
    collector, now, home, _, _ = local
    path = write(codex_path(home, "one"), codex_meta(), event("task_started", turn_id="root"),
                 event("user_message", turn_id="root", message="Root title"),
                 event("item_completed", turn_id="root", item={"type": "AgentMessage", "questions": ["x"]}))
    assert collector.poll() and collector.snapshot()[0]["detail"] == "question"
    now[0] += 1801
    write(path, event("item_completed", now[0], turn_id="child", root_turn_id="root",
                      item={"type": "UserMessage", "text": "Child title"}),
          response("function_call", now[0], turn_id="child", root_turn_id="root",
                   name="ask_user", call_id="child"), append=True, mtime=now[0])
    assert collector.poll()
    task, = collector.snapshot()
    assert (task["title"], task["detail"], task["last_activity_at"]) == ("Root title", "stale", NOW * 1000)
    now[0] = NOW
    assert collector.poll() and collector.snapshot()[0]["detail"] == "question"
    write(path, event("user_message", turn_id="root", message="Actual answer"), append=True)
    assert collector.poll() and collector.snapshot()[0]["state"] == "running"


@pytest.mark.parametrize("failure", [{"error": {"message": "private"}}, {"status": "failed"}, {"status": "blocked"}])
def test_codex_completion_failure_and_terminal_timing(local, failure):
    collector, _, home, _, _ = local
    write(codex_path(home, "one"), codex_meta(),
          event("task_complete", turn_id="root", completed_at=NOW - 1, duration_ms=3000, **failure))
    assert collector.poll()
    task, = collector.snapshot()
    assert (task["state"], task["detail"]) == ("error", "failed")
    assert (task["turn_started_at"], task["ended_at"], task["last_activity_at"]) == (
        (NOW - 4) * 1000, (NOW - 1) * 1000, (NOW - 1) * 1000)


def test_codex_recovers_missing_start_on_first_read_and_large_growth(local):
    collector, _, home, _, _ = local
    path = write(codex_path(home, "one"), codex_meta(), event("user_message", message="Head title"))
    for i, size in enumerate((2, 9)):
        with path.open("ab") as stream:
            stream.write(b"\n" * (size * 1024 * 1024))
        write(path, event("agent_message", NOW + i * 10 + 2, turn_id=f"turn-{i}"),
              event("agent_message", NOW + i * 10 + 1, turn_id=f"turn-{i}"), append=True)
        assert collector.poll()
        task, = collector.snapshot()
        assert (task["state"], task["confidence"], task["title"]) == ("running", "inferred", "Head title")
        assert task["turn_started_at"] == (NOW + i * 10 + 1) * 1000


def test_poll_limits_bytes_and_drains_without_new_mtime(local, monkeypatch):
    collector, _, home, _, _ = local
    paths = [write(codex_path(home, f"file-{i}"), codex_meta(f"file-{i}"), event("task_started"))
             for i in range(6)]
    assert collector.poll()
    for path in paths:
        with path.open("ab") as stream:
            stream.write(b"\n" * (ai_tasks._FILE_BYTES + 100))
        write(path, event("task_complete"), append=True)
    original_read = ai_tasks._ReadBudget.read
    counts = {}

    def count(budget, stream, size):
        data = original_read(budget, stream, size)
        counts[stream.name] = counts.get(stream.name, 0) + len(data)
        return data

    monkeypatch.setattr(ai_tasks._ReadBudget, "read", count)
    collector.poll()
    assert sum(counts.values()) == ai_tasks._POLL_BYTES and max(counts.values()) == ai_tasks._FILE_BYTES
    for _ in range(4):
        counts.clear()
        collector.poll()
        assert sum(counts.values()) <= ai_tasks._POLL_BYTES
    assert {task["state"] for task in collector.snapshot()} == {"completed"}


def test_stop_returns_while_read_is_blocked(local, monkeypatch):
    collector, _, home, _, _ = local
    write(codex_path(home, "one"), codex_meta(), event("task_started"))
    entered, release, stop_returned = Event(), Event(), Event()
    original = ai_tasks._file_stat

    def blocked(path):
        entered.set()
        release.wait(3)
        return original(path)

    monkeypatch.setattr(ai_tasks, "_file_stat", blocked)
    runner = ai_tasks.AiTaskRunner(collector, lambda tasks: pytest.fail("Published after stopping"))
    runner.start()

    def stop():
        runner.stop(0.01)
        collector.close()
        stop_returned.set()

    stopper = Thread(target=stop)
    try:
        assert entered.wait(2)
        stopper.start()
        assert stop_returned.wait(1)
        assert runner._thread.is_alive()
    finally:
        release.set()
        runner._thread.join(2)
        if stopper.ident:
            stopper.join(2)
    assert not runner._thread.is_alive()


def test_discovers_indexed_old_codex_and_new_claude_in_large_project(local, monkeypatch):
    collector, now, codex_home, claude_home, _ = local
    date = NOW - 100 * 86400
    old = write(codex_path(codex_home, "resumed", date), codex_meta("resumed"), event("task_started"))
    write(codex_path(codex_home, "expired", date), codex_meta("expired"), event("task_started"))
    write(codex_home / "session_index.jsonl", {"id": "resumed", "updated_at": NOW},
          {"id": "expired", "updated_at": date})
    project = claude_home / "projects" / "large"
    for i in range(250):
        write(project / f"{i}.jsonl", claude("user", message={"content": "old"}), mtime=date)
    assert collector.poll() and old in collector._files
    seen = []
    original = ai_tasks._entries

    def entries(*args, **kwargs):
        seen.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(ai_tasks, "_entries", entries)
    now[0] += 60
    assert not collector.poll() and project not in seen
    write(project / "fresh.jsonl", claude("user", now[0], session="fresh", message={"content": "New"}), mtime=now[0])
    now[0] += 60
    assert collector.poll()
    assert {task["id"].split(":")[-1] for task in collector.snapshot()} == {"resumed", "fresh"}


@pytest.mark.parametrize("tool_id", [None, "approved"])
def test_claude_approval_survives_parallel_results_and_quiet_without_tools(local, tool_id):
    collector, now, _, home, hooks = local
    path = home / "projects" / "encoded" / "one.jsonl"
    write(path, claude("user", message={"content": "First"}),
          claude("assistant", message={"content": [
              {"type": "tool_use", "id": "approved", "name": "Bash"},
              {"type": "tool_use", "id": "parallel", "name": "Bash" if tool_id else "Read"},
          ]}))
    write(hooks, hook("PermissionRequest", NOW + 1, tool_name="Bash", tool_use_id=tool_id))
    assert collector.poll() and collector.snapshot()[0]["detail"] == "approval"

    def tool_result(stamp, identifier):
        return claude("user", stamp, message={"content": [{"type": "tool_result", "tool_use_id": identifier}]})

    write(path, tool_result(NOW + 2, "parallel"), append=True)
    assert collector.poll() and collector.snapshot()[0]["detail"] == "approval"
    write(path, tool_result(NOW + 3, "approved"), append=True)
    assert collector.poll() and collector.snapshot()[0]["detail"] is None
    now[0] = NOW + 124
    assert collector.poll() and collector.snapshot()[0]["detail"] == "quiet"


def test_claude_hook_tail_follows_rotated_identity(local):
    collector, _, _, _, hooks = local
    write(hooks, hook("UserPromptSubmit"))
    assert collector.poll() and collector.snapshot()[0]["state"] == "running"
    tail = next(iter(collector._hook_tails.values()))
    write(hooks, hook("PermissionRequest", NOW + 1), append=True)
    hooks.rename(hooks.with_suffix(".jsonl.1"))
    write(hooks, hook("UserPromptSubmit", NOW + 2, session="two"))
    assert collector.poll()
    assert tail in collector._hook_tails.values()
    assert [(task["id"].split(":")[-1], task["detail"]) for task in collector.snapshot()] == [
        ("one", "approval"), ("two", None),
    ]


def test_vitals_unanswered_async_question_and_private_followup(local):
    collector, _, home, _, _ = local
    path = write(codex_path(home, "one"), codex_meta(source="vscode", originator="vitals"),
                 event("task_started"), event("user_message", message="# AGENTS.md"),
                 event("item_completed", item={"type": "AgentMessage", "delivery": "async", "questions": ["?"]}),
                 event("task_complete"))
    assert collector.poll()
    row, = collector.snapshot()
    assert row["detail"] == "interrupted" and row["title"] is None
    write(path, event("task_started"), event("user_message", message="Private reply"),
          event("task_complete"), append=True)
    assert collector.poll()
    row, = collector.snapshot()
    assert row["state"] == "completed" and row["title"] is None
