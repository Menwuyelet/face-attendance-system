# Attendance tracking system: API design

Version 1.0 · 30 December 2026

Related documents: [PRD](prd.md) · [Data model](data-model.md) · [Architecture](architecture.md) · [Decisions](decisions.md) · [Schema (DBML)](schema.dbml)

## 1. Conventions

- Base path: `/api/v1` (all endpoints use trailing slashes, matching Django convention)
- Request and response bodies are JSON unless stated otherwise. Image uploads use `multipart/form-data`.
- Users authenticate with `Authorization: Bearer <access token>`.
- Devices authenticate with `Authorization: Device <key>`.
- Paginated list endpoints (`/users/`, `/departments/`, `/employees/`, `/shifts/`, `/employees/{id}/shift-assignments/`, `/shifts/{id}/substitutions/`, `/leaves/`, `/sessions/`, `/records/`, `/devices/`) use page-number pagination (`?page=1&page_size=50`; default `50`, max `100`) and return `{ count, next, previous, results }`.

## 2. Roles and access

| Role | Name in this document | Scope |
|---|---|---|
| `system_admin` | admin | System administration only, no business operations |
| `hr` | hr | Business operations across all departments |
| `shift_manager` | mgr | Sessions they manage |
| Capture device | device | Submitting scans for its department |

- A mgr sees and changes only data belonging to sessions they manage, as regular manager or substitute: sessions, records, events, shifts, employees, leave and reports. Employee and leave access covers people assigned to those sessions.
- A substitute's access is limited to sessions within the substitution dates. The regular manager cannot see those sessions (`404`).
- Lists are filtered to the caller's scope. Requests for anything outside it return 404.
- A mgr cannot manually create or change their own attendance or leave.
- A mgr can add manual entries until a session is `approved` or `finalized_unreviewed`. After that, only hr can.
- Only the session's manager can approve it. When the manager is unavailable, hr assigns a substitute or corrects records.
- Users are archived, never deleted. An archived user cannot sign in, and their email stays reserved. An admin can unarchive a user. An admin cannot archive their own account (`403`).
- A user who must change their password gets `403` on other endpoints (including `/me/`) until they have; `/auth/change-password/` and `/auth/logout/` remain allowed. One-time passwords do not expire in version 1.

## 3. Errors

| Status | Meaning |
|---|---|
| 400 | Invalid input |
| 401 | Not authenticated |
| 403 | Action not allowed |
| 404 | Not found, or outside the caller's scope |
| 409 | Conflicts with the current state |
| 413 | Upload too large |
| 422 | Image cannot be used |
| 429 | Too many requests |

## 4. Endpoints

### 4.1 Authentication and users

| Method and path | Who | Purpose |
|---|---|---|
| POST `/auth/login/` | public | Email and password; returns `access`, `refresh`, and `user` (`id`, `email`, `role`, `must_change_password`, plus `employee_id` when linked). Rate limited via Redis (`LOGIN_RATE_LIMIT`, `NUM_PROXIES`) |
| POST `/auth/refresh/` | refresh token | Rotates refresh token (old one blacklisted) and returns new `access` and `refresh` tokens. Lifetimes set via env (`JWT_ACCESS_TOKEN_LIFETIME_MINUTES`, `JWT_REFRESH_TOKEN_LIFETIME_DAYS`) |
| POST `/auth/logout/` | any user | Revoke the refresh token (`200` on success, `403` if token belongs to another user, `400` if invalid or already blacklisted) |
| POST `/auth/change-password/` | any user | Required at first login. Clears `must_change_password`, revokes all previous access/refresh tokens (`CHECK_REVOKE_TOKEN` + blacklist), and returns a new token pair |
| GET `/me/` | any user | Own profile (`id`, `email`, `role`, `must_change_password`, and `employee` with department when linked) |
| GET, POST `/users/` | admin | List (paginated; `id`, `email`, `role`, `employee_id`, `archived_at`, `must_change_password`), or create (`email`, `role`, optional active `employee_id`) returning `one_time_password` once (audited, never stored) |
| POST `/users/{id}/archive/` | admin | Archive the account and revoke its tokens. No delete (email stays reserved; self-archive returns `403`, already archived, managing a shift, or holding a current/future substitution returns `409`; audited) |
| POST `/users/{id}/unarchive/` | admin | Restore an archived user account (active user or user with a deactivated employee returns `409`; audited) |
| POST `/users/{id}/reset-password/` | admin | Issue a new `one_time_password` once, set `must_change_password`, and revoke all tokens (does not expire in version 1; archived user returns `409`; audited) |

