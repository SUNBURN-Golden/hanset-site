"""Explicit bilingual field rules. Offsets refer to sanitized input text."""
import re
from ..util.pii import strip_pii
VERSION = '1.13.0'
# Shuttle/transport timetables are never opening hours.
TRANSPORT_CUE = re.compile(r'운행|셔틀|픽업|배차|shuttle|\bbus\b|pick-?up', re.I)
# Race/event timetables ("HYROX MEN 8:30 - 11:00", heats, waves) are not venue opening hours.
EVENT_SCHEDULE_CUE = re.compile(r'\bhyrox\b|\bdoubles\b|\brelay\b|\bheats?\b|\bwaves?\b|check-?in\s+window|start\s+times?|race\s+(?:day|schedule)|시상식|경기\s*시간|예선|본선', re.I)
_RESTRICTION = (r'(?:(?:입장|출입|이용)\s*(?:을|를)?\s*(?:제한|금지|불가)|'
                r'(?:entry|admission)\s+(?:is\s+)?(?:restricted|not\s+allowed))')
RESTRICTION_CUE = re.compile(r'^[^,;，；·|\n.!?]{0,8}?' + _RESTRICTION, re.I)
_RESTRICTION_PREFIX = re.compile(_RESTRICTION + r'.{0,15}$', re.I)
BREAK_CUE = re.compile(r'lunch\s*break|break\s*time|브레이크\s*타임|휴게\s*시간|점심\s*시간|청소\s*시간|cleaning\s*time', re.I)
USER_REVIEW = re.compile(r'\bI\s+(?:think|was)\b|\bme\s|저는|후기|\breviews?\b', re.I)
POLICY_CONTEXT = re.compile(r'\b(?:sauna|spa|baths?|facility|admission)\b|사우나|이용|입장|利用|入場', re.I)
# Rapid cold plunge: an explicitly named facility is itself the presence claim.
RAPID_COLD_CANDIDATE_MAX_C = 15.0  # PROPOSAL — twin ontology has no numeric bound; review-only candidate threshold.
_RAPID_PATTERN = r'급냉탕|급랭탕|초냉탕|rapid cold plunge|extra-cold plunge|ice-cold plunge'
_RAPID_NAME = re.compile(_RAPID_PATTERN, re.I)
# Nearest-preceding-facility temperature classification (cold vs sauna vs hot/shower).
_TEMP_COLD = r'급\s*냉탕|급랭탕|초냉탕|냉\s*탕|냉수|아이스\s*배스|ice\s*baths?|cold\s+plunge|cold\s+baths?|冷水|水風呂'
_TEMP_SAUNA = r'사우나|핀란드식|건식|\bsauna\b'
_TEMP_HOT = r'온\s*탕|열\s*탕|온수|hot\s+baths?|warm\s+baths?'
_TEMP_SHOWER = r'샤워|\bshowers?\b'
_TEMP_KIND = re.compile(f'(?P<cold>{_TEMP_COLD})|(?P<sauna>{_TEMP_SAUNA})|(?P<hot>{_TEMP_HOT})|(?P<shower>{_TEMP_SHOWER})', re.I)
_FOREIGNER_SUBJECT = re.compile(
    r'외국인|外国人|外国の方|海外の方|foreign\s+(?:visitors?|guests?)|international\s+visitors?|foreigners?|tourists?', re.I)


def _temp_kind(before):
    m = None
    for mm in _TEMP_KIND.finditer(before):
        m = mm
    if not m:
        return None
    for kind in ('cold', 'sauna', 'hot', 'shower'):
        if m.group(kind):
            return kind
    return None


NAME = 'fields'

# A sentence that explicitly says a fact is unconfirmed/unlisted yields nothing at all:
# never a value, never an ambiguous review item. Softer hedges stay per-match 'ambiguous'.
_UNCONFIRMED = re.compile(
    r'not confirmed|unconfirmed|\bunknown\b|미확인|확인\s*안\s*됨|확인안됨|확인\s*되지\s*않|확인되지\s*않|알\s*수\s*없'
    r'|확인\s*중|확인\s*불가|확인\s*안\s*된|not\s+yet\s+confirmed|미정|미공개|미표시|\bnot listed\b|\bnot shown\b|\bnot stated\b|\bnot announced\b|\bnot found\b'
    r'|\bnot public\b|\bnot applicable\b|\bnot read\b|\bno price\b|\bprice not\b', re.I)

