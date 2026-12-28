"""Amount-local rules for admission evidence. Source trust is checked separately."""
import re
from dataclasses import dataclass

from hanset_active.extract import fields

ENTRY = re.compile(r'입장|이용권|찜질\s*이용|종일권|일일권|1회권|day[ -]?(?:pass|use)|admission|\bentry\b', re.I)
_UNCERTAIN = re.compile(r'예정|아마|추정|변동|약\s*\d|maybe|might|uncertain|tentative|approx|provisional|\?', re.I)
_QUALIFIERS = {
    'scope': {'weekday': r'평일|주중|weekdays?', 'weekend': r'주말|weekends?'},
    'audience': {'adult': r'(?<!미)성인|대인|\badults?\b',
                 'child': r'소인|어린이|아동|소아|\b(?:child(?:ren)?|kids?)\b'},
}
_CHILD_TARIFF = re.compile(
    rf"\s*(?:(?:평일|주중|주말|weekdays?|weekends?)\s*)?(?:{_QUALIFIERS['audience']['child']})"
    r"\s*(?:요금|이용료|price|rate|fee)?[\s:：-]*", re.I)
_DURATION = re.compile(r'(\d+(?:\.\d+)?)\s*(시간|분|hours?|hrs?|h\b|minutes?|mins?\b)', re.I)
_RATE = (r'(?:시간|(?:30|60)\s*분)\s*(?:당|마다)|매\s*(?:1?\s*시간|30\s*분)|\bhourly\b|'
         r'(?:per[ -]*|every\s+|/\s*)(?:1?\s*시간|30\s*분|(?:1\s*)?(?:hours?|hrs?|h)\b|'
         r'half[ -]?hour|(?:30|60)[ -]*(?:minutes?|mins?|m)\b)')
_ITEM = r'수건|타[월올]|[락라로]커|가운(?!데)'
_AMENITY = rf'(?:{_ITEM}|주차)(?:\s*대여)?'
_EN_ITEM = r'(?:towels?|lockers?|robes?|parking)(?:\s+rental)?'
_INCLUDED = re.compile(
    rf'{_AMENITY}\s*(?:포함|제공|무료|가능)|무료\s*{_AMENITY}|'
    rf'(?:includes?|free|complimentary)\s+{_EN_ITEM}|{_EN_ITEM}\s+(?:included|provided|available|free)', re.I)
_CHARGES = {
    'parking': r'주차|parking',
    'extension': r'연장|초과\s*(?:시간|요금|비용)|(?:분|시간)\s*(?:초과|추가)|추가\s*시간|extension|overtime|extra time',
    'time_rate': _RATE,
    'rental': rf'대여|렌[탈털]|{_ITEM}|rental|\brent\b|towel|locker|\brobes?\b',
    'add_on': r'추가\s*(?:요금|비용|금|이용료)|별도\s*(?:요금|비용)|애드온|add[ -]?on|extra\s+(?:charge|fee)|surcharge',
    'child_only': r'(?:소인|소아|어린이|아동)\s*(?:전용|만(?!\s*\d+\s*세))|\b(?:child(?:ren)?|kids?)[ -]+only\b',
}
_NUMBER = r'(?:\d{1,3}(?:[,.]\d{3})+|\d+)'
_MONEY = re.compile(rf'(?:₩|KRW)\s*{_NUMBER}(?:\s*원)?|(?:\d+만(?:\d+천|\d+)?|\d+천|만|{_NUMBER})\s*(?:원|KRW)', re.I)
_POSSIBLE = re.compile(r'[$€£¥]\s*[\d,.]+|\d+(?:\.\d+)?\s*(?:만|천|k\b)|'
                       r'(?<!\d)(?!\d{4}[-./]\d{1,2}[-./]\d{1,2})(?:\d{1,3}(?:[,. ]\d{3})+|\d{3,})(?!\d|\s*(?:시간|분|년|mins?|hours?))', re.I)
_BREAK = re.compile(r'[,;，；|\n!?/]|\.(?!\d)')
# A separator between two labels on one amount does not select the last label.
_LABEL = '|'.join(pattern for group in _QUALIFIERS.values() for pattern in group.values())
_PAIRED = re.compile(rf'({_LABEL})\s*[/,]\s*(?={_LABEL})', re.I)


@dataclass
class Decision:
    value: dict
    reason: str | None = None
    ambiguous: bool = False
    clear_tier: bool = False


