# Stage 9 — Security review

Everything here is backed by a test in `pharmacist/test_stage9_security.py` or `pharmacist/test_stage9_audit.py`. Each test was
also mutation-checked (a price key injected, a permission widened, branch scoping removed — the test failed every time).

## Result
| Area | Result |
|---|---|
| A. Nurse price sweep | 19 endpoints under `/api/nurse/` + the clinical endpoints a nurse may use answer 200; **no** key containing `mrp, mop, cost, price, unit_charge, item_total, gst, total_amount, balance` in any of them, nor in the responses of the nurse write actions. The allow-list is empty — no exception needed. |
| B. Permission matrix | 24 endpoints × 7 roles + anonymous (payments, settle, deposit, apply/refund deposit, cancel-refund, refund decision, waiver, credit, change due, discharge board, reconciliation, exception report). Matches the rules below. |
| C. Refund window | 4:59 refunds at once; 5:01 only creates a request. Body fields, headers and query parameters cannot widen it; paying late does not restart it. The window runs from `PharmacyBill.created_at` on the server clock. |
| D. Change-due data | `change_due`, `amount_received`, `amount_to_return` appear in **no** receipt / bill / stay-bill document endpoint (R15). The pay response shows `change_due` by design (cashier's screen). |
| E. Branch scoping | 35 list/detail endpoints: a user of branch B never gets 200 with branch A data. The one exception (finding 1) is **FIXED in Stage 10 commit 1**. |
| Audit coverage | 28 actions performed through the API; every one leaves an `AuditLog` row naming the person who acted. **No gaps.** |

## Rules verified
- Reception never collects a bill payment (`payments/pay`, `settle`, credit `pay` → 403 for receptionists).
- A requester cannot decide their own refund request, credit request or waiver (`self_approval`, 403).
- Only a manager approves / rejects a **waiver** and a **credit** request.

## Findings — reported, NOT fixed (they need your approval, rule R13)
1. ~~**Cross-branch read (real bug).**~~ **FIXED (Stage 10, commit 1).** `GET /api/pharmacist/payments/reconcile/` and `GET /api/pharmacist/credit/reports/reconcile/`
   now run for one branch: the user's own (a `?branch=` from branch staff is ignored); a group admin must pass `?branch=<id>` (missing/unknown -> 400
   `branch_required` / `invalid_branch`); a user with no branch gets 403. Tests: `BranchScopingTests` (the old `expectedFailure` is gone). The
   `reconcile_payments` command takes an optional `--branch <id|code>`; without it, it checks every branch (an operator command, not an API).
2. **Rule mismatch.** The Stage 9 rule says only a manager approves / waives / writes off. In code, **refund decisions, change-due write-off,
   the collections report and the payments reconcile are open to `manager` AND `admin`**; waivers and credit are manager-only. Self-approval is
   still blocked for the admin. Pinned by `test_the_rule_gap_admin_can_decide_refunds_and_write_off`.
3. **`allocated_quantity` is never released when a bill is paid.** It is raised when a bill goes READY and lowered only when a READY bill is
   cancelled; `finalize_dispense` reduces `quantity` but leaves the allocation, so available stock (`quantity − allocated`) reads too low
   (verified: after payment `quantity 6`, `allocated 4`). The nightly STOCK reconciliation will flag `allocated_above_quantity` once enough
   paid bills have piled up. `finalize_dispense` was deliberately left with the same semantics.
4. **Stay list cost per stay.** `GET pharmacist/stay-bills/stays/` builds each row with `account_summary()`, which runs about 5 queries per
   stay. It was not changed (it composes the payment/deposit logic, rule A4). Pinned at ≤ 6 queries per stay by `test_stay_bill_stays_cost_per_stay_is_bounded`.

## Audit coverage table (28 actions)
payment collected · settlement · advance deposit · deposit refunded · deposit applied · cancel + refund inside the window · refund asked after the
window · refund rejected · refund approved · waiver asked · waiver rejected · credit asked · credit approved · credit payment · change due returned
· change due written off · supply used on a patient · department supply issue · dose given (stock deducted) · billed line voided · dose entry undone ·
nursing charge voided · backdate asked · backdate approved · kit created · kit changed · reconciliation run · exception report downloaded.

## Added during the UAT work
5. **"Void → return to stock" is reported as a stock mismatch.** `bedside.void_line` restores the stock and sets `line.return_stock_log` in memory, but
   the final `line.save(update_fields=[...])` omits `return_stock_log`, so the link is lost. Found by the nightly STOCK reconciliation on UAT data.
   Pinned by `test_stage9_uat.KnownBugs`. FIXED in the merged build (saved for medicine lines only).
