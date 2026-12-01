# clinical/trends.py — Stage 9: vitals trend data for the chart (no prices exist anywhere in this data).
"""
build_trend(consultation, hours) -> per vital sign: points {t, value, abnormal}, the resolved thresholds, last value, min/max, direction.

`abnormal` on a point is judged against the thresholds RESOLVED NOW (built-in < branch default < active VITALS order override) — the
same band the chart shades — so a marker is never drawn inside the shaded "normal" area. The `abnormal` flag stored on the reading when it
was recorded (used by the alerts) is unchanged.
"""
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from clinical.models import VitalsReading
from clinical.vitals import evaluate, resolve_thresholds

# (key, reading attribute, threshold key, label, unit)
SIGNS = (
    ('bp_systolic', 'bp_systolic', 'systolic', 'BP systolic', 'mmHg'),
    ('bp_diastolic', 'bp_diastolic', 'diastolic', 'BP diastolic', 'mmHg'),
    ('pulse', 'pulse', 'pulse', 'Pulse', 'bpm'),
    ('temperature', 'temperature', 'temperature', 'Temperature', '°C'),
    ('resp_rate', 'resp_rate', 'resp_rate', 'Respiratory rate', '/min'),
    ('spo2', 'spo2', 'spo2', 'SpO₂', '%'),
    ('blood_sugar', 'blood_sugar', 'blood_sugar', 'Blood sugar', 'mg/dL'),
    ('pain_score', 'pain_score', 'pain_score', 'Pain score', '/10'),
)
DEFAULT_HOURS, MAX_HOURS, MAX_READINGS = 24, 24 * 30, 500


def clamp_hours(raw):
    try:
        h = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_HOURS
    return max(1, min(h, MAX_HOURS))


def _num(v):
    f = float(v)
    return int(f) if f.is_integer() else f


def _direction(values):
    if len(values) < 2:
        return None
    a, b = Decimal(str(values[-2])), Decimal(str(values[-1]))
    return 'up' if b > a else ('down' if b < a else 'flat')


def build_trend(consultation, hours=DEFAULT_HOURS, now=None):
    now = now or timezone.now()
    hours = clamp_hours(hours)
    since = now - timedelta(hours=hours)
    readings = list(VitalsReading.objects.filter(consultation=consultation, recorded_at__gte=since, recorded_at__lte=now)
                    .order_by('-recorded_at', '-reading_id')[:MAX_READINGS])
    readings.reverse()                                                    # oldest first for drawing
    thresholds = resolve_thresholds(consultation)
    signs = {}
    for key, attr, tkey, label, unit in SIGNS:
        rule = thresholds.get(tkey) or {}
        points = []
        for r in readings:
            v = getattr(r, attr)
            if v is None:
                continue
            bad = bool(evaluate({attr: v}, {tkey: rule})) if rule else False
            points.append({'t': r.recorded_at.isoformat(), 'value': _num(v), 'abnormal': bad})
        values = [p['value'] for p in points]
        signs[key] = {
            'label': label, 'unit': unit,
            'thresholds': {k: rule[k] for k in ('min', 'max') if k in rule},
            'points': points,
            'last': points[-1] if points else None,
            'min': min(values) if values else None,
            'max': max(values) if values else None,
            'direction': _direction(values),
        }
    return {'consultation_id': consultation.pk, 'hours': hours, 'from': since.isoformat(), 'to': now.isoformat(),
            'readings': len(readings), 'signs': signs}
