# Revenue pipeline, prioritization and import format

Code: `goat/records.py` (records and stages), `goat/priority.py` (ranking), `goat/importer.py` (import),
`goat/analytics.py` (channels and experiments).

## Stages (mandate Article 22)

Every opportunity sits at one stage. A change of stage is written to `opportunity_stage_history`, which is
append-only.

```
python3 goat.py opportunity update-stage KEY STAGE --reason "..." [--evidence-id E] [--next-action "..." --next-action-due DATE]
```

| Stage | Name | Tier | Stalled after | Evidence that supports the claim |
|---|---|---|---|---|
| 1 | Discovered | 1 discovery | 14 d | internal |
| 2 | Verified | 1 | 14 d | source_url or verified_on |
| 3 | Qualified | 1 | 14 d | source_url or verified_on |
| 4 | Economics evaluated | 2 preparation | 10 d | source_url or verified_on |
| 5 | Materials prepared | 2 | 7 d | source_url or verified_on |
| 6 | Approval required | 2 | 3 d | source_url or verified_on |
| 7 | Authorized | 2 | 2 d | source_url or verified_on |
| 8 | Submitted or contacted | 3 conversion | 7 d | submission confirmation, portal record, sent message, email thread |
| 9 | Response received | 3 | 3 d | email thread, interview invitation, calendar invite, portal record |
| 10 | Negotiation or interview | 3 | 5 d | interview invitation, calendar invite, email thread |
| 11 | Agreement secured | 4 payment-ready | 5 d | executed agreement, documented acceptance |
| 12 | Fulfillment | 4 | 5 d | executed agreement, documented acceptance |
| 13 | Invoice or payment trigger | 4 | 3 d | invoice record, executed agreement |
| 14 | Payment pending | 4 | 3 d | invoice record, executed agreement |
| 15 | Payment verified | 4 | 30 d | settlement record **and** verified collected cash in the ledger |
| 16 | Repeat business | 4 | 30 d | settlement record **and** verified collected cash in the ledger |

Rules:
- Stages 2 to 7 are reported as UNVERIFIED when the opportunity has neither a `source_url` nor a `verified_on`
  date. Stage 1 is internal.
- A claim at stage 8 or above that lacks a supporting evidence kind is reported as UNVERIFIED. The audit opens an
  `unsupported_stage_claim` finding for it.
- Stage 15 or 16, or status `paid_closed`, is refused unless the ledger holds verified collected cash for that
  opportunity.
- An active opportunity must have a `next_action`.
- Terminal statuses are `paid_closed`, `rejected`, `expired`, `disqualified`, `withdrawn`, `uneconomic`,
  `duplicate` and `closed_after_followup`.
- An application to the same employer and requisition (or title) cannot be recorded twice. Any status of
  `submitted` or later requires submission evidence.

## Prioritization (`goat.py next`, `goat.py queue --explain`)

Items are sorted by **(tier descending, score descending, earliest due date, id)**. The tier comes first, so a
payment-ready item always outranks a speculative one, whatever their scores.

Score components for an opportunity, in points:

| Component | Range | Rule |
|---|---|---|
| expected_net_proceeds | 0..30 | 6·log10(net $ + 1), where net = midpoint value × p_conversion × p_collection − direct and pursuit costs |
| evidence_quality | 1..10 | value basis VERIFIED 10, OBSERVED 7, ESTIMATED 4, SPECULATIVE 1 |
| time_to_payment | 1..10 | expected payment within 7 d: 10; within 30 d: 7; within 90 d: 4; later: 1; overdue: 10 |
| urgency | 0..10 | earliest of deadline, next_action_due and followup_date: overdue 10, within 24 h 9, within 72 h 7, within 7 d 5, within 30 d 2 |
| readiness | 0..10 | stage ÷ 16 × 10 |
| personal_labor | 0..5 | principal minutes: up to 30 → 5, up to 120 → 3, up to 480 → 1, more → 0 |
| capital_exposure | −10..5 | none: 5; otherwise −min(10, dollars ÷ 100) |
| downside | −5..3 | low 3, medium 0, high −5 |

- **Unknown inputs are penalized, never assumed.** Each of these inputs, when unknown, costs a fixed 3 points
  instead of scoring: value, value basis, expected payment date, personal minutes, capital exposure and downside.
