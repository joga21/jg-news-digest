"""Offline tests for filtering, clustering and output. Run: python3 -m unittest discover tests"""

import sys
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import news_digest as nd  # noqa: E402

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)


def rss(items):
    """items: list of (title, hours_ago, source)."""
    body = "".join(
        f"<item><title>{t}</title><link>https://example.com/{i}</link>"
        f"<pubDate>{format_datetime(NOW - timedelta(hours=h))}</pubDate>"
        f"<source url='https://x'>{s}</source></item>"
        for i, (t, h, s) in enumerate(items)
    )
    return f"<?xml version='1.0'?><rss version='2.0'><channel><title>t</title>{body}</channel></rss>".encode()


class ClassifyTests(unittest.TestCase):
    def test_drops_opinion_and_previews(self):
        self.assertIsNone(nd.classify("US politics", "Opinion: The Senate got it wrong"))
        self.assertIsNone(nd.classify("49ers/NFL", "49ers vs Rams preview, odds and picks"))
        self.assertIsNone(nd.classify("Warriors/NBA", "How to watch Warriors vs Lakers"))

    def test_drops_rumors(self):
        self.assertIsNone(nd.classify("Tech/AI", "Apple reportedly plans foldable iPhone"))
        self.assertIsNone(nd.classify("Video games", "Leaked: Switch 2 price revealed"))
        self.assertIsNone(nd.classify("Warriors/NBA", "Warriors exploring trade for star, per Shams"))
        self.assertIsNone(nd.classify("49ers/NFL", "Schefter: 49ers interested in veteran pass rusher"))

    def test_keeps_confirmed(self):
        self.assertEqual(nd.classify("US politics", "Senate passes spending bill 62-38"), "")
        self.assertEqual(nd.classify("Warriors/NBA", "Warriors beat Suns 118-110 behind Curry's 34"), "")
        self.assertEqual(nd.classify("US politics", "Candidate files to run for governor"), "")

    def test_milestones_and_clinches_kept_scenarios_dropped(self):
        self.assertEqual(nd.classify("Warriors/NBA", "Klay Thompson moves into top 3 all-time in 3-pointers"), "")
        self.assertEqual(nd.classify("49ers/NFL", "49ers clinch NFC West with win over Seahawks"), "")
        self.assertIsNone(nd.classify("49ers/NFL", "49ers playoff scenarios: how they can clinch in Week 16"))
        self.assertIsNone(nd.classify("49ers/NFL", "San Francisco 49ers 2026 NFL Playoff Simulator - The Athletic"))

    def test_insider_deal_reports_tagged(self):
        self.assertEqual(nd.classify("Warriors/NBA", "Warriors agree to trade with Hawks, sources say - per Shams Charania"), "reported")
        self.assertEqual(nd.classify("49ers/NFL", "Schefter: 49ers sign kicker to two-year extension"), "reported")

    def test_non_insider_rumor_dropped(self):
        self.assertIsNone(nd.classify("49ers/NFL", "49ers agree to deal with receiver, sources say"))


class NewRuleTests(unittest.TestCase):
    def test_junk_and_questions_dropped(self):
        self.assertIsNone(nd.classify("Video games", "Archive"))
        self.assertIsNone(nd.classify("Warriors/NBA", "Rockets vs. Raptors (20 Dec, 2026) Live Score"))
        self.assertIsNone(nd.classify("Warriors/NBA", "Why has Warriors defense struggled, and what's the fix?"))

    def test_require_is_whole_word(self):
        spec = {"type": "rss", "source": "X", "require": ["AI", "U.S."]}
        raw = rss([("Food aid shipments arrive in Gaza this week", 1, "X"),
                   ("New AI model released by lab this week", 1, "X"),
                   ("U.S. Senate confirms new trade representative", 1, "X")])
        got = [i.title for i in nd.parse_feed("Tech/AI", spec, raw, NOW - timedelta(hours=26))]
        self.assertEqual(got, ["New AI model released by lab this week",
                               "U.S. Senate confirms new trade representative"])


class FeedExcludeTests(unittest.TestCase):
    def test_per_feed_exclude(self):
        spec = {"type": "rss", "source": "X", "exclude": ["study finds", "tips"]}
        raw = rss([("FDA approves first pill for condition in adults", 1, "X"),
                   ("New study finds coffee linked to longer life today", 1, "X"),
                   ("Five tips to sleep better this winter season", 1, "X")])
        got = [i.title for i in nd.parse_feed("Health", spec, raw, NOW - timedelta(hours=26))]
        self.assertEqual(got, ["FDA approves first pill for condition in adults"])


class RoundRobinTests(unittest.TestCase):
    def test_interleaves_feeds(self):
        mk = lambda t, f: nd.Item("World", t, "AP", "", NOW, "", {"ap"}, f)
        ranked = [mk("a1", 0), mk("a2", 0), mk("a3", 0), mk("b1", 1), mk("c1", 2)]
        self.assertEqual([i.title for i in nd.round_robin(ranked)], ["a1", "b1", "c1", "a2", "a3"])


class BuildTests(unittest.TestCase):
    def test_build_clusters_ranks_and_reports_failures(self):
        feeds = {
            "politics": rss([
                ("Senate passes spending bill to avert shutdown - AP News", 3, "AP News"),
                ("Senate passes spending bill, averting shutdown - Reuters", 4, "Reuters"),
                ("Old story from last week - AP News", 50, "AP News"),
                ("Opinion: shutdown politics - NPR", 2, "NPR"),
            ]),
        }

        def fake_fetch(url):
            if "feeds.npr.org" in url:
                raise RuntimeError("HTTP 500")
            return feeds["politics"] if "Congress" in url else rss([])

        result = nd.build(now=NOW, fetcher=fake_fetch)
        pol = result["topics"]["US politics"]
        self.assertEqual(len(pol), 1, pol)                  # duplicates merged, old + opinion dropped
        self.assertEqual(pol[0]["outlets"], 2)
        self.assertTrue(any("NPR" in f["feed"] for f in result["failed_feeds"]))
        md = nd.to_markdown(result)
        self.assertIn("U1 [2] Senate passes spending bill", md)
        self.assertTrue(result["links"]["U1"].startswith("https://example.com/"))
        self.assertIn("## Failed feeds", md)


if __name__ == "__main__":
    unittest.main()
