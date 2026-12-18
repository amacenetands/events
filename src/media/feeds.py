"""RSS/Atom fetch + parse, disk cache, family prefilter."""
from __future__ import annotations

import hashlib
import html as _html
import re
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import httpx

ROOT = Path(__file__).resolve().parents[2]
CACHE = ROOT / "cache" / "media"
UA = "london-events-bot/1.0"

FEEDS = {
    "secretldn": "https://secretldn.com/feed/",
    "londonist": "https://londonist.com/feed",
    "ianvisits": "https://www.ianvisits.co.uk/feed/",
    "londonmums": "https://www.londonmumsmagazine.com/feed/",
    "hackneycitizen": "https://www.hackneycitizen.co.uk/latest/rss/",
    "mylondon": "https://www.mylondon.news/rss.xml",
    "minitravellers": "https://www.minitravellers.co.uk/feed/",
    "standard": "https://www.standard.co.uk/rss",  # going-out/rss is empty; whole-site feed
    "parentsnews": "https://parents-news.co.uk/feed/",
    "londonxlondon": "https://londonxlondon.com/feed/",
    # --- diversification batch (2026-12) ---
    "citykids": "https://www.citykidsmagazine.co.uk/events/feed/",
    "londonforkidz": "https://www.londonforkidz.com/blog-feed.xml",      # Wix; posts updated in place
    "silverspoon": "https://silverspoonlondon.co.uk/feed",
    "mummytravels": "https://www.mummytravels.com/tag/london/feed/",
    "peckhamlive": "https://peckhamlive.substack.com/feed",              # excerpt only -> fetch page
    "theselondon": "https://www.theselondon.com/feed",
    "brixtonbuzz": "https://www.brixtonbuzz.com/feed/",                  # junk after </rss>
    "butterflypatch": "https://www.thebutterflypatch.co.uk/blog-feed.xml",
    "timeandleisure": "https://timeandleisure.co.uk/feed/",
    "chiswickcalendar": "https://chiswickcalendar.co.uk/feed/",
    "chiswickw4": "https://www.chiswickw4.com/rss.xml",
    "crouchendnews": "https://crouchendnews.co.uk/feed.xml",
    "royaldocks": "https://royaldocks.london/feeds/articles.rss",         # atom alt: /feeds/articles.atom
    "walthamforestecho": "https://www.walthamforestecho.co.uk/feed",
    # --- idea-source batch (2026-12-18) ---
    "redhead": "https://whattheredheadsaid.com/feed",                     # kid-focused London reviews (WordPress)
    "ianvisitstickets": "https://www.ianvisits.co.uk/feed/?cat=14",       # 'London Ticket Alert' category; /articles/category/ticket-alert/feed/ serves HTML
    # Newsquest local papers (national/syndicated filler removed by filter_syndicated)
    "ealingtimes": "https://www.ealingtimes.co.uk/news/rss/",
    "hamhigh": "https://www.hamhigh.co.uk/news/rss/",
    "kilburntimes": "https://www.kilburntimes.co.uk/news/rss/",
    "islingtongazette": "https://www.islingtongazette.co.uk/news/rss/",
    "harrowtimes": "https://www.harrowtimes.co.uk/news/rss/",
    "hillingdontimes": "https://www.hillingdontimes.co.uk/news/rss/",
    "richmondandtwickenhamtimes": "https://www.richmondandtwickenhamtimes.co.uk/news/rss/",
    "kingstonguardian": "https://www.kingstonguardian.co.uk/news/rss/",
    "wimbledonguardian": "https://www.wimbledonguardian.co.uk/news/rss/",
    "wandsworthguardian": "https://www.wandsworthguardian.co.uk/news/rss/",
    "yourlocalguardian": "https://www.yourlocalguardian.co.uk/news/rss/",
    "newsshopper": "https://www.newsshopper.co.uk/news/rss/",
    "newhamrecorder": "https://www.newhamrecorder.co.uk/news/rss/",
    "ilfordrecorder": "https://www.ilfordrecorder.co.uk/news/rss/",
    "romfordrecorder": "https://www.romfordrecorder.co.uk/news/rss/",
    "eastlondonadvertiser": "https://www.eastlondonadvertiser.co.uk/news/rss/",
    "hackneygazette": "https://www.hackneygazette.co.uk/news/rss/",
}

