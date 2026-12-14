"""Default HTTP request headers shared by fetchers and API sources."""

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
}

# Plain, non-browser-looking set for the fallback attempt: the Chrome UA + full header set
# makes some servers/WAFs reject (403) or drop (RemoteProtocolError, 502) a client whose TLS/HTTP2
# fingerprint is not Chrome's. Same Accept/Accept-Language, generic UA.
MINIMAL_HEADERS = {**HEADERS, "User-Agent": "Mozilla/5.0"}

# Honest identification for discovery probes (scripts/probe_discovery.py): no browser disguise —
# fake-Chrome header sets get blocked by several venue WAFs.
PROBE_HEADERS = {
    "User-Agent": "london-events-probe/1.0 (personal events digest; feed/sitemap discovery)",
    "Accept": "text/html,application/xhtml+xml,application/xml,application/json;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
}
