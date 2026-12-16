"""One-time import of old TickTick check-ins into OpenTodo (``--import-habit-history``).

The habit sync compares the last :data:`~.habit_sync.WINDOW_DAYS` days. This copies the days
before that, once, for habits it has already paired. One way, and only adding: a day OpenTodo
has any record of is left alone, and TickTick is never written. Days already there are skipped,
so running it again carries on where a run stopped.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from . import state as st
from .habit_sync import WINDOW_DAYS
from .habits import (
    TT_ACTIVE,
    Unsupported,
    day_to_stamp,
    habit_from_ot,
    habit_from_tt,
    tt_done_days,
    window,
)
from .http import ApiError
from .models import JSON
from .opentodo import PLACEHOLDER

if TYPE_CHECKING:
    from .habit_sync import HabitOpenTodo, HabitTickTick
    from .state import State

log = logging.getLogger(__name__)

FIRST_STAMP = 20000101
"""Before any TickTick check-in."""
META_MOVED = "habit_moved"
"""Meta key: OpenTodo habit id -> the due to put back, while the import has it moved."""
MAX_FAILURES = 3
"""Failed requests in a row before the import gives up (the server is most likely down)."""
PROGRESS_EVERY = 100
_COUNTED = re.compile(r" for \d+ times?$")


@dataclass
class HistoryResult:
    imported: int = 0
    refused: int = 0
    errors: int = 0


class _GiveUpError(Exception):
    """Too many failures in a row."""


def put_back_moved(ot: HabitOpenTodo, state: State) -> bool:
    """Give a habit its date back; True if the import had one moved (see META_MOVED)."""
    moved = state.get_meta_json(META_MOVED) or {}
    for ot_id, due in moved.items():
        try:
            ot.update_task(ot_id, {"due": due})
        except ApiError as exc:
            if exc.status not in (400, 404, 409):
                raise  # still noted: tried again next time
            # The habit is gone, or was done that day since: OpenTodo's date stands.
            log.warning("OpenTodo habit %s keeps its current date: %s", ot_id, exc)
        else:
            log.info("put OpenTodo habit %s back on %s", ot_id, due.get("date"))
    if moved:
        state.set_meta(META_MOVED, None)
    return bool(moved)


class HabitHistory:
    def __init__(
        self,
        tt: HabitTickTick,
        ot: HabitOpenTodo,
        state: State,
        *,
        timezone: str,
        now_ms: Callable[[], int],
    ) -> None:
        self.tt, self.ot, self.state = tt, ot, state
        self.timezone = timezone
        self.now_ms = now_ms
        self._failures = 0

    def run(
        self, ot_habits: dict[str, JSON], ot_records: Iterable[JSON], *, dry_run: bool
    ) -> HistoryResult:
        res = HistoryResult()
        today = datetime.fromtimestamp(self.now_ms() / 1000, UTC).astimezone(
            ZoneInfo(self.timezone)
        )
        start = window(today.date(), WINDOW_DAYS)[0]  # from here on it's the sync's

        recorded: dict[str, set[str]] = {}
        for r in ot_records:
            if r.get("deleted_at") is None and r.get("occurrence_date"):
                recorded.setdefault(str(r.get("series_id")), set()).add(str(r["occurrence_date"]))

        names = self._tt_names()
        pairs = [p for p in st.habit_pairs(self.state) if p.tt_id in names and p.ot_id in ot_habits]
        if not pairs:
            log.warning("no habits are synced yet: run a normal sync first, then this import")
            return res
        if not dry_run:
            self.state.check_writable()
        for p in sorted(pairs, key=lambda p: names[p.tt_id]):
            name, raw = names[p.tt_id], ot_habits[p.ot_id]
            rule = habit_from_ot(raw).rule or ""
            if raw.get("title") == PLACEHOLDER or not (raw.get("due") or {}).get("date"):
                log.warning("habit %r skipped: OpenTodo has no name or date for it yet", name)
                continue
            if _COUNTED.search(rule):
                # OpenTodo ends such a habit once it has that many records.
                log.warning("habit %r skipped: it repeats a set number of times (%s)", name, rule)
                continue
            done = tt_done_days(self.tt.habit_checkins([p.tt_id], FIRST_STAMP, day_to_stamp(start)))
            have = recorded.get(p.ot_id, set())
            days = sorted(d for t, d in done if t == p.tt_id and d < start and d not in have)
            if not days:
                log.info("habit %r: no older check-ins to import", name)
                continue
            span = f"{days[0]} .. {days[-1]}"
            if dry_run:
                log.info("DRY-RUN would import %d check-ins of %r: %s", len(days), name, span)
                res.imported += len(days)
                continue
            log.info("importing %d check-ins of %r: %s", len(days), name, span)
            try:
                self._import(p.ot_id, name, raw["due"], have, days, res)
            except _GiveUpError:
                log.error("stopped after %d failures in a row; run it again later", MAX_FAILURES)  # noqa: TRY400
                break
            # Days of the last 30 refused for being before the habit's first day may go now:
            # forgetting them makes the next pass offer them again.
            for tt_id, day in st.habit_refused(self.state):
                if tt_id == p.tt_id:
                    st.set_habit_refused(self.state, tt_id, day, False)
        return res

    def _tt_names(self) -> dict[str, str]:
        """Id -> name of the TickTick habits in use that the sync supports."""
        sections = {str(s.get("id")): str(s.get("name") or "") for s in self.tt.habit_sections()}
        out: dict[str, str] = {}
        for h in self.tt.habits():
            if not h.get("id") or int(h.get("status") or 0) != TT_ACTIVE:
                continue
            try:
                out[str(h["id"])] = habit_from_tt(h, sections).name
            except Unsupported as exc:
                log.warning("habit %r skipped: %s", h.get("name"), exc)
        return out

    def _import(
        self, ot_id: str, name: str, due: JSON, have: set[str], days: list[str], res: HistoryResult
    ) -> None:
        """Log ``days`` (oldest first, none recorded yet) in OpenTodo.

        OpenTodo takes a past day only from the habit's first one (its due or its oldest
        record) up to its due. So the days at both ends go first, as the current day.
        """
        refused: list[str] = []
        before = res.imported
        days = list(days)
        if days[-1] >= due["date"]:
            # Left on an old missed day: logging the newest one moves it past today, as a
            # tick in the app does. The next sync puts a daily habit back on today.
            moved = self._log_as_current(ot_id, name, days.pop(), None, res)
            if moved is None:
                return
            due = due | {"date": moved}
        too_early = bool(days) and days[0] < min({due["date"], *have})
        if too_early and self._log_as_current(ot_id, name, days.pop(0), due, res) is None:
            return  # every other day would be refused
        for n, day in enumerate(days, 1):
            try:
                self.ot.log_habit(ot_id, day, "done", self.timezone)
                res.imported += 1
            except Exception as exc:
                if not (isinstance(exc, ApiError) and exc.status == 400):
                    self._failed(name, day, exc, res)
                    continue
                refused.append(day)
            self._failures = 0
            if n % PROGRESS_EVERY == 0:
                log.info("  %r: %d of %d", name, n, len(days))
        if refused:
            res.refused += len(refused)
            log.warning(
                "OpenTodo won't take %d day(s) of %r, most likely not in its current schedule; "
                "they stay in TickTick only: %s%s",
                len(refused),
                name,
                ", ".join(refused[:5]),
                ", …" if len(refused) > 5 else "",
            )
        log.info("imported %d check-ins of %r", res.imported - before, name)

    def _log_as_current(
        self, ot_id: str, name: str, day: str, put_back: JSON | None, res: HistoryResult
    ) -> str | None:
        """Move the habit to ``day`` and log it, then move it to ``put_back`` if given.

        Returns the habit's date afterwards, or None when the day couldn't be logged. The due
        to put back is in the state meanwhile, so a killed import is undone by the next run.
        """
        if put_back is not None:
            due = {k: v for k, v in put_back.items() if v is not None}
            self.state.set_meta_json(META_MOVED, {ot_id: due})
        current: str | None = None
        try:
            self.ot.update_task(ot_id, {"due": {"date": day}})
            resp = self.ot.log_habit(ot_id, day, "done", self.timezone)
            current = str((resp.get("habit") or {}).get("current_date") or day)
            res.imported += 1
            self._failures = 0
        except Exception as exc:
            self._failed(name, day, exc, res)
        finally:
            if put_back is not None:
                put_back_moved(self.ot, self.state)
        return current

    def _failed(self, name: str, day: str, exc: Exception, res: HistoryResult) -> None:
        res.errors += 1
        self._failures += 1
        log.error("failed to import habit %r on %s: %s", name, day, exc)
        log.debug("traceback", exc_info=exc)
        if self._failures >= MAX_FAILURES:
            raise _GiveUpError
