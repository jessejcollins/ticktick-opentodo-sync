"""OpenTodo REST API client (``/api/v1``, bearer token). Endpoints: docs/api-notes.md.

With end-to-end encryption on, this client is the only place that sees ciphertext: reads
come back decrypted and writes are encrypted, so everything above it works on plaintext.
A value that cannot be decrypted marks its object with :data:`UNREADABLE` instead.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

from . import e2ee
from .http import Http
from .models import JSON

log = logging.getLogger(__name__)

UNREADABLE = "_ticktick_opentodo_sync_unreadable"
"""Set (True) on a returned object whose content could not be decrypted."""

PLACEHOLDER = "ticktick-opentodo-sync: encrypting…"
"""Content of a just-created object until the PATCH with its ciphertext lands.

Ciphertext is bound to the object's id, which the server assigns on create.
"""

REMINDERS = "reminders"
"""Task key of this client's own (not an OpenTodo field): sorted ``offset_minutes`` of the
task's live *relative* reminders. Reads carry it; creates and updates that carry it make the
task's relative reminders match. Other kinds (absolute, deadline, location) are left alone.
"""

TASK_CONTENT = ("title", "description")
NAME_CONTENT = ("name",)

RECHECK_AFTER = 3.0
"""Seconds after the last create before :meth:`OpenTodo.recheck_creates` reads them back.

An open browser saves its copy of the placeholder within a second of the create (seen 0.4 s
after the content was written)."""


@dataclass(frozen=True, slots=True)
class _Created:
    """An object this pass created, with the content it was given (plaintext, in memory)."""

    entity: str
    collection: str
    obj_id: str
    content: JSON
    fields: tuple[str, ...]


class EncryptionLockedError(Exception):
    """OpenTodo is encrypted and this client has no usable key."""


class EncryptionExpectedError(Exception):
    """A passphrase or recovery key is set, but OpenTodo doesn't report encryption on."""


