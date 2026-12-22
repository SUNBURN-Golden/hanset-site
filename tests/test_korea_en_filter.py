"""Tests for Korea-only reversible filtering and English visitor framing."""
import datetime as dt
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "site"))
import build_site as B
from test_site_quality import venue

TODAY = dt.date(2026, 12, 22)


def test_overseas_article_unpublished_reversibly_and_redirected():
    slugs = [a["slug"] for a in B.published_articles()]
    assert "the-cabinet-sauna-story" not in slugs
    assert "bryan-johnson-sauna-protocol" in slugs
    # Source file must remain intact (no deletion)
    assert (B.ROOT / "content/articles/the-cabinet-sauna-story.md").is_file()
    redirects = B.unpublished_redirects()
    assert "/magazine/the-cabinet-sauna-story /sauna/ 301" in redirects
    assert "/magazine/the-cabinet-sauna-story/ /sauna/ 301" in redirects


def test_overseas_and_unpublished_venues_filtered_everywhere(monkeypatch):
    seoul = venue("seoul-sauna", "Seoul")
    helsinki = venue("helsinki-sauna", "Helsinki")
    helsinki["country"] = "Finland"
    flagged = venue("flagged-sauna", "Seoul")
    flagged["overseas"] = True
    hidden = venue("hidden-sauna", "Busan")
    hidden["published"] = False

    monkeypatch.setattr(B, "FOREIGNER", {})
    monkeypatch.setattr(B, "CLOSED_ALL", {})
    monkeypatch.setattr(B, "CLOSED_MONTH", {})
    for key in ("ARCHIVE", "AERIAL"):
        monkeypatch.setattr(B, key, [])

    site = B.Site(TODAY, True)
    B.build(site, [seoul, helsinki, flagged, hidden], [], TODAY)

    assert "/finder/seoul-sauna/" in site.pages
    for bad in ("helsinki-sauna", "flagged-sauna", "hidden-sauna"):
        assert f"/finder/{bad}/" not in site.pages
        assert bad not in site.pages["/"]
        assert bad not in site.pages["/finder/"]
        assert bad not in site.pages["/sauna/"]
    assert "/magazine/the-cabinet-sauna-story/" not in site.pages
    assert "the-cabinet-sauna-story" not in site.pages["/magazine/"]


def test_is_korea_entry_checks_country_city_and_flags():
    assert B.is_korea_entry({"city": "Seoul"})
    assert B.is_korea_entry({"city": "Busan", "country": "KR"})
    assert B.is_korea_entry({"city": "Goyang (Seoul area)"})
    assert B.is_korea_entry({"city": "Online (all gyms)"}, allow_online=True)
    assert not B.is_korea_entry({"city": "Helsinki"})
    assert not B.is_korea_entry({"city": "Melbourne", "country": "Australia"})
    assert not B.is_korea_entry({"city": "Seoul", "overseas": True})
    assert not B.is_korea_entry({"city": "Seoul"}, {"published": False})
