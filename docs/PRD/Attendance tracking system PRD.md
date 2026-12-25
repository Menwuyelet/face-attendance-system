# Attendance tracking system: PRD
- Version 1.0 · 24 December 2026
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
| System admin | Operate the system, manage user accounts and devices |
| GM/HR | See all departments and shifts, register employees, assign shifts and shift managers, handle managers’ manual entries and leave, correct records |
| Shift manager (DM) | Run sessions for assigned shifts, set check-in and check-out times, enter manual attendance and leave for others, review sessions |
| Capture device | Send captured data only. It has its own revocable key tied to a department |
| Employee | A data record with no login in this version |

## Core workflows

**Enrollment.** GM/HR registers the employee, records consent, enrolls the face and assigns a shift.

**Check-in and check-out.** A session opens and closes on the shift’s schedule or by the shift manager’s action. It must not depend on the manager being present. Every method produces the same attendance event: employee, time, method and device.

**Face capture.** A web page on the department’s tablet shows a live camera preview and detects faces in the browser. When one face is close enough and steady, it sends a single photo over HTTPS without a button press. It waits for that face to leave before capturing again, and shows the result on screen. With several faces in view, it asks for one person at a time. The server does all recognition and discards the photo afterwards.

**Absence.** When a session closes, a background job marks employees with no check-in and no leave as absent, then sends the session for review.

**Leave.** The shift manager records a date range for an employee. Absence processing treats those days as on leave. No job is needed to remove the mark when the range ends.

**Session review.** The whole session is reviewed, not individual records:

`Open → Closed → Pending review → Approved` or `Finalized unreviewed`

If nobody acts within 48 hours, the system sets `Finalized unreviewed`. GM/HR can still correct records, with a reason and history.

## Frontend requirements

| Interface | Users | Main screens |
| --- | --- | --- |
| Administration | System admin | User accounts, capture devices and their keys |
| HR | GM/HR | Employees, enrollment, shifts, manager assignment, corrections, reports |
| Shift management | Shift manager | Sessions, manual entry, leave, session review |
| Capture page | Employees at the door | Camera preview, automatic capture, result message |

- Each user sees only what their role permits. The API enforces the same permissions.
- Every action shows loading, success and error states.
- Management screens work on desktop, and the capture page works on a tablet.

## Rules

- A shift manager records their own attendance only through a capture device. They cannot manually create or change their own attendance or leave. GM/HR does this.
- The manager’s session approval includes their own captured record. GM/HR can filter for manager records.
- Each shift has working days and a grace period for lateness.
- A night shift belongs to the date it starts, even when it ends the next day.
- Every correction records who changed what, when and why.

## Failure cases

| Case | Behavior |
| --- | --- |
| Face not recognized | Retry, then manual entry |
| Scanned twice | The first check-in counts and repeats are ignored |
| Forgot to check out | Flag as incomplete, never guess a time |
| Camera offline | Manual entry with the real time and a reason |
| Check-in while on leave | Keep both facts and flag the conflict for review. GM/HR resolves a manager’s own conflict |
| Leave recorded after an absence | Change the record to on leave and keep the history |
| Overlapping leave ranges | Reject the new entry |
| Manager absent | The session still opens and closes. GM/HR can assign a substitute |

## Quality requirements

- **Matching:** false matches must be very rare. Require a high score and a clear gap to the second-best match, compare only with employees on the current shift, and reject when unsure. Thresholds are set by testing.
- **Speed:** 95% of check-ins finish in under 2 seconds.
- **Load:** sustain 2 to 5 check-ins per second.
- **Biometric data:** store encrypted embeddings, not photos. Record consent and delete the data when an employee leaves. Keys never enter the repository.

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
