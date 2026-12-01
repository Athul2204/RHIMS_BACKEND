# Doctor guide

Pages in your menu: **Dashboard · Appointments · Consultations · Observation · In-Patients · Lab Requests · Prescriptions**.

## Observation and In-Patients
Open a patient from **Observation** or **In-Patients** to reach the stay page. Tabs: **Overview · Vitals · Medication chart · Orders · Notes ·
Visits & nursing charges · Discharge**.

- **Vitals** — a trend chart sits above the readings table. Pick a time range (6 h, 12 h, 24 h, 3 days) and a vital sign. The green band is the
  normal range for this patient; a reading outside it is drawn as a **red diamond** (round dot = in range). Tap a point to see its value and time.
  The band follows your own limits if you set them on a vitals order.
- **Orders** — place medicine, procedure and vitals orders. A procedure a nurse added shows as needing your acknowledgement.
- **Allergies** — an order for something the patient is allergic to is blocked unless you override it with a reason; every override is recorded
  and appears on the manager's Exception Report.
- **Discharge** — start the discharge, fill the summary; the pharmacy then prepares the discharge bill.

## Alerts (bell, top right)
You see abnormal vitals (one per patient, from the **latest** reading — a normal reading clears it), overdue vitals, a nurse-added procedure
waiting for you, and allergy events. Tap an alert to open it; the ✕ dismisses it for 24 hours. A **new** event for the same patient shows again.

## Not in this release
Bed allocation, bed transfer and the Room Bill (Stage 8B).


## Mark Complete, discharge, prescriptions and nursing instructions (new)
- **Mark Complete** on a patient who is under observation or admitted takes you to the stay's **Discharge** tab. The consultation becomes Completed when the discharge is completed, not before.
  A lab result arriving no longer changes the patient's status.
- **Lab tests ordered for a stay patient** get a bill automatically; it appears on the stay and is added to the discharge bill. If a delivered lab test has no bill, discharge is blocked and the message names the request number — ask the lab to generate the bill.
- **Prescriptions:** once pharmacy has billed a prescription you cannot add, change or delete its medicines. Ask pharmacy to cancel the bill first. You cannot write a prescription on a completed or cancelled consultation (a discharge prescription during discharge is fine).
- **Nursing instructions:** when you put a patient under observation or admit them, you can type instructions (one per line), e.g. "Check BP every 2 hours". Later: stay page → **Nursing instructions** tab → add, edit or close.
  The nurse writes what was done as entries. Nothing is scheduled and nothing turns overdue. When you convert observation to in-patient, open instructions carry over; discharge does not close them; after the stay ends they are read-only.
