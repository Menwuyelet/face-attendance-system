# Attendance tracking system: PRD
- Version 1.0 · 30 December 2026
- By: Menu Temesgen

## Overview

This product is a full-stack attendance tracking system for shift-based organizations. It consists of a backend API, a web application for administrators, HR and shift managers, and a tablet capture page. Face recognition is one way of collecting attendance, not the purpose of the system. Card, fingerprint and other methods must be addable without changing the attendance rules.

**Assumed client (invented):** 500 employees, 10 departments, shift-based work, with up to 200 check-ins within 15 minutes of a shift start, counted across all parallel sessions in all departments.

## Problem and goals

Manual attendance is slow to collect, hard to verify and hard to correct with accountability. The system has four goals:

- Record attendance quickly and reliably, with a manual fallback.
- Apply the same rules to every collection method.
- Give managers a clear review step and HR an auditable history.
- Protect biometric data.

## Scope

**In scope:**

- Backend: roles and login, employee registration and face enrollment, shifts, check-in and check-out by face or manual entry, absence processing, session review, leave and CSV report.
- Frontend: a polished web application and a tablet capture page with automatic face detection.
- Delivery: automated tests, deployment and load testing.

**Out of scope:** employee login and leave requests, leave balances, holidays, multiple organizations, notifications, liveness detection, card and fingerprint integrations.

## Roles

| Role | Can do |
| --- | --- |
| System admin | Operate the system, manage user accounts and devices, record consent and enroll faces, view user, device, and biometrics audit entries |
| GM/HR | See all departments and shifts, manage departments, register employees, assign shifts and shift managers, manage sessions, handle manual entries (including managers’ and after approval/finalization) and leave, correct records, view audit entries |
| Shift manager (DM) | Run sessions for assigned shifts, set check-in and check-out times, enter manual attendance and leave for others, review sessions, export reports for own sessions |
| Capture device | Send captured data only. It has its own revocable key tied to a department |
| Employee | A data record with no login in this version |

## Core workflows

**Enrollment.** GM/HR registers the employee and assigns a shift. The system admin then records consent and enrolls the face.

**Check-in and check-out.** Each shift has two sessions per day: a check-in session and a check-out session. An hourly job creates missing upcoming sessions for today and the next 2 days (in `ORG_TIME_ZONE`, stored in UTC) as `scheduled`, skipping windows whose `opening_time` has already passed and calculating opening and planned closing times from the shift's timing settings (`check_in_opens_before` default 15 min, `check_out_opens_after` default 0 min, `session_duration` default 30 min). `grace_period` must be shorter than the time the check-in session stays open after shift start (`grace_period < session_duration - check_in_opens_before`), validated when settings are saved; arriving exactly at `start_time + grace_period` is `present`, always measured from `shift.start_time`. Settings or edits that would cause a shift's `in` and `out` sessions to overlap are rejected. The shift manager or GM/HR can configure those settings (affecting only sessions not yet created), create a missing session (no auto-create; status is set to `scheduled`, `open`, or `closed` based on current time), edit the times of a `scheduled` session, edit the closing time of an `open` session (`close_time` must be after `opening_time`; no new times in the past—use close to close now), or open/close sessions manually (planned `opening_time`/`close_time` stay unchanged; actual times are stored in `opened_at` and `closed_at`), with every change audited. Rerunning the job must not create duplicates. Another job moves sessions to `open` at `opening_time` and `closed` at `close_time`, without depending on the manager being present. Timestamps are stored in UTC; shift dates are computed in one organization time zone. Employees can only join shifts in their own department, and shift reassignment starts the next day at the earliest. Scans are accepted only while a session is `open`, and the open session's type classifies the scan. Manual entry timestamps cannot be in the future, must be within 24 hours after check-in opens, and check-out must be after check-in. Every method produces the same attendance event: employee, time, method and device, attached to the session of the same type.

**Face capture.** A web page on the department’s tablet shows a live camera preview and detects faces in the browser. When one face is close enough and steady, it sends a single photo over HTTPS without a button press. It waits for that face to leave before capturing again, and shows the result on screen. With several faces in view, it asks for one person at a time. The server does all recognition and discards the photo afterwards.

**Absence and incomplete check-outs.** When the check-in session closes, a background job marks anyone without a check-in as absent or on leave, then sends the session for review (never overwriting existing records). If a session never opened (e.g. due to a worker outage), it goes straight to review with no automatic absences and is shown as missed (`opened_at` is empty). When the check-in session was missed, a check-out creates the record as `present`, flagged `incomplete`, not `absent`. When an employee leaves (is deactivated), their active assignment ends that day, existing records are kept, and no new absences are added from that date. A manual check-in added after absence marking updates the record: it sets `check_in_at` and changes `absent` to `present` or `late`, using `occurred_at`, with an audit entry. When the check-out session closes, records that are incomplete—defined only as having **exactly one** of `check_in_at` and `check_out_at` set—are flagged as incomplete (derived, not a new status), and the session is sent for review.