# Canonical (Korean) tokens so ontology mapping works for English mentions too.
_BATH_TOKEN = {'dry sauna': '건식', 'wet sauna': '습식', 'steam': '습식', 'steam sauna': '습식', 'steam room': '습식', '스팀': '습식', '스팀사우나': '습식', '스팀 사우나': '습식', 'hot bath': '온탕',
               'cold bath': '냉탕', 'ice bath': '아이스배스', 'cold plunge': '냉탕'}

def amount(text):
    text = re.sub(r'[₩,\s]|KRW|원', '', text, flags=re.I)
    total = 0
    for unit, scale in [('만',10000), ('천',1000)]:
        if unit in text:
            prefix, text = text.split(unit,1)
            total += int(prefix or 1)*scale
    return total + int(text or 0)

def _scope(text):
    if re.search(r'주말|weekends?',text,re.I): return 'weekend'
    if re.search(r'평일|weekdays?',text,re.I): return 'weekday'
    return 'unspecified'

# Prefer the nearest explicit label in the current clause, never a page-wide guess.
_HOURS_FACILITY = re.compile(
    r'sauna lounge|spa treatment|세신|세화|찜질방?|노천탕|온천(?:탕)?|사우나|피트니스|수영장|라운지|'
    r'fitness|gym|swimming pool|pool|sauna|lounge|spa', re.I)
_FACILITY_NAMES = {'sauna lounge': 'lounge', '사우나': 'sauna', '피트니스': 'fitness',
                   'gym': 'fitness', '수영장': 'pool', 'swimming pool': 'pool',
                   '라운지': 'lounge', '온천탕': 'hot_spring', '온천': 'hot_spring',
                   '찜질': 'jjimjil', '찜질방': 'jjimjil', '노천탕': 'outdoor_bath',
                   '세신': 'body_scrub', '세화': 'body_care', 'spa treatment': 'spa_treatment'}

def hours_prefix(text, start):
    prefix = re.split(r'[;,\n.!?]', text[:start])[-1]
    # A standalone heading immediately above a range is also local evidence.
    if not prefix.strip() and start and text[start-1] == '\n':
        prefix = text[:start].rstrip().split('\n')[-1]
    # Do not borrow a facility/day label across an earlier range in the clause.
    prefix = re.split(r'\d{1,2}:\d{2}\s*[~–—-]\s*\d{1,2}:\d{2}', prefix)[-1]
    return prefix

def hours_qualifiers(text, start):
    prefix = hours_prefix(text, start)
    days = list(re.finditer(r'주말|평일|weekends?|weekdays?', prefix, re.I))
    q = {'scope': _scope(days[-1][0]) if days else 'unspecified'}
    facilities = list(_HOURS_FACILITY.finditer(prefix))
    if facilities:
        label = facilities[-1][0].lower()
        q['facility'] = _FACILITY_NAMES.get(label, label)
    return q

_DROP_IN_CUE = r'(?<![\w-])(?:drop[ -]?ins?|walk[ -]?ins?)(?![\w-])|드롭인|당일\s*입장|현장\s*입장'
_AVAILABILITY_CUES = {
    'drop_in_available': _DROP_IN_CUE,
    'parking': r'\bparking\b|주차(?:장)?',
    'showers': r'\bshowers?\b|샤워(?:실|시설)?',
}
_AFTER_FACILITY = r'^\s*(?:[은는이가을를도]\s*)?(?::|：)?\s*(?:is |are )?'
_AVAILABLE = re.compile(
    _AFTER_FACILITY + r'(?:available|provided|permitted|accepted|allowed|welcome|'
    r'yes|on[ -]site|(?:이용\s*)?가능|허용|제공|구비|운영|있(?:음|습니다|어요)|무료|유료)(?![a-z])', re.I)
_UNAVAILABLE = re.compile(
    _AFTER_FACILITY + r'(?:not available|not provided|not accepted|not permitted|'
    r'not allowed|unavailable|none|no\b|불가|금지|미제공|미운영|없|이용할 수 없|'
    r'있지\s*않|(?:가능|허용|제공|운영|구비)\s*하지\s*않|(?:허용|제공|운영|구비)\s*안\s*(?:됨|함))', re.I)


