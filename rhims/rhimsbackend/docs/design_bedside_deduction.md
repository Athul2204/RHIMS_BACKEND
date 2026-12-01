# Stage 4 — Bedside deduction and treatment-bill lines

## Flow
nurse completes a task (Stage 2/2B safety checks run first)
→ `clinical.services.on_task_completed` (flag `NURSE_ADMINISTRATION_BILLING_ENABLED`)
→ `pharmacist.bedside.bill_completion`
→ `pharmacist.deduction.deduct_stock` (locks, re-checks, FEFO, guarded UPDATE, stock log)
→ line on the patient's **TREATMENT** bill (`bill_kind='TREATMENT'`), totals via `_recalculate_bill_totals`.
Everything happens in the same transaction as the completion. Payment later deducts nothing: the new line tables are
not touched by `finalize_dispense`.

## Rules
- Medicines: `quantity − allocated_quantity` only (stock reserved for a READY bill is never used), oldest expiry first.
- Supplies: ACTIVE, non-expired, priced batches (billable items); non-billable items are logged, never billed.
- PER_UNIT: tablets/capsules = `ceil(dose)` units; every other PER_UNIT form = one piece per dose.
  WHOLE_CONTAINER: first dose opens a `PatientContainer` (one bottle deducted + billed); later doses bill nothing until
  the nurse marks it Finished (or the order is stopped).
- A dose spanning two batches creates one line per batch (unique per completion+batch), each with its own MRP snapshot.
- A treatment bill is created OPEN. When it is no longer OPEN (COMPLETED/PAID/CANCELLED) new work opens a **top-up** bill.
- Locked: a nurse can undo until the bill leaves OPEN; the pharmacist can void while OPEN or COMPLETED; a PAID bill is
  never changed (refund flow = later stage).
- Nurse undo returns stock to the exact batch; a controlled drug is **written off** instead.
- Idempotency: task completions use `client_key` (unique); "Use item" uses `IdempotencyKey`.

## Deadlocks
Fixed at the root in Stage 9 (D27). Every stock-changing path now takes its batch locks in the SAME order — expiry ascending
(no expiry last), then `batch_id` — and re-reads availability only after the locks are held:
* this service (`pharmacist/deduction.py`);
* the pharmacist department-issue view `POST supplies/items/<id>/use/` (`UseStockView`), which used to read stock before
  locking and to lock by `batch_id` only;
* `PharmacyBill.finalize_dispense`, which now locks all of a bill's medicine batch rows (then general-item batch rows) in one
  query in ascending primary key before reading any quantity, and uses a guarded `UPDATE … WHERE quantity >= n` whose
  affected-row count is checked.
Two requests for the same item therefore queue instead of racing. `run_with_deadlock_retry` stays as a safety net for the
request-level callers: InnoDB may still pick a deadlock victim when a request touches several items or bills at once.

## Checking consistency
`python manage.py reconcile_bedside_stock [--branch N]` or `GET /api/pharmacist/stock-reconciliation/`.
