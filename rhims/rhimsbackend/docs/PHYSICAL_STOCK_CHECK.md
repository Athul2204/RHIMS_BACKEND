# Physical stock check (H9)

**Nurses have no ward stock.** Every item a nurse gives or uses comes from the **central pharmacy** through the system: medicine doses deduct a
batch when the dose is recorded; supplies are recorded against the patient. A nurse who needs more asks the pharmacy (and can raise it as a
*Stock Shortage* from the task).

## How often
- **Weekly:** controlled drugs — count against the Controlled Drugs register (two people).
- **Monthly:** every medicine, supply and general-item batch with stock — count the shelf, compare with **Stock & Batches** / **Supplies**.
- **After any reconciliation mismatch** that mentions a batch.

## How
1. Open Pharmacy → Stock & Batches (or Supplies). Count the shelf batch by batch.
2. Where the count differs, record the adjustment through the normal stock screen with a reason (it is audited).
3. Press **Run now** on Reconciliation → *Stock*.

## How reconciliation helps
The nightly **Stock** run compares every deduction on a bill line with its stock log, every return with its log, and checks that no batch is
negative or has more allocated than it holds. A shelf count that differs from the system, **without** a reconciliation problem, means stock moved
outside the system (breakage, theft, an unrecorded issue): investigate the shelf, not the software. A reconciliation problem means the records
disagree with each other: open the linked bill or line.

*Known issue:* a "void → return to stock" currently shows as `return_missing` although the stock really was returned (see RELEASE_NOTES, issue 1).
