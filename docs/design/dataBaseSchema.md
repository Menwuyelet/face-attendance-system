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

One occurrence of a shift on a date.

| Field | Description |
|---|---|
| `id` | Primary key |
| `shift_id` | FK shift |
| `date` | Day the shift starts |
| `opening_time` | Full timestamp |
| `close_time` | Full timestamp, nullable until closed |
| `status` | open, closed, pending_review, approved or finalized_unreviewed |

### `record`

An employee's result for a session.

| Field | Description |
|---|---|
| `id` | Primary key |
| `session_id` | FK session |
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

- Unique: `user.email`, `user.employee_id` (when set), `biometrics.employee_id`, `session (shift_id, date)`, `record (session_id, employee_id)`
- An employee has at most one shift assignment on any date.
- Leave ranges for one employee do not overlap.
- Substitutions for one shift do not overlap. The substitute is a user with the `shift_manager` role.
- `end_date` is never before `start_date`.
- Manual events require `created_by` and `reason`, and have no `device_id`. Face events require `device_id`.

## Rules

- Events are never edited or deleted. Records may be corrected, with an audit entry.
- A record is created on the first check-in. When a session closes, a job adds missing records (`absent` or `on_leave`) and never overwrites existing ones.
- The expected employees are those assigned to the shift on `session.date`.
- A night shift's `session.date` is the day it starts. Opening and close times are full timestamps.
- `biometrics.encrypted_data` is an encrypted embedding, not a hash or photo. It is deleted when the employee leaves.

- A session's manager is the substitute whose range includes `session.date`, otherwise `shift.manager_id`. A substitute has the same permissions and self-attendance limits for those sessions only.
- A permanent change replaces `shift.manager_id` and is audited.
