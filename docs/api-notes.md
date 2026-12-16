# API notes

Checked on 2026-11-21 against:

- TickTick: <https://developer.ticktick.com/docs/openapi.md> (the developer site is a JS app; this markdown file is its source)
- OpenTodo: <https://open-todo.app/docs/api/> and the generated spec
  `docs/openapi.json` in `github.com/OpenTodoApp/OpenTodo` (also served by every
  server at `GET /api/v1/openapi.json`, no auth). Docs version 1.6.0.

Items marked **UNVERIFIED** are not in the docs. The code handles them defensively. Confirm them on the first dry run and update this file.

## TickTick Open API

### Auth

- **Personal API token** (TickTick web → avatar → Settings → Account → API Token). It is sent as `Authorization: Bearer <token>`. This is what ticktick-opentodo-sync uses.
- OAuth2 exists: `https://ticktick.com/oauth/authorize` and then `POST https://ticktick.com/oauth/token` (Basic auth with client id/secret, form-encoded, `grant_type=authorization_code`, scopes `tasks:read tasks:write`). The docs describe **no refresh grant** and **no token lifetime**. Not used.
- Revoke: `POST /oauth/revoke` with `token=`.

### Base URL and endpoints

Base: `https://api.ticktick.com`

| Purpose | Method + path | Notes |
|---|---|---|
| User preferences | `POST /open/v1/preference` | `{"timeZone": "America/Los_Angeles"}`; used as the default zone |
| List projects | `GET /open/v1/project` | optional `offset` ("zero-based result offset") and `limit` (default 200 when either is given; no maximum stated). A bare array, with nothing to say more exist, and what a call without either parameter returns is undocumented (checked 2026-11-25). The sync pages with `limit=200` until a short page, and fails if a full page brings no new list (offset ignored): a missing list reads as deleted. Project: `id,name,color,sortOrder,closed,groupId,viewMode,permission,kind` (`TASK`/`NOTE`) |
| Project + tasks | `GET /open/v1/project/{projectId}/data` | `{project, tasks, columns}`. **`tasks` = undone tasks only** (ProjectData definition). An answer that isn't that shape (empty, `[]`, `{}`, an error object) raises rather than reading as "no tasks", which made every paired task in the list look deleted. A missing `tasks` next to `project` or `columns` is read as an empty list (**UNVERIFIED** whether TickTick omits it) |
| Get task | `GET /open/v1/project/{projectId}/task/{taskId}` | 200 Task / 404 |
| Create task | `POST /open/v1/task` | `title`, `projectId` required; returns Task |
| Update task | `POST /open/v1/task/{taskId}` | body must include `id`, `projectId`. **UNVERIFIED** whether omitted fields are cleared, so ticktick-opentodo-sync sends the full merged task. It reads the task again right before writing and merges over that copy. If the synced fields or the checklist changed since the pass read the task, the write waits for the next pass, because it would undo the change (2026-11-25). The same task waiting 3 passes in a row is counted as an error, logged with the fields that differ: a real edit is picked up by the next pass, so it means the list and single-task answers disagree (2026-11-26) |
| Complete task | `POST /open/v1/project/{projectId}/task/{taskId}/complete` | no body, no content |
| Delete task | `DELETE /open/v1/project/{projectId}/task/{taskId}` | |
| Move task | `POST /open/v1/task/move` | body: array of `{fromProjectId,toProjectId,taskId}`; returns `[{id, etag}]` |
| Batch | `POST /open/v1/task/batch` | `{add:[], update:[]}` ≤ 50 each; returns `id2etag`/`id2error` (`DELETED`, `NOT_EXISTED`, ...). Not used in v1 |
| Completed tasks | `POST /open/v1/task/completed` | `{projectIds,startDate,endDate}`, max 200 |
| Filter | `POST /open/v1/task/filter` | status/priority/tags filters, max 200 |
| Undone in range | `POST /open/v1/task/undone` | ≤ 14-day window; `projectIds` accepts `"inbox"` |
| Create project | `POST /open/v1/project` | `{name, color?, viewMode?, kind?}` returns Project |
| Tags | `GET /open/v1/tag` | `[{name,label,sortOrder,color,type}]` |

### Task object

`id, projectId, title, content, desc, isAllDay, startDate, dueDate, timeZone, reminders[], repeatFlag ("RRULE:..."), repeatFrom, priority, status, completedTime, sortOrder, items[] (checklist), tags[] (names), kind (TEXT|NOTE|CHECKLIST), parentId, assigneeUsername, focusSummaries`. Responses also carry `etag` (seen in the completed/filter examples).

