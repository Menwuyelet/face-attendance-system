# Attendance tracking system: data model

- Version 1.0 · 30 December 2026
- By: Menu Temesgen

Related documents: [PRD](prd.md) · [Architecture](architecture.md) · [API](api.md) · [Decisions](decisions.md) · [Schema (DBML)](schema.dbml)

## Overview

This document defines the database for the attendance tracking system. Fields are not null unless marked nullable. FK means foreign key. Primary keys are UUIDs (including foreign keys and `audit.entity_id`); Django Simple JWT's `token_blacklist` tables keep their own integer IDs, with `user_id` as UUID. All timestamps are stored in UTC (`timestamptz`); shift dates are computed in one organization time zone.

## Entity relationship diagram

See [schema.dbml](schema.dbml) for the authoritative DBML definition. ([Legacy dbdiagram.io link](https://dbdiagram.io/d/Booking_service_db-689877ecdd90d17865413d9a) — unverified against the current schema.)

## Tables

### `user`

A person who can sign in.

| Field | Description |
|---|---|
| `id` | Primary key |
| `email` | Sign-in name, unique |
| `employee_id` | FK employee, nullable, unique |
| `password_hash` | Hashed password |
| `role` | system_admin, hr or shift_manager |
| `archived_at` | Nullable, when the user was archived |
| `must_change_password` | Default true |

### `employee`

A person whose attendance is tracked.

| Field | Description |
|---|---|
| `id` | Primary key |
| `name` | First name |
| `last_name` | Last name |
| `department_id` | FK department |
| `consent_date` | Biometric consent, nullable until given |
| `deactivated_at` | Full timestamp (UTC), nullable while active; set when the employee leaves |

### `department`

An organizational unit.

| Field | Description |
|---|---|
| `id` | Primary key |
| `name` | Department name |

### `shift`

A recurring work schedule owned by a department.

| Field | Description |
|---|---|
| `id` | Primary key |
| `name` | Shift name |
| `department_id` | FK department |
| `manager_id` | FK user, the regular manager |
| `start_time` | Scheduled start (time in organization time zone) |
| `end_time` | Scheduled end (time in organization time zone) |
| `working_days` | List of ISO weekday numbers (`1=Monday … 7=Sunday`), non-empty, no duplicates |
| `grace_period` | Allowed lateness in minutes |
| `check_in_opens_before` | Minutes before `start_time` the check-in session opens, default 15 |
| `check_out_opens_after` | Minutes after `end_time` the check-out session opens, default 0 |
| `session_duration` | Session duration in minutes, default 30 |

### `shift_assignment`

Which shift an employee belongs to, and when.

| Field | Description |
|---|---|
| `id` | Primary key |
| `employee_id` | FK employee |
| `shift_id` | FK shift |
| `start_date` | First day |
| `end_date` | Last day, nullable while current |

### `manager_substitution`

Temporary cover for a shift manager.

| Field | Description |
|---|---|
| `id` | Primary key |
| `shift_id` | FK shift |
| `substitute_id` | FK user with the shift_manager role |
| `start_date` | First day |
| `end_date` | Last day, required |
| `created_by` | FK user |

### `biometrics`

An employee's face data.

| Field | Description |
|---|---|
| `id` | Primary key |
| `employee_id` | FK employee, unique |
| `encrypted_data` | Encrypted face embedding |

### `leave`

A date range when an employee is excused.

| Field | Description |
|---|---|
| `id` | Primary key |
| `employee_id` | FK employee |
| `start_date` | First day |
| `end_date` | Last day |
| `reason` | Why leave was recorded |

### `session`

One check-in or check-out session for a shift on a date.

| Field | Description |
|---|---|
| `id` | Primary key |
| `shift_id` | FK shift |
| `date` | Day the shift starts |
| `type` | `in` or `out` |
| `opening_time` | Full timestamp (UTC), planned opening time |
| `close_time` | Full timestamp (UTC), planned closing time (required) |
| `opened_at` | Full timestamp (UTC), nullable until actually opened (empty means missed) |
| `closed_at` | Full timestamp (UTC), nullable until actually closed |
| `pending_review_at` | Full timestamp (UTC), nullable until entering `pending_review` |
| `approved_by` | FK user, nullable until approved |
| `approved_at` | Full timestamp (UTC), nullable until approved |
| `status` | scheduled, open, closed, pending_review, approved or finalized_unreviewed |

### `record`

An employee's result for a shift on a date (one record per person per day).

| Field | Description |
|---|---|
| `id` | Primary key |
| `shift_id` | FK shift |
| `date` | Day the shift starts |
| `employee_id` | FK employee |
| `status` | absent, present, late or on_leave |
| `check_in_at` | Nullable |
| `check_out_at` | Nullable |

### `attendance_event`

One scan or manual entry, kept as evidence.

| Field | Description |
|---|---|
| `id` | Primary key |
| `session_id` | FK session |
| `employee_id` | FK employee |
| `type` | in or out |
| `method` | face or manual |
| `device_id` | FK device, nullable |
| `created_by` | FK user, nullable |
| `occurred_at` | When it happened |
| `received_at` | When the server received it |
| `reason` | Nullable, required for manual entries |

### `device`

A registered capture device.

| Field | Description |
|---|---|
| `id` | Primary key |
| `department_id` | FK department |
| `name` | Device label |
| `key_hash` | Hash of the device key |
| `active` | Whether it may submit |
| `revoked_at` | Nullable |

### `audit`

A history of changes.

| Field | Description |
|---|---|
| `id` | Primary key |
| `actor_id` | FK user, nullable for system jobs |
| `action` | What was done |
| `date` | Date of the change |
| `time` | Time of the change |
| `entity_type` | Kind of item changed |
| `entity_id` | Which item |
| `old_value` | Nullable |
| `new_value` | Nullable |
| `reason` | Nullable |

### Refresh-token blacklist (`token_blacklist`)

Refresh-token revocation uses Django Simple JWT's `token_blacklist` tables in PostgreSQL (`token_blacklist_outstandingtoken` and `token_blacklist_blacklistedtoken`) to revoke tokens on logout and when a user is archived.

## Constraints

- Unique: `user.email` (case-insensitive via `user_email_ci_unique`), `user.employee_id` (when set), `department.name` (case-insensitive via `department_name_ci_unique`), `shift (department_id, name)` (case-insensitive via `shift_department_name_ci_unique`), `device (department_id, name)` (case-insensitive via `device_department_name_ci_unique`), `device.key_hash`, `biometrics.employee_id`, `session (shift_id, date, type)`, `record (employee_id, shift_id, date)`
- `device.active = true` iff `device.revoked_at IS NULL`.
- `session.close_time > session.opening_time`.
- `shift.start_time != shift.end_time` (night shifts have `end_time < start_time`).
- A shift's `in` and `out` sessions must not overlap within a shift cycle or across consecutive working days (settings or edits that would cause overlap are rejected).
- `shift.check_in_opens_before >= 0`, `shift.check_out_opens_after >= 0`, `shift.session_duration > 0`, `shift.grace_period >= 0`.
- `shift.grace_period < shift.session_duration - shift.check_in_opens_before` (shorter than the time the check-in session stays open after shift start; validated on every write path and in DB).
- `shift.manager_id` must be an active user with the `shift_manager` role.
- Employees can only join shifts in their own department (`employee.department_id = shift.department_id`). Changing an employee's or shift's department while current or future assignments exist returns `409`.
- `shift_assignment.end_date` is **inclusive** (null means no end). Overlap prevented by PostgreSQL `ExclusionConstraint` using `btree_gist` on `(employee_id, daterange(start_date, end_date, '[]'))` (returns `409`).
- Leave ranges for one employee do not overlap. Overlap is prevented by a PostgreSQL `ExclusionConstraint` using `btree_gist` on `(employee_id, daterange(start_date, end_date, '[]'))` (required inclusive `end_date`; returns `409`). `reason` is required and non-blank.
- Substitutions for one shift do not overlap. Overlap is prevented by a PostgreSQL `ExclusionConstraint` using `btree_gist` on `(shift_id, daterange(start_date, end_date, '[]'))` (inclusive `end_date`; returns `409`). The substitute must be an active user with the `shift_manager` role and cannot be `shift.manager_id`. The same substitute may cover multiple shifts on overlapping dates.
- Non-overlap constraints require PostgreSQL `EXCLUDE` (`btree_gist`) or app-level locking; `attendance_event.type = session.type` and the substitute role check require a composite FK/trigger or app-level validation.
- `end_date` is never before `start_date`.
- `attendance_event.type` must match the referenced `session.type`.
- A manual entry attaches to that day's session of the same `type`.
- Manual events require `created_by` and `reason`, and have no `device_id`. Face events require `device_id`, and have no `created_by` or `reason`.

## Rules

- Events are never edited or deleted. Records may be corrected, with an audit entry.
- Users are archived, never deleted. An archived user cannot sign in and their refresh tokens are blacklisted. Archiving a user who manages a shift or holds a current or future substitution (`end_date >= today`) returns `409` (past-only substitutions do not block). Admin can unarchive a user unless their linked employee is deactivated (`409`); the email stays reserved while archived. One-time passwords do not expire in version 1.
- A record is created on the first check-in. When the check-in session closes, a job adds missing records (`absent` or `on_leave`) for that shift and date and never overwrites existing ones.
- If a session never opened (e.g. worker outage), it moves to `pending_review` with no automatic absences and is shown as missed (`opened_at` is empty).
- When an employee is deactivated (`deactivated_at` set), biometrics are deleted immediately, their current shift assignment ends today (`end_date = today`, audited), future assignments are deleted (audited), existing records are kept, and no new absences are added from that date. If the employee has an active linked user account, that account is archived and its tokens revoked in the same transaction, with its own `user.archived` audit entry (skipped if already archived). Deactivating an employee whose linked user manages a shift or holds a current or future substitution (`end_date >= today`) returns `409`.
- Lateness is always measured from `shift.start_time`; arriving exactly at `start_time + grace_period` is `present`.
- A manual check-in added after absence marking updates the record: sets `check_in_at` and changes `absent` to `present` or `late`, using `occurred_at`, with an audit entry. The absence job still never overwrites existing records.
- Manual entry `occurred_at` cannot be in the future, must be within 24 hours after check-in opens, and a check-out must be after check-in.
- Repeated scans in either session are ignored; the first scan counts.
- A check-in while on leave sets `status` to `present` or `late`; the conflict is derived from `leave`.
- A check-out with no check-in saves `check_out_at`, keeps existing `status` as `absent` or `on_leave`, and is flagged as incomplete. With no existing record, it creates `on_leave` if leave covers `session.date`, else `present` only if the check-in session was missed (never opened and past its window, or does not exist), else `absent`, flagged `incomplete`.
- A record is incomplete **only** when exactly one of `check_in_at` and `check_out_at` is set (derived, not a new status).
- Leave changes only switch `absent` and `on_leave` in the same transaction, with an audit entry (using the leave's `reason`, or on delete the supplied reason / `'leave deleted'`); `present` or `late` stays and is flagged as a conflict. Deleting or shortening leave reverts `on_leave` back to `absent`—or `present` if `check_out_at` is set and that day's check-in session was missed (never opened and past its window) or missing—keeping `check_out_at` intact (audited). After the check-in session is `approved` or `finalized_unreviewed`, only `hr` can add or remove leave for that day (`mgr` gets `409`; reason-only edits are allowed). Past leave may be recorded, edited, or deleted with an audit entry and reason (`reason` required when deleting leave starting before `today`). Creating, editing, or deleting leave for a deactivated employee returns `409`; deactivation leaves existing leave rows untouched.
- A session's `opening_time` and `close_time` are calculated from `shift.check_in_opens_before`, `shift.check_out_opens_after` and `shift.session_duration` when an hourly job creates missing upcoming sessions for today and the next 2 days (in `ORG_TIME_ZONE`, stored in UTC) as `scheduled`, skipping windows whose `opening_time` has already passed. Rerunning the job must not create duplicates (enforced by unique `(shift_id, date, type)`). Missing sessions are not auto-created; `POST /sessions/` accepts dates from 7 days ago to 2 days ahead and creates `scheduled` (future), `open` (in window), or missed `pending_review` (`opened_at` and `closed_at` empty, no absence job, when `close_time <= now`).
- A tick job (every minute) moves due sessions to `open` at `opening_time` (setting `opened_at`) and `closed` at `close_time` (setting `closed_at`). Closing a check-in session queues absence processing on commit (and the tick re-queues any check-in session stuck in `closed`), which sets `pending_review_at` in the same transaction; closing a check-out session moves it directly to `pending_review` (setting `pending_review_at`; missing check-outs are flagged via derived `is_incomplete`). Background jobs write `audit` entries with `actor_id = null` and `reason` prefixed with `worker:`.
- Manual open/close keeps planned `opening_time` and `close_time` unchanged and stores actual times in `opened_at` and `closed_at`. Manual open is allowed only from 60 minutes before planned `opening_time` (earlier returns `409`).
- The 48-hour finalization timer starts at `session.pending_review_at`. If unreviewed after 48 hours, an hourly job sets `status` to `finalized_unreviewed`.
- Scans are accepted only while a session is `open`.
- A `mgr` can add manual entries until a session is `approved` or `finalized_unreviewed`. After that, only `hr` can.
- The shift manager or `hr` can create missing sessions, edit `opening_time` and `close_time` of a `scheduled` session, edit only `close_time` of an `open` session (no new times in the past; use close to close now), and open or close sessions manually. Only the session's manager can approve it (`approved_by` and `approved_at` are set on approval). Changing shift settings affects only sessions not yet created. Every change to shift settings or session times is audited.
- Shift reassignment starts the next day at the earliest. Ending an overlapping current assignment (`start_date - 1 day`) and creating the new one run in the same transaction (both audited). `PATCH /shift-assignments/{id}/` edits `end_date` only (`end_date` must be empty or `>= today` in `ORG_TIME_ZONE`, returning `400` otherwise); past assignments are locked (`409`).
- The expected employees are those assigned to the shift on `session.date`.
- For night shifts, `date` is always the day the shift starts (for both `in`/`out` sessions and `record.date`), even if check-in opens the day before or check-out falls on a non-working day. Opening and close times are full UTC timestamps.
- `biometrics.encrypted_data` is an encrypted embedding, not a hash or photo. It is deleted when the employee leaves. Withdrawing consent deletes `biometrics` and clears `employee.consent_date`, audited.
- Each session's manager is the substitute whose range includes `session.date`, otherwise `shift.manager_id`. The regular manager cannot see sessions covered by a substitute (`404`). A substitute has the same permissions and self-attendance limits for those sessions only. Substitutions require `start_date >= today` and `end_date >= start_date`; before starting (`start_date > today`), `start_date`, `end_date`, and `substitute_id` may be edited or the substitution canceled (`DELETE`); once started, `DELETE` returns `409` and only `end_date` (`>= today`) may be edited; past substitutions (`end_date < today`) are locked (`409`).
- A permanent change replaces `shift.manager_id` and is audited.
