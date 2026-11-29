"""Runs wechat_rss.py against a local mock of the okdata API. No network, no real key."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stderr
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
os.environ["NO_PROXY"] = "*"  # keep requests on this machine even with a system proxy

import feeds  # noqa: E402
import okdata_client  # noqa: E402
import wechat_rss  # noqa: E402
from mock_okdata import TEST_KEY, MockOkdata, error, ok  # noqa: E402

PRICES = {"wechat_mp.accounts.search": "0.58", "wechat_mp.accounts.articles.list": "0.02", "wechat_mp.articles.get": "0.02"}
ATOM = "{http://www.w3.org/2005/Atom}"
BIZ = "https://mp.weixin.qq.com/s?__biz=MjM5MjAxNDM4MA%3D%3D&mid=1&idx=1&sn="


def article(i: int, **extra: object) -> dict:
    return {"id": f"a{i}", "url": f"{BIZ}a{i}", "type": "article", "title": f"第{i}篇", "text": "",
            "published_at": f"2026-11-{i:02d}T08:00:00.000Z", "author": {"id": "gh_x"}, **extra}


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.pages = {"gh_x": [article(1), article(2)], "gh_y": [article(5)]}
        self.serve()
        self.write_accounts("测试号 = gh_x\n")

    def serve(self, get=None, search=None) -> None:
        self.api = MockOkdata({
            "/v1/wechat_mp/accounts/articles/list": lambda q: (200, ok("list", items=self.pages.get(q["id"], []), amount="0.02")),
            "/v1/wechat_mp/articles/get": get or (lambda q: (200, ok("get", item={"text": f"全文 {q['url'][-2:]}\n\n第二段"}, amount="0.02"))),
            "/v1/wechat_mp/accounts/search": search or (lambda q: (200, ok("search", amount="0.116", items=[
                {"id": "gh_other", "name": "测试号的粉丝"}, {"id": "gh_y", "name": q["query"]}]))),
        }, prices=PRICES)
        okdata_client.API = self.api.url
        self.addCleanup(self.api.close)

    def write_accounts(self, text: str) -> None:
        (self.root / "accounts.txt").write_text(text, encoding="utf-8")

    def run_rss(self, *argv: str, key: str = TEST_KEY) -> tuple:
        os.environ["OKDATA_API_KEY"] = key
        err = io.StringIO()
        base = ["--accounts", str(self.root / "accounts.txt"), "--state", str(self.root / "state.json"),
                "--out", str(self.root / "docs"), "--base-url", "https://me.github.io/wechat-rss/"]
        with redirect_stderr(err):
            code = wechat_rss.main(base + list(argv))
        return code, err.getvalue()

    def state(self) -> dict:
        return json.loads((self.root / "state.json").read_text(encoding="utf-8"))

    def calls(self, suffix: str) -> int:
        return sum(r["path"].endswith(suffix) for r in self.api.paid())

    def all_xml_files(self) -> list:
        return sorted((self.root / "docs").rglob("*.xml")) + sorted((self.root / "docs").rglob("*.atom"))


class FeedTest(Base):
    def test_writes_rss_and_atom_per_account_and_all(self) -> None:
        code, log = self.run_rss()
        self.assertEqual(code, 0, log)
        docs = self.root / "docs"
        rss = ET.parse(docs / "feeds" / "gh_x.xml").getroot()
        self.assertEqual(rss.tag, "rss")
        items = rss.findall("channel/item")
        self.assertEqual([i.findtext("title") for i in items], ["第2篇", "第1篇"])
        self.assertEqual(items[0].findtext("pubDate"), "Mon, 02 Nov 2026 08:00:00 +0000")
        self.assertIn("profile_ext", rss.findtext("channel/link"))
        self_link = rss.find(f"channel/{ATOM}link").get("href")
        self.assertEqual(self_link, "https://me.github.io/wechat-rss/feeds/gh_x.xml")
        atom = ET.parse(docs / "feeds" / "gh_x.atom").getroot()
        self.assertEqual(len(atom.findall(f"{ATOM}entry")), 2)
        self.assertEqual(len(ET.parse(docs / "all.xml").getroot().findall("channel/item")), 2)
        self.assertTrue((docs / "index.html").exists() and (docs / ".nojekyll").exists())
        self.assertIn("src=gh-wechat-rss", (docs / "index.html").read_text(encoding="utf-8"))
        self.assertEqual(self.calls("/articles/get"), 0)  # full text is off by default
        self.assertIn("这次花费 $0.02", log)

    def test_articles_accumulate_and_keep_last_n(self) -> None:
        self.run_rss("--min-hours", "0")
        self.pages["gh_x"] = [article(3), article(2)]
        self.run_rss("--min-hours", "0", "--keep", "2")
        titles = [a["title"] for a in self.state()["accounts"]["测试号"]["articles"]]
        self.assertEqual(titles, ["第3篇", "第2篇"])
        self.pages["gh_x"] = [article(4)]
        self.run_rss("--min-hours", "0", "--keep", "5")
        titles = [a["title"] for a in self.state()["accounts"]["测试号"]["articles"]]
        self.assertEqual(titles, ["第4篇", "第3篇", "第2篇"])  # older ones stay after they leave page 1

    def test_recently_checked_accounts_are_not_fetched_again(self) -> None:
        self.run_rss()
        code, log = self.run_rss()
        self.assertEqual(code, 0, log)
        self.assertEqual(self.calls("/articles/list"), 1)
        self.assertIn("这次要检查 0 个", log)
        self.assertTrue((self.root / "docs" / "feeds" / "gh_x.xml").exists())

    def test_name_only_is_searched_once_and_exact_match_wins(self) -> None:
        self.write_accounts("另一个号\n")
        code, log = self.run_rss("--min-hours", "0")
        self.assertEqual(code, 0, log)
        self.assertEqual(self.state()["accounts"]["另一个号"]["id"], "gh_y")
        self.assertIn("另一个号 = gh_y", log)
        self.run_rss("--min-hours", "0")
        self.assertEqual(self.calls("/accounts/search"), 1)
        self.assertEqual(self.calls("/articles/list"), 2)

    def test_full_text_only_for_new_articles(self) -> None:
        code, log = self.run_rss("--full", "--min-hours", "0")
        self.assertEqual(code, 0, log)
        self.assertEqual(self.calls("/articles/get"), 2)
        rss = ET.parse(self.root / "docs" / "feeds" / "gh_x.xml").getroot()
        self.assertEqual(rss.find("channel/item").findtext("description"), "<p>全文 a2</p><p>第二段</p>")
        self.pages["gh_x"] = [article(3), article(2), article(1)]
        self.run_rss("--full", "--min-hours", "0")
        self.assertEqual(self.calls("/articles/get"), 3)
        kept = {a["key"]: a.get("full_text") for a in self.state()["accounts"]["测试号"]["articles"]}
        self.assertEqual(kept["a1"], "全文 a1\n\n第二段")  # an old article keeps its text after a re-list

    def test_full_text_env_flag(self) -> None:
        os.environ["FULL_TEXT"] = "1"
        self.addCleanup(os.environ.pop, "FULL_TEXT")
        self.run_rss()
        self.assertEqual(self.calls("/articles/get"), 2)

    def test_failed_full_text_is_not_fatal(self) -> None:
        self.serve(get=lambda q: (404, error("not_found")))
        code, log = self.run_rss("--full")
        self.assertEqual(code, 0, log)
        self.assertIn("全文没取到（not_found", log)

    def test_dry_run_costs_and_calls_nothing(self) -> None:
        self.write_accounts("测试号 = gh_x\n只有名字\n")
        code, log = self.run_rss("--dry-run", "--full", key="")
        self.assertEqual(code, 0)
        self.assertIn("最多花 $1.02", log)  # 2 lists + 1 search + 20 articles
        self.assertEqual(self.api.paid(), [])

    def test_budget_stop_still_writes_feeds_and_state(self) -> None:
        self.write_accounts("测试号 = gh_x\n第二个 = gh_y\n")
        code, log = self.run_rss("--full", "--budget", "0.04")
        self.assertEqual(code, 1)
        self.assertIn("budget_reached", log)
        self.assertEqual(len(self.state()["accounts"]["测试号"]["articles"]), 2)
        self.assertNotIn("checked_at", self.state()["accounts"].get("第二个", {}))
        for path in self.all_xml_files():
            ET.parse(path)

    def test_empty_balance_stops_the_run(self) -> None:
        self.write_accounts("测试号 = gh_x\n第二个 = gh_y\n")
        self.api.routes["/v1/wechat_mp/accounts/articles/list"] = lambda q: (402, error("insufficient_balance"))
        code, log = self.run_rss()
        self.assertEqual(code, 1)
        self.assertEqual(self.calls("/articles/list"), 1)
        self.assertIn("未计费", log)

    def test_one_failing_account_does_not_block_the_others(self) -> None:
        self.write_accounts("坏号 = gh_bad\n测试号 = gh_x\n")
        lister = self.api.routes["/v1/wechat_mp/accounts/articles/list"]
        self.api.routes["/v1/wechat_mp/accounts/articles/list"] = (
            lambda q: (404, error("not_found")) if q["id"] == "gh_bad" else lister(q))
        code, log = self.run_rss()
        self.assertEqual(code, 1)
        self.assertEqual(len(self.state()["accounts"]["测试号"]["articles"]), 2)

    def test_missing_key_points_to_sign_up(self) -> None:
        code, log = self.run_rss(key="")
        self.assertEqual(code, 2)
        self.assertIn("src=gh-wechat-rss", log)
        self.assertIn("注册送试用额度", log)


class HostileDataTest(Base):
    def test_control_characters_and_markup_stay_well_formed(self) -> None:
        self.pages["gh_x"] = [article(1, title="坏\x00标\x1f题 <b>&</b>", text="摘要\x08 <script>x</script>"),
                              article(2, url="javascript:alert(1)", published_at="../../not-a-date")]
        code, log = self.run_rss()
        self.assertEqual(code, 0, log)
        for path in self.all_xml_files():
            ET.parse(path)  # raises if not well-formed
        rss = ET.parse(self.root / "docs" / "feeds" / "gh_x.xml").getroot()
        titles = {i.findtext("title"): i for i in rss.findall("channel/item")}
        self.assertIn("坏标题 <b>&</b>", titles)
        self.assertIn("&lt;script&gt;", titles["坏标题 <b>&</b>"].findtext("description"))
        self.assertNotIn("javascript:", (self.root / "docs" / "feeds" / "gh_x.xml").read_text(encoding="utf-8"))

    def test_html_index_escapes_account_names(self) -> None:
        self.write_accounts("<img src=x onerror=alert(1)> = gh_x\n")
        self.run_rss()
        page = (self.root / "docs" / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("<img", page)

    def test_odd_ids_make_safe_file_names(self) -> None:
        self.assertEqual(wechat_rss.slug("x", "MzA5NTI3MjIwMA=="), "MzA5NTI3MjIwMA")
        self.assertTrue(wechat_rss.slug("名字", "../..").startswith("a-"))


class ConfigTest(unittest.TestCase):
    def test_parse_accounts(self) -> None:
        text = "# 注释\n人民日报 = gh_363b924965e9\n\n36氪  # 只有名字\n人民日报\n"
        self.assertEqual(wechat_rss.parse_accounts(text), [("人民日报", "gh_363b924965e9"), ("36氪", None)])

    def test_bad_id_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            wechat_rss.parse_accounts("号 = gh_x; rm -rf /\n")

    def test_parse_time(self) -> None:
        self.assertEqual(feeds.parse_time("2026-11-29T09:19:57.000Z").isoformat(), "2026-11-29T09:19:57+00:00")
        self.assertIsNone(feeds.parse_time("not a date"))


if __name__ == "__main__":
    unittest.main()
