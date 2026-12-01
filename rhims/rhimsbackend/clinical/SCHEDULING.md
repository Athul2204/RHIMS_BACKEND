# Nightly task job (Stage 2)

Orders create nursing tasks for a rolling 24 hours. A nightly job tops this up.

## Command
    python manage.py extend_order_tasks

Safe to run any number of times (idempotent). It also catches up if days were missed.

## Setting it up
- **Linux server (cron):**
      5 0 * * *  cd /path/to/rhimsbackend && /path/to/venv/bin/python manage.py extend_order_tasks >> /var/log/rhims_tasks.log 2>&1
- **PythonAnywhere:** Tasks tab -> add a daily scheduled task (e.g. 00:05):
      cd ~/rhimsbackend && ~/.virtualenvs/<venv>/bin/python manage.py extend_order_tasks
  If your plan allows hourly tasks, hourly is even safer.

## Safety net
Opening the nurse task list (at most every 5 minutes per branch) or a patient chart also tops up
the orders it shows, so nurses never run out of tasks if the job is late or not yet set up.
This does NOT replace the job: tasks for patients nobody is looking at are only created by the job.

# Nightly nursing-charge job (Stage 5B)

Adds ONE daily nursing-care line per active stay (the nurse then confirms, adjusts or voids it).

## Command
    python manage.py generate_daily_nursing_charges

Idempotent and catches up every day missed since the last run; a day that already has a line (even a voided one) is never
re-created. It records its last-run time (shown on the pharmacy/reception "Stay service charges" page) and raises an in-app
alert for the pharmacist/manager if a stay fails. The command exits non-zero on failure so cron logs it.

## Setting it up
- **Linux (cron), next to extend_order_tasks:**
      10 0 * * *  cd /path/to/rhimsbackend && /path/to/venv/bin/python manage.py generate_daily_nursing_charges >> /var/log/rhims_nursing.log 2>&1
- **PythonAnywhere:** add a second daily task (e.g. 00:10) with the same command.

## Safety net
Opening a stay's charges list as a nurse tops up that stay's daily lines, so a late job never leaves the nurse without one.
A branch with no active nursing tariff for the stay type gets no line (reported as "without a nursing tariff"); once the
tariff is set the next run creates the missed days.

# Nightly interim-bill job (Stage 6A)

Closes every finished day's interim bill (OPEN -> DRAFT) so the pharmacist can review and issue it. The day splits at 00:00
hospital time (`TIME_ZONE`, Asia/Kolkata).

## Command
    python manage.py generate_interim_bills

Idempotent (running it twice changes nothing twice) and catches up EVERY day missed since the last run. It records its last-run
time (shown on the pharmacist "Stay Bills" page) and raises an in-app alert if a bill fails; it exits non-zero on failure.

## Setting it up
- **Linux (cron), next to the other nightly jobs:**
      15 0 * * *  cd /path/to/rhimsbackend && /path/to/venv/bin/python manage.py generate_interim_bills >> /var/log/rhims_interim.log 2>&1
- **PythonAnywhere:** add a third daily task (e.g. 00:15) with the same command.

## Go-live switch (D60)
`STAY_DAILY_BILLING_ENABLED=True` in the environment turns on daily interim bills for NEW stays. It is False by default; a stay
that already holds a Stage-4 TREATMENT bill finishes on the old single-bill process even after the switch.

# Nightly reconciliation job (Stage 9)

Compares stock, money and bills against each other for EVERY branch and records the result (shown on the pharmacist and manager
"Reconciliation" pages). Three runs per branch: STOCK (stock logs ↔ bill lines ↔ completions, batch quantities), PAYMENTS (ledger ↔ bills ↔
stay accounts ↔ credit) and DATA (no patient line from an unpriced batch).

## Command
    python manage.py run_daily_reconciliation            # every branch
    python manage.py run_daily_reconciliation --branch 3 # one branch

Read-only on business data (it only adds ReconciliationRun records). Idempotent: running it again adds more run records and never
repeats an alert raised in the last 6 hours. One failing branch never stops the others. It **exits non-zero** when anything mismatches
or fails, so cron logs it, and it raises an in-app alert (bell) for the pharmacist and manager. Run `python manage.py check_data_integrity`
at any time for the same checks on the command line (read-only; exit 1 on a problem).

## Setting it up — it must run AFTER the other three nightly jobs
- **Linux (cron):**
      30 0 * * *  cd /path/to/rhimsbackend && /path/to/venv/bin/python manage.py run_daily_reconciliation >> /var/log/rhims_reconcile.log 2>&1
- **PythonAnywhere:** add a fourth daily task at 00:30 with the same command.

Nightly chain: 00:05 `extend_order_tasks` · 00:10 `generate_daily_nursing_charges` · 00:15 `generate_interim_bills` · **00:30 `run_daily_reconciliation`**.

## Demo data (never on production)
`python manage.py seed_demo_data` builds a small demo branch through the real services. It refuses unless DEBUG is on or `--staging` is given,
and refuses on a database that already has patients unless `--force` is also given.
