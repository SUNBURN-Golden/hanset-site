"""Validator tests for data/verified feeds. Run: python -m unittest discover -s tests"""
import datetime as dt, json, sys, tempfile, unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "site"))
import verified as VF
import build_site as B

TODAY = dt.date(2026, 10, 21)
# Phone/email fixtures are assembled at runtime so no phone number or address literal sits in the repo (AGENTS.md rule 1).
FAKE_PHONE = "-".join(["0" + "10", "0" * 4, "0" * 4]); FAKE_INTL = " ".join(["+" + "82", "2", "0" * 3, "0" * 4])
FAKE_MAIL = "nobody" + chr(64) + "example.invalid"
EV = dict(id="hyrox-seoul", title="HYROX Seoul", category="hyrox", start="2026-11-13", end="2026-11-15", city="Goyang",
          venue="KINTEX", official_url="https://hyrox.co.kr/", source_url="https://hyrox.co.kr/", verified_on="2026-10-20")
CR = dict(id="runner", display_name="Some Runner", handle="@some.runner", platform="instagram",
          profile_url="https://www.instagram.com/some.runner/", focus=["run"], verified_on="2026-10-20")

def ev(**kw): return {**EV, **kw}
def cr(**kw): return {**CR, **kw}

class EventValidation(unittest.TestCase):
    def test_valid(self):
        it, why = VF.validate_event(ev(), TODAY); self.assertIsNone(why); self.assertEqual(it["end"], dt.date(2026, 11, 15))
    def test_null_end_is_one_day(self):
        it, _ = VF.validate_event(ev(end=None), TODAY); self.assertEqual(it["start"], it["end"])
    def test_https_only(self):
        for u in ("http://hyrox.co.kr/", "javascript:alert(1)", "ftp://x.y/", "", None, "mailto:" + FAKE_MAIL):
            self.assertIsNone(VF.validate_event(ev(official_url=u), TODAY)[0], u)
    def test_required_fields(self):
        for k in ("id", "title", "category", "start", "city", "venue", "official_url", "source_url", "verified_on"):
            x = ev(); x.pop(k); self.assertIsNone(VF.validate_event(x, TODAY)[0], k)
    def test_bad_category_and_dates(self):
        self.assertIsNone(VF.validate_event(ev(category="party"), TODAY)[0])
        self.assertIsNone(VF.validate_event(ev(start="2026-13-01"), TODAY)[0])
        self.assertIsNone(VF.validate_event(ev(end="2026-11-01"), TODAY)[0])  # end before start
    def test_past_dropped_ongoing_kept(self):
        self.assertEqual(VF.validate_event(ev(start="2026-10-01", end="2026-10-20"), TODAY)[1], "past")
        self.assertIsNotNone(VF.validate_event(ev(start="2026-10-20", end="2026-10-21"), TODAY)[0])
    def test_phone_and_email_rejected(self):
        self.assertIsNone(VF.validate_event(ev(venue="Call " + FAKE_PHONE), TODAY)[0])
        self.assertIsNone(VF.validate_event(ev(price_note="ask " + FAKE_MAIL), TODAY)[0])
        self.assertIsNone(VF.validate_event(ev(title="HYROX " + FAKE_INTL), TODAY)[0])
    def test_examples_skipped_by_default(self):
        self.assertEqual(VF.validate_event(ev(example=True), TODAY)[1], "example")

class CreatorValidation(unittest.TestCase):
    def test_valid(self): self.assertIsNotNone(VF.validate_creator(cr(), TODAY)[0])
    def test_rules(self):
        self.assertIsNone(VF.validate_creator(cr(handle="no-at"), TODAY)[0])
        self.assertIsNone(VF.validate_creator(cr(platform="tiktok"), TODAY)[0])
        self.assertIsNone(VF.validate_creator(cr(profile_url="http://x.com/a"), TODAY)[0])
        self.assertIsNone(VF.validate_creator(cr(focus=[]), TODAY)[0])
        self.assertIsNone(VF.validate_creator(cr(city=FAKE_PHONE.replace("-", " ")), TODAY)[0])

