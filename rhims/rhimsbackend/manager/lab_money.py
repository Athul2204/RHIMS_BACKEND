# manager/lab_money.py — Stage 8D: "Lab Money" (one lab per branch: hospital-run or third-party)
"""
THE RULE
  Each branch has exactly ONE lab, chosen on HospitalSettings.lab_operator (HOSPITAL | THIRD_PARTY).
  Everything below follows that single setting.

  THIRD_PARTY  -> "Lab collections": what the third-party lab billed and collected. Information only, NOT hospital revenue.
                  Only a partner payment the hospital receives (rent / share) counts, saved as OtherIncome
                  category LAB_PARTNER_PAYMENT.
  HOSPITAL     -> "Lab profit": revenue - costs.
                  revenue = LabBill paid at the counter
                            + the LAB lines of discharge bills whose stay is SETTLED (counted only when the whole
                              discharge bill was covered, D53/Q4 default).
                  costs   = paid salaries of this branch's Lab Technicians + HospitalExpense category "Lab".
                            Lab consumable purchases cannot be told apart from other supplies, so they are NOT included
                            (the page says so).

NO DOUBLE COUNTING (H5)
  * A hospital lab's stay bill stays PENDING on the lab side on purpose; its money is on the discharge bill's LAB line.
    So counter revenue ignores any LabBill that has an open/settled LabStayLink, and the stay-settled lines are added once
    (one LabStayLink per LabBill, OneToOne).
  * A discharge bill may be covered by cash, deposit, credit or a manager waiver. Waived and credit-covered amounts are
    NEVER cash received: the lab line's share of the bill (line / bill total) is split into collected, waived and
    on-credit. When a credit is paid back, its share moves from "on credit" to "collected" by itself.
  * gross (collected + waived + on credit) is what the Finance dashboard's lab figure shows; the page prints that
    reconciliation line and the difference must always be 0.

All figures come from existing records. Nothing here writes, except `record_partner_payment`.
"""
import csv
import io
from collections import defaultdict
from datetime import datetime, time
from decimal import Decimal, ROUND_HALF_UP

from dateutil.relativedelta import relativedelta
from django.db.models import Sum
from django.utils import timezone

from .models import HospitalExpense, OtherIncome, SalaryRecord

CENT = Decimal("0.01")
ZERO = Decimal("0.00")

OPEN_LINK_STATUSES = ("LINKED", "ON_BILL")
BILLED_TO_STAY_STATUSES = ("LINKED", "ON_BILL", "SETTLED")

PARTNER_CATEGORY = "LAB_PARTNER_PAYMENT"
LAB_EXPENSE_CATEGORY = "Lab"

THIRD_PARTY_NOTE = "Collected by the third-party lab. Not hospital revenue."
CONSUMABLES_NOTE = ("Lab consumable purchases are not included: stock purchases are not tagged to the lab, "
                    "so they cannot be identified. Record lab-only purchases as a \"Lab\" expense to include them.")


def q2(v):
    return Decimal(str(v if v is not None else 0)).quantize(CENT, rounding=ROUND_HALF_UP)


def _f(v):
    return float(q2(v))


def day_range(start, end):
    """Aware datetime bounds for a local date range (same idea as manager.views._local_day_range, no CONVERT_TZ)."""
    lo = timezone.make_aware(datetime.combine(start, time.min))
    hi = timezone.make_aware(datetime.combine(end, time.max))
    return lo, hi


# ───────────────────────── the branch's lab type ─────────────────────────

def lab_operator_of(branch):
    """'HOSPITAL' (the default when a branch has no settings row) or 'THIRD_PARTY'. Read from the database."""
    from administration.models import HospitalSettings
    if branch is None:
        return "HOSPITAL"
    return HospitalSettings.objects.filter(branch_id=branch.pk).values_list("lab_operator", flat=True).first() or "HOSPITAL"


def third_party_branch_ids():
    from administration.models import HospitalSettings
    return set(HospitalSettings.objects.filter(lab_operator="THIRD_PARTY").values_list("branch_id", flat=True))


