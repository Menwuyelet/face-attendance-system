# Decisions

| ID | Date | Decision | Context | Alternatives considered | Reasoning | Status | Review trigger |
|---|---|---|---|---|---|---|---|
| 001 | 2026-12-25 | Store shift assignments with start and end dates in `shift_assignment` | An employee can change shifts before an earlier session has been processed | Keep `employee.shift` and process absences when each session closes | Processing gives the same result whenever it runs. Costs one more table, a join and overlap checks | Accepted | Assignment lookups show up as a bottleneck in load testing |
| 002 | 2026-12-25 | Store temporary manager cover in `manager_substitution` | A substitute may cover one session or several, after which the regular manager returns | A flag on the substitute; `substitute_manager_id` on `session` | Cover ends on its date and can be arranged before sessions exist. Costs one more table, an overlap check and a date lookup | Accepted | Cover is needed for part of a day, or without a known end date |
