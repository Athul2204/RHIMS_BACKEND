# clinical/allergy.py
"""
Allergy matching (D57) — decision SUPPORT, not a guarantee.

A medicine is matched against a patient's ACTIVE allergies by these rules, in order:

  LINKED    the allergy is linked to this exact medicine record.
  GENERIC   the allergy substance equals the medicine's generic name, or one component of a
            combination generic ("Amoxicillin + Clavulanic Acid" -> amoxicillin, clavulanic acid).
  NAME      the allergy substance equals the brand/name, or appears in it (or the name appears in the
            allergy text) as a WHOLE WORD / whole phrase after dropping strengths and forms
            ("Penicillin V 250 mg tablet" matches an allergy typed "penicillin").

LIMITS — write these on the doctor-review checklist (H8):
  * No drug-CLASS knowledge: a "penicillin" allergy does NOT match "amoxicillin" unless the allergy is
    linked to amoxicillin or typed as such. Cross-reactivity is not detected.
  * No spelling tolerance (no fuzzy matching): "pencillin" will not match "penicillin".
  * The Medicine master has no separate composition field; only name and generic_name are used, so
    results are only as good as those fields. Keep generic names clean and complete.
  * Whole-word matching avoids false alarms such as "cillin" or "ASA" inside other words, but a very
    short allergy text (< 3 letters) never matches by name.
"""
import re

_COMPONENT_SPLIT = re.compile(r'\s*(?:\+|/|,|&|;|\band\b|\bwith\b)\s*', re.I)
_NOISE = {
    'mg', 'mcg', 'ug', 'g', 'gm', 'ml', 'l', 'iu', 'unit', 'units', 'w', 'v', 'tab', 'tabs', 'tablet', 'tablets',
    'cap', 'caps', 'capsule', 'capsules', 'syrup', 'susp', 'suspension', 'inj', 'injection', 'cream', 'gel',
    'ointment', 'drops', 'drop', 'lotion', 'spray', 'inhaler', 'powder', 'sr', 'xr', 'er', 'cr', 'forte', 'oral',
}


def _tokens(text):
    words = re.sub(r'[^a-z0-9]+', ' ', (text or '').lower()).split()
    return [w for w in words if w.isalpha() and w not in _NOISE and len(w) > 1]


def core(text):
    """Letters-only phrase with strengths, numbers and dosage-form words removed."""
    return ' '.join(_tokens(text))


def _phrase_in(needle, haystack):
    return bool(needle) and f' {needle} ' in f' {haystack} '


def _candidates(medicine):
    """(label, core-phrase) pairs a substance may be compared with."""
    out = []
    if medicine.generic_name:
        whole = core(medicine.generic_name)
        if whole:
            out.append(('GENERIC', whole))
        for part in _COMPONENT_SPLIT.split(medicine.generic_name):
            c = core(part)
            if c and c != whole:
                out.append(('GENERIC', c))
    name = core(medicine.name)
    if name:
        out.append(('NAME', name))
    return out


def match_medicine(medicine, allergies):
    """Return a warning dict per matching allergy (an allergy matches at most once, by its strongest rule)."""
    if medicine is None:
        return []
    cands = _candidates(medicine)
    found = []
    for a in allergies:
        match = None
        if a.medicine_id and a.medicine_id == medicine.pk:
            match = ('LINKED', medicine.name)
        else:
            sub = core(a.substance)
            if len(sub.replace(' ', '')) >= 3:
                for label, cand in cands:
                    if sub == cand:
                        match = (label, cand)
                        break
                    if _phrase_in(sub, cand) or (len(cand) >= 4 and _phrase_in(cand, sub)):
                        match = ('NAME' if label == 'NAME' else 'GENERIC', cand)
                        break
        if match:
            found.append({
                'allergy_id': a.allergy_id, 'substance': a.substance, 'severity': a.severity,
                'reaction': a.reaction, 'match_type': match[0], 'matched_on': match[1],
            })
    order = {'SEVERE': 0, 'MODERATE': 1, 'MILD': 2}
    return sorted(found, key=lambda m: order.get(m['severity'], 3))


def active_allergies(patient):
    from clinical.models import AllergyStatus, PatientAllergy
    return list(PatientAllergy.objects.filter(patient=patient, status=AllergyStatus.ACTIVE))


def check(medicine, patient):
    """Matches for one medicine against one patient's ACTIVE allergies."""
    return match_medicine(medicine, active_allergies(patient))
