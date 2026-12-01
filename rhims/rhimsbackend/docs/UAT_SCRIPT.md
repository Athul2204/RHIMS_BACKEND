# Stage 9 — User acceptance script

Walk through this on the **staging** copy with demo data (`python manage.py seed_demo_data --staging`, password printed at the end).
Every step marked **auto** is also replayed by `pharmacist/test_stage9_uat.py` (step id in the first column) — run it first; this script is for a person to
confirm what the screen shows. Mark **Pass / Fail** in the last column.

| # | Role | Action | Expected result | Where to check | Pass/Fail |
|---|---|---|---|---|---|
| U01 auto | Receptionist | Take a consultation fee of ₹300 and enter ₹500 received | Bill paid; a **Change Due** of ₹200 is recorded; the receipt shows only what was paid, no change figures | Reception → Billing, Change Due | |
| U02 auto | Doctor, Nurse | OP patient: doctor orders a medicine "give now"; nurse gives it | Dose done; a line appears on the patient's treatment bill; stock goes down by 1 | Nurse → My Tasks; Pharmacy → Treatment Bills | |
| U03 auto | Doctor, Reception | Put a patient under **Observation**, then **convert to IP**; reception takes a ₹200 advance deposit | Stay becomes IP, history kept; a deposit receipt is issued | Doctor → Observation / In-Patients; Reception → Advance Deposits | |
| U04 auto | Pharmacist | Look at the in-patient's **Stay Bills** after the nightly job; take a part payment on one | Two daily interim bills exist; the paid one shows PARTIAL with the balance | Pharmacy → Stay Bills, Collect Payment | |
| U05 auto | Nurse | Complete a procedure for **yesterday evening** (within 12 h) | The line is flagged as a **late entry** | Pharmacy → Late Entries | |
| U06 auto | Pharmacist | Void a billed dose on an open bill (write-off) with a reason | The line is struck out; the bill total drops; an audit entry exists | Pharmacy → Treatment Bills; Admin → Audit Logs | |
| U07 auto | Pharmacist, Manager | Pay a medicines bill and refund it **inside 5 minutes** → immediate. Pay another, wait past 5 minutes, ask for a refund | First refund is immediate. Second becomes a **request**; the pharmacist cannot approve it; the manager can | Pharmacy → Collect Payment; Manager → Refund Approvals | |
| U08 auto | Doctor, Nurse | Record an allergy "Amoxicillin"; order Amoxicillin | Order is **blocked** until the doctor gives an override reason; the nurse must **confirm** the override before giving | Doctor → stay → Orders; Nurse → My Tasks | |
| U09 auto | Pharmacist, Nurse | Mark a medicine **controlled**; nurse tries to give it | Refused without a second nurse; with the second nurse's login it is given and appears in the register | Pharmacy → Controlled Drugs | |
| U10 auto | Admin, Nurse | Set a visit fee and nursing tariff; nurse records a doctor visit and a nursing service; a lab test is billed | Visit, nursing and (hospital-run lab only) lab charges are held for the discharge bill | Nurse → chart → Visits & nursing | |
| U11 auto | Receptionist | Return the ₹200 change due | Status becomes returned; a record shows who and when | Reception → Change Due | |
| U12 auto | Doctor, Pharmacist, Manager | Start the discharge; fill the summary; prepare the bill; the pharmacist asks for a ₹5 waiver; the manager approves | The discharge bill lists **Doctor visits, Nursing charges and Lab**; the pharmacist cannot approve the waiver; after paying the balance the patient can be discharged | Doctor → stay → Discharge; Pharmacy → Discharges; Manager → Waiver Approvals | |
| U12b auto | Admin | Compare a hospital-run and a third-party lab branch | Lab charges are on the stay bill only at a **hospital-run** lab | Admin → Settings (lab operator) | |
| U13 auto | Pharmacist, Manager | Open **Reconciliation** and press **Run now** | Stock, Payments and Data checks all show ✓ Clean | Pharmacy / Manager → Reconciliation | |
| U14 | Nurse, Doctor | Record vitals with one abnormal pulse, then a normal one | The **trend chart** shows the red diamond, the normal band, and the bell alert for abnormal vitals **clears** after the normal reading. Check on a phone and a tablet | Doctor / Nurse → patient → Vitals | |
| U15 | Pharmacist | Dismiss a bell alert, wait over a minute, reload | It does **not** come back; a *new* event does | Bell | |
| U16 | Manager | Open **Exception Report** for today; press **Download CSV** | The refund, void, waiver, override, controlled-drug and late-entry rows from the steps above are listed with who/why; the CSV opens in a spreadsheet | Manager → Exception Report | |
| U17 | Admin (server) | Run `python manage.py run_daily_reconciliation` | Prints CLEAN per branch, exit code 0 | Server shell | |
| B01 | — | Allocate a bed; transfer a patient; view the **Room Bill** | **BLOCKED — Stage 8B is not in this repository.** Not in this release. | — | BLOCKED |
| B02 | — | Room charges on the interim / discharge bill | **BLOCKED — Stage 8B** | — | BLOCKED |

**Release gate:** every row Pass (or BLOCKED for B01–B02), the automated UAT green on MySQL, and `RELEASE_NOTES.md` lists B01–B02 as not in this release.
