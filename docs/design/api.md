# Attendance tracking system: API design

Version 1.0 · 27 December 2026

Related documents: [PRD](prd.md) · [Data model](data-model.md) · [Architecture](architecture.md) · [Decisions](decisions.md)

## 1. Conventions

- Base path: `/api/v1`
- Request and response bodies are JSON unless stated otherwise. Image uploads use `multipart/form-data`.
- Users authenticate with `Authorization: Bearer <access token>`.
- Devices authenticate with `Authorization: Device <key>`.

## 2. Roles and access

| Role | Name in this document | Scope |
|---|---|---|
| `system_admin` | admin | System administration only, no business operations |
| `hr` | hr | Business operations across all departments |
| `shift_manager` | mgr | Sessions they manage |
| Capture device | device | Submitting scans for its department |

- A mgr sees and changes only data belonging to sessions they manage, as regular manager or substitute: sessions, records, events, shifts, employees, leave and reports. Employee and leave access covers people assigned to those sessions.
- A substitute's access is limited to sessions within the substitution dates.
- Lists are filtered to the caller's scope. Requests for anything outside it return 404.
- A mgr cannot manually create or change their own attendance or leave.
- A mgr can add manual entries until a session is `approved` or `finalized_unreviewed`. After that, only hr can.
- Only the session's manager can approve it. When the manager is unavailable, hr assigns a substitute or corrects records.
- Users are archived, never deleted. An archived user cannot sign in.
- A user who must change their password can do nothing else until they have.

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
| POST `/auth/login` | public | Email and password, returns access and refresh tokens. Rate limited |
| POST `/auth/refresh` | refresh token | New access token |
| POST `/auth/logout` | any user | Revoke the refresh token |
| POST `/auth/change-password` | any user | Required at first login |
| GET `/me` | any user | Own profile and role |
| GET, POST `/users` | admin | List, or create with a one-time password |
| POST `/users/{id}/archive` | admin | Archive the account and revoke its tokens. No delete |
| POST `/users/{id}/reset-password` | admin | Issue a new one-time password |

### 4.2 Departments and employees

| Method and path | Who | Purpose |
|---|---|---|
| GET `/departments` | admin, hr, mgr | List |
| POST `/departments`, PATCH `/departments/{id}` | hr | Create or rename |
| GET `/employees` | admin, hr, mgr | List, with `department`, `shift`, `enrolled`, `active` filters. Admin sees names and departments only |
| POST `/employees` | hr | Create |
| GET, PATCH `/employees/{id}` | hr | View or edit |
| POST `/employees/{id}/deactivate` | hr | Mark as left and delete biometrics immediately |
| PUT `/employees/{id}/biometrics` | admin | Multipart image and consent. Enroll or replace |
| DELETE `/employees/{id}/biometrics` | admin | Withdraw consent and delete |
| GET, POST `/employees/{id}/shift-assignments` | hr | History, or assign from a date |
| PATCH `/shift-assignments/{id}` | hr | End or correct an assignment |

### 4.3 Shifts and substitutions

| Method and path | Who | Purpose |
|---|---|---|
| GET `/shifts` | hr, mgr | List |
| POST `/shifts`, PATCH `/shifts/{id}` | hr | Create or edit, including the manager |
| PATCH `/shifts/{id}/session-settings` | hr, mgr | Opening offsets and duration |
| GET, POST `/shifts/{id}/substitutions` | hr | Temporary manager cover |
| PATCH, DELETE `/substitutions/{id}` | hr | Change, or cancel one not yet started |

### 4.4 Devices and scans

| Method and path | Who | Purpose |
|---|---|---|
| GET, POST `/devices` | admin | List, or register. The key is returned once |
| POST `/devices/{id}/revoke` | admin | Revoke the key |
| POST `/scans` | device | Submit a face capture |

### 4.5 Sessions and records

| Method and path | Who | Purpose |
|---|---|---|
| GET `/sessions` | hr, mgr | Filter by shift, date, type, status |
| POST `/sessions` | hr, mgr | Create one the job missed |
| GET `/sessions/{id}` | hr, mgr | Details with records and events |
| PATCH `/sessions/{id}` | mgr, hr | Edit times of a `scheduled` session, or `close_time` of an `open` one |
| POST `/sessions/{id}/open`, `/close` | mgr, hr | Act before the schedule does |
| POST `/sessions/{id}/approve` | mgr | Approve the whole session |
| POST `/sessions/{id}/manual-entries` | mgr, hr | `employee_id`, `occurred_at`, `reason`. A mgr cannot enter their own, or enter any after the session is `approved` or `finalized_unreviewed` (409). hr can |
| GET `/records` | hr, mgr | Filter by date, employee, shift, `incomplete` |
| PATCH `/records/{id}` | hr | Correct status or times, `reason` required |

### 4.6 Leave, reports and audit

| Method and path | Who | Purpose |
|---|---|---|
| GET, POST `/leaves` | hr, mgr | List or record. A mgr cannot record their own. Overlap returns 409 |
| PATCH, DELETE `/leaves/{id}` | hr, mgr | Change or cancel, same self restriction |
| GET `/reports/attendance.csv` | hr, mgr | By date range and department |
| GET `/audit` | hr, admin | Filter by entity, actor, date. admin sees only user and device entries |

## 5. Key operations

### 5.1 Submit a scan

`POST /scans` · device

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

`result` is `recorded` or `already_recorded`. The first scan in a session counts.

| Status | When |
|---|---|
| 400 | Missing or unreadable image |
| 401 | Unknown or revoked device key |
| 409 | `no_open_session` |
| 413 | Image too large |
| 422 | `no_face`, `multiple_faces`, `poor_quality` or `not_recognized` |
| 429 | Too many requests |

Matching covers employees in all open sessions of the device's department. The matched employee's shift selects the session. A scan by an employee on leave is recorded and flagged `on_leave`.

### 5.2 Approve a session

`POST /sessions/{id}/approve` · mgr

Success, 200: the session with status `approved`.

| Status | When |
|---|---|
| 403 | Caller can view the session but is not its manager on that date |
| 404 | Session is outside the caller's scope |
| 409 | Status is not `pending_review` |

The session row is locked during the change. If two requests, or a request and the 48-hour job, arrive together, only the first succeeds.
