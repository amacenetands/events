"""JsonAdapter: events in an inline <script> JSON blob or JS literal. sites/<city>.yaml:
  adapter: {kind: json, script: "script#data", js_after: "new Cal(", path: "a.b.*",
            title: title, date: start, time: t, url: url, each: Rows}
`each`: key of a nested list; one record per row, parent fields addressed as "^Title".
`url_template`: link for records whose `url` field is empty (a template or a list, first whose
  fields are all set wins); '{key}' = the record's field, dotted for nested ones
  ("https://x/tickets-and-events/{^slug}-details", "{^cta.link}").
Without `script` the page body itself is the JSON document (Squarespace `/events?format=json`:
  adapter: {kind: json, path: "upcoming.*", title: title, date: startDate, url: fullUrl}).
Epoch values (seconds or milliseconds, e.g. startDate 1797170400727) in the date/time fields become
local 'YYYY-MM-DD HH:MM' (`tz`, default Europe/London; midnight = date only)."""
from __future__ import annotations
import json
import re
from datetime import datetime
from zoneinfo import ZoneInfo
from bs4 import BeautifulSoup
from .base import Adapter, Rec, register


_EPOCH = re.compile(r"^\d{10}(?:\d{3})?(?:\.\d+)?$")


def _epoch(v: str, tz: str) -> str:
    """'YYYY-MM-DD[ HH:MM]' for an epoch-seconds/ms string, else `v` unchanged."""
    if not _EPOCH.match(v):
        return v
    x = float(v)
    d = datetime.fromtimestamp(x / 1000 if x > 1e11 else x, ZoneInfo(tz))
    return d.strftime("%Y-%m-%d" if (d.hour, d.minute) == (0, 0) else "%Y-%m-%d %H:%M")


@register("json")
class JsonAdapter(Adapter):
    direct = True

    def records(self, html: str, site_cfg: dict, today=None) -> list[Rec]:
        c = site_cfg.get("adapter") or {}
        if c.get("script"):
            sc = BeautifulSoup(html, "html.parser").select_one(c["script"])
            if sc is None:
                return []
            txt = sc.string or sc.get_text()
        else:                       # raw JSON body
            txt = html
        try:
            if c.get("js_after"):
                i = txt.index(c["js_after"]) + len(c["js_after"])
                data, _ = json.JSONDecoder().raw_decode(txt[i:].lstrip())
            else:
                data = json.loads(txt)
        except (ValueError, json.JSONDecodeError):
            return []
        nodes = [data]
        for part in filter(None, c.get("path", "").split(".")):
            nxt = []
            for n in nodes:
                if part == "*":
                    nxt.extend(n.values() if isinstance(n, dict) else n if isinstance(n, list) else [])
                elif isinstance(n, dict):
                    nxt.append(n.get(part))
            nodes = nxt
        flat = [x for n in nodes for x in (n if isinstance(n, list) else [n])]
        tz = c.get("tz", "Europe/London")
        g = lambda n, k: str(n.get(k, "") or "") if k else ""
        gd = lambda n, k: _epoch(g(n, k), tz)
        if c.get("each"):          # one record per nested row (a film's Performances): row keys plain,
            flat = [{**{"^" + k: v for k, v in n.items()}, **ch}      # parent keys as "^key"
                    for n in flat if isinstance(n, dict) for ch in n.get(c["each"]) or [] if isinstance(ch, dict)]
        tpls = c.get("url_template")
        tpls = [tpls] if isinstance(tpls, str) else [t for t in tpls or [] if isinstance(t, str)]

        def dotted(n: dict, k: str) -> str:
            v = n.get(k)
            if v is None and "." in k:
                v = n
                for part in k.split("."):
                    v = v.get(part) if isinstance(v, dict) else None
            return str(v or "") if not isinstance(v, (dict, list)) else ""

        def url(n: dict) -> str:
            u = g(n, c.get("url"))
            for tpl in tpls if not u else []:
                vals = {k: dotted(n, k) for k in re.findall(r"\{([^{}]+)\}", tpl)}
                if all(vals.values()):
                    return re.sub(r"\{([^{}]+)\}", lambda m: vals[m.group(1)], tpl)
            return u

        return [Rec(title=g(n, c["title"]), date=gd(n, c["date"]), time=gd(n, c.get("time")),
                    url=url(n), desc=g(n, c.get("desc"))[:160])
                for n in flat if isinstance(n, dict)]