# display name + area tag per feed
NQ_SYND = "newsquest_london"
FEED_META = {
    "secretldn": ("Secret London", "london"), "londonist": ("Londonist", "london"),
    "ianvisits": ("ianVisits", "london"), "londonmums": ("London Mums Magazine", "london"),
    "hackneycitizen": ("Hackney Citizen", "east"), "mylondon": ("MyLondon", "london"),
    "minitravellers": ("Mini Travellers", "london"), "standard": ("Evening Standard", "london"),
    "parentsnews": ("Parents News", "london"), "londonxlondon": ("London x London", "london"),
    "citykids": ("City Kids Magazine", "london"), "londonforkidz": ("London for Kidz", "london"),
    "silverspoon": ("Silver Spoon London", "london"), "mummytravels": ("Mummy Travels", "london"),
    "peckhamlive": ("Peckham Live", "south"), "theselondon": ("SE London", "south"),
    "brixtonbuzz": ("Brixton Buzz", "south"), "butterflypatch": ("Butterfly Patch", "south"),
    "timeandleisure": ("Time and Leisure", "south"), "chiswickcalendar": ("Chiswick Calendar", "west"),
    "chiswickw4": ("Chiswick W4", "west"), "crouchendnews": ("Crouch End News", "north"),
    "royaldocks": ("Royal Docks", "east"), "walthamforestecho": ("Waltham Forest Echo", "east"),
    "ealingtimes": ("Ealing Times", "west"), "hamhigh": ("Ham & High", "north"),
    "kilburntimes": ("Kilburn Times", "north"), "islingtongazette": ("Islington Gazette", "north"),
    "harrowtimes": ("Harrow Times", "west"), "hillingdontimes": ("Hillingdon Times", "west"),
    "richmondandtwickenhamtimes": ("Richmond & Twickenham Times", "west"),
    "kingstonguardian": ("Kingston Guardian", "south"), "wimbledonguardian": ("Wimbledon Guardian", "south"),
    "wandsworthguardian": ("Wandsworth Guardian", "south"), "yourlocalguardian": ("Your Local Guardian", "south"),
    "newsshopper": ("News Shopper", "south"), "newhamrecorder": ("Newham Recorder", "east"),
    "ilfordrecorder": ("Ilford Recorder", "east"), "romfordrecorder": ("Romford Recorder", "east"),
    "eastlondonadvertiser": ("East London Advertiser", "east"), "hackneygazette": ("Hackney Gazette", "east"),
    "redhead": ("What The Redhead Said", "london"), "ianvisitstickets": ("ianVisits Ticket Alerts", "london"),
    NQ_SYND: ("Newsquest London (syndicated)", "london"),
}

NQ_FEEDS = {"ealingtimes", "hamhigh", "kilburntimes", "islingtongazette", "harrowtimes", "hillingdontimes",
            "richmondandtwickenhamtimes", "kingstonguardian", "wimbledonguardian", "wandsworthguardian",
            "yourlocalguardian", "newsshopper", "newhamrecorder", "ilfordrecorder", "romfordrecorder",
            "eastlondonadvertiser", "hackneygazette"}
# syndicated national filler: any /national/ path segment (any outlet) + national categories
NATIONAL_URL = re.compile(r"/national/|/world-news/|/uk-news/", re.I)
NATIONAL_CAT = re.compile(r"^\s*(?:national|uk news|uk-news|world news)\s*$", re.I)
SYND_MIN_TITLES = 3
_NQ_ID = re.compile(r"/(\d{7,9})\.[a-z0-9-]+/?(?:\?.*)?$", re.I)


def newsquest_id(url: str) -> str | None:
    m = _NQ_ID.search(url or "")
    return m.group(1) if m else None


def is_national(item: "Item") -> bool:
    return bool(NATIONAL_URL.search(item.link or "")) or any(NATIONAL_CAT.match(c or "") for c in item.categories)