def _scope(qs, branch, field="branch_id"):
    """
    Rows that can count as HOSPITAL lab revenue. One branch: nothing at all if that branch's lab is third-party.
    No branch (every branch): third-party branches are left out. Never used by the third-party "collections" view.
    """
    if branch is not None:
        if lab_operator_of(branch) == "THIRD_PARTY":
            return qs.none()
        return qs.filter(**{field: branch.pk})
    tp = third_party_branch_ids()
    return qs.exclude(**{f"{field}__in": tp}) if tp else qs


# ───────────────────────── hospital revenue (feeds the Finance dashboard) ─────────────────────────

def counter_paid_bills(start, end, branch=None):
    """LabBills paid at the lab counter in the period, for HOSPITAL-run branches only.
    A bill that is (or was settled as) a stay charge is never counted here: its money is on the discharge bill."""
    from lab.models import LabBill
    lo, hi = day_range(start, end)
    qs = LabBill.objects.filter(created_at__range=(lo, hi), payment_status="PAID")
    qs = _scope(qs, branch)
    return qs.exclude(stay_link__status__in=BILLED_TO_STAY_STATUSES)


def _line_for(link):
    """The LAB line of the discharge bill that carries this lab bill (None if the snapshot is missing)."""
    from pharmacist.models import StayBillServiceLine
    return (StayBillServiceLine.objects
            .filter(bill_id=link.final_bill_id, section="LAB", source_kind="LAB", source_id=link.lab_bill_id)
            .order_by("line_id").first())


def settled_stay_lab(start, end, branch=None):
    """
    Lab charges settled through a discharge bill in the period (LabStayLink SETTLED, dated by settled_at).
    One dict per lab bill, once: gross = the LAB line, split into collected / waived / on_credit.
    """
    from pharmacist.models import LabStayLink
    lo, hi = day_range(start, end)
    links = (LabStayLink.objects.filter(status="SETTLED", settled_at__range=(lo, hi), final_bill__isnull=False)
             .exclude(final_bill__bill_status="CANCELLED")
             .select_related("final_bill", "consultation", "lab_bill", "lab_bill__lab_request", "lab_bill__patient")
             .prefetch_related("lab_bill__lab_request__items__test", "lab_bill__lab_request__items__ordered_as_group")
             .order_by("link_id"))
    links = _scope(links, branch)
    out, ratios = [], {}
    for link in links:
        line = _line_for(link)
        gross = q2(line.item_total if line is not None else link.lab_bill.total_amount)
        if link.consultation_id not in ratios:
            ratios[link.consultation_id] = _cover_ratios(link.consultation)
        w_ratio, c_ratio = ratios[link.consultation_id]
        waived = min(q2(gross * w_ratio), gross)
        credit = min(q2(gross * c_ratio), gross - waived)
        out.append({"link": link, "lab_bill": link.lab_bill, "settled_at": link.settled_at, "gross": gross,
                    "waived": waived, "on_credit": credit, "collected": gross - waived - credit})
    return out


def _cover_ratios(consultation):
    """
    (waived share, still-on-credit share) of everything billed to this stay. The discharge gate settles the stay's bills
    TOGETHER (a manager waiver or a credit may land on any of its bills, oldest first), so the lab line carries the same
    share of the waiver / credit as every other rupee billed. Cash paid is the rest. Read from the payment seams.
    """
    from pharmacist import clearance, payments
    bills = clearance.pharmacy_bills(consultation)
    billed = sum((Decimal(str(b.total_amount)) for b in bills), Decimal("0"))
    if billed <= 0:
        return Decimal("0"), Decimal("0")
    waived = sum((payments.waived_amount(b) for b in bills), Decimal("0"))
    credit = sum((payments.credit_open(b) for b in bills), Decimal("0"))
    w = min(waived / billed, Decimal("1"))
    return w, min(credit / billed, Decimal("1") - w)


