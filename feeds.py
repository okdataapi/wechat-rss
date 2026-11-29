"""RSS 2.0 and Atom 1.0 files from a list of articles, with xml.etree only.

Every text that goes into the XML is cleaned of characters XML 1.0 forbids, so a title with a stray control
character cannot make the whole feed unreadable.
"""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, quote, urlsplit

ATOM_NS = "http://www.w3.org/2005/Atom"
ET.register_namespace("atom", ATOM_NS)
_BAD_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿\ud800-\udfff]")
SUMMARY_CHARS = 200


def clean(value: Any) -> str:
    return _BAD_XML.sub("", "" if value is None else str(value))


def parse_time(value: Any) -> Optional[datetime]:
    """ISO 8601 from the API ("2026-11-29T09:19:57.000Z"); None when it is missing or not a date."""
    if not isinstance(value, str) or not value:
        return None
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def safe_link(url: Any) -> Optional[str]:
    """Only http(s) links reach a reader; anything else (javascript:, data:) is dropped."""
    text = clean(url).strip()
    return text if urlsplit(text).scheme in ("http", "https") else None


def account_page(articles: List[Dict[str, Any]]) -> Optional[str]:
    """The account's profile page, from the __biz in one of its article links."""
    for post in articles:
        biz = parse_qs(urlsplit(str(post.get("url") or "")).query).get("__biz")
        if biz:
            return f"https://mp.weixin.qq.com/mp/profile_ext?action=home&__biz={quote(biz[0], safe='')}"
    return None


def body_html(post: Dict[str, Any]) -> str:
    """Full text as paragraphs when we have it, else the summary, else nothing."""
    text = clean(post.get("full_text") or post.get("text") or "").strip()
    if not text:
        link = safe_link(post.get("url"))
        return f'<p><a href="{html.escape(link)}">阅读原文</a></p>' if link else ""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n|\n", text) if p.strip()]
    return "".join(f"<p>{html.escape(p)}</p>" for p in paragraphs)


def summary(post: Dict[str, Any]) -> str:
    text = re.sub(r"\s+", " ", clean(post.get("full_text") or post.get("text") or "")).strip()
    return text[:SUMMARY_CHARS] + ("…" if len(text) > SUMMARY_CHARS else "")


def _sub(parent: ET.Element, tag: str, text: Optional[str] = None, **attrs: str) -> ET.Element:
    el = ET.SubElement(parent, tag, {k: clean(v) for k, v in attrs.items()})
    if text is not None:
        el.text = clean(text)
    return el


def _write(root: ET.Element, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ET.indent(root)
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)


def _entry_id(post: Dict[str, Any]) -> str:
    return safe_link(post.get("url")) or f"urn:wechat-rss:{quote(clean(post.get('id')), safe='')}"


def write_rss(path: Path, *, title: str, link: str, description: str, self_url: Optional[str],
              generator: str, articles: List[Dict[str, Any]], now: datetime) -> None:
    rss = ET.Element("rss", {"version": "2.0"})
    channel = _sub(rss, "channel")
    _sub(channel, "title", title)
    _sub(channel, "link", link)
    _sub(channel, "description", description)
    _sub(channel, "language", "zh-cn")
    _sub(channel, "generator", generator)
    _sub(channel, "lastBuildDate", format_datetime(now))
    if self_url:
        _sub(channel, f"{{{ATOM_NS}}}link", href=self_url, rel="self", type="application/rss+xml")
    for post in articles:
        item = _sub(channel, "item")
        _sub(item, "title", post.get("title") or "(无标题)")
        if safe_link(post.get("url")):
            _sub(item, "link", safe_link(post.get("url")))
        _sub(item, "guid", _entry_id(post), isPermaLink="true" if safe_link(post.get("url")) else "false")
        when = parse_time(post.get("published_at"))
        if when:
            _sub(item, "pubDate", format_datetime(when))
        if post.get("account_name"):
            _sub(item, "category", post["account_name"])
        _sub(item, "description", body_html(post))
    _write(rss, path)


def write_atom(path: Path, *, title: str, link: str, feed_id: str, self_url: Optional[str],
               generator: str, articles: List[Dict[str, Any]], now: datetime) -> None:
    feed = ET.Element(f"{{{ATOM_NS}}}feed")
    _sub(feed, f"{{{ATOM_NS}}}title", title)
    _sub(feed, f"{{{ATOM_NS}}}id", feed_id)
    newest = max((parse_time(p.get("published_at")) for p in articles if parse_time(p.get("published_at"))), default=now)
    _sub(feed, f"{{{ATOM_NS}}}updated", newest.isoformat())
    _sub(feed, f"{{{ATOM_NS}}}link", href=link, rel="alternate")
    if self_url:
        _sub(feed, f"{{{ATOM_NS}}}link", href=self_url, rel="self")
    _sub(feed, f"{{{ATOM_NS}}}generator", generator)
    for post in articles:
        entry = _sub(feed, f"{{{ATOM_NS}}}entry")
        _sub(entry, f"{{{ATOM_NS}}}title", post.get("title") or "(无标题)")
        _sub(entry, f"{{{ATOM_NS}}}id", _entry_id(post))
        if safe_link(post.get("url")):
            _sub(entry, f"{{{ATOM_NS}}}link", href=safe_link(post.get("url")), rel="alternate")
        when = parse_time(post.get("published_at")) or now
        _sub(entry, f"{{{ATOM_NS}}}updated", when.isoformat())
        _sub(entry, f"{{{ATOM_NS}}}published", when.isoformat())
        author = _sub(entry, f"{{{ATOM_NS}}}author")
        _sub(author, f"{{{ATOM_NS}}}name", post.get("account_name") or title)
        if summary(post):
            _sub(entry, f"{{{ATOM_NS}}}summary", summary(post))
        content = body_html(post)
        if content:
            _sub(entry, f"{{{ATOM_NS}}}content", content, type="html")
    _write(feed, path)