def filter_syndicated(feeds: dict[str, list["Item"]]) -> tuple[dict[str, list["Item"]], dict[str, Counter]]:
    """Drop national filler everywhere; for Newsquest titles, dedupe by article ID across feeds.
    An ID seen in >= SYND_MIN_TITLES titles is syndicated: one copy kept under NQ_SYND.
    Returns (feeds, per-feed Counter(raw, national, synd_dupe, local))."""
    st: dict[str, Counter] = {n: Counter() for n in feeds}
    out: dict[str, list[Item]] = {}
    titles_by_id: dict[str, set[str]] = {}
    for n, items in feeds.items():
        st[n]["raw"] = len(items)
        for it in items:
            nid = newsquest_id(it.link) if n in NQ_FEEDS else None
            if nid:
                titles_by_id.setdefault(nid, set()).add(n)
    seen: set[str] = set()
    synd: list[Item] = []
    for n, items in feeds.items():
        keep = []
        for it in items:
            if is_national(it):
                st[n]["national"] += 1
                continue
            nid = newsquest_id(it.link) if n in NQ_FEEDS else None
            if nid:
                if nid in seen:
                    st[n]["synd_dupe"] += 1
                    continue
                seen.add(nid)
                if len(titles_by_id[nid]) >= SYND_MIN_TITLES:
                    it.outlet = NQ_SYND
                    synd.append(it)
                    st[n]["synd_dupe"] += 1   # first copy moved to the syndicated pseudo-feed
                    continue
            keep.append(it)
        st[n]["local"] = len(keep)
        out[n] = keep
    if synd:
        out[NQ_SYND] = synd
        st[NQ_SYND] = Counter(raw=len(synd), local=len(synd))
    return out, st


def url_allowed(outlet: str, url: str) -> bool:
    return not NATIONAL_URL.search(url or "")

_NS = {"content": "http://purl.org/rss/1.0/modules/content/", "dc": "http://purl.org/dc/elements/1.1/",
       "atom": "http://www.w3.org/2005/Atom"}


@dataclass
class Item:
    outlet: str
    title: str
    link: str
    published: datetime | None
    summary: str = ""          # plain text
    body_html: str = ""        # content:encoded / atom content, may be ""
    categories: list[str] = field(default_factory=list)


def ckey(*parts: str) -> str:
    return hashlib.sha1("\x00".join(parts).encode()).hexdigest()[:20]


def cache_get(kind: str, key: str, ext: str = "txt") -> str | None:
    p = CACHE / kind / f"{key}.{ext}"
    try:
        return p.read_text() if p.exists() else None
    except OSError:
        return None


def cache_put(kind: str, key: str, data: str, ext: str = "txt") -> None:
    p = CACHE / kind / f"{key}.{ext}"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(data)


def html_to_plain(s: str) -> str:
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", _html.unescape(s)).strip()


def _parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    s = re.sub(r"\s+", " ", s.strip())
    s = re.sub(r"\s+(?:BST|GMT)$", lambda m: " +0100" if m.group(0).strip() == "BST" else " +0000", s)
    try:
        d = parsedate_to_datetime(s)
    except Exception:
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d


def _txt(el, path: str) -> str:
    x = el.find(path, _NS)
    return (x.text or "").strip() if x is not None and x.text else ""


def _clean_xml(xml_text: str) -> str:
    s = xml_text.lstrip("\ufeff").strip()
    # drop trailing junk after the closing root tag
    for tag in ("</rss>", "</feed>", "</rdf:RDF>"):
        i = s.rfind(tag)
        if i != -1:
            s = s[:i + len(tag)]
            break
    # strip control chars illegal in XML
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", s)


def _regex_items(s: str, outlet: str) -> list[Item]:
    """Last-resort item extraction when the XML will not parse at all."""
    def tag(block, name):
        m = re.search(rf"<{name}[^>]*>(.*?)</{name}>", block, re.S | re.I)
        if not m:
            return ""
        v = m.group(1).strip()
        c = re.match(r"<!\[CDATA\[(.*?)\]\]>$", v, re.S)
        return c.group(1) if c else _html.unescape(v)
    out = []
    for b in re.findall(r"<item[ >].*?</item>", s, re.S | re.I):
        out.append(Item(outlet=outlet, title=html_to_plain(tag(b, "title")), link=tag(b, "link") or tag(b, "guid"),
                        published=_parse_dt(tag(b, "pubDate") or tag(b, "dc:date")),
                        summary=html_to_plain(tag(b, "description")), body_html=tag(b, "content:encoded"),
                        categories=[html_to_plain(x) for x in re.findall(r"<category[^>]*>(.*?)</category>", b, re.S)]))
    return [i for i in out if i.title and i.link]