**Leave.** The shift manager or GM/HR records a date range for an employee. Absence processing treats those days as on leave. Leave changes only switch `absent` and `on_leave` in the same transaction, with an audit entry; `present` or `late` stays and is flagged as a conflict. Deleting or shortening leave reverses `on_leave` back to `absent` (audited). After the check-in session is `approved` or `finalized_unreviewed`, only GM/HR can change leave for that day. No job is needed to remove the mark when the range ends.

**Session review.** Each check-in and check-out session is reviewed separately as a whole, not individual records (only the session's manager can approve it, not GM/HR):

`Scheduled → Open → Closed → Pending review → Approved` or `Finalized unreviewed`

If nobody acts within 48 hours of `pending_review_at`, the system sets `Finalized unreviewed`. GM/HR can still correct records, with a reason and history.

## Frontend requirements

| Interface | Users | Main screens |
| --- | --- | --- |
| Administration | System admin | User accounts, capture devices and their keys, enrollment (consent and face capture), user/device/biometrics audit |
| HR | GM/HR | Departments, employees, shifts, manager assignment, sessions, corrections, reports, audit |
| Shift management | Shift manager | Sessions, manual entry, leave, session review, reports |
| Capture page | Employees at the door | Camera preview, automatic capture, result message |

- Each user sees only what their role permits. The API enforces the same permissions.
- Every action shows loading, success and error states.
- Management screens work on desktop, and the capture page works on a tablet.

## Rules

- A shift manager records their own attendance only through a capture device. They cannot manually create or change their own attendance or leave. GM/HR does this.
- The manager’s session approval includes their own captured record. GM/HR can filter for manager records.
- Each shift has working days and a grace period for lateness.
- A night shift's `date` is always the day it starts, even if check-in opens the day before or check-out falls on a non-working day.
- One-time passwords do not expire in version 1. An admin can unarchive a user account, and an archived user's email stays reserved.
- Every correction records who changed what, when and why.

## Failure cases

| Case | Behavior |
| --- | --- |
| Face not recognized | Retry, then manual entry |
| Scanned twice | The first scan counts in either session and repeats are ignored |
| Forgot to check out | Flag as incomplete, never guess a time |
| Check-out with no check-in | Save check-out time, keep status `absent` (or `on_leave` if already on leave), and flag as incomplete (derived: exactly one of `check_in_at` and `check_out_at` is set). If the check-in session was missed (`opened_at` empty), create the record as `present`, flagged `incomplete`, not `absent` |
| Camera offline | Manual entry with the real time and a reason |
| Check-in while on leave | Set status to `present` or `late`, derive the conflict from `leave`, and flag for review. GM/HR resolves a manager’s own conflict |
| Leave recorded after an absence | Change the record to `on_leave` in the same transaction and keep the history. Deleting or shortening leave reverses it |
| Overlapping leave ranges | Reject the new entry |
| Manager absent | The session still opens and closes. GM/HR can assign a substitute (the regular manager cannot see substituted sessions) |

## Quality requirements

- **Matching:** false matches must be very rare. Require a high score and a clear gap to the second-best match, compare only with employees on the current shift, and reject when unsure. Thresholds are set by testing.
- **Speed:** 95% of check-ins finish in under 2 seconds.
- **Load:** sustain 2 to 5 check-ins per second.
- **Biometric data:** store encrypted embeddings, not photos. Record consent, delete the data and clear `consent_date` when consent is withdrawn (audited), and delete the data when an employee leaves. Keys never enter the repository.

**Known limitations:** with no liveness detection, a photo could fool face check-in.

InsightFace’s pretrained models are limited to non-commercial research.

## Success criteria

- All core workflows and failure cases have automated tests running in CI.
- The API and frontend are deployed with Docker over HTTPS.
- Each role can complete its core workflows in the browser.
- Face check-in works from a tablet without pressing a button.
- Load test results show a baseline and the effect of each optimization.
- The README explains the design and its limitations.

## Timeline

19 days at about 4 hours a day (assumed). If work falls behind, frontend polish is cut first, then the CSV report, both before tests or load testing.

| Days | Work |
| --- | --- |
| 1–2 | Requirements, data model, API, key decisions |
| 3–7 | Core backend, leave, tests and CI |
| 8–9 | Recognition and background jobs |
| 10–11 | Docker, logging, deployment |
| 12–13 | Load testing and optimization |
| 14–18 | Frontend, including the face capture page |
| 19 | README, diagrams, resume bullets |
