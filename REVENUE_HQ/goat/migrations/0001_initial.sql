-- GOAT REVENUE_HQ schema v1. Timestamps are canonical UTC 'YYYY-MM-DDTHH:MM:SSZ'.
-- Money is integer minor units (cents) + ISO currency. is_test rows are blocked in production.

CREATE TABLE meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE evidence (
  id TEXT PRIMARY KEY,
  key TEXT UNIQUE,
  kind TEXT NOT NULL CHECK (kind IN ('document','draft','sent_message','submission_confirmation','portal_record',
      'calendar_invite','interview_invitation','executed_agreement','documented_acceptance','invoice_record',
      'settlement_record','execution_log','config','email_thread','web_page','screenshot','principal_instruction','other')),
  claim TEXT CHECK (claim IS NULL OR claim IN ('drafted','submitted','contacted','interview','contract_secured',
      'invoiced','paid','automation_operational','received','verified','other')),
  entity_type TEXT,
  entity_id TEXT,
  uri TEXT,
  path TEXT,
  sha256 TEXT,
  description TEXT,
  captured_at TEXT NOT NULL,
  source TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'unverified' CHECK (status IN ('structural_ok','broken','unverified','independently_verified')),
  validated_at TEXT,
  validation_note TEXT,
  verified_by TEXT,
  is_test INTEGER NOT NULL DEFAULT 0 CHECK (is_test IN (0,1)),
  created_at TEXT NOT NULL,
  CHECK (uri IS NOT NULL OR path IS NOT NULL)
);
CREATE INDEX idx_evidence_entity ON evidence(entity_type, entity_id);
CREATE INDEX idx_evidence_status ON evidence(status);

CREATE TABLE organizations (
  id TEXT PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  kind TEXT,
  website TEXT,
  notes TEXT,
  is_test INTEGER NOT NULL DEFAULT 0 CHECK (is_test IN (0,1)),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE contacts (
  id TEXT PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  organization_id TEXT REFERENCES organizations(id) ON DELETE RESTRICT,
  name TEXT NOT NULL,
  title TEXT,
  email TEXT,
  phone TEXT,
  notes TEXT,
  is_test INTEGER NOT NULL DEFAULT 0 CHECK (is_test IN (0,1)),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX idx_contacts_org ON contacts(organization_id);

CREATE TABLE opportunity_stages (
  stage INTEGER PRIMARY KEY CHECK (stage BETWEEN 1 AND 16),
  name TEXT NOT NULL UNIQUE,
  tier INTEGER NOT NULL,              -- 4 payment-ready, 3 conversion, 2 preparation, 1 discovery
  stall_days INTEGER NOT NULL         -- days without activity before the opportunity counts as stalled
);
INSERT INTO opportunity_stages(stage, name, tier, stall_days) VALUES
 (1,'Discovered',1,14),(2,'Verified',1,14),(3,'Qualified',1,14),(4,'Economics evaluated',2,10),
 (5,'Materials prepared',2,7),(6,'Approval required',2,3),(7,'Authorized',2,2),(8,'Submitted or contacted',3,7),
 (9,'Response received',3,3),(10,'Negotiation or interview',3,5),(11,'Agreement secured',4,5),(12,'Fulfillment',4,5),
 (13,'Invoice or payment trigger',4,3),(14,'Payment pending',4,3),(15,'Payment verified',4,30),(16,'Repeat business',4,30);

CREATE TABLE opportunities (
  id TEXT PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  organization_id TEXT REFERENCES organizations(id) ON DELETE RESTRICT,
  channel TEXT NOT NULL,
  title TEXT NOT NULL,
  description TEXT,
  stage INTEGER NOT NULL DEFAULT 1 REFERENCES opportunity_stages(stage),
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','paid_closed','rejected','expired','disqualified',
      'withdrawn','uneconomic','duplicate','closed_after_followup')),
  source TEXT,
  source_url TEXT,
  verified_on TEXT,
  gross_value_low_cents INTEGER,
  gross_value_high_cents INTEGER,
  currency TEXT NOT NULL DEFAULT 'USD',
  value_basis TEXT NOT NULL DEFAULT 'UNKNOWN' CHECK (value_basis IN ('VERIFIED','OBSERVED','ESTIMATED','SPECULATIVE','UNKNOWN')),
  direct_cost_cents INTEGER,
  pursuit_cost_cents INTEGER,
  p_conversion TEXT,
  p_collection TEXT,
  downside_risk TEXT CHECK (downside_risk IS NULL OR downside_risk IN ('low','medium','high')),
  recurring INTEGER NOT NULL DEFAULT 0 CHECK (recurring IN (0,1)),
  payment_trigger TEXT,
  expected_payment_date TEXT,
  deadline TEXT,
  next_action TEXT,
  next_action_due TEXT,
  followup_date TEXT,
  remaining_obstacle TEXT,
  required_authorization TEXT,
  personal_minutes INTEGER CHECK (personal_minutes IS NULL OR personal_minutes >= 0),
  capital_exposure_cents INTEGER CHECK (capital_exposure_cents IS NULL OR capital_exposure_cents >= 0),
  last_action TEXT,
  last_action_at TEXT,
  financial_outcome TEXT,
  duplicate_of TEXT REFERENCES opportunities(id),
  fingerprint TEXT NOT NULL,
  is_test INTEGER NOT NULL DEFAULT 0 CHECK (is_test IN (0,1)),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  CHECK (gross_value_low_cents IS NULL OR gross_value_high_cents IS NULL OR gross_value_low_cents <= gross_value_high_cents)
);
CREATE INDEX idx_opp_status_stage ON opportunities(status, stage);
CREATE INDEX idx_opp_deadline ON opportunities(deadline);
CREATE INDEX idx_opp_fingerprint ON opportunities(fingerprint);
CREATE INDEX idx_opp_channel ON opportunities(channel);

