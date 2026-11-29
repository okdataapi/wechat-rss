#!/usr/bin/env python3
"""公众号转 RSS：读 accounts.txt 里的公众号，取每个号最新的文章，写成 RSS 2.0 和 Atom 订阅源。

不用扫码登录。数据来自 okdata（https://okdata.online）的公开接口，按次付费。配合 GitHub Actions 定时跑、
GitHub Pages 发布，就能在任何 RSS 阅读器里订阅公众号。Python 3.9+，只用标准库。Key 放在环境变量 OKDATA_API_KEY。

    python3 wechat_rss.py              # 按 accounts.txt 更新 docs/ 下的订阅源
    python3 wechat_rss.py --dry-run    # 只算这次最多花多少钱
    python3 wechat_rss.py --full       # 新文章顺便取全文（每篇多一次调用）

Turn WeChat Official Accounts into RSS / Atom feeds, no QR login.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import feeds
from okdata_client import SIGN_UP, SOURCE, ApiError, Okdata

SITE = f"https://okdata.online/zh/?src={SOURCE}"
GENERATOR = f"wechat-rss (okdata) {SITE}"
FATAL = ("unauthorized", "insufficient_balance", "budget_reached", "key_budget_exceeded")
Account = Tuple[str, Optional[str]]  # (name, id or None)


def use_utf8() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace" if stream is sys.stderr else "strict")


def log(message: str) -> None:
    print(message, file=sys.stderr)


# --- config and state ---------------------------------------------------------------------------

def parse_accounts(text: str) -> List[Account]:
    """One account per line: `名称` or `名称 = gh_xxx`. `#` starts a comment. Duplicate names are dropped."""
    seen, out = set(), []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        name, _, ident = (part.strip() for part in line.rpartition("=")) if "=" in line else (line, "", "")
        if not name:
            raise ValueError(f"accounts.txt 第 {number} 行没有公众号名称：{raw!r}")
        if ident and not re.fullmatch(r"[A-Za-z0-9_=+/-]{3,64}", ident):
            raise ValueError(f"accounts.txt 第 {number} 行的 ID 看着不对：{ident!r}")
        if name not in seen:
            seen.add(name)
            out.append((name, ident or None))
    return out


def load_state(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {"accounts": {}}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise SystemExit(f"{path} 不是合法的 JSON（{exc}），修好或删掉它再跑。")
    if not isinstance(state, dict) or not isinstance(state.get("accounts"), dict):
        raise SystemExit(f"{path} 的格式不对，删掉它会从头开始。")
    return state


def save_state(path: Path, state: Dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def slug(name: str, ident: Optional[str]) -> str:
    """ASCII file name for the feed: the account ID when it is safe, else a short hash of the name."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "", ident or "")
    return cleaned or "a-" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:10]


def is_due(entry: Dict[str, Any], now: datetime, min_hours: float) -> bool:
    checked = feeds.parse_time(entry.get("checked_at"))
    return checked is None or now - checked >= timedelta(hours=min_hours)


# --- fetching -----------------------------------------------------------------------------------

def resolve(ok: Okdata, name: str, entry: Dict[str, Any]) -> str:
    """Search once by name; the ID is kept in state.json so later runs never search again."""
    items = ok.call("wechat_mp.accounts.search", query=name, view="compact")["data"]["items"]
    if not items:
        raise ApiError("not_found", f"没有搜到叫「{name}」的公众号")
    exact = [a for a in items if str(a.get("name") or "").strip() == name]
    chosen = (exact or items)[0]
    entry.update(id=str(chosen["id"]), profile_url=feeds.safe_link(chosen.get("url")))
    note = "" if exact else "（没有同名的，用了第一个结果，不对的话在 accounts.txt 里写上 = ID）"
    log(f"「{name}」→ {chosen.get('name')}（{chosen['id']}）{note}。建议写进 accounts.txt：{name} = {chosen['id']}")
    return entry["id"]


