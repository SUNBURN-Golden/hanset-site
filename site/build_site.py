#!/usr/bin/env python3
"""HANSET / 한셋 static site builder.

Reads ./boxes.csv ./saunas.csv ./events.csv (single source of truth for numbers, dates, URLs) and
content/venues.json + content/events.json (Korean copy for entries cleared to publish) and writes ./dist.
Only stdlib required; fonttools+brotli (in .venv) are used to subset Pretendard into small woff2 files.
Nothing is deployed, nothing is sent. No trackers, no external requests.

  .venv/bin/python build_site.py                 # preview build (noindex)
  .venv/bin/python build_site.py --release       # indexable + canonical/sitemap for hanset.soulbound.co.kr
"""
import argparse, csv, datetime as dt, html, json, os, re, shutil, sys
from hashlib import md5
from html.parser import HTMLParser
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote, unquote, urljoin, urlparse
from zoneinfo import ZoneInfo
import verified as VF
import i18n as LC
import ko_copy as KO

ROOT = Path(__file__).resolve().parent
DATA = ROOT.parent
DIST = ROOT / "dist"
VENUE_SKETCH = ROOT / "static/venue-sketch"
VERIFIED = DATA / "data/verified"
SITE_URL = "https://hanset.soulbound.co.kr"
PRETENDARD_WEIGHTS = {400: "Regular", 700: "Bold"}
BRAND_KO, BRAND_EN = "한셋", "HANSET"
FINDER_LABEL = "Drop-in & Sauna Finder"
CITY_KO = {"Seoul": "서울", "Busan": "부산", "Jeju": "제주", "Gyeonggi": "경기"}
CITY_EN = {"Seoul": "Seoul", "Busan": "Busan", "Jeju": "Jeju", "Gyeonggi": "Gyeonggi"}
MON = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
KIND_EN = {"호텔 사우나": "Hotel Sauna", "부티크 사우나": "Boutique Sauna", "대형 스파·온천": "Large Spa · Hot Spring", "크로스핏 박스": "CrossFit Box",
           "HYROX·스트렝스 짐": "HYROX · Strength Gym", "호텔·클럽 사우나": "Hotel · Club Sauna"}
PENDING = "Not confirmed yet"
CITY_KEY = {"Seoul": "seoul", "Busan": "busan", "Jeju": "jeju", "Gyeonggi": "gyeonggi"}
WD = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
SAFETY = "Heart disease, pregnancy, after drinking, or feeling unwell? Skip the sauna and cold plunge, or ask a doctor first. Not medical advice."
STALE_DAYS = 90
OUTDATED = "오래됨 (Outdated)"
FORBIDDEN = [r"\b442\b", r"KWANG", r"크왕", r"우승", r"로스쿨", r"법무", r"법학", r"변호사", r"\bMZ\b", r"saunaday", r"사우나데이",
             r"moduisauna", r"crossfitlee", r"LUWEI", r"한세트", r"땀살롱", r"PRIVATE-DM",
             # no ad/sponsor solicitation, no excluded venue, no AI-editor wording, no health overclaims (EN + KO)
             r"(?i)sponsor", r"(?i)advertis", r"(?i)partnership", r"(?i)media[ -]?kit", r"(?i)collaborat", r"(?i)\bAI editor",
             r"스폰서", r"협찬", r"제휴", r"미디어킷", r"노출료", r"광고문의", r"가상의 AI",
             r"(?i)\bdetox", r"(?i)\bheal(s|ing|ed)?\b", r"(?i)\bcures?\b", r"(?i)fat[- ]burn", r"(?i)\bMZ sauna"]

E = html.escape
def read_csv(name):
    with open(DATA / name, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))
def won(s): return "₩{:,}".format(int(s)) if s and s.strip().isdigit() else None
def host(u): return urlparse(u).netloc.replace("www.", "")

RUNPORT_HOST = "runport.kr"

def runport_citation(url):
    if not valid_public_url(url):
        return False
    hostname = urlparse(url).hostname.rstrip(".")
    return hostname == RUNPORT_HOST or hostname.endswith("." + RUNPORT_HOST)

def source_caption(label, url):
    return label if runport_citation(url) else f"{label} · {host(url)}"

def source_host_label(url):
    return "Official page" if runport_citation(url) else host(url)
def ymd(s): return dt.date.fromisoformat(s)
def dot(d): return d.strftime("%Y.%m.%d") if d else ("날짜 확인 중" if LC.is_ko() else "date not confirmed")
def is_outdated(checked_on, today):
    return checked_on is not None and (today - checked_on).days > STALE_DAYS

def freshness(checked_on, today):
    label = KO.OUTDATED if LC.is_ko() else OUTDATED
    return badge(label, "badge-old") if checked_on and is_outdated(checked_on, today) else ""

def closure_provenance(c, today):
    raw = c.get("checked") or ""
    checked = parse_evidence_date(raw)
    checked_text = dot(checked) if checked else f'{raw} (date not confirmed)'.strip()
    checked_word = "확인" if LC.is_ko() else "Checked"
    source = KO.label(c["source"]) if LC.is_ko() else c["source"]
    return (f'{checked_word} {E(checked_text)} · <a href="{E(c["url"])}" rel="noopener noreferrer">'
            f'{E(source_caption(source, c["url"]))}</a> {freshness(checked, today)}')
def wd(d): return WD[d.weekday()]
def span(a, b, ref_year):
    if a.year != b.year: ref_year = None
    def f(d):
        return (f"{d.month}/{d.day} ({wd(d)})" if d.year == ref_year else f"{d.year}.{d.month}.{d.day} ({wd(d)})")
    return f(a) if a == b else f"{f(a)}–{f(b)}"

FOREIGNER = json.loads((ROOT / "content/foreigner.json").read_text(encoding="utf-8"))
CLOSED_ALL = {k: c for k, c in json.loads((ROOT / "content/closed_days.json").read_text(encoding="utf-8")).items() if not k.startswith("_")}
CLOSURE_SOURCES = ("Official page", "Official closure notice", "Official notice", "Official Instagram")

def eligible_closure(c, today):
    return (isinstance(c, dict) and isinstance(c.get("closed"), str) and bool(c["closed"].strip())
            and c.get("source") in CLOSURE_SOURCES
            and official_check_date(c.get("url"), c.get("checked"), today) is not None)


def closure_is_active(c, today, *, occurrence=None):
    if not eligible_closure(c, today):
        return False
    if c.get("until") in (None, ""):
        return True
    until = parse_evidence_date(c["until"])
    return until is not None and until >= today and (occurrence is None or until >= occurrence)

def active_closed(today):
    return {k: c for k, c in CLOSED_ALL.items() if closure_is_active(c, today)}
CLOSED_CHECK = "Check before you go"

def venue_closure_applies(v, c):
    return (c["closed"] != SUNDAY_CLOSURE or
            (v["sunday"] == "no" and "sunday_evidence" not in v["c"]))


def closed_row(v, today):
    c = active_closed(today).get(v["slug"])
    if not c or not venue_closure_applies(v, c):
        heading = shown("Closed on")
        check = KO.CLOSED_CHECK if LC.is_ko() else CLOSED_CHECK
        return f'<tr><th>{heading}</th><td class="unk">{check}</td></tr>'
    closed = KO.closed(c["closed"]) if LC.is_ko() else c["closed"]
    return (f'<tr><th>{shown("Closed on")}</th><td>{E(closed)}<br>'
            f'<small class="fact-source">{closure_provenance(c, today)}</small></td></tr>')

try: CLOSED_MONTH = json.loads((ROOT / "content/closed_month.json").read_text(encoding="utf-8"))
except FileNotFoundError: CLOSED_MONTH = {}  # month summary is optional; absent file = no block
def closed_month_block(today, by_slug):
    """English 'this month's closed days' summary for the closed-days guide, from content/closed_month.json.
    Hides after the month ends; items whose date is already past drop at build time (main()'s today, KST)."""
    if not CLOSED_MONTH.get("items"): return ""
    y, m = (int(n) for n in CLOSED_MONTH["month"].split("-"))
    if today > dt.date(y + (m == 12), m % 12 + 1, 1) - dt.timedelta(days=1): return ""
    rows = []
    for it in CLOSED_MONTH["items"]:
        d = ymd(it["date"])
        if d < today: continue
        links = []
        for slug in it["slugs"]:
            v, c = by_slug.get(slug), CLOSED_ALL.get(slug)
            if not v or not closure_is_active(c, today, occurrence=d) or not venue_closure_applies(v, c):
                continue
            if LC.is_ko():
                note = (" (공휴일 전후에는 바뀔 수 있어요)" if "may change" in c["closed"] else "") + (" (보수)" if it.get("note") == "maintenance" else "")
            else:
                note = (" (may change around holidays)" if "may change" in c["closed"] else "") + (" (maintenance)" if it.get("note") == "maintenance" else "")
            links.append(f'<span class="closure-entry"><a href="{E(c["url"])}" rel="noopener noreferrer">{E(v["title"])}</a>{note}'
                         f'<small class="fact-source">{closure_provenance(c, today)}</small></span>')
        if links:
            stamp = f'{d.month}월 {d.day}일' if LC.is_ko() else f'{MON[d.month]} {d.day} ({wd(d)})'
            rows.append(f'<li>{stamp}: {" · ".join(links)}</li>')
    if not rows: return ""
    title = "이번 달 휴무일" if LC.is_ko() else CLOSED_MONTH["title"]
    note = "운영은 바뀔 수 있어요. 가기 전에 확인해 주세요." if LC.is_ko() else "Hours can change, so check before you go."
    return (f'<section class="closed-month"><h2>{E(title)}</h2><ul class="clean">{"".join(rows)}</ul>'
            f'<p class="muted">{note}</p></section>')
FCHK_KEYS = [("tattoo", "Tattoos"), ("card", "Foreign card payment"), ("english", "English booking / staff"), ("dropin", "Drop-in for visitors")]
SAUNA_PKG_KEYS = [
    ("public_access", "General public access"),
    ("restriction", "Guest / member restriction"),
    ("booking", "Booking method"),
    ("kr_phone", "Korean phone number"),
    ("card", "Foreign card payment"),
    ("english", "English support / guide"),
    ("full_price", "Full admission rates"),
    ("scrub_fee", "Body scrub (seshin) fee"),
    ("last_entry", "Last entry cutoff"),
    ("closures", "Regular & temp closures"),
    ("age_tattoo_attire", "Age · tattoo · attire rules"),
]
def _is_confirmed(val):
    return bool(val and val.strip() and
                not re.match(r"^not confirmed(?: yet\b|\s*\(|\.?$)|^확인 중", val.strip(), re.I) and
                val.strip().lower() != "not stated for non-guests.")

def fchk(v, today, *, pending=None):
    d = FOREIGNER.get(v["slug"], {})
    keys = SAUNA_PKG_KEYS if (v["kind_key"] == "sauna" and "public_access" in d) else FCHK_KEYS
    rows = []
    for key, label in keys:
        value = d.get(key, "")
        parts = venue_field_parts(v, key, value, today, visitor=True) if _is_confirmed(value) else []
        cell = f'<td>{field_parts_html(parts)}</td>' if parts else f'<td class="unk">{shown("Not confirmed")}</td>'
        row = f'<tr><th>{E(shown(label))}</th>{cell}</tr>'
        if pending is not None and (not parts or all(text.startswith("Not confirmed") for text, _ in parts)):
            pending.append((label, row))
        else:
            rows.append(row)
    if not rows:
        return ""
    heading = "외국인 · 방문객 이용 체크리스트" if LC.is_ko() else "Foreigner &amp; visitor access checklist"
    return f'<h2>{heading}</h2><table class="facts"><tbody>{"".join(rows)}</tbody></table>'

GUIDES = [  # (slug, title, description); page bodies are built in guides()
    ("tattoo-friendly-saunas-korea", "Are tattoos allowed in Korean saunas?", "What official pages of Korean hotel saunas and spas say about tattoos. Verified, dated, sourced."),
    ("hotel-saunas-korea-non-guests", "Can you enter a Korean hotel sauna without a room?", "Which Korean hotel saunas are open to visitors without a room, per their official pages."),
    ("crossfit-hyrox-drop-in-korea", "CrossFit & HYROX drop-in in Korea: prices and booking rules", "CrossFit and HYROX boxes in Korea that list drop-ins or English support on their official pages."),
    ("closed-days-korea", "Which Korean saunas and gyms are closed today?", "Confirmed closed days for Korean saunas, spas and CrossFit boxes. Each with its source and check date.")]


_TATTOO_BAN = re.compile(r"no entry with tattoos|not admitted with tattoos|tattoos (?:are )?(?:prohibited|not allowed|banned)", re.I)
_TATTOO_COVER = re.compile(r"must be covered|permitted only when covered|only when covered|covered with a (?:patch|rash guard)", re.I)
_TATTOO_MAY = re.compile(r"may (?:limit|restrict)|may be restricted|at the (?:venue|staff)[’']s discretion", re.I)
_TATTOO_ALLOW = re.compile(r"tattoos (?:are )?(?:allowed|permitted|welcome)|no restrictions? on tattoos|entry (?:allowed|permitted) regardless of tattoos", re.I)


def tattoo_bucket(value):
    """Five-way tattoo classification. Explicit positive wording only becomes 'allow';
    absence of a ban, 'no … ban stated', private-room wording and unknowns fail closed."""
    v = (value or "").strip()
    if not v or not _is_confirmed(v):
        return "unconfirmed"  # defensive; the guide gate keeps these pending
    if _TATTOO_BAN.search(v):
        return "ban"
    if _TATTOO_COVER.search(v):
        return "cover"
    if _TATTOO_MAY.search(v):
        return "may"
    if _TATTOO_ALLOW.search(v):
        return "allow"
    return "unconfirmed"


def access_bucket(value):
    return {"yes": "open", "conditional": "conditional", "no": "restricted"}.get(_access_polarity(value), "unconfirmed")


def bucket_label(bucket):
    return {"allow": shown("Explicitly allowed"), "cover": shown("Must be covered"),
            "may": shown("May be restricted"), "ban": shown("Prohibited"),
            "open": shown("Open to visitors"), "conditional": shown("Conditional"),
            "restricted": shown("Guests only"), "unconfirmed": shown("Unconfirmed")}.get(bucket, "")


def fact_provenance_parts(v, value, today):
    """Split a confirmed fact's provenance into its (check-date, source) cells."""
    checked_text, checked = fact_check_date(v, value)
    checked_word = "확인" if LC.is_ko() else "Checked"
    source = f'<a href="{E(v["source"])}" rel="noopener noreferrer">{E(source_caption(shown("Official source"), v["source"]))}</a>'
    fresh = freshness(checked, today)
    return f'{checked_word} {E(checked_text)}' + (f' {fresh}' if fresh else ''), source


def closure_provenance_parts(c, today):
    """Split a closure record's provenance into its (check-date, source) cells."""
    raw = c.get("checked") or ""
    checked = parse_evidence_date(raw)
    checked_text = dot(checked) if checked else f'{raw} (date not confirmed)'.strip()
    checked_word = "확인" if LC.is_ko() else "Checked"
    source = KO.label(c["source"]) if LC.is_ko() else c["source"]
    fresh = freshness(checked, today)
    return (f'{checked_word} {E(checked_text)}' + (f' {fresh}' if fresh else ''),
            f'<a href="{E(c["url"])}" rel="noopener noreferrer">{E(source_caption(source, c["url"]))}</a>')


def _answer_guide_rows(vs, key, classify, today):
    """Render one answer guide's rows, partitioning venues into confirmed/unconfirmed/pending."""
    rows, counts, pending = [], {}, 0
    for v in vs:
        value = (FOREIGNER.get(v["slug"], {}).get(key) or "").strip()
        if not _is_confirmed(value) or value.lower().rstrip(".") in ("unknown", "n/a"):
            pending += 1
            continue
        parts = venue_field_parts(v, key, value, today, visitor=True, guide=True)
        if not parts:
            pending += 1
            continue
        bucket = classify(value)
        counts[bucket] = counts.get(bucket, 0) + 1
        for text, _ in parts:
            checked_cell, source_cell = fact_provenance_parts(v, text, today)
            shown_value = KO.foreigner(text) if LC.is_ko() else text
            badge_html = badge(bucket_label(bucket)) if bucket != "unconfirmed" else badge(bucket_label("unconfirmed"), "badge-part")
            rows.append(f'<tr><th><a href="{U("/finder/" + v["slug"] + "/")}">{E(v["title"])}</a><br>'
                        f'<span class="muted">{E(v["city_ko"])}</span></th>'
                        f'<td>{badge_html} {E(shown_value)}</td><td>{checked_cell}</td><td>{source_cell}</td></tr>')
    d = len(vs)
    u = counts.get("unconfirmed", 0)
    c = d - pending - u
    return rows, counts, d, c, u, pending


def _plain_guide_rows(vs, key, today):
    """Rows for a secondary, non-denominator guide table (no badge, no partition)."""
    rows, pending = [], 0
    for v in vs:
        value = (FOREIGNER.get(v["slug"], {}).get(key) or "").strip()
        if not _is_confirmed(value) or value.lower().rstrip(".") in ("unknown", "n/a"):
            pending += 1
            continue
        parts = venue_field_parts(v, key, value, today, visitor=True, guide=True)
        if not parts:
            pending += 1
            continue
        for text, _ in parts:
            checked_cell, source_cell = fact_provenance_parts(v, text, today)
            shown_value = KO.foreigner(text) if LC.is_ko() else text
            rows.append(f'<tr><th><a href="{U("/finder/" + v["slug"] + "/")}">{E(v["title"])}</a><br>'
                        f'<span class="muted">{E(v["city_ko"])}</span></th>'
                        f'<td>{E(shown_value)}</td><td>{checked_cell}</td><td>{source_cell}</td></tr>')
    return "".join(rows), pending


def _guide_headers(head):
    return (("업장", head, "확인일", "공식 근거") if LC.is_ko() else ("Venue", head, "Check date", "Official source"))


def _guide_section(d, c, u, p, head, rows, summary):
    h = _guide_headers(head)
    return (f'<section class="guide-table" data-denominator="{d}" data-confirmed="{c}" data-unconfirmed="{u}" data-pending="{p}">'
            f'<p class="muted guide-summary">{summary}</p>'
            f'<table class="facts"><thead><tr><th>{h[0]}</th><th>{h[1]}</th><th>{h[2]}</th><th>{h[3]}</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></section>')


def _plain_guide_table(head, rows, pending):
    h = _guide_headers(head)
    return (f'<table class="facts" data-pending="{pending}"><thead><tr><th>{h[0]}</th><th>{h[1]}</th><th>{h[2]}</th><th>{h[3]}</th></tr></thead>'
            f'<tbody>{rows}</tbody></table>')


def _join_clauses(clauses):
    return " ".join(c for c in clauses if c)


def _plural(n, singular, plural):
    return singular if n == 1 else plural


def guide_title(slug):
    table = KO.GUIDES if LC.is_ko() else GUIDES
    for s, t, _ in table:
        if s == slug:
            return t
    return slug


def detail_related_guides(v):
    """Related visitor guides + finder filters for a venue detail page (never self)."""
    items = []
    if v["kind_key"] == "box":
        items.append((U("/guides/crossfit-hyrox-drop-in-korea/"), guide_title("crossfit-hyrox-drop-in-korea")))
        items.append((U("/finder/?type=box"), shown("Box finder")))
    elif v.get("sub") == "hotel":
        items.append((U("/guides/hotel-saunas-korea-non-guests/"), guide_title("hotel-saunas-korea-non-guests")))
        items.append((U("/guides/tattoo-friendly-saunas-korea/"), guide_title("tattoo-friendly-saunas-korea")))
        items.append((U("/finder/?type=sauna"), shown("Sauna finder")))
    else:
        items.append((U("/guides/tattoo-friendly-saunas-korea/"), guide_title("tattoo-friendly-saunas-korea")))
        items.append((U("/guides/closed-days-korea/"), guide_title("closed-days-korea")))
        items.append((U("/finder/?type=sauna"), shown("Sauna finder")))
    return (f'<section class="related-guides"><h2>{shown("Related guides & filters")}</h2><p>'
            + " · ".join(f'<a href="{href}">{E(label)}</a>' for href, label in items) + "</p></section>")


def guides(site, venues, today):
    sau = [v for v in venues if v["kind_key"] == "sauna"]
    hotels = [v for v in sau if v.get("sub") == "hotel"]
    box = [v for v in venues if v["kind_key"] == "box"]
    by_slug = {v["slug"]: v for v in venues}
    safety = f'<p class="safety">{safety_text()}</p>'
    finder_href = U("/finder/")

    def finder_summary(c, u, p):
        if LC.is_ko():
            return (f'{c}곳 확인 · {u}곳 미확인 · {p}곳 공식 확인 중. '
                    f'모든 업장은 <a href="{finder_href}">찾기</a>에서 볼 수 있어요.')
        return (f'{c} confirmed · {u} unconfirmed · {p} pending official confirmation. '
                f'Every venue is in the <a href="{finder_href}">Finder</a>.')

    def tattoo_lead(d, c, u, p, counts):
        if not d:
            return "이 분류에는 아직 등록된 업장이 없어요." if LC.is_ko() else "No venues in this category are listed yet."
        ban, cover, may, allow = (counts.get(k, 0) for k in ("ban", "cover", "may", "allow"))
        if LC.is_ko():
            allow_ko = (f'{allow}곳은 문신을 명시적으로 허용해요.' if allow else '문신을 명시적으로 허용한다고 밝힌 곳은 없어요.')
            return _join_clauses([
                f'한국 사우나 {d}곳을 모았어요.',
                f'{ban}곳은 문신을 금지해요.' if ban else "",
                f'{cover}곳은 큰 문신을 가려야 해요.' if cover else "",
                f'{may}곳은 입장을 제한할 수 있어요.' if may else "",
                allow_ko,
                f'{u}곳은 공식 페이지에 명확한 문신 규정이 없어요.' if u else "",
                f'{p}곳은 공식 확인 중이에요.' if p else "",
            ])
        return _join_clauses([
            f'We list {d} Korean saunas.',
            f'{ban} {_plural(ban, "prohibits", "prohibit")} tattoos.' if ban else "",
            f'{cover} {_plural(cover, "requires", "require")} larger tattoos to be covered.' if cover else "",
            f'{may} may restrict entry.' if may else "",
            (f'{allow} explicitly {_plural(allow, "allows", "allow")} tattoos.' if allow else "None explicitly allow tattoos."),
            f'{u} {_plural(u, "has", "have")} official pages that don’t state a clear tattoo rule.' if u else "",
            f'{p} {_plural(p, "is", "are")} pending official confirmation.' if p else "",
        ])

    def access_lead(d, c, u, p, counts, kind):
        if not d:
            return "이 분류에는 아직 등록된 업장이 없어요." if LC.is_ko() else "No venues in this category are listed yet."
        open_, cond, restricted = (counts.get(k, 0) for k in ("open", "conditional", "restricted"))
        if kind == "hotel":
            intro_ko, intro_en = "한국 호텔 사우나예요. 호텔 사우나 {d}곳을 모았어요.", "Hotel saunas in Korea. We list {d} hotel saunas."
            open_ko, open_en, open_verb = "객실 없이도 이용할 수 있어요", "open to visitors without a room", ("is", "are")
            cond_ko, cond_en, cond_verb = "사전 예약이나 신청이 필요해요", "advance booking or a request", ("requires", "require")
            rest_ko, rest_en, rest_verb = "투숙객·회원만 이용할 수 있어요", "guests/members only", ("is", "are")
        else:
            intro_ko, intro_en = "한국의 크로스핏·HYROX 박스 {d}곳을 모았어요.", "We list {d} CrossFit and HYROX boxes."
            open_ko, open_en, open_verb = "드롭인 요금이나 워크인을 안내해요", "a drop-in rate or walk-in", ("lists", "list")
            cond_ko, cond_en, cond_verb = "예약이나 신청서가 필요해요", "booking or a request form", ("requires", "require")
            rest_ko, rest_en, rest_verb = "회원·수업만 이용할 수 있어요", "members/class only", ("is", "are")
        if LC.is_ko():
            return _join_clauses([
                intro_ko.format(d=d),
                f'{open_}곳은 {open_ko}.' if open_ else "",
                f'{cond}곳은 {cond_ko}.' if cond else "",
                f'{restricted}곳은 {rest_ko}.' if restricted else "",
                f'{u}곳은 규정이 명확하지 않아요.' if u else "",
                f'{p}곳은 공식 확인 중이에요.' if p else "",
            ])
        return _join_clauses([
            intro_en.format(d=d),
            f'{open_} {_plural(open_, *open_verb)} {open_en}.' if open_ else "",
            f'{cond} {_plural(cond, *cond_verb)} {cond_en}.' if cond else "",
            f'{restricted} {_plural(restricted, *rest_verb)} {rest_en}.' if restricted else "",
            f'{u} {_plural(u, "doesn’t", "don’t")} state a clear rule.' if u else "",
            f'{p} {_plural(p, "is", "are")} pending official confirmation.' if p else "",
        ])

    # Tattoo guide
    t_rows, t_counts, t_d, t_c, t_u, t_p = _answer_guide_rows(sau, "tattoo", tattoo_bucket, today)
    # Non-guest guide
    n_rows, n_counts, n_d, n_c, n_u, n_p = _answer_guide_rows(hotels, "dropin", access_bucket, today)
    # Drop-in guide
    d_rows, d_counts, d_d, d_c, d_u, d_p = _answer_guide_rows(box, "dropin", access_bucket, today)
    en_rows, en_pending = _plain_guide_rows(box, "english", today)

    # Closed-days guide (denominator = the Finder universe; no bucket column)
    active = sorted(((k, c) for k, c in active_closed(today).items()
                     if k in by_slug and venue_closure_applies(by_slug[k], c)),
                    key=lambda kc: (by_slug[kc[0]]["city_key"] != "seoul", by_slug[kc[0]]["city_key"], by_slug[kc[0]]["title"]))
    def closed_row(k, c):
        checked_cell, source_cell = closure_provenance_parts(c, today)
        return (f'<tr><th><a href="{U("/finder/" + k + "/")}">{E(by_slug[k]["title"])}</a><br><span class="muted">{E(by_slug[k]["city_ko"])}</span></th>'
                f'<td>{E(KO.closed(c["closed"]) if LC.is_ko() else c["closed"])}</td>'
                f'<td>{checked_cell}</td><td>{source_cell}</td></tr>')
    crow = "".join(closed_row(k, c) for k, c in active)
    cl_d = len(venues)
    cl_c = len(active)
    cl_p = cl_d - cl_c

    if LC.is_ko():
        tattoo_body = (f'<h1>{E(guide_title("tattoo-friendly-saunas-korea"))}</h1>'
                       f'<p class="lead">{tattoo_lead(t_d, t_c, t_u, t_p, t_counts)}</p>'
                       + _guide_section(t_d, t_c, t_u, t_p, "문신 규정", t_rows, finder_summary(t_c, t_u, t_p)) + safety)
        hotel_body = (f'<h1>{E(guide_title("hotel-saunas-korea-non-guests"))}</h1>'
                      f'<p class="lead">{access_lead(n_d, n_c, n_u, n_p, n_counts, "hotel")}</p>'
                      + _guide_section(n_d, n_c, n_u, n_p, "방문객 이용", n_rows, finder_summary(n_c, n_u, n_p)) + safety)
        dropin_body = (f'<h1>{E(guide_title("crossfit-hyrox-drop-in-korea"))}</h1>'
                       f'<p class="lead">{access_lead(d_d, d_c, d_u, d_p, d_counts, "box")}</p>'
                       + _guide_section(d_d, d_c, d_u, d_p, "드롭인", d_rows, finder_summary(d_c, d_u, d_p))
                       + "<h2>영어 안내</h2>" + _plain_guide_table("영어", en_rows, en_pending))
        closed_lead = (f'추적 중인 사우나와 짐 {cl_d}곳 중 {cl_c}곳은 공식 페이지에서 휴무일이 확인됐어요. '
                       f'나머지 {cl_p}곳은 휴무일이 확인되기 전까지 “{KO.CLOSED_CHECK}”로 보여요.')
        closed_body = (f'<h1>{E(guide_title("closed-days-korea"))}</h1><p class="lead">{closed_lead}</p>'
                       + closed_month_block(today, by_slug)
                       + '<p class="muted">확인된 곳만 출처와 확인일과 함께 실어요. 목록에 없다면 가기 전에 확인해 주세요. 공휴일에는 운영이 바뀔 수 있어요.</p>'
                       + _guide_section(cl_d, cl_c, 0, cl_p, "휴무일", crow, f'{cl_c}곳 확인 · {cl_p}곳 공식 확인 중. 모든 업장은 <a href="{finder_href}">찾기</a>에서 볼 수 있어요.'))
        bodies = {"tattoo-friendly-saunas-korea": tattoo_body,
                  "hotel-saunas-korea-non-guests": hotel_body,
                  "crossfit-hyrox-drop-in-korea": dropin_body,
                  "closed-days-korea": closed_body}
        G = [(s, t, d, bodies[s]) for s, t, d in KO.GUIDES]
        links = "".join(f'<li><a href="{U("/guides/" + s + "/")}">{E(t)}</a></li>' for s, t, _, _ in G)
        for s, t, d, b in G:
            others = "".join(f'<li><a href="{U("/guides/" + os + "/")}">{E(ot)}</a></li>' for os, ot, _, _ in G if os != s)
            site.add(f"/guides/{s}/", t, d, f'<div class="page">{b}<p><a href="{U("/guides/")}">방문 가이드 전체</a></p>'
                     f'<h2>다른 가이드</h2><ul class="clean">{others}</ul></div>', "visitors")
        site.add("/guides/", "한국 방문 가이드", "공식 출처로 확인한 사우나, 문신, 호텔 사우나, 크로스핏·HYROX 드롭인 가이드예요.",
                 f'<div class="page"><h1>한국에 오셨다면 여기부터 보세요.</h1><p class="lead">짧은 가이드예요. 공식 사실만 담았어요.</p><ul class="clean">{links}</ul></div>', "visitors")
        return

    tattoo_body = (f'<h1>{E(guide_title("tattoo-friendly-saunas-korea"))}</h1>'
                   f'<p class="lead">{tattoo_lead(t_d, t_c, t_u, t_p, t_counts)}</p>'
                   + _guide_section(t_d, t_c, t_u, t_p, "Tattoo rule", t_rows, finder_summary(t_c, t_u, t_p)) + safety)
    hotel_body = (f'<h1>{E(guide_title("hotel-saunas-korea-non-guests"))}</h1>'
                  f'<p class="lead">{access_lead(n_d, n_c, n_u, n_p, n_counts, "hotel")}</p>'
                  + _guide_section(n_d, n_c, n_u, n_p, "Open to visitors?", n_rows, finder_summary(n_c, n_u, n_p)) + safety)
    dropin_body = (f'<h1>{E(guide_title("crossfit-hyrox-drop-in-korea"))}</h1>'
                   f'<p class="lead">{access_lead(d_d, d_c, d_u, d_p, d_counts, "box")}</p>'
                   + _guide_section(d_d, d_c, d_u, d_p, "Drop-in", d_rows, finder_summary(d_c, d_u, d_p))
                   + "<h2>English support</h2>" + _plain_guide_table("English", en_rows, en_pending))
    closed_lead = (f'Of the {cl_d} saunas and gyms we track, {cl_c} have a confirmed closure day on their official page. '
                   f'The other {cl_p} show “Check before you go” until their closed day is confirmed.')
    closed_body = (f'<h1>{E(guide_title("closed-days-korea"))}</h1><p class="lead">{closed_lead}</p>'
                   + closed_month_block(today, by_slug)
                   + '<p class="muted">Only places we’ve confirmed are listed, each with its source and check date. Not on the list? Check before you go. Holidays can change hours.</p>'
                   + _guide_section(cl_d, cl_c, 0, cl_p, "Closed on", crow, f'{cl_c} confirmed · {cl_p} pending official confirmation. Every venue is in the <a href="{finder_href}">Finder</a>.'))
    bodies = {"tattoo-friendly-saunas-korea": tattoo_body,
              "hotel-saunas-korea-non-guests": hotel_body,
              "crossfit-hyrox-drop-in-korea": dropin_body,
              "closed-days-korea": closed_body}
    G = [(s, t, d, bodies[s]) for s, t, d in GUIDES]
    links = "".join(f'<li><a href="/guides/{s}/">{E(t)}</a></li>' for s, t, _, _ in G)
    for s, t, d, b in G:
        others = "".join(f'<li><a href="/guides/{os}/">{E(ot)}</a></li>' for os, ot, _, _ in G if os != s)
        site.add(f"/guides/{s}/", t, d, f'<div class="page">{b}<p><a href="/guides/">All visitor guides</a></p>'
                 f'<h2>More guides</h2><ul class="clean">{others}</ul></div>', "visitors")
    site.add("/guides/", "Guides for visitors to Korea", "Verified guides for international visitors: saunas, tattoos, hotel saunas, CrossFit and HYROX drop-ins in Korea.",
             f'<div class="page"><h1>Visiting Korea? Start here.</h1><p class="lead">Short guides. Official facts only.</p><ul class="clean">{links}</ul></div>', "visitors")

