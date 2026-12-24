"""Verified feeds: data/verified/events.json + creators.json -> validated items for the builder.

Written by the HANSET operations bot (official sources only). The builder never crashes on these
files: missing, empty or invalid file = no items = section hidden. Invalid items are dropped with a warning.
Rules: https URLs only, required fields, phone/email-like strings rejected, past events dropped, sorted by date.
"""
import datetime as dt, ipaddress, json, re
from pathlib import Path
from urllib.parse import urlparse

EVENT_CATS = ("hyrox", "crossfit", "run", "sauna", "yoga", "other")
PLATFORMS = ("instagram", "youtube", "other")
SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
PHONE = re.compile(r"(?:\+?\d[\d\s().-]{7,}\d)")


def _date(v):
    if not isinstance(v, str) or not DATE.fullmatch(v): return None
    try: return dt.date.fromisoformat(v)
    except ValueError: return None


def _verified_date(value, today):
    checked = _date(value)
    return checked if checked and checked <= today else None


DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
LOCAL_SUFFIXES = ("localhost", "local", "internal", "lan", "home", "corp", "localdomain",
                  "invalid", "test", "example", "onion", "arpa")


def _public_host(host, bracketed):
    """Check literal addresses and DNS syntax offline, without resolving names."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if bracketed:
            return False
        name = host.encode("idna").decode("ascii").lower()
        labels = name.split(".")
        if len(name) > 253 or len(labels) < 2 or labels[-1] in LOCAL_SUFFIXES:
            return False
        # Browsers can interpret numeric endings as legacy IPv4 (including octal and hex).
        if re.fullmatch(r"[0-9]+|0x[0-9a-f]*", labels[-1]):
            return False
        for label in labels:
            if not DNS_LABEL.fullmatch(label):
                return False
            if label.startswith("xn--"):
                label.encode("ascii").decode("idna")  # reject invalid punycode
        return True
    if bracketed != (address.version == 6):
        return False
    if address.version == 6:
        if address.is_site_local:
            return False
        address = address.ipv4_mapped or address
    return address.is_global and not address.is_multicast and not address.is_reserved


def _https(v):
    if not isinstance(v, str) or not v or not v.isprintable():
        return None
    if re.search(r'[\s\\<>"{}|^`]|%(?![0-9a-fA-F]{2})', v):
        return None
    try:
        u = urlparse(v)
        if u.scheme != "https" or not u.hostname or "@" in u.netloc or "%" in u.netloc:
            return None
        # urlparse can accept extra text around brackets and an empty port.
        if not re.fullmatch(r"(?:\[[0-9a-fA-F:.]+\]|[^\[\]:]+)(?::[0-9]+)?", u.netloc):
            return None
        if u.port == 0 or not _public_host(u.hostname, u.netloc.startswith("[")):
            return None
    except ValueError:  # malformed authority, port or IDNA encoding
        return None
    return None if "@" in v and EMAIL.search(v) else v


def _text(v, maxlen=120, required=True):
    """Plain short text. Rejects phone/email-like content (returns None) so it is never published."""
    if v is None or v == "": return "" if not required else None
    if not isinstance(v, str): return None
    v = " ".join(v.split())
    if not v or len(v) > maxlen or EMAIL.search(v) or PHONE.search(v): return None
    return v


def validate_event(x, today, allow_example=False):
    """Return (item, None) or (None, reason). Past events return (None, 'past')."""
    if not isinstance(x, dict): return None, "not an object"
    if x.get("example") is True and not allow_example: return None, "example"
    out = {}
    for k in ("title", "city", "venue"):
        out[k] = _text(x.get(k))
        if out[k] is None: return None, f"bad {k}"
    pn = _text(x.get("price_note"), 80, required=False)
    if pn is None: return None, "bad price_note"
    out["price_note"] = pn
    if not isinstance(x.get("id"), str) or not SLUG.fullmatch(x["id"]): return None, "bad id"
    out["id"] = x["id"]
    if x.get("category") not in EVENT_CATS: return None, "bad category"
    out["category"] = x["category"]
    for k in ("official_url", "source_url"):
        out[k] = _https(x.get(k))
        if not out[k]: return None, f"bad {k}"
    s = _date(x.get("start"))
    if not s: return None, "bad date"
    e = x.get("end")
    e = s if e in (None, "", "null") else _date(e)
    if not e or e < s: return None, "bad end"
    if e < today: return None, "past"
    v = _verified_date(x.get("verified_on"), today)
    if not v: return None, "bad verified_on"
    out.update(start=s, end=e, verified_on=v)
    return out, None


def validate_creator(x, today, allow_example=False):
    if not isinstance(x, dict): return None, "not an object"
    if x.get("example") is True and not allow_example: return None, "example"
    out = {}
    if not isinstance(x.get("id"), str) or not SLUG.fullmatch(x["id"]): return None, "bad id"
    out["id"] = x["id"]
    out["display_name"] = _text(x.get("display_name"), 60)
    if not out["display_name"]: return None, "bad display_name"
    h = x.get("handle")
    if not isinstance(h, str) or not re.fullmatch(r"@[A-Za-z0-9._]{1,40}", h): return None, "bad handle"
    out["handle"] = h
    if x.get("platform") not in PLATFORMS: return None, "bad platform"
    out["platform"] = x["platform"]
    out["profile_url"] = _https(x.get("profile_url"))
    if not out["profile_url"]: return None, "bad profile_url"
    f = x.get("focus")
    if not isinstance(f, list) or not f or not all(isinstance(t, str) and re.fullmatch(r"[a-z0-9-]{1,24}", t) for t in f): return None, "bad focus"
    out["focus"] = f[:3]
    c = _text(x.get("city"), 40, required=False)
    if c is None: return None, "bad city"
    out["city"] = c
    out["verified_on"] = _verified_date(x.get("verified_on"), today)
    if not out["verified_on"]: return None, "bad verified_on"
    return out, None


def _read(path, key):
    p = Path(path)
    if not p.exists(): return []
    try:
        d = json.loads(p.read_text(encoding="utf-8") or "{}")
    except (ValueError, OSError) as e:
        print(f"WARN: verified {key} unreadable ({e.__class__.__name__}); section hidden")
        return []
    if not isinstance(d, dict) or d.get("version") != 1 or not isinstance(d.get(key), list): return []
    return d[key]


def load_events(path, today, allow_example=False):
    out = []
    for row, x in enumerate(_read(path, "events"), 1):
        it, why = validate_event(x, today, allow_example)
        if it: out.append(it)
        elif why not in ("past", "example"): print(f"WARN: verified event dropped (row {row}, {why})")
    out.sort(key=lambda e: (e["start"], e["title"]))
    return out


def load_creators(path, today, allow_example=False):
    out, seen = [], set()
    for row, x in enumerate(_read(path, "creators"), 1):
        it, why = validate_creator(x, today, allow_example)
        if it and it["id"] not in seen: seen.add(it["id"]); out.append(it)
        elif why and why != "example": print(f"WARN: verified creator dropped (row {row}, {why})")
    out.sort(key=lambda c: c["display_name"].lower())
    return out
