"""The Events Calendar (Tribe) REST feed: the fetched body is the JSON of
`<site>/wp-json/tribe/events/v1/events?per_page=N&start_date=now[&end_date=...]`.
One Rec per upcoming event (explicit start date/time), so no LLM is needed.
  adapter: {kind: tribe}"""
from __future__ import annotations
import datetime as dt
import html as _html
import json
import re
from ..base import Adapter, Rec, register

_TAGS = re.compile(r"<[^>]+>")


def _txt(s: str, n: int = 0) -> str:
    s = re.sub(r"\s+", " ", _html.unescape(_TAGS.sub(" ", s or ""))).strip()
    return s[:n] if n else s


@register("tribe")
class TribeAdapter(Adapter):
    direct = True

    def records(self, html: str, site_cfg: dict, today: dt.date | None = None) -> list[Rec]:
        try:
            data = json.loads(html)
        except ValueError:
            return []
        today = today or dt.date.today()
        out: list[Rec] = []
        for e in (data.get("events") if isinstance(data, dict) else None) or []:
            try:
                start = dt.datetime.fromisoformat(str(e["start_date"]))
            except (KeyError, ValueError):
                continue
            if start.date() < today or not e.get("title"):
                continue
            out.append(Rec(title=_txt(e["title"]), date=start.strftime("%-d %B %Y"),
                           time="" if e.get("all_day") else start.strftime("%H:%M"),
                           url=e.get("url") or "", desc=_txt(e.get("description", ""), 160),
                           price=_txt(str(e.get("cost") or ""))))
        return out