def contexts(text, *, bare=False):
    """Yield monetary spans, amounts and nearby labels, retaining attached suffixes."""
    matches = list(_MONEY.finditer(text))
    if bare:
        matches.extend(m for m in _POSSIBLE.finditer(text) if re.fullmatch(_NUMBER, m[0])
                       and not any(p.start() <= m.start() < p.end() for p in matches))
        matches.sort(key=lambda m: m.start())
    start = 0
    for i, m in enumerate(matches):
        last = i + 1 == len(matches)
        tail = text[m.end():None if last else matches[i + 1].start()]
        prefix = text[start:m.start()]
        if bare and not last and tail.strip() == '/':
            # Ordered pair in curated notes, e.g. 평일·주말 ₩15,000/₩18,000.
            prefix = re.sub(r'평일[·/]주말', '평일', prefix)
        prefix = _BREAK.split(_PAIRED.sub(r'\1·', prefix))[-1][-60:]
        attached = re.match(r'\s*[(（][^()（）]{0,60}[)）]', tail)
        suffix = attached[0] if attached else ''
        rest = tail[len(suffix):]
        rate = re.match(r'\s*(?:' + _RATE + ')', rest, re.I)
        # A slash followed by another amount can start its rate label.
        if rate and (last or _BREAK.search(rest[rate.end():])):
            suffix += rate[0]
        elif last or _BREAK.search(rest):
            suffix += _BREAK.split(rest)[0][:60]
        start = m.end() + len(suffix)
        yield m, fields.amount(m[0].replace('.', ',')), prefix + ' ' + suffix


def classify_context(value, context):
    result = dict(value)
    if ENTRY.search(context):
        context = _INCLUDED.sub('', context)
    for name, pattern in _CHARGES.items():
        if re.search(pattern, context, re.I):
            return Decision(result, 'day_pass_' + name)
    cues = {key: {name for name, pattern in labels.items() if re.search(pattern, context, re.I)}
            for key, labels in _QUALIFIERS.items()}
    durations = set()
    for number, unit in _DURATION.findall(context):
        hours = float(number) / (60 if unit.lower().startswith(('분', 'min')) else 1)
        durations.add(int(hours) if hours.is_integer() else hours)
    cues['duration_hours'] = durations
    conflict = False
    for key, options in cues.items():
        if not options:
            continue
        if len(options) > 1 or (result.get(key) not in (None, 'unspecified') and result[key] not in options):
            conflict = True
        else:
            result[key] = next(iter(options))
    entry = bool(ENTRY.search(context))
    duration = str(result.get('duration_hours'))
    if not entry and re.fullmatch(r'\d+(?:\.\d+)?', duration) and float(duration) < 2:
        return Decision(result, 'day_pass_short_duration')
    clear = entry and bool(cues['scope'] or cues['audience'])
    return Decision(result, ambiguous=conflict, clear_tier=clear and not conflict)


def classify_day_pass(value, quote):
    if not isinstance(value, dict) or value.get('ticket', 'day_pass') != 'day_pass':
        return Decision(value)
    text = quote or ''
    amounts = list(contexts(text, bare=True))
    targets = [s for _, n, s in amounts if n == value.get('amount')]
    if amounts and len(targets) != 1:
        return Decision(value, ambiguous=True)
    local = targets[0] if targets else text
    base = dict(value)
    if len(amounts) > 1:
        # Active field rules copy sentence-wide labels to every price. Discard
        # labels found exclusively on another amount, keeping genuine conflicts.
        for key, labels in _QUALIFIERS.items():
            pattern = labels.get(base.get(key))
            if pattern and re.search(pattern, text, re.I) and not re.search(pattern, local, re.I):
                base.pop(key)
        if _DURATION.search(text) and not _DURATION.search(local):
            base.pop('duration_hours', None)
        base.setdefault('scope', 'unspecified')
    decision = classify_context(base, local)
    if decision.reason:
        return decision
    if _UNCERTAIN.search(text) or fields._UNCONFIRMED.search(text):
        decision.ambiguous = True
    if any(not any(m.start() <= p.start() < m.end() for m, _, _ in amounts)
           for p in _POSSIBLE.finditer(text)):
        decision.ambiguous = True
    for _, number, context in amounts:
        if number == value.get('amount'):
            continue
        other = classify_context({}, context)
        if other.reason:
            continue
        distinct = any(decision.value.get(k) not in (None, 'unspecified', other.value.get(k))
                       and k in other.value for k in ('scope', 'audience', 'duration_hours'))
        # In an established admission table "adult / child" can label
        # both prices without repeating the product name on each row.
        audiences = {decision.value.get('audience'), other.value.get('audience')}
        if audiences == {'adult', 'child'} and not other.ambiguous:
            if other.clear_tier and _CHILD_TARIFF.fullmatch(local) and not decision.ambiguous:
                decision.clear_tier = True
            continue
        if not (distinct and decision.clear_tier and other.clear_tier):
            decision.ambiguous = True
    return decision