KOREA_COUNTRIES = frozenset({"", "kr", "kor", "korea", "south korea", "republic of korea", "대한민국", "한국"})
KOREA_CITIES = frozenset({
    "seoul", "busan", "jeju", "gyeonggi", "incheon", "daegu", "daejeon", "gwangju", "ulsan", "sejong",
    "gangwon", "chungbuk", "chungnam", "jeonbuk", "jeonnam", "gyeongbuk", "gyeongnam",
    "goyang", "suwon", "icheon", "pohang", "seogwipo", "jebudo", "cheongju", "gongju",
    "서울", "부산", "제주", "경기", "인천", "대구", "대전", "광주", "울산", "세종",
    "강원", "충북", "충남", "전북", "전남", "경북", "경남", "고양", "수원", "이천", "포항", "서귀포",
})

def is_korea_entry(row, meta=None, *, allow_online=False):
    """Reversible Korea-only publication gate; hides overseas/unpublished items without deleting data."""
    for obj in (meta, row):
        if not isinstance(obj, dict):
            continue
        if obj.get("overseas") is True or str(obj.get("overseas", "")).strip().lower() in ("1", "true", "yes"):
            return False
        if obj.get("published") is False or str(obj.get("published", "")).strip().lower() in ("0", "false", "no"):
            return False
        country = str(obj.get("country") or obj.get("country_code") or "").strip().lower()
        if country and country not in KOREA_COUNTRIES:
            return False
    city = str((row.get("city") if isinstance(row, dict) else None) or (meta.get("city") if isinstance(meta, dict) else None) or "").strip().lower()
    if not city:
        return True
    if allow_online and city.startswith("online"):
        return True
    tokens = [t for t in re.split(r"[/,()\s]+", city) if t]
    return any(tok in KOREA_CITIES for tok in tokens)

def is_korea_venue(v):
    return is_korea_entry(v, v.get("c") if isinstance(v, dict) else None)

def published_articles(articles=None):
    src = ARTICLES if articles is None else articles
    return [a for a in src if a.get("published", True) is not False and not a.get("overseas")]

def unpublished_redirects(articles=None):
    src = ARTICLES if articles is None else articles
    rules = []
    for a in src:
        if a.get("published", True) is False or a.get("overseas"):
            target = a.get("redirect_to")
            slug = a.get("slug")
            if slug and target:
                rules.append(f"/magazine/{slug} {target} 301")
                rules.append(f"/magazine/{slug}/ {target} 301")
                ko_target = target if target.startswith("/ko/") else ("/ko/" if target == "/" else "/ko" + target)
                rules.append(f"/ko/magazine/{slug} {ko_target} 301")
                rules.append(f"/ko/magazine/{slug}/ {ko_target} 301")
    return rules