- Dates are formatted `yyyy-MM-dd'T'HH:mm:ssZ`, e.g. `2019-11-13T03:00:00+0000`. Some examples include milliseconds (`2026-03-04T23:58:20.000+0000`), so the parser accepts both.
- `priority`: None `0`, Low `1`, Medium `3`, High `5`.
- `status`: Abandoned (Won't Do) `-1`, Normal `0`, Completed `2`. Checklist items use `0`/`1`.
- Checklist items (`items[]`: `id, title, status, sortOrder, completedTime, isAllDay, startDate, timeZone`) live inside the task. ticktick-opentodo-sync changes them by writing the whole task with the edited `items` list: new items without `id` get one from TickTick, and omitted items are removed (verified 2026-11-22). Child tasks carry `parentId`; parents list `childIds`. Creating a child with `parentId` works (**verified 2026-11-22**: the parent's `childIds` lists it). Ticking an item by writing the task with an edited `items` list works (verified 2026-11-22).
- `content` holds the notes for TEXT tasks. `desc` is the "description of checklist" for CHECKLIST tasks.
- **No `modifiedTime` on tasks**, and no modified-since filter. Every run is a full pull plus a hash diff.

### Inbox

- The docs never say whether the project list includes the Inbox. **UNVERIFIED.** Community reports say it does not.
- Several endpoints accept the literal `inbox` in place of a project ID (`completeTasks` defaults to the inbox; `task/undone` documents `"inbox"`). ticktick-opentodo-sync calls `GET /open/v1/project/inbox/data` (**UNVERIFIED**, check on the first dry run). It learns the real inbox ID (`inbox<digits>`) from the response's `project.id` or from its tasks' `projectId`.

### Deleted vs completed

- Project data returns only undone tasks. When a paired, previously open task disappears, ticktick-opentodo-sync calls `GET .../task/{id}`:
  - `404` → deleted.
  - An empty `200` (no body, or `{}`) → deleted (**UNVERIFIED** whether TickTick answers that way; kept so a deletion isn't missed). Any other answer that isn't the task (a list, an error object, another id) raises.
  - Task with `deleted` truthy → deleted (**UNVERIFIED** field, handled in case trashed tasks are still returned).
  - `status` `2` or `-1` → completed.
  - `status` `0` → still open but out of scope (moved to a closed list or turned into a subtask). Left alone.
- If a task's last known state was completed, it is not refetched; it is assumed unchanged until it shows up open again. The exception is when its OpenTodo copy changed: that change will be written back, so the task is fetched first, and if it's gone it counts as deleted in TickTick (2026-11-25; before, the write failed on every pass).
- Each pair stores the list its task was last seen in, refreshed on every pass that sees the task (2026-11-25). Before, only the sync's own moves updated it, so a task moved in the TickTick app and later completed was looked up under its old list. **UNVERIFIED** whether `GET`/`DELETE …/project/{another list}/task/{id}` answers 404; the sync assumes it may, and the test fakes do.
- Caveat: a task moved to a list ticktick-opentodo-sync doesn't pull (or moved and completed between two passes) is still looked up under its previous list, may 404 and be treated as deleted. The bulk-delete guard limits the blast radius.

### Rate limits

Not documented. ticktick-opentodo-sync spaces requests (`TICKTICK_OPENTODO_SYNC_HTTP_MIN_INTERVAL`, default 0.3 s). It retries connection errors, timeouts, 429 and 5xx with backoff, honouring `Retry-After`, but only for requests that are safe to repeat: reads (including TickTick's POST reads), updates, deletes and check-ins. A create or a completion is repeated only when the answer says it wasn't acted on (a connection error, 429, 503 with `Retry-After`). Repeating a TickTick task create whose answer was lost makes a duplicate, and repeating `…/complete` moves a repeating task on twice. One pass is about `3 + number of lists` requests plus one GET per task that disappeared.

### Recurrence

Completing a repeating task through the API (`.../complete`) moves it to its next date under the same id and **unticks its checklist items** (verified 2026-11-22). `repeatFlag` is an RRULE string plus `repeatFrom`, returned as a string (`"0"` from due date, `"1"` from completion date, `"2"` calendar; `"2"` behaves like `"0"` in practice). **Verified 2026-11-22:** an update with `repeatFlag: ""` removes the rule. Completing a recurring task keeps the same task ID and advances its dates. The completed instance is a **separate task with a new ID**, `status` 2, the old `dueDate` and `completedTime`, listed by `POST /open/v1/task/completed` (filters on completion time; verified 2026-11-23 for both app and API completions). The live task carries no link to it: match by list, title and old due date. Updates merge over the full task, so fields the sync doesn't model are preserved.

### Reminders

`reminders` is a list of iCalendar `TRIGGER:` durations from the due time (`TRIGGER:PT0S` at due time, `TRIGGER:-PT30M`, `TRIGGER:-P1D`). For an all-day task they count from **midnight** of the day (`TRIGGER:P0DT9H0M0S` is 09:00 on the day, `TRIGGER:-P0DT15H0M0S` 09:00 the day before); the apps write that long form. `TRIGGER:-PT0S` occurs too and means the same as `PT0S`.

### Habits

`GET /open/v1/habit` (all habits; `status` 0 = in use), `GET /open/v1/habit/sections` (built-in `_morning`, `_afternoon`, `_night`), `POST /open/v1/habit` (create), `POST /open/v1/habit/{id}` (update; only the fields sent), no delete. `GET /open/v1/habit/checkins?habitIds=a,b&from=YYYYMMDD&to=YYYYMMDD` (`from` inclusive, **`to` exclusive**: `from=20261124&to=20261124` returns nothing, seen 2026-11-25) returns `[{habitId, checkins: [{stamp, status, value, goal, time, opTime}]}]`; `POST /open/v1/habit/{id}/checkin` `{stamp, status, value, goal, time, opTime}` creates or updates that day. Check-in `status`: 0 unmarked, 1 not completed, 2 completed (from the TickTick connector's tool schema). **Check-ins from 2019 and early 2020 have `status: null`** and only `value` and `goal` (seen 2026-12-15); counting `value` ≥ `goal` as done gives TickTick's own totals. One request can span all years (`from=20000101`): the answer has one document per habit and year, so a habit comes back several times. Typical habit: `type` `Boolean`, `goal` 1, rule `RRULE:FREQ=WEEKLY;INTERVAL=1;BYDAY=SU,MO,TU,WE,TH,FR,SA`, reminders as `"HH:MM"` strings.

## OpenTodo REST API

### Auth and conventions

- Base path `/api/v1`. All requests and responses are JSON.
- `Authorization: Bearer ot_...` (workspace tokens: `otw_...`). Create one in Settings → Integrations → API tokens, or `POST /api/v1/tokens {name, scope}`. Scopes: `full` (needed for writes), `read`, `agent`, `admin`.
- Errors: `{"error": {"code": "invalid_input", "message": "..."}}`.
- **Writes with unknown fields are rejected whole** (400 `bad_request`), so payloads contain only known fields.
- `POST` accepts an `Idempotency-Key` header on every collection.
- Timestamps are Unix **milliseconds**. Dates are floating `YYYY-MM-DD`.
- Rate limits are documented only for auth, quick-add (60/min) and agent tokens (30 writes/min, 1,000 changed items/day). **Use a `full` token, not `agent`.** There is no general REST limit.

### Endpoints

| Purpose | Method + path | Notes |
|---|---|---|
| List tasks | `GET /api/v1/tasks` | `{tasks:[...]}`: open **and** completed. `?include_deleted=true` adds tombstones (`deleted_at` set). `?project_id=` filters. `completed_after/before` select only completed tasks. No pagination documented. A listing that says it's one page of several (`has_more`, a `next` link or cursor, a `total` above its count) is refused, for every OpenTodo listing: absent tasks would read as deleted |
| Get task | `GET /api/v1/tasks/{id}` | the task object itself (not wrapped); 404 when it doesn't exist. Projects and labels answer `GET …/{id}` the same way (checked 2026-12-04) |
| Create task | `POST /api/v1/tasks` | 201 returns task |
| Update task | `PATCH /api/v1/tasks/{id}` | partial; returns task |
| Complete / reopen | `PATCH` with `completed_at` | ms timestamp completes; `null` reopens. No dedicated route except for recurring occurrences |
| Delete task | `DELETE /api/v1/tasks/{id}` | soft delete to Trash (204); `DELETE .../purge` is permanent |
| Projects | `GET/POST /api/v1/projects`, `GET/PATCH/DELETE /api/v1/projects/{id}` | create: `name, color, parent_id, icon, flow_mode`. Archive: `PATCH {"archived": true}`, sent on its own (other fields with it: 400). `DELETE` is a tombstone (Trash): it leaves the project's tasks alone (`project_id` kept, apps hide them); restore with `PATCH {"deleted_at": null}`. **UNVERIFIED** whether `GET` lists trashed projects (with `deleted_at`), and whether `GET …/{id}` answers for one. A paired project missing from the listing is looked up with `GET …/{id}`: only a 404 reads as gone, and one that answers is used (restored if trashed). Without that, one incomplete listing made a duplicate project and then a duplicate TickTick list (2026-11-26) |
| Labels | `GET/POST /api/v1/labels`, `.../{id}` | create `{name, color?}`; an existing label with the same name returns 200 |
| History | `GET /api/v1/tasks/{id}/history` | change sets from the op log |
| Webhooks | `/api/v1/webhooks` | `task.created/updated/completed/reopened/deleted`, HMAC-signed. Not used: the sync usually runs where the OpenTodo server can't reach it |

### Task object (spec `components/schemas/Task`)

Relevant fields: `id` (string, UUID), `title`, `description` (Markdown), `project_id` (string or `null` = **Inbox**), `parent_id` (subtasks), `priority` (1–4, **1 highest, 4 default**), `due` (`{date: "YYYY-MM-DD", time?: "HH:MM", tz?: IANA}`; `tz` only with `time`; without `tz` the due is floating), `deadline`, `start`, `labels` (label **IDs**; writing replaces the whole list), `completed_at` (ms or null), `deleted_at` (ms or null), `created_at`, `recurrence` (rule string), `series_id`, `occurrence_date`, `habit`.

- **No `updated_at`** and no modified-since filter on tasks. A change feed exists (`/api/v1/sync`, `/api/v1/activity`, SSE `sync/events`, webhooks), but a hash diff is simpler and enough at this scale.
- No tags. Labels are separate objects.
- Recurring series: a task with `recurrence`, OpenTodo's canonical English phrase (`every 2 weeks on saturday`, grammar in OpenTodo `docs/recurrence.md`), **not** an RRULE. Writers store `every N weeks` when the due date is on the single weekday ("Compatible"). Occurrence records carry `series_id`/`occurrence_date`; a *completed* one (`completed_at` set, not `skipped`) means "this date of the series was done". Otherwise they are ignored.
- Completing a series (app, or REST `PATCH completed_at`) does not complete the task: it records a completed occurrence and moves the task to its next date. ticktick-opentodo-sync therefore sends `recurrence: null` with `completed_at` when TickTick says a repeating task is really done.

### End-to-end encryption

Source: OpenTodo `docs/e2ee.md`, `docs/api.md` ("End-to-end encryption") and the Go reference `internal/e2ee/crypt/crypt.go` (checked 2026-11-21, commit 33868fb).

- `GET /api/v1/me` → `encryption: {enabled, keyVersion}`. `GET /api/v1/encryption/keys` (a `full` token is enough) → `{keys: {version, kdf: 1, salt, iterations, wrappedByPassphrase, wrappedByRecovery, ...}}`, base64url without padding.
- Account key: 32 bytes, AES-KW (RFC 3394) wrapped under PBKDF2-HMAC-SHA-256(NFC(passphrase), salt 16 B, 600k–10M iterations), or under HKDF-SHA-256(recovery key, salt = 32 zero bytes, info `opentodo/e2ee/recovery-kek/v1`). Recovery key text: 52 base32 chars (+ a 4-char SHA-256 checksum). Case, spaces and dashes are ignored, and `0/1/8` read as `O/I/B`.
- Value: `"enc:v1:" + base64url(nonce12 || AES-256-GCM ciphertext || tag16)`, AAD `entity \0 id \0 field`. A ciphertext belongs to **one** id and field.
- Encrypted fields used here: task `title`, `description`; project `name`; label `name`. Everything else (`due`, `priority`, `labels` ids, `project_id`, `completed_at`, ...) stays plaintext.
- REST writes of plaintext are accepted and re-encrypted by the next unlocked device ("encrypt on sight"). Their plaintext stays in history until `POST /api/v1/encryption/purge-history`.
- **REST creates assign the id on the server.** With an `Idempotency-Key` it is derived using a secret salt, so the client can't predict it. ticktick-opentodo-sync creates with placeholder content, then PATCHes the ciphertext. If that PATCH fails, it deletes the half-created object. **Race (seen 2026-11-22):** an open, unlocked browser receives the plaintext placeholder from the create, encrypts it on sight and saves it ~0.4 s later, overwriting the content the PATCH just wrote (task history shows the third change set from the browser's device id). The next pass repairs it (`Snapshot.damaged`; for projects, `World.project_renames`, applied in `Syncer._apply_projects`; for labels, `Syncer._repair_labels`). Projects are hit too (the "Habits" project, 2026-11-24). Since 2026-12-04 the client also reads its creates back in the same pass, at least 3 s after the last one, and writes the content again where needed (`OpenTodo.recheck_creates`).
- **Occurrence records get their title from a browser.** On an encrypted account, a record written by `…/occurrences/{date}/complete` or `/habits/{id}/log` has no title until an unlocked device fills it in from the series. One filled while the series held the placeholder keeps the placeholder (three "Eat Fruits" days, 2026-11-24). `Syncer._repair_records` gives such records the series' title.
- `description` is the Markdown projection of `notes_doc` (the rich-text doc). A REST write of `description` alone is folded into the doc by the next device that opens the note.
- Label create refuses an empty `name` (`label.name must not be empty`). Task create needs no title.

### Reminders

Separate records, not task fields: `GET /api/v1/reminders` → `{"reminders": [{id, task_id, kind, offset_minutes, fire_at, delivered_at, dismissed_at, created_at, deleted_at}]}`; `POST /api/v1/reminders` `{task_id, kind, offset_minutes}` (accepts `Idempotency-Key`); `PATCH`/`DELETE /api/v1/reminders/{id}`. Kinds: `relative` (minutes from the due time; a date-only due counts from **09:00** in the zone the user's devices last reported), `absolute` (`fire_at`), `deadline`, `arrive`/`leave` (location). The server computes and recomputes `fire_at` of relative reminders when `due` changes, also on a REST `PATCH`. No content fields, so nothing is encrypted. Reminders are personal (per user). Source: OpenTodo `docs/api.md` "Reminders and push" and `docs/sync.md` "Reminders"; OpenTodo's own TickTick importer applies the same −540 shift to all-day triggers (`internal/importer/profile_ticktick.go`).

### Recurring occurrences

`POST /api/v1/tasks/{id}/occurrences/{date}/complete` (`{completed_at?}`): on the current occurrence, writes a completed record (`series_id`, `occurrence_date`) and moves the series to its next date. Refused (`400 not_an_occurrence`) for a date before the current occurrence or a rule that repeats after completion. Also `…/skip` and `PATCH …/occurrences/{date}`. On an encrypted account the record carries no title until an unlocked device fills it in.

### Habits

A habit is a repeating task with `habit: true`; each day is an occurrence record (`series_id`, `occurrence_date`, `completed_at`, `skipped`, `tiny`). `POST /api/v1/habits/{id}/log` `{state: done|tiny|skipped|clear, date, timezone}`: the current day (its due date, or today while overdue) completes and moves the habit on; an earlier scheduled day gets its own record; `clear` removes a record. Refused (400) for a future day or a day outside "the habit's first day (due date or earliest record) to today" (OpenTodo `internal/habits/view.go` `PlanLog`). A habit's history therefore can't reach back before it existed unless its due date is moved to the earlier day and that day is logged first; with the due date then moved back, every scheduled day in between is accepted (how `--import-habit-history` works, 2026-12-15). Moving the due date onto a day that has a record is a 409 `series_date_taken`. Habit titles in `/api/v1/habits` read `[encrypted]` on an encrypted account; the sync reads habits from `/api/v1/tasks` instead.

### Project object

`id, name, color, icon, description, parent_id, position, archived, status, flow_mode, workspace_id, created_at, deleted_at`. `archived` is a boolean; `status` is `active` or `maintenance`, not archive state. There is **no Inbox project object**: the Inbox is `project_id: null`.

## Field mapping (v1)

| Normalized | TickTick | OpenTodo |
|---|---|---|
| title | `title` (stripped) | `title` (stripped) |
| notes | `content` (TEXT) / `desc` (CHECKLIST), CRLF→LF, trailing whitespace stripped | `description` |
| due | `dueDate` + `isAllDay` + `timeZone`. All-day: the date in the task's zone. Timed: local wall time + zone | `due {date, time, tz}`. Floating time takes the default zone |
| priority | `0` none, `1` low, `3` medium, `5` high (`2`→low, `4`→medium on read) | `4` none, `3` low, `2` medium, `1` high |
| tags | `tags` (names, lowercased) | `labels` (IDs → names, lowercased; missing labels created) |
| completed | `status` ∈ {2, -1} | `completed_at != null` |
| project | `projectId` (inbox ID → Inbox) | `project_id` (`null` → Inbox) |
| reminders | `reminders[]` `TRIGGER:` durations; all-day: from midnight (offset = minutes − 540) | `relative` reminders' `offset_minutes` (other kinds left alone) |

The default zone is `TICKTICK_OPENTODO_SYNC_TIMEZONE`, falling back to TickTick's `preference.timeZone` and then to UTC.

TickTick `startDate`: on create it is set to `dueDate`. On update it follows `dueDate` only if it was equal to it or later than the new due. Ranges are otherwise left alone.
