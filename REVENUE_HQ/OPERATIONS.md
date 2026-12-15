# Operations

## Install

Nothing to install. It was tested with Python 3.13. Python 3.9 is the minimum, because of `zoneinfo`, but older
versions are untested. Only the standard library is used:
`sqlite3`, `decimal`, `zoneinfo`, `argparse`, `http.server`, `unittest`, `json`, `hashlib`, `zipfile`, `shutil`
and `os`. `zoneinfo` needs the system tz database, or the `tzdata` package on platforms that lack one.

```
cd REVENUE_HQ
python3 goat.py test        # unit tests, temporary databases only
python3 goat.py migrate     # create or upgrade database/revenue_hq.db (stamped production); idempotent
```

## Paths

| Path | Contents | In git? |
|---|---|---|
| `goat.py`, `goat/`, `tests/` | engine and tests | yes |
| `goat/migrations/NNNN_*.sql` | schema; applied once each, checksum-protected | yes |
| `goat/data/standing_authorization_2026-12-14.json` | standing authorization (no personal data) | yes |
| `database/revenue_hq.db` | production database (mode 600) | **no** |
| `private/` | mandate text, principal profile, application materials, drafts, seed files | **no** |
| `evidence/files/` | captured evidence files (hashed) | **no** |
| `backups/` | backup zips (mode 600) | **no** |
| `reports/out/` | `latest.html`, `latest.json`, `status_*.txt`, `approval_queue.md` | **no** |
| `execution_logs/` | `runs.log` and `window-HH.log` (JSON lines) | **no** |

`--db PATH`, or the environment variable `GOAT_DB`, selects another database. Output directories follow the
database:
- The production database writes into REVENUE_HQ.
- A database at `X/database/<name>.db` writes into `X/`.
- Any other database writes into its own directory.
- `GOAT_HOME` overrides all of the above.

This keeps test and temporary databases from writing into REVENUE_HQ or backing up `private/`.

## Commands

| Area | Commands |
|---|---|
| status | `status [--json]`, `next`, `queue [--limit N] [--explain]`, `overdue`, `deadlines`, `report [--html F] [--json F]`, `dashboard [--host 127.0.0.1] [--port 8765]` |
| pipeline | `opportunities [--all]`, `opportunity update-stage KEY STAGE --reason ...`, `followups [done KEY]`, `task list/add/complete/fail`, `experiments`, `import-json FILE [--dry-run]` |
| money | `revenue`, `expenses`, `receivables`, `record-ledger`, `ledger list/settle/fail/reverse/attach-evidence`, `invoice`, `payment record/settle`, `expense`, `agreement`, `own-account NAME`, `reconcile`, `targets [seed / review KEY ...]` |
| evidence | `record-evidence --kind K --source S (--path P / --uri U)`, `evidence list/validate/verify`, `record-communication` |
| authority | `permissions list/seed-principal/revoke/check`, `approvals [list / decide KEY ...]`, `action list/begin/confirm/not-sent/unknown/resolve` |
| operations | `run-window HH/auto [--trigger manual/session/scheduled]`, `resume`, `checkpoint`, `schedule-status`, `schedule-register JOB --ref ID [--since T]`, `schedule-disable JOB`, `health [--json] [--strict]`, `audit [list / run / resolve ID ...]`, `credential NAME --expires T --status S` (metadata only, never the secret) |
| backups | `backup [--out DIR] [--no-private]`, `verify-backup ZIP`, `restore ZIP [--target-db F] [--root DIR] [--offsite-ref REF] [--force-environment]`, `backup-record-offsite ZIP --ref REF` |

`python3 goat.py <command> --help` gives the exact arguments.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | success |
| 1 | refused or failed. Examples: a DENIED action, an import error, `health --strict` when not OK |
| 2 | `FINANCIAL RESULT: UNVERIFIED`: the database is missing or unstamped. `health` also exits 2 when FAILING |
| 3 | another run holds the lock |

## Cadence windows (America/Los_Angeles)

| Window | Steps |
|---|---|
| 06 | recover, deadlines, follow-ups, opportunity aging, reconcile, evidence validation, approval queue, health |
| 08 | core steps, approval queue |
| 10 | core steps, dedupe |
| 12 | core steps, approval queue |
| 14 | core steps |
| 16 | core steps, reconcile |
| 18 | core steps, reconcile, daily metrics, audit, report, health |
| 22 | core steps, dedupe, audit, daily metrics, report, backup with verification, health |

The core steps are: recover, deadline monitor, follow-up reminders and opportunity aging. Every run behaves the
same way:
- It holds a single lock in `run_lock` (stale after 15 minutes) and records an `execution_runs` row.
- It saves a checkpoint and refreshes the lock heartbeat after each step.
- It writes heartbeats for each window.
- It writes a JSON log line to `execution_logs/`.
- A failed step is recorded in `execution_errors`, and the run ends `partial`.
- A run blocked by the lock is recorded and exits with code 3.

