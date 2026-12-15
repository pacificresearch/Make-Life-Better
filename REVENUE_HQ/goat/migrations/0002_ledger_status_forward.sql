-- Settlement status only moves forward. The ledger API already enforces this; the trigger makes the
-- database refuse it too, so a direct UPDATE cannot turn a settled or reversed entry back into another state.
-- Allowed: pending -> settled | failed | reversed;  settled | failed -> reversed.
CREATE TRIGGER trg_ledger_status_forward BEFORE UPDATE OF settlement_status ON ledger_entries
WHEN NEW.settlement_status IS NOT OLD.settlement_status
 AND NOT ((OLD.settlement_status = 'pending' AND NEW.settlement_status IN ('settled','failed','reversed'))
       OR (OLD.settlement_status IN ('settled','failed') AND NEW.settlement_status = 'reversed'))
BEGIN SELECT RAISE(ABORT, 'ledger settlement status only moves forward: pending -> settled/failed -> reversed'); END;
