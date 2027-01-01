# Attendance tracking system: architecture

Version 1.0 · 30 December 2026

Related documents: [PRD](prd.md) · [Data model](data-model.md) · [API](api.md) · [Decisions](decisions.md) · [Schema (DBML)](schema.dbml)

## 1. Overview

The system records attendance for a shift-based organization. A tablet captures faces, a web app serves administrators, HR and shift managers, and a Django API applies the attendance rules. Face recognition is one collection method. Others can be added without changing those rules.

## 2. Goals and constraints

- 95% of check-ins finish in under 2 seconds.
- Sustain 2 to 5 check-ins per second, with up to 200 within 15 minutes.
- False matches are very rare. Unsure results are rejected.
- Photos are not stored. Face embeddings are encrypted.
- One developer, 19 days.

## 3. Components

```mermaid
flowchart LR
    T["Tablet capture page (React)"]
    W["Web app (React)"]
    subgraph API["Django API"]
        V["Views and services"]
        R["Recognition library"]
        V <--> R
    end
    DB[(PostgreSQL)]
    Q[(Redis)]
    B["Celery Beat"]
    C["Celery worker"]

    T <-->|HTTPS, device key| V
    W <-->|HTTPS, user login| V
    V <--> DB
    V -->|queue jobs| Q
    B -->|scheduled jobs| Q
    Q --> C
    C <--> DB
```

| Component | Responsibility |
|---|---|
| Tablet capture page | Detect a face, send one photo, show the result |
| Web app | Administration, HR, sessions, leave, review and reports |
| Django API | Authentication, permissions, attendance rules, matching |
| Recognition library | Embedding extraction and comparison. A pinned dependency, not a service |
| PostgreSQL | System of record |
| Redis | Job queue and rate limiting |
| Celery Beat | Trigger scheduled jobs |
| Celery worker | Run background jobs |

## 4. Scan flow

```mermaid
sequenceDiagram
    participant T as Tablet
    participant A as Django API
    participant R as Recognition library
    participant D as PostgreSQL

    T->>A: Photo and device key
    A->>D: Verify device, find open sessions (in or out) for its department
    A->>R: Extract embedding
    A->>D: Load embeddings of employees assigned to those shifts
    A->>R: Compare
    alt Score and gap pass
        A->>D: Save event for session (type matches session.type) and create/update record for (employee_id, shift_id, date) (one transaction)
        A-->>T: Name, scan type, result and time
    else No face, poor photo or unsure match
        A-->>T: Not recognized, try again
    end
```

The photo is discarded after the request. Scans are accepted only while a session is `open`, and the type of the open session (`in` or `out`) classifies the scan. In either session, the first scan counts and repeats are ignored. Lateness is always measured from `shift.start_time`; arriving exactly at `start_time + grace_period` is `present`. A check-in while on leave sets `status` to `present` or `late`, with the conflict derived from `leave`. A check-out with no check-in saves `check_out_at`, keeps existing `status` as `absent` or `on_leave`, and is flagged as incomplete. With no existing record, it creates `on_leave` if leave covers `session.date`, else `present` only if the check-in session was missed (never opened and past its window, or does not exist), else `absent`, flagged `incomplete`. A record is incomplete **only** when exactly one of `check_in_at` and `check_out_at` is set (derived, not a new status). All timestamps are stored in UTC; shift dates are computed in one organization time zone. A unique constraint on `record (employee_id, shift_id, date)` keeps one record per employee per shift per day.

## 5. Session lifecycle

Each shift has two sessions per day (`in` and `out`). Both always use the date the shift starts (even for night shifts where check-in opens the day before or check-out falls on a non-working day) and follow this lifecycle separately. A shift's `in` and `out` sessions must not overlap.

```mermaid
stateDiagram-v2
    [*] --> scheduled
    scheduled --> open: schedule job at opening_time or manual open
    open --> closed: schedule job at close_time or manual close
    scheduled --> pending_review: missed session (opened_at empty, no auto-absences)
    closed --> pending_review: post-close processing completes
    pending_review --> approved: manager approves
    pending_review --> finalized_unreviewed: 48 hours after pending_review_at
    approved --> [*]
    finalized_unreviewed --> [*]
```