def hospital_lab_revenue(start, end, branch=None):
    """(gross total, count) the Finance dashboard shows as the lab figure: counter-paid lab bills + settled stay lab lines."""
    counter = counter_paid_bills(start, end, branch)
    total = counter.aggregate(t=Sum("total_amount"))["t"] or ZERO
    count = counter.count()
    stay = settled_stay_lab(start, end, branch)
    return q2(total) + sum((s["gross"] for s in stay), ZERO), count + len(stay)


# ───────────────────────── small helpers ─────────────────────────

def _local_date(dt):
    return timezone.localtime(dt).date() if timezone.is_aware(dt) else dt.date()


def _month_start(d):
    return d.replace(day=1)


def _patient_name(bill):
    p = bill.patient
    if p is not None:
        return f"{p.first_name} {p.last_name}".strip()
    req = bill.lab_request
    return (getattr(req, "walkin_name", None) or "Walk-in").strip()


def _units(bill):
    """The billable units of one lab bill as [(label, list_price)] — a group is ONE unit (see lab.models.calculate_lab_subtotal)."""
    seen, units = set(), []
    for item in bill.lab_request.items.all():
        if item.ordered_as_group_id:
            if item.ordered_as_group_id in seen:
                continue
            seen.add(item.ordered_as_group_id)
            units.append((item.ordered_as_group.name, Decimal(str(item.ordered_as_group.price))))
        else:
            units.append((item.test.name, Decimal(str(item.test.price))))
    return units


def _allocate(bill, amount):
    """Split `amount` of one bill over its tests in proportion to list price, so test-wise totals add up to the money exactly."""
    units = _units(bill)
    amount = q2(amount)
    if not units or amount == 0:
        return []
    weight = sum((p for _, p in units), Decimal("0"))
    parts, used = [], ZERO
    for i, (label, price) in enumerate(units):
        if i == len(units) - 1:
            share = amount - used
        else:
            share = q2(amount * (price / weight if weight > 0 else Decimal(1) / len(units)))
        used += share
        parts.append((label, share))
    return parts


def _bills_qs(start, end, branch):
    from lab.models import LabBill
    lo, hi = day_range(start, end)
    return (LabBill.objects.filter(created_at__range=(lo, hi), branch_id=branch.pk)
            .select_related("patient", "lab_request")
            .prefetch_related("lab_request__items__test", "lab_request__items__ordered_as_group"))


# ───────────────────────── THIRD-PARTY: Lab collections ─────────────────────────

def partner_payments(start, end, branch):
    qs = OtherIncome.objects.filter(branch=branch, category=PARTNER_CATEGORY, date__range=(start, end)).order_by("-date", "-income_id")
    rows = [{"income_id": i.income_id, "date": i.date.isoformat(), "title": i.title, "amount": _f(i.amount),
             "receipt_number": i.receipt_number or "", "description": i.description or ""} for i in qs]
    total = sum((q2(i.amount) for i in qs), ZERO)
    return rows, total


