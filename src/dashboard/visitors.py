"""
Who a visitor is: their IP address and the link they came in on.

The IP is the address the reverse proxy in front of the app puts in the
header named by `client_ip_header` (Caddy sets "X-Real-IP"). Only set that
when visitors can reach the app through that proxy alone: otherwise anyone
could send the header and pick their own address. Without the setting there
is no address.

The link is the `?ref=` tag a visit arrives with. The old
marketatlas.streamlit.app address sends visitors to
marketatlas.fyi/?ref=streamlit.app, and a link posted elsewhere can carry its
own tag (?ref=linkedin). No tag means a typed or bookmarked address, a search
result or an untagged link.

The usage log stores both on each session's `session_load` row in
`usage_events`, and the Deep research limits count visitors by the address
(research_limits.visitor_key).
"""
from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping

import streamlit as st

SOURCE_PARAM = "ref"
_SOURCE_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,39}")


def client_ip(value: str | None) -> str | None:
    """
    The first address in a proxy header's value, or None if it doesn't parse.
    An IPv4 address written as IPv6 (::ffff:203.0.113.7) comes back as IPv4,
    and an IPv6 zone (%eth0) is dropped.
    """
    text = (value or "").split(",")[0].strip().split("%")[0]
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return None
    if addr.version == 6 and addr.ipv4_mapped is not None:
        return str(addr.ipv4_mapped)
    return str(addr)


def link_source(params: Mapping[str, str]) -> str | None:
    """The `ref` tag on a visit's link, lower-cased; None if there is none or
    it isn't one short word (letters, digits, dots, dashes, underscores)."""
    tag = (params.get(SOURCE_PARAM) or "").strip().lower()
    return tag if _SOURCE_RE.fullmatch(tag) else None


def session_ip(client_ip_header: str) -> str | None:
    """This session's IP from the proxy's header; None when no header is set."""
    if not client_ip_header:
        return None          # never trust a header the browser could have sent
    try:
        return client_ip(st.context.headers.get(client_ip_header))
    except Exception:        # no browser request behind this run
        return None


def take_link_source() -> str | None:
    """
    This visit's `ref` tag. It's then dropped from the address bar, so a
    bookmark or a shared link doesn't carry it to later visits.
    """
    try:
        source = link_source(st.query_params)
        if SOURCE_PARAM in st.query_params:
            del st.query_params[SOURCE_PARAM]
    except Exception:        # no browser request behind this run
        return None
    return source


__all__ = ["SOURCE_PARAM", "client_ip", "link_source", "session_ip", "take_link_source"]