### 4.2 Departments and employees

| Method and path | Who | Purpose |
|---|---|---|
| GET `/departments/` | admin, hr, mgr | List (paginated) |
| POST `/departments/`, PATCH `/departments/{id}/` | hr | Create or rename (case-insensitive unique name; audited) |
| GET `/employees/` | admin, hr, mgr | List (paginated), with `department` (UUID), `shift` (UUID; `404` if outside `mgr` scope), `active` (`true`/`false`, derived from `deactivated_at` being null), and `enrolled` (`true`/`false`, derived from `biometrics` existence) filters. `mgr` sees employees with current or future assignments on their managed shifts. `admin` and `mgr` see `id`, `name`, `last_name`, `department_id`, and `department_name` only |
| POST `/employees/` | hr | Create (`name`, `last_name`, `department_id`; audited) |
| GET, PATCH `/employees/{id}/` | hr | View or edit (`name`, `last_name`, `department_id`; changing department with current/future assignments returns `409`; audited) |
| POST `/employees/{id}/deactivate/` | hr | Set `deactivated_at`, delete biometrics if enrolled, end current shift assignment today, delete future assignments, and archive any active linked user account with token revocation in the same transaction (each change audited; already deactivated, linked user managing a shift, or linked user holding a current/future substitution returns `409`) |
| PUT `/employees/{id}/biometrics/` | admin | Multipart `image` (JPEG or PNG, decoded and checked, max 5 MB, max `4096×4096` px / `16,000,000` pixels; too large returns `413`, invalid/unreadable/oversized dimensions returns `400`) and `consent=true` (`400` otherwise). Enroll or replace encrypted embedding (`422` `no_face` / `multiple_faces`; deactivated employee returns `409`). Keeps existing `consent_date` if already set, else sets today in `ORG_TIME_ZONE`. Returns `200` with `employee_id`, `enrolled`, and `consent_date` (audited, never stores photo or returns/logs embedding) |
| DELETE `/employees/{id}/biometrics/` | admin | Withdraw consent, delete face data, and clear `consent_date` (audited, returns `204`; deactivated employee or active employee with neither biometrics nor `consent_date` returns `404`; never deletes the user or employee) |
| GET, POST `/employees/{id}/shift-assignments/` | hr | History (paginated), or assign/reassign from a date (same department only; starts tomorrow at the earliest; ends overlapping current assignment at `start_date - 1`; overlapping future assignment returns `409`; deactivated employee returns `409`; audited) |
| PATCH `/shift-assignments/{id}/` | hr | Edit `end_date` only (empty or `>= today` in `ORG_TIME_ZONE`, else `400`; `end_date >= start_date`; past assignments locked `409`; overlap returns `409`; audited) |

### 4.3 Shifts and substitutions

