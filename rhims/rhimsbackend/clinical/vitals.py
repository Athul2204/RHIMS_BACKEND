# clinical/vitals.py — alert thresholds and abnormal-flag evaluation
from decimal import Decimal

BUILTIN_THRESHOLDS = {
    'pulse':       {'min': 50,   'max': 120},
    'systolic':    {'min': 90,   'max': 180},
    'diastolic':   {'min': 50,   'max': 110},
    'temperature': {'min': 35.0, 'max': 38.0},
    'resp_rate':   {'min': 10,   'max': 24},
    'spo2':        {'min': 92},
    'blood_sugar': {'min': 70,   'max': 250},
    'pain_score':  {'max': 7},
}

# reading attribute -> threshold key
_FIELD_KEYS = {
    'bp_systolic': 'systolic', 'bp_diastolic': 'diastolic', 'pulse': 'pulse',
    'temperature': 'temperature', 'resp_rate': 'resp_rate', 'spo2': 'spo2',
    'blood_sugar': 'blood_sugar', 'pain_score': 'pain_score',
}


def clean_thresholds(raw):
    """
    Validate admin/doctor-supplied alert limits. Returns a clean dict, or raises ValueError with a readable message.
    Shape: {"pulse": {"min": 50, "max": 120}, "spo2": {"min": 92}, ...} — unknown keys, non-numbers or min > max are rejected.
    """
    if raw in (None, '', {}):
        return None
    if not isinstance(raw, dict):
        raise ValueError("Alert limits must be an object.")
    out = {}
    for key, rule in raw.items():
        if key not in BUILTIN_THRESHOLDS:
            raise ValueError(f"Unknown vital sign '{key}'.")
        if not isinstance(rule, dict):
            raise ValueError(f"Limits for {key} must have 'min' and/or 'max'.")
        clean = {}
        for side in ('min', 'max'):
            if rule.get(side) in (None, ''):
                continue
            try:
                clean[side] = float(rule[side]) if not float(rule[side]).is_integer() else int(float(rule[side]))
            except (TypeError, ValueError):
                raise ValueError(f"The {side} limit for {key} must be a number.")
            if clean[side] < 0:
                raise ValueError(f"The {side} limit for {key} cannot be negative.")
        if 'min' in clean and 'max' in clean and clean['min'] > clean['max']:
            raise ValueError(f"For {key} the minimum cannot be above the maximum.")
        if clean:
            out[key] = clean
    return out or None


def resolve_thresholds(consultation):
    """built-in  <  branch default (HospitalSettings.vitals_alert_defaults)  <  active VITALS order override."""
    from administration.models import HospitalSettings
    from clinical.models import Order, OrderKind, OrderStatus

    merged = {k: dict(v) for k, v in BUILTIN_THRESHOLDS.items()}
    branch = consultation.patient.branch
    layers = []
    if branch is not None:
        layers.append(HospitalSettings.get(branch).vitals_alert_defaults)
    override = (Order.objects.filter(consultation=consultation, kind=OrderKind.VITALS,
                                     status=OrderStatus.ACTIVE, vitals_thresholds__isnull=False)
                .order_by('-order_id').values_list('vitals_thresholds', flat=True).first())
    layers.append(override)
    for layer in layers:
        for key, rule in (layer or {}).items():
            if key in merged and isinstance(rule, dict):
                merged[key].update({k: v for k, v in rule.items() if k in ('min', 'max')})
    return merged


def evaluate(values, thresholds):
    """values: {reading_field: number|None} -> sorted list of out-of-range reading fields."""
    bad = []
    for field, key in _FIELD_KEYS.items():
        v = values.get(field)
        rule = thresholds.get(key)
        if v is None or not rule:
            continue
        v = Decimal(str(v))
        if ('min' in rule and v < Decimal(str(rule['min']))) or ('max' in rule and v > Decimal(str(rule['max']))):
            bad.append(field)
    return sorted(bad)
