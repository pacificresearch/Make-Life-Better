# Finance rules

Code: `goat/money.py`, `goat/ledger.py`, `goat/targets.py`. The schema in `goat/migrations/0001_initial.sql`
enforces these rules with triggers.

## Money

- Amounts are stored as integer minor units (cents) together with an ISO currency code.
- Input is parsed from strings with `Decimal`. A float is rejected, and so is an amount with more decimal places
  than the currency allows.
- Totals are in USD only. There is no currency conversion, so a non-USD entry is left out of every total.

## Collected cash: the only figure reported as revenue

A ledger entry counts as collected cash only if all of these hold:
- its kind is `gross_business_revenue` or `employment_compensation`;
- its `settlement_status` is `settled`, and it is not reversed;
- its evidence is a structurally valid `settlement_record`, meaning one of:
  - a file under REVENUE_HQ whose stored sha256 still matches;
  - a reference into an authoritative record system;
- `is_test = 0` and the currency is USD.

A settled entry without that evidence appears separately as an **unverified settled inflow** and is excluded from
collected cash.

None of the following is cash: invoices (they are receivables), contract values and ceilings, offers, pipeline
estimates, confirmed future payments, verified savings, internal transfers, loan proceeds, refunds or
reimbursements, and customer deposits.

**Structural truth is not financial truth.** A valid settlement record proves that the record exists and has not
changed since capture. It does not prove the money is real. Prefer the bank or processor record itself (a
statement line or a payout report), saved under `evidence/files/`. A person can mark evidence as checked against
the source with `goat.py evidence verify ID --by NAME --note ...` (AUDITOR.md).

## Ledger kinds and basis labels

Kinds: `gross_business_revenue`, `employment_compensation`, `business_expense`, `owner_distribution`,
`customer_deposit`, `receivable`, `confirmed_future_payment`, `verified_saving`, `refund_reimbursement`,
`capital_exposure`, `speculative_pipeline`, `internal_transfer`, `loan_proceeds`.

Basis labels: `VERIFIED`, `OBSERVED`, `ESTIMATED`, `SPECULATIVE`, `UNKNOWN`. A claim without supporting evidence is
reported as UNVERIFIED, whatever its label.

## Append-only records

- Ledger rows are never updated in their amounts or kinds, and never deleted (database triggers).
- Status moves forward only: `pending` → `settled`, `failed` or `reversed`, and `settled` or `failed` → `reversed`.
  Both the API and a database trigger enforce this.
- A correction is a reversing entry with a negative amount and `reverses_id` set:
  `python3 goat.py ledger reverse ID --reason "..."`. An entry can be reversed only once.
- Every change is copied to `ledger_entry_history`.

## Duplicates

- `external_ref` is UNIQUE. Use the bank or processor transaction id, or the invoice number.
- A fingerprint blocks the same inflow from being entered twice. It is built from the kind, amount, currency,
  Los Angeles calendar date and normalized counterparty. Two entries with the same fingerprint are allowed only if
  both carry different external refs.
- Imports are idempotent by `key`, so importing the same file again changes nothing.

## Invoices, payments, receivables, agreements

```
python3 goat.py invoice --number INV-001 --counterparty "<customer>" --amount 1500.00 --due 2027-01-15
python3 goat.py payment record --amount 1500.00 --invoice INV-001 --external-ref <txn id>     # pending
python3 goat.py record-evidence --kind settlement_record --source bank --path evidence/files/<statement>.pdf
python3 goat.py payment settle <payment id> --evidence-id <EV-id>                             # now collected cash
```

- `invoice` records the invoice and a `receivable` ledger entry. A receivable is not cash.
- A payment above the invoice's open balance is refused. Settling closes the invoice once it is fully paid.
- `python3 goat.py receivables` lists open invoices.
- Recurring revenue (MRR) requires an executed agreement with recurrence terms and evidence:
  `python3 goat.py agreement --key K --counterparty C --kind contract --status executed --recurrence monthly
  --recurrence-amount 500.00 --evidence-id E`. Without one, a recurring ledger entry is refused.
- `python3 goat.py expense --amount 12.50 --vendor V --category C [--evidence-id E]` records a business expense.
  Infrastructure spending is restricted by the mandate; recording an expense authorizes nothing.

## Reconciliation

`python3 goat.py reconcile` also runs in the 06, 16 and 18 windows. Each mismatch it finds becomes an audit finding:

| Finding | Meaning |
|---|---|
| `unverified_settled_cash` | a settled inflow without a valid settlement record |
| `payment_ledger_mismatch` | a payment and its ledger entry disagree |
| `invoice_overpaid` | payments exceed an invoice's amount |
| `invoice_status_mismatch` | an invoice's status disagrees with its settled payments |
| `receivable_mismatch` | open invoices disagree with receivable entries |
| `recurring_without_agreement` | recurring revenue without an executed recurring agreement |
| `transfer_misclassified` | an inflow from the principal's own account (registered with `goat.py own-account NAME`) recorded as revenue |
| `possible_duplicate_inflow` | two inflows that look identical |
| `payment_claim_without_cash` | an opportunity claims payment without verified cash |

## Targets (mandate Article 3), immutable

The baseline is 2026-12-14T16:54:00-08:00. `python3 goat.py targets seed` writes the targets once. The table
rejects UPDATE and DELETE, and reseeding with different terms is refused.

| Key | Due | Target | Measured as |
|---|---|---|---|
| T-24H | baseline + 24 h | $100 | cumulative verified collected cash since baseline |
| T-72H | baseline + 72 h | $500 | cumulative verified collected cash since baseline |
| T-7D | baseline + 7 d | $1,000 | cumulative verified collected cash since baseline |
| T-30D | baseline + 30 d | $5,000 | cumulative verified collected cash since baseline |
| T-60D | baseline + 60 d | $10,000 / month | verified collected cash in the trailing 30 days at the due time |
| T-90D | baseline + 90 d | $15,000 / month | same |
| T-180D | baseline + 180 d | $25,000 / month | same |
| T-365D | baseline + 365 d | $50,000 / month | same |
| T-LONG | none | $1,000,000+ / year | verified collected cash minus recorded business expenses, trailing 365 days |

T-LONG is only a proxy for personal net income: it does not account for taxes or personal spending.

- `python3 goat.py targets` shows each target as MET, MISSED or OPEN.
- A missed target stays missed.
- `python3 goat.py targets review KEY --cause "..." --action "..." --forecast "..."` appends a review, which is
  append-only. The audit flags every missed target that has no review.

## Reporting

- If verified collected cash is zero, the report says `REVENUE GENERATED: $0` and `FINANCIAL OBJECTIVE: UNMET`.
- If the database is missing or unstamped, the report says `FINANCIAL RESULT: UNVERIFIED` and the command exits
  with code 2.
- Reports read only rows with `is_test = 0`. When the database is not production, they print
  `*** TEST DATABASE - NOT PRODUCTION RECORDS ***`.
- Empty data is reported as $0 and UNVERIFIED. Demonstration data is never substituted.
