"""Built-in consent-management-platform (CMP) stripping, applied to every venue/fetch mode.

CMP dialogs (Cookiebot's vendor tables etc.) can be ~100% of a page's visible text and drown the
listing. Browser-independent: runs on parsed HTML, so cached pages benefit too. Per-venue opt-out:
`fetch.keep_consent: true` (legacy dict key `keep_consent`) if a selector over-matches.
Extend by appending to CMP_SELECTORS.
"""
from __future__ import annotations
import logging

log = logging.getLogger(__name__)

CMP_SELECTORS: list[str] = [
    # Cookiebot
    "#CybotCookiebotDialog", "#CookiebotWidget", "#CybotCookiebotDialogBodyUnderlay",
    "#cookiebot", ".ckb-modal-wrapper",          # Cookiebot custom-UI wrapper (British Museum)
    # OneTrust
    "#onetrust-consent-sdk", "#onetrust-banner-sdk", "#onetrust-pc-sdk",
    "#didomi-host",                                   # Didomi
    "#usercentrics-root",                             # Usercentrics
    "#truste-consent-track", ".truste_box_overlay",   # TrustArc
    ".qc-cmp2-container",                             # Quantcast
    ".cky-consent-container", ".cky-modal",           # CookieYes
    "#ccc", "#ccc-overlay",                           # Civic Cookie Control
    ".osano-cm-window",                               # Osano
    "#iubenda-cs-banner",                             # iubenda
    "#termly-code-snippet-support",                   # Termly
    "#cmplz-cookiebanner-container",                  # Complianz
    "#BorlabsCookieBox",                              # Borlabs
    ".klaro",                                         # Klaro
    ".wcc-consent-container", ".wcc-modal",           # WebToffee / CookieYes fork (Oxford House)
    ".wt-cli-cookie-bar-container", ".cookie-manager", ".cb-cookieoverlay",    # found by the cache scan
    ".avia-cookie-consent-wrap", ".elc-cookie-consent", ".cookie-box",
    "#cookie-notice",                                 # Cookie Notice
    "#cookie-law-info-bar",                           # GDPR Cookie Consent
    "[id^=sp_message_container]",                     # Sourcepoint
]


def strip_consent(soup, name: str = "?") -> int:
    """Decompose CMP elements from `soup` in place; return visible chars removed (logged if any)."""
    removed = 0
    for sel in CMP_SELECTORS:
        try:
            tags = soup.select(sel)
        except Exception:       # noqa: BLE001
            continue
        for t in tags:
            if getattr(t, "decomposed", False):
                continue
            removed += len(t.get_text(" ", strip=True))
            t.decompose()
    if removed:
        print(f"  [consent] {name}: stripped {removed} chars of CMP boilerplate")
    return removed


def keep_consent(site: dict | None) -> bool:
    return bool((site or {}).get("keep_consent"))


def _tokens() -> list[str]:
    import re
    return [re.sub(r"^(\[id\^=|#|\.)|\]$", "", s) for s in CMP_SELECTORS]


def strip_consent_html(html: str, name: str = "?") -> str:
    """`html` without CMP dialogs (cheap substring pre-check; unchanged and unparsed when no CMP marker)."""
    if not html or not any(t in html for t in _tokens()):
        return html
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    return str(soup) if strip_consent(soup, name) else html
