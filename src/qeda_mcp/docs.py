"""Qeda's public documentation, for the search_docs and read_doc tools.

The index is https://qeda.io/llms.txt: every guide, comparison and docs
section with a one-line description, in English and French. It is fetched
once and cached for an hour. Pages are read as plain text, from Qeda's own
hosts only (no other site can be fetched through this server).
"""
from __future__ import annotations

import html
import re
import time
import unicodedata
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import httpx

INDEX_URL = "https://qeda.io/llms.txt"
ALLOWED_HOSTS = {"qeda.io", "www.qeda.io", "docs.qeda.io"}
CACHE_SECONDS = 3600
MAX_PAGE_CHARS = 12_000
MAX_LINKS = 40

_ENTRY = re.compile(r"^-\s*\[(?P<title>[^\]]+)\]\((?P<url>[^)\s]+)\)\s*:?\s*(?P<desc>.*)$")
_WORD = re.compile(r"[a-z0-9]+")
_STOP = {"the", "a", "an", "to", "of", "on", "in", "and", "or", "for", "with", "how", "do", "i", "my", "is", "qeda",
         "le", "la", "les", "un", "une", "des", "de", "du", "et", "ou", "pour", "avec", "sur", "comment", "mon", "ma",
         "en", "est", "je"}


@dataclass
class DocEntry:
    section: str
    title: str
    url: str
    description: str


def _fold(text: str) -> str:
    """Lower case, accents removed: "Déployer" matches "deployer"."""
    text = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in text if not unicodedata.combining(c))


def _words(text: str) -> list[str]:
    return [w for w in _WORD.findall(_fold(text)) if w not in _STOP]


def parse_index(text: str) -> list[DocEntry]:
    entries, section = [], ""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("## "):
            section = line[3:].strip()
            continue
        m = _ENTRY.match(line)
        if m:
            entries.append(DocEntry(section, m["title"].strip(), m["url"].strip(), m["desc"].strip()))
    return entries


def search(entries: list[DocEntry], query: str, limit: int = 5) -> list[DocEntry]:
    """Keyword ranking: a word in the title counts three times, in the section
    twice, in the description once; a word's prefix also matches
    ("deploy" finds "deployment")."""
    terms = _words(query)
    if not terms:
        return []
    scored = []
    for e in entries:
        title, section, desc = _words(e.title), _words(e.section), _words(e.description)
        score = 0
        for t in terms:
            hit = lambda ws: any(w == t or (len(t) >= 4 and w.startswith(t)) for w in ws)  # noqa: E731
            score += 3 * hit(title) + 2 * hit(section) + hit(desc)
        if score:
            scored.append((score, e))
    scored.sort(key=lambda x: -x[0])
    return [e for _, e in scored[:limit]]


def is_allowed(url: str) -> bool:
    u = urlsplit(url)
    return u.scheme == "https" and (u.hostname or "").lower() in ALLOWED_HOSTS


def page_text(raw_html: str, base_url: str) -> tuple[str, str, list[tuple[str, str]]]:
    """(title, text, links to other Qeda pages) from a page's HTML."""
    title_m = re.search(r"<title[^>]*>(.*?)</title>", raw_html, re.S | re.I)
    title = html.unescape(title_m.group(1)).strip() if title_m else ""
    body_m = re.search(r"<body\b.*?</body>", raw_html, re.S | re.I)
    body = body_m.group(0) if body_m else raw_html
    body = re.sub(r"<(script|style|svg|noscript)\b[^>]*>.*?</\1>", " ", body, flags=re.S | re.I)
    links, seen = [], set()
    for href, label in re.findall(r'<a\b[^>]*href="([^"#]+)"[^>]*>(.*?)</a>', body, re.S | re.I):
        url = urljoin(base_url, html.unescape(href))
        text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", label))).strip()
        if is_allowed(url) and text and url not in seen and url.rstrip("/") != base_url.rstrip("/"):
            seen.add(url)
            links.append((text, url))
    body = re.sub(r"<(nav|header|footer)\b[^>]*>.*?</\1>", " ", body, flags=re.S | re.I)
    body = re.sub(r"</(p|h[1-6]|li|tr|pre|div|section)>|<br\s*/?>", "\n", body, flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", " ", body))
    text = "\n".join(re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines())
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return title, text, links[:MAX_LINKS]


class DocsClient:
    def __init__(self, index_url: str = INDEX_URL, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._index_url = index_url
        self._transport = transport
        self._cache: tuple[float, list[DocEntry]] | None = None

    async def _get(self, url: str) -> httpx.Response:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True, transport=self._transport,
                                     headers={"User-Agent": "qeda-mcp"}) as http:
            return await http.get(url)

    async def entries(self) -> list[DocEntry]:
        now = time.monotonic()
        if self._cache and self._cache[0] > now:
            return self._cache[1]
        r = await self._get(self._index_url)
        r.raise_for_status()
        entries = parse_index(r.text)
        self._cache = (now + CACHE_SECONDS, entries)
        return entries

    async def read(self, url: str) -> tuple[str, str, list[tuple[str, str]]]:
        r = await self._get(url)
        if not is_allowed(str(r.url)):   # a redirect off Qeda's hosts is not followed through
            raise ValueError("The page redirected outside Qeda's sites.")
        r.raise_for_status()
        return page_text(r.text, str(r.url))