def merge(old: List[Dict[str, Any]], new: List[Dict[str, Any]], keep: int) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Newest first, deduplicated by ID (or link), cut to `keep`. Returns (all kept, the ones not seen before)."""
    known = {a["key"] for a in old}
    by_key = {a["key"]: a for a in old}
    by_key.update({a["key"]: {**by_key.get(a["key"], {}), **a} for a in new})
    ordered = sorted(by_key.values(), key=lambda a: str(a.get("published_at") or ""), reverse=True)[:keep]
    return ordered, [a for a in ordered if a["key"] not in known]


def to_article(post: Dict[str, Any], account_name: str) -> Optional[Dict[str, Any]]:
    key = str(post.get("id") or post.get("url") or "").strip()
    if not key:
        return None
    return {"key": key, "id": post.get("id"), "url": feeds.safe_link(post.get("url")), "title": post.get("title"),
            "text": post.get("text") or "", "published_at": post.get("published_at"), "account_name": account_name}


def fetch_full(ok: Okdata, article: Dict[str, Any]) -> None:
    try:
        item = ok.call("wechat_mp.articles.get", url=article["url"])["data"]["item"] or {}
    except ApiError as err:
        if err.code in FATAL:
            raise
        log(f"  全文没取到（{err.code}，{charge_note(err)}）：{article.get('title')}")
        return
    if item.get("text"):
        article["full_text"] = item["text"]


def update_account(ok: Okdata, name: str, ident: Optional[str], entry: Dict[str, Any], args: argparse.Namespace,
                   now: datetime) -> int:
    account_id = ident or entry.get("id") or resolve(ok, name, entry)
    entry["id"] = account_id
    body = ok.call("wechat_mp.accounts.articles.list", id=account_id, view="compact")
    fresh = [a for a in (to_article(p, name) for p in body["data"]["items"]) if a]
    entry["articles"], added = merge(entry.get("articles", []), fresh, args.keep)
    entry["checked_at"] = now.isoformat()
    if args.full:
        for article in added:
            if article.get("url") and not article.get("full_text"):
                fetch_full(ok, article)
    log(f"「{name}」新文章 {len(added)} 篇，订阅源里共 {len(entry['articles'])} 篇。")
    return len(added)


def charge_note(err: ApiError) -> str:
    return "不扣费" if err.charged is False else "可能已扣费：请求到达了数据源，或上一次请求还在处理"


# --- output -------------------------------------------------------------------------------------

def feed_url(base: Optional[str], name: str) -> Optional[str]:
    return f"{base.rstrip('/')}/{name}" if base else None


def write_outputs(out: Path, accounts: List[Account], state: Dict[str, Any], base: Optional[str], now: datetime) -> None:
    rows, everything = [], []
    for name, ident in accounts:
        entry = state["accounts"].get(name) or {}
        articles = entry.get("articles", [])
        file = slug(name, ident or entry.get("id"))
        link = entry.get("profile_url") or feeds.account_page(articles) or SITE
        meta = dict(link=link, generator=GENERATOR, articles=articles, now=now)
        feeds.write_rss(out / "feeds" / f"{file}.xml", title=name, description=f"公众号「{name}」的最新文章",
                        self_url=feed_url(base, f"feeds/{file}.xml"), **meta)
        feeds.write_atom(out / "feeds" / f"{file}.atom", title=name, feed_id=f"urn:wechat-rss:{file}",
                         self_url=feed_url(base, f"feeds/{file}.atom"), **meta)
        rows.append((name, file, len(articles), entry.get("checked_at")))
        everything.extend(articles)
    everything.sort(key=lambda a: str(a.get("published_at") or ""), reverse=True)
    common = dict(link=base or SITE, generator=GENERATOR, articles=everything, now=now)
    feeds.write_rss(out / "all.xml", title="公众号合集", description="所有订阅公众号的最新文章",
                    self_url=feed_url(base, "all.xml"), **common)
    feeds.write_atom(out / "all.atom", title="公众号合集", feed_id="urn:wechat-rss:all",
                     self_url=feed_url(base, "all.atom"), **common)
    (out / "index.html").write_text(index_html(rows, now), encoding="utf-8")
    (out / ".nojekyll").write_text("", encoding="utf-8")


def index_html(rows: List[Tuple[str, str, int, Optional[str]]], now: datetime) -> str:
    def row(name: str, file: str, count: int, checked: Optional[str]) -> str:
        return (f"<tr><td>{html.escape(name)}</td><td><a href=\"feeds/{file}.xml\">RSS</a> · "
                f"<a href=\"feeds/{file}.atom\">Atom</a></td><td>{count}</td><td>{html.escape(checked or '还没取过')}</td></tr>")
    body = "\n".join(row(*r) for r in rows)
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>公众号 RSS</title>
<link rel="alternate" type="application/rss+xml" title="公众号合集" href="all.xml">
<style>body{{font:16px/1.6 system-ui,sans-serif;max-width:760px;margin:2rem auto;padding:0 16px;color:#222;background:#fff}}
table{{border-collapse:collapse;width:100%}}td,th{{border-bottom:1px solid #ddd;padding:.4rem;text-align:left}}
a{{color:#0a6}}</style></head><body>
<h1>公众号 RSS</h1>
<p>全部文章：<a href="all.xml">all.xml（RSS）</a> · <a href="all.atom">all.atom（Atom）</a>。把链接复制到 RSS 阅读器里订阅。</p>
<table><tr><th>公众号</th><th>订阅源</th><th>文章数</th><th>上次检查（UTC）</th></tr>
{body}
</table>
<p><small>更新于 {now:%Y-%m-%d %H:%M} UTC。数据经 <a href="{SITE}">okdata 社媒数据 API</a> 获取，用 wechat-rss 生成。</small></p>
</body></html>
"""


