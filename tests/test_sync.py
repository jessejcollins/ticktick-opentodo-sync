"""End-to-end passes against in-memory fakes of both APIs."""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fakes import FakeOpenTodo, FakeTickTick, deny_writes

from ticktick_opentodo_sync.http import ApiError
from ticktick_opentodo_sync.opentodo import PLACEHOLDER
from ticktick_opentodo_sync.state import State
from ticktick_opentodo_sync.sync import CREATED_LABELS, PassResult, Syncer, deletes_in_last_day

NY = "America/New_York"


class Env:
    def __init__(self, tmp: Path) -> None:
        self.tt = FakeTickTick()
        self.ot = FakeOpenTodo()
        self.state = State(tmp / "state.db")
        self.max_destructive = 10

    def run(self, *, dry_run: bool = False, allow_bulk: bool = False) -> PassResult:
        syncer = Syncer(self.tt, self.ot, self.state, max_destructive=self.max_destructive)
        return syncer.run(dry_run=dry_run, allow_bulk=allow_bulk)

    def assert_quiet(self) -> None:
        """A follow-up pass must not write anything (loop prevention)."""
        tt_w, ot_w = len(self.tt.writes), len(self.ot.writes)
        res = self.run()
        assert not res.changed and res.ok, res.summary()
        assert (len(self.tt.writes), len(self.ot.writes)) == (tt_w, ot_w)

    def ot_by_title(self, title: str) -> dict[str, Any]:
        return next(t for t in self.ot.tasks_.values() if t["title"] == title)


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    e = Env(tmp_path)
    yield e
    e.state.close()


def seed(env: Env) -> tuple[str, str]:
    work = env.tt.add_project("Work")
    a = env.tt.add_task("Inbox thing")
    b = env.tt.add_task(
        "Report",
        work,
        content="Q3 numbers",
        priority=5,
        tags=["Office"],
        dueDate="2026-11-25T14:00:00+0000",
        isAllDay=False,
        timeZone=NY,
    )
    res = env.run()
    assert res.ok and res.ot.created == 2, res.summary()
    return a, b


def test_seed_creates_everything_in_opentodo(env: Env) -> None:
    seed(env)
    assert [p["name"] for p in env.ot.projects_.values()] == ["Work"]
    inbox = env.ot_by_title("Inbox thing")
    report = env.ot_by_title("Report")
    assert inbox["project_id"] is None
    assert report["project_id"] == next(iter(env.ot.projects_))
    assert report["priority"] == 1
    assert report["description"] == "Q3 numbers"
    assert report["due"] == {"date": "2026-11-25", "time": "09:00", "tz": NY}
    assert [env.ot.label_name(x) for x in report["labels"]] == ["office"]
    assert env.state.pair_count() == 2
    assert env.state.get_meta("tt_inbox_id") == "inbox100"
    env.assert_quiet()


def test_summary_counts_the_opentodo_tasks_read(env: Env) -> None:
    """All of them are held in memory every pass, and the count only grows."""
    seed(env)
    env.ot.delete_task(env.ot_by_title("Inbox thing")["id"])  # trashed: still sent
    res = env.run()
    assert res.ot_tasks_read == len(env.ot.tasks_) == 2
    assert "OpenTodo tasks read=2" in res.summary()


def test_placeholder_project_name_is_repaired(env: Env) -> None:
    """A browser saved the create placeholder over a paired project's name."""
    seed(env)
    pid = next(iter(env.ot.projects_))
    env.ot.projects_[pid]["name"] = PLACEHOLDER
    env.ot.add_project(PLACEHOLDER)  # not paired: left alone
    env.run()
    assert sorted(p["name"] for p in env.ot.projects_.values()) == sorted(["Work", PLACEHOLDER])
    assert env.ot_by_title("Report")["project_id"] == pid
    assert [p["name"] for p in env.tt.projects_.values()] == ["Work"]
    env.assert_quiet()


def test_placeholder_label_name_is_repaired(env: Env) -> None:
    """Its tasks were skipped for good: labels had no repair (review #28)."""
    _, report = seed(env)  # "Report" carries the new label "office"
    (lid,) = env.ot.labels_
    assert env.state.get_meta_json(CREATED_LABELS) == {lid: "office"}
    env.ot.labels_[lid]["name"] = PLACEHOLDER  # a browser saved the placeholder back
    env.tt.tasks[report]["title"] = "Q3 report"
    res = env.run()
    assert res.ok and res.ot.updated == 1, res.summary()
    assert env.ot.labels_[lid]["name"] == "office"
    assert env.ot_by_title("Q3 report")["labels"] == [lid]
    assert env.state.get_meta_json(CREATED_LABELS) is None
    env.assert_quiet()


def test_created_labels_are_forgotten_once_seen(env: Env) -> None:
    seed(env)
    assert env.state.get_meta_json(CREATED_LABELS)
    env.run()
    assert env.state.get_meta_json(CREATED_LABELS) is None


def test_creates_are_rechecked_only_by_real_passes(env: Env) -> None:
    env.tt.add_task("x")
    env.run(dry_run=True)
    assert env.ot.rechecks == 0
    env.run()
    assert env.ot.rechecks == 1  # at the end of the pass
    env.tt.add_task("y", env.tt.add_project("Work"))
    env.run()
    assert env.ot.rechecks == 3  # also before reading the new project back


def test_dry_run_writes_nothing(env: Env) -> None:
    env.tt.add_task("x", env.tt.add_project("Work"))
    res = env.run(dry_run=True)
    assert res.ot.created == 1
    assert env.ot.writes == [] and env.tt.writes == []
    assert env.state.pair_count() == 0 and env.state.project_pairs() == {}


def test_new_opentodo_task_goes_to_ticktick(env: Env) -> None:
    seed(env)
    otp = next(iter(env.ot.projects_))
    env.ot.add_task("From OT", otp, priority=2, due={"date": "2026-12-01"})
    res = env.run()
    assert res.tt.created == 1
    t = next(t for t in env.tt.tasks.values() if t["title"] == "From OT")
    assert env.tt.projects_[t["projectId"]]["name"] == "Work"
    assert t["priority"] == 3 and t["isAllDay"] is True
    env.assert_quiet()


def test_new_opentodo_project_is_created_in_ticktick(env: Env) -> None:
    seed(env)
    env.ot.add_task("Weed", env.ot.add_project("Garden"))
    env.run()
    garden = next(p for p in env.tt.projects_.values() if p["name"] == "Garden")
    assert any(t["projectId"] == garden["id"] for t in env.tt.tasks.values())
    env.assert_quiet()


def _delete_list(env: Env, n_tasks: int) -> str:
    """A synced TickTick list "Work" with ``n_tasks`` tasks, then deleted (with its tasks)."""
    work = env.tt.add_project("Work")
    tids = [env.tt.add_task(f"task {i}", work) for i in range(n_tasks)]
    env.run()
    del env.tt.projects_[work]
    for tid in tids:
        del env.tt.tasks[tid]
    return next(iter(env.ot.projects_))


def test_list_deleted_in_ticktick_archives_its_project(env: Env) -> None:
    """It used to come back: the OpenTodo project, now unpaired, was created as a new list."""
    otp = _delete_list(env, 2)
    env.ot.add_task("Draft", otp)  # added in OpenTodo since the last pass
    res = env.run()
    assert res.ok and res.ot.deleted == 2 and not res.tt.created, res.summary()
    assert env.ot.projects_[otp]["archived"] is True
    assert env.state.project_pairs() == {}
    assert not env.tt.projects_  # not recreated
    assert env.ot_by_title("Draft")["deleted_at"] is None  # left in the archived project
    env.assert_quiet()


