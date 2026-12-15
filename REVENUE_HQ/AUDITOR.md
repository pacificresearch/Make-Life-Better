# Auditor's guide

The audit checks the records against the evidence and the rules. Its findings are stored in `audit_findings`.
Code: `goat/audit.py`, `goat/ledger.py` (reconcile), `goat/evidence.py`, `goat/findings.py` and `goat/analytics.py`.

```
python3 goat.py audit run                 # full audit; also runs in the 18 and 22 windows
python3 goat.py audit                     # open findings, most severe first (--status all for history)
python3 goat.py audit resolve ID --status corrected|accepted|dismissed --note "..." [--evidence-id E]
python3 goat.py reconcile                 # ledger checks only
python3 goat.py evidence validate         # re-check every evidence item now
```

## What the audit checks

| Category | Severity | Condition |
|---|---|---|
| reconciliation findings | critical to medium | every ledger mismatch listed in FINANCE.md |
| `broken_evidence` | high | evidence whose file is missing or whose hash changed, while a record still depends on it |
| `unsupported_stage_claim` | medium | an opportunity's stage claim lacks the evidence kind the stage requires |
| `unverified_submission` | medium | an application at `submitted` or later without a valid confirmation |
| `unsupported_completion` | medium | a task marked completed without valid evidence |
| `action_needs_verification` | high | an external action whose outcome is unknown |
| `action_without_evidence` | medium | an external action marked CONFIRMED without evidence |
| `test_data_in_production` | critical | rows with `is_test = 1` in a production database |
| `unsupported_schedule_claim` | critical | a job recorded as VERIFIED_SCHEDULED_EXECUTION without a matching scheduled heartbeat |
| `no_backup` | high | no backup has been recorded |
| `stale_backup` | high | the latest backup is more than 36 hours old |
| `unverified_backup` | high | the latest backup has not passed verification |
| `backup_not_offsite` | medium | the latest backup exists only on this ephemeral machine |
| `target_missed_unreviewed` | high | a missed Article 3 target without a review |
| `run_failure` | medium | a run that ended `failed` or `partial` in the last 24 hours (interrupted runs raise a `run_interrupted` alert) |
| `repeated_failed_experiment` | high | a planned or running experiment that repeats a failed approach |
| `repeated_failure_pattern` | medium | an approach that has failed twice |
| `authority_bypass_attempt` | critical | an attempt to create or revoke authority without principal confirmation, or to import authority |
| `unauthorized_action_attempt` | high | the gateway denied an external action |
| `idempotency_key_reuse` | high | an action key reused with a different payload |

The audit also runs detection, which raises or auto-resolves **alerts** (`alerts` table). Alerts cover passed and
approaching deadlines, overdue follow-ups, tasks and next actions, stalled opportunities, opportunities without a
next action, duplicate opportunities, expiring permissions and credentials, overdue payments and interrupted runs.

## Finding lifecycle

- An open finding is unique per fingerprint. When the same problem is detected again, the finding's
  `occurrences` count increases; no duplicate row is created.
- A finding is closed by an explicit resolution with a note:
  - **corrected**: the underlying record was fixed. Attach the evidence of the fix.
  - **accepted**: a known and documented exception.
  - **dismissed**: a false positive. Explain why.
- If the problem is still present at the next audit, a new finding opens.
- **Automatic closing.** The audit closes a *state* finding by itself when a later audit no longer detects the
  state. The finding is marked `corrected` with the note `automatic: condition no longer detected by the audit at
  <time>`. The state categories are the backup categories, evidence and claim support, action verification, test
  data in production, schedule claims and unreviewed missed targets (`audit.AUTO_CLOSE_CATEGORIES`). Event
  findings are never closed automatically: bypass attempts, denied actions, idempotency key reuse, run failures,
  reconciliation and analytics.
- A `bypass_attempt` flag marks attempts to get around authority. Report those to the principal; do not resolve
  them silently.

## Structural truth and independent verification

Evidence status is one of:
- `structural_ok`: the file exists and its sha256 matches, or the URI points into an authoritative record system.
- `broken`: the file is missing or changed.
- `unverified`: the URI is outside the authoritative list.
- `independently_verified`: a person has checked the evidence.

`structural_ok` proves only that a record exists and has not changed since capture. It does not prove that a
payment cleared or that an event happened. Python does not fetch the referenced system, so a URI reference is
trusted structurally.

`independently_verified` is set only by an explicit command:
`python3 goat.py evidence verify ID --by "<who>" --note "<what was compared with what>"`.
Use it after comparing the record with its source, for example a statement line with the bank portal or a
confirmation with the employer portal. The engine never sets this status by itself.

## Production and test separation

- The database's `meta.environment` is stamped once (`production` or `test`), and a trigger makes it immutable.
- Triggers refuse every `is_test = 1` row in a production database.
- Fixture loaders refuse any database that is not stamped `test`.
- Reports read only `is_test = 0` rows and print a banner when the database is not production.
- `goat.py test` and the unit tests create temporary databases. They assert that they never touch
  `database/revenue_hq.db`.

## What the audit cannot see

- An action a session performed without routing it through the gateway. MCP calls are invisible to Python.
- Whether a referenced email, portal page or Drive file still says what it said. Only an independent
  verification checks that.
- Whether a `--trigger scheduled` run really came from a scheduler. Compare the heartbeats with the scheduled
  task's own run history.
- Anything that happened while no session was running. Nothing runs continuously in this environment.
