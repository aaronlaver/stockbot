import pytest
from fastapi.testclient import TestClient

from stockbot import assets, exclusions
from stockbot.config import Settings
from stockbot.web.app import create_app

from conftest import FakeBroker, make_profile

LISTED = [
    ("GOOGL", "Alphabet Inc. Class A Common Stock"),
    ("GOOG", "Alphabet Inc. Class C Capital Stock"),
    ("META", "Meta Platforms, Inc. Class A Common Stock"),
    ("MTX", "Minerals Technologies Inc. Common Stock"),
    ("MTAL", "Metals Acquisition Limited Ordinary Shares"),
    ("AAPL", "Apple Inc. Common Stock"),
    ("APLE", "Apple Hospitality REIT, Inc. Common Shares"),
    ("BANK1", "First Bancorp Common Stock"),
]


def seed(session):
    rows = [{"symbol": s, "name": n, "exchange": "NASDAQ", "tradable": True, "fractionable": True} for s, n in LISTED]
    rows += [{"symbol": f"F{i}", "name": f"Filler {i} Bank Corp Common Stock", "exchange": "NYSE", "tradable": True,
              "fractionable": True} for i in range(1100)]
    assets.refresh(session, rows)


def test_short_name():
    assert exclusions.short_name("Alphabet Inc. Class A Common Stock") == "Alphabet Inc."
    assert exclusions.short_name("Apple Hospitality REIT, Inc. Common Shares") == "Apple Hospitality REIT, Inc."


def test_search_ranks_ticker_then_name(session):
    seed(session)
    res = exclusions.search(session, "goog")
    assert [r["symbol"] for r in res][:2] == ["GOOG", "GOOGL"]  # exact ticker first, then prefix
    res = exclusions.search(session, "alphabet")
    assert {r["symbol"] for r in res} == {"GOOG", "GOOGL"} and res[0]["name"] == "Alphabet Inc."
    assert {r["symbol"] for r in exclusions.search(session, "apple")} == {"AAPL", "APLE"}


def test_name_covers_share_classes_and_respects_word_boundaries(session):
    seed(session)
    pat, matches = exclusions.add_name(session, "  alphabet ", "no")
    assert pat == "alphabet" and [m[0] for m in matches] == ["GOOG", "GOOGL"]
    exclusions.add_name(session, "Meta")
    blocked = exclusions.excluded(session)
    assert {"GOOG", "GOOGL", "META"} <= blocked
    assert "MTAL" not in blocked  # "Metals" doesn't match "Meta"


def test_name_guards(session):
    seed(session)
    with pytest.raises(ValueError, match="at least 3"):
        exclusions.add_name(session, "ab")
    with pytest.raises(ValueError, match="No US-listed company"):
        exclusions.add_name(session, "Zzyzx Holdings")
    with pytest.raises(ValueError, match="be more specific"):
        exclusions.add_name(session, "Bank")  # matches 1,100 filler companies


def test_ticker_and_name_both_feed_the_block_list(session):
    seed(session)
    exclusions.add(session, "aapl")
    exclusions.add_name(session, "Alphabet")
    assert exclusions.excluded(session) == {"AAPL", "GOOG", "GOOGL"}
    nid = exclusions.name_listing(session)[0][0].id
    assert exclusions.remove_name(session, nid) == "Alphabet"
    assert exclusions.excluded(session) == {"AAPL"}


def test_page_autocomplete_and_name_flow(db_url, session):
    seed(session)
    c = TestClient(create_app(Settings(database_url=db_url), brokers={"claude": FakeBroker()},
                              profiles=[make_profile("claude", "claude", name="Claude analyst")], market=None))
    assert c.get("/exclude/search", params={"q": "alpha"}).json()[0]["name"] == "Alphabet Inc."
    r = c.post("/exclude/add", data={"query": "Alphabet", "mode": "name", "note": "ads"}, follow_redirects=True)
    assert 'Every company named &#34;Alphabet&#34; is excluded (GOOG, GOOGL)' in r.text or \
           "Every company named &quot;Alphabet&quot; is excluded (GOOG, GOOGL)" in r.text
    assert ">GOOGL</span>" in r.text
    r = c.post("/exclude/add", data={"query": "AAPL · Apple Inc.", "symbol": "AAPL", "mode": "ticker"}, follow_redirects=True)
    assert "AAPL added" in r.text and "Apple Inc." in r.text and "Currently held by Claude analyst" in r.text
    r = c.post("/exclude/add", data={"query": "Bank", "mode": "name"}, follow_redirects=True)
    assert "be more specific" in r.text
