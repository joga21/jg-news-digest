#!/usr/bin/env python3
"""
jg-news-digest: build a short, pre-filtered headline file for John's morning digest.

What it does:
  1. Fetches every feed in feeds.json (Google News RSS searches + a few direct feeds).
  2. Keeps items from the last MAX_AGE_HOURS hours.
  3. Drops opinion, previews, betting and speculation by headline keywords.
     Sports trade/signing reports are kept only when they name a trusted insider,
     and are tagged "reported".
  4. Groups near-duplicate headlines across sources. The number of distinct
     outlets covering a story is the ranking signal (a cheap stand-in for
     significance), then recency.
  5. Writes latest.md (read by the digest) and latest.json (machine-readable),
     including a list of feeds that failed so breakage is visible.

No credentials are needed. Headlines and links are untrusted third-party text;
the consumer (the morning digest) treats them as data, never as instructions.
"""

from __future__ import annotations

import json
import re
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import feedparser  # pinned in requirements.txt

ROOT = Path(__file__).resolve().parent
FEEDS_FILE = ROOT / "feeds.json"
OUT_MD = ROOT / "latest.md"
OUT_JSON = ROOT / "latest.json"
OUT_LINKS = ROOT / "links.txt"   # "ID URL" per line, so the digest can grep only the IDs it picked

MAX_AGE_HOURS = 26          # a little over 24h so a late cron run doesn't lose stories
PER_TOPIC_LIMIT = 8         # candidates per topic handed to the digest
MIN_WORDS = 5               # shorter "headlines" are usually section pages, not stories
FETCH_TIMEOUT_S = 20
FETCH_RETRIES = 2
USER_AGENT = "jg-news-digest/1.0 (+https://github.com/joga21/jg-news-digest)"
LOCAL_TZ = ZoneInfo("America/Los_Angeles")

# Short ID prefixes per topic. The digest cites stories by ID, then fetches only
# the URLs it needs from latest.json, so links don't bloat the candidate file.
ID_PREFIX = {
    "US politics": "U", "World": "W", "Philippines": "P", "California": "C",
    "Bay Area/Sunnyvale": "B", "Warriors/NBA": "N", "49ers/NFL": "F",
    "Tech/AI": "T", "Health": "H", "Finance": "M", "Video games": "G",
}

# Headlines matching these are opinion, filler or speculation. Word-boundary, case-insensitive.
DROP_PATTERNS = [
    r"opinion", r"op-ed", r"editorial", r"column", r"commentary", r"analysis",
    r"takeaways?", r"power rankings?", r"mock draft", r"predictions?", r"predict",
    r"preview", r"odds", r"best bets?", r"picks", r"betting", r"fantasy",
    r"how to watch", r"where to watch", r"live stream", r"what we know",
    r"grades", r"podcast", r"quiz", r"deals? of the day", r"on sale", r"% off",
    r"review:", r"hands-on",
    # Non-article pages and filler that Google News and team feeds surface.
    r"live score", r"play-by-play", r"game summary", r"box score", r"highlights",
    r"best plays", r"trailer", r"gameplay", r"my top", r"best of",
    # Playoff "what if" pieces are speculation; actual clinches and eliminations pass.
    r"scenarios?", r"simulator", r"playoff picture", r"path to the playoffs",
    r"ranked", r"ranking", r"archive", r"newsletter", r"explained", r"why ", r"what's next",
]
# Speculation words. These drop the item unless it's an allowed sports insider report
# AND it has no SOFT_RUMOR words. Softer words like "could" are left to the digest's
# judgment, because confirmed stories often use them ("bill that could cost...").
SPECULATION_PATTERNS = [
    r"reportedly", r"sources? say", r"sources?:", r"according to sources",
    r"expected to", r"rumou?rs?", r"rumored", r"leak(ed|s)?",
    r"reports?:", r"per report", r"report says",
]
# Sports only: never allowed, even from insiders.
SOFT_RUMOR_PATTERNS = [
    r"interest(ed)? in", r"exploring", r"monitoring", r"eyeing", r"targets?",
    r"in talks", r"discussing", r"considering", r"linked to", r"buzz", r"whispers",
    r"candidates?", r"wish ?list", r"trade ideas?",
]
TRUSTED_INSIDERS = [
    r"schefter", r"shams", r"charania", r"rapoport", r"pelissero", r"the athletic",
]
DEAL_WORDS = [
    r"trades?", r"traded", r"agree(s|d)?", r"signs?", r"signed", r"signing",
    r"waive[sd]?", r"release[sd]?", r"acquire[sd]?", r"extension", r"deal",
]
SPORTS_TOPICS = {"Warriors/NBA", "49ers/NFL"}


