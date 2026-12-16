"""Lightweight live internet search for factual Q&A without API keys."""

from __future__ import annotations

import html
import re
from concurrent.futures import Future, ThreadPoolExecutor, wait
from typing import Optional
from urllib.parse import quote_plus

import requests

_HEADERS = {"User-Agent": "Mozilla/5.0 (Linux; OrangePi-AI-Assistant)"}
_POOL = ThreadPoolExecutor(max_workers=3, thread_name_prefix="websearch")
_SNIPPET_RE = re.compile(r'class="result__snippet"[^>]*>(.*?)</a>', re.S)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _fetch_ddg_instant(query: str) -> Optional[str]:
    try:
        r = requests.get(
            f"https://api.duckduckgo.com/?q={quote_plus(query)}&format=json&no_html=1&skip_disambig=1",
            headers=_HEADERS,
            timeout=5,
        )
        if r.ok:
            data = r.json()
            abstract = str(data.get("AbstractText") or "").strip()
            answer = str(data.get("Answer") or "").strip()
            if answer:
                return answer
            if abstract:
                return abstract
    except Exception:
        pass
    return None


def _fetch_wikipedia(query: str) -> Optional[str]:
    try:
        sr = requests.get(
            f"https://en.wikipedia.org/w/api.php?action=opensearch&search={quote_plus(query)}&limit=1&format=json",
            headers=_HEADERS,
            timeout=5,
        )
        if not sr.ok:
            return None
        titles = sr.json()[1]
        if not titles:
            return None
        title = quote_plus(titles[0].replace(" ", "_"))
        sum_r = requests.get(
            f"https://en.wikipedia.org/api/rest_v1/page/summary/{title}",
            headers=_HEADERS,
            timeout=5,
        )
        if sum_r.ok:
            extract = str(sum_r.json().get("extract") or "").strip()
            if extract:
                return extract[:600]
    except Exception:
        pass
    return None


def _fetch_ddg_web_snippets(query: str, max_items: int = 3) -> list[str]:
    try:
        r = requests.get(
            f"https://html.duckduckgo.com/html/?q={quote_plus(query)}",
            headers=_HEADERS,
            timeout=6,
        )
        if not r.ok:
            return []
        raw_snippets = _SNIPPET_RE.findall(r.text)
        out: list[str] = []
        for s in raw_snippets[:max_items]:
            clean = _TAG_RE.sub("", s)
            clean = html.unescape(_WS_RE.sub(" ", clean)).strip()
            if clean:
                out.append(clean)
        return out
    except Exception:
        return []


def submit_web_search(query: str) -> Future[Optional[str]]:
    """Run `search_web_text(query)` asynchronously on the shared web-search pool."""
    return _POOL.submit(search_web_text, query)


def search_web_text(query: str, max_wait_s: float = 3.2) -> Optional[str]:
    """Gather concise live web context for a user query within a bounded wait, or None if offline."""
    parts: list[str] = []
    f_instant = _POOL.submit(_fetch_ddg_instant, query)
    f_snippets = _POOL.submit(_fetch_ddg_web_snippets, query, 3)
    f_wiki = _POOL.submit(_fetch_wikipedia, query)
    done, not_done = wait([f_instant, f_snippets, f_wiki], timeout=max_wait_s)
    if f_instant in done:
        instant = f_instant.result()
        if instant:
            parts.append(instant)
    if f_snippets in done:
        parts.extend(f_snippets.result())
    if not parts and f_wiki in done:
        wiki = f_wiki.result()
        if wiki:
            parts.append(wiki)
    if not parts and not_done:
        wait(not_done, timeout=1.2)
        if f_instant.done():
            instant = f_instant.result()
            if instant:
                parts.append(instant)
        if f_snippets.done():
            parts.extend(f_snippets.result())
        if not parts and f_wiki.done():
            wiki = f_wiki.result()
            if wiki:
                parts.append(wiki)
    if not parts:
        return None
    joined = " | ".join(parts)
    return joined[:600]