def parse_feed(xml_text: str, outlet: str) -> list[Item]:
    """RSS 2.0 or Atom -> Items. Tolerant: trailing junk stripped, lxml recover, regex fallback.
    Raises ValueError only when nothing can be recovered."""
    s = _clean_xml(xml_text)
    try:
        root = ET.fromstring(s.encode("utf-8"))
    except ET.ParseError as e:
        try:
            from lxml import etree as LE
            lroot = LE.fromstring(s.encode("utf-8"), LE.XMLParser(recover=True, huge_tree=True))
            root = ET.fromstring(LE.tostring(lroot)) if lroot is not None else None
        except Exception:
            root = None
        if root is None or next(root.iter("item"), None) is None and next(root.iter("{http://www.w3.org/2005/Atom}entry"), None) is None:
            its = _regex_items(s, outlet)
            if its:
                return its
            raise ValueError(f"invalid feed xml: {e}")
    items: list[Item] = []
    for it in root.iter("item"):
        items.append(Item(
            outlet=outlet, title=html_to_plain(_txt(it, "title")), link=_txt(it, "link") or _txt(it, "guid"),
            published=_parse_dt(_txt(it, "pubDate") or _txt(it, "dc:date") or _txt(it, "lastBuildDate")),
            summary=html_to_plain(_txt(it, "description")),
            body_html=_txt(it, "content:encoded"),
            categories=[(c.text or "").strip() for c in it.findall("category") if c.text]))
    for en in root.iter("{http://www.w3.org/2005/Atom}entry"):
        link = ""
        for l in en.findall("atom:link", _NS):
            if l.get("rel", "alternate") == "alternate":
                link = l.get("href", "")
                break
        c = en.find("atom:content", _NS)
        items.append(Item(
            outlet=outlet, title=html_to_plain(_txt(en, "atom:title")), link=link,
            published=_parse_dt(_txt(en, "atom:published") or _txt(en, "atom:updated")),
            summary=html_to_plain(_txt(en, "atom:summary")),
            body_html=(c.text or "") if c is not None else "",
            categories=[c2.get("term", "") for c2 in en.findall("atom:category", _NS)]))
    return [i for i in items if i.title and i.link]


def recent(items: list[Item], now: datetime, days: int) -> list[Item]:
    cut = now - timedelta(days=days)
    return [i for i in items if i.published is None or i.published >= cut]


# --- prefilter ------------------------------------------------------------------
FAMILY_RX = re.compile(
    r"\b(?:kids?|child(?:ren)?(?:'s)?|famil(?:y|ies)|toddlers?|babies|baby|half[- ]term|ages? \d+|aged? \d+|"
    r"\d+\s?\+|under[- ]?(?:5|fives?)|for families|puppets?|puppetry|panto(?:mime)?s?|grotto(?:es)?|"
    r"santa|father christmas|nativity|storytelling|story ?time|junior|teenagers?|little ones|"
    r"school holidays?|parents?)\b", re.I)
_RAVE_FAM = re.compile(r"\brave\b", re.I)
_SCI_KIDS = re.compile(r"\bscience\b", re.I)


def venue_aliases(names: list[str]) -> list[str]:
    """Lowercase venue names usable as substring cues (>=6 chars, not generic)."""
    out = set()
    for n in names:
        n = re.sub(r"\(.*?\)", "", n).strip().lower()
        if len(n) >= 6 and n not in {"london", "visit london family"}:
            out.add(n)
    return sorted(out)