# --- main ---------------------------------------------------------------------------------------

def plan(prices: Dict[str, Decimal], accounts: List[Account], state: Dict[str, Any], due: List[Account],
         full: bool) -> Decimal:
    searches = sum(1 for name, ident in due if not ident and not (state["accounts"].get(name) or {}).get("id"))
    cost = prices["wechat_mp.accounts.articles.list"] * len(due) + prices["wechat_mp.accounts.search"] * searches
    if full:
        cost += prices["wechat_mp.articles.get"] * len(due) * 10  # at most one page of new articles each
    return cost


def run(args: argparse.Namespace, ok: Okdata) -> int:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    accounts = parse_accounts(Path(args.accounts).read_text(encoding="utf-8"))
    if not accounts:
        log(f"{args.accounts} 里还没有公众号，一行写一个名称。")
        return 2
    state_path = Path(args.state)
    state = load_state(state_path)
    due = [a for a in accounts if is_due(state["accounts"].get(a[0]) or {}, now, args.min_hours)]
    most = plan(ok.prices(), accounts, state, due, args.full)
    log(f"计划：{len(accounts)} 个公众号，这次要检查 {len(due)} 个（{args.min_hours} 小时内查过的跳过），最多花 ${most}。")
    if args.dry_run:
        return 0
    if due and not ok.key:
        log(f"缺少 OKDATA_API_KEY。先在 {SIGN_UP} 注册（注册送试用额度）拿 key。")
        return 2
    code = 0
    for name, ident in due:
        entry = state["accounts"].setdefault(name, {})
        try:
            update_account(ok, name, ident, entry, args, now)
        except ApiError as err:
            log(f"「{name}」没更新完：{err}（{charge_note(err)}）")
            code = 1
            if err.code in FATAL:
                log("停在这里，已经取到的内容照常写出。")
                break
        finally:
            save_state(state_path, state)  # what was paid for is kept even if a later call fails
    write_outputs(Path(args.out), accounts, state, args.base_url, now)
    log(f"订阅源已写到 {args.out}/。这次花费 ${ok.spent}。")
    return code


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    env = os.environ.get
    p = argparse.ArgumentParser(description="把公众号变成 RSS / Atom 订阅源（数据来自 okdata，按次付费）。")
    p.add_argument("--accounts", default="accounts.txt", help="公众号列表文件（默认 accounts.txt）")
    p.add_argument("--state", default="state.json", help="状态文件：已解析的 ID、上次检查时间、已存的文章")
    p.add_argument("--out", default="docs", help="订阅源写到哪个目录（默认 docs/，给 GitHub Pages 用）")
    p.add_argument("--base-url", default=env("FEED_BASE_URL") or None, help="订阅源的公开网址前缀，用来写 self 链接")
    p.add_argument("--full", action="store_true", default=env("FULL_TEXT", "").lower() in ("1", "true", "yes"),
                   help="新文章顺便取全文，每篇多一次调用 $0.02（也可以设环境变量 FULL_TEXT=1）")
    p.add_argument("--keep", type=int, default=int(env("KEEP", "50")), help="每个订阅源保留最近多少篇（默认 50）")
    p.add_argument("--min-hours", type=float, default=float(env("MIN_HOURS", "6")),
                   help="同一个号多少小时内不重复检查（默认 6）")
    p.add_argument("--budget", type=Decimal, default=Decimal(env("BUDGET", "1")), help="一次最多花多少美元（默认 1）")
    p.add_argument("--dry-run", action="store_true", help="只算钱，不调用")
    args = p.parse_args(argv)
    if args.keep < 1:
        p.error("--keep 至少是 1")
    return args


def main(argv: Optional[List[str]] = None) -> int:
    use_utf8()
    args = parse_args(argv)
    ok = Okdata(os.environ.get("OKDATA_API_KEY", "").strip() or None, budget=args.budget)
    try:
        return run(args, ok)
    except (ValueError, OSError) as exc:
        log(f"出错：{exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
