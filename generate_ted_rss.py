#!/usr/bin/env python3
"""Generate Korean full-transcript RSS 2.0 feeds from TED Talks.

Sources:
  1. TEDTalks 사회와 문화 (all ~145 talks): http://feeds.feedburner.com/KoreanPodcastSocietyAndCulture
  2. TED Talks Daily (official latest talks): https://pa.tedcdn.com/feeds/talks.rss

Outputs under <out-dir>:
  - ted.rss          (Combined: latest TED Talks Daily + all Society & Culture, newest first)
  - ted-latest.rss   (Latest official TED Talks Daily)
  - ted-society.rss  (All ~145 TEDTalks 사회와 문화 talks)
  - ted.opml         (OPML 2.0 for easy import into Pluma / RSS readers)
  - ted.html         (Korean transcript index page)
  - ted/<id>.html    (Standalone Korean transcript pages for Pluma Reader Mode compatibility)
"""

from __future__ import annotations

import argparse
import concurrent.futures
import email.utils
import hashlib
import html
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup

from generate_rss import (
    BROWSER_HEADERS,
    clean_xml_text,
    escape_cdata,
    translate_blocks_to_ko,
)

TED_SOCIETY_FEED_URL = "http://feeds.feedburner.com/KoreanPodcastSocietyAndCulture"
TED_DAILY_FEED_URL = "https://pa.tedcdn.com/feeds/talks.rss"
TED_HOME_URL = "https://www.ted.com/talks"
KST_TZ = ZoneInfo("Asia/Seoul")
ITUNES_NS = "http://www.itunes.com/dtds/podcast-1.0.dtd"


@dataclass
class TedFeedItem:
    source_feed: str  # "society" or "daily"
    raw_title: str
    raw_link: str
    pub_date_iso: str
    duration: str
    summary_raw: str
    image_url: str


@dataclass
class TedTalkRecord:
    raw_link: str
    talk_url: str
    slug: str
    title_ko: str
    title_en: str
    speaker: str
    duration: str
    image_url: str
    paragraphs_ko: list[str]
    transcript_source: str  # "official_ko", "translated_en", or "none"
    fetched_at: float
    error: str = ""


TALK_FIELDS = {f.name for f in fields(TedTalkRecord)}


def talk_from_cache_dict(data: dict[str, Any]) -> TedTalkRecord:
    filtered = {k: v for k, v in data.items() if k in TALK_FIELDS}
    if "paragraphs_ko" not in filtered or not isinstance(filtered["paragraphs_ko"], list):
        filtered["paragraphs_ko"] = []
    return TedTalkRecord(**filtered)


def has_korean(text: str) -> bool:
    return any("\uac00" <= ch <= "\ud7a3" for ch in (text or ""))