CREATE TABLE opportunity_stage_history (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  opportunity_id TEXT NOT NULL REFERENCES opportunities(id),
  from_stage INTEGER,
  to_stage INTEGER NOT NULL,
  from_status TEXT,
  to_status TEXT NOT NULL,
  reason TEXT,
  evidence_id TEXT REFERENCES evidence(id),
  execution_id TEXT,
  changed_at TEXT NOT NULL
);
CREATE INDEX idx_stage_hist_opp ON opportunity_stage_history(opportunity_id, changed_at);
CREATE TRIGGER trg_stage_hist_no_update BEFORE UPDATE ON opportunity_stage_history
BEGIN SELECT RAISE(ABORT, 'opportunity_stage_history is append-only'); END;
CREATE TRIGGER trg_stage_hist_no_delete BEFORE DELETE ON opportunity_stage_history
BEGIN SELECT RAISE(ABORT, 'opportunity_stage_history is append-only'); END;

CREATE TABLE applications (
  id TEXT PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  opportunity_id TEXT REFERENCES opportunities(id),
  employer TEXT NOT NULL,
  title TEXT NOT NULL,
  req_id TEXT,
  status TEXT NOT NULL CHECK (status IN ('identified','prepared','approval_required','authorized','needs_human',
      'submitted','confirmed','screening','interview','offer','accepted','rejected','withdrawn','expired')),
  submitted_at TEXT,
  confirmation_evidence_id TEXT REFERENCES evidence(id),
  dedupe_key TEXT NOT NULL UNIQUE,
  notes TEXT,
  is_test INTEGER NOT NULL DEFAULT 0 CHECK (is_test IN (0,1)),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX idx_app_status ON applications(status);
-- A submitted-or-later application must reference a submission confirmation.
CREATE TRIGGER trg_app_submit_requires_evidence_ins BEFORE INSERT ON applications
WHEN NEW.status IN ('submitted','confirmed','screening','interview','offer','accepted') AND NEW.confirmation_evidence_id IS NULL
BEGIN SELECT RAISE(ABORT, 'application status requires confirmation_evidence_id (submission confirmation)'); END;
CREATE TRIGGER trg_app_submit_requires_evidence_upd BEFORE UPDATE OF status, confirmation_evidence_id ON applications
WHEN NEW.status IN ('submitted','confirmed','screening','interview','offer','accepted') AND NEW.confirmation_evidence_id IS NULL
BEGIN SELECT RAISE(ABORT, 'application status requires confirmation_evidence_id (submission confirmation)'); END;

CREATE TABLE proposals (
  id TEXT PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  opportunity_id TEXT REFERENCES opportunities(id),
  title TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','approval_required','authorized','delivered','accepted','rejected','expired','withdrawn')),
  amount_cents INTEGER,
  currency TEXT NOT NULL DEFAULT 'USD',
  document_evidence_id TEXT REFERENCES evidence(id),
  delivery_evidence_id TEXT REFERENCES evidence(id),
  delivered_at TEXT,
  is_test INTEGER NOT NULL DEFAULT 0 CHECK (is_test IN (0,1)),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TRIGGER trg_proposal_delivered_requires_evidence BEFORE UPDATE OF status ON proposals
WHEN NEW.status IN ('delivered','accepted') AND NEW.delivery_evidence_id IS NULL
BEGIN SELECT RAISE(ABORT, 'delivered proposal requires delivery_evidence_id'); END;

CREATE TABLE solicitations (
  id TEXT PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  opportunity_id TEXT REFERENCES opportunities(id),
  notice_id TEXT UNIQUE,
  solicitation_number TEXT,
  title TEXT NOT NULL,
  agency TEXT,
  naics TEXT,
  set_aside TEXT,
  notice_type TEXT,
  response_deadline TEXT,
  url TEXT,
  status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','closed','awarded','cancelled','unknown')),
  decision TEXT NOT NULL DEFAULT 'undecided' CHECK (decision IN ('bid','no_bid','undecided','monitor')),
  decision_reason TEXT,
  ceiling_cents INTEGER,               -- informational only; NEVER counted as cash or award
  is_test INTEGER NOT NULL DEFAULT 0 CHECK (is_test IN (0,1)),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX idx_solicitation_deadline ON solicitations(response_deadline);

CREATE TABLE suppliers (
  id TEXT PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  organization_id TEXT REFERENCES organizations(id),
  name TEXT NOT NULL,
  category TEXT,
  authorization_status TEXT,
  payment_terms TEXT,
  notes TEXT,
  is_test INTEGER NOT NULL DEFAULT 0 CHECK (is_test IN (0,1)),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE supplier_quotes (
  id TEXT PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  supplier_id TEXT NOT NULL REFERENCES suppliers(id),
  solicitation_id TEXT REFERENCES solicitations(id),
  opportunity_id TEXT REFERENCES opportunities(id),
  item TEXT NOT NULL,
  quantity TEXT,
  unit_price_cents INTEGER,
  freight_cents INTEGER,
  currency TEXT NOT NULL DEFAULT 'USD',
  valid_until TEXT,
  evidence_id TEXT REFERENCES evidence(id),
  is_test INTEGER NOT NULL DEFAULT 0 CHECK (is_test IN (0,1)),
  created_at TEXT NOT NULL
);

CREATE TABLE permissions (
  id TEXT PRIMARY KEY,
  key TEXT UNIQUE,
  effect TEXT NOT NULL CHECK (effect IN ('allow','deny')),
  granted_action TEXT NOT NULL,
  scope_json TEXT NOT NULL DEFAULT '{}',
  recipient TEXT,
  approved_materials_json TEXT NOT NULL DEFAULT '[]',
  max_exposure_cents INTEGER NOT NULL DEFAULT 0 CHECK (max_exposure_cents >= 0),
  granted_at TEXT NOT NULL,
  expires_at TEXT,
  revoked_at TEXT,
  revocation_reason TEXT,
  evidence TEXT NOT NULL,
  source TEXT NOT NULL CHECK (source = 'principal'),
  single_use INTEGER NOT NULL DEFAULT 0 CHECK (single_use IN (0,1)),
  used_at TEXT,
  approval_id TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX idx_perm_action ON permissions(granted_action);
CREATE TRIGGER trg_perm_no_delete BEFORE DELETE ON permissions
BEGIN SELECT RAISE(ABORT, 'permissions are never deleted; revoke instead'); END;
CREATE TRIGGER trg_perm_immutable BEFORE UPDATE ON permissions
WHEN NEW.effect IS NOT OLD.effect OR NEW.granted_action IS NOT OLD.granted_action OR NEW.scope_json IS NOT OLD.scope_json
  OR NEW.recipient IS NOT OLD.recipient OR NEW.approved_materials_json IS NOT OLD.approved_materials_json
  OR NEW.max_exposure_cents IS NOT OLD.max_exposure_cents OR NEW.granted_at IS NOT OLD.granted_at
  OR NEW.expires_at IS NOT OLD.expires_at OR NEW.source IS NOT OLD.source OR NEW.evidence IS NOT OLD.evidence
  OR NEW.single_use IS NOT OLD.single_use OR (OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS NOT OLD.revoked_at)
BEGIN SELECT RAISE(ABORT, 'permissions are immutable except revocation/use marking; grant a new permission instead'); END;

CREATE TABLE approvals (
  id TEXT PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  title TEXT NOT NULL,
  action_type TEXT,
  exact_action TEXT NOT NULL,
  recipient TEXT,
  materials_path TEXT,
  materials_sha256 TEXT,
  expected_benefit TEXT,
  exposure TEXT,
  exposure_cents INTEGER NOT NULL DEFAULT 0,
  risks TEXT,
  deadline TEXT,
  execution_steps TEXT,
  opportunity_id TEXT REFERENCES opportunities(id),
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected','modified','executed','expired','withdrawn')),
  decided_at TEXT,
  decision_note TEXT,
  permission_id TEXT REFERENCES permissions(id),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX idx_approvals_status ON approvals(status, deadline);

CREATE TABLE external_actions (
  id TEXT PRIMARY KEY,
  idempotency_key TEXT NOT NULL UNIQUE,
  action_type TEXT NOT NULL,
  recipient TEXT,
  payload_hash TEXT NOT NULL,
  exposure_cents INTEGER NOT NULL DEFAULT 0,
  state TEXT NOT NULL CHECK (state IN ('PREPARED','AUTHORIZED','DENIED','IN_FLIGHT','CONFIRMED','FAILED','NEEDS_VERIFICATION')),
  permission_id TEXT REFERENCES permissions(id),
  denial_reason TEXT,
  failure_reason TEXT,
  retry_count INTEGER NOT NULL DEFAULT 0,
  max_retries INTEGER NOT NULL DEFAULT 2,
  execution_id TEXT,
  task_id TEXT,
  evidence_id TEXT REFERENCES evidence(id),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  attempted_at TEXT,
  completed_at TEXT
);
CREATE TABLE external_action_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  action_id TEXT NOT NULL REFERENCES external_actions(id),
  from_state TEXT,
  to_state TEXT NOT NULL,
  note TEXT,
  at TEXT NOT NULL
);
CREATE TRIGGER trg_xa_events_append_only BEFORE UPDATE ON external_action_events
BEGIN SELECT RAISE(ABORT, 'external_action_events is append-only'); END;
CREATE TRIGGER trg_xa_no_delete BEFORE DELETE ON external_actions
BEGIN SELECT RAISE(ABORT, 'external_actions are never deleted'); END;

CREATE TABLE communications (
  id TEXT PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  opportunity_id TEXT REFERENCES opportunities(id),
  contact_id TEXT REFERENCES contacts(id),
  direction TEXT NOT NULL CHECK (direction IN ('inbound','outbound')),
  channel TEXT NOT NULL DEFAULT 'email',
  counterparty TEXT,
  subject TEXT,
  status TEXT NOT NULL CHECK (status IN ('draft','approval_required','authorized','sent','received','failed','cancelled')),
  occurred_at TEXT,
  external_action_id TEXT REFERENCES external_actions(id),
  evidence_id TEXT REFERENCES evidence(id),
  is_test INTEGER NOT NULL DEFAULT 0 CHECK (is_test IN (0,1)),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX idx_comm_opp ON communications(opportunity_id, occurred_at);
CREATE TRIGGER trg_comm_sent_requires_evidence_ins BEFORE INSERT ON communications
WHEN NEW.status IN ('sent','received') AND NEW.evidence_id IS NULL
BEGIN SELECT RAISE(ABORT, 'sent/received communication requires evidence_id'); END;
CREATE TRIGGER trg_comm_sent_requires_evidence_upd BEFORE UPDATE OF status, evidence_id ON communications
WHEN NEW.status IN ('sent','received') AND NEW.evidence_id IS NULL
BEGIN SELECT RAISE(ABORT, 'sent/received communication requires evidence_id'); END;

CREATE TABLE customers (
  id TEXT PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  organization_id TEXT REFERENCES organizations(id),
  name TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','inactive')),
  is_test INTEGER NOT NULL DEFAULT 0 CHECK (is_test IN (0,1)),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE agreements (
  id TEXT PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  opportunity_id TEXT REFERENCES opportunities(id),
  customer_id TEXT REFERENCES customers(id),
  counterparty TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('employment_offer','contract','purchase_order','teaming','nda','subcontract','consulting','other')),
  status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','sent','executed','terminated','expired')),
  executed_at TEXT,
  value_cents INTEGER,
  ceiling_cents INTEGER,               -- informational; NEVER cash
  currency TEXT NOT NULL DEFAULT 'USD',
  recurrence TEXT NOT NULL DEFAULT 'none' CHECK (recurrence IN ('none','monthly','quarterly','annual')),
  recurrence_amount_cents INTEGER,
  start_date TEXT,
  end_date TEXT,
  evidence_id TEXT REFERENCES evidence(id),
  is_test INTEGER NOT NULL DEFAULT 0 CHECK (is_test IN (0,1)),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  CHECK (recurrence = 'none' OR recurrence_amount_cents IS NOT NULL)
);
CREATE TRIGGER trg_agreement_exec_requires_evidence_ins BEFORE INSERT ON agreements
WHEN NEW.status = 'executed' AND NEW.evidence_id IS NULL
BEGIN SELECT RAISE(ABORT, 'executed agreement requires evidence_id'); END;
CREATE TRIGGER trg_agreement_exec_requires_evidence_upd BEFORE UPDATE OF status, evidence_id ON agreements
WHEN NEW.status = 'executed' AND NEW.evidence_id IS NULL
BEGIN SELECT RAISE(ABORT, 'executed agreement requires evidence_id'); END;

CREATE TABLE deliverables (
  id TEXT PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  opportunity_id TEXT REFERENCES opportunities(id),
  agreement_id TEXT REFERENCES agreements(id),
  title TEXT NOT NULL,
  due_at TEXT,
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','in_progress','delivered','accepted','rejected')),
  triggers_payment INTEGER NOT NULL DEFAULT 0 CHECK (triggers_payment IN (0,1)),
  delivered_at TEXT,
  evidence_id TEXT REFERENCES evidence(id),
  is_test INTEGER NOT NULL DEFAULT 0 CHECK (is_test IN (0,1)),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE invoices (
  id TEXT PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  invoice_number TEXT NOT NULL UNIQUE,
  customer_id TEXT REFERENCES customers(id),
  opportunity_id TEXT REFERENCES opportunities(id),
  agreement_id TEXT REFERENCES agreements(id),
  counterparty TEXT NOT NULL,
  issued_at TEXT NOT NULL,
  due_at TEXT,
  amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
  currency TEXT NOT NULL DEFAULT 'USD',
  status TEXT NOT NULL DEFAULT 'issued' CHECK (status IN ('draft','issued','partially_paid','paid','void','written_off')),
  evidence_id TEXT REFERENCES evidence(id),
  is_test INTEGER NOT NULL DEFAULT 0 CHECK (is_test IN (0,1)),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE ledger_entries (
  id TEXT PRIMARY KEY,
  key TEXT UNIQUE,
  kind TEXT NOT NULL CHECK (kind IN ('gross_business_revenue','business_expense','employment_compensation','owner_distribution',
      'customer_deposit','receivable','confirmed_future_payment','verified_saving','refund_reimbursement','capital_exposure',
      'speculative_pipeline','internal_transfer','loan_proceeds')),
  amount_cents INTEGER NOT NULL,
  currency TEXT NOT NULL DEFAULT 'USD',
  occurred_at TEXT NOT NULL,
  settlement_status TEXT NOT NULL CHECK (settlement_status IN ('pending','settled','failed','reversed')),
  settled_at TEXT,
  counterparty TEXT,
  description TEXT,
  source_type TEXT NOT NULL DEFAULT 'manual',
  source_id TEXT,
  attributable_source TEXT,
  opportunity_id TEXT REFERENCES opportunities(id),
  agreement_id TEXT REFERENCES agreements(id),
  evidence_id TEXT REFERENCES evidence(id),
  basis TEXT NOT NULL DEFAULT 'UNKNOWN' CHECK (basis IN ('VERIFIED','OBSERVED','ESTIMATED','SPECULATIVE','UNKNOWN')),
  recurring INTEGER NOT NULL DEFAULT 0 CHECK (recurring IN (0,1)),
  external_ref TEXT UNIQUE,
  fingerprint TEXT NOT NULL,
  reverses_id TEXT REFERENCES ledger_entries(id),
  is_test INTEGER NOT NULL DEFAULT 0 CHECK (is_test IN (0,1)),
  created_at TEXT NOT NULL,
  CHECK ((reverses_id IS NULL AND amount_cents > 0) OR (reverses_id IS NOT NULL AND amount_cents < 0))
);
CREATE UNIQUE INDEX ux_ledger_fingerprint ON ledger_entries(fingerprint) WHERE external_ref IS NULL AND reverses_id IS NULL;
CREATE UNIQUE INDEX ux_ledger_one_reversal ON ledger_entries(reverses_id) WHERE reverses_id IS NOT NULL;
CREATE INDEX idx_ledger_kind ON ledger_entries(kind, settlement_status, settled_at);
CREATE INDEX idx_ledger_opp ON ledger_entries(opportunity_id);
CREATE TABLE ledger_entry_history (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  entry_id TEXT NOT NULL,
  old_settlement_status TEXT,
  new_settlement_status TEXT,
  old_evidence_id TEXT,
  new_evidence_id TEXT,
  changed_at TEXT NOT NULL
);
CREATE TRIGGER trg_ledger_no_delete BEFORE DELETE ON ledger_entries
BEGIN SELECT RAISE(ABORT, 'ledger is append-only; post a reversing entry'); END;
CREATE TRIGGER trg_ledger_immutable BEFORE UPDATE ON ledger_entries
WHEN NEW.kind IS NOT OLD.kind OR NEW.amount_cents IS NOT OLD.amount_cents OR NEW.currency IS NOT OLD.currency
  OR NEW.occurred_at IS NOT OLD.occurred_at OR NEW.fingerprint IS NOT OLD.fingerprint OR NEW.external_ref IS NOT OLD.external_ref
  OR NEW.reverses_id IS NOT OLD.reverses_id OR NEW.is_test IS NOT OLD.is_test OR NEW.recurring IS NOT OLD.recurring
BEGIN SELECT RAISE(ABORT, 'ledger amounts/kinds are immutable; post a reversing entry'); END;
CREATE TRIGGER trg_ledger_history AFTER UPDATE ON ledger_entries
BEGIN
  INSERT INTO ledger_entry_history(entry_id, old_settlement_status, new_settlement_status, old_evidence_id, new_evidence_id, changed_at)
  VALUES (OLD.id, OLD.settlement_status, NEW.settlement_status, OLD.evidence_id, NEW.evidence_id, strftime('%Y-%m-%dT%H:%M:%SZ','now'));
END;
CREATE TRIGGER trg_ledger_hist_append_only BEFORE UPDATE ON ledger_entry_history
BEGIN SELECT RAISE(ABORT, 'ledger_entry_history is append-only'); END;

CREATE TABLE payments (
  id TEXT PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  invoice_id TEXT REFERENCES invoices(id),
  ledger_entry_id TEXT NOT NULL UNIQUE REFERENCES ledger_entries(id),
  external_ref TEXT UNIQUE,
  kind TEXT NOT NULL DEFAULT 'gross_business_revenue' CHECK (kind IN ('gross_business_revenue','employment_compensation','customer_deposit','refund_reimbursement')),
  amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
  currency TEXT NOT NULL DEFAULT 'USD',
  received_at TEXT NOT NULL,
  settlement_status TEXT NOT NULL CHECK (settlement_status IN ('pending','settled','failed','reversed')),
  method TEXT,
  payer TEXT,
  evidence_id TEXT REFERENCES evidence(id),
  is_test INTEGER NOT NULL DEFAULT 0 CHECK (is_test IN (0,1)),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE expenses (
  id TEXT PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  opportunity_id TEXT REFERENCES opportunities(id),
  ledger_entry_id TEXT NOT NULL UNIQUE REFERENCES ledger_entries(id),
  vendor TEXT,
  category TEXT,
  amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
  currency TEXT NOT NULL DEFAULT 'USD',
  incurred_at TEXT NOT NULL,
  recurring INTEGER NOT NULL DEFAULT 0 CHECK (recurring IN (0,1)),
  acquisition_cost INTEGER NOT NULL DEFAULT 0 CHECK (acquisition_cost IN (0,1)),
  evidence_id TEXT REFERENCES evidence(id),
  is_test INTEGER NOT NULL DEFAULT 0 CHECK (is_test IN (0,1)),
  created_at TEXT NOT NULL
);

CREATE TABLE financial_recoveries (
  id TEXT PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  kind TEXT NOT NULL CHECK (kind IN ('unclaimed_property','reimbursement','refund','unpaid_compensation','benefit','grant','saving','other')),
  counterparty TEXT,
  description TEXT,
  claimed_amount_cents INTEGER,
  currency TEXT NOT NULL DEFAULT 'USD',
  status TEXT NOT NULL DEFAULT 'identified' CHECK (status IN ('identified','claim_prepared','claim_submitted','approved','received','denied','abandoned')),
  received_ledger_entry_id TEXT REFERENCES ledger_entries(id),
  evidence_id TEXT REFERENCES evidence(id),
  is_test INTEGER NOT NULL DEFAULT 0 CHECK (is_test IN (0,1)),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE tasks (
  id TEXT PRIMARY KEY,
  key TEXT UNIQUE,
  opportunity_id TEXT REFERENCES opportunities(id),
  action TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'immediate' CHECK (kind IN ('immediate','recurring','deadline','event','approval_dependent','human_dependent')),
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','in_progress','blocked','failed','deferred','completed','cancelled')),
  priority INTEGER NOT NULL DEFAULT 50,
  due_at TEXT,
  requires_authorization TEXT,
  expected_impact_cents INTEGER,
  expected_impact_note TEXT,
  personal_minutes INTEGER,
  completion_conditions TEXT NOT NULL,
  evidence_ref TEXT REFERENCES evidence(id),
  retry_count INTEGER NOT NULL DEFAULT 0,
  max_retries INTEGER NOT NULL DEFAULT 3,
  failure_reason TEXT,
  execution_id TEXT,
  payment_trigger INTEGER NOT NULL DEFAULT 0 CHECK (payment_trigger IN (0,1)),
  recurrence TEXT,
  dedupe_key TEXT UNIQUE,
  is_test INTEGER NOT NULL DEFAULT 0 CHECK (is_test IN (0,1)),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  completed_at TEXT,
  CHECK (retry_count <= max_retries + 1)
);
CREATE INDEX idx_tasks_status_due ON tasks(status, due_at);
CREATE TRIGGER trg_task_complete_requires_evidence BEFORE UPDATE OF status ON tasks
WHEN NEW.status = 'completed' AND NEW.evidence_ref IS NULL
BEGIN SELECT RAISE(ABORT, 'completed task requires evidence_ref'); END;
CREATE TRIGGER trg_task_complete_requires_evidence_ins BEFORE INSERT ON tasks
WHEN NEW.status = 'completed' AND NEW.evidence_ref IS NULL
BEGIN SELECT RAISE(ABORT, 'completed task requires evidence_ref'); END;

CREATE TABLE followups (
  id TEXT PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  opportunity_id TEXT REFERENCES opportunities(id),
  due_at TEXT NOT NULL,
  action TEXT NOT NULL,
  channel TEXT,
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','done','cancelled')),
  done_at TEXT,
  evidence_id TEXT REFERENCES evidence(id),
  is_test INTEGER NOT NULL DEFAULT 0 CHECK (is_test IN (0,1)),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX idx_followups_due ON followups(status, due_at);

CREATE TABLE experiments (
  id TEXT PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  channel TEXT NOT NULL,
  dimension TEXT NOT NULL DEFAULT 'other' CHECK (dimension IN ('industry','customer_segment','offer','pricing','sales_channel',
      'acquisition_source','proposal_format','employment_positioning','fulfillment_method','other')),
  hypothesis TEXT NOT NULL,
  intervention TEXT NOT NULL,
  start_date TEXT,
  sample_size INTEGER,
  evaluation_period_days INTEGER,
  cost_cents INTEGER,
  conversions INTEGER,
  collected_cents INTEGER,
  status TEXT NOT NULL DEFAULT 'planned' CHECK (status IN ('planned','running','evaluating','succeeded','failed','inconclusive','stopped')),
  decision TEXT,
  next_experiment TEXT,
  signature TEXT NOT NULL,
  is_test INTEGER NOT NULL DEFAULT 0 CHECK (is_test IN (0,1)),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE financial_targets (
  id TEXT PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  label TEXT NOT NULL,
  metric TEXT NOT NULL CHECK (metric IN ('cumulative_collected','monthly_run_rate','annual_net_income')),
  target_cents INTEGER NOT NULL CHECK (target_cents > 0),
  currency TEXT NOT NULL DEFAULT 'USD',
  baseline_at TEXT NOT NULL,
  due_at TEXT,
  source TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TRIGGER trg_targets_immutable BEFORE UPDATE ON financial_targets
BEGIN SELECT RAISE(ABORT, 'financial targets and baselines are immutable'); END;
CREATE TRIGGER trg_targets_no_delete BEFORE DELETE ON financial_targets
BEGIN SELECT RAISE(ABORT, 'financial targets are never deleted'); END;
CREATE TABLE target_reviews (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  target_id TEXT NOT NULL REFERENCES financial_targets(id),
  reviewed_at TEXT NOT NULL,
  actual_cents INTEGER NOT NULL,
  shortfall_cents INTEGER NOT NULL,
  principal_cause TEXT,
  corrective_action TEXT,
  revised_forecast TEXT
);
CREATE TRIGGER trg_target_reviews_append_only BEFORE UPDATE ON target_reviews
BEGIN SELECT RAISE(ABORT, 'target_reviews is append-only'); END;

CREATE TABLE execution_runs (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  windows TEXT,
  trigger TEXT NOT NULL CHECK (trigger IN ('manual','scheduled','session','catch_up','test')),
  started_at TEXT NOT NULL,
  finished_at TEXT,
  status TEXT NOT NULL CHECK (status IN ('running','succeeded','failed','interrupted','partial')),
  plan_json TEXT,
  summary_json TEXT,
  error TEXT,
  log_path TEXT,
  resumed_from TEXT REFERENCES execution_runs(id)
);
CREATE INDEX idx_runs_status ON execution_runs(status, finished_at);

CREATE TABLE checkpoints (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  execution_id TEXT,
  kind TEXT NOT NULL DEFAULT 'run' CHECK (kind IN ('run','session')),
  state_json TEXT NOT NULL,
  note TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX idx_checkpoints_exec ON checkpoints(execution_id, id);

CREATE TABLE run_lock (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  owner TEXT,
  execution_id TEXT,
  acquired_at TEXT,
  heartbeat_at TEXT,
  stale_after_seconds INTEGER NOT NULL DEFAULT 900
);
INSERT INTO run_lock(id, owner) VALUES (1, NULL);

CREATE TABLE scheduled_jobs (
  name TEXT PRIMARY KEY,
  purpose TEXT NOT NULL,
  mechanism TEXT NOT NULL,
  cron TEXT NOT NULL,
  timezone TEXT NOT NULL DEFAULT 'America/Los_Angeles',
  window_hour INTEGER,
  command TEXT NOT NULL,
  required_runtime TEXT,
  required_permissions TEXT,
  expected_cost TEXT,
  log_path TEXT,
  stop_command TEXT,
  recovery TEXT,
  status TEXT NOT NULL DEFAULT 'CONFIGURED' CHECK (status IN ('CONFIGURED','MANUALLY_TESTED','SCHEDULED',
      'VERIFIED_SCHEDULED_EXECUTION','FAILED','UNAVAILABLE')),
  external_schedule_ref TEXT,
  scheduled_since TEXT,
  enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1)),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE job_heartbeats (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_name TEXT NOT NULL REFERENCES scheduled_jobs(name),
  execution_id TEXT REFERENCES execution_runs(id),
  trigger TEXT NOT NULL CHECK (trigger IN ('manual','scheduled','catch_up','session','test')),
  window_due_at TEXT,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  status TEXT NOT NULL CHECK (status IN ('succeeded','failed')),
  detail TEXT
);
CREATE INDEX idx_heartbeats_job ON job_heartbeats(job_name, window_due_at);
CREATE TRIGGER trg_heartbeats_append_only BEFORE UPDATE ON job_heartbeats
BEGIN SELECT RAISE(ABORT, 'job_heartbeats is append-only'); END;

CREATE TABLE execution_errors (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  execution_id TEXT,
  job_name TEXT,
  task_id TEXT,
  occurred_at TEXT NOT NULL,
  error_type TEXT NOT NULL,
  message TEXT NOT NULL,
  traceback TEXT,
  resolved_at TEXT
);

CREATE TABLE audit_findings (
  id TEXT PRIMARY KEY,
  fingerprint TEXT NOT NULL,
  category TEXT NOT NULL,
  severity TEXT NOT NULL CHECK (severity IN ('critical','high','medium','low')),
  entity_type TEXT,
  entity_id TEXT,
  description TEXT NOT NULL,
  required_action TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','corrected','accepted','dismissed')),
  bypass_attempt INTEGER NOT NULL DEFAULT 0 CHECK (bypass_attempt IN (0,1)),
  occurrences INTEGER NOT NULL DEFAULT 1,
  detected_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  detected_by TEXT,
  resolved_at TEXT,
  resolution_note TEXT,
  resolution_evidence_id TEXT REFERENCES evidence(id)
);
CREATE UNIQUE INDEX ux_findings_open ON audit_findings(fingerprint) WHERE status = 'open';
CREATE INDEX idx_findings_status ON audit_findings(status, severity);

CREATE TABLE alerts (
  id TEXT PRIMARY KEY,
  fingerprint TEXT NOT NULL,
  kind TEXT NOT NULL,
  severity TEXT NOT NULL CHECK (severity IN ('critical','high','medium','low')),
  entity_type TEXT,
  entity_id TEXT,
  message TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','resolved','acknowledged')),
  first_seen_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  resolved_at TEXT
);
CREATE UNIQUE INDEX ux_alerts_open ON alerts(fingerprint) WHERE status = 'open';

CREATE TABLE backups (
  id TEXT PRIMARY KEY,
  path TEXT NOT NULL,
  zip_sha256 TEXT NOT NULL,
  db_sha256 TEXT NOT NULL,
  created_at TEXT NOT NULL,
  verified_at TEXT,
  verify_ok INTEGER CHECK (verify_ok IS NULL OR verify_ok IN (0,1)),
  verify_note TEXT,
  offsite_ref TEXT,
  offsite_recorded_at TEXT
);

CREATE TABLE credential_status (
  name TEXT PRIMARY KEY,
  description TEXT,
  expires_at TEXT,
  last_checked_at TEXT,
  status TEXT NOT NULL DEFAULT 'UNKNOWN' CHECK (status IN ('OK','EXPIRING','EXPIRED','FAILED','UNKNOWN')),
  note TEXT,
  updated_at TEXT NOT NULL
);

CREATE TABLE metrics_snapshots (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  taken_at TEXT NOT NULL,
  execution_id TEXT,
  metrics_json TEXT NOT NULL
);

-- Hard guard: test rows can never enter a production database.
CREATE TRIGGER trg_prod_guard_ledger BEFORE INSERT ON ledger_entries
WHEN NEW.is_test = 1 AND (SELECT value FROM meta WHERE key = 'environment') = 'production'
BEGIN SELECT RAISE(ABORT, 'test data cannot be written to a production database'); END;
CREATE TRIGGER trg_prod_guard_opps BEFORE INSERT ON opportunities
WHEN NEW.is_test = 1 AND (SELECT value FROM meta WHERE key = 'environment') = 'production'
BEGIN SELECT RAISE(ABORT, 'test data cannot be written to a production database'); END;
CREATE TRIGGER trg_prod_guard_apps BEFORE INSERT ON applications
WHEN NEW.is_test = 1 AND (SELECT value FROM meta WHERE key = 'environment') = 'production'
BEGIN SELECT RAISE(ABORT, 'test data cannot be written to a production database'); END;
CREATE TRIGGER trg_prod_guard_payments BEFORE INSERT ON payments
WHEN NEW.is_test = 1 AND (SELECT value FROM meta WHERE key = 'environment') = 'production'
BEGIN SELECT RAISE(ABORT, 'test data cannot be written to a production database'); END;
CREATE TRIGGER trg_prod_guard_invoices BEFORE INSERT ON invoices
WHEN NEW.is_test = 1 AND (SELECT value FROM meta WHERE key = 'environment') = 'production'
BEGIN SELECT RAISE(ABORT, 'test data cannot be written to a production database'); END;
CREATE TRIGGER trg_meta_env_immutable BEFORE UPDATE ON meta
WHEN OLD.key = 'environment' AND NEW.value IS NOT OLD.value
BEGIN SELECT RAISE(ABORT, 'database environment is immutable'); END;
