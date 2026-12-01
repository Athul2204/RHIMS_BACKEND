# Rollback — Stage 9

Always take a database backup first (`mysqldump`).

## Per migration (newest first)
| Migration | Reverse | What rolling it back loses |
|---|---|---|
| `pharmacist 0014_stage9_indexes` | `python manage.py migrate pharmacist 0013` | Only the two indexes (reports get slower). No data lost. |
| `pharmacist 0013_stage9_reconciliation` | `python manage.py migrate pharmacist 0012` | **Drops `ReconciliationRun`**: all stored reconciliation history. |
| `clinical 0008_stage9_reconciliation` | `python manage.py migrate clinical 0007` | Nothing stored; alert kind choices revert. **Reverse this only after any `RECON_MISMATCH` / `RECON_JOB_FAILED` events are gone** or they would show with an unknown kind. |

Order: remove the cron line first, then `migrate pharmacist 0012`, then `migrate clinical 0007`.
Each reverse was tested on a fresh database (forward, backward, forward again); repeat it on a **copy of staging** before production.

## Flags / cron
- Remove the cron line `run_daily_reconciliation`. No feature flag was added; the pages and endpoints simply stop receiving new runs.
- Switching the existing billing flags off is unaffected by Stage 9.

## Code
The code changes are additive except the two D27 fixes (`UseStockView`, `finalize_dispense`) and the alerts logic. To return to the previous behaviour
redeploy the previous release; there is no data dependency on the new code except `ReconciliationRun`.

## Restore from backup
1. Stop the app. 2. `mysql < backup.sql`. 3. Deploy the previous code. 4. Start. You lose everything entered after the backup.

## What rolling back loses
The reconciliation history, the exception report page, the vitals chart and the new alert behaviour (the bell goes back to one alert per reading).
Stock, money and audit records are untouched.


## Tasks 1–5 rollback
Code: redeploy the previous release. Data: migration `clinical.0009` only adds `NursingInstruction` / `NursingInstructionEntry`; rolling back the code leaves them unused
(to remove: `python manage.py migrate clinical 0008`, which **deletes every nursing instruction and entry**). `repair_stay_status` and `retire_instruction_tasks` change data and have no undo:
the first writes a timeline + audit line per row (previous status is in that line); the second sets tasks to CANCELLED with reason "Instruction orders no longer create tasks" (set them back to PENDING by that reason if needed).
Rolling back loses: lab-status protection, the discharge lab-bill block, prescription locks, the new queue filters and the instruction feature.