def parse_rfc_date(date_str: str) -> datetime:
    if not date_str:
        return datetime.now(timezone.utc)
    try:
        dt = email.utils.parsedate_to_datetime(date_str.strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return datetime.now(timezone.utc)


def extract_slug_from_url(url: str) -> str:
    parsed = urlparse((url or "").strip())
    path = parsed.path.rstrip("/")
    m = re.search(r"/talks/([^/]+)$", path)
    return m.group(1) if m else ""


def parse_rss_feed_items(
    client: httpx.Client,
    feed_url: str,
    source_feed: str,
    limit: int | None = None,
) -> list[TedFeedItem]:
    resp = client.get(feed_url, timeout=30.0)
    resp.raise_for_status()
    root = ET.fromstring(resp.content)
    items = root.findall("./channel/item")

    results: list[TedFeedItem] = []
    for it in items:
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        if not title or not link:
            continue
        pub_dt = parse_rfc_date(it.findtext("pubDate") or "")
        duration = (it.findtext(f"{{{ITUNES_NS}}}duration") or "").strip()
        desc = (it.findtext("description") or "").strip()
        if "<" in desc:
            desc = BeautifulSoup(desc, "lxml").get_text(" ", strip=True)
        img_el = it.find(f"{{{ITUNES_NS}}}image")
        img_url = img_el.attrib.get("href", "").strip() if img_el is not None else ""

        results.append(
            TedFeedItem(
                source_feed=source_feed,
                raw_title=title,
                raw_link=link,
                pub_date_iso=pub_dt.isoformat(),
                duration=duration,
                summary_raw=desc,
                image_url=img_url,
            )
        )
        if limit and len(results) >= limit:
            break

    return results


def parse_ted_next_data(page_html: str) -> tuple[list[str], dict[str, Any]]:
    """Extract paragraph texts and videoData from TED's __NEXT_DATA__ script."""
    soup = BeautifulSoup(page_html, "lxml")
    nd = soup.find("script", id="__NEXT_DATA__")
    if not nd or not nd.string:
        return [], {}
    try:
        data = json.loads(nd.string)
    except Exception:
        return [], {}

    page_props = data.get("props", {}).get("pageProps", {}) or {}
    video_data = page_props.get("videoData") or {}
    td = page_props.get("transcriptData") or {}
    translation = td.get("translation") or {}
    raw_paras = translation.get("paragraphs") or []

    paragraphs: list[str] = []
    for p in raw_paras:
        cues = p.get("cues") or []
        parts = []
        for cue in cues:
            txt = re.sub(r"\s+", " ", (cue.get("text") or "")).strip()
            if txt:
                parts.append(txt)
        joined = " ".join(parts).strip()
        if joined:
            paragraphs.append(joined)

    return paragraphs, video_data


def pick_ted_image(video_data: dict[str, Any], fallback: str = "") -> str:
    img_set = video_data.get("primaryImageSet")
    if isinstance(img_set, list) and img_set:
        # Prefer medium/high resolution image
        best = img_set[-1]
        if isinstance(best, dict) and best.get("url"):
            return str(best["url"]).strip()
    return fallback


def pick_ted_speaker(video_data: dict[str, Any], raw_title: str) -> str:
    presenter = (video_data.get("presenterDisplayName") or "").strip()
    if presenter:
        return presenter
    if "|" in raw_title:
        return raw_title.split("|", 1)[1].strip()
    return "TED"


def format_duration(raw_dur: str, video_data: dict[str, Any]) -> str:
    if raw_dur:
        if raw_dur.isdigit():
            secs = int(raw_dur)
            return f"{secs // 60}:{secs % 60:02d}"
        return raw_dur
    dur_val = video_data.get("duration")
    if isinstance(dur_val, (int, float)) and dur_val > 0:
        secs = int(dur_val)
        return f"{secs // 60}:{secs % 60:02d}"
    return ""


def resolve_talk_url(raw_link: str, client: httpx.Client) -> str:
    clean = raw_link.split("?")[0].rstrip("/")
    if "ted.com/talks/" in clean:
        return clean
    try:
        r = client.head(raw_link, timeout=12.0)
        resolved = str(r.url).split("?")[0].rstrip("/")
        if "ted.com/talks/" in resolved:
            return resolved
        # Fallback to GET if HEAD did not redirect properly
        if r.status_code >= 400:
            r2 = client.get(raw_link, timeout=15.0)
            resolved2 = str(r2.url).split("?")[0].rstrip("/")
            if "ted.com/talks/" in resolved2:
                return resolved2
    except Exception:
        pass
    return ""


def fetch_ted_talk(item: TedFeedItem) -> TedTalkRecord:
    now_ts = time.time()
    try:
        with httpx.Client(headers=BROWSER_HEADERS, follow_redirects=True, timeout=18.0) as client:
            talk_url = resolve_talk_url(item.raw_link, client)
            if not talk_url:
                return TedTalkRecord(
                    raw_link=item.raw_link,
                    talk_url="",
                    slug="",
                    title_ko="",
                    title_en=item.raw_title,
                    speaker="",
                    duration=item.duration,
                    image_url=item.image_url,
                    paragraphs_ko=[],
                    transcript_source="none",
                    fetched_at=now_ts,
                    error="not_a_ted_talk",
                )

            slug = extract_slug_from_url(talk_url)
            # 1) Try TED's official human-translated Korean transcript first
            ko_resp = client.get(f"{talk_url}/transcript?language=ko")
            ko_paras, video_data = ([], {})
            if ko_resp.status_code == 200:
                ko_paras, video_data = parse_ted_next_data(ko_resp.text)

            speaker = pick_ted_speaker(video_data, item.raw_title)
            image_url = pick_ted_image(video_data, fallback=item.image_url)
            duration = format_duration(item.duration, video_data)
            video_title = (video_data.get("title") or "").strip()

            if ko_paras:
                # Choose best Korean title
                title_ko = item.raw_title if has_korean(item.raw_title) else ""
                if not title_ko and has_korean(video_title):
                    title_ko = video_title
                if not title_ko:
                    base_title = video_title or item.raw_title
                    try:
                        tr_titles = translate_blocks_to_ko([base_title], client)
                        title_ko = tr_titles[0] if tr_titles and tr_titles[0] else base_title
                    except Exception:
                        title_ko = base_title
                return TedTalkRecord(
                    raw_link=item.raw_link,
                    talk_url=talk_url,
                    slug=slug,
                    title_ko=title_ko,
                    title_en=video_title or item.raw_title,
                    speaker=speaker,
                    duration=duration,
                    image_url=image_url,
                    paragraphs_ko=ko_paras,
                    transcript_source="official_ko",
                    fetched_at=now_ts,
                )

            # 2) Fallback: fetch English transcript and translate into Korean
            en_resp = client.get(f"{talk_url}/transcript?language=en")
            en_paras, video_data_en = ([], {})
            if en_resp.status_code == 200:
                en_paras, video_data_en = parse_ted_next_data(en_resp.text)
            if video_data_en:
                video_data = video_data_en
                speaker = pick_ted_speaker(video_data, item.raw_title)
                image_url = pick_ted_image(video_data, fallback=item.image_url)
                duration = format_duration(item.duration, video_data)
                video_title = (video_data.get("title") or "").strip()

            if not en_paras:
                return TedTalkRecord(
                    raw_link=item.raw_link,
                    talk_url=talk_url,
                    slug=slug,
                    title_ko=item.raw_title,
                    title_en=video_title or item.raw_title,
                    speaker=speaker,
                    duration=duration,
                    image_url=image_url,
                    paragraphs_ko=[],
                    transcript_source="none",
                    fetched_at=now_ts,
                    error="no_transcript",
                )

            need_title_tr = not has_korean(item.raw_title)
            base_title = (video_title or item.raw_title).strip()
            blocks = ([base_title] if need_title_tr else []) + en_paras
            translated = translate_blocks_to_ko(blocks, client)
            if need_title_tr:
                title_ko = translated[0] if translated else base_title
                paras_ko = translated[1:]
            else:
                title_ko = item.raw_title
                paras_ko = translated

            return TedTalkRecord(
                raw_link=item.raw_link,
                talk_url=talk_url,
                slug=slug,
                title_ko=title_ko,
                title_en=base_title,
                speaker=speaker,
                duration=duration,
                image_url=image_url,
                paragraphs_ko=[p for p in paras_ko if p.strip()],
                transcript_source="translated_en",
                fetched_at=now_ts,
            )
    except Exception as exc:
        return TedTalkRecord(
            raw_link=item.raw_link,
            talk_url="",
            slug="",
            title_ko=item.raw_title,
            title_en=item.raw_title,
            speaker="",
            duration=item.duration,
            image_url=item.image_url,
            paragraphs_ko=[],
            transcript_source="none",
            fetched_at=now_ts,
            error=type(exc).__name__,
        )


def ted_page_relpath(key: str) -> str:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    return f"ted/{digest}.html"


def ted_page_url(base_url: str, key: str, fallback: str) -> str:
    base = base_url.rstrip("/")
    if not base:
        return fallback
    return f"{base}/{ted_page_relpath(key)}"


def build_ted_item_html(rec: TedTalkRecord) -> str:
    source_label = "TED 공식 한글 대본" if rec.transcript_source == "official_ko" else "한글 자동 번역 대본"
    meta_bits = [f"<strong>{html.escape(rec.speaker or 'TED')}</strong>", source_label]
    if rec.duration:
        meta_bits.append(html.escape(rec.duration))
    parts = [f'<p>{" · ".join(meta_bits)}</p>']
    if rec.image_url:
        parts.append(
            f'<p><img src="{html.escape(rec.image_url, quote=True)}" '
            f'alt="{html.escape(rec.title_ko, quote=True)}" /></p>'
        )
    for para in rec.paragraphs_ko:
        parts.append(f"<p>{html.escape(para)}</p>")

    footer = []
    if rec.title_en and rec.title_en != rec.title_ko:
        footer.append(f"원문 제목: {html.escape(rec.title_en)}")
    footer.append(f'<a href="{html.escape(rec.talk_url, quote=True)}">TED 강연 영상 보기</a>')
    parts.append(f'<hr /><p>{"<br />".join(footer)}</p>')
    return "\n".join(parts)


def build_ted_summary(rec: TedTalkRecord, max_chars: int = 260) -> str:
    text = " ".join(rec.paragraphs_ko[:2]).strip()
    text = re.sub(r"\s+", " ", text)
    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    return clean_xml_text(text or rec.title_ko)


def generate_ted_article_page(
    rec: TedTalkRecord,
    pub_dt: datetime,
    base_url: str,
    category_label: str,
) -> str:
    key = rec.talk_url or rec.raw_link
    page_url = ted_page_url(base_url, key, rec.talk_url)
    summary = build_ted_summary(rec, max_chars=240)
    iso_pub = pub_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    kst_str = pub_dt.astimezone(KST_TZ).strftime("%Y-%m-%d")
    source_label = "TED 공식 한글 대본" if rec.transcript_source == "official_ko" else "한글 자동 번역 대본"

    meta_parts = [html.escape(rec.speaker or "TED"), html.escape(category_label), source_label]
    if rec.duration:
        meta_parts.append(html.escape(rec.duration))
    meta_parts.append(html.escape(kst_str))

    lead_img = (
        f'<figure><img src="{html.escape(rec.image_url, quote=True)}" alt="{html.escape(rec.title_ko, quote=True)}" /></figure>'
        if rec.image_url
        else ""
    )
    og_img = (
        f'\n  <meta property="og:image" content="{html.escape(rec.image_url, quote=True)}" />'
        if rec.image_url
        else ""
    )
    body_paras = "\n        ".join(f"<p>{html.escape(p)}</p>" for p in rec.paragraphs_ko)

    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>[TED] {html.escape(rec.title_ko)}</title>
  <meta name="description" content="{html.escape(summary, quote=True)}" />
  <meta name="author" content="{html.escape(rec.speaker or 'TED', quote=True)}" />
  <meta property="og:type" content="article" />
  <meta property="og:title" content="{html.escape(rec.title_ko, quote=True)}" />
  <meta property="og:description" content="{html.escape(summary, quote=True)}" />
  <meta property="og:url" content="{html.escape(page_url, quote=True)}" />{og_img}
  <meta property="article:published_time" content="{iso_pub}" />
  <style>
    :root {{ color-scheme: light dark; --bg:#0f172a; --card:#1e293b; --fg:#f8fafc; --muted:#94a3b8; --accent:#f43f5e; --border:#334155; }}
    @media (prefers-color-scheme: light) {{ :root {{ --bg:#f8fafc; --card:#ffffff; --fg:#0f172a; --muted:#475569; --accent:#e11d48; --border:#e2e8f0; }} }}
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Noto Sans KR", sans-serif; background:var(--bg); color:var(--fg); margin:0; padding:1.5rem 1rem 3rem; line-height:1.8; }}
    main {{ max-width:760px; margin:0 auto; background:var(--card); border:1px solid var(--border); border-radius:14px; padding:1.75rem 1.5rem; }}
    h1 {{ margin:0 0 .6rem; font-size:1.5rem; line-height:1.35; }}
    .meta {{ color:var(--muted); font-size:.88rem; margin:0 0 1.4rem; }}
    figure {{ margin:0 0 1.4rem; }}
    figure img {{ max-width:100%; height:auto; border-radius:10px; display:block; margin:0 auto; }}
    article p {{ margin:0 0 1.1rem; }}
    footer {{ margin-top:2rem; padding-top:1rem; border-top:1px solid var(--border); font-size:.9rem; color:var(--muted); }}
    a {{ color:var(--accent); text-decoration:none; }}
    a:hover {{ text-decoration:underline; }}
  </style>
</head>
<body>
  <main>
    <article>
      <header>
        <h1>{html.escape(rec.title_ko)}</h1>
        <p class="meta">{" · ".join(meta_parts)}</p>
      </header>
      {lead_img}
      <div class="article-body">
        {body_paras}
      </div>
      <footer>
        <p>원문 제목: {html.escape(rec.title_en)}<br />
        <a href="{html.escape(rec.talk_url, quote=True)}" target="_blank" rel="noopener noreferrer">TED 강연 영상 보기</a></p>
      </footer>
    </article>
  </main>
</body>
</html>
"""


def generate_ted_rss_xml(
    feed_title: str,
    feed_desc: str,
    self_url: str,
    base_url: str,
    entries: list[tuple[TedTalkRecord, datetime, str]],
) -> str:
    now_rfc = email.utils.format_datetime(datetime.now(timezone.utc))
    channel_link = f"{base_url.rstrip('/')}/ted.html" if base_url else TED_HOME_URL
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" '
        'xmlns:content="http://purl.org/rss/1.0/modules/content/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:atom="http://www.w3.org/2005/Atom">',
        "  <channel>",
        f"    <title>{html.escape(clean_xml_text(feed_title))}</title>",
        f"    <link>{html.escape(channel_link)}</link>",
        f"    <description>{html.escape(clean_xml_text(feed_desc))}</description>",
        "    <language>ko</language>",
        f"    <lastBuildDate>{now_rfc}</lastBuildDate>",
        "    <ttl>60</ttl>",
    ]
    if self_url:
        lines.append(
            f'    <atom:link href="{html.escape(self_url, quote=True)}" '
            'rel="self" type="application/rss+xml" />'
        )

    for rec, pub_dt, category_label in entries:
        key = rec.talk_url or rec.raw_link
        hosted_url = ted_page_url(base_url, key, rec.talk_url)
        content_html = build_ted_item_html(rec)
        summary = build_ted_summary(rec)
        pub_rfc = email.utils.format_datetime(pub_dt.astimezone(timezone.utc))
        title_text = clean_xml_text(f"[TED] {rec.title_ko}")
        author_text = clean_xml_text(rec.speaker or "TED")

        lines.extend(
            [
                "    <item>",
                f"      <title>{html.escape(title_text)}</title>",
                f"      <link>{html.escape(hosted_url)}</link>",
                f'      <guid isPermaLink="true">{html.escape(hosted_url)}</guid>',
                f"      <pubDate>{pub_rfc}</pubDate>",
                f"      <category>{html.escape(clean_xml_text(category_label))}</category>",
                f"      <dc:creator>{html.escape(author_text)}</dc:creator>",
                f"      <description>{html.escape(summary)}</description>",
                f"      <content:encoded><![CDATA[{escape_cdata(content_html)}]]></content:encoded>",
                "    </item>",
            ]
        )

    lines.extend(["  </channel>", "</rss>", ""])
    return "\n".join(lines)


def generate_ted_opml(base_url: str) -> str:
    base = base_url.rstrip("/") if base_url else "https://nexol.github.io/finviz-rss"
    now_rfc = email.utils.format_datetime(datetime.now(timezone.utc))
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<opml version="2.0">
  <head>
    <title>TED Talks 한글 대본 RSS 피드</title>
    <dateCreated>{now_rfc}</dateCreated>
  </head>
  <body>
    <outline text="TED 한글 대본" title="TED 한글 대본">
      <outline type="rss" text="TED 한글 대본 통합 (최신 + 사회와 문화)" title="TED 한글 대본 통합 (최신 + 사회와 문화)" xmlUrl="{html.escape(base + '/ted.rss', quote=True)}" htmlUrl="{html.escape(base + '/ted.html', quote=True)}" />
      <outline type="rss" text="TED Talks Daily 최신 (한글 대본)" title="TED Talks Daily 최신 (한글 대본)" xmlUrl="{html.escape(base + '/ted-latest.rss', quote=True)}" htmlUrl="{html.escape(base + '/ted.html', quote=True)}" />
      <outline type="rss" text="TEDTalks 사회와 문화 전체 (한글 대본)" title="TEDTalks 사회와 문화 전체 (한글 대본)" xmlUrl="{html.escape(base + '/ted-society.rss', quote=True)}" htmlUrl="{html.escape(base + '/ted.html', quote=True)}" />
    </outline>
  </body>
</opml>
"""


def generate_ted_index_html(
    base_url: str,
    combined: list[tuple[TedTalkRecord, datetime, str]],
    latest_count: int,
    society_count: int,
) -> str:
    now_utc = datetime.now(timezone.utc)
    now_kst = now_utc.astimezone(KST_TZ)
    official_cnt = sum(1 for rec, _, _ in combined if rec.transcript_source == "official_ko")
    translated_cnt = sum(1 for rec, _, _ in combined if rec.transcript_source == "translated_en")
    base_hint = base_url.rstrip("/") if base_url else ""

    def abs_url(fn: str) -> str:
        return f"{base_hint}/{fn}" if base_hint else fn

    rows = []
    for rec, pub_dt, cat in combined:
        rel_page = ted_page_relpath(rec.talk_url or rec.raw_link)
        badge = (
            '<span class="badge ok">공식 한글</span>'
            if rec.transcript_source == "official_ko"
            else '<span class="badge tr">자동 번역</span>'
        )
        date_str = pub_dt.astimezone(KST_TZ).strftime("%Y-%m-%d")
        rows.append(
            f"""<tr>
              <td class="time">{html.escape(date_str)}</td>
              <td class="sec">{html.escape(cat)}</td>
              <td><a href="{html.escape(rel_page, quote=True)}" target="_blank" rel="noopener">{html.escape(rec.title_ko)}</a> <a href="{html.escape(rec.talk_url, quote=True)}" target="_blank" rel="noopener" style="font-size:0.78em;opacity:0.7;">[영상]</a></td>
              <td class="src">{html.escape(rec.speaker)}</td>
              <td>{badge}</td>
            </tr>"""
        )

    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>TED Talks 한글 대본 RSS</title>
  <link rel="alternate" type="application/rss+xml" title="TED 한글 대본 통합" href="{html.escape(abs_url('ted.rss'), quote=True)}" />
  <link rel="alternate" type="application/rss+xml" title="TED Talks Daily 최신" href="{html.escape(abs_url('ted-latest.rss'), quote=True)}" />
  <link rel="alternate" type="application/rss+xml" title="TEDTalks 사회와 문화 전체" href="{html.escape(abs_url('ted-society.rss'), quote=True)}" />
  <style>
    :root {{ color-scheme: light dark; --bg:#0f172a; --card:#1e293b; --fg:#f8fafc; --muted:#94a3b8; --accent:#f43f5e; --ok:#22c55e; --tr:#38bdf8; --border:#334155; }}
    @media (prefers-color-scheme: light) {{ :root {{ --bg:#f8fafc; --card:#ffffff; --fg:#0f172a; --muted:#475569; --accent:#e11d48; --ok:#16a34a; --tr:#0284c7; --border:#e2e8f0; }} }}
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background:var(--bg); color:var(--fg); margin:0; padding:2rem 1rem; line-height:1.5; }}
    .wrap {{ max-width:980px; margin:0 auto; }}
    h1 {{ margin:0 0 .4rem; font-size:1.75rem; }}
    .sub {{ color:var(--muted); margin:0 0 1.5rem; font-size:.95rem; }}
    .feeds {{ display:grid; grid-template-columns:repeat(auto-fit, minmax(260px,1fr)); gap:1rem; margin-bottom:1.25rem; }}
    .card {{ background:var(--card); border:1px solid var(--border); border-radius:12px; padding:1rem 1.2rem; }}
    .card h2 {{ margin:0 0 .35rem; font-size:1.05rem; }}
    .card p {{ margin:0 0 .75rem; color:var(--muted); font-size:.88rem; }}
    .url-row {{ display:flex; gap:.5rem; align-items:center; }}
    .url-row input {{ flex:1; min-width:0; padding:.45rem .6rem; border-radius:8px; border:1px solid var(--border); background:var(--bg); color:var(--fg); font-size:.82rem; }}
    button, .btn {{ padding:.45rem .75rem; border-radius:8px; border:none; background:var(--accent); color:#fff; font-weight:600; cursor:pointer; font-size:.82rem; text-decoration:none; display:inline-block; }}
    button:hover, .btn:hover {{ opacity:.9; text-decoration:none; }}
    .extra {{ display:flex; flex-wrap:wrap; gap:.75rem; align-items:center; margin-bottom:1.5rem; font-size:.88rem; color:var(--muted); }}
    .stats {{ font-size:.9rem; color:var(--muted); margin-bottom:1rem; }}
    table {{ width:100%; border-collapse:collapse; background:var(--card); border:1px solid var(--border); border-radius:12px; overflow:hidden; font-size:.88rem; }}
    th, td {{ padding:.6rem .75rem; border-bottom:1px solid var(--border); text-align:left; }}
    th {{ color:var(--muted); font-weight:600; font-size:.8rem; }}
    a {{ color:var(--accent); text-decoration:none; }}
    a:hover {{ text-decoration:underline; }}
    .time, .src, .sec {{ white-space:nowrap; color:var(--muted); }}
    .badge {{ display:inline-block; padding:.15rem .45rem; border-radius:999px; font-size:.75rem; font-weight:600; white-space:nowrap; }}
    .badge.ok {{ background:rgba(34,197,94,.16); color:var(--ok); }}
    .badge.tr {{ background:rgba(56,189,248,.16); color:var(--tr); }}
  </style>
</head>
<body>
  <div class="wrap">
    <h1>TED Talks 한글 대본 RSS 구독</h1>
    <p class="sub">
      TEDTalks 사회와 문화 전체 강연 + TED Talks Daily 최신 공식 피드에서 한글 대본을 추출·번역해 제공합니다.
      (<a href="./">← Finviz 뉴스 RSS로 돌아가기</a>)
    </p>

    <div class="feeds">
      <div class="card">
        <h2>TED 통합 피드 (최신 + 사회와 문화)</h2>
        <p>총 {len(combined)}편 한글 대본 전체 구독</p>
        <div class="url-row">
          <input id="t-all" readonly value="{html.escape(abs_url('ted.rss'))}" />
          <button onclick="copyUrl('t-all', this)">복사</button>
        </div>
      </div>
      <div class="card">
        <h2>TED Talks Daily 최신</h2>
        <p>매일 올라오는 최신 공식 강연 {latest_count}편 (가벼움 · 추천)</p>
        <div class="url-row">
          <input id="t-latest" readonly value="{html.escape(abs_url('ted-latest.rss'))}" />
          <button onclick="copyUrl('t-latest', this)">복사</button>
        </div>
      </div>
      <div class="card">
        <h2>TEDTalks 사회와 문화</h2>
        <p>기존 팟캐스트 피드 전체 {society_count}편</p>
        <div class="url-row">
          <input id="t-soc" readonly value="{html.escape(abs_url('ted-society.rss'))}" />
          <button onclick="copyUrl('t-soc', this)">복사</button>
        </div>
      </div>
    </div>

    <div class="extra">
      <a class="btn" href="ted.opml" download="ted.opml">TED OPML 다운로드</a>
      <a class="btn" href="epub.html" style="background:#0284c7;">연도별 EPUB 다운로드 (1,819편)</a>
      <span>공식 한글 대본 {official_cnt}편 · 자동 한글 번역 {translated_cnt}편</span>
    </div>

    <div class="stats">
      최근 갱신: <strong>{now_kst.strftime('%Y-%m-%d %H:%M KST')}</strong> ({now_utc.strftime('%H:%M UTC')})
    </div>

    <table>
      <thead>
        <tr><th>날짜</th><th>분류</th><th>강연 제목 (클릭 시 한글 대본)</th><th>연사</th><th>대본</th></tr>
      </thead>
      <tbody>
        {"".join(rows)}
      </tbody>
    </table>
  </div>
  <script>
    const base = window.location.origin + window.location.pathname.replace(/ted\\.html$/, '').replace(/\\/?$/, '/');
    if (window.location.protocol.startsWith('http')) {{
      document.getElementById('t-all').value = base + 'ted.rss';
      document.getElementById('t-latest').value = base + 'ted-latest.rss';
      document.getElementById('t-soc').value = base + 'ted-society.rss';
    }}
    function copyUrl(id, btn) {{
      const el = document.getElementById(id);
      navigator.clipboard.writeText(el.value).then(() => {{
        const orig = btn.textContent;
        btn.textContent = '복사됨';
        setTimeout(() => btn.textContent = orig, 1500);
      }});
    }}
  </script>
</body>
</html>
"""


def load_ted_cache(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def save_ted_cache(path: Path, cache: dict[str, dict[str, Any]], max_entries: int = 800) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    sorted_items = sorted(
        cache.items(),
        key=lambda kv: float(kv[1].get("fetched_at", 0)),
        reverse=True,
    )[:max_entries]
    path.write_text(json.dumps(dict(sorted_items), ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate TED Korean transcript RSS feeds.")
    parser.add_argument("--out-dir", default="dist", help="Output directory")
    parser.add_argument("--cache-file", default="cache/ted_talks.json", help="Cache file path")
    parser.add_argument("--site-url", default=os.environ.get("SITE_URL", ""), help="GitHub Pages base URL")
    parser.add_argument("--daily-limit", type=int, default=35, help="Number of latest TED Talks Daily episodes to scan")
    parser.add_argument("--society-limit", type=int, default=None, help="Optional cap for society feed (default all)")
    parser.add_argument("--workers", type=int, default=6, help="Concurrent TED fetch/translate workers")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_path = Path(args.cache_file)
    cache = load_ted_cache(cache_path)

    with httpx.Client(headers=BROWSER_HEADERS, follow_redirects=True, timeout=30.0) as client:
        print(f"Fetching TED Society & Culture feed ({TED_SOCIETY_FEED_URL}) ...")
        society_items = parse_rss_feed_items(client, TED_SOCIETY_FEED_URL, "society", limit=args.society_limit)
        print(f"  Found {len(society_items)} Society & Culture talks.")

        print(f"Fetching TED Talks Daily official feed ({TED_DAILY_FEED_URL}) ...")
        daily_items = parse_rss_feed_items(client, TED_DAILY_FEED_URL, "daily", limit=args.daily_limit)
        print(f"  Found {len(daily_items)} recent TED Talks Daily items.")

    all_raw = daily_items + society_items
    now_ts = time.time()
    records_by_raw_link: dict[str, TedTalkRecord] = {}
    to_fetch: list[TedFeedItem] = []

    seen_raw: set[str] = set()
    for item in all_raw:
        if item.raw_link in seen_raw:
            continue
        seen_raw.add(item.raw_link)
        cached = cache.get(item.raw_link)
        if cached:
            rec = talk_from_cache_dict(cached)
            age_sec = now_ts - rec.fetched_at
            # Keep successful transcripts cached for 30 days (official) or 7 days (auto-translated, in case official KO arrives!)
            if rec.transcript_source == "official_ko" and rec.paragraphs_ko and age_sec < 30 * 86400:
                records_by_raw_link[item.raw_link] = rec
                continue
            if rec.transcript_source == "translated_en" and rec.paragraphs_ko and age_sec < 7 * 86400:
                records_by_raw_link[item.raw_link] = rec
                continue
            if rec.error == "not_a_ted_talk" and age_sec < 30 * 86400:
                records_by_raw_link[item.raw_link] = rec
                continue
            if rec.transcript_source == "none" and age_sec < 12 * 3600:
                records_by_raw_link[item.raw_link] = rec
                continue
        to_fetch.append(item)

    print(f"TED cache hits: {len(records_by_raw_link)}, fetching/translating {len(to_fetch)} talks...")

    if to_fetch:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            future_map = {pool.submit(fetch_ted_talk, it): it for it in to_fetch}
            done_cnt = 0
            for fut in concurrent.futures.as_completed(future_map):
                it = future_map[fut]
                rec = fut.result()
                records_by_raw_link[it.raw_link] = rec
                cache[it.raw_link] = asdict(rec)
                done_cnt += 1
                if done_cnt % 15 == 0 or done_cnt == len(to_fetch):
                    print(f"  Processed {done_cnt}/{len(to_fetch)} TED talks")

    save_ted_cache(cache_path, cache)

    def build_section(feed_items: list[TedFeedItem], label: str) -> list[tuple[TedTalkRecord, datetime, str]]:
        seen_talk: set[str] = set()
        out: list[tuple[TedTalkRecord, datetime, str]] = []
        for it in feed_items:
            rec = records_by_raw_link.get(it.raw_link)
            if not rec or not rec.paragraphs_ko or not rec.talk_url:
                continue
            if rec.talk_url in seen_talk:
                continue
            seen_talk.add(rec.talk_url)
            pub_dt = datetime.fromisoformat(it.pub_date_iso)
            out.append((rec, pub_dt, label))
        out.sort(key=lambda t: t[1], reverse=True)
        return out

    latest_entries = build_section(daily_items, "TED Talks Daily")
    society_entries = build_section(society_items, "사회와 문화")

    # Combined feed: latest + all society, deduplicated by talk_url, sorted newest first
    combined_map: dict[str, tuple[TedTalkRecord, datetime, str]] = {}
    for entry in latest_entries + society_entries:
        url_key = entry[0].talk_url
        if url_key not in combined_map:
            combined_map[url_key] = entry
    combined_entries = sorted(combined_map.values(), key=lambda t: t[1], reverse=True)

    base_url = args.site_url.rstrip("/")
    ted_dir = out_dir / "ted"
    ted_dir.mkdir(parents=True, exist_ok=True)

    for rec, pub_dt, cat in combined_entries:
        rel_path = ted_page_relpath(rec.talk_url or rec.raw_link)
        page_html = generate_ted_article_page(rec, pub_dt, base_url, cat)
        (out_dir / rel_path).write_text(page_html, encoding="utf-8")

    feeds = [
        (
            "ted.rss",
            "TED Talks 한글 대본 (최신 + 사회와 문화)",
            "TED Talks Daily 최신 강연 + TEDTalks 사회와 문화 전체 한글 대본 RSS 피드",
            combined_entries,
        ),
        (
            "ted-latest.rss",
            "TED Talks Daily 최신 (한글 대본)",
            "TED 공식 최신 강연 한글 대본 RSS 피드 (공식 한글 대본 우선, 미제공 시 자동 번역)",
            latest_entries,
        ),
        (
            "ted-society.rss",
            "TEDTalks 사회와 문화 전체 (한글 대본)",
            "TEDTalks 사회와 문화 전체 강연 한글 대본 RSS 피드",
            society_entries,
        ),
    ]

    for fname, title, desc, f_entries in feeds:
        self_url = f"{base_url}/{fname}" if base_url else ""
        xml_str = generate_ted_rss_xml(title, desc, self_url, base_url, f_entries)
        (out_dir / fname).write_text(xml_str, encoding="utf-8")

    (out_dir / "ted.opml").write_text(generate_ted_opml(base_url), encoding="utf-8")
    (out_dir / "ted.html").write_text(
        generate_ted_index_html(base_url, combined_entries, len(latest_entries), len(society_entries)),
        encoding="utf-8",
    )

    off_cnt = sum(1 for r, _, _ in combined_entries if r.transcript_source == "official_ko")
    tr_cnt = sum(1 for r, _, _ in combined_entries if r.transcript_source == "translated_en")
    print(
        f"Done! TED generated: ted.rss ({len(combined_entries)}), ted-latest.rss ({len(latest_entries)}), "
        f"ted-society.rss ({len(society_entries)}). Official KO={off_cnt}, Auto-translated={tr_cnt}."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