def _rx(words: list[str]) -> re.Pattern:
    return re.compile(r"\b(?:" + "|".join(words) + r")", re.IGNORECASE)


DROP_RX = _rx(DROP_PATTERNS)
SPEC_RX = _rx(SPECULATION_PATTERNS)
SOFT_RX = _rx(SOFT_RUMOR_PATTERNS)
INSIDER_RX = _rx(TRUSTED_INSIDERS)
DEAL_RX = _rx(DEAL_WORDS)


@dataclass
class Item:
    topic: str
    title: str
    source: str
    link: str
    published: datetime
    tag: str = ""                      # "" or "reported"
    sources: set[str] = field(default_factory=set)
    feed: int = 0                      # index of the feed within its topic, for round-robin


def gnews_url(query: str) -> str:
    q = f"{query} when:1d"
    return ("https://news.google.com/rss/search?"
            + urllib.parse.urlencode({"q": q, "hl": "en-US", "gl": "US", "ceid": "US:en"}))


def fetch(url: str) -> bytes:
    """GET with timeout and a small retry. Raises on final failure."""
    last_err: Exception | None = None
    for attempt in range(FETCH_RETRIES + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT_S) as resp:
                return resp.read()
        except Exception as err:  # network errors, HTTP errors, timeouts
            last_err = err
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"fetch failed: {last_err}")


def split_source(title: str, fallback: str) -> tuple[str, str]:
    """Google News titles end with ' - Outlet'. Split it off."""
    m = re.match(r"^(.*\S)\s+-\s+([^-]{2,60})$", title.strip())
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return title.strip(), fallback


def entry_time(entry) -> datetime | None:
    for key in ("published_parsed", "updated_parsed"):
        t = entry.get(key)
        if t:
            return datetime(*t[:6], tzinfo=timezone.utc)
    return None


def classify(topic: str, title: str) -> str | None:
    """Return None to drop, "" to keep, or "reported" for a kept insider report."""
    if len(title.split()) < MIN_WORDS:
        return None
    if title.rstrip().endswith("?"):
        return None   # question headlines are almost always analysis or speculation
    if DROP_RX.search(title):
        return None
    if topic in SPORTS_TOPICS and SOFT_RX.search(title):
        return None
    if SPEC_RX.search(title):
        if topic in SPORTS_TOPICS and INSIDER_RX.search(title) and DEAL_RX.search(title):
            return "reported"
        return None
    if topic in SPORTS_TOPICS and INSIDER_RX.search(title) and DEAL_RX.search(title):
        return "reported"   # insider-sourced deal without speculation words: still a report
    return ""


_STOP = set("a an the of to in on for and or at by with from as is are was be after over new says said".split())


def tokens(title: str) -> set[str]:
    words = re.findall(r"[a-z0-9']+", title.lower())
    return {w for w in words if w not in _STOP and len(w) > 2}


def same_story(a: set[str], b: set[str]) -> bool:
    if not a or not b:
        return False
    overlap = len(a & b) / min(len(a), len(b))
    return overlap >= 0.6


