# Attendance tracking system: data model

- Version 1.0 · Locked
- By: Menu Temesgen

## Overview

This document defines the database for the attendance tracking system. Fields are not null unless marked nullable. FK means foreign key.

## Entity relationship diagram

[Open the live diagram on dbdiagram.io](https://dbdiagram.io/d/Booking_service_db-689877ecdd90d17865413d9a)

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
| `active` | False once the employee leaves |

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
| `department_id` | FK department |
| `manager_id` | FK user, the regular manager |
| `start_time` | Scheduled start |
| `end_time` | Scheduled end |
| `working_days` | Days the shift runs |
| `grace_period` | Allowed lateness |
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
| `opening_time` | Full timestamp |
| `close_time` | Full timestamp, planned closing time (required) |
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

## Constraints

- Unique: `user.email`, `user.employee_id` (when set), `biometrics.employee_id`, `session (shift_id, date, type)`, `record (employee_id, shift_id, date)`
- An employee has at most one shift assignment on any date.
- Leave ranges for one employee do not overlap.
- Substitutions for one shift do not overlap. The substitute is a user with the `shift_manager` role.
- `end_date` is never before `start_date`.
- `attendance_event.type` must match the referenced `session.type`.
- A manual entry attaches to that day's session of the same `type`.
- Manual events require `created_by` and `reason`, and have no `device_id`. Face events require `device_id`.

## Rules

- Events are never edited or deleted. Records may be corrected, with an audit entry.
- Users are archived, never deleted.
- A record is created on the first check-in. When the check-in session closes, a job adds missing records (`absent` or `on_leave`) for that shift and date and never overwrites existing ones.
- Repeated scans in either session are ignored; the first scan counts.
- A check-out with no check-in saves `check_out_at`, keeps `status` as `absent`, and is flagged as incomplete (derived, not a new status).
- When the check-out session closes, records missing either a check-in or a check-out are flagged as incomplete (derived, not a new status).
- A session's `opening_time` and `close_time` are calculated from `shift.check_in_opens_before`, `shift.check_out_opens_after` and `shift.session_duration` when a job creates the next day's sessions as `scheduled`. Rerunning the job must not create duplicates (enforced by unique `(shift_id, date, type)`).
- Another job moves sessions to `open` at `opening_time` and `closed` at `close_time`. Absence processing runs when the check-in session closes.
- Scans are accepted only while a session is `open`.
- The shift manager can edit `opening_time` and `close_time` of a `scheduled` session, and only `close_time` of an `open` session. Changing shift settings affects only sessions not yet created. Every change to shift settings or session times is audited.
- The expected employees are those assigned to the shift on `session.date`.
- For night shifts, both the `in` and `out` sessions (and `record.date`) use the day the shift starts. Opening and close times are full timestamps.
- `biometrics.encrypted_data` is an encrypted embedding, not a hash or photo. It is deleted when the employee leaves.

- Each session's manager is the substitute whose range includes `session.date`, otherwise `shift.manager_id`. A substitute has the same permissions and self-attendance limits for those sessions only.
- A permanent change replaces `shift.manager_id` and is audited.