def third_party_report(start, end, branch):
    bills = list(_bills_qs(start, end, branch).order_by("created_at", "bill_id"))
    billed = sum((q2(b.total_amount) for b in bills), ZERO)
    discounts = sum((q2(b.discount) for b in bills), ZERO)
    paid = [b for b in bills if b.payment_status == "PAID"]
    pending = [b for b in bills if b.payment_status != "PAID"]
    collected = sum((q2(b.total_amount) for b in paid), ZERO)
    by_method = defaultdict(lambda: ZERO)
    for b in paid:
        by_method[b.payment_method] += q2(b.total_amount)
    other = sum((v for k, v in by_method.items() if k not in ("CASH", "UPI", "CARD")), ZERO)

    days = {}
    for b in bills:
        d = _local_date(b.created_at)
        row = days.setdefault(d, {"date": d.isoformat(), "bills": 0, "billed": ZERO, "collected": ZERO, "pending": ZERO})
        row["bills"] += 1
        row["billed"] += q2(b.total_amount)
        if b.payment_status == "PAID":
            row["collected"] += q2(b.total_amount)
        else:
            row["pending"] += q2(b.total_amount)
    by_day = [{**r, "billed": _f(r["billed"]), "collected": _f(r["collected"]), "pending": _f(r["pending"])}
              for _, r in sorted(days.items())]

    tests = {}
    for b in bills:
        for label, share in _allocate(b, b.total_amount):
            row = tests.setdefault(label, {"name": label, "count": 0, "amount": ZERO})
            row["count"] += 1
            row["amount"] += share
    by_test = sorted(({**r, "amount": _f(r["amount"])} for r in tests.values()), key=lambda r: (-r["amount"], r["name"]))

    bill_rows = [{"bill_id": b.bill_id, "bill_number": b.bill_number, "patient": _patient_name(b), "amount": _f(b.total_amount),
                  "discount": _f(b.discount), "paid_status": b.payment_status, "payment_method": b.payment_method,
                  "date": _local_date(b.created_at).isoformat()} for b in bills]

    partner_rows, partner_total = partner_payments(start, end, branch)
    fin_lab, _ = hospital_lab_revenue(start, end, branch)                 # a third-party branch is excluded -> 0
    return {
        "view": "LAB_COLLECTIONS",
        "label": THIRD_PARTY_NOTE,
        "cards": {"bills_raised": len(bills), "total_billed": _f(billed), "discounts": _f(discounts),
                  "collected": {"total": _f(collected), "cash": _f(by_method["CASH"]), "upi": _f(by_method["UPI"]),
                                "card": _f(by_method["CARD"]), "other": _f(other)},
                  "pending": _f(sum((q2(b.total_amount) for b in pending), ZERO)), "pending_count": len(pending)},
        "by_day": by_day,
        "by_test": by_test,
        "bills": bill_rows,
        "partner_payments": {"rows": partner_rows, "total": _f(partner_total),
                             "note": "Only partner payments (rent or share) received by the hospital count as hospital income."},
        "reconciliation": {
            "finance_lab_figure": _f(fin_lab),
            "collected_by_third_party_lab": _f(collected),
            "partner_payments_in_hospital_income": _f(partner_total),
            "note": "The Finance dashboard's lab figure is 0 for this branch; the third-party lab's collections are excluded. "
                    "Partner payments appear under Other income.",
            "difference": _f(fin_lab),                                  # must be 0
        },
    }


# ───────────────────────── HOSPITAL: Lab profit ─────────────────────────

def _lab_salaries(start, end, branch):
    lo, hi = day_range(start, end)
    return (SalaryRecord.objects.filter(is_paid=True, paid_at__range=(lo, hi),
                                        staff_profile__branch=branch, staff_profile__role="Lab Technician")
            .select_related("staff_profile"))


def _lab_expenses(start, end, branch):
    return HospitalExpense.objects.filter(branch=branch, category=LAB_EXPENSE_CATEGORY, date__range=(start, end))