class OpenTodo:
    def __init__(
        self,
        http: Http,
        *,
        passphrase: str | None = None,
        recovery_key: str | None = None,
        unlock_passphrase: Callable[[e2ee.KeyRecord, str], e2ee.AccountKey] = (
            e2ee.unlock_with_passphrase
        ),
        recheck_after: float = RECHECK_AFTER,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.http = http
        self._passphrase = passphrase
        self._recovery_key = recovery_key
        self._expects_encryption = bool(passphrase or recovery_key)
        """A secret is set: content is never written in plaintext, whatever the server says."""
        self._unlock_passphrase = unlock_passphrase
        self._key: e2ee.AccountKey | None = None
        self._key_version: int | None = None
        self.encrypted = False
        self._reminders: dict[str, list[JSON]] = {}
        """Task id -> its live relative reminders, as of :meth:`tasks` plus our writes."""
        self._recheck_after = recheck_after
        self._sleep = sleep
        self._clock = clock
        self._created: list[_Created] = []
        """Encrypted creates of this pass, for :meth:`recheck_creates`."""
        self._last_create = 0.0

    # --- encryption ---------------------------------------------------------------------

    def begin_pass(self) -> None:
        """Check the account's encryption and unlock (or re-unlock) the key if needed.

        With a passphrase or recovery key set, encryption is expected: unless OpenTodo reports
        it on, the pass stops. Otherwise a server answering "off" (or a ``/me`` that changed
        shape) would get every write in plaintext, decrypted with the key from earlier passes.
        """
        self._created = []  # a pass that stopped early never re-checked: the repair covers it
        me = self.http.request("GET", "/api/v1/me")
        if not isinstance(me, dict):
            # Never read "encryption off" from a response we don't understand.
            raise TypeError(f"unexpected GET /api/v1/me response: {type(me).__name__}")
        enc = me.get("encryption")
        version: object = None
        if enc is None:
            enabled = False  # a server without end-to-end encryption
        elif isinstance(enc, dict) and isinstance(enc.get("enabled"), bool):
            enabled, version = enc["enabled"], enc.get("keyVersion")
        else:
            raise TypeError(f"unexpected GET /api/v1/me encryption: {enc!r}")
        if not enabled and self._expects_encryption:
            raise EncryptionExpectedError(
                "OPENTODO_ENCRYPTION_PASSPHRASE or OPENTODO_ENCRYPTION_RECOVERY_KEY is set, but "
                "OpenTodo doesn't report end-to-end encryption on, so nothing is written. If "
                "you turned encryption off, remove the secret from .env"
            )
        self.encrypted = enabled
        if not enabled:
            return
        if self._key is not None and self._key_version == version:
            return
        self._key = None  # stale (or never unlocked): unusable until the unlock below succeeds
        if not (self._passphrase or self._recovery_key):
            raise EncryptionLockedError(
                "OpenTodo has end-to-end encryption on: set OPENTODO_ENCRYPTION_PASSPHRASE "
                "or OPENTODO_ENCRYPTION_RECOVERY_KEY so the sync can read and write it"
            )
        data = self.http.request("GET", "/api/v1/encryption/keys")
        record = e2ee.KeyRecord.from_json(_obj(data).get("keys") or {})
        try:
            if self._recovery_key:
                key = e2ee.unlock_with_recovery_key(record, self._recovery_key)
            else:
                assert self._passphrase
                key = self._unlock_passphrase(record, self._passphrase)
        except e2ee.E2EEError as exc:
            raise EncryptionLockedError(f"cannot unlock OpenTodo encryption: {exc}") from None
        self._key, self._key_version = key, record.version
        log.info("OpenTodo end-to-end encryption unlocked (key record v%s)", record.version)

    def _open(self, entity: str, obj: JSON, fields: tuple[str, ...]) -> JSON:
        for f in fields:
            value = obj.get(f)
            if not e2ee.is_ciphertext(value):
                continue  # plaintext (not yet encrypted on sight) or absent
            if self._key is None:
                obj[UNREADABLE] = True
                continue
            try:
                obj[f] = self._key.open(entity, str(obj.get("id")), f, cast(str, value))
            except e2ee.DecryptError:
                obj[UNREADABLE] = True
        return obj

    def _sealing_key(self) -> e2ee.AccountKey | None:
        """The key writes are encrypted with; None only for an account without encryption.

        Never None while a secret is set, even if :meth:`begin_pass` failed or wasn't called.
        """
        if self.encrypted and self._key is not None:
            return self._key
        if self.encrypted or self._expects_encryption:
            raise EncryptionLockedError("OpenTodo encryption is not unlocked; nothing is written")
        return None

    def _seal(self, entity: str, obj_id: str, body: JSON, fields: tuple[str, ...]) -> JSON:
        key = self._sealing_key()
        if key is None:
            return body
        out = dict(body)
        for f in fields:
            if isinstance(out.get(f), str):
                out[f] = key.seal(entity, obj_id, f, out[f])
        return out

    def _create_sealed(
        self,
        entity: str,
        collection: str,
        body: JSON,
        fields: tuple[str, ...],
        headers: dict[str, str] | None = None,
    ) -> JSON:
        """Create with placeholder content, then PATCH the content sealed for the new id."""
        path = f"/api/v1/{collection}"
        if self._sealing_key() is None:
            return self._open(
                entity, _obj(self.http.request("POST", path, json=body, headers=headers)), fields
            )
        content = {f: body[f] for f in fields if f in body}
        created = _obj(
            self.http.request(
                "POST",
                path,
                json=body | dict.fromkeys(content, PLACEHOLDER),
                headers=headers,
            )
        )
        new_id = str(created["id"])
        try:
            resp = self.http.request(
                "PATCH", f"{path}/{new_id}", json=self._seal(entity, new_id, content, fields)
            )
        except Exception:
            try:
                self.http.request("DELETE", f"{path}/{new_id}", not_found_ok=True)
            except Exception as exc:  # logged; the PATCH's error is the one to raise
                log.error(  # noqa: TRY400
                    "could not remove half-created OpenTodo %s %s (title %r): %s",
                    entity,
                    new_id,
                    PLACEHOLDER,
                    exc,
                )
            raise
        self._created.append(_Created(entity, collection, new_id, content, fields))
        self._last_create = self._clock()
        return self._open(entity, _obj(resp), fields)

    def recheck_creates(self) -> int:
        """Write this pass's creates again where an open browser saved the placeholder over them.

        A browser with OpenTodo open is sent the create's plaintext placeholder, encrypts it on
        sight and saves it, sometimes after the content was written: the object then shows the
        placeholder until the next pass repairs it from TickTick (up to one loop interval).
        Each create is read back once, a few seconds after the last one, and its content is
        written again if needed. Returns how many were. Failures are only logged, as the next
        pass's repair still covers them.
        """
        created, self._created = self._created, []
        if not created:
            return 0
        wait = self._last_create + self._recheck_after - self._clock()
        if wait > 0:
            self._sleep(wait)
        rewritten = 0
        for c in created:
            try:
                if self._rewrite_if_placeholder(c):
                    rewritten += 1
            except Exception as exc:
                log.warning(
                    "could not re-check OpenTodo %s %s after creating it: %s",
                    c.entity,
                    c.obj_id,
                    exc,
                )
        return rewritten

    def _rewrite_if_placeholder(self, c: _Created) -> bool:
        path = f"/api/v1/{c.collection}/{c.obj_id}"
        data = self.http.request("GET", path, not_found_ok=True)
        if data is None:
            return False  # gone since
        if isinstance(data, dict) and isinstance(data.get(c.entity), dict):
            data = data[c.entity]  # in case it comes wrapped, like the listings
        if not (isinstance(data, dict) and str(data.get("id")) == c.obj_id):
            raise TypeError(f"unexpected response: {type(data).__name__}")
        current = self._open(c.entity, data, c.fields)
        if current.get("deleted_at") is not None:
            return False
        if not any(current.get(f) == PLACEHOLDER for f in c.content):
            return False
        self.http.request("PATCH", path, json=self._seal(c.entity, c.obj_id, c.content, c.fields))
        log.info(
            "OpenTodo %s %r: an open browser saved the create placeholder over it; written again",
            c.entity,
            c.content.get("title") or c.content.get("name") or c.obj_id,
        )
        return True

    # --- API ----------------------------------------------------------------------------

    def projects(self) -> list[JSON]:
        items = _items(self.http.request("GET", "/api/v1/projects"), "projects")
        return [self._open("project", p, NAME_CONTENT) for p in items]

    def project(self, project_id: str) -> JSON | None:
        """One project (trashed ones included, if the server sends them), or None on a 404.

        Asked when a known project is missing from :meth:`projects`: an incomplete listing
        must not read as "gone". Anything that isn't this project raises.
        """
        data = self.http.request("GET", f"/api/v1/projects/{project_id}", not_found_ok=True)
        if data is None:
            return None
        if isinstance(data, dict) and isinstance(data.get("project"), dict):
            data = data["project"]  # in case it comes wrapped, like the listings
        if isinstance(data, dict) and str(data.get("id")) == project_id:
            return self._open("project", data, NAME_CONTENT)
        raise TypeError(f"unexpected OpenTodo response for project {project_id}")

    def create_project(self, name: str) -> JSON:
        return self._create_sealed(
            "project", "projects", {"name": name}, NAME_CONTENT, _idempotency_key()
        )

    def rename_project(self, project_id: str, name: str) -> JSON:
        sealed = self._seal("project", project_id, {"name": name}, NAME_CONTENT)
        resp = self.http.request("PATCH", f"/api/v1/projects/{project_id}", json=sealed)
        return self._open("project", _obj(resp), NAME_CONTENT)

    def archive_project(self, project_id: str) -> JSON:
        """Archive a project (with its sub-projects). ``archived`` must be sent on its own."""
        resp = self.http.request("PATCH", f"/api/v1/projects/{project_id}", json={"archived": True})
        return self._open("project", _obj(resp), NAME_CONTENT)

    def restore_project(self, project_id: str) -> JSON:
        """Bring a project back from the Trash; its tasks, only hidden, come back with it."""
        resp = self.http.request(
            "PATCH", f"/api/v1/projects/{project_id}", json={"deleted_at": None}
        )
        return self._open("project", _obj(resp), NAME_CONTENT)

    def rename_label(self, label_id: str, name: str) -> JSON:
        sealed = self._seal("label", label_id, {"name": name}, NAME_CONTENT)
        resp = self.http.request("PATCH", f"/api/v1/labels/{label_id}", json=sealed)
        return self._open("label", _obj(resp), NAME_CONTENT)

    def labels(self) -> list[JSON]:
        items = _items(self.http.request("GET", "/api/v1/labels"), "labels")
        return [self._open("label", x, NAME_CONTENT) for x in items]

    def create_label(self, name: str) -> JSON:
        return self._create_sealed(
            "label", "labels", {"name": name}, NAME_CONTENT, _idempotency_key()
        )

    def tasks(self) -> list[JSON]:
        """Open, completed and soft-deleted (``deleted_at`` set) tasks, with :data:`REMINDERS`."""
        data = self.http.request("GET", "/api/v1/tasks", params={"include_deleted": "true"})
        self._load_reminders()
        return [
            self._with_reminders(self._open("task", t, TASK_CONTENT)) for t in _items(data, "tasks")
        ]

    def create_task(self, body: JSON, *, idempotency_key: str) -> JSON:
        body, wanted = _split_reminders(body)
        headers = {"Idempotency-Key": idempotency_key}
        created = self._create_sealed("task", "tasks", body, TASK_CONTENT, headers)
        if wanted:
            try:
                self._set_reminders(str(created["id"]), wanted)
            except Exception as exc:
                # The task exists now: failing here would create it again next pass.
                log.error("OpenTodo task %s: reminders not added: %s", created["id"], exc)  # noqa: TRY400
        return self._with_reminders(created)

    def update_task(self, task_id: str, body: JSON) -> JSON:
        body, wanted = _split_reminders(body)
        sealed = self._seal("task", task_id, body, TASK_CONTENT)
        # The task first: relative reminders fire from its (possibly new) due.
        resp = self.http.request("PATCH", f"/api/v1/tasks/{task_id}", json=sealed)
        if wanted is not None:
            self._set_reminders(task_id, wanted)
        return self._with_reminders(self._open("task", _obj(resp), TASK_CONTENT))

    # --- reminders ----------------------------------------------------------------------

    def _load_reminders(self) -> None:
        data = self.http.request("GET", "/api/v1/reminders")
        self._reminders = {}
        for r in _items(data, "reminders"):
            if (
                r.get("deleted_at") is None
                and r.get("kind") == "relative"
                and r.get("task_id")
                and isinstance(r.get("offset_minutes"), int)
            ):
                self._reminders.setdefault(str(r["task_id"]), []).append(r)

    def _with_reminders(self, task: JSON) -> JSON:
        mine = self._reminders.get(str(task.get("id")), [])
        task[REMINDERS] = sorted(int(r["offset_minutes"]) for r in mine)
        return task

    def _set_reminders(self, task_id: str, wanted: list[int]) -> None:
        """Make the task's relative reminders exactly ``wanted`` (one per offset)."""
        current = self._reminders.setdefault(task_id, [])  # updated as each write lands
        missing = list(wanted)
        for r in list(current):
            if r["offset_minutes"] in missing:
                missing.remove(r["offset_minutes"])
            else:
                self.http.request("DELETE", f"/api/v1/reminders/{r['id']}", not_found_ok=True)
                current.remove(r)
        for minutes in missing:
            created = self.http.request(
                "POST",
                "/api/v1/reminders",
                json={"task_id": task_id, "kind": "relative", "offset_minutes": minutes},
                headers=_idempotency_key(),
            )
            current.append(_obj(created) | {"offset_minutes": minutes})

    def complete_occurrence(self, task_id: str, date: str, completed_at: int | None) -> JSON:
        """Complete one occurrence of a repeating task; the current one moves the series on."""
        body = {} if completed_at is None else {"completed_at": completed_at}
        resp = self.http.request(
            "POST", f"/api/v1/tasks/{task_id}/occurrences/{date}/complete", json=body
        )
        return self._open("task", _obj(resp), TASK_CONTENT)

    def log_habit(self, habit_id: str, day: str, state: str, timezone: str | None) -> JSON:
        """Log a habit's day as the app does (``done``, ``tiny``, ``skipped`` or ``clear``).

        The current occurrence completes and moves the habit; an earlier day gets its record.
        Returns ``{"habit": {..., "current_date"}, "days": [...]}``.
        """
        body: JSON = {"state": state, "date": day}
        if timezone:
            body["timezone"] = timezone
        return _obj(self.http.request("POST", f"/api/v1/habits/{habit_id}/log", json=body))

    def delete_task(self, task_id: str) -> None:
        """Soft delete (to the Trash)."""
        self.http.request("DELETE", f"/api/v1/tasks/{task_id}", not_found_ok=True)


def _idempotency_key() -> dict[str, str]:
    """A fresh key for one create: OpenTodo dedupes that call's retries (see Http.request)."""
    return {"Idempotency-Key": f"ticktick-opentodo-sync-{uuid.uuid4()}"}


def _split_reminders(body: JSON) -> tuple[JSON, list[int] | None]:
    if REMINDERS not in body:
        return body, None
    rest = dict(body)
    wanted = rest.pop(REMINDERS)
    return rest, sorted({int(m) for m in wanted or ()})


def _items(data: Any, key: str) -> list[JSON]:
    """The ``key`` list of a response; anything else raises (never read as "none").

    So does a listing that says it is one page of several: no paging is documented, and an
    absent task reads as deleted (an absent reminder as removed, with no bulk guard).
    """
    items = data.get(key) if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise TypeError(f"unexpected OpenTodo response: no {key!r} list")
    if _more_pages(data, len(items)):
        raise TypeError(f"OpenTodo sent one page of {key}; this sync can't page them yet")
    return [x for x in items if isinstance(x, dict)]


def _more_pages(data: JSON, n: int) -> bool:
    if data.get("has_more") or data.get("hasMore"):
        return True
    if any(data.get(k) for k in ("next", "next_cursor", "nextCursor", "next_page")):
        return True
    total = data.get("total")
    return isinstance(total, int) and total > n


def _obj(data: Any) -> JSON:
    return cast(JSON, data) if isinstance(data, dict) else {}
