#!/usr/bin/env python3
"""Zero-API-key weekly radar: check public RSS/Atom feeds for new AI-agent interviews & posts.

Usage:
  python3 ai-agents-in-practice/check_feeds.py
  python3 ai-agents-in-practice/check_feeds.py --days 14 --markdown --out /tmp/radar.md
  python3 ai-agents-in-practice/check_feeds.py --since 2026-12-01 --json
"""

from __future__ import annotations

import argparse
import concurrent.futures
import html
import json
import pathlib
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

ROOT = pathlib.Path(__file__).resolve().parent
DATA_PATH = ROOT / "data.json"
FEEDS_PATH = ROOT / "feeds.json"

USER_AGENT = "ai-agents-in-practice-radar/1.0 (+https://ferryzhou.github.io/web-apps/ai-agents-in-practice/)"


def strip_html(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_pub_date(raw: str | None) -> datetime | None:
    if not raw:
        return None
    raw = raw.strip()
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass
    for fmt in (
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%dT%H:%M:%S.%fZ",
        "%Y-%m-%d",
    ):
        try:
            dt = datetime.strptime(raw.replace("Z", "+0000"), fmt.replace("Z", "%z"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            continue
    return None


def local_tag(tag: str) -> str:
    return tag.split("}", 1)[-1].lower()


def parse_feed(xml_bytes: bytes) -> list[dict]:
    root = ET.fromstring(xml_bytes)
    items: list[dict] = []
    root_name = local_tag(root.tag)

    if root_name == "feed":  # Atom
        for entry in root:
            if local_tag(entry.tag) != "entry":
                continue
            title = ""
            link = ""
            summary = ""
            pub = None
            for child in entry:
                t = local_tag(child.tag)
                if t == "title":
                    title = strip_html(child.text or "")
                elif t == "link":
                    rel = child.attrib.get("rel", "alternate")
                    href = child.attrib.get("href", "")
                    if href and (rel == "alternate" or not link):
                        link = href
                elif t in ("published", "updated") and pub is None:
                    pub = parse_pub_date(child.text)
                elif t in ("summary", "content") and not summary:
                    summary = strip_html(child.text or "")
            if title and link:
                items.append({"title": title, "url": link, "date": pub, "summary": summary[:320]})
    else:  # RSS 2.0 / RDF
        channel = None
        for child in root:
            if local_tag(child.tag) == "channel":
                channel = child
                break
        container = channel if channel is not None else root
        for item in container:
            if local_tag(item.tag) != "item":
                continue
            title = ""
            link = ""
            summary = ""
            pub = None
            for child in item:
                t = local_tag(child.tag)
                if t == "title":
                    title = strip_html(child.text or "")
                elif t == "link" and not link:
                    link = (child.text or "").strip()
                elif t in ("pubdate", "date", "published") and pub is None:
                    pub = parse_pub_date(child.text)
                elif t in ("description", "summary", "encoded") and not summary:
                    summary = strip_html(child.text or "")
            if title and link:
                items.append({"title": title, "url": link, "date": pub, "summary": summary[:320]})
    return items


def fetch_feed(feed: dict, timeout: int = 12) -> tuple[dict, list[dict], str | None]:
    try:
        req = urllib.request.Request(feed["url"], headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            xml_bytes = resp.read()
        return feed, parse_feed(xml_bytes), None
    except Exception as exc:
        return feed, [], str(exc)


def norm_url(url: str) -> str:
    return re.sub(r"^https?://(www\.)?", "", url.strip()).rstrip("/").lower()


def main() -> int:
    parser = argparse.ArgumentParser(description="Check RSS/Atom feeds for new AI Agents in Practice candidates.")
    parser.add_argument("--since", help="ISO date YYYY-MM-DD (default: min(last_updated, today - --days)).")
    parser.add_argument("--days", type=int, default=14, help="Lookback window in days when --since is omitted (default: 14).")
    parser.add_argument("--markdown", action="store_true", help="Output GitHub Issue Markdown.")
    parser.add_argument("--json", action="store_true", help="Output JSON.")
    parser.add_argument("--out", help="Write output to file path as well as stdout.")
    parser.add_argument("--count-out", help="Write total candidate count to this file (for GitHub Actions).")
    args = parser.parse_args()

    data = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    cfg = json.loads(FEEDS_PATH.read_text(encoding="utf-8"))

    now = datetime.now(timezone.utc)
    if args.since:
        since_dt = datetime.strptime(args.since, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    else:
        cutoff_days = (now - timedelta(days=args.days)).replace(hour=0, minute=0, second=0, microsecond=0)
        last_upd_str = data.get("site", {}).get("last_updated")
        if last_upd_str:
            last_upd_dt = datetime.strptime(last_upd_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            since_dt = max(last_upd_dt, cutoff_days)
        else:
            since_dt = cutoff_days

    existing_urls = set()
    for p in data["people"]:
        for iv in p["interviews"]:
            existing_urls.add(norm_url(iv["url"]))
        for st in p["stories"]:
            if st.get("source_url"):
                existing_urls.add(norm_url(st["source_url"]))

    keywords = [kw.lower() for kw in cfg["agent_keywords"]]
    aliases: dict[str, list[str]] = cfg["person_aliases"]

    def matched_people(text: str) -> list[str]:
        low = text.lower()
        found = []
        for slug, names in aliases.items():
            for alias in names:
                if re.search(r"\b" + re.escape(alias.lower()) + r"\b", low):
                    found.append(slug)
                    break
        return found

    def matched_keywords(text: str) -> list[str]:
        low = text.lower()
        return [kw for kw in keywords if re.search(r"\b" + re.escape(kw) + r"\b", low)]

    tracked_hits: list[dict] = []
    radar_hits: list[dict] = []
    feed_errors: list[str] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(fetch_feed, cfg["feeds"]))

    seen_urls: set[str] = set()
    for feed, items, err in results:
        if err:
            feed_errors.append(f'{feed["name"]}: {err}')
            continue
        for item in items:
            dt = item["date"]
            if dt is None or dt < since_dt:
                continue
            nurl = norm_url(item["url"])
            if nurl in existing_urls or nurl in seen_urls:
                continue

            blob = f'{item["title"]} {item["summary"]}'
            kws = matched_keywords(blob)
            ppl = matched_people(blob)

            if feed["kind"] == "person":
                # For tracked developer blogs, require at least one AI/agent keyword
                if not kws:
                    continue
                seen_urls.add(nurl)
                tracked_hits.append({
                    "source": feed["name"],
                    "kind": feed["kind"],
                    "slugs": [feed["slug"]],
                    "date": dt.strftime("%Y-%m-%d"),
                    "title": item["title"],
                    "url": item["url"],
                    "keywords": kws[:5],
                })
            else:
                if ppl:
                    seen_urls.add(nurl)
                    tracked_hits.append({
                        "source": feed["name"],
                        "kind": feed["kind"],
                        "slugs": ppl,
                        "date": dt.strftime("%Y-%m-%d"),
                        "title": item["title"],
                        "url": item["url"],
                        "keywords": kws[:5],
                    })
                elif len(kws) >= 2 or (feed["kind"] == "podcast" and len(kws) >= 1):
                    seen_urls.add(nurl)
                    radar_hits.append({
                        "source": feed["name"],
                        "kind": feed["kind"],
                        "slugs": [],
                        "date": dt.strftime("%Y-%m-%d"),
                        "title": item["title"],
                        "url": item["url"],
                        "keywords": kws[:5],
                    })

    tracked_hits.sort(key=lambda x: x["date"], reverse=True)
    radar_hits.sort(key=lambda x: x["date"], reverse=True)
    total = len(tracked_hits) + len(radar_hits)

    if args.count_out:
        pathlib.Path(args.count_out).write_text(str(total), encoding="utf-8")

    if args.json:
        output = json.dumps(
            {
                "since": since_dt.strftime("%Y-%m-%d"),
                "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "tracked_hits": tracked_hits,
                "radar_hits": radar_hits[:15],
                "feed_errors": feed_errors,
            },
            indent=2,
            ensure_ascii=False,
        )
    else:
        lines = [
            f"## Weekly AI Agents in Practice Radar (since {since_dt.strftime('%Y-%m-%d')})",
            "",
            f"Found **{len(tracked_hits)} tracked-person matches** and **{len(radar_hits)} broader agent-in-practice candidates** across {len(cfg['feeds'])} public RSS/Atom feeds.",
            "",
        ]
        if tracked_hits:
            lines.append("### Tracked people (new posts & podcast appearances)")
            for h in tracked_hits[:20]:
                who = ", ".join(h["slugs"])
                lines.append(f'- **{h["date"]}** · `{who}` ({h["source"]}) — [{h["title"]}]({h["url"]})')
            lines.append("")
        if radar_hits:
            lines.append("### Broader coding-agent / hands-on dev candidates")
            for h in radar_hits[:12]:
                kw_str = ", ".join(h["keywords"])
                lines.append(f'- **{h["date"]}** · {h["source"]} — [{h["title"]}]({h["url"]}) *({kw_str})*')
            lines.append("")
        if total == 0:
            lines.append("No new matching items found in this window.")
            lines.append("")
        else:
            lines.extend([
                "### How to publish this week's update",
                "Open `ferryzhou/web-apps` in Antigravity Web and paste:",
                "```text",
                "Run the weekly-ai-agents-update skill and incorporate the best items from this week's radar issue.",
                "```",
                "",
            ])
        if feed_errors:
            lines.append("<details><summary>Feed fetch warnings</summary>\n")
            for e in feed_errors:
                lines.append(f"- {e}")
            lines.append("\n</details>")
        output = "\n".join(lines) + "\n"

    if args.out:
        pathlib.Path(args.out).write_text(output, encoding="utf-8")
    print(output, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
