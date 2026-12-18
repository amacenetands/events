"""Built-in CMP stripping (src/consent.py): every venue, browser-independent, opt-out via keep_consent."""
from datetime import date

import pytest
from bs4 import BeautifulSoup

from src.config import FetchCfg
from src.consent import CMP_SELECTORS, strip_consent
from src.sources.adapters.auto import AutoAdapter
from src.sources.segment import segment_page

TODAY = date(2026, 11, 15)
VENDORS = "<table>" + "".join(f"<tr><td>Vendor{i} privacy policy cookie consent</td></tr>" for i in range(200)) + "</table>"


def _card(t, d, h):
    return (f'<li class="event-item"><article class="card"><header><h3>{t}</h3></header>'
            f'<p class="card__date">{d}</p><p>A lovely afternoon of things.</p><a href="{h}">Book now</a></article></li>')


def _page(cmp_html):
    return ("<html><body>" + cmp_html + "<main><h2>What's on</h2><ul>"
            + _card("Winter Jazz Night", "Fri 21 Nov 2026", "/e/jazz")
            + _card("Pottery Workshop", "Sat 22 Nov 2026", "/e/pottery")
            + _card("Toddler Tales", "Sun 23 Nov 2026", "/e/tales")
            + "</ul></main></body></html>")


CMPS = {
    "cookiebot": f'<div id="CybotCookiebotDialog">{VENDORS}</div><div id="CookiebotWidget">w</div>',
    "onetrust": f'<div id="onetrust-consent-sdk">{VENDORS}</div>',
    "didomi": f'<div id="didomi-host">{VENDORS}</div>',
    "quantcast": f'<div class="qc-cmp2-container">{VENDORS}</div>',
    "sourcepoint": f'<div id="sp_message_container_123">{VENDORS}</div>',
    "cookieyes": f'<div class="cky-consent-container">{VENDORS}</div>',
}


@pytest.mark.parametrize("name", CMPS)
def test_strip_consent_removes_cmp_keeps_content(name):
    soup = BeautifulSoup(_page(CMPS[name]), "html.parser")
    n = strip_consent(soup)
    assert n > 1000
    text = soup.get_text(" ")
    assert "Vendor1" not in text
    assert "Winter Jazz Night" in text and "Pottery Workshop" in text


def test_selector_list_is_extendable_list():
    assert isinstance(CMP_SELECTORS, list) and "#CybotCookiebotDialog" in CMP_SELECTORS


def test_segment_page_strips_by_default_and_opt_out_keeps():
    html = _page(CMPS["cookiebot"])
    on = " ".join(s.text for s in segment_page(html, {}, today=TODAY).segments)
    assert "Vendor1" not in on and "Winter Jazz Night" in on
    from src.sources.segment import _clean
    assert "Vendor1 privacy" in _clean(html, [], keep_consent=True).get_text(" ")
    assert "Vendor1 privacy" not in _clean(html, []).get_text(" ")


def test_auto_adapter_strips():
    recs = AutoAdapter().records(_page(CMPS["onetrust"]), {"name": "x"}, today=TODAY)
    assert recs and all("Vendor" not in r.raw for r in recs)


def test_real_content_untouched_without_cmp():
    soup = BeautifulSoup(_page(""), "html.parser")
    before = soup.get_text(" ")
    assert strip_consent(soup) == 0
    assert soup.get_text(" ") == before


def test_fetchcfg_keep_consent_default_false():
    assert FetchCfg().keep_consent is False
    assert FetchCfg(keep_consent=True).keep_consent is True
