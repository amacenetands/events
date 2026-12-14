"""TicketsolveAdapter: `https://<client>.ticketsolve.com/shows.xml` (public feed: shows -> events).
  url: https://<client>.ticketsolve.com/shows.xml
  adapter: {kind: ticketsolve}
One Rec per show (title, description) per dated performance (ISO local datetime, event url)."""
from __future__ import annotations
import re
import warnings
from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning
from .base import Adapter, Rec, register


def _txt(node, tag: str) -> str:
    t = node.find(tag)
    return t.get_text(" ", strip=True) if t else ""


@register("ticketsolve")
class TicketsolveAdapter(Adapter):
    direct = True

    def records(self, html: str, site_cfg: dict, today=None) -> list[Rec]:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", XMLParsedAsHTMLWarning)
            soup = BeautifulSoup(html, "html.parser")
        out: list[Rec] = []
        for show in soup.find_all("show"):
            title = _txt(show, "name")
            desc = re.sub(r"\s+", " ", BeautifulSoup(_txt(show, "description"), "html.parser").get_text(" ", strip=True))
            for ev in show.find_all("event"):
                m = re.match(r"(\d{4}-\d\d-\d\d)T(\d\d:\d\d)", _txt(ev, "date_time_iso"))
                if not (title and m):
                    continue
                out.append(Rec(title=title, date=m[1], time=m[2], url=_txt(ev, "url") or _txt(show, "url"),
                               desc=desc[:160]))
        return out