class SharedValidation(unittest.TestCase):
    feeds = ((ev, VF.validate_event), (cr, VF.validate_creator))

    def test_evidence_date(self):
        for make, validate in self.feeds:
            for age in (0, 1, 91):
                checked = TODAY - dt.timedelta(days=age)
                item, reason = validate(make(verified_on=str(checked)), TODAY)
                self.assertIsNone(reason)
                self.assertEqual(item["verified_on"], checked)
            missing = make()
            del missing["verified_on"]
            self.assertEqual(validate(missing, TODAY), (None, "bad verified_on"))
            for value in ("2026-10-22", "2026-02-29", "2026-10-21T00:00", "20261021",
                          "2026-10-21\n", None, [], 1):
                self.assertEqual(validate(make(verified_on=value), TODAY), (None, "bad verified_on"))

    def test_complete_tokens(self):
        for make, validate in self.feeds:
            for value in ("", "x"*65, "UPPER", "a b", "a\n", "a\x00", "<x>", {}, [], 5):
                self.assertEqual(validate(make(id=value), TODAY), (None, "bad id"))
        for key, value in (("focus", ["run\n"]), ("handle", "@runner\n")):
            self.assertEqual(VF.validate_creator(cr(**{key: value}), TODAY), (None, "bad " + key))

    def test_destinations(self):
        invalid = [
            "[", "[::1", "[broken]", "[::1]extra", "prefix[::1]", "[v1.xyz]", ":443",
            "bad..org", "-bad.org", "bad-.org", "bad_host.org", "x"*64 + ".org",
            "xn--a.org", "example.org／hidden", "example.org%2fother", "example.org\\other", "example.org/\n",
            "example.org/\x00", "example.org/<bad>", "example.org/%xx", "example.org/" + FAKE_MAIL,
            "@example.org", "user" + chr(64) + "example.org", "user:pass" + chr(64) + "example.org",
            "localhost", "server", "app.localhost", "name.local", "host.internal", "host.home.arpa",
            "127.1", "0177.0.0.1", "0x7f000001", str((127 << 24) + 1), "999.0.0.1",
            "127.0.0.1", "10.0.0.1", "169.254.1.1", "100.64.0.1", "224.0.0.1", "240.0.0.1",
            "[::]", "[::1]", "[::ffff:127.0.0.1]", "[fe80::1]", "[fc00::1]", "[ff02::1]",
            "[2001:db8::1]", "[2606:4700:4700::1111%eth0]",
        ] + ["example.org:" + port for port in ("", "abc", "-1", "0", "65536", "443:443")]
        for make, validate, key in ((ev, VF.validate_event, "official_url"),
                                    (ev, VF.validate_event, "source_url"),
                                    (cr, VF.validate_creator, "profile_url")):
            for suffix in invalid:
                with self.subTest(field=key, suffix=suffix):
                    row = make(**{key: "https://" + suffix})
                    self.assertEqual(validate(row, TODAY), (None, "bad " + key))
            for url in ("https://sub.example.org:443/서울?q=a%20b&n=3#place",
                        "https://한글.kr/", "https://8.8.8.8:1", "https://[2606:4700:4700::1111]:65535/"):
                item, reason = validate(make(**{key: url}), TODAY)
                self.assertIsNone(reason)
                self.assertEqual(item[key], url)


