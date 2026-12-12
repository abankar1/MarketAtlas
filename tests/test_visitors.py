"""The visitor's IP and the link they came in on, as the usage log records them."""
from types import SimpleNamespace

from src.dashboard import visitors
from src.dashboard.visitors import client_ip, link_source


# ---- the address ----

def test_client_ip_takes_the_first_address():
    assert client_ip("203.0.113.7") == "203.0.113.7"
    assert client_ip(" 203.0.113.7 , 10.0.0.1") == "203.0.113.7"
    assert client_ip("2001:db8:1:2::10") == "2001:db8:1:2::10"


def test_client_ip_unwraps_ipv4_and_drops_zones():
    assert client_ip("::ffff:203.0.113.7") == "203.0.113.7"
    assert client_ip("fe80::1%eth0") == "fe80::1"


def test_client_ip_rejects_anything_else():
    for value in (None, "", "unknown", "203.0.113.7:443", "<b>203.0.113.7</b>"):
        assert client_ip(value) is None


def test_session_ip_trusts_only_the_configured_header(monkeypatch):
    monkeypatch.setattr(
        visitors.st, "context", SimpleNamespace(headers={"X-Real-IP": "198.51.100.4"})
    )
    assert visitors.session_ip("X-Real-IP") == "198.51.100.4"
    assert visitors.session_ip("X-Forwarded-For") is None
    # No header configured: never trust what the browser sent.
    assert visitors.session_ip("") is None


# ---- the link ----

def test_link_source_reads_the_ref_tag():
    assert link_source({"ref": "streamlit.app"}) == "streamlit.app"
    assert link_source({"ref": " LinkedIn "}) == "linkedin"
    assert link_source({"ref": "news_letter-2"}) == "news_letter-2"


def test_link_source_ignores_missing_or_odd_tags():
    for params in ({}, {"ref": ""}, {"ref": "a b"}, {"ref": "<b>x</b>"},
                   {"ref": "x" * 41}, {"utm_source": "linkedin"}):
        assert link_source(params) is None


def test_take_link_source_drops_the_tag_from_the_address(monkeypatch):
    params = {"ref": "streamlit.app", "other": "1"}
    monkeypatch.setattr(visitors.st, "query_params", params)
    assert visitors.take_link_source() == "streamlit.app"
    assert params == {"other": "1"}
    # An odd tag is dropped too, and a later run finds none.
    params["ref"] = "<b>"
    assert visitors.take_link_source() is None
    assert params == {"other": "1"}
    assert visitors.take_link_source() is None
