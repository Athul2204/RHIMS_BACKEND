# Operations

## Nightly job chain (cron / PythonAnywhere scheduled tasks)
| Time | Command | Purpose |
|---|---|---|
| 00:05 | `extend_order_tasks` | create the next day's tasks |
| 00:10 | `generate_daily_nursing_charges` | daily nursing lines |
| 00:15 | `generate_interim_bills` | close yesterday's interim bills |
| **00:30** | **`run_daily_reconciliation`** | stock · payments · data checks for every branch (**new**) |

`run_daily_reconciliation` exits non-zero when a check finds a mismatch or cannot run — cron will log it — and raises an alert on the pharmacist's and
manager's bell. Details: `clinical/SCHEDULING.md`. On demand: `python manage.py check_data_integrity [--branch N]` (read-only, exit 1 on a problem).

## Running the tests
    DEBUG=True python manage.py test --settings=rhimsbackend.settings_test --noinput
`settings_test.py` only swaps the password hasher for speed. Tests need a MySQL-compatible server (the same one as `DATABASES`).
Test-only commands: `seed_demo_data` (refuses unless DEBUG or `--staging`, and on a non-empty patient table without `--force`).

## MySQL is required for the real gate
The suite was verified on **MariaDB 10.11**. Run it on the **MySQL version you deploy** before release: three Dealer tests (unique expressions) run
only there; the row-lock tests (D27 concurrency, load tests) need real InnoDB locks. On SQLite, 7 tests that depend on database-expression behaviour
and row locks are skipped by design.

## Reading a reconciliation result
Pharmacy / Manager → **Reconciliation**. ✓ Clean = nothing to do. ▲ Mismatch = open the listed bill / receipt; fix the cause; **Run now**.
✕ Failed to run = a check crashed (see the server log); the other checks still ran.

## Health checks after deploy
`python manage.py check`, `python manage.py makemigrations --check --dry-run` (no changes), `python manage.py migrate --check`.


## Receipt numbers (Stage 10)
Receipts are numbered `<branch code>-<REC|DEP|RFD>-<0001>`. The next number comes from one counter per branch and kind (table `pharmacist_receiptcounter`, model `ReceiptCounter`).
- The counter never restarts by itself, and **changing a branch's code does not reset it**: the text in front changes, the count carries on.
- **There is no reset in the application** — no screen, API, Django-admin page or management command. This is intentional, so a receipt number can never be reused by accident.
- If an administrator genuinely must reset a counter (for example a new financial year decided by the hospital), it is a **manual, deliberate change**: take a database backup,
  make sure no payment is being taken, and set `last_number` for that `branch_id` and `kind` yourself (in a reviewed code change or a one-off SQL statement). Receipts already issued are never edited.
  Because `(branch, receipt_number)` is unique, a reset to a value that was already used makes the next payment fail rather than duplicate a number — pick a new prefix (change the branch code) first.
- Reading it: `select kind, last_number from pharmacist_receiptcounter where branch_id = <id>;`


## Consultation status, lab bills, prescription locks, nursing instructions (Tasks 1–5)

**One owner for the consultation status.** The lab may only move an ordinary outpatient consultation (Waiting for Lab / Lab Completed).
`doctor/services/consultation_status.py` (`lab_may_change_status`) refuses UNDER_OBSERVATION, ADMITTED, DISCHARGE_INITIATED, COMPLETED, CANCELLED and any
consultation with an ACTIVE stay. Repair damaged rows (a stay patient showing a lab status, "Mark Complete" back on screen):

    python manage.py repair_stay_status --dry-run            # preview
    python manage.py repair_stay_status [--consultation 9]   # fix; writes a timeline + audit entry per row

Run the dry run first, read the list, then run it for real. Completed / cancelled rows are never touched. Safe to run again.

**Mark Complete** on a consultation with an active stay opens that stay's Discharge tab (`/doctor/stays/<id>?tab=discharge`). The consultation becomes Completed only through discharge.

**Every lab request gets a bill.** `lab/billing.py: ensure_lab_bill` is the one function (lab page, "generate bill", Orders tab incl. repeat tests); calling it twice makes one bill.
At a hospital-run lab a bill raised during a stay is linked to the stay, copied onto the discharge bill and settled at discharge. A DELIVERED lab request with no bill **blocks discharge**
(the message lists the request ids); one not delivered yet does not. Third-party labs and walk-in routes are unchanged. To fix a blocked discharge: lab → open the request → generate the bill.

**Prescription locks.** Once pharmacy has a live (non-cancelled) bill on a prescription its items cannot be added, edited (route / quantity) or deleted, and the prescription cannot be deleted (HTTP 409, code `prescription_locked`).
Cancel the pharmacy bill and editing works again. No prescription can be created on a completed or cancelled consultation (400, `consultation_closed`); discharge prescriptions are allowed.

**Pharmacy queue.** `GET pharmacist/prescriptions/?status=pending|billed|dispensed|all&date=YYYY-MM-DD`. Filters on the prescription's own date. Default = pending (nothing billed): stay prescriptions of any age, outpatient ones from the last 7 days only.
`prescription_status` is `PENDING`, `BILLED_UNPAID` or `DISPENSED` (the old `PARTIALLY_DISPENSED` value is gone).

**Nursing instructions (manual).** Doctor writes free text for an active stay; nurse adds hand-entered entries (time + text). No timers, tasks or overdue alerts. Open instructions are copied when observation becomes in-patient; discharge does not close them; a finished stay is read-only.
Old "instruction" orders no longer create tasks. After deploying, clean up the tasks they already made:

    python manage.py retire_instruction_tasks --dry-run
    python manage.py retire_instruction_tasks

**Migrations:** `clinical 0009_task5_nursing_instructions` (two new tables, nothing altered). Run `migrate`, then `makemigrations --check --dry-run`.