Each session is reviewed separately as a whole by its manager (`hr` cannot approve; the regular manager cannot see substituted sessions). Manual open/close keeps planned `opening_time` and `close_time` unchanged and stores actual times in `opened_at` and `closed_at` (manual open is allowed only from 60 minutes before planned `opening_time`). Approval sets `approved_by` and `approved_at`, closing sets `closed_at`, and entering `pending_review` sets `pending_review_at`. GM/HR can still correct records afterwards, with a reason and an audit entry.

## 6. Background jobs

| Job | Trigger |
|---|---|
| Create missing upcoming check-in and check-out sessions for today and the next 2 days as `scheduled` (in `ORG_TIME_ZONE`, stored in UTC; skips windows whose `opening_time` has passed; idempotent) | Hourly schedule |
| Tick sessions: move due sessions to `open`/`closed`, send never-opened past-due sessions to `pending_review` with no absences, send closing check-out sessions to `pending_review`, and re-queue check-in sessions stuck in `closed` | Every minute |
| Mark absent and on leave | Queued on commit when a check-in session closes (never overwrites existing records; skipped for employees deactivated on or before `session.date`; sets `pending_review_at` in the same transaction) |
| Finalize unreviewed sessions | Hourly, 48 hours after `pending_review_at` (per session) |

Biometric data is deleted immediately by the API when an employee is deactivated (`deactivated_at` set, active assignment ended that day, existing records kept, no new absences from that date), and consent withdrawal deletes biometrics and clears `consent_date` (audited). Refresh-token revocation uses Simple JWT `token_blacklist` in PostgreSQL; one-time passwords do not expire in version 1, and admins can unarchive users (the email stays reserved while archived). Leave changes only switch `absent` and `on_leave` in the same transaction (audited; deleting/shortening reverts `on_leave` with `check_out_at` to `present` when the check-in session was missed/missing, else `absent`), leaving `present`/`late` flagged as a conflict; after the check-in session is `approved` or `finalized_unreviewed`, only `hr` can add or remove leave for that day (`mgr` gets `409`; reason-only edits remain allowed). Both the absence job and leave sync lock `employee` rows in ascending `id` order before reading leave or writing records (global lock order: `employee` → `user` → `shift` → `session` → `record`). A manual check-in after absence marking updates the record from `absent` to `present` or `late` using `occurred_at` (audited; manual entry timestamps cannot be in the future, must be within 24 hours after check-in opens, and check-out must be after check-in). Employees can only join shifts in their own department.

## 7. Failure handling

| Failure | Handling |
|---|---|
| Session-creation job runs more than once | Unique constraint on `session (shift_id, date, type)` prevents duplicates |
| Missing session | No auto-create; `POST /sessions/` accepts dates from 7 days ago to 2 days ahead and creates `scheduled`, `open`, or missed `pending_review` (`opened_at`/`closed_at` empty, no absence job) |
| Worker outage prevents session from opening | Session moves to `pending_review` with no automatic absences and is shown as missed (`opened_at` is empty) |
| Worker stops during absence marking | The task is acknowledged only after it finishes, so it runs again. Inserts and the status change share one transaction, and existing records are never overwritten |
| Two scans arrive together | The unique constraint on `record (employee_id, shift_id, date)` keeps one record |
| Approval and 48-hour job collide | Only a `pending_review` session can change status, checked while its row is locked |
| Camera or tablet unavailable | Manual entry with the real time and a reason, attached to that day's session of the same type |

## 8. Security and biometric data

- All traffic uses HTTPS.
- Users act within their role. A manager cannot manually enter or edit their own attendance or leave.
- Each device has a revocable key, stored as a hash, and limited to its department.
- Embeddings are encrypted, with keys held in the environment. Consent is recorded.

## 9. Capacity assumptions

Not yet load tested. Extraction took about 333 ms on one CPU core, planned as 0.4 s. At 5 check-ins per second that is 2 cores fully busy, so plan for 3 to 4 model processes on at least as many cores. Memory per process is still to be measured.

## 10. Risks and limitations

- There is no liveness detection, so a photo could fool face check-in.
- One reference photo per employee may cause false rejections.
- InsightFace's pretrained models are limited to non-commercial research.
- The recognition library selects the largest detected face (by bounding-box area) in commit `6ebdb9f`.
- `poor_quality` face image-quality rejection is omitted in version 1 because the pinned recognition library does not expose quality scoring.
- A browser-stored device key can be copied by someone with access to the tablet.