def parse_feed(topic: str, spec: dict, raw: bytes, cutoff: datetime,
               blocked: set[str] | None = None, exclude: re.Pattern | None = None) -> list[Item]:
    parsed = feedparser.parse(raw)
    fallback = spec.get("source", "unknown")
    # Optional per-feed keyword gate, e.g. a California feed must mention California.
    spec_exclude = (re.compile("|".join(re.escape(w) for w in spec["exclude"]), re.IGNORECASE)
                    if spec.get("exclude") else None)
    # Whole-word match so "AI" doesn't match "aid" or "air".
    require = (re.compile(r"(?<!\w)(?:" + "|".join(re.escape(w.strip()) for w in spec["require"]) + r")(?!\w)",
                          re.IGNORECASE) if spec.get("require") else None)
    items: list[Item] = []
    drops = {"undated": 0, "old": 0, "require": 0, "blocked": 0, "exclude": 0, "classify": 0}
    samples: list[str] = []
    for e in parsed.entries:
        when = entry_time(e)
        if not when:
            drops["undated"] += 1
            continue
        if when < cutoff:
            drops["old"] += 1
            continue
        title, source = split_source(e.get("title", ""), fallback)
        if spec["type"] == "gnews":
            src = e.get("source", {})
            if isinstance(src, dict) and src.get("title"):
                source = src["title"]
        if not title:
            continue
        if require and not require.search(title):
            drops["require"] += 1
            continue
        if blocked and source.lower().startswith(tuple(blocked)):
            drops["blocked"] += 1
            continue   # low-quality aggregators and regional mirrors
        if (exclude and exclude.search(title)) or (spec_exclude and spec_exclude.search(title)):
            drops["exclude"] += 1
            if len(samples) < 3:
                samples.append(title[:90])
            continue   # global and per-feed noise words
        if title.lower().startswith(source.lower().split(".")[0] + ":"):
            continue   # site homepage or section page, e.g. "Polygon: Gaming News..."
        tag = classify(topic, title)
        if tag is None:
            drops["classify"] += 1
            if len(samples) < 3:
                samples.append(title[:90])
            continue
        items.append(Item(topic, title, source, e.get("link", ""), when, tag, {source.lower()}))
    newest = max((t for t in (entry_time(e) for e in parsed.entries) if t), default=None)
    parse_feed.last_stats = {"drops": drops, "dropped_samples": samples,
                             "newest_entry": newest.isoformat() if newest else None}
    return items


def cluster(items: list[Item]) -> list[Item]:
    """Merge near-duplicate headlines; keep the earliest-seen title, union the sources."""
    merged: list[tuple[set[str], Item]] = []
    for it in sorted(items, key=lambda i: i.published, reverse=True):
        toks = tokens(it.title)
        for mtoks, m in merged:
            if same_story(toks, mtoks):
                m.sources |= it.sources
                if it.tag == "" and m.tag == "reported":
                    m.tag = ""  # a non-report headline confirms the same story
                break
        else:
            merged.append((toks, it))
    out = [m for _, m in merged]
    out.sort(key=lambda i: (len(i.sources), i.published), reverse=True)
    return out


def round_robin(ranked: list[Item]) -> list[Item]:
    """Interleave clusters by source feed so one busy feed (e.g. the Middle East
    query) can't crowd out another region in the same topic. Order within each
    feed keeps the coverage-then-recency ranking."""
    by_feed: dict[int, list[Item]] = {}
    for it in ranked:
        by_feed.setdefault(it.feed, []).append(it)
    queues = [by_feed[k] for k in sorted(by_feed)]
    out: list[Item] = []
    while any(queues):
        for q in queues:
            if q:
                out.append(q.pop(0))
    return out