def _availability(clause, cue):
    before, after = clause[:cue.start()], clause[cue.end():]
    # A price, question, or nearby option is insufficient venue evidence.
    if (re.search(r'^\s*(?:fee|rates?|prices?|요금|가격|비용|문의)', after, re.I)
            or re.search(r'인근|근처|인접|nearby|off[ -]site|maybe|예약자만|(?:고객|투숙객|회원)\s*(?:만|전용)|'
                         r'\bonly\b|unless|except|한해|일부', clause, re.I)):
        return None
    if re.search(r'\bno\s+$', before, re.I) or _UNAVAILABLE.match(after):
        return False
    if re.search(r'\b(?:offers?|provides?|has|features|free|complimentary)\s+$', before, re.I) or _AVAILABLE.match(after):
        return True
    return None


def extract(text: str, *, locator=None, ocr_confidence=None) -> list[dict]:
    text = strip_pii(text)
    results = []
    def emit(field, value, match, unit=None, ambiguous=False):
        start,end = match.span()
        if field == 'hours':
            value = {**value, **hours_qualifiers(text, start)}
        if field == 'hours' and (BREAK_CUE.search(hours_prefix(text, start)) or
                re.search(r'maintenance|점검|정기\s*청소|cleaning', hours_prefix(text, start), re.I)):
            return
        if field == 'hours':
            prefix = re.split(r'[,;，；·|\n.!?]', text[max(0, start-45):start])[-1]
            if _RESTRICTION_PREFIX.search(prefix) or RESTRICTION_CUE.search(text[end:end + 30]):
                return
        line_start=text.rfind('\n',0,start)+1
        line_end=text.find('\n',end)
        evidence_start=max(line_start,start-50)
        if field=='price_day_pass': evidence_start=max(0,start-60)
        evidence = text[evidence_start:min(line_end if line_end>=0 else len(text),end+80)]
        uncertain = bool(re.search(r'확인 중|예정|미정|아마|maybe|might|uncertain|not confirmed', evidence, re.I))
        results.append(dict(field=field,value=value,unit=unit,quote=evidence[:240],
            locator=locator or {'char_offsets':[start,end]},rule_id=f'{field}.explicit.v1',
            rule_version=VERSION,extractor_version=VERSION,
            ambiguous=ambiguous or uncertain or (ocr_confidence is not None and ocr_confidence<60)))
    # Work per line/sentence to keep scopes and negations local.
    for block in re.finditer(r'(?:[^\n.!?]|(?<=\d)\.(?=\d)|\.(?=[A-Za-z_-]))+',text):
        s=block[0]
        if _UNCONFIRMED.search(s):
            continue  # "Not confirmed"/"미확인" text must never produce a value
        def matches(pattern):
            return re.finditer(pattern,s,re.I)
        class Offset:
            def __init__(self,m): self.m=m
            def span(self): return (block.start()+self.m.start(),block.start()+self.m.end())
        def add(field,value,m,unit=None,ambiguous=False):
            if field=='hours' and TRANSPORT_CUE.search(re.split(r'[,;/·|\d]',s[max(0,m.start()-25):m.start()])[-1]): return
            emit(field,value,Offset(m),unit,ambiguous)
        money=list(matches(r'₩\s*[\d,]+|[\d,]+\s*KRW|(?:\d+만(?:\d+천|\d+)?|\d+천|만|[\d,]+)\s*원'))
        price_context=text[max(0,block.start()-60):block.end()]
        if re.search(r'요금|이용료|입장료|1회|일일|1일권|이용권|day pass|single entry|admission|visit|price|'
                     + _DROP_IN_CUE, price_context, re.I):
            for m in money:
                ticket = 'drop_in' if re.search(_DROP_IN_CUE, s, re.I) else 'day_pass'
                value={'amount':amount(m[0]),'scope':_scope(s),'ticket':ticket}
                if re.search(r'성인|adult',s,re.I): value['audience']='adult'
                elif re.search(r'소인|어린이|child',s,re.I): value['audience']='child'
                duration=re.search(r'(\d+)\s*(?:시간|hours?)',s,re.I)
                if duration: value['duration_hours']=int(duration[1])
                facilities = list(_HOURS_FACILITY.finditer(s[:m.start()]))
                if facilities:
                    label = facilities[-1][0].lower()
                    value['facility'] = _FACILITY_NAMES.get(label, label)
                add('price_day_pass',value,m,'KRW',len(money)>1)
        for m in matches(r'(?:이용시간|운영시간|영업시간)\s*[:：]?\s*(\d{1,2})시(?:\s*(\d{1,2})분)?\s*[~–-]\s*(\d{1,2})시(?:\s*(\d{1,2})분)?'):
            if int(m[1])<24 and int(m[3])<=24 and int(m[2] or 0)<60 and int(m[4] or 0)<60:
                add('hours',{'hours':f'{int(m[1]):02d}:{int(m[2] or 0):02d}-{int(m[3]):02d}:{int(m[4] or 0):02d}','scope':_scope(s)},m)
        for m in matches(r'\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)\s*(?:[~–-]|to)\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b'):
            if 1<=int(m[1])<=12 and 1<=int(m[4])<=12 and int(m[2] or 0)<60 and int(m[5] or 0)<60:
                start=int(m[1])%12+(12 if m[3].lower()=='pm' else 0)
                end=int(m[4])%12+(12 if m[6].lower()=='pm' else 0)
                add('hours',{'hours':f'{start:02d}:{int(m[2] or 0):02d}-{end:02d}:{int(m[5] or 0):02d}','scope':_scope(s)},m)
        for m in matches(r'\b\d{1,2}:\d{2}\s*[~–—-]\s*\d{1,2}:\d{2}|24시간|24\s*hours|연중무휴'):
            times=re.findall(r'(\d{1,2}):(\d{2})',m[0])
            clause_prefix = re.split(r'[,;，；]', s[:m.start()])[-1]
            if times and EVENT_SCHEDULE_CUE.search(clause_prefix):
                continue
            hours='-'.join(f'{int(h):02d}:{minute}' for h,minute in times) if times else '24_hours' if re.search(r'24',m[0]) else 'open_every_day'
            clause = clause_prefix + m[0] + re.split(r'[,;，；]', s[m.end():])[0]
            if hours == '24_hours' and (not re.search(r'운영|영업|이용|\bopen\b|\bhours\b', clause, re.I) or
                    re.search(r'보관|파기|이내|동안|\bwithin\b|\bretain', clause, re.I)):
                continue
            if hours == 'open_every_day':
                add('closures', '연중무휴', m)
            else:
                add('hours',{'hours':hours,'scope':_scope(s)},m)
        for m in matches(r'(?:휴무|휴관)\s*[:：]\s*(?:매주|매월)[^;]{0,40}|(?:매주|매월)[^;]{0,50}(?:휴무|휴관)|closed (?:on |every )?(?:Mondays?|Tuesdays?|Wednesdays?|Thursdays?|Fridays?|Saturdays?|Sundays?)|\d{4}[-/]\d{2}[-/]\d{2}\s*[~–]\s*\d{4}[-/]\d{2}[-/]\d{2}[^;]{0,30}(?:closed|휴무|휴관)'):
            add('closures',m[0].strip(),m)
        for m in matches(r'(?:섭씨\s*)?\d+(?:\.\d+)?(?:\s*[~–-]\s*\d+(?:\.\d+)?)?\s*(?:℃|°\s*C|도)'):
            kind = _temp_kind(s[:m.start()])
            if kind in (None, 'hot', 'shower'):
                continue
            if re.search(r'샤워|showers?', s[m.end():m.end()+20], re.I):
                continue
            nums = [float(n) for n in re.findall(r'\d+(?:\.\d+)?', m[0])]
            hedged = bool(re.search(r'아님|아니|not confirmed|not actually', s, re.I))
            if kind == 'cold':
                add('cold_bath_temp_c', nums[0] if len(nums) == 1 else nums, m, 'C', hedged)
                if (1 <= min(nums) and max(nums) <= RAPID_COLD_CANDIDATE_MAX_C
                        and not _RAPID_NAME.search(s)):
                    add('rapid_cold_plunge', True, m, ambiguous=True)  # review-only candidate (D3)
            else:
                add('sauna_temp_c', nums[0] if len(nums) == 1 else nums, m, 'C', hedged)
        for m in matches(_RAPID_PATTERN):
            # Review/event text never yields a rapid-plunge claim. Guard on a window of the
            # full text (not just this block) so an adjacent "후기/review" across a `!`/`?`
            # sentence boundary is still rejected.
            abs_start = block.start() + m.start()
            if USER_REVIEW.search(text[max(0, abs_start - 60):abs_start + (m.end() - m.start()) + 60]):
                continue
            tail=re.split(r'[,;]',s[m.end():m.end()+30])[0]
            prefix=s[max(0,m.start()-40):m.start()]
            if re.match(r'\s*(?:\([^)]*\)\s*)?(?:에\s*대한\s*)?(?:언급|기재|표기|안내|정보|내용)\s*(?:이|은|는|도)?\s*없'
                        r'|\s*(?:is\s+)?not\s+mentioned',tail,re.I):
                continue  # "no mention" is not evidence of absence (unchanged)
            negated = (_UNAVAILABLE.match(tail)
                       or re.search(r'없|불가|미운영|미보유|미설치|제외|아님|아니|not available|absent|not provided', tail, re.I)
                       or re.search(r'\bno\s*$|not equipped(?: with)?\s*$', prefix, re.I))
            if not tail.strip() and re.search(r'[,，;；·]\s*[^,，;；·.!?\n]*?(?:없음|없어요|없습니다|미운영|미보유|not\s+(?:available|provided))\s*$',
                                              re.split(r'[.!?\n]', s[m.end():])[0], re.I):
                negated = True  # bare list item whose whole list is absent
            add('rapid_cold_plunge', False if negated else True, m)
        baths=[]
        def bath(tok,m):
            if not _UNAVAILABLE.match(s[m.end():]) and not re.search(r'\bno\s*$', s[:m.start()], re.I):
                baths.append((tok,m))
        for m in matches(r'(?P<dry_wet>건\s*[/·,]\s*습식)(?:\s*사우나)?|(?:건식|습식)(?:\s*사우나)?|온탕|냉탕|열탕|스팀\s*사우나|스팀|한증막|아이스배스|(?<![\w.\-_])(?:dry saunas?|wet saunas?|steam saunas?|steam rooms?|steam|hot baths?|cold baths?|ice baths?|cold plunge)(?![\w\-_])'):
            token = re.sub(r'\s+', ' ', m[0].lower()).rstrip('s')
            if m['dry_wet']:
                bath('건식', m)
                bath('습식', m)
            elif token.startswith(('건식', '습식')):
                bath(token[:2], m)
            elif token == 'hot bath' and re.search(r'\bvery[- ]$', s[:m.start()], re.I):
                bath('열탕', m)
            else:
                bath(_BATH_TOKEN.get(token,m[0].lower()),m)
        for m in matches(r'냉\s*[·•/,]?\s*온탕|온\s*[·•/,]?\s*냉탕'):  # "냉온탕", "냉·온탕": both baths named
            bath('냉탕',m); bath('온탕',m)
        for m in matches(r'(?<![\w.\-_])saunas?\s*\(\s*(?:dry|wet)\s*(?:\+|and|/)\s*(?:dry|wet)\s*\)'):
            if re.search(r'\bdry\b', m[0], re.I) and re.search(r'\bwet\b', m[0], re.I):
                bath('건식',m); bath('습식',m)
        for m in matches(r'(?<![\w.\-_])(?:dry|wet)\s*(?:,|and|&|/|\+|·)\s*(?:dry|wet)\s*saunas?\b'):  # "dry and wet saunas"
            bath('건식',m); bath('습식',m)
        for m in matches(r'(?<![\w.\-_])(?:(?:very[- ])?hot|cold)\s*(?:/|&|,|or|and)\s*(?:(?:very[- ])?hot|cold)(?:\s*(?:/|&|,|or|and)\s*(?:(?:very[- ])?hot|cold))*\s*baths?\b'):
            sides = re.findall(r'very[- ]hot|hot|cold', m[0], re.I)
            if any(x.lower() == 'hot' for x in sides): bath('온탕',m)
            if any(x.lower().startswith('very') for x in sides): bath('열탕',m)
            if 'cold' in [x.lower() for x in sides]: bath('냉탕',m)  # "hot/cold baths": the cold side is explicit
        if re.search(r'\b(?:baths?|tubs?|pools?)\b|탕',s,re.I):  # "Four hot baths, one cold" -- cold named next to a bath noun
            for m in matches(r'\b(?:one|two|three|four|five|six|seven|eight|nine|ten|\d+)\s+cold\b(?!-?\s*showers?)'):
                bath('냉탕',m)
        if baths: add('bath_composition',sorted({t for t,_ in baths}),baths[0][1])
        if not USER_REVIEW.search(s) and text[block.end():block.end()+1] != '?':
            for field, cue in _AVAILABILITY_CUES.items():
                for m in matches(cue):
                    value = _availability(s, m)
                    if value is not None:
                        add(field, value, m)
        for m in matches(r'문신|타투|tattoos?|タトゥー|刺青|入れ墨'):
            if USER_REVIEW.search(s): continue
            tail=re.split(r'[,;]',s[m.end():m.end()+160])[0]
            if re.search(r'커버.*(?:불필요|필요 없)|cover.*not required',tail,re.I): value='allowed'
            elif re.search(r'금지하지 않|불가하지 않|not prohibited|not forbidden|not banned',tail,re.I): value='allowed'
            elif re.search(r'not allowed|not admitted|not permitted|prohibited|forbidden|banned|출입금지|입장불가|入場不可|入店拒否',tail,re.I) and not re.search(r'unless|except|제외|경우|하면',tail,re.I): value='not_allowed'
            elif re.search(r'커버|스티커|패치|patch|rash.?guard|래쉬가드|레이시가드|covered',tail,re.I) and re.search(r'필요|필수|착용|부착|가려|가린|must|needs?|required|only when|unless|covered',tail,re.I): value='cover_required'
            elif re.search(r'may be restrict|restrictions?\s+may\s+apply|제한될\s*수|거절될\s*수',tail,re.I): value='conditional'
            elif re.search(r'허용하지 않|가능하지 않|불가|금지|제한|거절|not allowed|not admitted|not permitted|prohibited|forbidden|banned|restricted',tail,re.I): value='not_allowed'
            elif re.search(r'가능|허용|allowed|permitted|admitted|welcome',tail,re.I): value='allowed'
            elif re.search(r'조건|conditional',tail,re.I): value='conditional'
            else: continue
            add('tattoo_policy',value,m)
        for m in matches(r'외국인|外国人|外国の方|海外の方|foreign visitors?|foreign guests?|international visitors?|foreigners?|tourists?'
                         r'|English|passport|パスポート|여권|영어|\bID\b'):
            if USER_REVIEW.search(s): continue
            if not (_FOREIGNER_SUBJECT.search(m[0]) or POLICY_CONTEXT.search(s)): continue
            if re.search(r'허용하지 않|가능하지 않|불가|금지|不可|not allowed|not accepted',s,re.I): value='not_allowed'
            elif re.search(r'여권|passport|パスポート|\bID\b',s,re.I) and re.search(r'필요|지참|제시|提示|required|bring|present',s,re.I): value='id_required'
            elif re.search(r'English|영어',m[0],re.I) and re.search(r'미제공|없|not available|no guide',s,re.I): value='english_unavailable'
            elif re.search(r'English|영어',m[0],re.I) and re.search(r'안내|guide|available|speaking staff',s,re.I): value='english_guide'
            elif re.search(r'가능|可能|환영|허용|고객|accepted|welcome|allowed|permitted',s,re.I): value='accepted'
            else: continue
            add('foreigner_policy',value,m)
    unique={ (r['field'],repr(r['value']),repr(r['locator'])):r for r in results }
    return list(unique.values())

def extract_document(document: dict) -> list[dict]:
    """Adapt Stage A HTML/PDF/OCR dictionaries without losing evidence locations."""
    if document.get('extractor')=='pdf':
        return [row for page in document.get('pages',[]) for row in extract(page['text'],locator={'pdf_page':page['page']})]
    if document.get('extractor')=='ocr':
        return extract(document.get('text',''),locator={'ocr_box':document.get('boxes',[])},ocr_confidence=document.get('mean_confidence',0))
    rows=extract(document.get('text',''))
    for ti,table in enumerate(document.get('structured',{}).get('tables',[])):
        for ri,cells in enumerate(table):
            header=' | '.join(table[0]) if ri and not re.search(r'\d', ' '.join(table[0])) else ''
            rows.extend(extract(header+'\n'+' | '.join(cells),locator={'selector':f'table:nth-of-type({ti+1}) tr:nth-of-type({ri+1})'}))
    return rows
