# Attendance tracking system: architecture

Version 1.0 · 26 December 2026

Related documents: [PRD](prd.md) · [Data model](data-model.md) · [Decisions](decisions.md)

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
| Redis | Job queue |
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

The photo is discarded after the request. Scans are accepted only while a session is `open`, and the type of the open session (`in` or `out`) classifies the scan. In either session, the first scan counts and repeats are ignored. A check-out with no check-in saves `check_out_at`, keeps `status` as `absent`, and is flagged as incomplete (derived, not a new status). A unique constraint on `record (employee_id, shift_id, date)` keeps one record per employee per shift per day.

## 5. Session lifecycle

Each shift has two sessions per day (`in` and `out`). Both use the date the shift starts (including night shifts) and follow this lifecycle separately:

```mermaid
stateDiagram-v2
    [*] --> scheduled
    scheduled --> open: schedule job at opening_time
    open --> closed: schedule job at close_time or manager
    closed --> pending_review: post-close processing completes
    pending_review --> approved: manager approves
    pending_review --> finalized_unreviewed: 48 hours pass
    approved --> [*]
    finalized_unreviewed --> [*]
```

Each session is reviewed separately as a whole. GM/HR can still correct records afterwards, with a reason and an audit entry.

## 6. Background jobs

| Job | Trigger |
|---|---|
| Create next day's check-in and check-out sessions as `scheduled` (idempotent; no duplicates on rerun) | Daily schedule |
| Move sessions to `open` and `closed` | `opening_time` / `close_time` (manager may edit times while `scheduled`, or `close_time` while `open`; edits audited) |
| Mark absent and on leave | Check-in session closes |
| Send check-out session for review (incomplete records are derived: missing check-in or check-out) | Check-out session closes |
| Finalize unreviewed sessions | 48 hours without review (per session) |

Biometric data is deleted immediately by the API when an employee leaves.

## 7. Failure handling

| Failure | Handling |
|---|---|
| Session-creation job runs more than once | Unique constraint on `session (shift_id, date, type)` prevents duplicates |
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
- The library currently uses the first detected face. It should use the largest.
- A browser-stored device key can be copied by someone with access to the tablet.
