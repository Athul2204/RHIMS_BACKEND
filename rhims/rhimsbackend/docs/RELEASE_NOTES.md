# Release notes — Tasks 1–5 (status owner, lab bills, prescription locks, pharmacy queue, nursing instructions)

- **Fixed:** a lab update no longer overwrites the status of an observed / admitted / discharging / completed / cancelled patient. New command `repair_stay_status` repairs rows already damaged.
- **Changed:** "Mark Complete" for a patient with an active stay goes to the stay's Discharge tab.
- **Fixed:** lab requests raised from the Orders tab (incl. repeat tests) now get a bill; one shared function for all routes. A delivered lab request without a bill blocks discharge.
- **New:** billed prescriptions are locked against item changes; cancelling the bill unlocks. No prescriptions on completed / cancelled consultations.
- **Fixed:** the pharmacy queue filters by the prescription date (day-3 prescriptions of a stay now show), defaults to Pending, shows a room/bed badge, and no longer opens on yesterday before 5:30 am. New status label "Billed, unpaid".
- **New:** manual nursing instructions (doctor writes, nurse logs entries). Command `retire_instruction_tasks` cleans old instruction tasks.
- **Fixed:** pharmacist pages no longer open on yesterday's date before 5:30 am (shared `utils/dates.js`).
- **Removed:** `lab/signals.py` (never registered, dead code).
- **Not included:** Task 6 (prescription vs ward medicine label) is on hold.
- **API change to note:** `prescription_status` value `PARTIALLY_DISPENSED` is now `BILLED_UNPAID`.
- **Migration:** `clinical.0009` (additive).

# Release notes — Stage 9 (alerts, charts, hardening, release readiness)

Covers everything since Stage 0 for this release; the Stage 9 changes are first.

## Stage 9 — what changed
**Bug fixes (D27).** `POST pharmacist/supplies/items/<id>/use/` locked batches in a different order from the bedside deduction and read stock before
locking (it could oversell and log the wrong quantity). `PharmacyBill.finalize_dispense` read batch quantity without a lock, so two payments could
both pass the check (the second ended in a raw database error). Both now lock first, in one agreed order, re-check, and use a guarded update.
Error texts and response shapes are unchanged.

**New**
- Nightly **reconciliation** (stock · payments · data checks): command `run_daily_reconciliation`, pages for pharmacist and manager, in-app alerts.
  `check_data_integrity` for the command line. `seed_demo_data` for staging (refuses on production).
- **Vitals trend chart** (plain SVG, no new library) on the doctor stay page and the nurse chart.
- **Alerts**: one abnormal-vitals alert per patient from the latest reading; new overdue-vitals alert; stable keys; the bell remembers dismissals per
  user (24 h) and shows a count.
- **Exception Report** for managers (+ CSV).
- Indexes: `Payment(branch, collected_at)` and `PharmacyBill(branch, created_at)` (collections and manager reports no longer scan the whole table;
  measured 33 ms → 0.9 ms and 17 ms → 0.1 ms on 200k / 100k rows). Fewer queries on the nurse task list, the chart and the waiver list.
- Docs: user guides, operations, rollback, UAT script, security review.

**Nothing removed or renamed:** no existing URL, response shape or model field changed. The alerts response keeps `{"alerts": [...]}`; each alert gained a `key`.

## New settings / flags
None. Existing flags are unchanged: `NURSE_ADMINISTRATION_BILLING_ENABLED`, `STAY_DAILY_BILLING_ENABLED`, `REFUND_WINDOW_MINUTES` (5),
`NURSE_TASK_OVERDUE_GRACE_MINUTES` (30), `ORDER_TASK_HORIZON_HOURS` (24). Test-only: `rhimsbackend/settings_test.py` (fast password hashing).

## New cron line (add it on PythonAnywhere / cron)
`30 0 * * *  python manage.py run_daily_reconciliation` — after `extend_order_tasks` (00:05), `generate_daily_nursing_charges` (00:10),
`generate_interim_bills` (00:15). Run it once by hand before relying on it.

## New migrations
`clinical 0008` (alert kinds — choices only) · `pharmacist 0013` (ReconciliationRun) · `pharmacist 0014` (two indexes). Reverse commands in `ROLLBACK.md`.

## Known issues — found, deliberately NOT fixed (each needs your approval)
1. ~~A "void → return to stock" is reported as a STOCK mismatch every night.~~ **FIXED in the merged build.** `bedside.void_line` now saves
   `return_stock_log` (for medicine lines only — a bare add to `update_fields` would crash voids of supply and procedure lines, which have no such field).
   Test: `test_stage9_uat.KnownBugs.test_FIXED_a_return_to_stock_void_leaves_the_stock_reconciliation_clean`.
2. **Cross-branch read:** `GET payments/reconcile/` and `GET credit/reports/reconcile/` are not branch-scoped (`expectedFailure` test).
3. **`allocated_quantity` is not released when a bill is paid** — available stock reads low; may surface as `allocated_above_quantity`.
4. **Admin can decide refunds and write off change due** (the rule says managers only).
5. `GET pharmacist/stay-bills/stays/` costs ~5 queries per stay (capped at 200 stays).
See `SECURITY_REVIEW.md` for detail.

## Not in this release
**Stage 8B** — ward / room / bed allocation, bed transfer, Room Bill. It is not in this repository; UAT steps B01–B02 are BLOCKED.

## Verification status
- Backend: full suite on **MariaDB 10.11**; run it once on **real MySQL** before release (the Dealer tests and the engine-specific tests run there).
- Frontend: syntax-checked with esbuild and the chart geometry / alert logic unit-checked in Node; **not run in a browser** — see the UAT script U14–U16.