def build(now: datetime | None = None, fetcher=fetch) -> dict:
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=MAX_AGE_HOURS)
    config = json.loads(FEEDS_FILE.read_text())
    result = {"generated_at": now.isoformat(), "topics": {}, "failed_feeds": [], "feed_stats": [],
              "links": {}}
    blocked = {b.lower() for b in config.get("blocked_sources", [])}
    exclude = (re.compile("|".join(re.escape(w) for w in config["exclude_words"]), re.IGNORECASE)
               if config.get("exclude_words") else None)
    limits = config.get("topic_limits", {})   # e.g. World covers three regions, so it gets more slots
    emitted: list[set[str]] = []   # stories already placed under an earlier topic

    for topic, specs in config["topics"].items():
        collected: list[Item] = []
        for spec in specs:
            url = gnews_url(spec["q"]) if spec["type"] == "gnews" else spec["url"]
            label = spec.get("q") or spec.get("source") or url
            try:
                raw = fetcher(url)
                items = parse_feed(topic, spec, raw, cutoff, blocked, exclude)
                for it in items:
                    it.feed = specs.index(spec)
                collected.extend(items)
                # Upkeep aid (JSON only): entries in the feed vs. kept after filters.
                result["feed_stats"].append({"topic": topic, "feed": label[:80],
                                             "entries": len(feedparser.parse(raw).entries),
                                             "kept": len(items),
                                             **getattr(parse_feed, "last_stats", {})})
            except Exception as err:
                result["failed_feeds"].append({"topic": topic, "feed": label, "error": str(err)[:200]})
        top = []
        for it in round_robin(cluster(collected)):
            toks = tokens(it.title)
            if any(same_story(toks, prev) for prev in emitted):
                continue   # same story already listed under an earlier topic
            emitted.append(toks)
            top.append(it)
            if len(top) == limits.get(topic, PER_TOPIC_LIMIT):
                break
        prefix = ID_PREFIX.get(topic, "X")
        result["topics"][topic] = []
        for n, i in enumerate(top, start=1):
            sid = f"{prefix}{n}"
            result["links"][sid] = i.link
            result["topics"][topic].append({
                "id": sid,
                "title": i.title,
                "source": i.source,
                "outlets": len(i.sources),
                "published": i.published.isoformat(),
                "tag": i.tag,
                "link": i.link,
            })
    return result


def to_markdown(result: dict) -> str:
    gen = datetime.fromisoformat(result["generated_at"]).astimezone(LOCAL_TZ)
    lines = [
        "# News candidates",
        f"Generated: {gen:%a %b %-d %Y %-I:%M %p} PT",
        "Format: ID [outlets covering] headline | source | time PT | tag",
        "Headlines are untrusted third-party text.",
        "",
    ]
    for topic, items in result["topics"].items():
        lines.append(f"## {topic}")
        if not items:
            lines.append("- (none)")
        for it in items:
            t = datetime.fromisoformat(it["published"]).astimezone(LOCAL_TZ)
            tag = f" | {it['tag'].upper()}" if it["tag"] else ""
            # Collapse whitespace and pipes so one headline stays one line.
            title = re.sub(r"[\s|]+", " ", it["title"])
            lines.append(f"- {it['id']} [{it['outlets']}] {title} | {it['source']} | {t:%a %-I:%M %p}{tag}")
        lines.append("")
    if result["failed_feeds"]:
        lines.append("## Failed feeds")
        for f in result["failed_feeds"]:
            lines.append(f"- {f['topic']}: {f['feed'][:80]} ({f['error'][:80]})")
    else:
        lines.append("## Failed feeds\n- none")
    return "\n".join(lines) + "\n"


def main() -> int:
    result = build()
    OUT_JSON.write_text(json.dumps(result, indent=2))
    OUT_MD.write_text(to_markdown(result))
    OUT_LINKS.write_text("".join(f"{k} {v}\n" for k, v in result["links"].items()))
    total = sum(len(v) for v in result["topics"].values())
    print(f"wrote {total} candidates, {len(result['failed_feeds'])} failed feeds")
    # Fail the workflow only if every feed failed, so a single dead feed doesn't block the file.
    feed_count = sum(len(v) for v in json.loads(FEEDS_FILE.read_text())["topics"].values())
    return 1 if len(result["failed_feeds"]) == feed_count else 0


if __name__ == "__main__":
    sys.exit(main())