def prefilter(item: Item, text: str, aliases: list[str]) -> tuple[bool, str]:
    """(keep, reason). Family cue in title/summary/categories, or >=2 cue hits in body, or a known
    family venue in title/summary (or named >=2x in body)."""
    head = f"{item.title}\n{item.summary}\n{' '.join(item.categories)}"
    m = FAMILY_RX.search(head)
    if m:
        return True, f"cue:{m.group(0).lower()}"
    hits = {x.group(0).lower() for x in FAMILY_RX.finditer(text)}
    if len(hits) >= 2 or (hits and len(FAMILY_RX.findall(text)) >= 3):
        return True, f"body-cues:{','.join(sorted(hits))[:40]}"
    hl, tl = head.lower(), text.lower()
    for a in aliases:
        if a in hl or tl.count(a) >= 2:
            return True, f"venue:{a}"
    return False, ""


# --- fetching -------------------------------------------------------------------
def make_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(headers={"User-Agent": UA, "Accept-Language": "en-GB,en;q=0.9"},
                             timeout=20.0, follow_redirects=True)


async def fetch_text(client: httpx.AsyncClient, url: str, kind: str, ttl_key: str = "") -> str | None:
    """GET with sha-keyed disk cache. ttl_key (e.g. date) is mixed into the key for self-expiring entries."""
    k = ckey(url, ttl_key)
    hit = cache_get(kind, k)
    if hit is not None:
        return hit
    try:
        r = await client.get(url)
        if r.status_code != 200:
            return None
    except Exception:
        return None
    cache_put(kind, k, r.text)
    return r.text


async def fetch_feed(client: httpx.AsyncClient, outlet: str, url: str, today: str) -> list[Item]:
    xml = await fetch_text(client, url, "feeds", ttl_key=today)
    if not xml:
        return []
    try:
        return parse_feed(xml, outlet)
    except ValueError:
        return []


_TRACK = re.compile(r"^(?:utm_.*|fbclid|gclid|mc_.*|_hsenc|_hsmi|igshid|ref|cmpid|mkt_tok)$", re.I)


def strip_tracking(u: str) -> str:
    try:
        p = urlsplit(u)
        q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not _TRACK.match(k)]
        return urlunsplit((p.scheme, p.netloc, p.path, urlencode(q), ""))
    except Exception:
        return u


_SKIP_HOSTS = re.compile(r"(?:facebook|twitter|x|instagram|pinterest|youtube|linkedin|tiktok|whatsapp)\.com$|t\.co$|wp\.com$|gravatar", re.I)


def html_to_text_links(html: str, base_url: str) -> tuple[str, list[tuple[str, str]]]:
    """Article HTML -> (text with '## ' headings, [(anchor, href)] deduped, tracking stripped)."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html or "", "html.parser")
    root = soup.find("article") or soup.find("main") or soup.body or soup
    for t in root.find_all(["script", "style", "nav", "header", "footer", "aside", "noscript", "iframe", "form", "figure"]):
        t.decompose()
    links, seen = [], set()
    for a in root.find_all("a", href=True):
        href = urljoin(base_url, a["href"].strip())
        if not href.startswith("http"):
            continue
        host = urlsplit(href).netloc.lower().removeprefix("www.")
        if _SKIP_HOSTS.search(host) or host == urlsplit(base_url).netloc.lower().removeprefix("www."):
            continue
        href = strip_tracking(href) if "vuelio" not in host else href
        txt = re.sub(r"\s+", " ", a.get_text(" ", strip=True))[:80]
        if href in seen or not txt:
            continue
        seen.add(href)
        links.append((txt, href))
    for h in root.find_all(re.compile(r"^h[1-4]$")):
        h.insert_before("\n## ")
        h.append("\n")
    for b in root.find_all(["p", "li", "br", "div"]):
        b.append("\n")
    text = root.get_text(" ")
    text = re.sub(r"[ \t\xa0]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text).strip()
    return text, links


async def item_text_links(client, item: Item) -> tuple[str, list[tuple[str, str]]]:
    """content:encoded when substantial, else fetch the article page."""
    if item.body_html:
        text, links = html_to_text_links(item.body_html, item.link)
        if len(text) >= 1500:
            return text, links
    stamp = item.published.isoformat() if item.published else ""
    html = await fetch_text(client, item.link, "articles", ttl_key=stamp)   # updated-in-place posts re-fetch
    if html:
        text, links = html_to_text_links(html, item.link)
        if len(text) > 300:
            return text, links
    if item.body_html:
        return html_to_text_links(item.body_html, item.link)
    return item.summary, []
