# Pharmacist guide

Menu: **Dashboard · Prescriptions · Medicines · Stock & Batches · Supplies · General Items · Bills · Treatment Bills · Procedure Kits · Stay Service
Charges · Stay Bills · Discharges · Collect Payment · Change Due · Credit Accounts · Late Entries · Controlled Drugs · Stock Shortages ·
Reconciliation · Monthly Report**.

## Collect Payment
Only the pharmacy collects bill payments (reception never does). Part payments are allowed; a payment cannot exceed the balance. Paying a
prescribed-medicines bill dispenses the stock. A refund inside **5 minutes** of the bill being created is immediate; after that it becomes a
request a manager decides. Cash over the amount creates a **change due**.

## Reconciliation (new)
Three checks run every night and are shown here: **Stock**, **Payments**, **Data checks**. Each card shows a badge (✓ Clean / ▲ Mismatch /
✕ Failed to run), when it last ran, how many problems, and a table of problems with a link to the bill, receipt or page. **Run now** re-runs it.
A mismatch from the nightly job also rings the bell. Nothing is changed by a check — fix the cause, then run again.

## Stock
Batches without a price ("price pending") cannot be used on a patient until priced. The department-issue screen may still issue price-pending stock.
Do a physical stock check as described in `PHYSICAL_STOCK_CHECK.md`.

## Alerts (bell)
Stock shortages, controlled-drug entries and voids, nightly job failures (they open the page that shows the job) and reconciliation alerts
(they open Reconciliation).


## Prescriptions list (changed)
- Opens on **Pending**: prescriptions nothing has been billed for. Stay patients' prescriptions always show; outpatient ones only for the last 7 days. Use the view menu for **Billed, unpaid**, **Dispensed** or **All**.
- The date filter is the **prescription's own date** (empty by default; **Today** sets it). A prescription written on day 3 of a stay shows on day 3.
- **Billed, unpaid** means a bill exists but is not paid — the medicines are not dispensed yet. If you cancel a bill, the prescription goes back to Pending and can be edited by the doctor again.
- Stay patients show a badge with the stay number and room/bed.