A missed window is one with a registered schedule that has no heartbeat 20 minutes after it fell due, within a
48-hour lookback. `health` and `schedule-status` report missed windows. Windows with no registered schedule are
never counted as missed, because nothing is expected to run them.

## Startup and recovery

1. **Fresh container.** If `database/revenue_hq.db` is missing, every command that reads the database prints
   `FINANCIAL RESULT: UNVERIFIED` and exits 2. The dashboard answers 503 with the same text.
   - Download the newest zip from the Drive folder "REVENUE_HQ backup (private)" into `backups/`.
   - Run `verify-backup`, then `restore --offsite-ref <drive id>`.
2. **Interrupted run.** Run `resume`. A stale lock is taken over and the old run is marked `interrupted`. The steps
   it did not finish run now, and in-flight external actions become NEEDS_VERIFICATION.
3. **Bad restore.** The previous database is kept as `database/revenue_hq.db.pre_restore`. If that file already
   exists, the copy gets a timestamp suffix. Private files that differ are kept, and the backup's copy is written
   as `<name>.restored`.
4. **Corruption.** `health` runs `PRAGMA integrity_check` and `foreign_key_check`; either failure reports FAILING.
   Restore the latest verified backup.

### What a backup contains

- A consistent snapshot of the database, taken with the SQLite backup API.
- Everything under `private/` and `evidence/files/`.
- `manifest.json`, which records the sha256 and size of every file, row counts per table, the environment and the
  schema version.

`verify-backup` checks five things:
- the zip's CRCs;
- that every member name is safe (no absolute paths, no `..`);
- every checksum;
- that no file is present that the manifest does not list;
- the database's integrity, environment and row counts.

`restore` runs that verification first and refuses to restore a backup from a different environment unless
`--force-environment` is given. The zip holds personal data. Store it only in the private Drive folder, never in
git or anywhere public.

## Dashboard

Run `python3 goat.py dashboard` and open `http://127.0.0.1:8765/`. The JSON is at `/api/status.json` and a health
probe at `/healthz`.

- It binds to loopback only. Any other bind address is refused unless `--allow-remote` is given, in which case a
  random access token is generated and printed and is then required on every request.
- It answers GET only, rejects unexpected `Host` headers with 421, and opens the database read-only on each request.
- It sends `Cache-Control: no-store` and a restrictive Content-Security-Policy, and loads no external assets or
  scripts.
- It runs only while a session keeps the process alive. `report --html FILE` writes the same page to a file.

## Capability matrix (Phase 3 capability audit)

| | Capability | Status in this environment |
|---|---|---|
| A | **Continuous or unattended execution.** No attached computer, no daemon, no persistent cron | **Not available.** The container is ephemeral and reclaimed when idle. Nothing runs between sessions. |
| B | **Deterministic local engine** (`goat.py`): ledger, authorization, evidence, priority, audit, backup | **Available when invoked**, by a person, a session or a scheduled task. Covered by the unit tests. |
| C | **Scheduled execution**: Claude scheduled tasks that start or resume a session and run `run-window auto --trigger scheduled` | **Available, not automatic.** Each run consumes plan usage and must restore the database first if the container is fresh. A job becomes VERIFIED_SCHEDULED_EXECUTION only after a registered schedule produces a successful scheduled run. |
| D | **Session-only tools**: email, calendar and Drive connectors, browser automation, the dashboard server | **Only during a session.** Python cannot call MCP connectors. Drive backups are uploaded by the session with the Drive connector, then recorded with `backup-record-offsite`. Connector authentication shows as UNKNOWN in `health`. |
| E | **Human only**: interviews and calls, account creation, identity verification, signing, accepting offers, bids and certifications, any payment, approval decisions, renewing API keys and credentials | **Requires the principal.** The engine prepares and queues; it never performs these. |

## Known limitations

- **`principal_confirmed` is procedural, not cryptographic.** It records a deliberate statement by the operator.
  It does not prove identity.
- **The gateway sees only routed actions.** An MCP call a session makes directly is invisible to Python.
- **`--trigger scheduled` is self-asserted.** Cross-check it with the scheduled task's run history.
- **Evidence is checked structurally.** Python does not fetch URIs. A file hash proves the file is unchanged, not
  that the facts in it are true.
- **Totals are USD only.** There is no currency conversion.
- **T-LONG (annual personal net income) is a proxy:** verified cash minus recorded business expenses.
- **SQLite allows one writer at a time.** The run lock serializes windows, and other writers wait up to 15
  seconds.
- **The dashboard has no TLS.** It is meant for loopback use only.
- **Backups leave the machine only when a session uploads them.** Until then, the audit reports
  `backup_not_offsite`.
- **Large backups may be hard to upload.** The upload passes the zip through the session's Drive connector, and
  private PDF and DOCX attachments dominate the zip's size. `backup --no-private` writes a database-only zip, which
  is small while the database is small. If you use it, keep the private files in Drive separately.
