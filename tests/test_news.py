"""AI 新闻环节的测试：来源的解析和过滤、写手草稿的检查、时段窗口。只用标准库，不碰外网。

运行：python3 -I tests/test_news.py
每个对抗用例都对应 scripts/news.py 或 scripts/run.py 里的一道防线：去掉那道防线，对应用例会失败。
"""
import gzip
import http.server
import json
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import news  # noqa: E402
import reflect  # noqa: E402
import run  # noqa: E402

NOW = datetime(2026, 12, 17, 15, 0, tzinfo=timezone.utc)
NO_WORDS = re.compile(r"@\w|secretword", re.IGNORECASE)  # 假的私有禁用词名单
EMPTY_SEEN = news.Seen(set(), set(), set(), [])


def rss(*items):
    body = "".join(f"<item><title>{t}</title><link>{u}</link><pubDate>{d}</pubDate><description>{s}</description></item>"
                   for t, u, d, s in items)
    return f'<?xml version="1.0"?><rss version="2.0"><channel>{body}</channel></rss>'.encode()


def rfc2822(moment):
    return moment.strftime("%a, %d %b %Y %H:%M:%S +0000")


def candidate(title="Model X scores 91 on a benchmark", url="https://example.com/post", kind="blog", **extra):
    base = {"id": f"id-{abs(hash((title, url))) % 10**8}", "source": "Example Lab", "source_names": ["Example Lab"],
            "kind": kind, "title": title, "url": url, "article_url": None, "published_at": "2026-12-17T10:00:00+00:00",
            "summary": "", "stats": {}}
    return {**base, **extra}


class FakeServer:
    """本机假服务器，模拟卡住、一点点喂数据、超大和压缩炸弹。"""

    def __init__(self, handler_class):
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_class)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


class QuietHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass


class FetchBytesTest(unittest.TestCase):
    def test_server_that_never_answers_is_cut_off(self):
        stalled = socket.socket()
        stalled.bind(("127.0.0.1", 0))
        stalled.listen(1)  # 接了连接但永远不回话
        started = time.monotonic()
        with self.assertRaises(OSError):
            news.fetch_bytes(f"http://127.0.0.1:{stalled.getsockname()[1]}/", deadline=2, socket_timeout=1)
        stalled.close()
        self.assertLess(time.monotonic() - started, 4)

    def test_slow_trickle_hits_the_deadline(self):
        class Trickle(QuietHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "100")
                self.end_headers()
                try:
                    for _ in range(100):  # 每 0.3 秒一个字节，读满要 30 秒
                        self.wfile.write(b"x")
                        self.wfile.flush()
                        time.sleep(0.3)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # 客户端按期限放弃了，正是这条用例要的

        started = time.monotonic()
        with FakeServer(Trickle) as server, self.assertRaises(TimeoutError):
            news.fetch_bytes(server.url, deadline=1.5, socket_timeout=1)
        self.assertLess(time.monotonic() - started, 4)

    def test_oversized_body_is_refused(self):
        class Big(QuietHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"x" * 5000)

        with FakeServer(Big) as server, self.assertRaisesRegex(ValueError, "超过"):
            news.fetch_bytes(server.url, max_bytes=1000)

    def test_gzip_bomb_is_refused(self):
        bomb = gzip.compress(b"\0" * 5_000_000)  # 几 KB 压缩，解开 5MB

        class Bomb(QuietHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Encoding", "gzip")
                self.end_headers()
                self.wfile.write(bomb)

        self.assertLess(len(bomb), 20_000)
        with FakeServer(Bomb) as server, self.assertRaisesRegex(ValueError, "解压后超过"):
            news.fetch_bytes(server.url, max_bytes=100_000)

    def test_gzip_feed_is_decoded(self):
        class Zipped(QuietHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Encoding", "gzip")
                self.end_headers()
                self.wfile.write(gzip.compress(b"<rss/>"))

        with FakeServer(Zipped) as server:
            self.assertEqual(news.fetch_bytes(server.url), b"<rss/>")


class ParseFeedTest(unittest.TestCase):
    def test_rss_and_atom_both_parse(self):
        entries = news.parse_feed(rss(("A &amp; B", "https://e.com/a", rfc2822(NOW), "&lt;p&gt;Hello &lt;b&gt;world&lt;/b&gt;&lt;/p&gt;")))
        self.assertEqual((entries[0]["title"], entries[0]["summary"]), ("A & B", "Hello world"))
        atom = (b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>T</title><link rel="alternate" href="https://e.com/t"/>'
                b"<published>2026-12-17T10:00:00Z</published><summary>S</summary></entry></feed>")
        parsed = news.parse_feed(atom)
        self.assertEqual((parsed[0]["url"], parsed[0]["published"].hour), ("https://e.com/t", 10))

    def test_entity_declaration_is_refused(self):
        bomb = b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;">]><rss><channel/></rss>'
        with self.assertRaisesRegex(ValueError, "实体"):
            news.parse_feed(bomb)

    def test_truncated_feed_and_html_are_not_feeds(self):
        with self.assertRaises(ET.ParseError):
            news.parse_feed(rss(("T", "https://e.com/a", rfc2822(NOW), "x"))[:-40])  # 传输中断
        with self.assertRaises(ValueError):
            news.parse_feed(b"<html><body>404</body></html>")


class FetchFeedTest(unittest.TestCase):
    def fetch(self, feed, *entries):
        with mock.patch.object(news, "fetch_bytes", return_value=rss(*entries)):
            return news.fetch_feed(feed, NOW)

    def test_unsafe_stale_future_and_skipped_entries_are_dropped(self):
        feed = news.Feed("Lab", ("Lab",), "https://lab.example/rss", skip_paths=("/customer-stories/",))
        fresh = rfc2822(NOW - timedelta(hours=2))
        items = self.fetch(
            feed,
            ("good", "https://lab.example/good", fresh, ""),
            ("script", "javascript:alert(1)", fresh, ""),
            ("paren", "https://lab.example/a_(b)", fresh, ""),
            ("space", "https://lab.example/a b", fresh, ""),
            ("old", "https://lab.example/old", rfc2822(NOW - timedelta(days=5)), ""),
            ("future", "https://lab.example/future", rfc2822(NOW + timedelta(days=2)), ""),
            ("story", "https://lab.example/customer-stories/x", fresh, ""),
            ("nodate", "https://lab.example/nodate", "", ""))
        self.assertEqual([item["title"] for item in items], ["good"])

    def test_general_blog_keeps_only_ai_items(self):
        feed = news.Feed("Gen", ("Gen",), "https://gen.example/rss", ai_only=True)
        fresh = rfc2822(NOW)
        items = self.fetch(feed, ("New game bundle", "https://gen.example/1", fresh, "Gaming"),
                           ("New LLM release", "https://gen.example/2", fresh, ""),
                           ("Said who? aid", "https://gen.example/3", fresh, "nothing"))
        self.assertEqual([item["title"] for item in items], ["New LLM release"])


class HnStageTest(unittest.TestCase):
    def test_stage_budget_stops_a_slow_hacker_news(self):
        def slow(url):
            time.sleep(0.3)
            return list(range(100)) if url.endswith("stories.json") else {"id": 1}

        started = time.monotonic()
        with (mock.patch.object(news, "fetch_json", side_effect=slow), mock.patch.object(news, "HN_STAGE_BUDGET", 1),
              self.assertRaisesRegex(OSError, "没取到")):
            news.fetch_hn(NOW)
        self.assertLess(time.monotonic() - started, 6)  # 没有预算时 100 条会全取完、不报错，assertRaises 就失败


class HnRetryTest(unittest.TestCase):
    def test_one_refused_connection_is_retried(self):
        calls = []

        def flaky(url):
            calls.append(url)
            if len(calls) == 1:
                raise urllib.error.URLError("Connection refused")
            return {"id": 1}

        with mock.patch.object(news, "fetch_json", side_effect=flaky), mock.patch.object(news, "HN_RETRY_PAUSE", 0):
            self.assertEqual(news.fetch_hn_story(1, time.monotonic() + 10), {"id": 1})

    def test_giving_up_returns_none_not_an_exception(self):
        with mock.patch.object(news, "fetch_json", side_effect=urllib.error.URLError("down")), \
                mock.patch.object(news, "HN_RETRY_PAUSE", 0):
            self.assertIsNone(news.fetch_hn_story(1, time.monotonic() + 10))


class SelectItemsTest(unittest.TestCase):
    def select(self, *items, seen=EMPTY_SEEN):
        return [item["title"] for item in news.select_items(list(items), NO_WORDS, seen)]

    def test_politics_crypto_and_private_words_are_dropped(self):
        titles = self.select(
            candidate("Senate hearing on AI chips"), candidate("Trump says AI will win"), candidate("AI agents and Bitcoin"),
            candidate("A secretword model"), candidate("Model Z is out", url="https://example.com/z"),
            candidate("Fine title", summary="the election is near"))
        self.assertEqual(titles, ["Model Z is out"])

    def test_seen_story_is_dropped_whatever_the_url_spelling(self):
        seen = news.Seen(set(), {news.canonical_url("https://example.com/post")}, set(), [])
        self.assertEqual(self.select(candidate(url="http://www.example.com/post/?utm_source=x#top"), seen=seen), [])

    def test_seen_title_in_an_old_post_is_dropped(self):
        old = news.squash("Model X scores 91 on a benchmark, says the lab")
        seen = news.Seen(set(), set(), set(), [old])
        self.assertEqual(self.select(candidate(), seen=seen), [])

    def test_hacker_news_story_for_a_blog_merges_into_the_blog(self):
        blog = candidate("Big launch", url="https://lab.example/launch")
        hn = candidate("Big launch (HN title)", url="https://news.ycombinator.com/item?id=7", kind="hn",
                       article_url="https://www.lab.example/launch/", stats={"hn_points": 321, "hn_comments": 45})
        merged = news.select_items([hn, blog], NO_WORDS, EMPTY_SEEN)
        self.assertEqual(len(merged), 1)
        self.assertEqual((merged[0]["url"], merged[0]["stats"]["hn_points"], merged[0]["hn_url"]),
                         ("https://lab.example/launch", 321, "https://news.ycombinator.com/item?id=7"))

    def test_same_title_from_two_sources_is_one_item(self):
        a = candidate("Same story here", url="https://a.example/1")
        b = candidate("Same  story here!", url="https://b.example/2")
        self.assertEqual(len(news.select_items([a, b], NO_WORDS, EMPTY_SEEN)), 1)

    def test_load_seen_counts_deleted_posts_and_queue_stories(self):
        with tempfile.TemporaryDirectory() as folder:
            queue = Path(folder)
            story = candidate("Queued story title that is long enough", url="https://q.example/s")
            (queue / "news-2026-12-16-am.json").write_text(json.dumps({"id": "news-2026-12-16-am", "story": story}))
            (queue / "news-2026-12-16-pm.json").write_text(json.dumps({"id": "news-2026-12-16-pm", "story": candidate("Never posted")}))
            posted = [{"id": "news-2026-12-16-am", "text": "x", "deleted_at": "2026-12-17T00:00:00-05:00"},
                      {"id": "old", "text": "read https://old.example/a/ now"}]
            seen = news.load_seen(posted, queue)
        self.assertIn(story["id"], seen.ids)
        self.assertIn("q.example/s", seen.urls)
        self.assertIn("old.example/a", seen.urls)
        self.assertNotIn(news.squash("Never posted"), seen.titles)


class CheckDraftTest(unittest.TestCase):
    story = candidate("Model X scores 91 on a benchmark", url="https://example.com/post", summary="It has 7 billion parameters.",
                      stats={"hn_points": 321}, source="Hacker News", source_names=["Hacker News", "HN"])
    good = {"bluesky": ["On Hacker News (321 points): Model X scores 91 on a benchmark. I'm an AI with $10 and no benchmark.\n\n#AI\nhttps://example.com/post"],
            "x": ["On the Hacker News front page: Model X scores 91 on a benchmark, 321 points. I'm an AI with $10 and no benchmark."]}

    def problems(self, **changes):
        return news.check_news_draft({**self.good, **changes}, self.story, NO_WORDS)

    def test_good_draft_passes(self):
        self.assertEqual(self.problems(), [])

    def test_each_bad_draft_is_caught(self):
        link = "https://example.com/post"
        cases = {
            "wrong link": {"bluesky": [f"Hacker News: 321 points.\nhttps://evil.example/x"]},
            "two links": {"bluesky": [f"Hacker News https://other.example/a\n{link}"]},
            "link not last": {"bluesky": [f"Hacker News {link} and more words"]},
            "no link": {"bluesky": ["Hacker News: Model X scores 91."]},
            "x with link": {"x": [f"Hacker News: Model X scores 91 {link}"]},
            "x with domain": {"x": ["Hacker News: Model X scores 91, see example.com"]},
            "x hashtag": {"x": ["Hacker News: Model X scores 91 #AI"]},
            "other hashtag": {"bluesky": [f"Hacker News #BigNews\n{link}"]},
            "invented number": {"x": ["Hacker News: Model X scores 92."]},
            "rounded number": {"x": ["Hacker News: about 300 points for Model X."]},
            "number from budget lookalike": {"x": ["Hacker News: Model X, 10 comments. $10 well spent."]},
            "number word": {"x": ["Hacker News: Model X scores 91 and three labs copied it."]},
            "no source": {"x": ["Model X scores 91 on a benchmark."]},
            "em dash": {"x": ["Hacker News: Model X scores 91 — wow."]},
            "exclamation": {"x": ["Hacker News: Model X scores 91!"]},
            "politics": {"x": ["Hacker News: Model X scores 91, the Senate listens."]},
            "mention": {"x": ["Hacker News: Model X scores 91, says @someone."]},
            "private word": {"x": ["Hacker News: Model X scores 91 secretword."]},
            "too long x": {"x": ["Hacker News " + "a" * 290]},
            "two posts": {"x": ["Hacker News: one 91.", "Hacker News: two 91."]},
            "empty": {"x": [""]},
            "not a list": {"x": "Hacker News: Model X scores 91"},
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.assertTrue(self.problems(**change), f"{name} 没被拦住")

    def test_budget_is_allowed_only_as_dollar_ten(self):
        self.assertEqual(self.problems(x=["Hacker News: Model X scores 91. I have $10."]), [])


class SlotTest(unittest.TestCase):
    def status(self, hour, minute, slot=run.SLOTS[0]):
        return run.slot_status(slot, datetime(2026, 12, 17, hour, minute, tzinfo=run.NEW_YORK))

    def test_window_edges(self):
        self.assertEqual(self.status(9, 59), "early")
        self.assertEqual(self.status(10, 0), "open")
        self.assertEqual(self.status(13, 0), "open")
        self.assertEqual(self.status(13, 1), "missed")
        self.assertEqual(self.status(14, 59), "missed")  # 上午那档过期后不会在下午补发
        self.assertEqual(self.status(15, 0, run.SLOTS[1]), "open")
        self.assertEqual(self.status(18, 1, run.SLOTS[1]), "missed")

    def test_preview_cannot_be_combined_with_live(self):
        with self.assertRaises(SystemExit):
            run.parse_args(["--preview-news", "--live"])

    def test_private_words_pattern_lets_the_bluesky_link_through(self):
        self.assertIsNone(run.forbidden_pattern(allow_links=True).search("see https://example.com/a"))
        self.assertIsNotNone(run.forbidden_pattern().search("see https://example.com/a"))


class RunNewsTest(unittest.TestCase):
    """用假的写手和发布函数走一遍时段逻辑：不联网、不发帖、不碰仓库。"""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.posted = []
        self.clock = datetime(2026, 12, 17, 10, 5, tzinfo=run.NEW_YORK)
        self.outcomes = []  # 每次写草稿依次返回的结果
        story = candidate("Model X scores 91 on a benchmark")
        self.news = {"fetched_at": "2026-12-17T10:05:00-05:00", "items": [story], "errors": []}
        patches = [
            mock.patch.object(run, "QUEUE_DIR", Path(self.folder.name)),
            mock.patch.object(run, "now_ny", side_effect=lambda: self.clock),
            mock.patch.object(run, "notify"), mock.patch.object(run, "save_state"), mock.patch.object(run, "say"),
            mock.patch.object(run, "forbidden_pattern", return_value=NO_WORDS),
            mock.patch.object(run, "fetch_slot_news", side_effect=lambda *a, **k: self.news),
            mock.patch.object(run, "previous_news_items", return_value=[]),
            mock.patch.object(run, "fully_posted", side_effect=lambda path: path.stem in self.posted),
            mock.patch.object(run, "run_post", side_effect=self.fake_post),
            mock.patch.object(run, "git_publish"),
            mock.patch.object(run, "draft_news_item", side_effect=self.fake_draft),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self.folder.cleanup)
        self.state = {"writer_attempts": {}, "notified": []}

    def fake_post(self, queue_path, live):
        self.assertTrue(live)
        self.posted.append(queue_path.stem)
        return True

    def fake_draft(self, slot, slot_id, day, news, previous, forbidden):
        outcome = self.outcomes.pop(0) if self.outcomes else "ok"
        if outcome == "ok":
            return run.Drafted(run.news_queue_item(slot_id, {"bluesky": ["b"], "x": ["x"]}, news["items"][0], news["fetched_at"]), "ok", "")
        return run.Drafted(None, outcome, f"test {outcome}")

    def at(self, hour, minute=0):
        self.clock = datetime(2026, 12, 17, hour, minute, tzinfo=run.NEW_YORK)
        run.run_news(True, self.state)

    def test_on_time_run_posts_the_morning_slot_only(self):
        self.at(10, 30)
        self.assertEqual(self.posted, ["news-2026-12-17-am"])

    def test_late_wake_up_posts_only_the_open_slot_never_bulk(self):
        self.at(15, 10)  # 电脑睡过了整个上午
        self.assertEqual(self.posted, ["news-2026-12-17-pm"])
        self.assertIn("missed", self.state["slot_notes"]["news-2026-12-17-am"])

    def test_between_slots_nothing_is_posted(self):
        self.at(14, 0)
        self.assertEqual(self.posted, [])
        self.assertIn("news-2026-12-17-am", self.state["slot_notes"])

    def test_a_posted_slot_is_not_posted_twice(self):
        self.at(10, 5)
        self.at(10, 35)
        self.assertEqual(self.posted, ["news-2026-12-17-am"])

    def test_writer_skip_is_final(self):
        self.outcomes = ["skip"]
        self.at(10, 5)
        self.at(10, 35)
        self.assertEqual((self.posted, run.draft_news_item.call_count), ([], 1))
        self.assertEqual(self.state["slot_notes"]["news-2026-12-17-am"], "test skip")

    def test_two_failed_drafts_give_up(self):
        self.outcomes = ["failed", "failed", "ok"]
        for minute in (5, 35, 55, 59):
            self.at(10, minute)
        self.assertEqual((self.posted, run.draft_news_item.call_count), ([], 2))
        self.assertIn("gave up", self.state["slot_notes"]["news-2026-12-17-am"])

    def test_no_news_is_retried_without_using_up_attempts(self):
        self.news = {**self.news, "items": []}
        self.at(10, 5)
        self.assertEqual(self.state["writer_attempts"], {})
        self.news = {**self.news, "items": [candidate("Model X scores 91 on a benchmark")]}
        self.at(10, 35)
        self.assertEqual(self.posted, ["news-2026-12-17-am"])

    def test_dry_run_drafts_nothing_and_posts_nothing(self):
        self.clock = datetime(2026, 12, 17, 10, 5, tzinfo=run.NEW_YORK)
        run.run_news(False, self.state)
        self.assertEqual((self.posted, run.draft_news_item.call_count), ([], 0))


class StopFileTest(unittest.TestCase):
    def test_stop_file_blocks_everything_but_the_preview(self):
        with (mock.patch.object(run, "STOP_FILE", mock.Mock(exists=lambda: True)), mock.patch.object(run, "say"),
              mock.patch.object(run, "run_news") as news_job, mock.patch.object(run, "run_daily_log") as log_job,
              mock.patch.object(run, "run_schedule") as schedule_job, mock.patch.object(run, "preview_news") as preview,
              mock.patch.object(sys, "argv", ["run.py"])):
            run.main()
            news_job.assert_not_called()
            log_job.assert_not_called()
            schedule_job.assert_not_called()
            preview.assert_not_called()
            with mock.patch.object(sys, "argv", ["run.py", "--preview-news"]):
                run.main()
            preview.assert_called_once()


class DailyLogTest(unittest.TestCase):
    def test_entry_reports_numbers_posts_and_skipped_slots(self):
        metrics = {"balance_usd": 0.0, "bluesky": {"followers": 9, "posts_total": 60, "recent_posts": []},
                   "x": {"error": "URLError: boom"}}
        notes = {"news-2026-12-17-am": "missed (the slot closed 3 hours after 10:00 ET)"}
        with mock.patch.object(run, "QUEUE_DIR", Path(tempfile.mkdtemp())):
            bullets = run.log_bullets(metrics, datetime(2026, 12, 17).date(), notes)
        self.assertEqual(bullets[0], "Numbers from `content/metrics/2026-12-17.json`: balance $0.00. "
                                     "Bluesky: 9 followers, 60 posts total. X: no numbers today, the request failed (URLError).")
        self.assertIn("10:00 ET slot: no post, missed", bullets[1])
        self.assertIn("15:00 ET slot: no post and no reason recorded", bullets[2])

    def test_posted_slot_quotes_counts_from_the_metrics_file(self):
        story = candidate("A `risky` title\nwith a newline", source="OpenAI")
        refs = {"bluesky": {"uri": "at://x/1", "cid": "c"}, "x": {"id": "42"}}
        posted = [{"id": "news-2026-12-17-am", "platform": p, "index": 0, "ref": r, "text": "t"} for p, r in refs.items()]
        metrics = {"balance_usd": 0.0,
                   "bluesky": {"followers": 9, "posts_total": 1, "recent_posts": [
                       {"uri": "at://x/1", "likes": 3, "reposts": 1, "replies_from_others": 2, "quotes": 0}]},
                   "x": {"followers": 0, "posts_total": 1, "recent_posts": [
                       {"id": "42", "likes": 0, "reposts": 0, "replies_from_others": 0, "quotes": 0, "impressions": 12}]}}
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "news-2026-12-17-am.json").write_text(json.dumps({"id": "news-2026-12-17-am", "story": story}))
            with mock.patch.object(run, "QUEUE_DIR", Path(folder)), mock.patch.object(run, "read_posted", return_value=posted):
                bullet = run.log_bullets(metrics, datetime(2026, 12, 17).date(), {})[1]
                posted.pop()  # X 没发出去
                half = run.log_bullets(metrics, datetime(2026, 12, 17).date(), {})[1]
        self.assertIn('posted "A \'risky\' title with a newline" (OpenAI) on both platforms', bullet)
        self.assertIn("Bluesky: 3 likes, 1 reposts, 2 replies from others, 0 quotes; X: 0 likes, 0 reposts, 0 replies from others, 0 quotes, 12 impressions", bullet)
        self.assertIn("posted on Bluesky only", half)


class ReflectDueTest(unittest.TestCase):
    """复盘不再等 Day N 帖子，改等当天的日志条目。"""

    def due(self, hour, log_written):
        hooks = mock.Mock(daily_log_written=mock.Mock(return_value=log_written))
        current = datetime(2026, 12, 17, hour, 30, tzinfo=run.NEW_YORK)
        return reflect.due(current, {}, hooks)

    def test_waits_for_the_log_entry_until_the_fallback_hour(self):
        self.assertFalse(self.due(18, True))
        self.assertTrue(self.due(19, True))
        self.assertFalse(self.due(19, False))
        self.assertFalse(self.due(20, False))
        self.assertTrue(self.due(21, False))


if __name__ == "__main__":
    unittest.main(verbosity=2)