def test_failed_archive_lets_the_pass_finish(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """It raised out of the pass: deletions went unrecorded, habits were skipped (review #24)."""
    otp = _delete_list(env, 2)
    env.tt.add_habit("Stretch")

    def refuse(project_id: str) -> dict[str, Any]:
        raise ApiError("OpenTodo", "PATCH", f"/api/v1/projects/{project_id}", 502, "bad gateway")

    monkeypatch.setattr(env.ot, "archive_project", refuse)
    res = env.run()
    assert res.errors == 1 and res.ot.deleted == 2 and res.habits_ot.created == 1, res.summary()
    assert deletes_in_last_day(env.state, int(time.time() * 1000)) == 2
    assert env.state.get_meta_json("last_change")["errors"] == 1
    assert not env.ot.projects_[otp]["archived"] and env.state.project_pairs()
    monkeypatch.undo()
    res = env.run()  # tried again
    assert res.ok and env.ot.projects_[otp]["archived"] and not env.state.project_pairs()
    env.assert_quiet()


def _work_and_home(env: Env) -> tuple[str, str, str]:
    """Lists Work (deleted in TickTick, with its task) and Home (task "Keep") after a sync:
    (Keep's TickTick id, Work's and Home's OpenTodo projects)."""
    home = env.tt.add_project("Home")
    keep = env.tt.add_task("Keep", home)
    _delete_list(env, 1)
    by_name = {p["name"]: p["id"] for p in env.ot.projects_.values()}
    return keep, by_name["Work"], by_name["Home"]


def test_move_into_a_retiring_project_is_moved_back(env: Env) -> None:
    """It was pushed to TickTick, where the list is gone: an error every pass, and the
    project never archived (review #25). TickTick wins: OpenTodo is moved back."""
    keep, work, home = _work_and_home(env)
    env.ot_by_title("Keep")["project_id"] = work  # moved in OpenTodo, before the archive
    res = env.run()
    assert res.ok and res.ot.deleted == 1 and res.conflicts == 1, res.summary()
    assert env.ot_by_title("Keep")["project_id"] == home
    assert env.tt.tasks[keep]["projectId"] in env.tt.projects_
    assert env.ot.projects_[work]["archived"] is True
    env.assert_quiet()


def test_unrelated_error_doesnt_hold_up_the_archive(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any error in the pass deferred it; only its own tasks' failures should (review #25)."""
    _, work, _ = _work_and_home(env)
    env.ot_by_title("Keep")["title"] = "Keep it"  # an edit whose TickTick write fails

    def refuse(task_id: str, body: dict[str, Any]) -> dict[str, Any]:
        raise ApiError("TickTick", "POST", f"/open/v1/task/{task_id}", 500, "boom")

    monkeypatch.setattr(env.tt, "update_task", refuse)
    res = env.run()
    assert res.errors == 1 and env.ot.projects_[work]["archived"] is True, res.summary()


def test_failure_in_a_retiring_project_holds_up_its_archive(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its tasks must go through the delete rules first: archived, they'd be out of scope."""
    work = _delete_list(env, 2)
    delete_task = env.ot.delete_task
    calls: list[str] = []

    def fail_once(task_id: str) -> None:
        calls.append(task_id)
        if len(calls) == 1:
            raise ApiError("OpenTodo", "DELETE", f"/api/v1/tasks/{task_id}", 500, "boom")
        delete_task(task_id)

    monkeypatch.setattr(env.ot, "delete_task", fail_once)
    res = env.run()
    assert res.errors == 1 and res.ot.deleted == 1, res.summary()
    assert env.ot.projects_[work]["archived"] is False
    res = env.run()
    assert res.ok and res.ot.deleted == 1 and env.ot.projects_[work]["archived"] is True
    env.assert_quiet()


def test_blocked_pass_writes_no_list_or_project_either(env: Env) -> None:
    """Lists and projects were created while collecting, before the guards ran."""
    otp = _delete_list(env, 12)
    writes = (len(env.tt.writes), len(env.ot.writes))
    res = env.run()
    assert res.blocked
    assert (len(env.tt.writes), len(env.ot.writes)) == writes
    res = env.run(allow_bulk=True)
    assert res.ok and res.ot.deleted == 12, res.summary()
    assert env.ot.projects_[otp]["archived"] is True and not env.tt.projects_
    env.assert_quiet()


def test_project_deleted_in_opentodo_is_restored(env: Env) -> None:
    """Deleting a project in OpenTodo only hides its tasks: TickTick wins, it comes back."""
    seed(env)
    otp = next(iter(env.ot.projects_))
    env.ot.projects_[otp]["deleted_at"] = 1
    res = env.run()
    assert res.ok and not res.tt.deleted and not res.ot.created, res.summary()
    assert env.ot.projects_[otp]["deleted_at"] is None
    assert env.ot_by_title("Report")["project_id"] == otp
    env.assert_quiet()


def test_project_purged_in_opentodo_is_recreated(env: Env) -> None:
    """Purging also purges its tasks: deleted in TickTick (bulk-guarded), the list stays."""
    seed(env)
    otp = next(iter(env.ot.projects_))
    del env.ot.projects_[otp]
    env.ot.tasks_ = {k: t for k, t in env.ot.tasks_.items() if t["project_id"] != otp}
    res = env.run()
    assert res.ok and res.tt.deleted == 1, res.summary()
    assert [p["name"] for p in env.ot.projects_.values()] == ["Work"]
    assert [p["name"] for p in env.tt.projects_.values()] == ["Work"]
    env.assert_quiet()


def test_list_missing_from_one_listing_is_not_archived(env: Env) -> None:
    """Its project was archived, and the list's tasks stopped syncing for good (review #23)."""
    work = env.tt.add_project("Work")
    tid = env.tt.add_task("Draft memo", work)
    env.run()
    (otp,) = env.ot.projects_
    hidden = env.tt.projects_.pop(work)  # one listing comes back without it
    res = env.run()
    assert res.ok and not env.ot.projects_[otp]["archived"], res.summary()
    assert env.state.project_pairs() == {work: otp}
    env.tt.projects_[work] = hidden
    env.tt.tasks[tid]["title"] = "Final memo"
    res = env.run()
    assert res.ok and res.ot.updated == 1, res.summary()
    assert [p["name"] for p in env.ot.projects_.values()] == ["Work"]
    assert env.ot_by_title("Final memo")["project_id"] == otp
    env.assert_quiet()


def test_project_missing_from_one_listing_is_kept(env: Env) -> None:
    """It became a new project, then a second TickTick list taking the tasks (review #23)."""
    work = env.tt.add_project("Work")
    tid = env.tt.add_task("Draft memo", work)
    env.run()
    (otp,) = env.ot.projects_
    env.ot.unlisted.add(otp)  # one listing leaves it out; it still exists
    res = env.run()
    assert res.ok and not any(w[0] == "create_project" for w in env.ot.writes[1:]), res.summary()
    env.ot.unlisted.clear()
    env.run()
    assert list(env.ot.projects_) == [otp] and list(env.tt.projects_) == [work]
    assert env.tt.tasks[tid]["projectId"] == work
    assert env.state.project_pairs() == {work: otp}
    env.assert_quiet()


def test_trashed_project_left_out_of_the_listing_is_restored(env: Env) -> None:
    """Whether OpenTodo lists trashed projects is unverified: a GET finds them either way."""
    seed(env)
    otp = next(iter(env.ot.projects_))
    env.ot.projects_[otp]["deleted_at"] = 1
    env.ot.unlisted.add(otp)
    res = env.run()
    assert res.ok and env.ot.projects_[otp]["deleted_at"] is None, res.summary()
    assert len(env.ot.projects_) == 1 and not res.tt.deleted
    env.ot.unlisted.clear()
    env.assert_quiet()


def test_new_list_never_pairs_with_an_archived_project(env: Env) -> None:
    """Its tasks would never sync: an archived project is out of scope."""
    old = env.ot.add_project("Groceries", archived=True)
    env.tt.add_task("milk", env.tt.add_project("Groceries"))
    env.run()
    milk = env.ot_by_title("milk")
    assert milk["project_id"] != old
    assert env.ot.projects_[milk["project_id"]]["name"] == "Groceries"
    assert env.ot.projects_[old]["archived"] is True
    env.assert_quiet()


def test_edit_in_opentodo_pushes_to_ticktick(env: Env) -> None:
    _, b = seed(env)
    env.ot_by_title("Report")["title"] = "Report v2"
    res = env.run()
    assert res.tt.updated == 1
    assert env.tt.tasks[b]["title"] == "Report v2"
    assert env.tt.tasks[b]["timeZone"] == NY  # untouched fields survive the merge
    env.assert_quiet()


def test_edit_in_ticktick_pushes_to_opentodo(env: Env) -> None:
    _, b = seed(env)
    env.tt.tasks[b]["tags"] = ["office", "urgent"]
    res = env.run()
    assert res.ot.updated == 1
    names = sorted(env.ot.label_name(x) for x in env.ot_by_title("Report")["labels"])
    assert names == ["office", "urgent"]
    env.assert_quiet()


def test_conflict_ticktick_wins(env: Env) -> None:
    _, b = seed(env)
    env.tt.tasks[b]["title"] = "TT wins"
    env.ot_by_title("Report")["description"] = "OT edit"
    res = env.run()
    assert res.conflicts == 1
    ot = env.ot_by_title("TT wins")
    assert ot["description"] == "Q3 numbers"
    env.assert_quiet()


def test_complete_in_opentodo_completes_in_ticktick(env: Env) -> None:
    _, b = seed(env)
    env.ot_by_title("Report")["completed_at"] = 123
    res = env.run()
    assert res.tt.completed == 1
    assert env.tt.tasks[b]["status"] == 2
    env.assert_quiet()  # gone from TickTick's undone list, but known completed: no lookups


def test_complete_in_ticktick_completes_in_opentodo(env: Env) -> None:
    _, b = seed(env)
    env.tt.tasks[b]["status"] = 2
    res = env.run()
    assert res.ot.completed == 1
    assert env.ot_by_title("Report")["completed_at"] is not None
    env.assert_quiet()


def test_wont_do_counts_as_completed(env: Env) -> None:
    _, b = seed(env)
    env.tt.tasks[b]["status"] = -1
    env.run()
    assert env.ot_by_title("Report")["completed_at"] is not None


def test_completed_then_deleted_in_ticktick_then_edited_in_opentodo(env: Env) -> None:
    """It failed every pass: a completed pair isn't fetched again, so the deletion went
    unseen, and writing the OpenTodo edit back found no TickTick task."""
    a, _ = seed(env)
    env.tt.tasks[a]["status"] = 2
    env.run()  # completed in OpenTodo too
    del env.tt.tasks[a]  # then deleted in TickTick
    env.ot_by_title("Inbox thing")["title"] = "Inbox thing, edited"
    res = env.run()
    assert res.ok and res.ot.deleted == 1, res.summary()  # deleted in TickTick wins
    assert env.ot_by_title("Inbox thing, edited")["deleted_at"] is not None
    env.assert_quiet()


def test_reopen_in_opentodo_reopens_in_ticktick(env: Env) -> None:
    _, b = seed(env)
    env.tt.tasks[b]["status"] = 2
    env.run()
    env.ot_by_title("Report")["completed_at"] = None
    res = env.run()
    assert res.tt.updated == 1
    assert env.tt.tasks[b]["status"] == 0
    env.assert_quiet()


def test_recurring_completion_in_opentodo_advances(env: Env) -> None:
    _, b = seed(env)
    env.tt.tasks[b]["repeatFlag"] = "RRULE:FREQ=DAILY"
    env.run()  # the rule goes to OpenTodo
    assert env.ot_by_title("Report")["recurrence"] == "every day"
    # A completion without OpenTodo's own repeat logic (as a plain REST client would do it).
    env.ot_by_title("Report")["completed_at"] = 1
    env.run()  # completes in TickTick, which advances the task by a day
    env.run()  # the advanced instance flows back and reopens the OpenTodo task
    ot = env.ot_by_title("Report")
    assert ot["completed_at"] is None
    assert ot["due"] == {"date": "2026-11-26", "time": "09:00", "tz": NY}
    env.assert_quiet()


def test_delete_in_ticktick_deletes_in_opentodo(env: Env) -> None:
    _, b = seed(env)
    del env.tt.tasks[b]
    res = env.run()
    assert res.ot.deleted == 1
    assert env.ot_by_title("Report")["deleted_at"] is not None
    assert env.state.pair_count() == 1
    env.assert_quiet()


def test_delete_in_opentodo_deletes_in_ticktick(env: Env) -> None:
    _, b = seed(env)
    env.ot_by_title("Report")["deleted_at"] = 1
    res = env.run()
    assert res.tt.deleted == 1 and b not in env.tt.tasks
    env.assert_quiet()


def test_delete_in_opentodo_but_changed_in_ticktick_recreates(env: Env) -> None:
    _, b = seed(env)
    env.ot_by_title("Report")["deleted_at"] = 1
    env.tt.tasks[b]["title"] = "Report (edited)"
    res = env.run()
    assert res.ot.created == 1 and b in env.tt.tasks
    assert env.ot_by_title("Report (edited)")["deleted_at"] is None
    env.assert_quiet()


def test_a_field_ticktick_ignores_is_reported(
    env: Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The readback's hash is recorded, so an ignored field left the apps different without a
    word. Whether TickTick clears a due date on ``dueDate: null`` is unverified."""
    seed(env)
    update = env.tt.update_task

    def keeps_its_due(task_id: str, body: dict[str, Any]) -> dict[str, Any]:
        if body.get("dueDate") is None:
            body = {k: v for k, v in body.items() if k not in ("dueDate", "startDate")}
        return update(task_id, body)

    monkeypatch.setattr(env.tt, "update_task", keeps_its_due)
    env.ot_by_title("Report")["priority"] = 2  # an ordinary edit: nothing to report
    env.run()
    assert "didn't take" not in caplog.text
    env.ot_by_title("Report")["due"] = None  # cleared in OpenTodo
    env.run()
    assert "TickTick didn't take the due of 'Report'" in caplog.text


def test_a_field_opentodo_ignores_is_reported(
    env: Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _, b = seed(env)
    update = env.ot.update_task

    def ignores_priority(task_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return update(task_id, {k: v for k, v in body.items() if k != "priority"})

    monkeypatch.setattr(env.ot, "update_task", ignores_priority)
    env.tt.tasks[b]["content"] = "Q4 numbers"  # an ordinary edit: nothing to report
    env.run()
    assert "didn't take" not in caplog.text
    env.tt.tasks[b]["priority"] = 1
    env.run()
    assert "OpenTodo didn't take the priority of 'Report'" in caplog.text


def test_move_between_projects_in_opentodo(env: Env) -> None:
    a, _ = seed(env)
    otp = next(iter(env.ot.projects_))
    env.ot_by_title("Inbox thing")["project_id"] = otp
    env.run()
    assert env.tt.projects_[env.tt.tasks[a]["projectId"]]["name"] == "Work"
    assert ("move", a) in env.tt.writes
    env.assert_quiet()


def _moved_in_ticktick(env: Env) -> str:
    """'Report' moved from Work to a new list Home in the TickTick app, and synced."""
    _, b = seed(env)
    home = env.tt.add_project("Home")
    env.tt.tasks[b]["projectId"] = home
    env.run()
    assert next(p for p in env.state.pairs() if p.tt_id == b).tt_project == home
    return b


def test_moved_in_ticktick_then_completed_completes_in_opentodo(env: Env) -> None:
    """The completed task was looked up under its old list: a 404 read as "deleted"."""
    b = _moved_in_ticktick(env)
    env.tt.tasks[b]["status"] = 2
    res = env.run()
    assert res.ot.completed == 1 and not res.ot.deleted, res.summary()
    report = env.ot_by_title("Report")
    assert report["completed_at"] is not None and report["deleted_at"] is None
    env.assert_quiet()


def test_moved_in_ticktick_then_deleted_in_opentodo_stays_deleted(env: Env) -> None:
    """The DELETE went to the old list: its 404 was ignored and the task came back."""
    b = _moved_in_ticktick(env)
    env.ot.delete_task(env.ot_by_title("Report")["id"])
    res = env.run()
    assert res.tt.deleted == 1, res.summary()
    assert b not in env.tt.tasks
    env.assert_quiet()
    assert all(t["title"] != "Report" for t in env.ot.live())


def test_deletions_over_a_day_are_capped(env: Env) -> None:
    """A fault deleting a few tasks every pass never tripped the per-pass guard (review #16)."""
    clock = [1_800_000_000_000]

    def run(**kw: Any) -> PassResult:
        syncer = Syncer(env.tt, env.ot, env.state, max_deletes_per_day=3, now_ms=lambda: clock[0])
        return syncer.run(dry_run=False, **kw)

    def delete_in_ticktick(*ids: str) -> None:
        for tid in ids:
            del env.tt.tasks[tid]

    work = env.tt.add_project("Work")
    tids = [env.tt.add_task(f"t{i}", work) for i in range(6)]
    run()
    delete_in_ticktick(*tids[:2])
    assert run().ot.deleted == 2  # 2 of 3 for the day
    delete_in_ticktick(*tids[2:4])
    writes = len(env.ot.writes)
    res = run()
    assert res.blocked and "MAX_DELETES_PER_DAY" in res.blocked
    assert len(env.ot.writes) == writes and env.state.get_meta_json("blocked")
    assert run(allow_bulk=True).ot.deleted == 2
    assert deletes_in_last_day(env.state, clock[0]) == 2  # approved ones don't count
    assert env.state.get_meta_json("blocked") is None
    clock[0] += 25 * 60 * 60 * 1000  # a day later
    delete_in_ticktick(*tids[4:])
    assert run().ot.deleted == 2


def test_daily_cap_holds_until_allow_bulk(env: Env) -> None:
    """What it blocked went through unreviewed once the window rolled over (review #29)."""
    clock = [1_800_000_000_000]

    def run(**kw: Any) -> PassResult:
        syncer = Syncer(env.tt, env.ot, env.state, max_deletes_per_day=3, now_ms=lambda: clock[0])
        return syncer.run(dry_run=False, **kw)

    work = env.tt.add_project("Work")
    tids = [env.tt.add_task(f"t{i}", work) for i in range(8)]
    run()
    for tid in tids[:3]:
        del env.tt.tasks[tid]
    assert run().ot.deleted == 3  # the day's budget
    gone = {tid: env.tt.tasks.pop(tid) for tid in tids[3:5]}  # a fault keeps "deleting"
    assert run().blocked
    tripped = env.state.get_meta_json("blocked")["at"]
    clock[0] += 25 * 60 * 60 * 1000  # the window rolls over
    res = run()
    assert res.blocked and not res.ot.deleted, res.summary()
    assert env.state.get_meta_json("blocked")["at"] == tripped  # since when, kept
    env.tt.tasks.update(gone)  # the fault goes away: nothing to delete, the block lifts
    assert run().ok and env.state.get_meta_json("blocked") is None
    for tid in tids[3:7]:  # 4 > 3 (the first 3 are a day old): it trips again
        del env.tt.tasks[tid]
    assert run().blocked
    clock[0] += 25 * 60 * 60 * 1000
    assert run().blocked
    assert run(allow_bulk=True).ot.deleted == 4  # --allow-bulk lifts it
    del env.tt.tasks[tids[7]]
    assert run().ot.deleted == 1  # back to the plain daily budget


def test_many_new_tasks_at_once_block(env: Env) -> None:
    """Restoring an older state backup unpairs every task made since: each would be duplicated
    in both apps in one pass (review #22)."""

    def run(**kw: Any) -> PassResult:
        return Syncer(env.tt, env.ot, env.state, max_creates=3).run(dry_run=False, **kw)

    for i in range(5):
        env.tt.add_task(f"seed {i}")
    assert run().ot.created == 5  # the first seed isn't capped
    for i in range(4):
        env.tt.add_task(f"new {i}")
    writes = len(env.ot.writes)
    res = run()
    assert res.blocked and "MAX_CREATES" in res.blocked
    assert len(env.ot.writes) == writes
    assert run(allow_bulk=True).ot.created == 4
    env.assert_quiet()


def test_many_ticktick_overwrites_at_once_block(env: Env) -> None:
    """Every OpenTodo copy reading as edited went straight into TickTick: 2026-11-21's 66
    tasks overwritten with ciphertext (review #30)."""

    def run(**kw: Any) -> PassResult:
        return Syncer(env.tt, env.ot, env.state, max_updates=3).run(dry_run=False, **kw)

    tids = [env.tt.add_task(f"task {i}", content=f"notes {i}") for i in range(5)]
    run()
    for tid in tids:  # bulk edits made in TickTick go to OpenTodo: not capped
        env.tt.tasks[tid]["priority"] = 5
    assert run().ot.updated == 5
    for t in env.ot.tasks_.values():  # e.g. a changed notes format read back from OpenTodo
        t["description"] = "<p></p>"
    writes = len(env.tt.writes)
    res = run()
    assert res.blocked and "MAX_UPDATES" in res.blocked, res.summary()
    assert len(env.tt.writes) == writes
    assert all(env.tt.tasks[t]["content"].startswith("notes") for t in tids)
    assert run(allow_bulk=True).tt.updated == 5
    env.assert_quiet()


def test_bulk_guard_blocks_then_allow_bulk(env: Env) -> None:
    a, b = seed(env)
    env.max_destructive = 1
    del env.tt.tasks[a], env.tt.tasks[b]
    ot_writes = len(env.ot.writes)
    res = env.run()
    assert res.blocked and not res.ok
    assert len(env.ot.writes) == ot_writes
    assert env.state.get_meta_json("blocked")["count"] == 2
    res = env.run(allow_bulk=True)
    assert res.ot.deleted == 2 and res.ok
    assert env.state.get_meta("blocked") is None


def test_first_sync_refuses_when_opentodo_has_open_tasks(env: Env) -> None:
    """Nothing at all is written, lists and projects included (they used to be)."""
    env.tt.add_task("tt", env.tt.add_project("Work"))
    env.ot.add_task("leftover from import", env.ot.add_project("Old"))
    res = env.run()
    assert res.refused and env.ot.writes == [] and env.tt.writes == []


def test_unwritable_state_writes_nothing_to_either_app(env: Env) -> None:
    """A create whose pair can't be recorded is made again by every later pass, and its copy
    copied back: before the write check, the duplicates doubled each pass (disk full)."""
    seed(env)
    env.tt.add_task("New in TickTick")
    env.ot.add_task("New in OpenTodo")
    writes = (len(env.tt.writes), len(env.ot.writes))
    deny_writes(env.state)
    for _ in range(3):
        with pytest.raises(sqlite3.DatabaseError):
            env.run()
    assert (len(env.tt.writes), len(env.ot.writes)) == writes

    env.state.db.set_authorizer(None)  # space freed
    res = env.run()
    assert (res.tt.created, res.ot.created) == (1, 1), res.summary()
    env.assert_quiet()


def test_state_error_mid_pass_stops_it(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """The disk fills after the write check: the pass stops at the first pair it can't record."""
    seed(env)
    env.tt.add_task("One")
    env.tt.add_task("Two")

    def disk_full(*_: object, **__: object) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(State, "put_pair", disk_full)
    with pytest.raises(sqlite3.OperationalError):
        env.run()
    assert len([t for t in env.ot.live() if t["title"] in ("One", "Two")]) == 1


def test_closed_list_is_out_of_scope(env: Env) -> None:
    old = env.tt.add_project("Archive", closed=True)
    env.tt.add_task("old stuff", old)
    env.run()
    assert env.ot.projects_ == {} and env.ot.tasks_ == {}


def test_subtask_of_unknown_parent_ignored(env: Env) -> None:
    env.tt.add_task("child", parentId="someone")
    env.run()
    assert env.ot.tasks_ == {}


def test_match_existing_then_ticktick_wins(env: Env) -> None:
    work = env.tt.add_project("Work")
    tt_id = env.tt.add_task("Report", work, content="TT notes")
    otp = env.ot.add_project("work")
    env.ot.add_task("Report", otp, description="imported notes")
    env.ot.add_task("Only in OT", otp)
    syncer = Syncer(env.tt, env.ot, env.state)
    m = syncer.match_existing(dry_run=False)
    assert len(m.matches) == 1 and len(m.ot_unmatched) == 1
    res = env.run()
    assert res.ok and res.ot.updated == 1 and res.tt.created == 1
    assert env.ot_by_title("Report")["description"] == "TT notes"
    assert tt_id in env.tt.tasks
    env.assert_quiet()


def _switch_state(env: Env, path: Path) -> None:
    env.state.close()
    env.state = State(path)


def test_old_location_pairs_what_was_synced_elsewhere(env: Env, tmp_path: Path) -> None:
    """Synced from one machine, moved to another, then started on the first again: every task
    and checklist item made in between was copied over in both apps."""
    _, report = seed(env)
    work = env.tt.tasks[report]["projectId"]
    old = tmp_path / "old-location.db"
    with sqlite3.connect(old) as copy:
        env.state.db.backup(copy)

    # Meanwhile, on the other machine: changes on both sides, synced.
    home = env.tt.add_project("Home")
    env.tt.add_task("Paint fence", home, content="white", priority=3)
    env.tt.add_task("Book hotel", parentId=env.tt.add_task("Plan trip", work))
    _checklist(env)
    env.ot.add_task("Call plumber", None)
    env.tt.tasks[report]["title"] = "Q4 report"
    env.run()
    env.run()
    env.assert_quiet()
    newer = tmp_path / "state.db"
    count = len(env.tt.tasks), len(env.ot.live())
    pairs = {(p.tt_id, p.ot_id) for p in env.state.pairs()}
    items = {(p.tt_id, p.ot_id) for p in env.state.pairs("item_pairs")}
    assert len(pairs) == 7 and len(items) == 3

    _switch_state(env, old)
    writes = len(env.tt.writes), len(env.ot.writes)
    assert env.run(dry_run=True).ok
    assert env.state.pair_count() == 2  # nothing recorded by a dry run
    assert env.run().ok
    assert (len(env.tt.writes), len(env.ot.writes)) == writes  # both agree: only recorded
    assert (len(env.tt.tasks), len(env.ot.live())) == count
    assert {(p.tt_id, p.ot_id) for p in env.state.pairs()} == pairs
    assert {(p.tt_id, p.ot_id) for p in env.state.pairs("item_pairs")} == items
    env.assert_quiet()

    # A real edit still goes through the new pair, in both directions.
    env.ot_by_title("Paint fence")["description"] = "blue"
    env.tt.tasks[report]["priority"] = 1
    res = env.run()
    assert res.tt.updated == res.ot.updated == 1, res.summary()
    env.assert_quiet()
    _switch_state(env, newer)  # and back once more
    assert env.run().ok
    assert (len(env.tt.tasks), len(env.ot.live())) == count


def test_twins_that_differ_follow_ticktick(env: Env) -> None:
    seed(env)
    env.tt.add_task("Buy paint", content="green")
    env.ot.add_task("Buy paint", None, description="blue")
    res = env.run()
    assert res.ok and res.ot.updated == 1 and not res.ot.created and not res.tt.created
    assert env.ot_by_title("Buy paint")["description"] == "green"
    env.assert_quiet()


def test_child_task_of_a_checklist_is_paired(env: Env) -> None:
    """New OpenTodo subtasks of a checklist read as items, but this one is a child task's."""
    tid = _checklist(env)
    env.tt.add_task("Buy adapter", parentId=tid)
    env.ot.add_task("Buy adapter", None, parent_id=env.ot_by_title("Pack")["id"])
    res = env.run()
    assert res.ok and not res.changed, res.summary()
    assert "Buy adapter" not in tt_items(env, tid)
    assert len([t for t in env.ot.live() if t["title"] == "Buy adapter"]) == 1
    env.assert_quiet()


def test_ambiguous_twins_are_left_alone(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    seed(env)
    parent = env.tt.add_task("Call", content="Ann")
    env.tt.add_task("Find number", parentId=parent)
    other = env.tt.add_task("Call", content="Bob")
    env.ot.add_task("Call", None, description="Cy")
    syncer = Syncer(env.tt, env.ot, env.state)
    writes = len(env.tt.writes), len(env.ot.writes)
    with caplog.at_level(logging.WARNING):
        assert syncer.run(dry_run=False).ok
        assert syncer.run(dry_run=False).ok
    assert caplog.text.count("tasks named 'Call' in 'Inbox' not synced") == 1  # once
    assert (len(env.tt.writes), len(env.ot.writes)) == writes

    del env.tt.tasks[other]  # one each: clear again
    res = env.run()
    assert res.ok and res.ot.updated == 1 and res.ot.created == 1, res.summary()
    assert env.ot_by_title("Call")["description"] == "Ann"
    assert env.ot_by_title("Find number")["parent_id"] == env.ot_by_title("Call")["id"]
    env.assert_quiet()


def test_create_whose_pair_was_lost_is_paired_next_pass(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Killed between the create and recording it: one duplicate was made on each side."""
    seed(env)
    env.ot.add_task("Call plumber", None)

    def killed(*_: object, **__: object) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(State, "put_pair", killed)
    with pytest.raises(sqlite3.OperationalError):
        env.run()
    monkeypatch.undo()
    res = env.run()
    assert res.ok and not res.changed, res.summary()
    assert [t["title"] for t in env.tt.tasks.values()].count("Call plumber") == 1
    assert [t["title"] for t in env.ot.live()].count("Call plumber") == 1
    env.assert_quiet()


def test_no_pairs_are_recorded_by_a_blocked_pass(env: Env) -> None:
    seed(env)
    env.tt.add_task("Buy paint")
    env.ot.add_task("Buy paint", None)
    env.max_destructive = 0
    env.ot.delete_task(env.ot_by_title("Inbox thing")["id"])
    assert env.run().blocked
    assert env.state.pair_count() == 2


def test_inbox_endpoint_404_degrades(env: Env) -> None:
    from ticktick_opentodo_sync.http import ApiError

    work = env.tt.add_project("Work")
    env.tt.add_task("in work", work)
    original = env.tt.project_data

    def project_data(pid: str) -> dict[str, object]:
        if pid == "inbox":
            raise ApiError("TickTick", "GET", "/open/v1/project/inbox/data", 404, "")
        return original(pid)

    env.tt.project_data = project_data  # type: ignore[method-assign,assignment]
    res = env.run()
    assert res.ok and res.ot.created == 1


# --- recurrence (phase 2) --------------------------------------------------------------------


def _weekly(env: Env, **fields: Any) -> str:
    """A TickTick task due Monday 2026-11-23 that repeats every Monday."""
    tid = env.tt.add_task(
        "Review",
        dueDate="2026-11-23T05:00:00+0000",
        isAllDay=True,
        timeZone=NY,
        repeatFlag="RRULE:FREQ=WEEKLY;WKST=SU;INTERVAL=1;BYDAY=MO",
        repeatFrom="0",
    )
    env.tt.tasks[tid] |= fields
    assert env.run().ok
    return tid


def test_rule_goes_to_opentodo_and_back(env: Env) -> None:
    tid = _weekly(env)
    ot = env.ot_by_title("Review")
    assert (ot["recurrence"], ot["due"]) == ("every monday", {"date": "2026-11-23"})
    env.assert_quiet()

    ot["recurrence"] = "every 2 weeks after completion"
    assert env.run().tt.updated == 1
    assert env.tt.tasks[tid]["repeatFlag"] == "RRULE:FREQ=WEEKLY;INTERVAL=2"
    assert env.tt.tasks[tid]["repeatFrom"] == "1"
    env.assert_quiet()

    ot["recurrence"] = None
    env.run()
    assert env.tt.tasks[tid]["repeatFlag"] == ""
    env.assert_quiet()


def test_untranslatable_rule_stays_in_ticktick(env: Env) -> None:
    tid = env.tt.add_task(
        "Water plants",
        dueDate="2026-12-06T05:00:00+0000",
        isAllDay=True,
        timeZone=NY,
        repeatFlag="RRULE:FREQ=MONTHLY;BYMONTHDAY=6,10",
    )
    env.run()
    assert env.ot_by_title("Water plants")["recurrence"] is None
    env.ot_by_title("Water plants")["title"] = "Water plants!"
    env.run()
    assert env.tt.tasks[tid]["title"] == "Water plants!"
    assert env.tt.tasks[tid]["repeatFlag"] == "RRULE:FREQ=MONTHLY;BYMONTHDAY=6,10"
    env.assert_quiet()


def test_completing_repeating_task_in_opentodo_completes_once_in_ticktick(env: Env) -> None:
    tid = _weekly(env)
    ot = env.ot_by_title("Review")
    # OpenTodo's completion: the task moves on, the finished date becomes an occurrence record.
    ot["due"] = {"date": "2026-11-30"}
    env.ot.add_task(
        "Review", None, series_id=ot["id"], occurrence_date="2026-11-23", completed_at=1
    )
    res = env.run()
    assert res.tt.completed == 1 and res.ot.updated == 0, res.summary()
    assert ("complete", tid) in env.tt.writes
    # The fake TickTick advances by a day; TickTick's date wins on the next pass.
    env.run()
    assert ot["due"] == {"date": "2026-11-24"} and ot["completed_at"] is None
    assert sum(w == ("complete", tid) for w in env.tt.writes) == 1
    env.assert_quiet()


def test_skipping_in_opentodo_moves_the_ticktick_date(env: Env) -> None:
    tid = _weekly(env)
    env.ot_by_title("Review")["due"] = {"date": "2026-11-30"}  # skip: no occurrence record
    res = env.run()
    assert res.tt.updated == 1 and res.tt.completed == 0, res.summary()
    assert env.tt.tasks[tid]["dueDate"].startswith("2026-11-30")
    env.assert_quiet()


def test_tasks_without_rules_keep_their_pre_phase_2_hash() -> None:
    from ticktick_opentodo_sync.models import Task

    assert "recurrence" not in Task("x").to_json()


# --- subtasks and checklist items ------------------------------------------------------------


def _checklist(env: Env, **fields: Any) -> str:
    tid = env.tt.add_task(
        "Pack",
        kind="CHECKLIST",
        items=[
            {"id": "i1", "title": "Socks", "status": 0, "sortOrder": 1},
            {"id": "i2", "title": "Shirts", "status": 1, "sortOrder": 2},
            {"id": "i3", "title": "Charger", "status": 0, "sortOrder": 3},
        ],
        **fields,
    )
    env.run()  # the task
    env.run()  # its items, once the task is paired
    return tid


def subtasks(env: Env, parent_title: str) -> dict[str, dict[str, Any]]:
    parent = env.ot_by_title(parent_title)["id"]
    return {
        str(t["title"]): t
        for t in env.ot.tasks_.values()
        if t["parent_id"] == parent and t["deleted_at"] is None
    }


def tt_items(env: Env, tid: str) -> dict[str, dict[str, Any]]:
    return {str(i["title"]): i for i in env.tt.tasks[tid]["items"]}


def test_whole_task_write_keeps_a_tick_made_during_the_pass(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write was built on the copy read at the start of the pass, checklist included: a
    tick made in TickTick meanwhile was undone."""
    tid = _checklist(env)
    env.ot_by_title("Pack")["due"] = {"date": "2026-12-01"}  # edited in OpenTodo
    check_writable = State.check_writable

    def ticked_meanwhile(state: State) -> None:
        # Runs once the pass has read both apps, just before it writes.
        tt_items(env, tid)["Socks"]["status"] = 1  # ticked in TickTick meanwhile
        check_writable(state)

    monkeypatch.setattr(State, "check_writable", ticked_meanwhile)
    res = env.run()
    assert res.ok and not res.tt.updated, res.summary()  # left for the next pass
    assert tt_items(env, tid)["Socks"]["status"] == 1
    monkeypatch.undo()
    res = env.run()
    assert res.tt.updated == 1, res.summary()
    assert env.tt.tasks[tid]["dueDate"] and tt_items(env, tid)["Socks"]["status"] == 1
    assert subtasks(env, "Pack")["Socks"]["completed_at"] is not None
    env.assert_quiet()


def test_item_status_left_out_by_one_endpoint_isnt_a_change(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unchecked item without ``status`` read as changed: deferred every pass (review #31)."""
    tid = _checklist(env)
    get_task = FakeTickTick.get_task

    def without_default_status(self: FakeTickTick, project_id: str, task_id: str) -> Any:
        raw = get_task(self, project_id, task_id)
        if raw and raw.get("items"):
            raw["items"] = [
                {k: v for k, v in i.items() if not (k == "status" and v == 0)} for i in raw["items"]
            ]
        return raw

    monkeypatch.setattr(FakeTickTick, "get_task", without_default_status)
    env.ot_by_title("Pack")["priority"] = 1  # edited in OpenTodo
    res = env.run()
    assert res.ok and res.tt.updated == 1, res.summary()
    assert env.tt.tasks[tid]["priority"] == 5


def test_a_write_deferred_every_pass_becomes_an_error(
    env: Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Deferred forever at INFO, with health green: the write never happened (review #31)."""
    _, report = seed(env)
    get_task = FakeTickTick.get_task

    def disagrees(self: FakeTickTick, project_id: str, task_id: str) -> Any:
        raw = get_task(self, project_id, task_id)
        return raw and raw | {"title": raw["title"] + "!"}  # never as the listing says

    monkeypatch.setattr(FakeTickTick, "get_task", disagrees)
    env.ot_by_title("Report")["priority"] = 3  # edited in OpenTodo
    assert env.run().ok and env.run().ok  # could be edits in TickTick meanwhile
    assert env.state.get_meta_json("deferred") == {report: 2}
    with caplog.at_level(logging.WARNING):
        res = env.run()
    assert res.errors == 1 and not res.tt.updated, res.summary()
    assert "3 times in a row" in caplog.text and "title" in caplog.text
    monkeypatch.undo()
    res = env.run()
    assert res.ok and res.tt.updated == 1, res.summary()
    assert env.state.get_meta_json("deferred") is None
    env.assert_quiet()


def test_item_write_keeps_a_tick_made_during_the_pass(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The item's planned state was written over a tick made meanwhile (review #32)."""
    tid = _checklist(env)
    subtasks(env, "Pack")["Socks"]["title"] = "Wool socks"  # renamed in OpenTodo
    tt_items(env, tid)["Shirts"]["title"] = "Tees"  # an item that didn't change meanwhile
    check_writable = State.check_writable

    def ticked_meanwhile(state: State) -> None:
        tt_items(env, tid)["Socks"]["status"] = 1  # ticked in TickTick during the pass
        check_writable(state)

    monkeypatch.setattr(State, "check_writable", ticked_meanwhile)
    res = env.run()
    monkeypatch.undo()
    assert res.ok and res.ot_items.updated == 1 and not res.tt_items.updated, res.summary()
    assert tt_items(env, tid)["Socks"]["status"] == 1  # kept
    res = env.run()  # both changed: TickTick wins, tick included
    assert res.ok and res.conflicts == 1, res.summary()
    assert tt_items(env, tid)["Socks"]["status"] == 1
    assert subtasks(env, "Pack")["Socks"]["completed_at"] is not None
    env.assert_quiet()


def test_checklist_items_become_subtasks(env: Env) -> None:
    _checklist(env)
    subs = subtasks(env, "Pack")
    assert set(subs) == {"Socks", "Shirts", "Charger"}
    assert subs["Shirts"]["completed_at"] is not None and subs["Socks"]["completed_at"] is None
    assert [subs[t]["position"] for t in ("Socks", "Shirts", "Charger")] == [1, 2, 3]
    env.assert_quiet()


def test_checklist_changes_both_ways(env: Env) -> None:
    tid = _checklist(env)
    subtasks(env, "Pack")["Socks"]["completed_at"] = 1  # ticked in OpenTodo
    res = env.run()
    assert res.tt_items.updated == 1, res.summary()
    assert tt_items(env, tid)["Socks"]["status"] == 1
    env.assert_quiet()

    tt_items(env, tid)["Charger"]["title"] = "USB-C charger"  # renamed in TickTick
    env.run()
    assert "USB-C charger" in subtasks(env, "Pack")
    env.assert_quiet()

    parent_ot = env.ot_by_title("Pack")
    env.ot.add_task("Toothbrush", parent_ot["project_id"], parent_id=parent_ot["id"])
    res = env.run()
    assert res.tt_items.created == 1, res.summary()
    assert tt_items(env, tid)["Toothbrush"]["status"] == 0
    env.assert_quiet()

    env.tt.tasks[tid]["items"] = [i for i in env.tt.tasks[tid]["items"] if i["title"] != "Shirts"]
    env.run()
    assert "Shirts" not in subtasks(env, "Pack")
    env.assert_quiet()

    subtasks(env, "Pack")["Toothbrush"]["deleted_at"] = 1
    res = env.run()
    assert res.tt_items.deleted == 1, res.summary()
    assert "Toothbrush" not in tt_items(env, tid)
    env.assert_quiet()


def test_checklist_conflict_ticktick_wins_even_unticking(env: Env) -> None:
    tid = _checklist(env)
    tt_items(env, tid)["Shirts"]["status"] = 0
    subtasks(env, "Pack")["Shirts"]["title"] = "Shirts!"
    res = env.run()
    assert res.conflicts == 1, res.summary()
    shirts = subtasks(env, "Pack")["Shirts"]
    assert shirts["completed_at"] is None
    env.assert_quiet()


def test_new_subtask_under_plain_task_becomes_ticktick_subtask(env: Env) -> None:
    env.tt.add_task("Plan trip")
    env.run()
    parent_ot = env.ot_by_title("Plan trip")
    env.ot.add_task("Book hotel", parent_ot["project_id"], parent_id=parent_ot["id"])
    res = env.run()
    assert res.tt.created == 1, res.summary()
    child = next(t for t in env.tt.tasks.values() if t["title"] == "Book hotel")
    parent_tt = next(t for t in env.tt.tasks.values() if t["title"] == "Plan trip")
    assert child["parentId"] == parent_tt["id"]
    env.assert_quiet()


def test_ticktick_subtask_goes_to_opentodo(env: Env) -> None:
    parent = env.tt.add_task("Plan trip")
    env.tt.add_task("Book hotel", parentId=parent)
    res = env.run()
    assert res.ot.created == 2, res.summary()
    assert env.ot_by_title("Book hotel")["parent_id"] == env.ot_by_title("Plan trip")["id"]
    env.assert_quiet()


def _trip(env: Env) -> tuple[str, str]:
    parent = env.tt.add_task("Plan trip")
    child = env.tt.add_task("Book hotel", parentId=parent)
    assert env.run().ot.created == 2
    return parent, child


def test_subtask_completed_after_its_parent(env: Env) -> None:
    """It stayed open in OpenTodo for good: out of scope once the parent was (review #27)."""
    parent, child = _trip(env)
    env.tt.tasks[parent]["status"] = 2
    env.run()
    env.tt.tasks[child]["status"] = 2
    res = env.run()
    assert res.ok and res.ot.completed == 1, res.summary()
    assert env.ot_by_title("Book hotel")["completed_at"] is not None
    env.assert_quiet()


def test_subtask_completed_with_its_parent_whatever_the_row_order(env: Env) -> None:
    """With the child's pair row first, the parent wasn't resolved yet (review #27)."""
    parent, child = _trip(env)
    env.state.put_pair(next(p for p in env.state.pairs() if p.tt_id == parent))  # row last
    assert [p.tt_id for p in env.state.pairs()] == [child, parent]
    env.tt.tasks[parent]["status"] = 2
    env.tt.tasks[child]["status"] = 2
    res = env.run()
    assert res.ok and res.ot.completed == 2, res.summary()
    env.assert_quiet()


def test_subtask_of_a_completed_parent_completed_in_opentodo(env: Env) -> None:
    parent, child = _trip(env)
    env.tt.tasks[parent]["status"] = 2
    env.run()
    env.ot_by_title("Book hotel")["completed_at"] = 1
    res = env.run()
    assert res.ok and res.tt.completed == 1, res.summary()
    assert env.tt.tasks[child]["status"] == 2
    # A new subtask made in OpenTodo under the completed parent still isn't copied.
    env.ot.add_task("Pack", None, parent_id=env.ot_by_title("Plan trip")["id"])
    assert not env.run().tt.created
    env.assert_quiet()


def test_repeating_checklist_completed_in_opentodo(env: Env) -> None:
    tid = _checklist(
        env,
        dueDate="2026-11-23T05:00:00+0000",
        isAllDay=True,
        timeZone=NY,
        repeatFlag="RRULE:FREQ=WEEKLY;BYDAY=MO",
        repeatFrom="0",
    )
    parent = env.ot_by_title("Pack")
    # OpenTodo completes the occurrence: subtasks done, task moved on, occurrence recorded.
    for sub in subtasks(env, "Pack").values():
        sub["completed_at"] = 1
    parent["due"] = {"date": "2026-11-30"}
    env.ot.add_task(
        "Pack", None, series_id=parent["id"], occurrence_date="2026-11-23", completed_at=1
    )
    res = env.run()
    assert res.tt.completed == 1 and res.tt_items.updated == 0, res.summary()
    # TickTick moves on and resets its checklist for the next occurrence.
    for item in env.tt.tasks[tid]["items"]:
        item["status"] = 0
    res = env.run()
    assert res.conflicts == 0 and res.ot_items.updated == 3, res.summary()
    assert all(s["completed_at"] is None for s in subtasks(env, "Pack").values())
    assert all(i["status"] == 0 for i in env.tt.tasks[tid]["items"])
    env.assert_quiet()


# --- reminders --------------------------------------------------------------------------------

TIMED: dict[str, Any] = {"dueDate": "2026-11-25T14:00:00+0000", "isAllDay": False, "timeZone": NY}
ALL_DAY: dict[str, Any] = {"dueDate": "2026-11-25T05:00:00+0000", "isAllDay": True, "timeZone": NY}


def test_ticktick_reminders_are_seeded(env: Env) -> None:
    env.tt.add_task("Timed", reminders=["TRIGGER:PT0S"], **TIMED)
    env.tt.add_task("Morning", reminders=["TRIGGER:P0DT7H0M0S"], **ALL_DAY)
    assert env.run().ot.created == 2
    assert env.ot_by_title("Timed")["reminders"] == [0]
    assert env.ot_by_title("Morning")["reminders"] == [-120]
    env.assert_quiet()


def test_reminder_added_in_ticktick_to_an_existing_pair(env: Env) -> None:
    tid = env.tt.add_task("Call", **TIMED)
    env.run()
    env.tt.tasks[tid]["reminders"] = ["TRIGGER:-PT30M"]
    res = env.run()
    assert res.ot.updated == 1 and not res.tt.updated, res.summary()
    assert env.ot_by_title("Call")["reminders"] == [-30]
    env.assert_quiet()


def test_reminders_changed_in_opentodo_go_to_ticktick(env: Env) -> None:
    tid = env.tt.add_task("Call", reminders=["TRIGGER:-PT0S"], **TIMED)
    env.run()
    env.ot_by_title("Call")["reminders"] = [-30, 0]
    res = env.run()
    assert res.tt.updated == 1 and not res.ot.updated, res.summary()
    assert env.tt.tasks[tid]["reminders"] == ["TRIGGER:-PT30M", "TRIGGER:-PT0S"]
    env.assert_quiet()

    env.ot_by_title("Call")["reminders"] = []
    assert env.run().tt.updated == 1
    assert env.tt.tasks[tid]["reminders"] == []
    env.assert_quiet()


def test_reminder_conflict_ticktick_wins(env: Env) -> None:
    tid = env.tt.add_task("Call", reminders=["TRIGGER:PT0S"], **TIMED)
    env.run()
    env.tt.tasks[tid]["reminders"] = ["TRIGGER:-PT1H"]
    env.ot_by_title("Call")["reminders"] = [-15]
    res = env.run()
    assert res.conflicts == 1 and res.ot.updated == 1, res.summary()
    assert env.ot_by_title("Call")["reminders"] == [-60]
    assert env.tt.tasks[tid]["reminders"] == ["TRIGGER:-PT1H"]
    env.assert_quiet()


# --- repeating tasks completed in TickTick ----------------------------------------------------


def test_completing_repeating_task_in_ticktick_completes_the_opentodo_occurrence(
    env: Env,
) -> None:
    tid = _weekly(env)
    env.tt.complete_task("", tid)  # like the app: a completed copy, the task moves on a day
    env.tt.writes.clear()
    res = env.run()
    assert res.ot.updated == 1 and res.ok, res.summary()
    ot = env.ot_by_title("Review")
    occ = [w for w in env.ot.writes if w[0] == "complete_occurrence"]
    assert occ == [("complete_occurrence", (ot["id"], "2026-11-23", 1795402800000))]
    records = [t for t in env.ot.tasks_.values() if t.get("series_id") == ot["id"]]
    assert [(r["occurrence_date"], r["completed_at"]) for r in records] == [
        ("2026-11-23", 1795402800000)
    ]
    assert ot["due"]["date"] == "2026-11-24" and ot["completed_at"] is None
    assert not env.tt.writes  # nothing goes back to TickTick
    env.assert_quiet()


def test_moving_repeating_task_in_ticktick_only_moves_opentodo(env: Env) -> None:
    tid = _weekly(env)
    env.tt.tasks[tid]["dueDate"] = env.tt.tasks[tid]["startDate"] = "2026-11-30T05:00:00+0000"
    res = env.run()
    assert res.ot.updated == 1, res.summary()
    assert not [w for w in env.ot.writes if w[0] == "complete_occurrence"]
    assert env.ot_by_title("Review")["due"]["date"] == "2026-11-30"
    env.assert_quiet()


def test_after_completion_rule_completed_in_ticktick_only_moves(env: Env) -> None:
    tid = _weekly(env, repeatFrom="1")
    env.tt.complete_task("", tid)
    env.run()
    assert not [w for w in env.ot.writes if w[0] == "complete_occurrence"]
    assert env.ot_by_title("Review")["due"]["date"] == "2026-11-24"
    env.assert_quiet()


def test_opentodo_refusing_the_occurrence_falls_back_to_a_move(env: Env) -> None:
    tid = _weekly(env)
    env.ot.refuse_occurrences = True
    env.tt.complete_task("", tid)
    res = env.run()
    assert res.ok and res.ot.updated == 1, res.summary()
    assert env.ot_by_title("Review")["due"]["date"] == "2026-11-24"
    env.assert_quiet()