| Method and path | Who | Purpose |
|---|---|---|
| GET `/shifts/` | hr, mgr | List (paginated; `mgr` sees only shifts managed today, directly or via substitution) |
| POST `/shifts/`, PATCH `/shifts/{id}/` | hr | Create or edit, including manager (`active` `shift_manager` only; changing `manager_id` to a user holding a current or future substitution on that same shift returns `409`; ISO `working_days` 1–7, no empty/duplicates; `start_time != end_time`; unique name per department CI; changing department with current/future assignments returns `409`; enforces `grace_period` and `in`/`out` non-overlap; audited) |
| PATCH `/shifts/{id}/session-settings/` | hr, mgr | Opening offsets, duration, and `grace_period` (`grace_period < session_duration - check_in_opens_before`; rejects settings that would overlap `in` and `out` sessions; `mgr` gets `404` outside managed shifts; audited) |
| GET, POST `/shifts/{id}/substitutions/` | hr | List (paginated) or create temporary manager cover (active `shift_manager` only, not the shift's regular manager; `start_date >= today`, `end_date` required and `>= start_date`; same substitute may cover multiple shifts; overlapping range on the same shift returns `409`; audited) |
| PATCH, DELETE `/substitutions/{id}/` | hr | Edit or cancel (`DELETE` only when `start_date > today`, else `409`; audited). Before starting (`start_date > today`), `start_date` (`>= today`), `end_date` (`>= start_date`), and `substitute_id` may change. While ongoing (`start_date <= today <= end_date`), only `end_date` (`>= today` and `>= start_date`) may change. Past substitutions (`end_date < today`) are locked (`409`). Overlap returns `409` |

### 4.4 Devices and scans

| Method and path | Who | Purpose |
|---|---|---|
| GET, POST `/devices/` | admin | List (paginated; filters: `department`, `active`), or register (`name`, `department_id` UUID string; case-insensitive unique name per department, duplicate returns `409`). Returns `id`, `name`, `department_id`, `department_name`, `active`, `revoked_at`, plus plaintext `key` on `POST` only (stored as SHA-256 hash, never logged or audited) |
| POST `/devices/{id}/revoke/` | admin | Revoke the key (`active=false`, `revoked_at` set; already revoked returns `409`; audited without key or hash) |
| POST `/scans/` | device | Submit a face capture |

### 4.5 Sessions and records

| Method and path | Who | Purpose |
|---|---|---|
| GET `/sessions/` | hr, mgr | List (paginated); filter by `shift` (`404` if outside `mgr` scope for date), `date`, `type`, `status` |
| POST `/sessions/` | hr, mgr | Create one the job missed (no auto-create). Body: `shift_id` (UUID string), `date` (between 7 days ago and 2 days ahead in `ORG_TIME_ZONE`), `type`, optional `opening_time`, `close_time` (defaults computed from shift settings). Non-working day allowed with `warnings` notice. Sets `scheduled` (future), `open` (in window), or missed `pending_review` (`opened_at` and `closed_at` empty, no absence job, when `close_time <= now`). Duplicate or overlap returns `409` |
| GET `/sessions/{id}/` | hr, mgr | Details (`is_missed`) with records (`is_incomplete`, `on_leave_conflict`, `is_manager`) and events |
| PATCH `/sessions/{id}/` | mgr, hr | Edit times of a `scheduled` session, or `close_time` of an `open` one (`close_time > opening_time`; no new times in the past—use `/close/` to close now; overlap with another session returns `409`; other statuses return `409`; audited) |
| POST `/sessions/{id}/open/`, `/close/` | mgr, hr | Act before the schedule does (keeps planned `opening_time`/`close_time`; stores actual times in `opened_at`/`closed_at`; `/open/` allowed only from 60 minutes before `opening_time` and rejects if not `scheduled`, earlier, or `close_time <= now` with `409`; `/close/` rejects if not `open` with `409`; audited) |
| POST `/sessions/{id}/approve/` | mgr | Approve the whole session (`hr` gets `403`, out-of-scope `mgr` gets `404`, non-`pending_review` gets `409`; audited) |
| POST `/sessions/{id}/manual-entries/` | mgr, hr | `employee_id` (UUID string), `occurred_at`, `reason`. Allowed in `open`/`closed`/`pending_review` for `mgr` (`approved`/`finalized_unreviewed`/`scheduled` return `409`), and in all except `scheduled` for `hr`. Employee must be assigned to the shift on `session.date` (`400`) and not deactivated on/before `session.date` (`409`). Repeat entry for same type returns `409`. `occurred_at` cannot be in the future, must be within 24 hours after check-in opens, and check-out must be after check-in. Manual check-in updates `absent` or `on_leave` to `present` or `late` using `occurred_at`. Check-out with no check-in keeps existing `absent`/`on_leave`; with no existing record, creates `on_leave` if leave covers `session.date`, else `present` only if the check-in session was missed (never opened and past its window, or does not exist), else `absent` (flagged `incomplete`). A `mgr` cannot enter their own (`403`); audited |
| GET `/records/` | hr, mgr | List (paginated); filter by `date`, `employee`, `shift` (`404` if outside `mgr` scope), `incomplete`, `is_manager` |
| PATCH `/records/{id}/` | hr | Correct `status`, `check_in_at`, and/or `check_out_at` (`check_out_at > check_in_at` when both set), `reason` required; does not create an `AttendanceEvent` or auto-recalculate `status`; audited |

### 4.6 Leave, reports and audit

| Method and path | Who | Purpose |
|---|---|---|
| GET, POST `/leaves/` | hr, mgr | List (paginated; filters: `employee`, `shift` (`404` if outside `mgr` scope), `start_date`/`end_date` overlap; returns `id`, `employee_id`, `employee_name`, `start_date`, `end_date`, `reason`) or record (`employee_id` UUID string, required inclusive `start_date`/`end_date`, non-blank `reason`; past dates allowed with audit and reason; deactivated employee returns `409`; overlap returns `409`; audited). `mgr` scope covers employees with current or future assignments on shifts managed today (including substitutions); `mgr` cannot view (`GET` excludes), create, edit, or delete their own leave (`403`), and gets `409` if added/removed dates touch an `approved` or `finalized_unreviewed` check-in session. Switches only `absent` → `on_leave` in the same transaction (audited with the leave's `reason`) |
| PATCH, DELETE `/leaves/{id}/` | hr, mgr | Edit `start_date`, `end_date`, or `reason` (`employee_id` immutable; non-blank `reason`) or cancel (`reason` required via body or query param when deleting leave covering past dates `start_date < today`), same `mgr` scope (`404`), self-leave (`403`), and deactivated employee (`409`) rules. Post-approval/finalization `mgr` cutoff (`409`) applies only to added/removed dates (reason-only edits are allowed). Overlap on PATCH returns `409`; audited. Removed dates revert `on_leave` → `absent`—or `present` when `check_out_at` is set and the check-in session was missed/missing—keeping `check_out_at` and never changing `present`/`late` (record audit uses leave's `reason`, or supplied delete reason / `'leave deleted'`) |
| GET `/reports/attendance.csv` | hr, mgr | Stream CSV for required inclusive `start_date`/`end_date` (max 366 days) and optional `department` UUID (`mgr` sees own managed sessions on `record.date` only, including substitutions; timestamps in `ORG_TIME_ZONE`; formula-injection escaped). Columns: `date`, `department`, `shift`, `employee_name`, `employee_last_name`, `status`, `check_in_at`, `check_out_at`, `is_incomplete`, `on_leave_conflict`, `is_manager` |
| GET `/audit/` | hr, admin | Paginated list; filter by `entity_type`, `entity_id` (UUID), `actor` (UUID or `worker`), `date` (UTC ISO date). `admin` sees only `user`, `device`, and `biometrics` entries (empty `200` for other types) |

## 5. Key operations

### 5.1 Submit a scan

`POST /scans/` · device

Request: multipart, field `image`.

Success, 200:

```json
{
  "result": "recorded",
  "employee_name": "Abebe Kebede",
  "type": "in",
  "time": "2026-12-28T07:52:00+03:00",
  "flags": []
}
```

`result` is `recorded` or `already_recorded` (a repeat scan returns the first recorded `time` without appending another event). `time` is formatted in `ORG_TIME_ZONE`. The first scan in a session counts.

| Status | When |
|---|---|
| 400 | Missing, invalid, oversized-dimension, or unreadable image |
| 401 | Unknown or revoked device key |
| 409 | `no_open_session`, or `multiple_open_sessions` (notify the user to ask their shift manager to record it manually) |
| 413 | Image too large (> 5 MB) |
| 422 | `no_face`, `multiple_faces`, or `not_recognized` (including zero eligible enrolled employees, below threshold, or insufficient gap to second-best match) |
| 429 | Too many requests (per-device limit via `SCAN_RATE_LIMIT`) |
| 503 | Biometric encryption service is not configured |

Matching covers active, enrolled employees assigned to all open sessions of the device's department. The matched employee's shift selects the session. Possible `flags` are `on_leave` (a check-in while on leave sets `present` or `late` and derives the conflict from `leave`; a check-out with no check-in leaves `on_leave` unchanged) and `incomplete` (a check-out with no check-in keeps `status` as `absent` or `on_leave`—or creates the record as `present`, flagged `incomplete`, not `absent`, when the check-in session was missed with `opened_at` empty; a record is incomplete only when exactly one of `check_in_at` and `check_out_at` is set).

### 5.2 Approve a session

`POST /sessions/{id}/approve/` · mgr

Success, 200: the session with status `approved`.

| Status | When |
|---|---|
| 403 | Caller can view the session (e.g. `hr`) but is not its manager on that date |
| 404 | Session is outside the caller's scope (including a regular manager viewing a substituted session) |
| 409 | Status is not `pending_review` |

The session row is locked during the change. If two requests, or a request and the 48-hour job, arrive together, only the first succeeds.