def hospital_report(start, end, branch):
    from pharmacist.models import LabStayLink

    counter = list(counter_paid_bills(start, end, branch)
                   .select_related("patient", "lab_request")
                   .prefetch_related("lab_request__items__test", "lab_request__items__ordered_as_group"))
    counter_total = sum((q2(b.total_amount) for b in counter), ZERO)
    stay = settled_stay_lab(start, end, branch)
    stay_collected = sum((s["collected"] for s in stay), ZERO)
    waived = sum((s["waived"] for s in stay), ZERO)
    on_credit = sum((s["on_credit"] for s in stay), ZERO)
    stay_gross = sum((s["gross"] for s in stay), ZERO)
    revenue = counter_total + stay_collected

    # raised in the period: discounts and what is still unpaid / not yet settled
    raised = list(_bills_qs(start, end, branch))
    discounts = sum((q2(b.discount) for b in raised), ZERO)
    link_status = dict(LabStayLink.objects.filter(lab_bill_id__in=[b.pk for b in raised]).values_list("lab_bill_id", "status"))
    pending = ZERO
    pending_count = 0
    for b in raised:
        st = link_status.get(b.pk)
        billed_to_open_stay = st in OPEN_LINK_STATUSES                              # waiting for the discharge bill to be settled
        unpaid_at_counter = st in (None, "RELEASED") and b.payment_status != "PAID"
        if billed_to_open_stay or unpaid_at_counter:
            pending += q2(b.total_amount)
            pending_count += 1

    # costs
    salary_rows = list(_lab_salaries(start, end, branch))
    salaries = sum((q2(r.net_salary) for r in salary_rows), ZERO)
    expense_rows = list(_lab_expenses(start, end, branch))
    expenses = sum((q2(e.amount) for e in expense_rows), ZERO)
    costs = salaries + expenses
    profit = revenue - costs
    margin = _f(profit / revenue * 100) if revenue > 0 else None

    # month-by-month trend (each row falls in the month of its own date)
    months = defaultdict(lambda: {"revenue": ZERO, "costs": ZERO})
    for b in counter:
        months[_month_start(_local_date(b.created_at))]["revenue"] += q2(b.total_amount)
    for s in stay:
        months[_month_start(_local_date(s["settled_at"]))]["revenue"] += s["collected"]
    for r in salary_rows:
        months[_month_start(_local_date(r.paid_at))]["costs"] += q2(r.net_salary)
    for e in expense_rows:
        months[_month_start(e.date)]["costs"] += q2(e.amount)
    trend = []
    m, last = _month_start(start), _month_start(end)
    while m <= last:
        row = months.get(m, {"revenue": ZERO, "costs": ZERO})
        trend.append({"month": m.strftime("%b %Y"), "revenue": _f(row["revenue"]), "costs": _f(row["costs"]),
                      "profit": _f(row["revenue"] - row["costs"])})
        m += relativedelta(months=1)

    # top tests by revenue (the money actually collected, split over the tests of each bill)
    tests = {}
    def add(label, share):
        row = tests.setdefault(label, {"name": label, "count": 0, "revenue": ZERO})
        row["count"] += 1
        row["revenue"] += share
    for b in counter:
        for label, share in _allocate(b, b.total_amount):
            add(label, share)
    for s in stay:
        for label, share in _allocate(s["lab_bill"], s["collected"]):
            add(label, share)
    top_tests = sorted(({**r, "revenue": _f(r["revenue"])} for r in tests.values()), key=lambda r: (-r["revenue"], r["name"]))[:10]

    fin_lab, _ = hospital_lab_revenue(start, end, branch)
    gross_explained = counter_total + stay_collected + waived + on_credit
    return {
        "view": "LAB_PROFIT",
        "revenue": {
            "total": _f(revenue),
            "counter": {"amount": _f(counter_total), "count": len(counter)},
            "discharge_bills": {"amount": _f(stay_collected), "count": len(stay), "gross": _f(stay_gross)},
            "discounts": _f(discounts),
            "waived": _f(waived),
            "on_credit": _f(on_credit),
            "pending": _f(pending), "pending_count": pending_count,
            "note": "A lab charge on a discharge bill counts only when that whole bill is settled. "
                    "Waived and credit-covered amounts are never cash received.",
        },
        "costs": {
            "total": _f(costs),
            "salaries": {"amount": _f(salaries), "count": len(salary_rows)},
            "lab_expenses": {"amount": _f(expenses), "count": len(expense_rows)},
            "consumables_included": False,
            "consumables_note": CONSUMABLES_NOTE,
        },
        "profit": _f(profit),
        "margin_percent": margin,
        "trend": trend,
        "top_tests": top_tests,
        "receivables": {"on_credit": _f(on_credit), "pending": _f(pending), "total": _f(on_credit + pending)},
        "reconciliation": {
            "finance_lab_figure": _f(fin_lab),
            "lab_revenue_collected": _f(revenue),
            "plus_waived": _f(waived),
            "plus_on_credit": _f(on_credit),
            "difference": _f(fin_lab - gross_explained),                # must be 0
            "note": "Finance dashboard lab figure = collected + waived + on credit.",
        },
    }


# ───────────────────────── entry point + CSV + partner payment ─────────────────────────

def build_report(start, end, branch):
    op = lab_operator_of(branch)
    body = third_party_report(start, end, branch) if op == "THIRD_PARTY" else hospital_report(start, end, branch)
    return {"period": {"start": start.isoformat(), "end": end.isoformat()},
            "branch": {"id": branch.pk, "name": branch.name, "code": branch.code},
            "lab_operator": op, **body}