# ------------------------------------------------------------------ data
def load(today):
    ads_error = "ERROR: content/ads.json must contain an empty JSON object."
    try:
        ads = json.loads((ROOT / "content/ads.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        sys.exit(ads_error)
    if ads != {}:
        sys.exit(ads_error)

    content = json.loads((ROOT / "content/venues.json").read_text(encoding="utf-8"))
    en = json.loads((ROOT / "content/venues_en.json").read_text(encoding="utf-8"))
    for path, records in (("content/venues.json", content), ("content/venues_en.json", en)):
        if any("ad" in record for name, record in records.items()
               if not name.startswith("_") and isinstance(record, dict)):
            sys.exit(f"ERROR: {path} must not contain venue ad flags.")

    ev_content = json.loads((ROOT / "content/events.json").read_text(encoding="utf-8"))
    ev_en = json.loads((ROOT / "content/events_en.json").read_text(encoding="utf-8"))
    rows = {"boxes": {r["name"]: r for r in read_csv("boxes.csv")}, "saunas": {r["name"]: r for r in read_csv("saunas.csv")}}
    venues, skipped = [], []
    for name, c in content.items():
        if name.startswith("_"): continue
        r = rows[c["csv"]].get(name)
        if r is None: sys.exit(f"ERROR: {name!r} not found in {c['csv']}.csv")
        if not is_korea_entry(r, c):
            skipped.append((c["csv"], name, "overseas/unpublished"))
            continue
        conf = r["confidence"].strip().lower()
        if c["csv"] == "boxes":
            if conf not in ("verified", "partial"): sys.exit(f"ERROR: refusing to publish box {name!r} with confidence {conf!r}")
            status = conf
            if c.get("status") and c["status"] != status: sys.exit(f"ERROR: status mismatch for {name}")
            src = r["price_source_url"] or r["website"] or r["cf_listing_url"]
            extra = [("CrossFit official affiliate list", r["cf_listing_url"])] if r["cf_listing_url"] and r["cf_listing_url"] != src else []
            addr = r["address"]
            kind_key = "box"
            csv_amount = won(r["drop_in_price_krw"]); site = r["website"] or ""; book = r["booking_url"] or ""
            chk = r.get("official_check_date", "")
            cf_ok = r.get("cf_official_check") == "yes" and bool(r.get("cf_official_url")); hy_ok = r.get("hyrox_official_check") == "yes" and bool(r.get("hyrox_official_url"))
            off = dict(date=chk, cf=r.get("cf_official_url", "") if cf_ok else "", hyrox=r.get("hyrox_official_url", "") if hy_ok else "")
            if cf_ok: extra = [("CrossFit official affiliate page", off["cf"])]
            if hy_ok: extra = extra + [("HYROX official gym list", off["hyrox"])]
        else:
            if not conf.startswith("high"): sys.exit(f"ERROR: refusing to publish sauna {name!r} with confidence {conf!r}")
            status = c["status"]
            src = r["source_url"]; extra = []; addr = ""
            kind_key = "sauna"; off = dict(date="", cf="", hyrox="")
            csv_amount = won(r["price_krw"]); site = r["website"] or ""; book = ""
        x = en.get(c["slug"])
        if x is None: sys.exit(f"ERROR: no English copy for {c['slug']} in venues_en.json")
        if len(x["facts"]) != len(c["facts"]): sys.exit(f"ERROR: English facts mismatch for {c['slug']}")
        lv = parse_evidence_date(r["last_verified"])
        evidence = dict(confidence=conf, source=src, last_verified=lv, c=c, slug=c["slug"], website=site)
        price_key, price_term = bind_headline_price(x["facts"], csv_amount)
        price_claim = resolve_publication(evidence, price_key, price_term, today) if price_term else None
        price = csv_amount if price_claim else None
        ptxt = csv_amount if price_term else PENDING
        def fill(s): return s.replace("{price}", ptxt)
        facts = [[k, en_fact(k, fill(v), en_only(x["location"]))] for k, v in x["facts"]]
        facts_ko = [[k, v] for k, v in c["facts"]]
        v = dict(name=name, kind_key=kind_key, kind=KIND_EN[c["kind"]], status=status, title=en_only(x["title"]), title_ko=c["title"],
                 city=r["city"], city_ko=CITY_EN.get(r["city"], r["city"]), city_key=CITY_KEY.get(r["city"], r["city"].lower()),
                 location=en_only(x["location"]), location_ko=c["location"], area=x.get("area", ""), summary=x["summary"], facts=facts, facts_ko=facts_ko, tips=x.get("tips", []), unverified=[fill(u) for u in x.get("unverified", [])],
                 tags=x.get("tags", []), price=price, price_key=price_key,
                 price_term=price_term if price_claim else None, price_checked=price_claim.checked_on if price_claim else None,
                 price_label=x.get("price_label", "Price"),
                 summary_ko=c.get("summary", ""), tips_ko=c.get("tips", []), unverified_ko=c.get("unverified", []),
                 price_label_ko=c.get("price_label", "요금"), kind_ko=c["kind"], price_caveat_ko=c.get("price_caveat", ""),
                 stale=is_outdated(lv, today), extra_sources=extra,
                 booking=book, address=addr, hyrox=c.get("hyrox") is True, pick=bool(c.get("pick")),
                 price_caveat=x.get("price_caveat", ""), sub=("box" if kind_key == "box" else (c.get("sub") or ("hotel" if "호텔" in c["kind"] else "boutique"))),
                 flags=c.get("flags", {}), order=len(venues), off=off, **evidence)
        v["sunday"], v["sunday_evidence"] = resolve_sunday(v, today)
        venues.append(v)
    for kind in rows:
        for name, r in rows[kind].items():
            if name not in content: skipped.append((kind, name, r["confidence"][:28]))
    events = []
    for name, c in ev_content.items():
        if name.startswith("_"): continue
        r = next((x for x in read_csv("events.csv") if x["name"] == name), None)
        if r is None: sys.exit(f"ERROR: event {name!r} not in events.csv")
        if not is_korea_entry(r, c, allow_online=True):
            continue
        conf = r["confidence"].lower()
        if not (conf.startswith("verified") or conf.startswith("dates verified")): sys.exit(f"ERROR: refusing to publish event {name!r} ({conf})")
        s, e = ymd(r["start_date"]), ymd(r["end_date"])
        x = ev_en.get(c["slug"])
        if x is None or len(x["facts"]) != len(c["facts"]): sys.exit(f"ERROR: English copy missing/mismatched for event {c['slug']}")
        events.append(dict(c=c, name=name, slug=c["slug"], title=x["title"], kind=x["kind"], start=s, end=e, city=x["city"], venue=x["venue"],
                           facts=x["facts"], note=x.get("note", ""), url=c["official_url"], source_label=x["source_label"],
                           last_verified=ymd(r["last_verified"]), feature=bool(c.get("feature")),
                           title_ko=c["title"], kind_ko=c["kind"], city_ko=c["city"], venue_ko=c["venue"],
                           facts_ko=c["facts"], note_ko=c.get("note", ""), source_label_ko=c["source_label"]))
    events.sort(key=lambda x: x["start"])
    ev_skipped = [r["name"] for r in read_csv("events.csv") if r["name"] not in ev_content]
    return venues, events, skipped, ev_skipped

# ------------------------------------------------------------------ verified feeds (data/verified/*.json)
CAT_LABEL = {"hyrox": "HYROX", "crossfit": "CrossFit", "run": "Run", "sauna": "Sauna", "yoga": "Yoga", "other": "Event"}
CAT_SHAPE = {"hyrox": '<rect x="2" y="2" width="10" height="10" rx="2"/>', "crossfit": '<path d="M7 1.5 12.5 12h-11z"/>',
             "run": '<circle cx="7" cy="7" r="5.5"/>', "sauna": '<path d="M1.5 9.5a5.5 5.5 0 0 1 11 0z"/>',
             "yoga": '<path d="M7 1 13 7 7 13 1 7z"/>', "other": '<circle cx="7" cy="7" r="3"/>'}
NEW_TAB = '<span class="vh"> (opens in a new tab)</span>'
def cat_icon(c): return f'<svg class="vshape" viewBox="0 0 14 14" width="14" height="14" aria-hidden="true" focusable="false">{CAT_SHAPE[c]}</svg>'
class EventInventory(NamedTuple):
    published: list
    upcoming: list
    feed_only: list
    calendar: list
    warnings: list


def reconcile_events(events, vevents, today):
    """Resolve validated feed schedules against curated identities, including past features."""
    main = {}
    for event in events:
        if event.get("overseas") or event.get("published", True) is False:
            continue
        if event["slug"] in main:
            raise ValueError(f'Duplicate curated event slug: {event["slug"]}')
        main[event["slug"]] = dict(event)

    groups = {}
    for row in vevents:
        if row["end"] >= today:
            groups.setdefault(row["id"], []).append(row)

    feed_only, warnings = [], []
    for slug, rows in sorted(groups.items()):
        curated = main.get(slug)
        schedules = sorted({(r["start"], r["end"]) for r in rows})
        if curated:
            selected = curated["start"], curated["end"]
            for start, end in schedules:
                if (start, end) != selected:
                    warnings.append(f"{slug}: conflicting feed dates {start}–{end}, keeping curated {selected[0]}–{selected[1]}")
            rows = [r for r in rows if (r["start"], r["end"]) == selected]
            primary = curated["url"], curated["last_verified"]
            card = curated
        else:
            if len(schedules) > 1:
                dates = ", ".join(f"{a}–{b}" for a, b in schedules)
                warnings.append(f"{slug}: conflicting feed dates {dates}, excluded")
                continue
            # Keep one complete record, with a stable tie-break for equally recent checks.
            card = dict(max(rows, key=lambda r: (r["verified_on"], sorted(r.items()))))
            primary = card["source_url"], card["verified_on"]
            card.update(slug=slug, url=card["official_url"], last_verified=card["verified_on"],
                        source_label=card["source_url"])
            feed_only.append(card)
        card["schedule_sources"] = sorted({(r["source_url"], r["verified_on"]) for r in rows} - {primary})

    def order(e): return e["start"], e["slug"]
    upcoming = sorted((e for e in main.values() if e["end"] >= today), key=order)
    feed_only.sort(key=order)
    return EventInventory(list(main.values()), upcoming, feed_only, sorted(upcoming + feed_only, key=order), warnings)


def schedule_evidence(e, today):
    label = "일정 출처" if LC.is_ko() else "Schedule source"
    checked = "확인" if LC.is_ko() else "Checked"
    return "".join(f'<br><a href="{E(url)}" rel="noopener noreferrer">{label}</a> · {checked} {dot(date)} {freshness(date, today)}'
                   for url, date in e.get("schedule_sources", ()))


def vevent_card(e, today):
    s, n = e["start"], e["end"]
    day = str(s.day) if s == n else (f"{s.day}–{n.day}" if (s.year, s.month) == (n.year, n.month) else str(s.day))
    _, status = event_lifecycle(e, today)
    end_year = f" {n.year}" if s.year != n.year else ""
    till = f'<span class="vtill">to {MON[n.month]} {n.day}{end_year}</span>' if (s.year, s.month) != (n.year, n.month) else ""
    yr = f" {s.year}" if s.year != today.year or end_year else ""
    price = f'<p class="vnote">{E(e["price_note"])}</p>' if e["price_note"] else ""
    return (f'<article class="vcard" id="v-{e["id"]}" data-event-card {event_attrs(e, today)}><time class="vdate" datetime="{s.isoformat()}"><span class="vmon">{MON[s.month]}{yr}</span><span class="vday">{day}</span>{till}</time>'
            f'<div class="vbody"><span class="vcat vcat-{e["category"]}">{cat_icon(e["category"])}{CAT_LABEL[e["category"]]}</span> <b data-event-status>{status}</b><h3>{E(e["title"])}</h3>'
            f'<p class="vloc">{E(e["city"])} · {E(e["venue"])}</p>{price}<p class="vmeta">{("확인" if LC.is_ko() else "Checked")} {dot(e["verified_on"])} · <a href="{E(e["source_url"])}" rel="noopener noreferrer">{shown("Source")}</a> {freshness(e["verified_on"], today)}{schedule_evidence(e, today)}</p></div>'
            f'<a class="vcta" href="{E(e["official_url"])}" target="_blank" rel="noopener noreferrer">{("공식 페이지" if LC.is_ko() else "Official page")}<span class="vh"> for {E(e["title"])}</span>{NEW_TAB} <span aria-hidden="true">↗</span></a></article>')
PLAT = {"instagram": "Instagram", "youtube": "YouTube", "other": "Profile"}
def initials(name):
    w = [x for x in re.split(r"[\s._-]+", name) if x]
    return "".join(x[0] for x in w[:2]).upper() or "?"
def creator_card(c, today):
    c = dict(c, display_name=en_only(c["display_name"]) or c["handle"].lstrip("@"))
    focus = " · ".join(CAT_LABEL.get(f, f.capitalize()) for f in c["focus"])
    city = f' · {E(c["city"])}' if c["city"] else ""
    return (f'<article class="vcard vcreator" id="c-{c["id"]}"><span class="vinit" aria-hidden="true">{E(initials(c["display_name"]))}</span>'
            f'<div class="vbody"><h3>{E(c["display_name"])}</h3><p class="vloc">{E(c["handle"])} · {PLAT[c["platform"]]}</p>'
            f'<p class="vfocus">{E(focus)}{city}</p><p class="vmeta">{("확인" if LC.is_ko() else "Checked")} {dot(c["verified_on"])} {freshness(c["verified_on"], today)}</p></div>'
            f'<a class="vcta" href="{E(c["profile_url"])}" target="_blank" rel="noopener noreferrer">{("보기" if LC.is_ko() else "View")}<span class="vh"> {E(c["display_name"])} on {PLAT[c["platform"]]}</span>{NEW_TAB} <span aria-hidden="true">↗</span></a></article>')
def vevents_section(vevents, today):
    if not vevents: return ""
    heading = "다가오는 일정" if LC.is_ko() else "Coming up"
    note = "공식 페이지만" if LC.is_ko() else "Official pages only"
    return (f'<section class="sec vsec" data-events-feed aria-labelledby="vev-h"><div class="sec-h"><h2 id="vev-h">{heading}</h2></div>'
            f'<div class="vlist">{"".join(vevent_card(e, today) for e in vevents)}</div>'
            f'<p class="muted">{note}</p></section>')

# ------------------------------------------------------------------ html pieces
CREATORS_LINK = '<a href="/creators/">Creators</a>'
IG_URL = "https://www.instagram.com/hanset.mag/"
IG_SVG = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true" focusable="false"><rect x="3" y="3" width="18" height="18" rx="5"/><circle cx="12" cy="12" r="4"/><circle cx="17.3" cy="6.7" r="1.1" fill="currentColor" stroke="none"/></svg>'
IG_ATTRS = f'href="{IG_URL}" target="_blank" rel="noopener noreferrer" aria-label="HANSET on Instagram @hanset.mag"'

TABS = (("sauna", "Sauna"), ("crossfit", "CrossFit"), ("hyrox", "HYROX"), ("gym", "Gym"), ("magazine", "Magazine"))
TAB_PATHS = {
    "sauna": '<path d="M5 19h14M7 15c-4-4 4-5 0-10m5 10c-4-4 4-5 0-10m5 10c-4-4 4-5 0-10"/>',
    "crossfit": '<path d="M3 12h18M5 6v12m3-10v8m8-8v8m3-10v12"/>',
    "hyrox": '<path d="m4 8 4-3 5 4-3 4 5 6m-5-6-6 5m9-9 4 3h4"/><circle cx="15" cy="4" r="2"/>',
    "gym": '<path d="m7 7 10 10M3 7l4-4m-2 9 7-7m0 14 7-7m-2 9 4-4"/>',
    "magazine": '<path d="M12 5v15M3 4c4-1 6 0 9 1 3-1 5-2 9-1v15c-4-1-6 0-9 1-3-1-5-2-9-1z"/>',
}


def tab_icon(key):
    return ('<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            f'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">{TAB_PATHS[key]}</svg>')


def venue_categories(v):
    """Only published records enter here; never infer HYROX from a name/directory."""
    out = []
    kind = v["c"]["kind"]
    if v["kind_key"] == "sauna": out.append("sauna")
    if kind == "크로스핏 박스": out.append("crossfit")
    if v["c"].get("hyrox") is True: out.append("hyrox")
    if kind == "HYROX·스트렝스 짐" and any(k == "Open gym" and evidence_status(v, val) == "fact" for k, val in v["facts"]):
        out.append("gym")
    return out


def search_text(v):
    return " ".join((v["title"], v["title_ko"], v.get("name") or v["title"], v["location"], v["location_ko"],
                     v["area"], v["city"], CITY_KO.get(v["city"], ""), v["kind"], v["c"]["kind"],
                     " ".join(venue_categories(v)))).lower()


def category_body(key, label, venues, today):
    header = f'<div class="category-head"><h1>{label}</h1></div>'
    safety = f'<p class="safety">{safety_text()}</p>' if key == "sauna" else ""
    if not venues:
        empty = "0곳" if LC.is_ko() else "0 places"
        return header + f'<p class="count">{empty}</p><div class="empty"><p>{shown("Coming soon")}</p></div>' + safety
    count = f"{len(venues)}곳" if LC.is_ko() else f'{len(venues)} {"place" if len(venues) == 1 else "places"}'
    search = shown("Search name or area")
    return (header + f'<form class="filters category-search" role="search"><label class="vh" for="f-q">{search}</label>'
            f'<input id="f-q" name="q" type="search" placeholder="{search}" autocomplete="off"></form>'
            f'<p class="count" id="f-count" role="status" aria-live="polite">{count}</p>'
            f'<h2 class="vh">{shown("Places")}</h2><div class="grid" id="finder-list">{"".join(venue_card(v, today) for v in venues)}</div>'
            f'<div class="empty" id="f-empty" hidden><p>{shown("No matching places.")}</p>'
            f'<button type="button" class="btn btn-d" data-reset>{shown("Clear search")}</button></div>' + safety)


def evidence_status(v, value):
    """Legacy public evidence only, following twin's fact/source_claim/unverified boundary.

    A venue-wide verification badge does not verify every field. Private twin stores
    are deliberately not imported: only the operations-owned published fields are used.
    """
    if not value or re.search(r"not confirmed|not verified|not yet|pending|unconfirmed|unverified|not stated|not announced|not listed|conflict|확인 중", value, re.I):
        return "unverified"
    if re.search(r"third.party|blog|roundup|source claim|not official|venue reply|hotel reply", value, re.I):
        # A future reply/booking procedure is not a received venue reply.
        if not re.search(r"awaiting official hotel reply|after an email reply|official page and hotel reply", value, re.I):
            return "source_claim"
    url = (v.get("source") or "").lower()
    if any(token in url for token in ("realtime.seoul", "blog.", "hospitalk.net", "crossfit.com/gym/", "hyrox.com/")):
        return "source_claim"
    # Keep the CSV's verification provenance: a plausible URL is not verification.
    # As in legacy intake, an official-page confidence marker is positive evidence;
    # an explicit non-official/unreachable marker always takes precedence.
    confidence = v.get("confidence", v.get("status", "")).strip().lower()
    official = confidence == "verified" or (
        confidence.startswith("high") and "official" in confidence and
        not re.search(r"not official|third.party|roundup|unreachable|licence record only|instagram|operator-run", confidence))
    if url and official:
        return "fact"
    return "source_claim" if url else "unverified"


def display_value(v, key, value):
    # Third-party prices and hours never become public copy, even as clues.
    if re.search(r"third.party|unverified clue|blog", value, re.I) and (
            re.search(r"price|hours|closed|day pass", key, re.I) or "₩" in value or
            re.search(r"\b24\s*(?:h\b|hours)|\b\d{1,2}:\d{2}\b", value, re.I)):
        return "Unconfirmed (official price / hours unavailable)"
    return value or UNKNOWN


def _cold_plunge(key, value):
    """Bind the temperature to the bath, not a sauna or a cold shower.

    Shared by the amenity badge and the rapid-cold-plunge decision so both
    agree on the single ≤15°C definition."""
    text = (key + ": " + value).lower()
    if "급냉탕" in text: return True
    matches = re.findall(r"cold (?:bath|plunge|pool)(?: temperature)?[\s:=(]*(\d+(?:\.\d+)?)(?:\s*[~–-]\s*(\d+(?:\.\d+)?))?\s*(?:°\s*c|℃)", text)
    return bool(matches) and all(float(t) <= 15 for pair in matches for t in pair if t)


def amenity_labels(v):
    """Small, conservative badges from positive own-source statements only."""
    rows = [(k.lower(), val.lower()) for k, val in v["facts"] if evidence_status(v, val) == "fact"]
    # Reject the whole ambiguous/negative row instead of guessing a positive clause.
    rows = [(k, val) for k, val in rows if not re.search(r"\bno\b|\bnot\b|unavailable|except|without", val)]
    labels = []
    def has(pattern): return any(re.search(pattern, k + " " + val) for k, val in rows)
    if v["kind_key"] == "sauna":
        cold = any(_cold_plunge(k, val) for k, val in rows)
        if cold: labels.append(shown("Great cold plunge"))
        if has(r"dry (?:and wet )?sauna|wet and dry sauna|건식"): labels.append(shown("Dry sauna"))
        if has(r"wet (?:and dry )?sauna|dry and wet (?:\(steam\) )?sauna|steam sauna|습식"): labels.append(shown("Wet/Steam"))
        if has(r"private sauna|one.person sauna|sauna for one"): labels.append(shown("Private"))
    else:
        if has(r"\bshowers?\b"): labels.append(shown("Showers"))
        if has(r"\bparking\b"): labels.append(shown("Parking"))
        if has(r"drop.in.*(?:welcome|available|book|₩)|(?:welcome|book).*drop.in"): labels.append(shown("Drop-in OK"))
        if has(r"english.speaking coach|coach.*speaks english|english coach"): labels.append(shown("English coach"))
    return labels


def amenity_badges(v, limit=None):
    labels = amenity_labels(v)
    aria = "확인된 편의" if LC.is_ko() else "Verified amenities"
    return ('<div class="amenity-badges" aria-label="' + aria + '">' +
            "".join(badge(label) for label in labels[:limit]) + '</div>') if labels else ""


class FieldStatus(NamedTuple):
    status: str   # "yes" | "no" | "conditional" | "unknown"
    value: str    # raw English evidence text ("" if none) — feeds fact_provenance
    note:  str    # short restriction text for compact surfaces ("" if none)


_ACCESS_CONDITION = re.compile(
    r"\b(?:advance\s+)?(?:reservation|booking)|request\s+form"
    r"|\b(?:email|dm|form|appointment|apply|reserve)\b", re.I)
_GENDER_NOTE = re.compile(r"\b(?:adult\s+)?(?:men|women)(?:\s+only)?\b", re.I)
_COLD_KEY = re.compile(r"cold (?:bath|plunge|pool)|급냉탕", re.I)
_COLD_NEGATIVE = re.compile(r"\bno\b|\bnot\b|없음|없어요|not have", re.I)


def _access_polarity(text):
    """Classify a positive/negative access statement. Pending wins over "no"."""
    t = (text or "").strip()
    if (not t or not _is_confirmed(t) or PENDING_CLAIM.search(t)
            or t.lower().rstrip(".") in ("unknown", "n/a", "not applicable", "tbd")):
        return "unknown"
    low = t.lower()
    if low.startswith("no"):
        return "no"
    if low.startswith("yes"):
        return "conditional" if _ACCESS_CONDITION.search(t) else "yes"
    return "unknown"


def _access_note(status, text):
    if status == "yes":
        m = _GENDER_NOTE.search(text)
        return m.group(0).strip() if m else ""
    if status == "conditional":
        m = _ACCESS_CONDITION.search(text)
        return m.group(0).strip() if m else ""
    return ""


def _officially_supported(v, raw, today):
    # A positive "yes" needs fact + no reply + a dated official check, and must
    # carry no non-official marker ("operator profile", "Source claim", …).
    return (guide_policy_supported(v, raw, today)
            and not NON_OFFICIAL.search(raw)
            and not REPLY_CITATION.search(raw))


def _access_decision(v, raw, today):
    status = _access_polarity(raw)
    note = _access_note(status, raw)
    if status == "yes":
        return FieldStatus("yes", raw, note) if _officially_supported(v, raw, today) else FieldStatus("unknown", raw, "")
    if status == "conditional":
        # Positive with a reservation/booking condition; a claim needs a usable source.
        if evidence_status(v, raw) == "unverified":
            return FieldStatus("unknown", raw, "")
        return FieldStatus("conditional", raw, note)
    if status == "no":
        return FieldStatus("no", raw, "")
    return FieldStatus("unknown", raw, "")


def _english_support(v, raw, today):
    if not raw or not _is_confirmed(raw) or PENDING_CLAIM.search(raw):
        return FieldStatus("unknown", raw, "")
    if raw.strip().lower().startswith("no"):
        return FieldStatus("no", raw, "")
    if _officially_supported(v, raw, today):
        return FieldStatus("yes", raw, "")
    return FieldStatus("conditional", raw, "")


def _rapid_cold_plunge(v):
    """Split 급랭탕 (cold plunge ≤ 15°C) from regular cold baths and cold showers."""
    positive = negative = None
    for k, val in v["facts"]:
        if not _COLD_KEY.search(k):
            continue
        if _COLD_NEGATIVE.search(val):
            negative = negative or val
        elif evidence_status(v, val) == "fact" and _cold_plunge(k, val):
            positive = positive or val
    if positive is not None:
        return FieldStatus("yes", positive, "")
    if negative is not None:
        return FieldStatus("no", negative, "")
    return FieldStatus("unknown", "", "")


def access_decisions(v, today):
    """One language-neutral pass, splitting drop-in, sauna entry, English and cold."""
    data = FOREIGNER.get(v["slug"], {})
    if v["kind_key"] == "box":
        gym = _access_decision(v, data.get("dropin") or "", today)
    else:
        gym = FieldStatus("unknown", "", "")
    if v["kind_key"] == "sauna":
        raw = data.get("public_access") if "public_access" in data else data.get("dropin") or ""
        sauna = _access_decision(v, raw, today)
    else:
        sauna = FieldStatus("unknown", "", "")
    english = _english_support(v, data.get("english") or "", today)
    cold = _rapid_cold_plunge(v) if v["kind_key"] == "sauna" else FieldStatus("unknown", "", "")
    return {"gym_drop_in": gym, "sauna_non_guest": sauna,
            "english_support": english, "rapid_cold_plunge": cold}


def access_status_label(fs, kind_key):
    if fs.status == "yes":
        return shown("Open to drop-in") if kind_key == "box" else shown("Open to visitors")
    if fs.status == "conditional":
        return shown("Conditional")
    if fs.status == "no":
        return shown("Guests only")
    return shown("Pending")


def visitors_cell(v, today):
    dec = access_decisions(v, today)
    fs = dec["gym_drop_in"] if v["kind_key"] == "box" else dec["sauna_non_guest"]
    label = access_status_label(fs, v["kind_key"])
    if fs.status == "yes" and fs.note:
        return label + " · " + shown(fs.note)
    return label


def cold_cell(v, today):
    fs = access_decisions(v, today)["rapid_cold_plunge"]
    if fs.status == "yes":
        return shown("Yes")
    if fs.status == "no":
        return shown("No")
    return shown("Pending")


def save_button(v):
    return (f'<button type="button" class="save-btn" data-save="{E(v["slug"])}" '
            f'data-title="{E(v["title"])}" aria-pressed="false">{shown("Save")}</button>')


def fact_strip(v, today):
    price, evidence = compact_price(v, today)
    price = price or E(shown("Pending"))
    visitor = visitors_cell(v, today)
    cold = cold_cell(v, today)
    checked = dot(v["last_verified"]) if v["last_verified"] else shown("date not confirmed")
    source = source_host_label(v["source"]) if v.get("source") else shown("Pending")
    if LC.is_ko() and source == "Official page":
        source = "공식 페이지"
    cells = ((shown("Checked"), E(checked)), (shown("Price"), price), (shown("Visitors"), E(visitor)),
             (shown("Rapid cold plunge"), E(cold)), (shown("Source"), E(source)))
    items = "".join(f'<li><span>{label}</span><b>{value}</b></li>' for label, value in cells)
    aria = "확인된 사실" if LC.is_ko() else "Checked facts"
    return f'<ul class="fact-strip spec-grid" aria-label="{aria}">{items}</ul>{evidence}'


def venue_image_path(v):
    """Consume optional assets from the separate image job; never generate images."""
    for extension in ("webp", "png"):
        path = VENUE_SKETCH / f'{v["slug"]}.{extension}'
        if path.is_file(): return path
    return None


def venue_media(v):
    path = venue_image_path(v)
    if path:
        alt = ("손그림: " + v["title"]) if LC.is_ko() else v["title"]
        return (f'<img class="card-image venue-image" src="/assets/venue-sketch/{E(path.name)}" '
                f'width="800" height="600" loading="lazy" decoding="async" alt="{E(alt)}">')
    return '<div class="card-image card-placeholder" aria-hidden="true"></div>'


ARTICLE_IMAGE = re.compile(r"Image: (/assets/img/magazine/[\w.-]+) \| (.+)")
DEFAULT_IMAGE = "/assets/img/og-image.png"


def social_metadata(path, title, *, venue=None, article=None, listing=None):
    """Only include public fields. Contact information is confined to the homepage publisher."""
    url = SITE_URL + path
    brand = LC.brand()
    home = U("/")
    publisher = {"@type": "Organization", "name": brand, "url": SITE_URL + "/"}
    image, alt = DEFAULT_IMAGE, ("한셋 - 크로스핏 박스 손그림 평면도" if LC.is_ko() else "HANSET - hand-drawn floor plan of a CrossFit box")
    parent = None
    finder_label = KO.FINDER_LABEL if LC.is_ko() else FINDER_LABEL
    if path in ("/", "/ko/"):
        item = {"@type": "WebSite", "name": brand, "url": url,
                "publisher": {**publisher, "email": "hanset@soulbound.co.kr"}}
    elif listing is not None:
        item = {"@type": "ItemList", "url": url, "itemListElement": [
            {"@type": "ListItem", "position": i, "url": f'{SITE_URL}{U("/finder/" + v["slug"] + "/")}'}
            for i, v in enumerate(listing, 1)]}
    elif venue is not None:
        item = {"@type": "Place", "name": title, "url": url}
        parent = (finder_label, U("/finder/"))
        sketch = venue_image_path(venue)
        if sketch:
            image, alt = "/assets/venue-sketch/" + sketch.name, title
    elif article is not None:
        body = KO.ARTICLE["body"] if LC.is_ko() and article.get("slug") == KO.ARTICLE["slug"] else article["본문"]
        for block in re.split(r"\n\s*\n", body):
            match = ARTICLE_IMAGE.fullmatch(block.strip())
            if match and (ROOT / "static" / match[1].removeprefix("/assets/")).is_file():
                image, alt = match.groups()
                break
        item = {"@type": "Article", "headline": title, "url": url, "image": SITE_URL + image,
                "datePublished": article["date"], "dateModified": article.get("modified", article["date"]),
                "publisher": publisher}
        parent = (shown("Magazine"), U("/magazine/"))
    else:
        item = {"@type": "WebPage", "name": title, "url": url}
    nodes = [item]
    if parent:
        nodes.append({"@type": "BreadcrumbList", "itemListElement": [
            {"@type": "ListItem", "position": i, "name": name, "item": SITE_URL + route}
            for i, (name, route) in enumerate(((brand, home), parent, (title, path)), 1)]})
    tags = [f'<meta property="og:image" content="{E(SITE_URL + image)}">',
            f'<meta property="og:image:alt" content="{E(alt)}">']
    if image == DEFAULT_IMAGE:
        tags.append('<meta property="og:image:width" content="1200"><meta property="og:image:height" content="630">')
    if article is not None:
        tags.append(f'<meta property="article:published_time" content="{E(item["datePublished"])}">')
    for node in nodes:
        # Script data is raw text in HTML. Escape '<' even within JSON strings.
        encoded = json.dumps({"@context": "https://schema.org", **node}, ensure_ascii=False,
                             separators=(",", ":"), allow_nan=False).replace("<", r"\u003c")
        tags.append(f'<script type="application/ld+json">{encoded}</script>')
    return "".join(tags)


class Site:
    def __init__(self, today, release, *, pretendard=False, lang="en"):
        self.today, self.release = today, release
        self.lang = lang
        self.pages = {}  # path -> html
        self.modified = {}  # known content dates only, never the build timestamp
        self.noindex = set()  # pages kept out of canonical/sitemap even in release (e.g. /join/welcome/)
        self.creators = False
        self.feature = None
        self.pretendard = pretendard
        self.css = (ROOT / "static/css/site.css").read_bytes()
        if pretendard:
            font_faces = "".join(
                f'@font-face{{font-family:"Pretendard";font-weight:{weight};font-style:normal;font-display:swap;'
                f'src:url(/assets/fonts/{pretendard_filename(weight)}) format("woff2")}}\n'
                for weight in PRETENDARD_WEIGHTS
            )
            self.css = font_faces.encode("utf-8") + self.css
        self.css_version = content_ver(self.css)

    def head(self, title, desc, path, noindex=False, *, venue=None, article=None, listing=None):
        brand = LC.brand()
        full = title if title.startswith((BRAND_EN, "한셋", brand)) else f"{title} · {brand}"
        indexable = self.release and not noindex
        robots = "" if indexable else '<meta name="robots" content="noindex,nofollow">\n'
        canon = f'<link rel="canonical" href="{SITE_URL}{path}">\n' if indexable else ""
        alts = hreflang_links(path) + "\n" if indexable and path != "/404.html" else ""
        pretendard_preload = (
            f'<link rel="preload" href="/assets/fonts/{pretendard_filename(400)}" as="font" type="font/woff2" crossorigin>'
            if self.pretendard else ""
        )
        og_type = "article" if article is not None else "website"
        og = (f'<meta property="og:type" content="{og_type}"><meta property="og:site_name" content="{brand}">'
              f'<meta property="og:title" content="{E(full)}"><meta property="og:description" content="{E(desc)}">'
              + (f'<meta property="og:url" content="{SITE_URL}{path}"><meta property="og:locale" content="{LC.og_locale()}">'
                 f'<meta name="twitter:card" content="summary_large_image">' if indexable else ""))
        if indexable and path != "/404.html":
            og += social_metadata(path, title, venue=venue, article=article, listing=listing)
        return (f'<!doctype html><html lang="{LC.html_lang()}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
                f'<title>{E(full)}</title><meta name="description" content="{E(desc)}">\n{robots}{canon}{alts}{og}'
                f'<meta name="msvalidate.01" content="5986AEB0A3C1E9F1E558DA5CA02E1CE0" /><meta name="theme-color" content="#FAF9F5" media="(prefers-color-scheme: light)"><meta name="theme-color" content="#17140F" media="(prefers-color-scheme: dark)"><link rel="icon" href="/favicon.svg" type="image/svg+xml">'
                f'{pretendard_preload}'
                f'<link rel="preload" href="/assets/fonts/Anton/Anton-Regular.woff2" as="font" type="font/woff2" crossorigin>'
                f'<link rel="preload" href="/assets/fonts/Excalifont/Excalifont-Regular.woff2" as="font" type="font/woff2" crossorigin>'
                f'<link rel="stylesheet" href="/assets/css/site.css?v={self.css_version}"></head>')

    def nav(self, active, path="/"):
        tabs_src = KO.TABS if LC.is_ko() else TABS
        tabs = "".join(f'<a href="{U("/" + key + "/")}"' + (' aria-current="page"' if active == key else '')
                       + f'>{tab_icon(key)}<span>{label}</span></a>' for key, label in tabs_src)
        skip = shown("Skip to content")
        explore = shown("Explore")
        return (f'<a class="skip" href="#main">{skip}</a><header class="site-header"><div class="wrap">'
                f'<a class="brand" href="{U("/")}">{LC.brand()}</a><nav class="section-tabs" aria-label="{explore}">{tabs}</nav>'
                f'<div class="header-tools">{lang_switch(path)}<a href="{U("/finder/")}">{shown("Finder")}</a><a href="{U("/saved/")}">{shown("Saved")}</a></div>'
                '</div></header>')

    def foot(self, active):
        feature_link = f'<a href="{U("/hyrox-seoul/")}">{shown("Event guide")}</a>' if self.feature else ""
        creators = f'<a href="{U("/creators/")}">{shown("Creators")}</a>' if self.creators else ""
        tagline = "운동하고, 땀 흘리고, 한 세트." if LC.is_ko() else "Train. Sweat. One set."
        note = ("가격과 휴무일은 바뀌어요. 모든 항목에 확인일과 출처가 있어요. 가기 전에 업장에 확인해 주세요."
                if LC.is_ko() else "Prices and closing days change. Every entry shows its check date and source. Confirm with the venue before you go.")
        return (f'<footer class="site-footer"><div class="wrap"><strong class="site-title">{LC.brand()}</strong> · {tagline}'
                f'<div class="flinks"><a href="{U("/finder/")}">{shown("Finder")}</a><a href="{U("/saved/")}">{shown("Saved")}</a><a href="{U("/join/")}">{shown("Join")}</a><a href="{U("/about/")}">{shown("About")}</a><a href="{U("/guide/")}">{shown("Guide")}</a><a href="{U("/archive/")}">{shown("Venue Sketches")}</a><a href="{U("/events/")}">{shown("Events")}</a>{creators}{feature_link}<a href="{U("/faq/")}">{shown("FAQ")}</a><a href="{U("/corrections/")}">{shown("Corrections")}</a>'
                f'<a href="{U("/privacy/")}">{shown("Privacy")}</a></div>'
                f'<p class="fsocial"><a class="ig ig-f" {IG_ATTRS}>{IG_SVG}<span>@hanset.mag</span></a></p>'
                f'<p>{note}</p>'
                f'<p>© 2026 {LC.brand()}</p></div></footer>')

    def add(self, path, title, desc, body, active="", scripts=(), noindex=False, *,
            venue=None, article=None, listing=None):
        path = U(path) if path != "/404.html" else path
        if noindex: self.noindex.add(path)
        dates = []
        if article is not None:
            dates.append(ymd(article.get("modified", article["date"])))
        if venue is not None:
            dates.extend((venue["last_verified"], venue["price_checked"]))
            if venue["sunday"] != "unk":
                dates.append(venue["sunday_evidence"].checked_on)
            closure = CLOSED_ALL.get(venue["slug"])
            if closure_is_active(closure, self.today) and venue_closure_applies(venue, closure):
                dates.append(parse_evidence_date(closure["checked"]))
        self.modified[path] = max((d for d in dates if d and d <= self.today), default=None)
        scripts = tuple(scripts) + (("saved.js",) if "saved.js" not in scripts else ())
        sc = "".join(f'<script src="/assets/js/{s}?v={asset_ver("js/"+s)}" defer></script>' for s in scripts)
        skip = shown("Skip to content")
        self.pages[path] = (self.head(title, desc, path, noindex, venue=venue, article=article, listing=listing)
            + (f'<body class="home"><a class="skip" href="#main">{skip}</a><main id="main" class="wrap">{body}</main>'
               '<footer class="home-footer"><a href="mailto:hanset@soulbound.co.kr">hanset@soulbound.co.kr</a></footer>'
               if active == "home" else f'<body class="{E(active) or "page"}">{self.nav(active, path)}<main id="main" class="wrap">{body}</main>{self.foot(active)}')
            + f'{sc}</body></html>')

def clip(t, n=160):
    """Meta description: never cut inside a word or number; prefer a sentence end."""
    if len(t) <= n: return t
    cut = t[:n]
    end = cut.rfind(". ")
    return cut[:end + 1] if end > n // 2 else cut[:cut.rfind(" ")].rstrip(" ,·—(") + "…"
def badge(txt, cls=""): return f'<span class="badge {cls}">{E(txt)}</span>'
def v_badges(v, today, full=False):
    b = []
    b.append(badge(shown("Box" if v["kind_key"] == "box" else "Sauna"), "badge-box" if v["kind_key"] == "box" else "badge-sauna"))
    b.append(badge(v["kind"]))
    if v["c"].get("opening_soon"): b.append(badge(shown("Opening soon"), "badge-part"))
    b.append(freshness(v["last_verified"], today))
    return '<div class="chips">' + "".join(b) + "</div>"
def off_html(v, today):
    o = v["off"]
    raw = o.get("date") or ""
    checked = parse_evidence_date(raw)
    checked_text = raw if checked else f'{raw} (date not confirmed)'.strip()
    checked_word = "확인" if LC.is_ko() else "Checked"
    official = shown("Official list")
    if LC.is_ko() and not checked:
        checked_text = f'{raw} (날짜 확인 중)'.strip()
    return "".join(f'<div class="off">✓ {E(shown(label))} · {checked_word} {E(checked_text)} · '
                   f'<a href="{E(o[key])}" rel="noopener noreferrer">{official}</a> {freshness(checked, today)}</div>'
                   for key, label in (("cf", "CrossFit affiliate verified"), ("hyrox", "HYROX official gym list verified")) if o[key])
SUN_TXT = {"yes": "Open Sunday (verified)", "no": "Closed Sunday (verified)", "unk": "Sunday: not confirmed"}
SUNDAY_CLOSURE = "Sundays and public holidays"


class SundayEvidence(NamedTuple):
    status: str
    source_url: str
    checked_on: dt.date


class SundayClaim(NamedTuple):
    key: str
    value: str


class SundayStatus(NamedTuple):
    key: str
    value: str


class VisitorFact(NamedTuple):
    key: str
    value: str


VISITOR_FACT_IDS = {label: key for key, label in SAUNA_PKG_KEYS}
VISITOR_FACT_IDS.update({"Visitor access": "dropin", "English support": "english", "Tattoos": "tattoo"})

def map_url(v):
    return "https://map.naver.com/p/search/" + quote(v["title_ko"] + (" " + v["address"] if v["address"] else ""))

UNKNOWN = PENDING


def U(path):
    return LC.href(path)


def shown(text):
    return KO.label(text) if LC.is_ko() else text


def pending_text():
    return KO.PENDING if LC.is_ko() else PENDING


def safety_text():
    return KO.SAFETY if LC.is_ko() else SAFETY


def fill_ko_price(v, value):
    if "{price}" not in (value or ""):
        return value
    return value.replace("{price}", v["price"] if v.get("price") else KO.PENDING)


def korean_display_value(v, key, value):
    """Show Korean source copy when the English publication path already accepted the claim."""
    if not LC.is_ko():
        return value
    if not value or value == UNKNOWN or str(value).startswith(("Not confirmed", "Pending", "확인 중")):
        return KO.PENDING if (not value or value == UNKNOWN or str(value).startswith(("Not confirmed", "Pending"))) else value
    for (ek, ev), (_kk, kv) in zip(v.get("facts") or [], v.get("facts_ko") or []):
        if ek == key and (ev == value or fill_ko_price(v, kv) == value or kv == value):
            return fill_ko_price(v, kv)
        if ek == key:
            return fill_ko_price(v, kv)
    translated = KO.foreigner(value)
    if translated != value:
        return translated
    if value in KO.CLOSED:
        return KO.closed(value)
    return KO.label(value) if value in KO.LABELS else value


def localize_venues(venues):
    if not LC.is_ko():
        return venues
    out = []
    for v in venues:
        x = dict(v)
        x["title"] = v["title_ko"]
        x["location_en"] = v["location"]
        x["location"] = v["location_ko"]
        x["city_ko"] = CITY_KO.get(v["city"], v["city"])
        x["kind"] = v.get("kind_ko") or v["c"]["kind"]
        x["summary"] = v.get("summary_ko") or v["summary"]
        x["tips_en"] = list(v.get("tips") or [])
        x["tips"] = v.get("tips_ko") or v["tips"]
        x["unverified"] = v.get("unverified_ko") or v["unverified"]
        x["price_label"] = v.get("price_label_ko") or "요금"
        x["price_caveat"] = v.get("price_caveat_ko") or v.get("price_caveat", "")
        x["facts_ko"] = [[k, fill_ko_price(v, val)] for k, val in v["facts_ko"]]
        x["extra_sources"] = [(shown(label), url) for label, url in v.get("extra_sources") or []]
        out.append(x)
    return out


def localize_events(events):
    if not LC.is_ko():
        return events
    out = []
    for e in events:
        x = dict(e)
        x["title"] = e.get("title_ko") or e["title"]
        x["kind"] = e.get("kind_ko") or e["kind"]
        x["city"] = e.get("city_ko") or e["city"]
        x["venue"] = e.get("venue_ko") or e["venue"]
        x["facts"] = e.get("facts_ko") or e["facts"]
        x["note"] = e.get("note_ko") or e["note"]
        x["source_label"] = e.get("source_label_ko") or e["source_label"]
        out.append(x)
    return out


def lang_switch(path):
    current = "ko" if LC.is_ko() else "en"
    other = "en" if current == "ko" else "ko"
    here = LC.counterpart(path, current)
    there = LC.counterpart(path, other)
    kr = f'<a href="{LC.counterpart(path, "ko")}" hreflang="ko" lang="ko"' + (' aria-current="true"' if current == "ko" else "") + ">KR</a>"
    en = f'<a href="{LC.counterpart(path, "en")}" hreflang="en" lang="en"' + (' aria-current="true"' if current == "en" else "") + ">EN</a>"
    label = "언어" if LC.is_ko() else "Language"
    return f'<div class="lang-switch" role="group" aria-label="{label}">{kr}<span aria-hidden="true">/</span>{en}</div>'


def hreflang_links(path):
    en = SITE_URL + LC.counterpart(path, "en")
    ko = SITE_URL + LC.counterpart(path, "ko")
    return (f'<link rel="alternate" hreflang="en" href="{en}">'
            f'<link rel="alternate" hreflang="ko" href="{ko}">'
            f'<link rel="alternate" hreflang="x-default" href="{en}">')


def access_conflict(v):
    """Keep conflicting page/reply access claims unresolved, without picking a winner."""
    rows = [(k.lower(), val.lower()) for k, val in v["facts"]]
    denied = any(k in ("who can use", "non-guests", "entry") and
                 any(t in val for t in ("no outside guests", "no non-guests", "guests only"))
                 for k, val in rows)
    reply_access = any(k == "non-guests" and "reply" in val and
                       any(t in val for t in ("coupon", "welcome", "open to")) for k, val in rows)
    return denied and reply_access


def is_hours_key(key, value):
    key = key.lower()
    return (key.startswith("hours") or key in ("class times", "saturday", "sunday", "closed", "closed / adjusted",
            "timetable", "temporary closures", "public holidays", "hybrid class", "citizens' forest branch")
            or (key == "open gym" and "₩" not in value))


def fact_groups(v, today):
    """Map original conditions verbatim, with Sunday claims scoped to their evidence."""
    routed, _ = route_sunday_facts(v["facts"], v["facts_ko"])
    facts = [row for row in routed if row[1].strip()]
    visitor = FOREIGNER.get(v["slug"], {})
    dec = access_decisions(v, today)
    hours, access, rules = [], [], []
    for row in facts:
        k, val = row
        key = k.lower()
        if isinstance(row, SundayClaim) or is_hours_key(k, val):
            hours.append(row)
        elif key in ("who can use", "booking", "request", "entry", "non-guests", "capacity",
                     "session length", "time allowed", "types · length", "hotel guests", "language"):
            access.append((k, val))
        elif key in ("conditions", "house rules", "open-air bath rules", "age", "note", "status", "body scrub"):
            rules.append((k, val))
    hours.append(sunday_status_row(v))
    # Restrictions can be in tips rather than the facts table. Keep the whole tip.
    tips_en = v.get("tips_en") or v.get("tips") or []
    tips_show = v.get("tips") or []
    for i, tip in enumerate(tips_en):
        if re.search(r"tattoo|children|guardian|age[s]?\b|under \d|no pairs|can't share|one person|문신|어린이|보호자|나이|세 미만|1인|커플", tip, re.I):
            shown_tip = tips_show[i] if i < len(tips_show) else tip
            if not any(shown_tip == value or tip == value for _, value in rules + access):
                rules.append(("Entry restriction", shown_tip))
    tattoo = [(k, val) for k, val in facts + rules if "tattoo" in val.lower() or "tattoo" in k.lower()]
    tattoo_row = VisitorFact("Tattoos", visitor.get("tattoo") or UNKNOWN)
    if tattoo:
        key, value = tattoo[0]
        tattoo_row = (key if price_or_schedule(key, value) else "Tattoos", value)
    rules.insert(0, tattoo_row)
    access_facts = [(k, val) for k, val in access if k in ("Who can use", "Non-guests", "Entry")]
    has_public_access = v["kind_key"] == "sauna" and "public_access" in visitor
    if access_conflict(v):
        access.insert(0, ("Visitor access", UNKNOWN + " · Official page and venue reply differ; confirm with the venue."))
    elif has_public_access:
        pass  # the package loop below adds the "General public access" row (same source)
    else:
        fs = dec["gym_drop_in"] if v["kind_key"] == "box" else dec["sauna_non_guest"]
        value = fs.value if fs.status in ("yes", "conditional", "no") else UNKNOWN
        if not access_facts:
            access.insert(0, VisitorFact("Visitor access", value))
        elif (all(re.search(r"pending|not stated|not confirmed", val, re.I) for _, val in access_facts)
              or fs.status == "unknown"):
            access.insert(0, ("Visitor access", value))
    if v["kind_key"] == "sauna":
        for key, label in SAUNA_PKG_KEYS:
            if key not in visitor:
                continue
            value = visitor[key] if _is_confirmed(visitor[key]) else UNKNOWN
            if key in ("last_entry", "closures"):
                group = hours
            elif key in ("scrub_fee", "age_tattoo_attire"):
                group = rules
            else:
                group = access
            if (label, value) not in group:
                group.append(VisitorFact(label, value))
    if visitor.get("english") and not (v["kind_key"] == "sauna" and "english" in visitor) and not any(k == "Language" for k, _ in access):
        access.append(VisitorFact("English support", visitor["english"]))
    facilities = [(k, val) for k, val in facts if re.search(r"facilit|temperature|sauna|bath|amenit|equipment|floors|areas|sequence|concept", k, re.I)
                  and (k, val) not in hours + access + rules]
    programs = [(k, val) for k, val in facts if re.search(r"program|classes|beginner|hybrid|training", k, re.I)
                and (k, val) not in hours + access + rules + facilities]
    if v["kind_key"] == "sauna":
        # No measurements are inferred from a drawing, marketing summary or venue type.
        confirmed_facilities = [(k, val) for k, val in facilities if evidence_status(v, val) == "fact"]
        for label, pattern in (("Sauna temperature", r"sauna(?: temperature)?[\s:=(]*\d+\s*[°℃]"),
                               ("Cold bath temperature", r"cold (?:bath|plunge|pool)(?: temperature)?[\s:=(]*\d+\s*[°℃]"),
                               ("Hot / warm baths", r"(?:hot|warm) (?:bath|pool)")):
            if not any(re.search(pattern, k + " " + val, re.I) for k, val in confirmed_facilities):
                facilities.append((label, UNKNOWN))
        # 급랭탕 (rapid cold plunge ≤ 15°C) is a separate decision from the regular
        # cold-bath temperature row; "unknown" means unconfirmed, not "no facility".
        cold = dec["rapid_cold_plunge"]
        facilities.append(("Cold plunge", cold.value if cold.status in ("yes", "no") else UNKNOWN))
    return [("Hours & Closed", hours), ("Access / Booking", access), ("Visitor / Tattoo rules", rules),
            ("Facilities & temperatures", facilities), ("Programs", programs or [("Programs", UNKNOWN)])]


EVIDENCE_DATE = r"\b(?:\d{4}[-.]\d{2}[-.]\d{2}|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2},?\s+\d{4}|\d{1,2}/\d{1,2}(?!/\d))\b"
REPLY_CITATION = re.compile(
    r"\((?:official page and )?(?:venue|hotel) reply\b[^()]*\)"
    r"|(?:—|--)\s*(?:venue|hotel) reply\b[^\n()]*", re.I)

SUNDAY_OPEN = re.compile(r"Open (?:(?:on|every) )?Sundays?|Sundays?:? open|일요일 (?:정상 )?(?:영업|운영)", re.I)
SUNDAY_CLOSED = re.compile(
    r"Closed (?:(?:on|every) )?Sundays?|Sundays?:? closed|Sundays and public holidays|Closed Sat and Sun"
    r"|(?:매주 )?일요일 (?:휴무|및 공휴일)|일요일·공휴일|토\s*·\s*일 휴무", re.I)


def is_sunday_key(key):
    return key.lower() in ("sunday", "hours · sunday") or "일요일" in key


def sunday_claim_status(value, *, dedicated=False):
    """Recognize explicit legacy claims for comparison with evidence."""
    text = REPLY_CITATION.sub("", value).strip().removesuffix(".")
    text = re.sub(r"\s*(?:\(" + OFFICIAL_MARKER + r"[^()]*\)$|(?:—|--)\s*" + OFFICIAL_MARKER + r".*$)", "", text, flags=re.I)
    if SUNDAY_OPEN.fullmatch(text) or (dedicated and re.fullmatch(
            r"Open(?: \d{1,2}:\d{2}[–-]\d{1,2}:\d{2})?|(?:Classes at )?\d{1,2}:\d{2}(?:[–-]\d{1,2}:\d{2})?",
            text, re.I)):
        return "yes"
    if SUNDAY_CLOSED.fullmatch(text) or (dedicated and text.lower() in ("closed", "휴무")):
        return "no"
    return None


def sunday_row_statuses(row):
    key, value = row
    dedicated = is_sunday_key(key)
    return {sunday_claim_status(part, dedicated=dedicated) for part in (value, *value.split(" · "))} - {None}


def route_sunday_facts(facts, translations):
    """Keep dedicated rows in place and move other Sunday copy to the status row."""
    rows, claims = [], []
    for i, (key, value) in enumerate(facts):
        other_key, other_value = translations[i] if i < len(translations) else ("", "")
        if is_sunday_key(key) or is_sunday_key(other_key):
            rows.append(SundayClaim(key, value))
        elif (is_hours_key(key, value) or is_hours_key(other_key, other_value)
              or re.search(r"운영시간|휴무", key + other_key)):
            row = SundayClaim(key, value)
            remainder, sep, tail = value.rpartition(" · ")
            if (sep and sunday_claim_status(tail) and not sunday_row_statuses((key, remainder))
                    and display_value(None, key, value) == value):
                rows.append((key, remainder))
                claims.append(SundayClaim(key, tail))
            elif sunday_row_statuses(row) or sunday_row_statuses((other_key, other_value)):
                claims.append(row)
            else:
                rows.append((key, value))
        else:
            rows.append((key, value))
    return rows, claims


def valid_public_url(url):
    if not isinstance(url, str) or re.search(r"[\s\\\x00-\x1f\x7f<>\"{}|^`]", url):
        return False
    try:
        parts = urlparse(url)
        return (parts.scheme in ("http", "https") and bool(parts.hostname)
                and "%" not in parts.hostname and parts.username is None and parts.password is None
                and (parts.port is None or parts.port > 0))
    except ValueError:
        return False


def resolve_sunday(v, today):
    """Resolve a venue's regular Sunday status from dated, Sunday-specific evidence."""
    venue = v["c"]
    if "sunday_evidence" in venue:
        evidence = venue["sunday_evidence"]
    else:
        closure = CLOSED_ALL.get(v["slug"])
        evidence = None
        if (eligible_closure(closure, today) and closure.get("closed") == SUNDAY_CLOSURE
                and closure.get("source") == "Official page" and closure.get("until") in (None, "")):
            evidence = dict(status="no", source_kind="official_page",
                            source_url=closure.get("url"), checked_on=closure.get("checked"))
    if not isinstance(evidence, dict) or evidence.get("source_kind") != "official_page":
        return "unk", None
    status, url, raw_date = (evidence.get(field) for field in ("status", "source_url", "checked_on"))
    checked = official_check_date(url, raw_date, today, iso=True)
    if status not in ("yes", "no") or checked is None:
        return "unk", None
    accepted = SundayEvidence(status, url, checked)
    for facts, translations in ((v["facts"], v["facts_ko"]), (v["facts_ko"], v["facts"])):
        rows, moved = route_sunday_facts(facts, translations)
        for row in rows + moved:
            if isinstance(row, SundayClaim) and sunday_row_statuses(row) - {status}:
                return "unk", accepted
    return status, accepted


def sunday_status_row(v):
    label = "Sunday status" if any(key.lower() == "sunday" for key, _ in v["facts"]) else "Sunday"
    text = (KO.SUN_TXT[v["sunday"]] if v["sunday"] != "unk" else KO.PENDING) if LC.is_ko() else (SUN_TXT[v["sunday"]] if v["sunday"] != "unk" else UNKNOWN)
    return SundayStatus(label, text)


def sunday_provenance(evidence, today):
    checked_word = "확인" if LC.is_ko() else "Checked"
    page = shown("Official page")
    return (f'<small class="fact-source">{checked_word} {dot(evidence.checked_on)} · '
            f'<a href="{E(evidence.source_url)}" rel="noopener noreferrer">'
            f'{E(source_caption(page, evidence.source_url))}</a> {freshness(evidence.checked_on, today)}</small>')


def parse_evidence_date(value):
    """Yearless, invalid and ambiguous dates never acquire an invented check date."""
    if not isinstance(value, str): return None
    try:
        if re.fullmatch(r"[0-9]{4}([-.])[0-9]{2}\1[0-9]{2}", value):
            return ymd(value.replace(".", "-"))
        for fmt in ("%b %d, %Y", "%B %d, %Y", "%b %d %Y", "%B %d %Y"):
            try: return dt.datetime.strptime(value, fmt).date()
            except ValueError: pass
    except ValueError:
        pass
    return None

def official_check_date(url, raw_date, today, *, iso=False):
    if not valid_public_url(url):
        return None
    if iso and not (isinstance(raw_date, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", raw_date)):
        return None
    checked = raw_date if isinstance(raw_date, dt.date) else parse_evidence_date(raw_date)
    return checked if checked is not None and checked <= today else None

def citation_date(citations, marker):
    # Only dates immediately attached to the evidence marker count. Inquiries,
    # scheduled closures and other dates elsewhere in the prose are not evidence.
    dates = []
    for citation in citations:
        for match in re.finditer(marker + r"\s*[:,]?\s*(?:(?:on|dated|received)\s+)?(" + EVIDENCE_DATE + r")"
                                 r"((?:\s*(?:/|,|;|&|and|or|–|to)\s*" + EVIDENCE_DATE + r")*)", citation, re.I):
            clause = re.split(r"[();\n]|—|--", citation[:match.start()])[-1]
            if re.search(r"\binquiry\b", clause, re.I): continue
            dates.extend(re.findall(EVIDENCE_DATE, match[1] + match[2], re.I))
    dates = list(dict.fromkeys(dates))
    parsed = [parse_evidence_date(date) for date in dates]
    checked = parsed[0] if parsed and parsed[0] and all(date == parsed[0] for date in parsed) else None
    text = ", ".join(dates) if dates else "date not confirmed"
    if dates and checked is None: text += " (date not confirmed)"
    return text, checked

def fact_check_date(v, value):
    # An explicit check marker must supply its own date, even if the venue has one.
    if re.search(r"\bchecked\b", value, re.I):
        return citation_date([value], r"\bchecked\b")
    checked = v["last_verified"]
    return dot(checked), checked


class PublicationClaim(NamedTuple):
    value: str
    source_url: str
    checked_on: dt.date
    source_label: str = "Official source"
    from_record: bool = False
    valid_from: dt.date = None
    valid_through: dt.date = None


PRICE_AMOUNT = re.compile(r"(?:[₩$€£]\s*\d[\d,]*|\b(?:KRW|USD)\s*\d[\d,]*|\b\d[\d,]*\s*(?:won\b|KRW\b|원)|\b\d+\s*%\s*(?:off|discount)\b)", re.I)
OPERATING_TIME = re.compile(
    r"\b(?:\d{1,2}:\d{2}|\d{1,2}(?::\d{2})?\s*[ap]\.?m\.?\b|24\s*(?:h(?:ours?)?|/\s*7)\b"
    r"|closed(?![- ]toe)|closures?|holidays? only|open (?:daily|year[- ]round|all year|every \w+|(?:on )?(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\w*)"
    r"|매주|휴무|운영시간)\b", re.I)
DURATION = re.compile(r"\b\d+\s*(?:mins?|minutes?|h|hrs?|hours?)\b", re.I)
NON_OFFICIAL = re.compile(
    r"\b(?:venue|hotel|e-?mail|direct) reply\b|\breply from (?:the )?(?:venue|hotel)\b|회신"
    r"|third[- ]party|\bblogs?\b|\broundup\b|\bsource claim\b|unverified clue|not official"
    r"|operator[- ]run|operator profile|\bdaangn\b|\binquiry\b|\b(?:AI[- ](?:summary|generated))\b", re.I)
OFFICIAL_MARKER = (r"\bofficial (?:page|(?:[\w-]+ ){0,2}guide|(?:hotel )?info|notice|(?:web)?site|"
                   r"source|Instagram)\b")
CHECK_MARKER = r"\b(?:re[- ]?)?checked\b|\bconfirmed by HANSET editor\b"
CLAUSE_BREAK = re.compile(r"\([^()]*(?:\([^()]*\)[^()]*)*\)| · |(?<=\.)\s+(?=[A-Z])|\n+")
PENDING_CLAIM = re.compile(
    r"^\s*(?:not confirmed|unconfirmed|unverified|not stated|not listed|not applicable|not yet announced|unknown|pending|확인 중)\b"
    r"|\bnot confirmed yet\b|\b(?:hours?|rates?|fees?|price|time|cutoff|closures?) (?:still )?(?:pending|not confirmed)\b", re.I)


def price_or_schedule(key, value):
    price_field = is_price_context(key) or key in ("full_price", "scrub_fee", "dropin", "price_caveat")
    return bool(is_hours_key(key, value) or key in ("closures", "last_entry")
                or "{price}" in value or PRICE_AMOUNT.search(value) or OPERATING_TIME.search(value)
                or (key == "Beginners" and re.search(r"\bfirst trial free\b", value, re.I))
                or (price_field and re.search(r"\b(?:\d{4,}|\d{1,3},\d{3}|free|complimentary)\b", value, re.I))
                or (DURATION.search(value) and re.search(
                    r"session|booking|time allowed|length|last entry|access|hours|price|class|arrive|check-in|cutoff",
                    key + " " + value, re.I)))


def has_citation(value):
    # Bare official-page annotations in legacy terms describe scope. A source
    # suffix, a dated source or an explicit check must qualify on its own.
    return bool(NON_OFFICIAL.search(value) or re.search(CHECK_MARKER, value, re.I)
                or re.search(r"(?:—|--)\s*" + OFFICIAL_MARKER, value, re.I)
                or re.search(OFFICIAL_MARKER + r"\s*(?:[:,]?\s*(?:date\b|\d|on\b|dated\b))", value, re.I))


def explicit_check_date(value):
    marker = CHECK_MARKER if re.search(CHECK_MARKER, value, re.I) else OFFICIAL_MARKER
    markers = list(re.finditer(marker, value, re.I))
    for match in markers:
        tail = value[match.end():]
        date = re.match(r"\s*[:,]?\s*(?:(?:on|dated)\s+)?(" + EVIDENCE_DATE + r")(?![\w/-]|\.\d)", tail, re.I)
        if not date:
            return "", None
        # Reject a second date-like token if citation_date cannot parse its full form.
        follow = re.match(r"\s*(?:/|,|;|&|and|or|–|to)\s*(?=\d)", tail[date.end():], re.I)
        if follow and not re.match(EVIDENCE_DATE, tail[date.end() + follow.end():], re.I):
            return "", None
    return citation_date([value], "(?:" + marker + ")")


def claim_scope(key, value):
    label = key.lower()
    if "closed" in label or "closure" in label or re.match(r"\s*closed\b", value, re.I):
        return "closure"
    if "scrub" in label:
        return "scrub"
    if label == "last_entry" or is_hours_key(key, value) or re.search(r"\b\d{1,2}:\d{2}\b", value):
        return "hours"
    if label in ("full_price", "dropin", "price_caveat", "non-guests") or is_price_context(key):
        return "admission"
    return label


CLAIM_CITATION_START = re.compile(r"\s*(?:—|--)|\((?:official|venue reply|hotel reply)", re.I)
CLOSURE_OCCURRENCE_DATE = re.compile(
    r"\b(?:(?P<year>\d{4})(?P<sep>[-.])(?P<month>\d{2})(?P=sep)(?P<day>\d{2})"
    r"|(?P<name>Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|"
    r"Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
    r"\s+(?P<name_day>\d{1,2})(?:,?\s+(?P<name_year>\d{4}))?"
    r"|(?<!\d/)(?P<slash_month>\d{1,2})/(?P<slash_day>\d{1,2})(?!/\d))\b", re.I)


def claim_tokens(value, scope):
    text = CLAIM_CITATION_START.split(value.lower(), maxsplit=1)[0]
    if scope == "closure":
        return frozenset(re.findall(r"\w+", text)) - {"closed", "closure", "on", "every", "each", "of", "the", "month"}
    if scope == "hours":
        return frozenset(re.findall(r"\b\d{1,2}:\d{2}\b", text))
    return frozenset(re.sub(r"[^\d%$€£]", "", token) for token in PRICE_AMOUNT.findall(text))


def closure_occurrence_dates(value):
    head = CLAIM_CITATION_START.split(value, maxsplit=1)[0]
    years = set(re.findall(r"\b\d{4}\b", head))
    default_year = int(years.pop()) if len(years) == 1 else None
    dates = set()
    for match in CLOSURE_OCCURRENCE_DATE.finditer(head):
        explicit_year = match["year"] or match["name_year"]
        year = int(explicit_year) if explicit_year else default_year
        month = (MON.index(match["name"][:3].title()) if match["name"]
                 else int(match["month"] or match["slash_month"]))
        day = int(match["day"] or match["name_day"] or match["slash_day"])
        try:
            dt.date(year if year is not None else 2000, month, day)
        except ValueError:
            continue
        dates.add((year, month, day))
    return dates


def closure_record_coverage(record, value):
    """Return True for full coverage, False for partial coverage, or None for no match."""
    if not isinstance(record, dict) or not isinstance(record.get("closed"), str):
        return None
    closed = record["closed"]
    if claim_tokens(value, "closure") == claim_tokens(closed, "closure"):
        return True
    dates = closure_occurrence_dates(value)
    record_dates = closure_occurrence_dates(closed)
    covered = {(year, month, day) for year, month, day in dates if any(
        (month, day) == (record_month, record_day) and (year is None or record_year is None or year == record_year)
        for record_year, record_month, record_day in record_dates)}
    return covered == dates if covered else None


class ClosureSchedule(NamedTuple):
    sunday: str
    closed: str
    occurrences: list
    sunday_closure: bool
    until: str
    has_schedule: bool


def closure_schedule(v, today):
    """Published schedule facts for the visit-date glance: Sunday status plus any
    active closure, its concrete occurrence dates and its expiry."""
    c = active_closed(today).get(v["slug"])
    applies = bool(c and venue_closure_applies(v, c))
    closed = c["closed"] if applies else ""
    occurrences = []
    if applies:
        occurrences = sorted(f"{year:04d}-{month:02d}-{day:02d}"
                             for year, month, day in closure_occurrence_dates(closed) if year is not None)
    return ClosureSchedule(
        sunday=v["sunday"],
        closed=closed,
        occurrences=occurrences,
        sunday_closure=bool(applies and closed == SUNDAY_CLOSURE),
        until=(c.get("until") or "") if applies else "",
        has_schedule=bool(v["sunday"] in ("yes", "no") or applies),
    )


def restates_nonofficial(v, key, value):
    scope = claim_scope(key, value)
    tokens = claim_tokens(value, scope)
    if not tokens:
        return False
    for other_key, other in v.get("facts", ()):
        if not NON_OFFICIAL.search(other) or claim_scope(other_key, other) != scope:
            continue
        other_tokens = claim_tokens(other, scope)
        if tokens == other_tokens or (scope != "closure" and tokens <= other_tokens):
            return True
    return False


class EffectivePeriod(NamedTuple):
    valid_from: dt.date
    valid_through: dt.date
    review: str           # None = clear window; otherwise the review reason code
    fail_closed: bool     # True = always excluded from "current"
    source: str           # "structured" | "key" | "none"


_EFF_RANGE_SEP = r"(?:~|–|—|\bto\b|-)"
_EFF_RANGE_SEP_NO_HYPHEN = r"(?:~|–|—|\bto\b)"
_EFF_FULL_RANGE = re.compile(
    r"(?P<fy>\d{4})[.-](?P<fm>\d{1,2})[.-](?P<fd>\d{1,2})"
    r"\s*" + _EFF_RANGE_SEP + r"\s*"
    r"(?:(?P<ty>\d{4})[.-])?(?P<tm>\d{1,2})[.-](?P<td>\d{1,2})")
_EFF_YEARLESS_RANGE = re.compile(
    r"(?<![\d.])(?P<fm>\d{1,2})[./](?P<fd>\d{1,2})\s*" + _EFF_RANGE_SEP + r"\s*(?P<tm>\d{1,2})[./](?P<td>\d{1,2})(?![/.\d])")
_EFF_PARTIAL_RANGE = re.compile(
    r"(?:\d{4}[.-]\d{1,2}|\d{1,2}월)\s*" + _EFF_RANGE_SEP_NO_HYPHEN + r"\s*(?:\d{1,2}월?|[A-Za-z]{3,9})"
    r"|\b[A-Za-z]{3,9}\s*" + _EFF_RANGE_SEP_NO_HYPHEN + r"\s*(?:\d{1,2}|[A-Za-z]{3,9})\b")
_EFF_VALUE_RANGE = re.compile(
    r"(?:\d{4}[.-]\d{1,2}[.-]\d{1,2}|\d{1,2}[./]\d{1,2})\s*" + _EFF_RANGE_SEP + r"\s*"
    r"(?:(?:\d{4}[.-])?\d{1,2}[.-]\d{1,2}|\d{1,2}[./]\d{1,2})")


def _eff_parse_iso(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        return None


def effective_period(key, value, structured=None):
    """Effective (valid_from–valid_through) window for a price/hours row.

    Only an unambiguous single full-year range (or explicit structured fields)
    can expire or start a row. Ambiguous ranges stay current under review and
    are never auto-extended, year-rolled, or reused as a first price.
    """
    if isinstance(structured, dict):
        vf, vt = structured.get("valid_from"), structured.get("valid_through")
        from_text = vf.strip() if isinstance(vf, str) and vf.strip() else None
        through_text = vt.strip() if isinstance(vt, str) and vt.strip() else None
        if from_text is not None or through_text is not None:
            from_date = _eff_parse_iso(from_text)
            through_date = _eff_parse_iso(through_text)
            if (from_text is not None and from_date is None) or (through_text is not None and through_date is None):
                return EffectivePeriod(None, None, "invalid-dates", True, "structured")
            if from_date is not None and through_date is not None and through_date < from_date:
                return EffectivePeriod(None, None, "invalid-dates", True, "structured")
            return EffectivePeriod(from_date, through_date, None, False, "structured")

    ranges = list(_EFF_FULL_RANGE.finditer(key))
    if len(ranges) > 1:
        return EffectivePeriod(None, None, "multiple", False, "key")
    if len(ranges) == 1:
        m = ranges[0]
        try:
            from_date = dt.date(int(m["fy"]), int(m["fm"]), int(m["fd"]))
            to_year = int(m["ty"]) if m["ty"] else from_date.year
            through_date = dt.date(to_year, int(m["tm"]), int(m["td"]))
        except ValueError:
            return EffectivePeriod(None, None, "invalid-dates", False, "key")
        if through_date < from_date:
            return EffectivePeriod(None, None, "invalid-dates", False, "key")
        return EffectivePeriod(from_date, through_date, None, False, "key")

    if _EFF_YEARLESS_RANGE.search(key):
        return EffectivePeriod(None, None, "yearless", False, "key")
    if _EFF_PARTIAL_RANGE.search(key):
        return EffectivePeriod(None, None, "partial", False, "key")
    if _EFF_VALUE_RANGE.search(value or ""):
        return EffectivePeriod(None, None, "value-range", False, "key")
    return EffectivePeriod(None, None, None, False, "none")


def period_status(period, today):
    if period.fail_closed:
        return "fail"
    if period.valid_through is not None and today > period.valid_through:
        return "expired"
    if period.valid_from is not None and today < period.valid_from:
        return "future"
    return "current"


def period_is_current(period, today):
    return period_status(period, today) == "current"


def row_is_expired(key, value, today, *, structured=None):
    if claim_scope(key, value) not in ("admission", "scrub", "hours"):
        return False
    return period_status(effective_period(key, value, structured=structured), today) != "current"


def active_rows(rows, v, today):
    """Split rows into (current, past-expired) without touching closure/Sunday/visitor rows.

    Future and fail-closed rows are dropped from both surfaces: they are not
    current, and they are not "past" items (fail-closed rows are flagged by
    check_quality instead).
    """
    active, expired = [], []
    evidence = (v.get("c") or {}).get("price_hours_evidence", {}) if isinstance(v, dict) else {}
    if not isinstance(evidence, dict):
        evidence = {}
    for row in rows:
        if isinstance(row, (SundayClaim, SundayStatus, VisitorFact)):
            active.append(row)
            continue
        key, value = row
        scope = claim_scope(key, value)
        if scope not in ("admission", "scrub", "hours"):
            active.append(row)
            continue
        status = period_status(effective_period(key, value, structured=evidence.get(key)), today)
        if status == "expired":
            expired.append(row)
        elif status == "current":
            active.append(row)
        # future / fail rows are omitted entirely.
    return active, expired


def ko_fact_label(v, key):
    if not LC.is_ko():
        return key
    for ek, kk in zip((k for k, _ in v["facts"]), (k for k, _ in v["facts_ko"])):
        if ek == key:
            return kk
    return shown(key)


def past_facts_block(expired_rows, v):
    """Expired price/hours rows as a labelled 'period ended' block; no amount republished."""
    if not expired_rows:
        return ""
    seen, rows = set(), []
    for key, _value in expired_rows:
        if key in seen:
            continue
        seen.add(key)
        label = ko_fact_label(v, key)
        ended = "기간 종료 · Period ended" if LC.is_ko() else "Period ended"
        rows.append(f'<tr><th>{E(label)}</th><td>{E(ended)}</td></tr>')
    summary = "지난 요금·시간 (기간 종료) / Past prices & hours (period ended)"
    return (f'<details class="past-facts"><summary>{E(summary)}</summary>'
            f'<table class="facts"><tbody>{"".join(rows)}</tbody></table></details>')


def effective_change_schedule(venues, today):
    """Date boundaries at which a price/hours row flips between current and hidden.

    Includes past boundaries so an external periodic check can tell which
    boundaries the last build has already crossed. Never redeploys by itself.
    """
    schedule = []
    for v in venues:
        evidence = (v.get("c") or {}).get("price_hours_evidence", {})
        if not isinstance(evidence, dict):
            evidence = {}
        for key, value in v["facts"]:
            if claim_scope(key, value) not in ("admission", "scrub", "hours"):
                continue
            period = effective_period(key, value, structured=evidence.get(key))
            if period.review:
                schedule.append({"kind": "review", "slug": v["slug"], "key": key,
                                 "change_date": None, "reason": period.review})
                continue
            if period.valid_from is not None:
                schedule.append({"kind": "schedule", "slug": v["slug"], "key": key,
                                 "change_date": period.valid_from.isoformat(), "reason": "starts"})
            if period.valid_through is not None:
                schedule.append({"kind": "schedule", "slug": v["slug"], "key": key,
                                 "change_date": (period.valid_through + dt.timedelta(days=1)).isoformat(),
                                 "reason": "expires"})
    return schedule


def _resolve_publication_raw(v, key, value, today, *, visitor=False, sunday_scope=False):
    """Resolve a price or schedule claim, giving closure-specific evidence precedence."""
    if PENDING_CLAIM.search(value) or not value.strip() or "{price}" in value:
        return None
    if sunday_scope and v["sunday"] == "unk" and v["sunday_evidence"]:
        return None
    fields = v.get("c", {}).get("price_hours_evidence", {})
    has_field = isinstance(fields, dict) and key in fields
    closure_scope = not sunday_scope and claim_scope(key, value) == "closure"
    citation = has_citation(value)
    record = None
    if closure_scope and not has_field:
        record = CLOSED_ALL.get(v.get("slug"))
        coverage = closure_record_coverage(record, value)
        if coverage is not None:
            if NON_OFFICIAL.search(value) or not closure_is_active(record, today):
                return None
            if coverage:
                return PublicationClaim(value, record["url"], parse_evidence_date(record["checked"]),
                                        source_label=record["source"], from_record=True)
            if not citation:
                return None

    if citation and not (closure_scope and has_field):
        if NON_OFFICIAL.search(value) or not re.search(OFFICIAL_MARKER, value, re.I):
            return None
        if has_uncited_tail(key, value):
            return None
        source = v["source"]
        if re.search(r"\bofficial Instagram\b", value, re.I):
            source = v.get("website") or source
            if not valid_public_url(source) or host(source) != "instagram.com":
                return None
            profile = urlparse(source).path.strip("/").split("/", 1)[0].lower()
            handle = re.search(r"\bofficial Instagram\s+@([\w.]+)", value, re.I)
            if not profile or profile == "realtime.seoul" or (handle and profile != handle[1].lower()):
                return None
        elif evidence_status(v, "Venue information") != "fact":
            return None
        _, raw_date = explicit_check_date(value)
        checked = official_check_date(source, raw_date, today)
        return PublicationClaim(value, source, checked) if checked else None

    if not isinstance(fields, dict):
        return None
    if has_field:
        entry = fields[key]
        if not isinstance(entry, dict) or entry.get("source_kind") != "official_page" or entry.get("value") != value:
            return None
        source = entry.get("source_url")
        checked = official_check_date(source, entry.get("checked_on"), today, iso=True)
        return PublicationClaim(value, source, checked) if checked else None

    if sunday_scope:
        evidence = v["sunday_evidence"]
        # Regular Sunday status does not attest to any particular class or opening time.
        if (evidence and sunday_claim_status(value, dedicated=is_sunday_key(key)) == v["sunday"]
                and not OPERATING_TIME.search(re.sub(r"\bClosed\b", "", value, flags=re.I))):
            return PublicationClaim(value, evidence.source_url, evidence.checked_on)
        return None

    if record is not None and not eligible_closure(record, today):
        return None

    confidence = v.get("confidence", v.get("status", ""))
    if NON_OFFICIAL.search(confidence) or evidence_status(v, "Venue information") != "fact":
        return None
    if visitor and restates_nonofficial(v, key, value):
        return None
    _, raw_date = fact_check_date(v, value)
    source = v["source"]
    checked = official_check_date(source, raw_date, today)
    return PublicationClaim(value, source, checked) if checked else None


def resolve_publication(v, key, value, today, *, visitor=False, sunday_scope=False):
    """Public resolver: add the effective-period gate for price/hours claims.

    Closure records and Sunday evidence are left untouched. An expired, not-yet
    started, or fail-closed price/hours claim returns None so the headline
    price, filter flag, and current surfaces all drop it (while the raw fact
    row is additionally gated by ``active_rows``).
    """
    claim = _resolve_publication_raw(v, key, value, today, visitor=visitor, sunday_scope=sunday_scope)
    if claim is None or claim.from_record or sunday_scope:
        return claim
    scope = claim_scope(key, value)
    if scope not in ("admission", "scrub", "hours"):
        return claim
    fields = v.get("c", {}).get("price_hours_evidence", {}) if isinstance(v, dict) else {}
    entry = fields.get(key) if isinstance(fields, dict) else None
    period = effective_period(key, value, structured=entry)
    if not period_is_current(period, today):
        return None
    return claim._replace(valid_from=period.valid_from, valid_through=period.valid_through)


def field_clauses(value):
    parts, start = [], 0
    for match in CLAUSE_BREAK.finditer(value):
        if not match[0].startswith("("):
            parts.append(value[start:match.start()])
            start = match.end()
    parts.append(value[start:])
    return parts


def has_uncited_tail(key, value):
    parts = field_clauses(value)
    last_cited = max((i for i, part in enumerate(parts) if has_citation(part)), default=-1)
    return any(price_or_schedule(key, part) for part in parts[last_cited + 1:])


def publication_clauses(key, value):
    """Split only when each scoped clause has its own citation or is already pending."""
    parts = field_clauses(value)
    scoped = [part for part in parts if price_or_schedule(key, part)]
    if (scoped and (len(scoped) > 1 or any(has_citation(part) for part in parts if part not in scoped))
            and all(has_citation(part) or PENDING_CLAIM.search(part) for part in scoped)):
        return parts
    return [value]


def guide_policy_supported(v, value, today):
    _, checked = fact_check_date(v, value)
    return (evidence_status(v, value) == "fact" and not REPLY_CITATION.search(value)
            and not re.search(r"\bofficial page and (?:venue|hotel) reply\b", value, re.I)
            and official_check_date(v["source"], checked, today) is not None)


def venue_field_parts(v, key, value, today, *, visitor=False, sunday_scope=False, unconfirmed=False, guide=False):
    if not value.strip():
        return []
    clauses = publication_clauses(key, value) if sunday_scope or price_or_schedule(key, value) else [value]
    fields = v.get("c", {}).get("price_hours_evidence", {})
    if (len(clauses) > 1 and not sunday_scope and claim_scope(key, value) == "closure"
            and isinstance(fields, dict) and key in fields):
        clauses = [value]
    parts = []
    for part in clauses:
        if not sunday_scope and not price_or_schedule(key, part):
            if not guide or guide_policy_supported(v, part, today):
                parts.append((part, fact_provenance(v, ("Unconfirmed: " if unconfirmed else "") + part, today)))
        else:
            claim = resolve_publication(v, key, part, today, visitor=visitor, sunday_scope=sunday_scope)
            parts.append((claim.value, fact_provenance(v, claim.value, today, publication=claim)) if claim else (UNKNOWN, ""))
    return parts if any(text != UNKNOWN for text, _ in parts) else []


def field_parts_html(parts):
    if LC.is_ko():
        parts = [((KO.PENDING if text == UNKNOWN else KO.foreigner(text)), note) for text, note in parts]
    return " · ".join(E(text) + note for text, note in parts)


def venue_notes_html(v, key, heading, values, today, *, unconfirmed=False):
    items = [venue_field_parts(v, key, value, today, visitor=True, unconfirmed=unconfirmed) for value in values]
    markup = "".join(f"<li>{field_parts_html(parts)}</li>" for parts in items if parts)
    return f"<h2>{heading}</h2><ul class='clean'>{markup}</ul>" if markup else ""


def fact_provenance(v, value, today, *, link_claims=False, publication=None):
    """A venue reply is not evidence available at the representative website."""
    if publication is not None:
        checked_text = dot(publication.checked_on)
        if not publication.from_record and has_citation(value):
            inline_text, inline_date = explicit_check_date(value)
            if inline_date == publication.checked_on:
                checked_text = inline_text
        url = publication.source_url
        checked_word = "확인" if LC.is_ko() else "Checked"
        source_label = shown(publication.source_label) if LC.is_ko() else publication.source_label
        return (f'<small class="fact-source">{checked_word} {E(checked_text)} · '
                f'<a href="{E(url)}" rel="noopener noreferrer">{E(source_caption(source_label, url))}</a> '
                f'{freshness(publication.checked_on, today)}</small>')
    if not value or value.startswith(UNKNOWN) or value.lower() in ("pending", "not confirmed", "not yet announced"):
        return ""
    citations = REPLY_CITATION.findall(value)
    if citations:
        # Dates outside an explicit reply citation may be closures or inquiry dates.
        checked_text, checked = citation_date(citations, r"(?:venue|hotel) reply\b")
        if checked_text != "date not confirmed" or not any(c.lower().startswith("(official page and ") for c in citations):
            status = shown("Unconfirmed") if evidence_status(v, value) == "unverified" else shown("Source claim")
            reply = "업장 회신" if LC.is_ko() else "Venue reply"
            pending = "공개 출처 확인 중" if LC.is_ko() else "Public source pending"
            return (f'<small class="fact-source">{reply} · {E(checked_text)} · {status} · '
                    f'{pending} {freshness(checked, today)}</small>')
    status = evidence_status(v, value)
    label = {"fact": "Official source", "source_claim": "Source claim", "unverified": "Unconfirmed"}[status]
    checked_text, checked = fact_check_date(v, value)
    source = (f'<a href="{E(v["source"])}" rel="noopener noreferrer">{E(source_caption(shown(label), v["source"]))}</a>'
              if status == "fact" or (link_claims and status == "source_claim" and v["source"])
              else f'{E(source_caption(shown(label), v["source"]))}')
    checked_word = "확인" if LC.is_ko() else "Checked"
    return (f'<small class="fact-source">{checked_word} {E(checked_text)} · '
            f'{source} {freshness(checked, today)}</small>')


def fact_value_html(row, v, today, *, compact=False):
    key, value = row
    if isinstance(row, SundayStatus):
        _, claims = route_sunday_facts(v["facts"], v["facts_ko"])
        evidence = v["sunday_evidence"]
        provenance = ""
        if v["sunday"] != "unk":
            provenance = sunday_provenance(evidence, today)
        elif evidence:
            provenance = '<small class="fact-source">' + ("일요일 출처가 달라요 · 확인 중" if LC.is_ko() else "Sunday sources disagree · Not confirmed") + '</small>'
        shown_value = KO.SUN_TXT[v["sunday"]] if LC.is_ko() else value
        return (f'<span class="sunday-status">{E(shown_value)}</span>{provenance}'
                + (fact_lines(claims, v, today) if claims else ""))
    if not v:
        return E(value)
    visitor = isinstance(row, VisitorFact)
    claim_id = VISITOR_FACT_IDS[key] if visitor else "Tip" if key == "Entry restriction" else key
    parts = venue_field_parts(v, claim_id, value, today, visitor=visitor or key == "Entry restriction",
                              sunday_scope=isinstance(row, SundayClaim))
    if compact and len(parts) > 1:
        pending_note = "공식 확인 중" if LC.is_ko() else "Pending official confirmation"
        parts = [(pending_note if text == UNKNOWN else text, note) for text, note in parts]
    if LC.is_ko() and parts:
        parts = [(korean_display_value(v, key, text) if text != UNKNOWN else KO.PENDING, note) for text, note in parts]
    return field_parts_html(parts) if parts else (KO.PENDING if LC.is_ko() else UNKNOWN)


def fact_lines(rows, v, today):
    return "".join(f'<span class="fact-line"><strong>{E(shown(row[0]))}:</strong> {fact_value_html(row, v, today)}</span>'
                   for row in rows) or f'<span class="unk">{shown("Unconfirmed")}</span>'


def is_price_context(key):
    return key.startswith(("Price", "Drop-in")) or key in (
        "Day pass", "Group session", "Open gym", "Traveler pass", "Trial", "Guest discount rate", "Jjimjil", "Jjimjil wear")


def bind_headline_price(raw_facts, csv_amount):
    """Bind the CSV amount to the term designated by operations' price placeholder."""
    if not csv_amount:
        return None, None
    terms = [(key, value) for key, value in raw_facts if "{price}" in value]
    if len(terms) != 1 or terms[0][1].count("{price}") != 1 or not is_price_context(terms[0][0]):
        return None, None
    key, term = terms[0]
    # A compound row can qualify its bound price independently if every
    # priced clause is cited. Keep the full value for single-claim map matching.
    clause = next(part for part in publication_clauses(key, term) if "{price}" in part)
    return key, clause.replace("{price}", csv_amount)


def headline_publication(v, today):
    if v["price"] and v["price_term"]:
        return resolve_publication(v, v.get("price_key") or "Price", v["price_term"], today)
    return None


def price_html(v, today):
    # The confirmed headline summarizes the full terms below.
    context = [(k, val) for k, val in v["facts"] if
               is_price_context(k) and val.strip() and val != PENDING]
    context, _expired = active_rows(context, v, today)
    numeric = ""
    claim = headline_publication(v, today)
    if claim:
        caveat = venue_field_parts(v, "price_caveat", v["price_caveat"], today, visitor=True)
        caveat_html = f'<div class="meta cav">※ {field_parts_html(caveat)}</div>' if caveat else ""
        numeric = (f'<div class="price"><span class="price-label">{E(v["price_label"])}:</span> '
                   f'<strong>{E(v["price"])}</strong></div>'
                   f'{fact_provenance(v, claim.value, today, publication=claim)}{caveat_html}')
    terms = fact_lines(context, v, today) if context else ""
    pending_values = {UNKNOWN, KO.PENDING, pending_text()}
    if not numeric and (not terms or all(fact_value_html(row, v, today) in pending_values for row in context)):
        terms = f'<span class="unk">{shown("Price")}: {pending_text()}</span>'
    return numeric + '<div class="price price-context">' + terms + '</div>'


def price_short(v):
    # One visible line on cards ('₩49,000~'); the full price-plan label and terms stay in the
    # accessible name and tooltip (a class price is not a day pass) and in full on the detail page.
    if not v["price"]: return ""
    full = f'{v["price_label"]} {v["price"]}'
    m = re.search(r"₩\s?[\d,]+", v["price"])
    short = (m.group(0).replace(" ", "") + "~") if m else v["price"]
    return (f'<span class="price-short" title="{E(full)}"><span aria-hidden="true">{E(short)}</span>'
            f'<span class="vh">{E(full)}</span></span>')


_PRICE_UNSET = object()


def compact_price(v, today, claim=_PRICE_UNSET):
    """Return the short amount and any evidence distinct from the venue's."""
    if claim is _PRICE_UNSET:
        claim = headline_publication(v, today)
    if claim is None:
        return "", ""
    evidence = ""
    if claim.source_url != v["source"] or claim.checked_on != v["last_verified"]:
        provenance = fact_provenance(v, claim.value, today, publication=claim)
        evidence = f'<p class="price-evidence"><b>{shown("Price")}</b> {provenance}</p>'
    return price_short(v), evidence


def venue_facts(v, today):
    groups = []
    for label, rows in fact_groups(v, today):
        essential, extra = [], []
        for row in rows:
            key, value = row
            # Keep access, tattoo, age, capacity and time limits visible in full.
            target = extra if (label == "Hours & Closed" and len(value) > 160) or key in (
                "House rules", "Open-air bath rules", "Body scrub", "English support", "Language") else essential
            if access_conflict(v) and key in ("Who can use", "Non-guests", "Entry"):
                target = extra
            if key == "Entry restriction" and any(value == val for k, val in essential):
                continue
            if key != "Tattoos" and any(value == val for k, val in essential if k == "Tattoos"):
                continue
            target.append(row)
        markup = fact_lines(essential, v, today) if essential else ""
        if extra:
            extra_label = "전체 출처 메모" if LC.is_ko() else f"Full {E(label.lower())} · source notes"
            markup += f'<details class="fact-extra"><summary>{extra_label}</summary>{fact_lines(extra, v, today)}</details>'
        groups.append(f'<div><dt>{E(shown(label))}</dt><dd>{markup or fact_lines([], v, today)}</dd></div>')
    return '<dl class="card-facts">' + "".join(groups) + '</dl>'


def detail_facts(v, today):
    """Order the existing publication decisions without changing evidence or wording."""
    groups = dict(fact_groups(v, today))
    access = groups["Access / Booking"]
    rules = groups["Visitor / Tattoo rules"]
    booking_keys = {"Booking", "Booking method", "Request", "Korean phone number", "Foreign card payment"}
    fees = {"Full admission rates", "Body scrub (seshin) fee"}
    admission = [row for row in access + rules if row[0] not in booking_keys | fees]
    sections = [
        ("Entry & visitor rules", admission),
        ("Price", [row for row in access + rules if row[0] in fees]),
        ("Hours & Closed", groups["Hours & Closed"]),
        ("Booking", [row for row in access if row[0] in booking_keys]),
        ("Facilities & temperatures", groups["Facilities & temperatures"]),
        ("Programs", groups["Programs"]),
    ]
    visible, pending, labels = [], [], set()
    pending_prefixes = ("Not confirmed", "확인 중")
    past_rows = []
    for heading, rows in sections:
        rows, expired = active_rows(rows, v, today)
        past_rows.extend(expired)
        block, missing = [], []
        hours_shown = False
        english_visible = False
        if heading == "Price":
            block.append(price_html(v, today))
        for row in rows:
            value = fact_value_html(row, v, today, compact=True)
            line = f'<span class="fact-line"><strong>{E(shown(row[0]))}:</strong> {value}</span>'
            if ((value.startswith(pending_prefixes) and not value.startswith(UNKNOWN + " · Official page"))
                    or (isinstance(row, SundayStatus) and v["sunday"] == "unk")):
                missing.append(line)
                labels.add(row[0])
                if row[0] == "Visitor access":
                    block.append('<span class="unk">' + ("방문객 이용은 공식 확인 중이에요." if LC.is_ko() else "Visitor access pending official confirmation.") + '</span>')
                elif isinstance(row, SundayStatus):
                    block.append('<span class="unk">' + ("일요일 운영은 공식 확인 중이에요." if LC.is_ko() else "Sunday opening pending official confirmation.") + '</span>')
            else:
                block.append(line)
                if row[0].lower().startswith(("hours", "class times", "timetable")):
                    hours_shown = True
                if row[0] in ("English support", "English support / guide"):
                    english_visible = True
        if heading == "Hours & Closed" and not hours_shown:
            block.insert(0, '<span class="unk">' + ("운영시간은 공식 확인 중이에요." if LC.is_ko() else "Hours pending official confirmation.") + '</span>')
        if heading == "Hours & Closed":
            closure_line = closure_glance_line(v, today)
            if closure_line:
                block.append(closure_line)
        if heading == "Entry & visitor rules" and not english_visible:
            block.append(english_glance_line(v, today))
        if block:
            visible.append(f'<div><h3>{E(shown(heading))}</h3>{"".join(block)}</div>')
        if missing:
            pending.append(f'<div><h3>{E(shown(heading))}</h3>{"".join(missing)}</div>')

    source, missing_rows = [], []
    source_rows, expired = active_rows(route_sunday_facts(v["facts"], v["facts_ko"])[0], v, today)
    past_rows.extend(expired)
    for row in source_rows:
        if row[0] == "Operator":
            continue
        value = fact_value_html(row, v, today)
        key_label = ko_fact_label(v, row[0])
        markup = f'<tr><th>{E(key_label)}</th><td>{value}</td></tr>'
        if value.startswith(pending_prefixes):
            missing_rows.append((row[0], markup))
        else:
            source.append(markup)
    checklist = fchk(v, today, pending=missing_rows)
    if missing_rows:
        labels.update(label for label, _ in missing_rows)
        caption = "출처 메모와 방문객 체크리스트" if LC.is_ko() else "Source notes and visitor checklist"
        pending.append(f'<table class="facts"><caption>{caption}</caption><tbody>'
                       + "".join(row for _, row in missing_rows) + '</tbody></table>')
    notes = venue_notes_html(v, "Unconfirmed", shown("Unconfirmed"), v["unverified"], today, unconfirmed=True)
    extra = ""
    if pending or notes:
        count = len(labels) + notes.count("<li>")
        summary = f"아직 확인하지 못했어요 ({count})" if LC.is_ko() else f"Not yet confirmed ({count})"
        extra = (f'<details class="pending-facts"><summary>{summary}</summary>'
                 + "".join(pending) + notes + '</details>')
    past = past_facts_block(past_rows, v)
    return '<div class="glance-grid">' + "".join(visible) + '</div>' + extra, "".join(source), checklist, past


def closure_glance_line(v, today):
    """Active closure for the first-screen glance, same source and check date as the notes table.

    A plain Sunday closure is already stated by the Sunday status row, so only
    specific-date / other closures are added here to avoid duplicating it."""
    c = active_closed(today).get(v["slug"])
    if not c or not venue_closure_applies(v, c) or c["closed"] == SUNDAY_CLOSURE:
        return ""
    closed = KO.closed(c["closed"]) if LC.is_ko() else c["closed"]
    return (f'<span class="fact-line"><strong>{E(shown("Closed on"))}:</strong> {E(closed)}'
            f'<small class="fact-source">{closure_provenance(c, today)}</small></span>')


def english_glance_line(v, today):
    """Explicit English-support line for the glance; never omitted, unconfirmed stays pending."""
    dec = access_decisions(v, today)["english_support"]
    value = dec.value if dec.status in ("yes", "conditional", "no") and dec.value else UNKNOWN
    row = VisitorFact("English support", value)
    return (f'<span class="fact-line"><strong>{E(shown("English support"))}:</strong> '
            f'{fact_value_html(row, v, today, compact=True)}</span>')


def visit_date_html(v, today):
    sched = closure_schedule(v, today)
    closed_text = KO.closed(sched.closed) if LC.is_ko() else sched.closed
    if LC.is_ko():
        if sched.has_schedule:
            parts = []
            if sched.sunday in ("yes", "no"):
                parts.append(KO.SUN_TXT[sched.sunday])
            if sched.closed:
                parts.append("휴무일 " + closed_text)
            base = " · ".join(parts) or "운영 일정 확인됨"
        else:
            base = "운영 일정 확인 중 — 영업 여부는 표시하지 않아요."
    else:
        if sched.has_schedule:
            parts = []
            if sched.sunday in ("yes", "no"):
                parts.append(SUN_TXT[sched.sunday])
            if sched.closed:
                parts.append("Closed: " + closed_text)
            base = " · ".join(parts) or "Schedule confirmed"
        else:
            base = "Operating schedule unconfirmed — we do not show open/closed status."
    return (f'<div class="visit-date" id="visit-date"'
            f' data-sunday="{sched.sunday}" data-closed="{E(closed_text)}"'
            f' data-occurrences="{",".join(sched.occurrences)}"'
            f' data-sunday-closure="{1 if sched.sunday_closure else 0}"'
            f' data-until="{E(sched.until)}">'
            f'<label for="visit-date-input">{E(shown("Planned visit date (optional)"))}</label>'
            f'<input type="date" id="visit-date-input" min="{today.isoformat()}">'
            f'<p class="visit-date-status" id="visit-date-status">{E(base)}</p></div>')


KO_ADDRESS_KEYS = ("주소(공식)", "지점·주소(공식)", "주소", "도로명 주소")
KO_OFFICIAL_ADDR = re.compile(r"공식|HANSET 에디터 확인")
KO_NONOFFICIAL_ADDR = re.compile(r"제3자|비공식|미확인")


def _verified_ko_addr(facts_ko):
    """First officially-verified Korean address, with its citation stripped.

    Only explicitly official keys ("주소(공식)" / "지점·주소(공식)") or values whose
    citation carries an official/check marker and no third-party or unverified
    marker qualify, so a copied address is never a stripped third-party clue."""
    for k, val in facts_ko:
        if "공식" in k and k in KO_ADDRESS_KEYS:
            addr = CLAIM_CITATION_START.split(val, maxsplit=1)[0].strip()
            if addr:
                return addr
    for k, val in facts_ko:
        if k in KO_ADDRESS_KEYS and KO_OFFICIAL_ADDR.search(val) and not KO_NONOFFICIAL_ADDR.search(val):
            addr = CLAIM_CITATION_START.split(val, maxsplit=1)[0].strip()
            if addr:
                return addr
    return ""


def copy_name_addr(v):
    """Public, verified Korean name and address for the on-device copy control, or None.

    Only officially-verified address facts are copied; citations are stripped so
    the copied text is only the name and address — never a phone number, email,
    social handle or a third-party/unverified caveat."""
    name = (v.get("title_ko") or "").strip()
    addr = _verified_ko_addr(v["facts_ko"])
    addr = addr or (v.get("address") or "").strip()
    if not name or not addr:
        return None
    return name, addr


def copy_block_html(v):
    info = copy_name_addr(v)
    if not info:
        return ""
    name, addr = info
    copy_attr = E(name + "\n" + addr).replace("\n", "&#10;")
    return (f'<div class="copy-control"><button type="button" class="copy-btn" id="copy-name-addr" data-copy="{copy_attr}">'
            f'{E(shown("Copy name · address"))}</button>'
            f'<span class="copy-ok" id="copy-name-addr-ok" hidden aria-live="polite">{E(shown("Copied"))}</span>'
            f'<textarea id="copy-name-addr-fallback" class="copy-fallback" readonly hidden></textarea></div>')


HANGUL = re.compile(r"[\u3131-\u318e\uac00-\ud7a3]")

def en_only(s):
    """Visitor-facing English: drop Hangul. Addresses keep only the verified English rendering; '' if none."""
    if not s or not HANGUL.search(s): return s
    lead = s[:HANGUL.search(s).start()]
    lead = lead if lead.rstrip().endswith("·") else ""
    parens = [m for m in re.finditer(r"\(([^()]*)\)", s) if not HANGUL.search(m.group(1)) and re.search(r"\d", m.group(1))]
    if parens:  # address: English rendering given in parentheses (+ any English tail)
        m = max(parens, key=lambda p: len(p.group(1))); tail = s[m.end():]
        out = lead + m.group(1) + ("" if HANGUL.search(tail) else tail)
    else:
        out = re.sub(r"\s*\([^()]*[\u3131-\u318e\uac00-\ud7a3][^()]*\)", "", s)
        out = " ".join(w for w in out.split() if not HANGUL.search(w))
    out = re.sub(r"\s+", " ", out).strip(" ·,")
    return out if re.search(r"[A-Za-z]", out) else ""

def en_fact(k, v, loc=""):
    if k in ("Address", "Location", "Name & address"): return en_only(v) or (loc if v.strip() else v)
    return re.sub(r"\s*\([\u3131-\u318e\uac00-\ud7a3\s]+\)", "", v)  # e.g. "Body scrub (세신)"

SKETCH_DIR = ROOT / "static/venue-sketch"

def venue_sketch(v, cls="venue-sketch", lazy=True):
    """Hand-drawn venue illustration at static/venue-sketch/<venue_id>.(webp|svg|png); '' if none."""
    for ext in ("webp", "svg", "png"):
        if (SKETCH_DIR / f'{v["slug"]}.{ext}').exists():
            loading_attr = ' loading="lazy"' if lazy else ''
            return (f'<img class="{cls}" src="/assets/venue-sketch/{v["slug"]}.{ext}" width="1200" height="900"'
                    f'{loading_attr} decoding="async" alt="{("손그림: " + E(v["title"])) if LC.is_ko() else ("Hand-drawn illustration of " + E(v["title"]))}">')
    return ""

def venue_contents(v, today, *, show_sunday=False, price_claim=_PRICE_UNSET):
    price, evidence = compact_price(v, today, price_claim)
    sunday = ""
    if show_sunday:
        checked = v["sunday_evidence"].checked_on if v["sunday"] != "unk" else None
        sun = KO.SUN_TXT[v["sunday"]] if LC.is_ko() else SUN_TXT[v["sunday"]]
        sunday = f'<div class="chips card-sunday">{badge(sun)}{freshness(checked, today)}</div>'
    place = v["location"] if LC.is_ko() else (v["area"] or v["location"])
    visitors = visitors_cell(v, today)
    cold = cold_cell(v, today)
    checked_txt = dot(v["last_verified"]) if v["last_verified"] else shown("date not confirmed")
    href = U(f'/finder/{v["slug"]}/')
    return (f'<a class="card-media" href="{href}" tabindex="-1" aria-hidden="true">{venue_media(v)}</a>'
            f'<div class="card-body"><h3><a href="{href}">{E(v["title"])}</a></h3>'
            f'<p class="card-type">{E(v["kind"])}</p><p class="card-meta">{E(place)}'
            f'{(" · " + price) if price else ""}</p>{evidence}'
            f'<p class="card-status"><span><b>{shown("Checked")}</b> {checked_txt}</span>'
            f'<span><b>{shown("Visitors")}</b> {visitors}</span>'
            f'<span><b>{shown("Rapid cold plunge")}</b> {cold}</span></p>'
            f'{sunday}{amenity_badges(v, limit=3)}'
            f'<div class="card-tools">{save_button(v)}</div>'
            f'<p class="card-evidence">{fact_provenance(v, "Venue information", today, link_claims=True)}</p></div>')

def venue_place(v):
    return (v.get("area") or v.get("location_en") or v.get("location") or v.get("city") or "").strip()

def venue_card(v, today, *, preview=False):
    price_claim = headline_publication(v, today)
    dec = access_decisions(v, today)
    checked = v["last_verified"].isoformat() if v["last_verified"] else ""
    attrs = (f'data-slug="{v["slug"]}" data-city="{v["city_key"]}" data-type="{v["kind_key"]}" data-sunday="{v["sunday"]}" data-price="{int(price_claim is not None)}" data-cf="{1 if v["off"]["cf"] else 0}" data-hyrox="{1 if v["off"]["hyrox"] else 0}" data-sub="{v["sub"]}" data-order="{v["order"]}" data-date="{checked}" data-title="{E(v["title"])}" '
             f'data-dropin="{1 if dec["gym_drop_in"].status == "yes" else 0}" data-cold="{1 if dec["rapid_cold_plunge"].status == "yes" else 0}" data-visitor="{1 if dec["sauna_non_guest"].status == "yes" else 0}" '
             f'data-place="{E(venue_place(v))}" data-name="{E(search_text(v))}"')
    extra = (f'<button type="button" class="preview-btn" data-preview="{E(v["slug"])}">{shown("Preview")}</button>' if preview else "")
    body = venue_contents(v, today, show_sunday=True, price_claim=price_claim)
    if extra:
        body = body.replace('<div class="card-tools">', f'<div class="card-tools">{extra}', 1)
    return f'<article class="card venue-card" {attrs}>{body}</article>'

def mini_card(v, today):
    return f'<article class="card venue-card">{venue_contents(v, today)}</article>'

def event_lifecycle(e, today):
    """Calendar dates supplied by the builder are in Asia/Seoul; end is inclusive."""
    if today > e["end"]: return "ended", ("종료" if LC.is_ko() else "Ended")
    if today < e["start"]: return "upcoming", f'D-{(e["start"] - today).days}'
    if today == e["start"]: return "ongoing", "D-DAY"
    return "ongoing", ("진행 중" if LC.is_ko() else "Live now")

def event_attrs(e, today):
    state, _ = event_lifecycle(e, today)
    return f'data-event-lifecycle="{state}" data-start="{e["start"].isoformat()}" data-end="{e["end"].isoformat()}"'

def event_card(e, today, detail_link=True):
    _, status = event_lifecycle(e, today)
    rows = "".join(f'<tr><th>{E(k)}</th><td>{E(val)}</td></tr>' for k, val in e["facts"])
    guide = "대회 가이드 →" if LC.is_ko() else "Event guide →"
    checked = "확인" if LC.is_ko() else "Checked"
    link = f'<a href="{U("/hyrox-seoul/")}">{guide}</a> · ' if e.get("feature") and detail_link else ""
    return (f'<article class="card" id="{e["slug"]}" data-event-card {event_attrs(e, today)}><div class="chips">{badge(e["kind"])}</div>'
            f'<h3>{E(e["title"])}</h3><div class="when">{span(e["start"], e["end"], today.year)} · <b data-event-status>{status}</b></div>'
            f'<table class="facts"><tbody>{rows}</tbody></table>' + (f'<p class="muted">{E(e["note"])}</p>' if e["note"] else "") +
            f'<div class="meta">{link}<a href="{E(e["url"])}" rel="noopener noreferrer">{E(e["source_label"])}</a> · {checked} {dot(e["last_verified"])} {freshness(e["last_verified"], today)}{schedule_evidence(e, today)}</div></article>')

# ------------------------------------------------------------------ pages
HYROX_STATIONS = [("SkiErg", "1,000m"), ("Sled Push", "50m"), ("Sled Pull", "50m"),
                  ("Burpee Broad Jump", "80m"), ("Rowing", "1,000m"), ("Farmers Carry", "200m"),
                  ("Sandbag Lunges", "100m"), ("Wall Balls", "100 reps")]

def feature_metadata(e, ended):
    dates = span(e["start"], e["end"], None)  # Always include years, including on cached pages.
    if LC.is_ko():
        kind = "지난 대회" if ended else "대회 가이드"
        title = f'{e["title"]} · {kind} ({dates}, {e["venue"]})'
        desc = f'{kind}: {e["title"]}, {dates}, {e["venue"]}. 공식 일정과 확인된 내용이에요.'
        return title, desc
    title = f'{e["title"]} · {"Past event" if ended else "Event guide"} ({dates}, {e["venue"]})'
    desc = f'{"Historical reference" if ended else "Event guide"}: {e["title"]}, {dates}, {e["venue"]}. Official dates, facts and sources.'
    return title, desc

def feature_body(feat, venues, today):
    ended = event_lifecycle(feat, today)[0] == "ended"
    _, status = event_lifecycle(feat, today)
    def copy(tag, active, past, attrs=""):
        return (f'<{tag} {attrs} data-event-active-text="{E(active)}" data-event-ended-text="{E(past)}">'
                f'{E(past if ended else active)}</{tag}>')
    metadata = " ".join(f'data-{state}-{key}="{E(value)}"'
                        for state, past in (("active", False), ("ended", True))
                        for key, value in zip(("title", "description"), feature_metadata(feat, past)))
    stations = HYROX_STATIONS
    if LC.is_ko():
        stations = [("스키에르그", "1,000m"), ("슬레드 푸시", "50m"), ("슬레드 풀", "50m"),
                    ("버피 브로드 점프", "80m"), ("로잉", "1,000m"), ("파머스 캐리", "200m"),
                    ("샌드백 런지", "100m"), ("월볼", "100회")]
    trs = "".join(f"<tr><td>{i}</td><td>1km</td><td>{E(en)}</td><td>{E(d)}</td></tr>" for i, (en, d) in enumerate(stations, 1))
    hv = "".join(mini_card(v, today) for v in venues)
    if LC.is_ko():
        return f'''<section class="hero" data-event-page {event_attrs(feat, today)} {metadata}>
{copy("span", "대회 가이드", "지난 대회", 'class="eyebrow"')}
{copy("h1", feat["title"], "지난 대회: " + feat["title"])}
<div class="dday"><b data-event-status>{status}</b>{span(feat["start"], feat["end"], None)} · {E(feat["venue"])}</div>
<p data-event-ended-only{'' if ended else ' hidden'}><strong>지난 대회</strong> · 예정된 날짜가 지났어요. 이 페이지는 기록용이고, 대회 결과를 확인하지는 않아요.</p>
<p>일정과 대회 정보는 공식 페이지에서 가져왔어요.</p>
<div class="btnrow"><a class="btn btn-a" href="{E(feat["url"])}" rel="noopener noreferrer">공식 대회 페이지</a></div></section>
<div class="page"><h2>한눈에 보기</h2>
<table class="facts"><tbody>{"".join(f"<tr><th>{E(k)}</th><td>{E(val)}</td></tr>" for k, val in feat["facts"])}</tbody></table>
<h2>경기 형식</h2>
<p>1km 달리기와 기능 스테이션 하나예요. 한 세트씩, 여덟 번 반복해요.</p>
<table class="t"><thead><tr><th>#</th><th>달리기</th><th>스테이션</th><th>거리 · 횟수</th></tr></thead><tbody>{trs}</tbody></table>
<h2>종목</h2>
<ul><li>Open / Pro (개인)</li><li>Doubles / Doubles Pro (2인)</li><li>Relay: 4인 팀, 각자 2×1km와 스테이션 하나</li></ul>
<div class="note">종목·성별 무게는 공식 페이지에 있어요. 시즌마다 기준이 바뀔 수 있으니 <a href="https://hyrox.com/the-fitness-race/" rel="noopener noreferrer">HYROX 공식 가이드</a>를 봐 주세요. 접수 상태와 참가비는 공식 페이지 본문에서 확인하지 못해 싣지 않았어요.</div>
<h2>HYROX 훈련 참고</h2><p>공식 페이지에서 HYROX 수업이나 드롭인이 확인된 곳이에요. 가격은 확인된 곳만 보여 드려요.</p></div>
<div class="grid mini-venues">{hv}</div>
<div class="page"><p class="muted">확인된 사우나와 박스는 <a href="{U("/finder/")}">찾기</a>에서 볼 수 있어요.</p>
<p class="muted">{safety_text()}</p><p class="muted">확인 {dot(feat["last_verified"])} {freshness(feat["last_verified"], today)} · 출처 <a href="{E(feat["url"])}" rel="noopener noreferrer">{E(feat["source_label"])}</a> · <a href="https://hyrox.com/the-fitness-race/" rel="noopener noreferrer">HYROX 공식</a></p></div>'''
    return f'''<section class="hero" data-event-page {event_attrs(feat, today)} {metadata}>
{copy("span", "EVENT GUIDE", "PAST EVENT", 'class="eyebrow"')}
{copy("h1", feat["title"], "Past event: " + feat["title"])}
<div class="dday"><b data-event-status>{status}</b>{span(feat["start"], feat["end"], None)} · {E(feat["venue"])}</div>
<p data-event-ended-only{'' if ended else ' hidden'}><strong>Past event</strong> · These scheduled dates have ended. This page is a historical reference; it does not confirm event outcomes.</p>
<p>Dates and event information from the official page.</p>
<div class="btnrow"><a class="btn btn-a" href="{E(feat["url"])}" rel="noopener noreferrer">Official event page</a></div></section>
<div class="page"><h2>At a glance</h2>
<table class="facts"><tbody>{"".join(f"<tr><th>{E(k)}</th><td>{E(val)}</td></tr>" for k, val in feat["facts"])}</tbody></table>
<h2>Race format reference</h2>
<p>1km run, one functional station. One set. Eight times. Order and distances below.</p>
<table class="t"><thead><tr><th>#</th><th>Run</th><th>Station</th><th>Distance · reps</th></tr></thead><tbody>{trs}</tbody></table>
<h2>Divisions</h2>
<ul><li>Open / Pro (solo)</li><li>Doubles / Doubles Pro (pairs)</li><li>Relay: teams of 4, each runs 2×1km and one station</li></ul>
<div class="note">Weights by division and gender are on the official page. Standards can change by season; see the <a href="https://hyrox.com/the-fitness-race/" rel="noopener noreferrer">official HYROX guide</a>. Registration status and fees weren’t in the official page text, so they're not listed.</div>
<h2>HYROX training reference</h2><p>Places with HYROX classes or drop-ins confirmed on their official pages. Prices only when verified.</p></div>
<div class="grid mini-venues">{hv}</div>
<div class="page"><p class="muted">Find verified saunas and boxes in the <a href="/finder/">Finder</a>.</p>
<p class="muted">{SAFETY}</p><p class="muted">Checked {dot(feat["last_verified"])} {freshness(feat["last_verified"], today)} · Source <a href="{E(feat["url"])}" rel="noopener noreferrer">{E(feat["source_label"])}</a> · <a href="https://hyrox.com/the-fitness-race/" rel="noopener noreferrer">HYROX official</a></p></div>'''


# ------------------------------------------------------------------ magazine (articles)
ARTICLES = [  # newest first; the Magazine index remains available when empty.
    # 2026-10-20: old Wellness Report removed (archived in content/articles/_archive/). New English articles go here.
    {"slug": "the-cabinet-sauna-story", "file": "the-cabinet-sauna-story.md", "date": "2026-12-04", "category": "Sauna", "lang": "en",
     "title_en": "The Cabinet", "deck_en": "She leaves her phone and her clothes in a small cabinet. Then she goes in.",
     "published": False, "overseas": True, "redirect_to": "/sauna/"},
    {"slug": "bryan-johnson-sauna-protocol", "file": "bryan-johnson-sauna-protocol.md", "date": "2026-10-22", "category": "Sauna", "lang": "en",
     "title_en": "Bryan Johnson's Sauna Protocol, Read Closely", "deck_en": "Hot room, ice on the face. Here is what he says, and what the research says."},
]

def parse_article(meta):
    raw = (ROOT / "content/articles" / meta["file"]).read_text(encoding="utf-8")
    title = re.search(r"^# (.+)$", raw, re.M).group(1).strip()
    secs, cur = {}, None
    for line in raw.splitlines()[1:]:
        m = re.match(r"^## (.+)$", line)
        if m: cur = m.group(1).strip(); secs[cur] = []; continue
        if cur is not None: secs[cur].append(line)
    for k in secs: secs[k] = "\n".join(secs[k]).strip()
    keep = ("데크", "본문", "3줄 요약", "출처", "안내 문구")  # 자체 점검 and the video script are intentionally dropped
    return dict(meta, title=title, **{k: secs.get(k, "") for k in keep})  # 3줄 요약 and 출처 are optional (essays)

def cite(text):
    def sub(m):
        nums = [n.strip() for n in m.group(1).split(",")]
        return "(" + ", ".join(f'<a class="cite" href="#ref-{n}">{n}</a>' for n in nums) + ")"
    return re.sub(r"\((\d+(?:,\s*\d+)*)\)", sub, E(text))

BYLINE = 'Editor Cheon Han-saem'

def article_html(a):
    d = dt.date.fromisoformat(a["date"])
    ko_article = LC.is_ko() and a.get("slug") == KO.ARTICLE["slug"]
    body = KO.ARTICLE["body"] if ko_article else a["본문"]
    summary_src = "\n".join(KO.ARTICLE["summary"]) if ko_article else a["3줄 요약"]
    refs_src = KO.ARTICLE["refs"] if ko_article else a["출처"]
    note = KO.ARTICLE["note"] if ko_article else a["안내 문구"]
    title = KO.ARTICLE["title"] if ko_article else a["title_en"]
    deck = KO.ARTICLE["deck"] if ko_article else a["deck_en"]
    category = KO.ARTICLE["category"] if ko_article else a["category"]
    byline = "에디터 천한샘" if LC.is_ko() else BYLINE
    parts = []
    for blk in re.split(r"\n\s*\n", body):
        blk = blk.strip()
        if not blk: continue
        m = re.match(r"^Original post: (https://x\.com/\S+)$", blk)
        if m:
            label = "원문" if LC.is_ko() else "Original post"
            parts.append(f'<p>{label}: <a href="{E(m.group(1))}" rel="noopener noreferrer">{E(m.group(1).split("//")[1])}</a></p>'); continue
        m = ARTICLE_IMAGE.fullmatch(blk)
        if m: parts.append(f'<figure class="a-fig"><img src="{E(m.group(1))}" width="960" height="720" loading="lazy" decoding="async" alt="{E(m.group(2))}"></figure>'); continue
        if blk.startswith("Finder: "): parts.append(f'<p><a href="{U("/finder/")}">{E(blk[8:].strip())}</a></p>'); continue
        parts.append(f'<h2>{E(blk[4:].strip())}</h2>' if blk.startswith("### ") else f"<p>{cite(blk)}</p>")
    number_prefix = re.compile(r'^\d+\.\s*')
    summ = "".join(f"<li>{cite(number_prefix.sub('', l.strip()))}</li>" for l in summary_src.splitlines() if l.strip())
    refs = []
    for l in refs_src.splitlines():
        m = re.match(r"^(\d+)\.\s*(.+)$", l.strip())
        if not m: continue
        n, t = m.group(1), m.group(2)
        doi = re.search(r"DOI\s+(10\.\S+?)(?=\s*(?:\(|$))", t)
        link = f' <a href="https://doi.org/{E(doi.group(1))}" rel="noopener noreferrer">doi.org/{E(doi.group(1))}</a>' if doi else ""
        txt = re.sub(r"\s*DOI\s+10\.\S+", "", t)
        txt = re.sub(r"\s*\((?:PMID[^)]*|PMCID[^)]*)\)", "", txt).strip()
        refs.append(f'<li id="ref-{n}" value="{n}">{E(txt)}{link}</li>')
    brief = "짧게 보기" if LC.is_ko() else "In brief"
    sources = "참고 자료" if LC.is_ko() else "Sources"
    back = "← 글 전체" if LC.is_ko() else "← All articles"
    lang_attr = "ko" if ko_article or a.get("lang") != "en" else "en"
    head_close = '</header><div lang="en">' if (a.get("lang") == "en" and not ko_article) else (
        f'</header><div lang="{lang_attr}">' if ko_article else
        f'<p class="muted lang-note"><strong>Article in Korean.</strong> The full text below is in Korean.</p></header>'
        f'<div lang="ko"><p class="ko-title"><strong>{E(a["title"])}</strong></p>')
    return (f'<article class="article"><header class="a-head"><span class="eyebrow">{E(category)}</span><h1>{E(title)}</h1>'
            f'<p class="deck">{E(deck)}</p><div class="byline">{byline} · {dot(d)}</div>'
            + head_close
            + (f'<aside class="summary" aria-label="{brief}"><h2>{brief}</h2><ol>{summ}</ol></aside>' if summ else "")
            + f'<div class="a-body">{"".join(parts)}</div>'
            + (f'<section class="refs"><h2>{sources}</h2><ol>{"".join(refs)}</ol></section>' if refs else "")
            + f'<div class="note">{E(note)}</div></div>'
            + f'<p><a href="{U("/magazine/")}">{back}</a></p></article>')

def korea_map():
    label = ("한국 윤곽이에요. 핀은 공개된 도시와 구를 따라요." if LC.is_ko()
             else "Outline of Korea. Pins follow each place’s published city and district.")
    return (f'<svg class="korea-land" viewBox="0 0 400 520" role="img" aria-label="{label}">'
            '<path d="M168 52c22-12 62-10 80 10 14 16 10 36 20 52 14 18 36 24 40 46 4 20-12 34-8 54 4 22 20 34 16 56-4 20-20 32-26 52-6 18 2 34-12 50-16 18-42 26-64 20-20-6-34 6-54-2-20-8-32-26-38-48-6-22-20-36-16-58 4-18 18-30 14-52-4-22-18-36-12-58 6-22 22-34 20-56-2-22 12-42 30-56 8-6 8-8 10-10z"/>'
            '<path d="M148 438c20-12 58-10 72 6 8 12-4 26-24 30-24 4-50-6-56-20-4-8 0-12 8-16z"/>'
            '</svg>')

def place_sheet(venues, today):
    panels = []
    for v in venues:
        price, evidence = compact_price(v, today)
        price = price or E(shown("Pending"))
        visitor = visitors_cell(v, today)
        cold = cold_cell(v, today)
        checked = dot(v["last_verified"]) if v["last_verified"] else shown("date not confirmed")
        source = source_host_label(v["source"]) if v.get("source") else shown("Pending")
        if LC.is_ko() and source == "Official page":
            source = "공식 페이지"
        place = v["location"] if LC.is_ko() else venue_place(v)
        panels.append(
            f'<article class="sheet-panel" data-sheet="{E(v["slug"])}" hidden>'
            f'<p class="sheet-kicker">{E(v["kind"])}</p><h2>{E(v["title"])}</h2>'
            f'<p class="sheet-place">{E(place)}</p>'
            f'<ul class="sheet-facts"><li><span>{shown("Checked")}</span><b>{E(checked)}</b></li>'
            f'<li><span>{shown("Price")}</span><b>{price}</b></li><li><span>{shown("Visitors")}</span><b>{E(visitor)}</b></li>'
            f'<li><span>{shown("Rapid cold plunge")}</span><b>{E(cold)}</b></li><li><span>{shown("Source")}</span><b>{E(source)}</b></li></ul>{evidence}'
            f'<div class="sheet-actions"><a class="btn btn-d" href="{U("/finder/" + v["slug"] + "/")}">{shown("See details")}</a>'
            f'<a class="btn btn-o" href="{E(map_url(v))}" rel="noopener noreferrer">{shown("Directions")}</a>'
            f'{save_button(v)}</div></article>')
    return ('<aside class="place-sheet" id="place-sheet" hidden>'
            f'<button type="button" class="sheet-close" id="sheet-close">{shown("Close")}</button>'
            + "".join(panels) + '</aside>')

def place_pins(venues):
    return "".join(
        f'<button type="button" class="place-pin" data-pin-slug="{E(v["slug"])}" data-kind="{v["kind_key"]}" '
        f'data-place="{E(venue_place(v))}" aria-label="{E(v["title"])}"></button>'
        for v in venues)

def explorer_html(venues, ordered, today):
    cnt = len(venues)
    city_count = lambda key: sum(v["city_key"] == key for v in venues)
    cold_yes = sum(1 for v in venues if access_decisions(v, today)["rapid_cold_plunge"].status == "yes")
    if LC.is_ko():
        cities = [("", "전체"), ("seoul", "서울"), ("busan", "부산"), ("jeju", "제주"), ("gyeonggi", "경기")]
        types = [("", "전체"), ("box", "크로스핏 · HYROX 박스"), ("sauna", "사우나")]
        cold_chip = ('<label class="chip-check"><input id="f-cold" type="checkbox"> 급랭탕</label>' if cold_yes else
                     '<label class="chip-check"><input id="f-cold" type="checkbox" disabled> 급랭탕</label>'
                     ' <span class="muted">급랭탕이 공식 확인된 곳이 아직 없어요. 일반 냉탕·냉수 샤워와는 달라요.</span>')
        return f'''
<form class="filters" aria-label="필터">
 <div class="fgroup"><span>도시</span><div class="seg" data-seg="city" role="group" aria-label="도시">{"".join(f'<button type="button" data-v="{k}" aria-pressed="false">{E(t)}</button>' for k, t in cities)}</div></div>
 <div class="fgroup"><span>유형</span><div class="seg" data-seg="type" role="group" aria-label="유형">{"".join(f'<button type="button" data-v="{k}" aria-pressed="false">{E(t)}</button>' for k, t in types)}</div></div>
 <div class="fgroup"><label for="f-q">이름이나 지역 검색</label><input id="f-q" type="search" placeholder="예: 한남, 부산, 호텔" autocomplete="off"></div>
 <div class="fgroup"><span>이용</span><div class="seg" role="group" aria-label="이용">
 <label class="chip-check"><input id="f-dropin" type="checkbox"> 운동 드롭인</label>
 {cold_chip}
 <label class="chip-check"><input id="f-visitor" type="checkbox"> 사우나 입장 (비투숙객)</label>
 <p class="muted">드롭인은 박스, 사우나 입장은 비투숙객 기준이에요. 급랭탕(15℃ 이하 냉수풀)만 냉탕 필터에 포함돼요.</p>
 </div></div>
 <details class="more-filters"><summary>필터 더보기 <span id="f-more-count"></span></summary><div class="more-filter-fields">
 <div class="fgroup"><label for="f-sub">사우나 유형</label><select id="f-sub"><option value="">전체</option><option value="hotel">호텔 사우나</option><option value="boutique">부티크 사우나</option><option value="spa">대형 스파 · 온천</option></select></div>
 <div class="fgroup"><label for="f-sort">정렬</label><select id="f-sort"><option value="">기본</option><option value="date">최근 확인순</option><option value="name">가나다순</option></select></div>
 <div class="fgroup"><label for="f-sunday">일요일</label><select id="f-sunday"><option value="">전체</option><option value="yes">운영 (확인됨)</option><option value="no">휴무 (확인됨)</option><option value="unk">확인 중</option></select></div>
 <div class="fgroup"><span>가격</span><label class="chk"><input id="f-price" type="checkbox"> 가격이 확인된 곳만</label></div>
 <div class="fgroup"><span>공식 목록</span><label class="chk"><input id="f-hyrox" type="checkbox"> HYROX 짐 (공식 목록)</label> <label class="chk"><input id="f-cf" type="checkbox"> 크로스핏 가맹 (확인됨)</label></div>
 <div class="fgroup"><span>&nbsp;</span><button id="f-reset" data-reset type="button" class="btn btn-d">처음부터</button></div>
 </div></details>
</form>
<div class="finder-toolbar"><p class="count" id="f-count" aria-live="polite">{cnt}곳</p>
<div class="view-switch" role="group" aria-label="보기"><button type="button" id="view-list" aria-pressed="true">목록</button><button type="button" id="view-map" aria-pressed="false">지도</button></div></div>
<div class="finder-stage">
<section class="place-map" id="place-map" hidden>
<p class="map-note">핀은 공개된 도시와 구를 따라요. 길찾기는 각 장소에서 열려요.</p>
<div class="map-frame">
<div class="map-world" id="map-world">{korea_map()}<div class="map-pins" id="map-pins">{place_pins(ordered)}</div></div>
<div class="map-tools"><button type="button" id="map-zoom-in" aria-label="확대">+</button><button type="button" id="map-zoom-out" aria-label="축소">−</button></div>
<p class="map-legend"><span class="legend-sauna">사우나</span><span class="legend-box">박스</span></p>
</div>
<div class="area-cities">
<button type="button" id="jump-all" data-city="" aria-pressed="true"><b>전체 도시</b><span data-count data-count-for="">{cnt}곳</span></button>
<button type="button" id="jump-seoul" data-city="seoul" aria-pressed="false"><b>서울</b><span data-count data-count-for="seoul">{city_count("seoul")}곳</span></button>
<button type="button" id="jump-gyeonggi" data-city="gyeonggi" aria-pressed="false"><b>경기</b><span data-count data-count-for="gyeonggi">{city_count("gyeonggi")}곳</span></button>
<button type="button" id="jump-busan" data-city="busan" aria-pressed="false"><b>부산</b><span data-count data-count-for="busan">{city_count("busan")}곳</span></button>
<button type="button" id="jump-jeju" data-city="jeju" aria-pressed="false"><b>제주</b><span data-count data-count-for="jeju">{city_count("jeju")}곳</span></button>
</div></section>
<div class="grid" id="finder-list">{"".join(venue_card(v, today, preview=True) for v in ordered)}</div>
</div>
{place_sheet(ordered, today)}
<div class="empty" id="f-empty" hidden><p id="f-no-match">맞는 장소가 없어요. 필터를 줄여 보세요.</p>
<p id="f-no-sunday" hidden>이 장소들의 일요일 운영은 아직 확인 중이에요. 가기 전에 공식 페이지를 확인해 주세요.</p>
<p id="f-empty-hint" class="muted"></p>
<div class="empty-actions"><button type="button" id="f-release-one" data-release-key hidden>이 조건만 해제</button>
<button type="button" id="f-show-unconfirmed" data-unconfirmed-key="sunday" hidden>확인 중인 후보 보기</button>
<button type="button" class="btn btn-d" data-reset>처음부터</button></div></div>
<div class="note">“확인됨”은 업장 공식 페이지에서 직접 읽었다는 뜻이에요. “일부 확인”은 주소처럼 일부만 확인했다는 뜻이에요. 일요일 운영은 상세 페이지의 공식 출처와 확인일을 따라요. 공식 목록 표시는 확인일에 직접 본 곳에만 붙어요.</div>
<noscript><p class="muted">필터는 자바스크립트가 필요해요. 전체 목록은 없이도 볼 수 있어요.</p></noscript>'''
    seg = lambda g, items: '<div class="seg" data-seg="%s" role="group" aria-label="%s">' % (g, g.title()) + "".join(f'<button type="button" data-v="{k}" aria-pressed="false">{E(t)}</button>' for k, t in items) + "</div>"
    place_word = lambda n: "place" if n == 1 else "places"
    cold_chip = ('<label class="chip-check"><input id="f-cold" type="checkbox"> Rapid cold plunge</label>' if cold_yes else
                 '<label class="chip-check"><input id="f-cold" type="checkbox" disabled> Rapid cold plunge</label>'
                 ' <span class="muted">No venue&#x27;s rapid cold plunge is officially confirmed yet. Different from a regular cold bath or cold shower.</span>')
    return f'''
<form class="filters" aria-label="Filters">
 <div class="fgroup"><span>City</span>{seg("city", [("", "All"), ("seoul", "Seoul"), ("busan", "Busan"), ("jeju", "Jeju"), ("gyeonggi", "Gyeonggi")])}</div>
 <div class="fgroup"><span>Type</span>{seg("type", [("", "All"), ("box", "CrossFit · HYROX boxes"), ("sauna", "Saunas")])}</div>
 <div class="fgroup"><label for="f-q">Search name or area</label><input id="f-q" type="search" placeholder="e.g. Hannam, Busan, hotel" autocomplete="off"></div>
 <div class="fgroup"><span>Visit</span><div class="seg" role="group" aria-label="Visit">
 <label class="chip-check"><input id="f-dropin" type="checkbox"> Gym drop-in</label>
 {cold_chip}
 <label class="chip-check"><input id="f-visitor" type="checkbox"> Sauna entry (non-guests)</label>
 <p class="muted">Drop-in covers boxes; sauna entry means non-guests. Only rapid cold plunge (cold pool ≤ 15°C) is in the cold filter.</p>
 </div></div>
 <details class="more-filters"><summary>More filters <span id="f-more-count"></span></summary><div class="more-filter-fields">
 <div class="fgroup"><label for="f-sub">Sauna type</label><select id="f-sub"><option value="">All</option><option value="hotel">Hotel Saunas</option><option value="boutique">Boutique Saunas</option><option value="spa">Large Spa · Hot Spring</option></select></div>
 <div class="fgroup"><label for="f-sort">Sort</label><select id="f-sort"><option value="">Default</option><option value="date">Recently checked</option><option value="name">A–Z</option></select></div>
 <div class="fgroup"><label for="f-sunday">Sunday</label><select id="f-sunday"><option value="">All</option><option value="yes">Open (verified)</option><option value="no">Closed (verified)</option><option value="unk">Not confirmed</option></select></div>
 <div class="fgroup"><span>Price</span><label class="chk"><input id="f-price" type="checkbox"> Price confirmed only</label></div>
 <div class="fgroup"><span>Official lists</span><label class="chk"><input id="f-hyrox" type="checkbox"> HYROX gyms (official list)</label> <label class="chk"><input id="f-cf" type="checkbox"> CrossFit affiliates (verified)</label></div>
 <div class="fgroup"><span>&nbsp;</span><button id="f-reset" data-reset type="button" class="btn btn-d">Start over</button></div>
 </div></details>
</form>
<div class="finder-toolbar"><p class="count" id="f-count" aria-live="polite">{cnt} places</p>
<div class="view-switch" role="group" aria-label="View"><button type="button" id="view-list" aria-pressed="true">List</button><button type="button" id="view-map" aria-pressed="false">Map</button></div></div>
<div class="finder-stage">
<section class="place-map" id="place-map" hidden>
<p class="map-note">Pins follow the published city and district. Street directions open from each place.</p>
<div class="map-frame">
<div class="map-world" id="map-world">{korea_map()}<div class="map-pins" id="map-pins">{place_pins(ordered)}</div></div>
<div class="map-tools"><button type="button" id="map-zoom-in" aria-label="Zoom in">+</button><button type="button" id="map-zoom-out" aria-label="Zoom out">−</button></div>
<p class="map-legend"><span class="legend-sauna">Sauna</span><span class="legend-box">Box</span></p>
</div>
<div class="area-cities">
<button type="button" id="jump-all" data-city="" aria-pressed="true"><b>All cities</b><span data-count data-count-for="">{cnt} {place_word(cnt)}</span></button>
<button type="button" id="jump-seoul" data-city="seoul" aria-pressed="false"><b>Seoul</b><span data-count data-count-for="seoul">{city_count("seoul")} {place_word(city_count("seoul"))}</span></button>
<button type="button" id="jump-gyeonggi" data-city="gyeonggi" aria-pressed="false"><b>Gyeonggi</b><span data-count data-count-for="gyeonggi">{city_count("gyeonggi")} {place_word(city_count("gyeonggi"))}</span></button>
<button type="button" id="jump-busan" data-city="busan" aria-pressed="false"><b>Busan</b><span data-count data-count-for="busan">{city_count("busan")} {place_word(city_count("busan"))}</span></button>
<button type="button" id="jump-jeju" data-city="jeju" aria-pressed="false"><b>Jeju</b><span data-count data-count-for="jeju">{city_count("jeju")} {place_word(city_count("jeju"))}</span></button>
</div></section>
<div class="grid" id="finder-list">{"".join(venue_card(v, today, preview=True) for v in ordered)}</div>
</div>
{place_sheet(ordered, today)}
<div class="empty" id="f-empty" hidden><p id="f-no-match">No matching places. Try fewer filters.</p>
<p id="f-no-sunday" hidden>Sunday opening is unverified for these places. Check the venue’s official page before you go.</p>
<p id="f-empty-hint" class="muted"></p>
<div class="empty-actions"><button type="button" id="f-release-one" data-release-key hidden>Release this filter</button>
<button type="button" id="f-show-unconfirmed" data-unconfirmed-key="sunday" hidden>View unconfirmed candidates</button>
<button type="button" class="btn btn-d" data-reset>Start over</button></div></div>
<div class="note">"Verified" means we read the info directly on the venue’s official page. "Partly verified" means only some items, like the address. Sunday status uses its own official source and check date on the venue page. "CrossFit affiliate verified" and "HYROX official gym list verified" appear only where we saw the place ourselves in that official page or list on the check date. No mark means still checking.</div>
<noscript><p class="muted">Filters need JavaScript. The full list still works without it.</p></noscript>'''

def build(site, venues, events, today, vevents=(), creators=()):
    venues = [v for v in venues if is_korea_venue(v)]
    inventory = events if isinstance(events, EventInventory) else reconcile_events(events, vevents, today)
    events = localize_events(inventory.published)
    vevents = inventory.feed_only
    by_slug = {v["slug"]: v for v in venues}
    feat = next((e for e in events if e.get("feature")), None)
    site.feature = feat  # Set before any page/footer is rendered.
    upcoming = localize_events(inventory.upcoming)
    ordered = sorted(venues, key=lambda v: (not v["price"], v["status"] != "verified", -len(v["facts"]), v["order"]))
    cnt_box = sum(v["kind_key"] == "box" for v in venues); cnt_sauna = len(venues) - cnt_box
    explorer = explorer_html(venues, ordered, today)
    finder_label = KO.FINDER_LABEL if LC.is_ko() else FINDER_LABEL
    tabs = KO.TABS if LC.is_ko() else TABS
    illustrations_src = KO.ILLUSTRATIONS if LC.is_ko() else ILLUSTRATIONS
    # ---- home: search records stay hidden until a nonblank query.
    records = "".join(f'<li data-search="{E(search_text(v))}" hidden><a href="{U("/finder/" + v["slug"] + "/")}">{E(v["title"])}</a>'
                      f'<span>{E(v["city_ko"] if LC.is_ko() else v["city"])} · {E(v["kind"])}</span></li>' for v in venues)
    open_guide = "가이드 열기 ›" if LC.is_ko() else "Open guide ›"
    illustrations = "".join(f'<li><a class="home-ill-link" href="{U("/guide/")}#{k}">'
                            f'<img src="/assets/img/guide/{f}-thumb.png" width="252" height="315" loading="lazy" decoding="async" alt="{E(d)}">'
                            f'<span><b>{E(t)}</b><em>{open_guide}</em></span></a></li>' for k, f, t, d in illustrations_src)
    if LC.is_ko():
        body = f'''<div class="home-search">{lang_switch("/")}<p class="home-kicker">한셋</p><h1>한국에서 땀 흘리기</h1>
<p class="home-script">내 페이스로</p>
<p class="home-lead">사우나와 트레이닝 박스, 확인일과 함께 모았어요.</p>
<p class="home-script home-script-sub">확인하고, 올려요</p>
<form class="search-form" action="{U("/finder/")}" role="search"><label class="vh" for="home-q">한국에서 어디에서 땀 흘리고 싶나요?</label>
<input id="home-q" name="q" type="search" placeholder="한국에서 어디에서 땀 흘리고 싶나요?" autocomplete="off" aria-controls="search-results"></form>
<div class="home-switch" role="group" aria-label="둘러보기"><a class="selected" href="{U("/sauna/")}">땀</a><a id="open-finder" href="finder/">찾기</a><a href="{U("/magazine/")}">매거진</a></div>
<div id="search-results" hidden><p id="search-count" role="status" aria-live="polite"></p><ul class="search-records">{records}</ul></div></div>
<section class="home-illustrations" aria-labelledby="home-pictures"><h2 id="home-pictures">그림으로 보기</h2>
<p>처음이라면 손그림 가이드부터 열어 보세요.</p><ul class="home-ill-list">{illustrations}</ul>
<p class="safety">{safety_text()}</p></section>'''
        site.add("/", "한셋, 한국에서 땀 흘리기", "한국의 부티크 사우나, 호텔 사우나, HYROX 짐, 크로스핏 박스를 확인일과 공식 출처와 함께 안내해요.", body, "home", ("search.js",))
    else:
        body = f'''<div class="home-search">{lang_switch("/")}<p class="home-kicker">HANSET</p><h1>SWEAT ON KOREA</h1>
<p class="home-script">find your pace</p>
<p class="home-lead">Saunas and training boxes, each with a check date.</p>
<p class="home-script home-script-sub">checked, then listed</p>
<form class="search-form" action="/finder/" role="search"><label class="vh" for="home-q">Where do you want to sweat in Korea?</label>
<input id="home-q" name="q" type="search" placeholder="Where do you want to sweat in Korea?" autocomplete="off" aria-controls="search-results"></form>
<div class="home-switch" role="group" aria-label="Browse"><a class="selected" href="/sauna/">Sweat</a><a id="open-finder" href="finder/">Finder</a><a href="/magazine/">Magazine</a></div>
<div id="search-results" hidden><p id="search-count" role="status" aria-live="polite"></p><ul class="search-records">{records}</ul></div></div>
<section class="home-illustrations" aria-labelledby="home-pictures"><h2 id="home-pictures">In pictures</h2>
<p>Hand-drawn guides for first-timers. Tap to open.</p><ul class="home-ill-list">{illustrations}</ul>
<p class="safety">{SAFETY}</p></section>'''
        site.add("/", "HANSET, Sweat on Korea", "English guide to Korean boutique & hotel saunas, HYROX gyms, and CrossFit boxes for visitors to Korea. Verified prices and check dates.", body, "home", ("search.js",))

    # ---- category lists: shared classification, scoped URL-searchable cards.
    for key, label in tabs[:-1]:
        selected = [v for v in ordered if key in venue_categories(v)]
        desc = f"{label} 장소를 한국에서 찾아보세요." if LC.is_ko() else f"Explore {label} in Korea."
        site.add(f"/{key}/", label, desc, category_body(key, label, selected, today), key, ("finder.js",))

    # ---- finder
    if LC.is_ko():
        fbody = f'''
<div class="finder-head"><p class="home-script">확인하고, 올려요</p><h1>드롭인 · 사우나 찾기</h1>
<p class="lead"><b>{cnt_box}</b> 박스 · <b>{cnt_sauna}</b> 사우나</p></div>
<h2 class="sr-only">전체 업장</h2>
{explorer}'''
        site.add("/finder/", f"{finder_label} — 한국", "한국의 크로스핏·HYROX 박스와 호텔·부티크 사우나예요. 도시, 유형, 일요일, 확인된 가격으로 걸러 볼 수 있어요.", fbody, "finder", ("finder.js", "finder-map.js"), listing=ordered)
        saved_items = "".join(
            f'<li data-saved-item="{E(v["slug"])}" hidden><a href="{U("/finder/" + v["slug"] + "/")}">{E(v["title"])}</a></li>'
            for v in ordered)
        site.add("/saved/", "저장한 장소", "이 기기에만 저장돼요. 한셋으로 보내지 않아요.",
                 '<div class="page"><h1>저장한 장소</h1><p class="lead">이 기기에만 저장돼요.</p>'
                 f'<ul id="saved-list">{saved_items}</ul><p id="saved-empty">아직 저장한 장소가 없어요.</p>'
                 f'<p><a class="btn btn-d" href="{U("/finder/")}">찾기 열기</a></p></div>', "finder", ("saved.js",))
    else:
        fbody = f'''
<div class="finder-head"><p class="home-script">checked, then listed</p><h1>DROP-IN &amp; SAUNA FINDER</h1>
<p class="lead"><b>{cnt_box}</b> boxes · <b>{cnt_sauna}</b> saunas</p></div>
<h2 class="sr-only">All venues</h2>
{explorer}'''
        site.add("/finder/", f"{FINDER_LABEL} — Korea", "CrossFit and HYROX boxes, hotel and boutique saunas in Korea. Filter by city, type, Sunday hours and confirmed prices. Every entry with a check date and source.", fbody, "finder", ("finder.js", "finder-map.js"), listing=ordered)
        saved_items = "".join(
            f'<li data-saved-item="{E(v["slug"])}" hidden><a href="/finder/{E(v["slug"])}/">{E(v["title"])}</a></li>'
            for v in ordered)
        site.add("/saved/", "Saved places", "Places saved on this device. Nothing is sent to HANSET.",
                 '<div class="page"><h1>Saved places</h1><p class="lead">Saved on this device only.</p>'
                 f'<ul id="saved-list">{saved_items}</ul><p id="saved-empty">No saved places yet.</p>'
                 '<p><a class="btn btn-d" href="/finder/">Open Finder</a></p></div>', "finder", ("saved.js",))

    # ---- venue pages
    hyrox_v = [v for v in venues if v["hyrox"]]
    by_city = {}
    for v in venues:
        by_city.setdefault(v["city_key"], []).append(v)
    for city in by_city:
        by_city[city].sort(key=lambda v: v["order"])
    all_ordered = sorted(venues, key=lambda v: v["order"])
    for v in venues:
        glance, source_rows, checklist, past_block = detail_facts(v, today)
        links = []
        if v["website"] and "map.naver.com" not in v["website"]:
            links.append(f'<a class="btn btn-d" href="{E(v["website"])}" rel="noopener noreferrer">{shown("Official site")}</a>')
        if v["booking"] and v["booking"] != v["website"]:
            links.append(f'<a class="btn btn-d" href="{E(v["booking"])}" rel="noopener noreferrer">{shown("Official booking")}</a>')
        links.append(f'<a class="btn btn-d" href="{E(map_url(v))}" rel="noopener noreferrer">{shown("Open in map")}</a>')
        srcs = [f'<a href="{E(v["source"])}" rel="noopener noreferrer">{E(source_host_label(v["source"]))}</a>'] + [f'<a href="{E(u)}" rel="noopener noreferrer">{E(l)}</a>' for l, u in v["extra_sources"]]
        tips = venue_notes_html(v, "Tip", shown("Tips · Heads-up"), v["tips"], today)
        if is_outdated(v["last_verified"], today):
            stale = (f'<div class="note">{KO.OUTDATED} · 마지막 확인이 {STALE_DAYS}일이 넘었어요. 가기 전에 업장에 확인해 주세요.</div>' if LC.is_ko()
                     else f'<div class="note">{OUTDATED} · Last checked over {STALE_DAYS} days ago. Confirm with the venue before you go.</div>')
        else:
            stale = ""
        safety = f'<p class="safety">{safety_text()}</p>' if v["kind_key"] == "sauna" else ""
        offrows = f'<tr><th>{shown("Official list")}</th><td>{off_html(v, today)}</td></tr>' if v["off"]["cf"] or v["off"]["hyrox"] else ""
        if LC.is_ko():
            ko_addr = next((val for k, val in v["facts_ko"] if k in ("주소", "주소(공식)", "도로명 주소", "정식 상호·주소")), "")
            extra_addr = f'<tr><th>주소</th><td>{E(ko_addr or v.get("address") or "")}</td></tr>' if (ko_addr or v.get("address")) and not any(k in ("주소", "주소(공식)", "도로명 주소") for k, _ in v["facts_ko"]) else ""
        else:
            extra_addr = f'<tr><th>Address</th><td>{E(en_only(v["address"]))}</td></tr>' if en_only(v["address"] or "") and not any(k == "주소" for k, _ in v["facts_ko"]) else ""
        sunday_row = sunday_status_row(v)
        sunrow = f'<tr><th>{E(shown(sunday_row.key))}</th><td>{fact_value_html(sunday_row, v, today)}</td></tr>'
        _ar = ARCHIVE_BY_VENUE.get(v["slug"])
        _ae = AERIAL_BY_VENUE.get(v["slug"])
        if LC.is_ko():
            aer_alt = KO.AERIAL.get(v["slug"], "")
            aer_blk = (f'<!--aerial--><section class="archbox aerbox" id="aerial"><h2>위에서 그린 그림</h2><a class="illc" href="{U("/archive/")}#aerial-{v["slug"]}"><picture><img src="/assets/img/aerial/{_ae[0]}-thumb.webp" width="252" height="315" loading="lazy" decoding="async" alt="{E(aer_alt)}"></picture>'
                       f'<span><b>{E(v["title"])}</b><em>위에서 보기 · 눌러서 보기 ›</em></span></a></section><!--/aerial-->') if _ae else ""
            ar = KO.ARCHIVE.get(v["slug"])
            arch_blk = (f'<section class="archbox"><h2>손그림 스케치</h2><a class="illc" href="{U("/archive/")}#{v["slug"]}"><picture><img src="/assets/img/archive/{_ar[0]}-thumb.png" width="252" height="315" loading="lazy" decoding="async" alt="{E(ar[2])}"></picture>'
                        f'<span><b>{E(ar[1])}</b><em>눌러서 보기 ›</em></span></a></section>') if _ar and ar else ""
        else:
            aer_blk = (f'<!--aerial--><section class="archbox aerbox" id="aerial"><h2>Bird’s-eye drawing</h2><a class="illc" href="/archive/#aerial-{v["slug"]}"><picture><img src="/assets/img/aerial/{_ae[0]}-thumb.webp" width="252" height="315" loading="lazy" decoding="async" alt="{E(_ae[2])}"></picture>'
                       f'<span><b>{E(v["title"])}</b><em>From above · Tap to view ›</em></span></a></section><!--/aerial-->') if _ae else ""
            arch_blk = (f'<section class="archbox"><h2>Hand-drawn sketch</h2><a class="illc" href="/archive/#{v["slug"]}"><picture><img src="/assets/img/archive/{_ar[0]}-thumb.png" width="252" height="315" loading="lazy" decoding="async" alt="{E(_ar[4])}"></picture>'
                        f'<span><b>{E(_ar[2])}</b><em>Tap to view ›</em></span></a></section>') if _ar else ""
        city_group = by_city.get(v["city_key"], [])
        same_city = len(city_group) > 1
        if same_city:
            idx = next((i for i, x in enumerate(city_group) if x["slug"] == v["slug"]), 0)
            nxt = city_group[(idx + 1) % len(city_group)]
        else:
            idx = next((i for i, x in enumerate(all_ordered) if x["slug"] == v["slug"]), 0)
            nxt = all_ordered[(idx + 1) % len(all_ordered)]
        if LC.is_ko():
            next_label = f'이 도시의 다음 장소: {E(nxt["title"])} ›' if same_city else f'다음: {E(nxt["title"])} ›'
        else:
            next_label = f'Next in this city: {E(nxt["title"])} ›' if same_city else f'Next: {E(nxt["title"])} ›'
        next_html = f'<p class="next-venue"><a href="{U("/finder/" + nxt["slug"] + "/")}">{next_label}</a></p>'
        script = ("따뜻한 돌, 차가운 물" if v["kind_key"] == "sauna" else "내 페이스로") if LC.is_ko() else ("warm stone, cold water" if v["kind_key"] == "sauna" else "find your pace")
        glance_h = shown("At a glance")
        notes_h = shown("Source notes")
        checked_word = "확인" if LC.is_ko() else "Checked"
        ref_word = "참고" if LC.is_ko() else "Reference"
        last_word = "마지막 확인" if LC.is_ko() else "Last checked"
        source_word = "출처" if LC.is_ko() else "Source"
        corr = "정정 요청" if LC.is_ko() else "Report a correction"
        body = f'''<div class="detail"><p class="crumb"><a href="{U("/finder/")}">{finder_label}</a> › {E(v["city_ko"])}</p>
{v_badges(v, today)}{amenity_badges(v)}<p class="home-script">{script}</p><h1>{E(v["title"])}</h1><p class="muted">{E(v["location"])}</p>
<div class="detail-hero">{fact_strip(v, today)}<div class="detail-media">{venue_media(v)}</div></div>{stale}
<div class="btnrow detail-actions">{"".join(links)}{save_button(v)}</div>
{visit_date_html(v, today)}{copy_block_html(v)}
<section class="detail-glance" aria-labelledby="glance-heading"><h2 id="glance-heading">{glance_h}</h2>
{glance}
<p class="meta">{checked_word} {dot(v["last_verified"])} {freshness(v["last_verified"], today)} · {ref_word} <a href="{E(v["source"])}" rel="noopener noreferrer">{E(source_host_label(v["source"]))}</a></p></section>
<h2>{notes_h}</h2><table class="facts"><tbody>{source_rows}{extra_addr}{sunrow}{closed_row(v, today)}{offrows}</tbody></table>
{past_block}{tips}{checklist}{aer_blk}{arch_blk}
<div class="verify"><p><strong>{last_word} {dot(v["last_verified"])}</strong> {freshness(v["last_verified"], today)}</p><p>{source_word}: {" · ".join(srcs)}</p>
<p><a href="{U("/corrections/")}">{corr}</a></p></div>
{next_html}
{detail_related_guides(v)}
<div class="btnrow">{"".join(links)}</div>{safety}</div>'''
        desc = (clip(f"{v['title']} — {v['kind']}, {v['city_ko']}. 출처, 확인 상태, 방문 정보를 모았어요.") if LC.is_ko()
                else clip(f"{v['title']} — {v['kind']} in {v['city']}. Sources, verification status and visitor information."))
        site.add(f"/finder/{v['slug']}/", f"{v['title']}", desc, body,
                 next((key for key in ("sauna", "crossfit", "gym", "hyrox") if key in venue_categories(v)), ""), ("detail.js",), venue=v)

    # ---- events
    cards = "".join(event_card(e, today, detail_link=feat is not None and e["slug"] == feat["slug"]) for e in upcoming)
    empty = ('<p>지금 공식 확인된 대회가 없어요.</p><p class="muted">확인되는 대로 올려 드려요.</p>' if LC.is_ko() else
             '<p>No officially confirmed races right now.</p><p class="muted">We add them as they’re confirmed.</p>')
    listing = (f'<div data-events-calendar><div class="ev">{cards}</div>{vevents_section(vevents, today)}'
               f'<div class="empty" data-events-empty{" hidden" if inventory.calendar else ""}>{empty}</div></div>')
    if LC.is_ko():
        ebody = f'''<div class="page"><h1>이벤트 캘린더</h1></div>
{listing}
<div class="note">모음 사이트에만 있는 대회는 주최 측이 확인할 때까지 기다려요. 참가비는 공식 페이지에서 읽은 경우만 실어요. <a href="/events.ics">전체 일정 받기 (.ics)</a></div>'''
        site.add("/events/", "이벤트 캘린더", "공식 페이지에서 날짜가 확인된 대회예요.", ebody, "events", ("dday.js",))
    else:
        ebody = f'''<div class="page"><h1>Event Calendar</h1></div>
{listing}
<div class="note">Races listed only on aggregator sites wait until the organizer confirms. Fees appear only when read on the official page. <a href="/events.ics">Download all dates (.ics)</a></div>'''
        site.add("/events/", "Event Calendar", "Race dates confirmed on official pages.", ebody, "events", ("dday.js",))

    # ---- creators (verified feed; page only when there is data)
    if creators:
        if LC.is_ko():
            cbody = (f'<div class="page"><h1>크리에이터</h1></div>'
                     f'<section class="sec vsec" aria-label="크리에이터"><div class="vlist">{"".join(creator_card(c, today) for c in creators)}</div>'
                     f'<p class="muted">공개 프로필 · 확인일 있음</p></section>')
            site.add("/creators/", "크리에이터", "한국의 크로스핏, HYROX, 러닝, 사우나 크리에이터예요. 공개 프로필을 날짜와 함께 확인해요.", cbody, "creators")
        else:
            cbody = (f'<div class="page"><h1>Creators</h1></div>'
                     f'<section class="sec vsec" aria-label="Creators"><div class="vlist">{"".join(creator_card(c, today) for c in creators)}</div>'
                     f'<p class="muted">Public profiles · dated</p></section>')
            site.add("/creators/", "Creators", "CrossFit, HYROX, running and sauna creators in Korea. Public profiles, checked by date.", cbody, "creators")

    # ---- optional feature (the historical route remains available after its end)
    if feat:
        title, desc = feature_metadata(feat, event_lifecycle(feat, today)[0] == "ended")
        site.add("/hyrox-seoul/", title, desc, feature_body(feat, hyrox_v, today), "", ("dday.js",))

    # ---- magazine
    arts = [parse_article(m) for m in published_articles()]
    for a in arts:  # magazine pages only when there are articles
        if LC.is_ko() and a["slug"] == KO.ARTICLE["slug"]:
            site.add(f"/magazine/{a['slug']}/", KO.ARTICLE["title"], clip(KO.ARTICLE["deck"]), article_html(a), "magazine", article=a)
        else:
            site.add(f"/magazine/{a['slug']}/", a["title_en"], clip(a["deck_en"]), article_html(a), "magazine", article=a)
    if LC.is_ko():
        mcards = "".join(
            f'<article class="card mag-card"><div class="chips">{badge(KO.ARTICLE["category"] if a["slug"]==KO.ARTICLE["slug"] else a["category"])}</div>'
            f'<h3><a href="{U("/magazine/" + a["slug"] + "/")}">{E(KO.ARTICLE["title"] if a["slug"]==KO.ARTICLE["slug"] else a["title_en"])}</a></h3>'
            f'<div class="loc">{E(KO.ARTICLE["deck"] if a["slug"]==KO.ARTICLE["slug"] else a["deck_en"])}</div>'
            f'<div class="meta">에디터 천한샘 · {dot(dt.date.fromisoformat(a["date"]))}</div></article>' for a in arts)
        site.add("/magazine/", "매거진", "한셋 에디터가 공식 출처와 연구를 바탕으로 읽기 쉽게 정리한 웰니스 글이에요.",
                 f'<div class="page"><h1>매거진</h1></div><h2 class="vh">글</h2><div class="grid">{mcards or "<p class=muted>곧 올려 드려요</p>"}</div>', "magazine")
    else:
        mcards = "".join(f'<article class="card mag-card"><div class="chips">{badge(a["category"])}</div><h3><a href="/magazine/{a["slug"]}/">{E(a["title_en"])}</a></h3>'
                         f'<div class="loc">{E(a["deck_en"])}</div><div class="meta">{BYLINE} · {dot(dt.date.fromisoformat(a["date"]))}{"" if a.get("lang") == "en" else " · Article in Korean"}</div></article>' for a in arts)
        site.add("/magazine/", "Magazine", "Wellness reports from HANSET editors. Research and official sources, made easy to read.",
                 f'<div class="page"><h1>Magazine</h1></div><h2 class="vh">Articles</h2><div class="grid">{mcards or "<p class=muted>Coming soon</p>"}</div>', "magazine")

    # ---- archive (손그림 아카이브)
    if LC.is_ko():
        items = "".join(
            f'<article class="arc" id="{vs}"><a class="arcimg" href="/assets/img/archive/{f}.svg" target="_blank" rel="noopener" aria-label="{E(KO.ARCHIVE[vs][0])}: 크게 보기 (새 탭)">'
            f'<picture><source media="(min-width:720px)" srcset="/assets/img/archive/{f}-mid.png"><img src="/assets/img/archive/{f}-thumb.png" width="252" height="315" loading="lazy" decoding="async" alt="{E(KO.ARCHIVE[vs][2])}"></picture></a>'
            f'<div class="arcbody"><h2>{E(KO.ARCHIVE[vs][0])}</h2>'
            f'<div class="btnrow"><a class="btn btn-d" href="/assets/img/archive/{f}.svg" target="_blank" rel="noopener">크게 보기 ↗</a><a class="btn btn-d" href="{U("/finder/" + vs + "/")}">업장 상세</a></div></div></article>'
            for f, vs, t, st, d, sl, su in ARCHIVE if vs in KO.ARCHIVE)
        aitems = "".join(
            f'<article class="arc" id="aerial-{vs}"><a class="arcimg" href="/assets/img/aerial/{f}.svg" target="_blank" rel="noopener" aria-label="{E(KO.ARCHIVE.get(vs, ("", vs, ""))[1])} 위에서 그린 그림: 크게 보기 (새 탭)">'
            f'<picture><source media="(min-width:720px)" srcset="/assets/img/aerial/{f}-mid.webp"><img src="/assets/img/aerial/{f}-thumb.webp" width="252" height="315" loading="lazy" decoding="async" alt="{E(KO.AERIAL.get(vs, d))}"></picture></a>'
            f'<div class="arcbody"><h2>{E(KO.ARCHIVE.get(vs, ("", vs, ""))[1])}, 위에서 그린 그림</h2>'
            f'<div class="btnrow"><a class="btn btn-d" href="/assets/img/aerial/{f}.svg" target="_blank" rel="noopener">크게 보기 ↗</a><a class="btn btn-d" href="{U("/finder/" + vs + "/")}">업장 상세</a></div></div></article>'
            for f, vs, d in AERIAL)
        abody = f'''<div class="page"><h1>업장 스케치</h1>
<p class="muted">눌러서 크게 보기</p></div>
<!--aerial--><div id="aerial" class="aerwrap"><div class="page"><h2>위에서 그린 그림</h2><p class="lead">각 업장을 위에서 손으로 그렸어요.</p></div>
<div class="arcgrid aergrid">{aitems}</div></div><!--/aerial-->
<div class="page"><h2 id="sketches">층별 스케치</h2></div>
<div class="arcgrid">{items}</div>
<div class="page"><p class="muted">{safety_text()}</p></div>'''
        site.add("/archive/", "업장 스케치", "층과 구역을 손으로 그린 스케치예요.", abody, "guide")
    else:
        items = "".join(
            f'<article class="arc" id="{vs}"><a class="arcimg" href="/assets/img/archive/{f}.svg" target="_blank" rel="noopener" aria-label="{E(t)}: view larger (new tab)">'
            f'<picture><source media="(min-width:720px)" srcset="/assets/img/archive/{f}-mid.png"><img src="/assets/img/archive/{f}-thumb.png" width="252" height="315" loading="lazy" decoding="async" alt="{E(d)}"></picture></a>'
            f'<div class="arcbody"><h2>{E(t)}</h2>'
            f'<div class="btnrow"><a class="btn btn-d" href="/assets/img/archive/{f}.svg" target="_blank" rel="noopener">View larger ↗</a><a class="btn btn-d" href="/finder/{vs}/">Venue details</a></div></div></article>'
            for f, vs, t, st, d, sl, su in ARCHIVE)
        _vt = {a[1]: a[3] for a in ARCHIVE}
        aitems = "".join(
            f'<article class="arc" id="aerial-{vs}"><a class="arcimg" href="/assets/img/aerial/{f}.svg" target="_blank" rel="noopener" aria-label="{E(_vt.get(vs, vs))} bird’s-eye drawing: view larger (new tab)">'
            f'<picture><source media="(min-width:720px)" srcset="/assets/img/aerial/{f}-mid.webp"><img src="/assets/img/aerial/{f}-thumb.webp" width="252" height="315" loading="lazy" decoding="async" alt="{E(d)}"></picture></a>'
            f'<div class="arcbody"><h2>{E(_vt.get(vs, vs))}, from above</h2>'
            f'<div class="btnrow"><a class="btn btn-d" href="/assets/img/aerial/{f}.svg" target="_blank" rel="noopener">View larger ↗</a><a class="btn btn-d" href="/finder/{vs}/">Venue details</a></div></div></article>'
            for f, vs, d in AERIAL)
        abody = f'''<div class="page"><h1>Venue Sketches</h1>
<p class="muted">Tap to enlarge</p></div>
<!--aerial--><div id="aerial" class="aerwrap"><div class="page"><h2>Bird’s-eye drawings</h2><p class="lead">Each venue seen from above, drawn by hand.</p></div>
<div class="arcgrid aergrid">{aitems}</div></div><!--/aerial-->
<div class="page"><h2 id="sketches">Floor-by-floor sketches</h2></div>
<div class="arcgrid">{items}</div>
<div class="page"><p class="muted">{SAFETY}</p></div>'''
        site.add("/archive/", "Venue Sketches", "Hand-drawn sketches of floors and zones.", abody, "guide")

    # ---- static pages
    if LC.is_ko():
        pages = [("guide", "가이드", "찾기, 표시, 확인일을 읽는 법과 가기 전에 알아 둘 점을 안내해요.", "guide"),
                 ("faq", "자주 묻는 질문", "한셋이 확인하는 방법, 확인 중의 뜻, 정정 요청 방법을 안내해요.", "guide"),
                 ("about", "소개", "한셋은 한국의 크로스핏, HYROX, 호텔·부티크 사우나를 공식 출처와 확인일로 소개하는 웰니스 매거진이에요.", "about"),
                 ("privacy", "개인정보", "한셋은 추적 도구 없이 운영해요.", "about"),
                 ("corrections", "정정 요청", "잘못된 내용이 있으면 알려 주세요.", "about")]
        ill = KO.ILLUSTRATIONS
    else:
        pages = [("guide", "Guide", "How to read HANSET's finder, badges and check dates, and what to know before you go.", "guide"),
                 ("faq", "FAQ", "How HANSET verifies, what 'Pending' means, how to request a correction, and more.", "guide"),
                 ("about", "About", "HANSET is a wellness magazine that lists CrossFit, HYROX, hotel and boutique saunas in Korea with official sources and check dates.", "about"),
                 ("privacy", "Privacy", "HANSET runs without trackers.", "about"),
                 ("corrections", "Corrections", "See something wrong? Tell us.", "about")]
        ill = ILLUSTRATIONS
    for slug, title, desc, active in pages:
        frag = KO.PAGES[slug] if LC.is_ko() else (ROOT / f"content/pages/{slug}.html").read_text(encoding="utf-8")
        if slug == "guide":
            if LC.is_ko():
                feature_link = (f'<li><a href="{U("/hyrox-seoul/")}">대회 가이드: {E(feat["title"])}</a>: 일정과 공식 대회 안내예요.</li>' if feat else "")
                pics = '<h2 id="pictures">그림으로 보기</h2><p>처음이라면 손그림 가이드를 크게 열어 보세요.</p>'
                larger = "크게 보기 ↗"
                larger_aria = "크게 보기 (새 탭)"
            else:
                feature_link = (f'<li><a href="/hyrox-seoul/">Event guide: {E(feat["title"])}</a>: dates and official event reference.</li>' if feat else "")
                pics = '<h2 id="pictures">In pictures</h2><p>Hand-drawn guides for first-timers. Tap to enlarge.</p>'
                larger = "View larger ↗"
                larger_aria = "view larger (new tab)"
            frag = frag.replace("<!--FEATURE_LINK-->", feature_link)
            figs = "".join(f'<figure class="fig" id="{k}"><a class="figlink" href="/assets/img/guide/{f}.svg" target="_blank" rel="noopener" aria-label="{E(t)}: {larger_aria}"><img src="/assets/img/guide/{f}.svg" width="1080" height="1350" loading="lazy" decoding="async" alt="{E(d)}"></a><figcaption><strong>{E(t)}</strong><br><a href="/assets/img/guide/{f}.svg" target="_blank" rel="noopener">{larger}</a></figcaption></figure>' for k, f, t, d in ill)
            frag = frag.replace("<!--ILLUSTRATIONS-->", pics + f'<div class="figs">{figs}</div>')
        site.add(f"/{slug}/", title, desc, f'<div class="page">{frag}</div>', active)

    # ---- join (Google sign-up; the OAuth flow runs in functions/api/auth/*, server-side only)
    if LC.is_ko():
        jbody = f'''<h1>한셋에 가입해요.</h1>
<p class="lead">매주 드롭인과 사우나를 확인해 드려요.</p>
<p class="join-error" id="join-error" hidden role="alert">문제가 생겼어요. 다시 시도해 주세요.</p>
<form class="join-form" method="get" action="/api/auth/google">
<input type="hidden" name="nl" value="0">
<label class="chk"><input type="checkbox" name="nl" value="1" checked> 주간 추천을 보내 주세요.</label>
<button class="btn btn-d" type="submit">Google로 계속하기</button>
</form>
<p class="muted">Google로 가입하면 이메일, Google이 제공하는 이름, Google 계정 ID, 소식 수신 여부, 가입일을 저장해요. 다시 로그인하면 이메일과 이름을 새로 고치고, 처음 고른 소식 수신 여부와 가입일은 그대로 둬요. <a href="{U("/privacy/")}">개인정보</a></p>'''
        site.add("/join/", "한셋 — 가입", "Google로 한셋에 가입해요. 매주 드롭인과 사우나를 확인해 드려요.", f'<div class="page">{jbody}</div>', "about", ("join.js",))
        site.add("/join/welcome/", "가입됐어요", "한셋에 오신 것을 환영해요.", f'<div class="page"><h1>가입됐어요.</h1><p><a class="btn btn-d" href="{U("/")}">홈으로</a></p></div>', "about", noindex=True)
    else:
        jbody = '''<h1>Join HANSET.</h1>
<p class="lead">Weekly drop-ins and saunas, checked.</p>
<p class="join-error" id="join-error" hidden role="alert">Something went wrong. Try again.</p>
<form class="join-form" method="get" action="/api/auth/google">
<input type="hidden" name="nl" value="0">
<label class="chk"><input type="checkbox" name="nl" value="1" checked> Send me the weekly picks.</label>
<button class="btn btn-d" type="submit">Continue with Google</button>
</form>
<p class="muted">When you join with Google, we store your email, your name if Google provides it, your Google account ID, your newsletter choice, and your sign-up date. Signing in again refreshes your email and name and keeps your original newsletter choice and sign-up date. <a href="/privacy/">Privacy</a></p>'''
        site.add("/join/", f"{BRAND_EN} — Join", "Join HANSET with Google. Weekly drop-ins and saunas, checked.", f'<div class="page">{jbody}</div>', "about", ("join.js",))
        site.add("/join/welcome/", "You're in", "Welcome to HANSET.", '<div class="page"><h1>You&#x27;re in.</h1><p><a class="btn btn-d" href="/">Back home</a></p></div>', "about", noindex=True)

    guides(site, venues, today)
    if not LC.is_ko():
        site.add("/404.html", "Page not found", "This page doesn’t exist.",
                 '<div class="page"><h1>Lost? Let’s get you back.</h1><p>This page doesn’t exist. Start again from <a href="/">Home</a> or the <a href="/finder/">Drop-in &amp; Sauna Finder</a>.</p>'
                 '<p>한국어 페이지는 <a href="/ko/">한셋 홈</a>에서 볼 수 있어요.</p></div>')


def content_ver(content):
    return md5(content).hexdigest()[:8]

def asset_ver(rel):
    return content_ver((ROOT / "static" / rel).read_bytes())

ILLUSTRATIONS = [
    ("box", "crossfit-box-plan", "Inside a CrossFit box", "Hand-drawn plan of a typical CrossFit box: whiteboard, WOD floor with kettlebells and boxes, rig, open gym with barbell racks, lockers, rowers and bikes, front desk and entrance."),
    ("dropin", "dropin-steps", "How a drop-in works", "Hand-drawn drop-in steps: 1 check class times and price online, 2 book or message the box, 3 say drop-in at the desk, 4 train, 5 put gear back and pay."),
    ("sauna", "sauna-guide", "How to sauna", "Hand-drawn sauna plan and order: lockers, shower, dry or wet sauna, optional cold plunge, rest and water. Skip it if pregnant, unwell, after drinking or with heart issues."),
]

def ics(events, today, *, stamp=None):
    stamp = stamp or dt.datetime.now(dt.timezone.utc)
    def esc(s): return s.replace("\r\n", "\n").replace("\r", "\n").replace("\\", "\\\\").replace(",", "\\,").replace(";", "\\;").replace("\n", "\\n")
    def fold(line):
        parts, part, size = [], "", 0
        for char in line:
            width = len(char.encode("utf-8"))
            if size + width > 75:
                parts.append(part)
                part, size = " ", 1
            part += char
            size += width
        return "\r\n".join(parts + [part])
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//HANSET//events//EN", "CALSCALE:GREGORIAN", "X-WR-CALNAME:HANSET Events"]
    def citation(label, date):
        status = f' · {OUTDATED}' if is_outdated(date, today) else ""
        return f"Checked {dot(date)} · {label}{status}"

    for e in events:
        if e["end"] < today: continue
        evidence = [citation(e["source_label"], e["last_verified"])]
        evidence.extend("Schedule source: " + citation(url, date) for url, date in e.get("schedule_sources", ()))
        lines += ["BEGIN:VEVENT", f"UID:{e['slug']}@hanset", f"DTSTAMP:{stamp:%Y%m%dT%H%M%SZ}",
                  f"DTSTART;VALUE=DATE:{e['start']:%Y%m%d}", f"DTEND;VALUE=DATE:{(e['end'] + dt.timedelta(days=1)):%Y%m%d}",
                  f"SUMMARY:{esc(e['title'])}", f"LOCATION:{esc(e['venue'] + ', ' + e['city'])}", f"URL:{e['url']}",
                  "DESCRIPTION:" + esc("Dates from the official page. Check fees and registration on the official page. "
                                        + "\n".join(evidence)), "END:VEVENT"]
    lines.append("END:VCALENDAR")
    return "\r\n".join(fold(line) for line in lines) + "\r\n"

def pretendard_filename(weight):
    return f"Pretendard-{PRETENDARD_WEIGHTS[weight]}.subset.woff2"

def font_subsetting_available():
    try:
        from fontTools.ttLib import woff2
    except ModuleNotFoundError as exc:
        if exc.name != "fontTools":
            raise
        missing = "FontTools"
    else:
        if woff2.haveBrotli:
            return True
        missing = "a Brotli backend for FontTools"
    print(f"WARN: {missing} is unavailable; skipping font subsetting (using system fonts for body text).")
    return False

def subset_fonts(dist, *, deterministic=False):
    from fontTools import subset
    from fontTools.ttLib import TTFont

    corpus = []
    for p in list(dist.rglob("*.html")) + list((dist / "assets/js").glob("*.js")):
        try:
            corpus.append(p.read_text(encoding="utf-8"))
        except (OSError, UnicodeError):
            # The mandatory post-generation leak check reports unreadable text
            # safely. Font collection must not print raw decoding exceptions.
            continue
    text = "".join(corpus)
    chars = "".join(sorted(set(text + "".join(chr(c) for c in range(0x20, 0x7F)) + "₩–—·→›×℃™…“”‘’")))
    out = dist / "assets/fonts"; out.mkdir(parents=True, exist_ok=True)
    for weight, style in PRETENDARD_WEIGHTS.items():
        opts = subset.Options(); opts.flavor = "woff2"; opts.layout_features = ["*"]; opts.name_IDs = ["*"]; opts.notdef_outline = True
        with TTFont(ROOT / f"static/fonts/Pretendard-{style}.otf", recalcTimestamp=not deterministic) as font:
            subsetter = subset.Subsetter(opts)
            subsetter.populate(text=chars)
            subsetter.subset(font)
            font.flavor = "woff2"
            font.save(out / pretendard_filename(weight))
    shutil.copy(ROOT / "static/fonts/Pretendard-OFL-LICENSE.txt", out / "Pretendard-OFL-LICENSE.txt")

# Leak rules are deliberately a vocabulary, not a semantic claim detector. Keep
# diagnostics separate from inspected values: only (relative path, rule) escapes.
LEAK_SUFFIXES = {'.html', '.svg', '.css', '.js', '.json', '.xml', '.ics', '.txt', '.csv', '.md'}
FONT_LICENSES = {'assets/fonts/Pretendard-OFL-LICENSE.txt', 'assets/fonts/Gaegu/OFL.txt',
                 'assets/fonts/Excalifont/OFL.txt', 'assets/fonts/Anton/OFL.txt',
                 'assets/fonts/Archivo/OFL.txt', 'assets/fonts/CaveatBrush/OFL.txt'}
LEAK_EMAIL = re.compile(r"[\w.!#$%&'*+/=?^`{|}~\-]+@[\w\-]+(?:\.[\w\-]+)+", re.I)
# Korean mobile, regional, internet and service numbers; overseas numbers need
# an explicit +country/00country prefix. No generic long-number heuristic.
_PHONE_SEP = r'[\s.()\-–]*'
LEAK_PHONE = re.compile(
    r'(?<![\w₩$])(?<!\d[.,])(?:'
    r'(?:0(?:1[016789]|2|31|32|33|41|42|43|44|51|52|53|54|55|61|62|63|64|70|80))' + _PHONE_SEP + r'\d{3,4}' + _PHONE_SEP + r'\d{4}'
    r'|1[568]\d{2}' + _PHONE_SEP + r'\d{4}'
    r'|(?:\+|00)\d{1,3}' + _PHONE_SEP + r'(?:\(0\)' + _PHONE_SEP + r')?\d(?:[\s.()\-–]*\d){6,11}'
    r')(?!\w|[.,]\d|\s*(?:원|KRW|USD)\b)', re.I)
LEAK_ADVERTISING = re.compile(
    r'광[\W_]*고|협[\W_]*찬|제[\W_]*휴|후[\W_]*원|스[\W_]*폰[\W_]*서|'
    r'파[\W_]*트[\W_]*너[\W_]*십|미[\W_]*디[\W_]*어[\W_]*킷|노[\W_]*출[\W_]*료|'
    r'sponsor|advertis|partnership|media[\W_]*kit|collaborat', re.I)
LEAK_HEALTH = re.compile(
    r'디[\W_]*톡[\W_]*스|해[\W_]*독|면역(?:력)?[\W_]*(?:증가|증진|강화|향상)|'
    r'살[\W_]*빠(?:진다|짐|지)|체중[\W_]*(?:감량|감소)|지방[\W_]*연소|치유|완치|힐링|'
    r'\bdetox\w*|\bheal(?:s|ing|ed)?\b|\bcur(?:e[sd]?|ing)\b|fat[\W_]*burn\w*|'
    r'weight[\W_]*loss|los(?:e|ing)[\W_]*weight|'
    r'(?:boost\w*|enhanc\w*|improv\w*|increas\w*|strengthen\w*)[\W_]*(?:the[\W_]+)?immun\w*|'
    r'immun\w*[\W_]*(?:boost\w*|enhanc\w*|improv\w*|increas\w*)', re.I)
LEAK_DECLINED = re.compile(r'runport|런포트|버핏|butfit[\W_]*clubhouse', re.I)
LEAK_PRIVATE = re.compile(
    r'\b\d{6}[- ]?[1-8]\d{6}\b|주민등록번호|여권번호|운전면허번호|'
    r'(?:자택|개인)[\W_]*(?:주소|연락처)|생년월일\s*[:=]|'
    r'\b(?:home address|personal contact|passport number|social security number|date of birth)\s*[:=]|'
    r'\b(?:full name|legal name|athlete|competitor|owner|representative)\s*[:=]|'
    r'(?:성명|운영자|담당자)\s*[:=]|\b(?:birthDate|homeAddress|nationalId)\b|\bPerson\s*["\']?\s*[,}]', re.I)
LEAK_TRACKER = re.compile(r'google-analytics|googletagmanager|facebook\.net|doubleclick|hotjar|clarity\.ms|kakao\.com/js', re.I)
# The legacy numeric owner reference belongs in prose, never SVG coordinates or
# numeric code tokens. All other historical terms are retained on raw/decoded text.
LEAK_LEGACY = re.compile('|'.join(
    '(?i:' + p.replace('(?i)', '') + ')' if '(?i)' in p else '(?:' + p + ')'
    for p in FORBIDDEN if p != r'\b442\b'))


def _js_unescape(value):
    def replace(m):
        part = m.group(1)
        if part.startswith(('u{', 'u', 'x')):
            try:
                return chr(int(part[2:-1] if part.startswith('u{') else part[1:], 16))
            except (ValueError, OverflowError):
                return ''
        return {'n': '\n', 'r': '\r', 't': '\t', 'b': '\b', 'f': '\f', 'v': '\v', '0': '\0',
                '\n': '', '\r\n': ''}.get(part, part)
    return re.sub(r'\\(u\{[0-9a-fA-F]+\}|u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|\r\n|[\s\S])', replace, value)


def _css_unescape(value):
    def replace(m):
        if m.group(1):
            n = int(m.group(1), 16)
            return chr(n) if 0 < n <= 0x10ffff else '\ufffd'
        return '' if m.group(2) in ('\n', '\r', '\f') else m.group(2)
    return re.sub(r'\\(?:([0-9a-fA-F]{1,6})\s?|([\s\S]))', replace, value)


# This lexer preserves strings/comments as tokens; operation names inside them
# cannot turn source-link strings into loads. It does not run any JavaScript.
_JS_TOKEN = re.compile(
    r'(?P<comment>//[^\r\n]*|/\*[\s\S]*?\*/)|'
    r'''(?P<string>"(?:\\[\s\S]|[^"\\])*"|'(?:\\[\s\S]|[^'\\])*'|`(?:\\[\s\S]|[^`\\])*`)|'''
    r'(?P<number>\b(?:0[xX][0-9a-fA-F]+|\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\b)|'
    r'(?P<id>(?:[$\w]|\\u[0-9a-fA-F]{4}|\\u\{[0-9a-fA-F]+\})+)|'
    r'(?P<punct>===|!==|=>|==|!=|\+=|\?\.|[^\s])')


def _js_tokens(text):
    tokens, prose = [], []
    pos = 0
    while (m := _JS_TOKEN.search(text, pos)) is not None:
        pos = m.end()
        kind, value = m.lastgroup, m.group()
        if kind == 'punct' and value == '/' and (not tokens or tokens[-1][1] in {'=', '(', '[', ',', ':', '!', '?', 'return', '=>'}):
            # Skip regexp literals, including escaped slashes and character
            # classes, so names such as fetch in a regexp are inert.
            end, bracket = pos, False
            while end < len(text) and text[end] not in '\r\n':
                c = text[end]
                if c == '\\': end += 2; continue
                if c == '[': bracket = True
                if c == ']': bracket = False
                if c == '/' and not bracket:
                    end += 1
                    while end < len(text) and text[end].isalpha(): end += 1
                    tokens.append(('regex', text[m.start():end])); pos = end; break
                end += 1
            if pos == end: continue
        if kind == 'comment':
            prose.append(value)
        elif kind == 'string':
            decoded = _js_unescape(value[1:-1])
            prose.extend((value[1:-1], decoded))
            interpolation = value[0] == '`' and re.search(r'(?<!\\)(?:\\\\)*\$\{', value[1:-1])
            tokens.append(('dynamic' if interpolation else 'string', decoded))
        else:
            tokens.append((kind, _js_unescape(value) if kind == 'id' else value))
    return tokens, prose


def _js_arguments(tokens, start):
    """Split a call/parenthesized expression without losing nested expressions."""
    args, current, stack = [], [], []
    for i in range(start + 1, len(tokens)):
        v = tokens[i][1]
        if tokens[i][0] == 'punct':
            if v == ')' and not stack:
                return args + [current], i
            if v == ',' and not stack:
                args.append(current); current = []; continue
            if v in ('(', '[', '{'): stack.append(v)
            if v in (')', ']', '}') and stack: stack.pop()
        current.append(tokens[i])
    return args + [current], len(tokens)


def _js_constant(tokens, constants):
    """Only strings, static templates, immutable constants, parentheses and +."""
    i = 0
    def expression():
        nonlocal i
        result = atom()
        while i < len(tokens) and tokens[i] == ('punct', '+'):
            i += 1
            other = atom()
            result = result + other if result is not None and other is not None else None
        return result
    def atom():
        nonlocal i
        if i >= len(tokens): return None
        kind, value = tokens[i]; i += 1
        if kind == 'string': return value
        if kind == 'id': return constants.get(value)
        if (kind, value) == ('punct', '('):
            result = expression()
            if i < len(tokens) and tokens[i] == ('punct', ')'):
                i += 1
                return result
        return None
    result = expression()
    return result if i == len(tokens) else None


class _LeakScanner:
    def __init__(self, path):
        self.path = path
        self.rules = set()
        self.seen = set()

    def words(self, text, prose=True, *, scan_declined=True):
        if len(text) < 4096:
            if (text, prose, scan_declined) in self.seen: return
            self.seen.add((text, prose, scan_declined))
        decoded = html.unescape(text) if '&' in text else text
        values = {text, decoded}
        if '%' in decoded: values.add(unquote(decoded))
        for value in values:
            if self.path not in FONT_LICENSES and LEAK_ADVERTISING.search(value): self.rules.add('wording.advertising')
            if LEAK_HEALTH.search(value): self.rules.add('wording.health')
            if scan_declined and LEAK_DECLINED.search(value): self.rules.add('wording.forbidden')
            if LEAK_PRIVATE.search(value): self.rules.add('privacy.personal')
            if self.path in FONT_LICENSES:
                forbidden = any(not LEAK_ADVERTISING.search(match.group()) for match in LEAK_LEGACY.finditer(value))
            else:
                forbidden = LEAK_LEGACY.search(value)
            if forbidden: self.rules.add('wording.forbidden')
            if LEAK_TRACKER.search(value): self.rules.add('resource.tracker')
            if '@' in value and any(m.group().casefold() != 'hanset@soulbound.co.kr' for m in LEAK_EMAIL.finditer(value)):
                self.rules.add('contact.email')
            if re.search(r'\b(?:tel|sms)\s*:', value, re.I): self.rules.add('contact.phone')
            if prose:
                if LEAK_PHONE.search(value): self.rules.add('contact.phone')
                if re.search(r'\b442\b', value): self.rules.add('wording.forbidden')

    def url(self, value):
        if value is None:
            self.rules.add('resource.unresolved'); return
        # WHATWG URLs accept backslashes and ignore ASCII tabs/newlines. Origin
        # comparison uses parsed components, never string-prefix matching.
        value = re.sub(r'[\x00-\x20\x7f]', '', html.unescape(value)).replace('\\', '/')
        if not value or value.startswith('#') or value.lower().startswith('data:'): return
        # Browsers treat additional leading slashes as an authority, whereas
        # urllib treats three slashes as a local path. Normalize that difference.
        value = re.sub(r'^([a-zA-Z][a-zA-Z0-9+.-]*:)?/{2,}', lambda m: (m.group(1) or '') + '//', value)
        try:
            u = urlparse(urljoin(SITE_URL + '/' + self.path, value))
            port = u.port if u.port is not None else {'https': 443, 'http': 80}.get(u.scheme.lower())
            origin = (u.scheme.lower(), unquote(u.hostname or '').lower(), port)
            site = urlparse(SITE_URL)
            expected = (site.scheme, site.hostname, site.port if site.port is not None else 443)
            if u.username is not None or u.password is not None or origin != expected:
                self.rules.add('resource.external')
        except (ValueError, UnicodeError):
            self.rules.add('resource.unresolved')

    def srcset(self, value):
        # A data URI may itself contain commas. Whitespace separates its optional
        # descriptor; other candidates begin after the candidate-separator comma.
        for m in re.finditer(r'(?:^|,\s*)\s*(data:[^\s]+|[^\s,]+)', value):
            self.url(m.group(1))

    def css(self, text):
        self.words(text, prose=False)
        decoded = _css_unescape(text)
        self.words(decoded, prose=False)
        for m in re.finditer(r'/\*[\s\S]*?\*/|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', decoded):
            self.words(m.group())
        # Comments can split @import and url tokens. Strip them only for the
        # load scanner; their contents were still checked above.
        code = re.sub(r'/\*[\s\S]*?\*/', '', decoded)
        for m in re.finditer(r'''url\(\s*(?:"([^"]*)"|'([^']*)'|([^)]*))\s*\)|@import\s+(?:"([^"]*)"|'([^']*)')|"[^"]*"|'[^']*' ''', code, re.I | re.X):
            destination = next((v for v in m.groups() if v is not None), None)
            if destination is not None: self.url(destination.strip())

    def javascript(self, text):
        self.words(text, prose=False)
        tokens, prose = _js_tokens(text)
        for value in prose: self.words(value)
        for i, token in enumerate(tokens):
            if token[0] != 'string': continue
            end = i+1
            while end+1 < len(tokens) and tokens[end] == ('punct', '+') and tokens[end+1][0] == 'string':
                end += 2
            if end > i+1:
                self.words(''.join(v for k, v in tokens[i:end] if k == 'string'))
        # Normalize static bracket members after decoding, so escaped property
        # names receive exactly the same checks as dotted property names.
        i = 0
        while i < len(tokens):
            if tokens[i] == ('punct', '['):
                end = i+1
                while end < len(tokens) and tokens[end] != ('punct', ']'): end += 1
                member = _js_constant(tokens[i+1:end], {})
                if member and re.fullmatch(r'[A-Za-z_$][\w$]*', member):
                    tokens[i:end+1] = [('punct', '.'), ('id', member)]
            i += 1
        constants = {}
        parameters = set()
        for i, token in enumerate(tokens):
            if token == ('id', 'function'):
                start = i+1
                while start < len(tokens) and tokens[start] != ('punct', '('): start += 1
                if start < len(tokens):
                    args, _ = _js_arguments(tokens, start)
                    parameters.update(v for arg in args for k, v in arg if k == 'id')
            elif token == ('punct', '=>') and i:
                if tokens[i-1][0] == 'id': parameters.add(tokens[i-1][1])
                elif tokens[i-1] == ('punct', ')'):
                    depth, start = 1, i-2
                    while start >= 0 and depth:
                        if tokens[start] == ('punct', ')'): depth += 1
                        if tokens[start] == ('punct', '('): depth -= 1
                        start -= 1
                    parameters.update(v for k, v in tokens[start+2:i-1] if k == 'id')
        for i, t in enumerate(tokens[:-3]):
            if t == ('id', 'const') and tokens[i+1][0] == 'id' and tokens[i+2] == ('punct', '='):
                name = tokens[i+1][1]
                end = i+3
                while end < len(tokens) and tokens[end] not in (('punct', ';'), ('punct', ',')): end += 1
                # Repeated declarations/shadowing are deliberately unresolved.
                declarations = sum(tokens[j][1] in {'const', 'let', 'var'} and tokens[j+1] == ('id', name) for j in range(len(tokens)-1))
                if declarations == 1 and name not in parameters:
                    constants[name] = _js_constant(tokens[i+3:end], constants)
                    if constants[name] is not None: self.words(constants[name])
        def value(arg): return _js_constant(arg, constants)
        def load(arg, kind='url'):
            v = value(arg)
            if kind == 'css' and v is not None: self.css(v)
            elif kind == 'html' and v is not None: self.markup(v)
            elif kind == 'srcset' and v is not None: self.srcset(v)
            else: self.url(v)
        values = [v for _, v in tokens]
        request_calls = {'fetch', 'sendBeacon', 'WebSocket', 'EventSource', 'Worker', 'SharedWorker', 'Request', 'import', 'importScripts'}
        resource_attrs = {'src', 'href', 'srcset', 'poster', 'data', 'action', 'formaction', 'codebase', 'background'}
        for i, (kind, name) in enumerate(tokens):
            if kind != 'id': continue
            # ES module import/export declarations. Dynamic import is a call.
            if name in ('import', 'export') and i+1 < len(tokens) and values[i+1] != '(':
                if tokens[i+1][0] == 'string': self.url(values[i+1])
                else:
                    for j in range(i+1, len(tokens)-1):
                        if values[j] == ';': break
                        if tokens[j] == ('id', 'from'):
                            self.url(values[j+1] if tokens[j+1][0] == 'string' else None); break
            # Property writes, including automatic navigation. Bracket notation
            # with a static property name was normalized above too.
            assignment = i+1
            if (i > 0 and values[i-1] in ('.', '?.')) or name == 'location':
                if assignment < len(tokens) and values[assignment] in ('=', '+=') and name in resource_attrs | {'location', 'cssText', 'innerHTML', 'outerHTML'}:
                    end = assignment+1
                    depth = 0
                    while end < len(tokens):
                        v = values[end]
                        if tokens[end][0] == 'punct':
                            if depth == 0 and v in (';', ',', ')', '}'): break
                            if v in ('(', '[', '{'): depth += 1
                            if v in (')', ']', '}'): depth -= 1
                        end += 1
                    load(tokens[assignment+1:end] if values[assignment] == '=' else [],
                         'css' if name == 'cssText' else 'html' if name in ('innerHTML', 'outerHTML') else 'srcset' if name == 'srcset' else 'url')
            call = i+1
            if call < len(tokens) and tokens[call] == ('punct', '?.'): call += 1
            if call >= len(tokens) or tokens[call] != ('punct', '('): continue
            args, _ = _js_arguments(tokens, call)
            prefix = values[max(0, i-4):i]
            if name in request_calls:
                for arg in (args if name == 'importScripts' else args[:1]): load(arg)
            elif name == 'open':
                navigation = i == 0 or values[i-1] not in ('.', '?.') or 'window' in prefix or 'globalThis' in prefix
                load(args[0] if navigation else args[1] if len(args) > 1 else [])
            elif name == 'register' and 'serviceWorker' in prefix: load(args[0])
            elif name in ('assign', 'replace') and 'location' in prefix: load(args[0])
            elif name in ('setAttribute', 'setAttributeNS'):
                offset = 1 if name == 'setAttributeNS' else 0
                attr = value(args[offset]) if len(args) > offset else None
                if attr and attr.lower() in resource_attrs | {'style'}:
                    load(args[offset+1] if len(args) > offset+1 else [], 'css' if attr == 'style' else 'srcset' if attr == 'srcset' else 'url')
                elif attr is None: self.rules.add('resource.unresolved')
            elif name in ('insertRule', 'replaceSync'): load(args[0], 'css')
            elif name in ('write', 'writeln') and 'document' in prefix:
                for arg in args: load(arg, 'html')
            elif name == 'insertAdjacentHTML': load(args[1] if len(args) > 1 else [], 'html')

    def json(self, text):
        self.words(text, prose=False)
        try:
            obj = json.loads(text)
        except (ValueError, RecursionError):
            self.rules.add('validation.parse'); return
        def walk(value):
            if isinstance(value, str): self.words(value)
            elif isinstance(value, dict):
                for key, item in value.items(): self.words(key); walk(item)
            elif isinstance(value, list):
                for item in value: walk(item)
        walk(obj)

    def markup(self, text):
        self.words(text, prose=False, scan_declined=False)
        entities = dict(re.findall(r'<!ENTITY\s+([\w-]+)\s+["\']([^"\']*)["\']\s*>', text, re.I))
        # Expand only bounded, internal string entities. No XML parser, DTD
        # retrieval or network entity resolution is involved.
        for _ in range(8):
            expanded = re.sub(r'&([\w-]+);', lambda m: entities.get(m.group(1), m.group()), text)
            if expanded == text: break
            if len(expanded) > max(1048576, len(text) * 4):
                self.rules.add('validation.parse'); return
            text = expanded
        else:
            self.rules.add('validation.parse'); return
        parser = _LeakMarkup(self)
        try:
            parser.feed(text); parser.close(); parser.flush()
        except (ValueError, AssertionError, RecursionError):
            self.rules.add('validation.parse')
        # HTMLParser never resolves DTDs/entities. Only inspect declarations and
        # stylesheet processing instructions; namespace/source URLs are inert.
        for m in re.finditer(r'<![^>]*\b(?:SYSTEM|PUBLIC)\s+(?:"[^"]*"\s+)?["\']([^"\']+)["\']', text, re.I):
            self.url(m.group(1))
        for m in re.finditer(r'<\?xml-stylesheet\b[^?]*\?>', text, re.I):
            href = re.search(r'''\bhref\s*=\s*['"]([^'"]+)['"]''', m.group(), re.I)
            self.url(href.group(1) if href else None)
        for m in re.finditer(r'<!ENTITY\s+\S+\s+["\']([^"\']*)["\']\s*>', text, re.I):
            self.words(m.group(1))

    def calendar(self, text):
        text = re.sub(r'\r?\n[ \t]', '', text)
        text = re.sub(r'\\([nN,;\\])', lambda m: '\n' if m.group(1).lower() == 'n' else m.group(1), text)
        self.words(text)
        for line in text.splitlines():
            if re.match(r'ATTACH(?:;|:)', line, re.I):
                head, _, value = line.partition(':')
                if 'VALUE=BINARY' not in head.upper(): self.url(value)


class _LeakMarkup(HTMLParser):
    # SVG geometry and other purely numeric presentation attributes are code,
    # while text/title/desc, metadata, comments and string attributes are prose.
    GEOMETRY = {'d', 'points', 'viewbox', 'transform', 'gradienttransform', 'x', 'y', 'x1', 'x2', 'y1', 'y2',
                'cx', 'cy', 'r', 'rx', 'ry', 'width', 'height', 'offset', 'opacity', 'stroke-width', 'pathlength'}
    def __init__(self, scanner):
        super().__init__(convert_charrefs=True)
        self.scanner = scanner
        self.block = None
        self.chunks = []

    def flush(self):
        if self.block:
            text = ''.join(self.chunks)
            if self.block == 'style': self.scanner.css(text)
            elif self.block == 'json': self.scanner.json(text)
            elif self.block == 'script': self.scanner.javascript(text)
            else: self.scanner.words(text)
            self.block = None; self.chunks = []

    def handle_starttag(self, tag, attrs):
        tag = tag.rsplit(':', 1)[-1]
        s = self.scanner
        anchor = tag == 'a' and s.path.endswith('.html')
        s.words(tag)
        for key, value in attrs:
            s.words(key)
            if value is None: continue
            inspected = value
            if anchor and key == 'href' and runport_citation(value):
                parsed = urlparse(value)
                inspected = parsed._replace(netloc=LEAK_DECLINED.sub('', parsed.netloc)).geturl()
            s.words(inspected, prose=key not in self.GEOMETRY and key not in {'style'} and not key.startswith('on'))
            if key == 'style': s.css(value)
            if key.startswith('on'): s.javascript(value)
            if key in {'src', 'poster', 'background', 'codebase', 'manifest'} or (key == 'data' and tag == 'object'):
                s.url(value)
            if key in {'srcset', 'imagesrcset'}: s.srcset(value)
            if key == 'ping':
                for url in value.split(): s.url(url)
            if key == 'srcdoc': s.markup(value)
        attrs = dict(attrs)
        if tag in {'image', 'use', 'feimage', 'base', 'script'}:
            for key in ('href', 'xlink:href'):
                if key in attrs: s.url(attrs[key])
        if tag == 'link':
            rel = set((attrs.get('rel') or '').lower().split())
            if rel - {'canonical', 'alternate', 'author', 'help', 'license', 'next', 'prev'}:
                if 'href' in attrs: s.url(attrs['href'])
        if tag == 'meta' and (attrs.get('http-equiv') or '').strip().lower() == 'refresh':
            m = re.search(r'url\s*=\s*(.*)', attrs.get('content') or '', re.I)
            if m: s.url(m.group(1).strip(' \t\'"'))
        # SMIL may change resource destinations without scripting.
        if tag in {'animate', 'set'} and (attrs.get('attributename') or '').lower() in {'href', 'xlink:href', 'src'}:
            for key in ('to', 'from', 'values'):
                for value in (attrs.get(key) or '').split(';'):
                    if value: s.url(value)
        if tag in {'script', 'style'}:
            self.flush()
            script_type = (attrs.get('type') or '').lower()
            self.block = 'style' if tag == 'style' else 'json' if script_type in {'application/json', 'application/ld+json', 'importmap'} else 'script'

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        self.scanner.words(tag)
        tag = tag.rsplit(':', 1)[-1]
        if tag in {'script', 'style'}: self.flush()

    def handle_data(self, text):
        if self.block: self.chunks.append(text)
        else: self.scanner.words(text)

    def handle_comment(self, text):
        self.scanner.words(text)

    def handle_pi(self, text):
        self.scanner.words(text)

    def handle_decl(self, text):
        self.scanner.words(text)

    def unknown_decl(self, text):
        self.scanner.words(text)


def leak_check(dist):
    """Inspect emitted text without network access; return safe, stable findings."""
    bad = set()
    for p in sorted(dist.rglob('*')):
        if not p.is_file() or (p.suffix.lower() not in LEAK_SUFFIXES
                               and p.name not in {'_headers', '_redirects'}):
            continue
        rel = p.relative_to(dist).as_posix()
        scanner = _LeakScanner(rel)
        try:
            text = p.read_text(encoding='utf-8')
        except (OSError, UnicodeError):
            bad.add((rel, 'validation.read')); continue
        suffix = p.suffix.lower()
        if suffix in {'.html', '.svg', '.xml'}: scanner.markup(text)
        elif suffix == '.css': scanner.css(text)
        elif suffix == '.js': scanner.javascript(text)
        elif suffix == '.json': scanner.json(text)
        elif suffix == '.ics': scanner.calendar(text)
        else: scanner.words(text)
        bad.update((rel, rule) for rule in scanner.rules)
    return sorted(bad)

ARCHIVE_DATE = "2026.10.18"
# (file, venue slug, title, short title, alt text, source label, source URL)
ARCHIVE = [
    ("archive-sisu-house", "sisu-house", "Sisu House, floor by floor", "Sisu House", "Hand drawing stacking the floors of Sisu House (1F Welcoming Zone, 1.5F Touch Zone, 2-3F Private Zone) and its ritual sequence.", "sisu.house", "https://sisu.house/about"),
    ("archive-spa-haesurang", "spa-haesurang-busan", "Spa Haesurang, floor by floor", "Spa Haesurang", "Hand drawing stacking the floors of Spa Haesurang (2F lobby, 3–4F powder rooms, 4–5F locker rooms, 5F jjimjil room, 7F open-air bath). No official info for 6F.", "spahaesurang.co.kr", "https://spahaesurang.co.kr/amenities"),
    ("archive-heosimcheong", "heosimcheong-busan", "Hurshimchung, floor by floor", "Hurshimchung (Hotel Nongshim)", "Hand drawing stacking the floors of Hotel Nongshim Hurshimchung (B1·B2 parking, 1F restaurant, 2F banquet, 3F jjimjil room, 4F lockers and front desk, 5F hot-spring baths).", "hotelnongshim.com", "https://www.hotelnongshim.com/kr/?pCode=Hurshimchung"),
    ("archive-termeden", "termeden-icheon", "Termeden, zone by zone", "Termeden", "Hand drawing of Termeden’s zones (indoor pool & spa, hot-spring bathhouse, jjimjil spa, outdoor pool & spa) on one sheet.", "termeden.com", "https://termeden.com/poolspa_explain.html"),
    ("archive-orakai-cheonggyesan", "orakai-cheonggyesan", "Orakai Cheonggyesan, floor by floor", "Orakai Cheonggyesan", "Hand drawing stacking the B1 sauna (dry and wet saunas, several pools) and the B2 EV charging area of Orakai Cheonggyesan Hotel. The sauna’s interior layout is not drawn.", "cgs.orakaihotels.com", "https://cgs.orakaihotels.com/kr/about/facilities_sauna.asp"),
    ("archive-crossfit-super-sapiens", "crossfit-super-sapiens", "CrossFit Super Sapiens, floor by floor", "CrossFit Super Sapiens", "Hand drawing stacking the floors of CrossFit Super Sapiens (1F main training floor, 2F showers, lockers and accessory area, 3F tanning and staff space).", "crossfitsupersapiens.com", "https://crossfitsupersapiens.com/our-facility"),
]
ARCHIVE_BY_VENUE = {a[1]: a for a in ARCHIVE}
# 조감도 손그림 (위에서 내려다본 평면). illustrations/make_aerial.py
AERIAL = [
    ('aerial-termeden', 'termeden-icheon', "Hand-drawn bird's-eye plan of Termeden in Icheon: outdoor infinity pool, forest bath, mountain pool and terme tubs; indoor pool and spa, hot-spring bathhouse with cold bath and saunas, and the jjimjil spa."),
    ('aerial-spa-haesurang', 'spa-haesurang-busan', "Hand-drawn bird's-eye plan of Spa Haesurang's sauna floor in Busan: dry and wet saunas, warm, hot and cold pools, event bath, rows of showers (about 80), powder room and 7F open-air bath."),
    ('aerial-heosimcheong', 'heosimcheong-busan', "Hand-drawn bird's-eye plan of the 5th-floor hot-spring baths at Hurshimchung, Busan: longevity, event, celadon, cave, cold, half-body, salt and open-air baths, mini pool, steam and dry saunas, showers and scrub corner, with jjimjil on 3F."),
    ('aerial-orakai-cheonggyesan', 'orakai-cheonggyesan', "Hand-drawn bird's-eye plan of the basement sauna at Orakai Cheonggyesan Hotel, Seoul: dry and wet saunas, several pools and showers."),
    ('aerial-sisu-house', 'sisu-house', "Hand-drawn bird's-eye plan of Sisu House in Seoul: a one-person private room with Finnish sauna, warm bath, about 10°C cold shower, ice fountain and changing room, plus the touch-care room and check-in."),
    ('aerial-crossfit-super-sapiens', 'crossfit-super-sapiens', "Hand-drawn bird's-eye plan of CrossFit Super Sapiens in Seoul: 1st-floor training floor with rig and barbells, 2nd-floor accessory area, showers and lockers, 3rd-floor tanning and staff room."),
]
AERIAL_BY_VENUE = {a[1]: a for a in AERIAL}


# 2026-10-29 owner order (준태님): the OLD floor-stacking venue sketches (archive-*) are NOT aerial views.
# Never call them 조감도 / aerial / bird's-eye / from above / isometric.
# 2026-10-30: the NEW true top-down drawings (/assets/img/aerial/, illustrations/*aerial*) ARE 조감도 and may use those words,
# but only inside <!--aerial-->..<!--/aerial--> blocks in HTML and in their own asset/source files.
VIEW_WORD_BAN = r"(?i)조감|aerial|bird[’'`]?s?[- ]?eye|from above|isometric|아이소메트릭|내려다[본보]"
AERIAL_BLOCK = re.compile(r"(?s)<!--aerial-->.*?<!--/aerial-->")
def _aerial_allowed(p):
    s = str(p).replace("\\", "/")
    return "/assets/img/aerial/" in s or "/img/aerial/" in s or Path(s).name.startswith(("aerial-", "make_aerial")) or Path(s).name == "make_guide.py"  # source import only; guide SVG output is still scanned
def view_word_scan(path, text):
    """Return the banned word found, or None. Aerial assets pass; aerial HTML blocks are stripped first."""
    if _aerial_allowed(path): return None
    m = re.search(VIEW_WORD_BAN, AERIAL_BLOCK.sub("", text))
    return m.group(0) if m else None
def view_word_check(dist):
    bad = []
    ill = Path(__file__).resolve().parent.parent / "illustrations"
    srcs = [p for p in dist.rglob("*") if p.is_file() and p.suffix in (".html", ".xml", ".txt", ".json", ".svg", ".js", ".ics")]
    srcs += list(ill.glob("*.py")) + list(ill.glob("svg/*.svg"))
    for p in srcs:
        w = view_word_scan(p, p.read_text(errors="ignore"))
        if w: bad.append((str(p), w))
    return bad

# 2026-10-30 owner order (준태님): no "conceptual / not to scale / may differ / source" captions on drawings.
DISCLAIMER_BAN = re.compile(r"(?i)conceptual|not to scale|may differ|not the real layout|hand-drawn from the official|based on official|개념도|제 비율|실제와 다를|출처")
def disclaimer_check(dist):
    bad = []
    ill = Path(__file__).resolve().parent.parent / "illustrations"
    srcs = list(ill.glob("svg/*.svg")) + [p for p in dist.rglob("*.svg")]
    for p in srcs:
        m = DISCLAIMER_BAN.search(p.read_text(errors="ignore"))
        if m: bad.append((str(p), m.group(0)))
    for p in dist.rglob("*.html"):
        t = p.read_text(errors="ignore")
        for fig in re.finditer(r"<(figure|article|a|section)\b[^>]*>(?:(?!</\1>).)*?(?:img/(?:aerial|archive|guide)/)(?:(?!</\1>).)*?</\1>", t, re.S):
            m = DISCLAIMER_BAN.search(fig.group(0))
            if m: bad.append((str(p), m.group(0))); break
    return bad

# 2026-10-30 owner order: every drawing is English. Any Hangul in a drawing SVG fails the build.
HANGUL = re.compile(r"[\u1100-\u11FF\u3130-\u318F\uAC00-\uD7A3]")
def drawing_hangul_scan(text):
    return sorted(set(HANGUL.findall(text)))
def drawing_hangul_check(dist):
    bad = []
    ill = Path(__file__).resolve().parent.parent / "illustrations"
    # Scope: venue drawings (aerial-*, archive-*) and the guide drawings (img/guide).
    guide = ("sauna-guide", "crossfit-box-plan", "dropin-steps")
    srcs = list(ill.glob("svg/aerial-*.svg")) + list(ill.glob("svg/archive-*.svg")) + [ill / f"svg/{g}.svg" for g in guide if (ill / f"svg/{g}.svg").exists()]
    srcs += list((Path(__file__).resolve().parent / "static/img/guide").glob("*.svg"))
    srcs += [p for d in ("assets/img/aerial", "assets/img/archive", "assets/img/guide") for p in (dist / d).glob("*.svg")]
    for p in srcs:
        h = drawing_hangul_scan(p.read_text(errors="ignore"))
        if h: bad.append((str(p), "".join(h[:10])))
    return bad

# 2026-10-29 owner order (준태님): people hate reading. Key pages must not carry long paragraphs.
LONG_P_LIMIT = 140
LONG_P_KEY = ("index.html", "finder/index.html", "archive/index.html", "events/index.html", "guides/index.html",
              "ko/index.html", "ko/finder/index.html", "ko/archive/index.html", "ko/events/index.html", "ko/guides/index.html")
def long_text_check(dist):
    bad = []
    for p in dist.rglob("index.html"):
        rel = str(p.relative_to(dist))
        if not (rel in LONG_P_KEY or rel.startswith("finder/") or rel.startswith("ko/finder/")): continue
        t = re.sub(r"(?s)<details.*?</details>|<footer.*?</footer>", "", p.read_text(encoding="utf-8"))
        for para in re.findall(r"(?s)<p(?:\s[^>]*)?>(.*?)</p>", t):
            txt = html.unescape(re.sub(r"<[^>]+>", "", para)).strip()
            if len(txt) > LONG_P_LIMIT: bad.append((rel, len(txt), txt[:60]))
    return bad

def main(*, release_date=None):
    # Intercept the old option and its argparse abbreviations before any value can be echoed.
    if any(arg.split("=", 1)[0] in ("--ads", "--ad", "--a") for arg in sys.argv[1:]):
        sys.exit("ERROR: --ads has been removed. Advertising is disabled.")
    ap = argparse.ArgumentParser()
    ap.add_argument("--release", action="store_true")
    ap.add_argument("--today")
    ap.add_argument("--out", default=str(DIST))
    ap.add_argument("--verified-examples", action="store_true", help="preview only: render fake data from data/verified/examples")
    a = ap.parse_args()
    managed = a.release and release_date is not None
    if managed:
        today = dt.date.fromisoformat(release_date)
        if release_date != today.isoformat() or (a.today and a.today != release_date):
            sys.exit("ERROR: invalid managed release date")
    else:
        today = ymd(a.today) if a.today else dt.datetime.now(ZoneInfo("Asia/Seoul")).date()
    dist = Path(a.out)
    venues, events, skipped, ev_skipped = load(today)
    for entry in sorted(effective_change_schedule(venues, today),
                        key=lambda e: (e["change_date"] or "", e["slug"], e["key"], e["reason"])):
        if entry["kind"] == "schedule":
            print(f'EFFECTIVE-SCHEDULE {entry["change_date"]} {entry["slug"]} {entry["reason"]} "{entry["key"]}"')
        else:
            print(f'EFFECTIVE-REVIEW {entry["slug"]} {entry["reason"]} "{entry["key"]}"')
    if a.verified_examples and a.release: sys.exit("ERROR: --verified-examples is preview-only; never with --release")
    if a.verified_examples:
        vevents = VF.load_events(VERIFIED / "examples/events.example.json", today, allow_example=True)
        creators = VF.load_creators(VERIFIED / "examples/creators.example.json", today, allow_example=True)
    else:
        vevents = VF.load_events(VERIFIED / "events.json", today)
        creators = VF.load_creators(VERIFIED / "creators.json", today)
    inventory = reconcile_events(events, vevents, today)
    for warning in inventory.warnings:
        print(f"WARN: {warning}", file=sys.stderr)
    pretendard = font_subsetting_available()
    LC.set_lang("en")
    site = Site(today, a.release, pretendard=pretendard, lang="en"); site.creators = bool(creators)
    build(site, venues, inventory, today, creators=creators)
    LC.set_lang("ko")
    site.lang = "ko"
    build(site, localize_venues(venues), inventory, today, creators=creators)
    LC.set_lang("en")
    if dist.exists(): shutil.rmtree(dist)
    dist.mkdir(parents=True)
    for path, h in site.pages.items():
        p = dist / path.lstrip("/") if path.endswith(".html") else dist / path.lstrip("/") / "index.html"
        p.parent.mkdir(parents=True, exist_ok=True); p.write_text(h, encoding="utf-8")
    (dist / "assets").mkdir(); shutil.copytree(ROOT / "static/css", dist / "assets/css"); shutil.copytree(ROOT / "static/js", dist / "assets/js"); shutil.copytree(ROOT / "static/img", dist / "assets/img")
    (dist / "assets/css/site.css").write_bytes(site.css)
    for family in ("Excalifont", "Gaegu", "Anton", "Archivo", "CaveatBrush"):
        shutil.copytree(ROOT / "static/fonts" / family, dist / "assets/fonts" / family)
    for v in venues:
        image = venue_image_path(v)
        if image:
            destination = dist / "assets/venue-sketch" / image.name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(image, destination)
    shutil.copy(ROOT / "static/favicon.svg", dist / "favicon.svg")
    for _f in (ROOT / "static/root").glob("*"):  # 루트 정적 파일(구글 서치콘솔 소유확인 등; 지우지 말 것)
        if _f.is_file(): shutil.copy(_f, dist / _f.name)
    stamp = dt.datetime.combine(today, dt.time(), dt.timezone.utc) if managed else None
    (dist / "events.ics").write_text(ics(inventory.calendar, today, stamp=stamp), encoding="utf-8")
    urls = [p for p in site.pages if p != "/404.html" and p not in site.noindex]
    if a.release:
        (dist / "robots.txt").write_text(f"User-agent: *\nAllow: /\nSitemap: {SITE_URL}/sitemap.xml\n")
        entries = []
        for url in urls:
            modified = site.modified[url]
            lastmod = f"<lastmod>{modified}</lastmod>" if modified else ""
            entries.append(f"<url><loc>{E(SITE_URL + url)}</loc>{lastmod}</url>")
        (dist / "sitemap.xml").write_text('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + "".join(entries) + "</urlset>\n")
    else:
        (dist / "robots.txt").write_text("User-agent: *\nDisallow: /\n")
    (dist / "_headers").write_text("/*\n  X-Content-Type-Options: nosniff\n  Referrer-Policy: strict-origin-when-cross-origin\n  X-Frame-Options: DENY\n  Permissions-Policy: camera=(), microphone=(), geolocation=()\n"
        "  Content-Security-Policy: default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; font-src 'self'; connect-src 'none'; base-uri 'none'; form-action 'self' https://accounts.google.com; frame-ancestors 'none'\n"
        "/assets/*\n  Cache-Control: public, max-age=86400\n/*.html\n  Cache-Control: public, max-age=0, must-revalidate\n")
    redirects = unpublished_redirects()
    if redirects:
        (dist / "_redirects").write_text("\n".join(redirects) + "\n", encoding="utf-8")
    if pretendard:
        subset_fonts(dist, deterministic=managed)
    bad = leak_check(dist)
    if bad:
        for path, rule in bad: print(f"LEAK-CHECK FAIL: {path} [{rule}]")
        sys.exit(2)
    lt = long_text_check(dist)
    for b in lt: print("LONG-TEXT WARN:", b)
    if lt: sys.exit(5)
    print(f"long-text check OK (no paragraph over {LONG_P_LIMIT} chars on key pages)")
    dh = drawing_hangul_check(dist)
    for b in dh: print("DRAWING-HANGUL CHECK FAIL:", b)
    if dh: sys.exit(6)
    print("drawing Hangul check OK (all drawing SVGs are English)")
    dc = disclaimer_check(dist)
    for b in dc: print("DRAWING-DISCLAIMER CHECK FAIL:", b)
    if dc: sys.exit(8)
    print("drawing disclaimer check OK (no conceptual / not-to-scale / source captions)")
    vw = view_word_check(dist)
    for b in vw: print("VIEW-WORD CHECK FAIL:", b)
    if vw: sys.exit(3)
    print("view-word check OK (old sketches: no 조감도 / aerial / bird's-eye / from above / isometric; aerial drawings allowlisted)")
    total = sum(p.stat().st_size for p in dist.rglob("*") if p.is_file())
    print(f"built {len(site.pages)} pages, {len(venues)} venues ({sum(v['kind_key']=='box' for v in venues)} boxes, {sum(v['kind_key']=='sauna' for v in venues)} saunas), {len(events)} events, {len(vevents)} verified-feed events, {len(creators)} creators -> {dist}  ({total/1024:.0f} KB total)")
    print(f"not published (no verified/partial content): {len(skipped)} venue rows, {len(ev_skipped)} event rows")
    for k, n, c in skipped[:0]: print("  ", k, n, c)
    print("leak check OK (contacts, wording, resources, legacy terms and trackers)")

if __name__ == "__main__":
    main(release_date=os.environ.get("HANSET_RELEASE_DATE"))