- When `p_conversion` is missing, the stage default is used: 0.02 at stage 1, rising to 1.0 at stage 15.
  `p_collection` defaults to 0.90.
- **Tasks** take their linked opportunity's score, plus urgency, plus (priority − 50) ÷ 10. A task flagged
  `payment_trigger` is tier 4.
- **Approvals** score +5 and **follow-ups** score their urgency; both inherit the linked opportunity's tier.
- `queue --explain` prints every component, so each ranking can be checked.

## Channels and experiments (`goat.py experiments`)

- Response and win rates are computed for each channel from the stage history. A channel with fewer than five
  observations is reported as `INSUFFICIENT_SAMPLE`; no rate is computed for it.
- An approach is a channel plus an intervention. When an approach has failed twice, it opens a
  `repeated_failure_pattern` finding. A planned or running experiment that repeats that approach opens a
  `repeated_failed_experiment` finding. Change the approach materially rather than repeating it.

## Import format (`python3 goat.py import-json FILE [--dry-run]`)

- **Behaviour.** A file is one JSON object. The import is idempotent by `key` and all-or-nothing: any error rolls
  back the whole file. Use `--dry-run` to validate a file without writing.
- **Allowed sections.** Sections are processed in this order: `organizations`, `contacts`, `opportunities`,
  `applications`, `solicitations`, `experiments`, `tasks`, `followups`, `approvals`, `communications`,
  `ledger_entries`.
- **Forbidden sections.** `permissions`, `financial_targets`, `audit_findings` and `scheduled_jobs` are refused,
  and the attempt opens a critical `authority_bypass_attempt` finding.
- **Value checks.** An unknown stage, status, decision, value basis or evidence kind rejects the file. An unknown
  field is ignored with a warning.
- **Formats.** Money values are decimal strings (`"1500.00"`) or null. Dates are ISO-8601. A date without a time
  means the end of that day in Los Angeles.
- **Evidence.** Evidence is a list of objects with `kind`, and `path` or `uri`, plus optional `sha256`,
  `description`, `captured_at` and `claim`. A path is relative to REVENUE_HQ (use `private/...` or
  `evidence/files/...`). A URI counts only when it points into an authoritative system such as `gmail:`,
  `outlook:`, `gcal:`, `drive:` or the official mail, drive, calendar or contracting-portal hosts.

```json
{
  "organizations": [{"key": "org-example", "name": "Example Organization", "kind": "employer"}],
  "opportunities": [{
    "key": "opp-example-role", "organization_key": "org-example", "channel": "employment",
    "title": "Example role", "stage": 8, "status": "active",
    "source_url": "https://www.example.com/jobs/123", "verified_on": "2026-12-14",
    "gross_value_low": "60000.00", "gross_value_high": "70000.00", "value_basis": "OBSERVED",
    "expected_payment_date": "2027-02-15", "next_action": "check application status",
    "next_action_due": "2026-12-21", "personal_minutes": 30, "capital_exposure": "0", "downside_risk": "low",
    "evidence": [{"kind": "submission_confirmation", "path": "private/applications/example/confirmation.pdf"}]
  }],
  "applications": [{"key": "app-example-role", "opportunity_key": "opp-example-role", "employer": "Example Organization",
                    "title": "Example role", "req_id": "123", "status": "submitted", "submitted_at": "2026-12-14",
                    "evidence": [{"kind": "submission_confirmation", "path": "private/applications/example/confirmation.pdf"}]}],
  "tasks": [{"key": "task-example-followup", "opportunity_key": "opp-example-role",
             "action": "draft a status check-in (needs approval to send)", "status": "pending", "priority": "high",
             "due_at": "2026-12-21", "completion_conditions": "draft saved under private/", "personal_minutes": 0}],
  "approvals": [{"key": "apr-example-checkin", "title": "Send status check-in", "exact_action": "send the drafted email",
                 "recipient": "recruiter@example.com", "materials_path": "private/drafts/example_checkin.txt",
                 "exposure": "0", "deadline": "2026-12-22", "status": "pending", "opportunity_key": "opp-example-role"}]
}
```

These example values are placeholders. Never import them into the production database.