def _cell(v):
    """CSV-safe cell: a leading = + - @ would be run as a formula by a spreadsheet."""
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@") and not _is_number(s) else s


def _is_number(s):
    try:
        float(s)
        return True
    except ValueError:
        return False


def to_csv(report):
    buf = io.StringIO()
    w = csv.writer(buf)
    row = lambda *c: w.writerow([_cell(x) for x in c])
    row("Lab Money", report["branch"]["name"], report["period"]["start"], report["period"]["end"])
    row("Lab type", "Third-party lab" if report["lab_operator"] == "THIRD_PARTY" else "Hospital-run lab")
    w.writerow([])
    if report["view"] == "LAB_COLLECTIONS":
        c = report["cards"]
        row(report["label"])
        row("Bills raised", c["bills_raised"]); row("Total billed", c["total_billed"]); row("Discounts", c["discounts"])
        row("Collected", c["collected"]["total"]); row("  Cash", c["collected"]["cash"]); row("  UPI", c["collected"]["upi"])
        row("  Card", c["collected"]["card"]); row("  Other", c["collected"]["other"]); row("Pending", c["pending"])
        row("Partner payments to the hospital (hospital income)", report["partner_payments"]["total"])
        w.writerow([]); row("Day by day"); row("Date", "Bills", "Billed", "Collected", "Pending")
        for r in report["by_day"]:
            row(r["date"], r["bills"], r["billed"], r["collected"], r["pending"])
        w.writerow([]); row("Test wise"); row("Test", "Count", "Amount")
        for r in report["by_test"]:
            row(r["name"], r["count"], r["amount"])
        w.writerow([]); row("Bills"); row("Bill no", "Patient", "Amount", "Paid status", "Date")
        for r in report["bills"]:
            row(r["bill_number"], r["patient"], r["amount"], r["paid_status"], r["date"])
        w.writerow([]); row("Partner payments"); row("Date", "Title", "Amount", "Receipt")
        for r in report["partner_payments"]["rows"]:
            row(r["date"], r["title"], r["amount"], r["receipt_number"])
    else:
        rv, co = report["revenue"], report["costs"]
        row("Revenue", rv["total"]); row("  Collected at the lab counter", rv["counter"]["amount"])
        row("  Collected on discharge bills", rv["discharge_bills"]["amount"])
        row("Costs", co["total"]); row("  Lab staff salaries", co["salaries"]["amount"]); row("  Lab expenses", co["lab_expenses"]["amount"])
        row("Profit", report["profit"]); row("Margin %", "" if report["margin_percent"] is None else report["margin_percent"])
        row("Discounts", rv["discounts"]); row("Waived (lost revenue)", rv["waived"]); row("On credit (receivable)", rv["on_credit"])
        row("Pending", rv["pending"]); row("Note", co["consumables_note"])
        w.writerow([]); row("Month by month"); row("Month", "Revenue", "Costs", "Profit")
        for r in report["trend"]:
            row(r["month"], r["revenue"], r["costs"], r["profit"])
        w.writerow([]); row("Top tests by revenue"); row("Test", "Count", "Revenue")
        for r in report["top_tests"]:
            row(r["name"], r["count"], r["revenue"])
    w.writerow([]); rc = report["reconciliation"]
    row("Reconciliation with the Finance dashboard lab figure"); row("Finance lab figure", rc["finance_lab_figure"]); row("Difference", rc["difference"])
    return buf.getvalue()


def record_partner_payment(user, branch, amount, on, title="", receipt_number="", description=""):
    """Manager records rent / share received from the third-party lab -> OtherIncome 'Lab partner payment'."""
    inc = OtherIncome(branch=branch, category=PARTNER_CATEGORY, amount=q2(amount), date=on,
                      title=(title or "").strip() or "Lab partner payment", receipt_number=(receipt_number or "")[:100] or None,
                      description=(description or None), added_by=user)
    inc.save()
    return inc