class Loading(unittest.TestCase):
    def test_mixed_feeds_and_safe_warnings(self):
        rows = {
            "events": [ev(id="later"), ev(id="marker\nWARN", title="Marker"),
                       ev(id="marker", official_url="https://[marker"), ev(example=True),
                       ev(start="2026-01-01", end=None), ev(id="first", start=str(TODAY))],
            "creators": [cr(id="zed", display_name="Zed"), cr(id={"Marker": ["Marker"]}),
                         cr(id="alpha", display_name="Marker", verified_on="2026-10-22"),
                         cr(id="alpha", display_name="Alpha"), cr(id="alpha"), cr(example=True)],
        }
        with tempfile.TemporaryDirectory() as d, redirect_stdout(StringIO()) as warnings:
            path = Path(d) / "feed.json"
            path.write_text(json.dumps(dict(version=1, **rows)))
            self.assertEqual([e["id"] for e in VF.load_events(path, TODAY)], ["first", "later"])
            self.assertEqual([c["display_name"] for c in VF.load_creators(path, TODAY)], ["Alpha", "Zed"])
        self.assertEqual(warnings.getvalue().splitlines(), [
            "WARN: verified event dropped (row 2, bad id)",
            "WARN: verified event dropped (row 3, bad official_url)",
            "WARN: verified creator dropped (row 2, bad id)",
            "WARN: verified creator dropped (row 3, bad verified_on)",
        ])

    def test_missing_empty_broken_files_hide_section(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "events.json"
            self.assertEqual(VF.load_events(p, TODAY), [])
            p.write_text(""); self.assertEqual(VF.load_events(p, TODAY), [])
            p.write_text("{not json"); self.assertEqual(VF.load_events(p, TODAY), [])
            p.write_text(json.dumps({"version": 2, "events": [ev()]})); self.assertEqual(VF.load_events(p, TODAY), [])
    def test_sorted_and_filtered(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "events.json"
            p.write_text(json.dumps({"version": 1, "updated": "2026-10-21", "events": [
                ev(id="b", start="2026-12-01", end=None), ev(id="a"), ev(id="old", start="2026-01-01", end=None), ev(id="bad", official_url="http://x")]}))
            self.assertEqual([e["id"] for e in VF.load_events(p, TODAY)], ["a", "b"])
    def test_validated_calendar_inventory(self):
        rows = [ev(id="single", end=None, source_url="https://example.org/directory"),
                ev(id="ongoing", start="2026-10-20", end=str(TODAY)),
                ev(id="winter", start="2026-12-31", end="2027-01-02"),
                ev(id="ended", start="2026-10-20", end=None),
                ev(id="invalid", source_url="http://example.org"), ev(id="sample", example=True),
                ev(id="duplicate"), ev(id="duplicate", source_url="https://example.org/second"),
                ev(id="disputed"), ev(id="disputed", start="2026-11-14")]
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "events.json"
            path.write_text(json.dumps({"version": 1, "events": rows}))
            validated = VF.load_events(path, TODAY)
        self.assertEqual(len(validated), 7)
        result = B.reconcile_events([], validated, TODAY)
        self.assertEqual(result, B.reconcile_events([], reversed(validated), TODAY))
        self.assertEqual([e["slug"] for e in result.calendar], ["ongoing", "duplicate", "single", "winter"])
        self.assertEqual(result.feed_only, result.calendar)
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("disputed", result.warnings[0])
        _, duplicate, single, winter = result.calendar
        self.assertEqual(len(duplicate["schedule_sources"]), 1)
        self.assertEqual(single["start"], single["end"])
        self.assertEqual(single["url"], EV["official_url"])
        self.assertEqual(single["source_url"], rows[0]["source_url"])
        self.assertEqual(winter["end"], dt.date(2027, 1, 2))

    def test_repo_files_valid(self):
        root = Path(__file__).resolve().parents[1] / "data/verified"
        for name, key in (("events.json", "events"), ("creators.json", "creators")):
            d = json.loads((root / name).read_text(encoding="utf-8")); self.assertEqual(d["version"], 1); self.assertIsInstance(d[key], list)
        self.assertEqual(len(VF.load_events(root / "examples/events.example.json", TODAY, allow_example=True)), 4)
        self.assertEqual(VF.load_events(root / "examples/events.example.json", TODAY), [])

if __name__ == "__main__": unittest.main()
