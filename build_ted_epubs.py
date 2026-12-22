#!/usr/bin/env python3
"""Collect all official Korean TED transcripts from TED Talks Daily (2017-2026)
and TEDTalks Society & Culture, then package them into yearly EPUB 3 books.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import email.utils
import html
import json
import re
import sys
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

TED_DAILY_FEED = "https://pa.tedcdn.com/feeds/talks.rss"
TED_SOCIETY_FEED = "http://feeds.feedburner.com/KoreanPodcastSocietyAndCulture"
TED_GRAPHQL_URL = "https://www.ted.com/graphql"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/html, */*",
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
}

GQL_HEADERS = {
    **HEADERS,
    "Content-Type": "application/json",
    "Origin": "https://www.ted.com",
    "Referer": "https://www.ted.com/",
}


def has_korean(text: str) -> bool:
    return any("\uac00" <= ch <= "\ud7a3" for ch in (text or ""))


def extract_slug(url: str) -> str:
    parsed = urlparse((url or "").strip())
    m = re.search(r"/talks/([^/?#]+)", parsed.path)
    return m.group(1) if m else ""


def extract_numeric_id_from_url(url: str) -> str:
    # e.g. shows.acast.com/ttd/episodes/tid118893tid or play.prx.org/...ted.com:119527
    m = re.search(r"tid(\d{3,7})tid", url)
    if m:
        return m.group(1)
    m2 = re.search(r"ted\.com(?::|%3A)(\d{3,7})", url, re.IGNORECASE)
    if m2:
        return m2.group(1)
    return ""


def parse_feed_year(pub_str: str) -> int:
    try:
        return email.utils.parsedate_to_datetime(pub_str.strip()).year
    except Exception:
        return 0


def resolve_short_url(url: str) -> tuple[str, str]:
    """Resolve go.ted.com shortlink to a ted.com/talks/<slug> slug (or empty string)."""
    try:
        with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=12.0) as client:
            r = client.head(url)
            slug = extract_slug(str(r.url))
            if slug:
                return url, slug
            if r.status_code >= 400:
                r2 = client.get(url)
                return url, extract_slug(str(r2.url))
    except Exception:
        pass
    return url, ""


def gql_post(client: httpx.Client, query: str, retries: int = 4) -> dict[str, Any]:
    for attempt in range(retries):
        try:
            r = client.post(TED_GRAPHQL_URL, headers=GQL_HEADERS, json={"query": query}, timeout=25.0)
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(1.5 * (attempt + 1))
                continue
            r.raise_for_status()
            return r.json()
        except Exception:
            if attempt == retries - 1:
                raise
            time.sleep(1.2 * (attempt + 1))
    return {}


def fetch_video_meta_batch(batch: list[tuple[str, str]]) -> dict[str, dict[str, Any]]:
    """Fetch video metadata via aliased GraphQL batch.

    Each tuple is (kind, value) where kind is 'slug' or 'id'.
    Returns dict keyed by f'{kind}:{value}'.
    """
    parts = []
    alias_map: dict[str, str] = {}
    for idx, (kind, val) in enumerate(batch):
        alias = f"v{idx}"
        key = f"{kind}:{val}"
        alias_map[alias] = key
        escaped = json.dumps(val)
        if kind == "slug":
            parts.append(
                f'{alias}: video(slug: {escaped}, language: "ko") '
                "{ id slug title presenterDisplayName duration publishedAt }"
            )
        else:
            parts.append(
                f'{alias}: video(id: {escaped}, language: "ko") '
                "{ id slug title presenterDisplayName duration publishedAt }"
            )
    query = "query BatchMeta {\n" + "\n".join(parts) + "\n}"
    out: dict[str, dict[str, Any]] = {}
    with httpx.Client(headers=GQL_HEADERS, timeout=25.0) as client:
        data = gql_post(client, query).get("data") or {}
    for alias, key in alias_map.items():
        v = data.get(alias)
        if isinstance(v, dict) and v.get("id"):
            out[key] = v
    return out


def fetch_transcript_batch(video_ids: list[str]) -> dict[str, list[str]]:
    """Fetch official Korean transcripts via aliased GraphQL batch."""
    parts = []
    alias_map: dict[str, str] = {}
    for idx, vid in enumerate(video_ids):
        alias = f"t{idx}"
        alias_map[alias] = vid
        escaped = json.dumps(str(vid))
        parts.append(
            f'{alias}: translation(videoId: {escaped}, language: "ko") '
            "{ paragraphs { cues { text } } }"
        )
    query = "query BatchTr {\n" + "\n".join(parts) + "\n}"
    out: dict[str, list[str]] = {}
    with httpx.Client(headers=GQL_HEADERS, timeout=30.0) as client:
        data = gql_post(client, query).get("data") or {}
    for alias, vid in alias_map.items():
        tr = data.get(alias)
        paras: list[str] = []
        if isinstance(tr, dict):
            for p in tr.get("paragraphs") or []:
                cues = p.get("cues") or []
                joined = " ".join(
                    re.sub(r"\s+", " ", (c.get("text") or "")).strip()
                    for c in cues
                    if (c.get("text") or "").strip()
                ).strip()
                if joined:
                    paras.append(joined)
        out[vid] = paras
    return out


def load_json(path: Path) -> dict[str, Any]:
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def save_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def format_duration_sec(sec: Any) -> str:
    if isinstance(sec, (int, float)) and sec > 0:
        s = int(sec)
        return f"{s // 60}:{s % 60:02d}"
    return ""


def clean_xml_chars(text: str) -> str:
    return re.sub(r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]", "", text or "")


EPUB_CSS = """@charset "UTF-8";
body {
  font-family: -apple-system, BlinkMacSystemFont, "Apple SD Gothic Neo", "Noto Sans KR", "Malgun Gothic", sans-serif;
  line-height: 1.85;
  margin: 1.2em 1em;
  word-break: keep-all;
  color: #1a1a1a;
}
h1 {
  font-size: 1.45em;
  line-height: 1.35;
  margin: 0 0 0.45em 0;
  color: #111;
}
.meta {
  font-size: 0.88em;
  color: #555;
  border-left: 3px solid #e62b1e;
  padding: 0.35em 0.8em;
  margin: 0 0 1.4em 0;
  background: #f8f8f8;
}
p {
  margin: 0 0 1em 0;
  text-align: left;
}
.footer {
  margin-top: 2em;
  padding-top: 0.8em;
  border-top: 1px solid #ddd;
  font-size: 0.85em;
  color: #666;
}
.cover {
  text-align: center;
  margin-top: 20%;
}
.cover-badge {
  display: inline-block;
  background: #e62b1e;
  color: #fff;
  font-weight: bold;
  font-size: 1.4em;
  padding: 0.25em 0.7em;
  border-radius: 6px;
  letter-spacing: 0.05em;
}
.cover h1 {
  margin-top: 0.9em;
  font-size: 1.9em;
}
.cover p {
  text-align: center;
  color: #555;
  margin-top: 0.8em;
}
"""


def build_epub_for_year(
    year_label: str,
    talks: list[dict[str, Any]],
    out_path: Path,
) -> None:
    """Create a standards-compliant EPUB 3 (+ EPUB 2 NCX) file for a list of TED talks."""
    book_uuid = f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, f'ted-korean-epub-{year_label}')}"
    book_title = f"TED 한글 스크립트 모음집 ({year_label})"
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Sort talks chronologically (newest first or oldest first — chronological oldest->newest reads nicely like a book!)
    talks_sorted = sorted(talks, key=lambda t: (t.get("published_at") or "", t.get("id") or ""))

    cover_xhtml = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="ko" lang="ko">
<head>
  <meta charset="UTF-8" />
  <title>{html.escape(book_title)}</title>
  <link rel="stylesheet" type="text/css" href="style.css" />
</head>
<body>
  <div class="cover">
    <div class="cover-badge">TED</div>
    <h1>{html.escape(book_title)}</h1>
    <p>공식 한글 대본 수록 · 총 {len(talks_sorted)}편</p>
    <p>개인 학습 및 열람용 (CC BY-NC-ND · TED.com)</p>
  </div>
</body>
</html>
"""

    chapter_files: list[tuple[str, str, str, str]] = []  # (id, filename, toc_title, xhtml)
    for idx, talk in enumerate(talks_sorted, 1):
        cid = f"ch{idx:04d}"
        fname = f"talk_{idx:04d}.xhtml"
        title = clean_xml_chars(talk.get("title") or talk.get("fallback_title") or talk.get("slug") or f"Talk {idx}")
        speaker = clean_xml_chars(talk.get("speaker") or "TED")
        dur = format_duration_sec(talk.get("duration"))
        pub_date = (talk.get("published_at") or "")[:10]
        slug = talk.get("slug") or ""
        talk_url = f"https://www.ted.com/talks/{slug}" if slug else ""

        meta_bits = [f"연사: {html.escape(speaker)}"]
        if pub_date:
            meta_bits.append(f"게시일: {html.escape(pub_date)}")
        if dur:
            meta_bits.append(f"길이: {html.escape(dur)}")

        paras_html = "\n  ".join(
            f"<p>{html.escape(clean_xml_chars(p))}</p>"
            for p in talk.get("paragraphs_ko", [])
            if p and p.strip()
        )
        link_html = (
            f'<div class="footer">TED 원문 영상: <a href="{html.escape(talk_url, quote=True)}">{html.escape(talk_url)}</a></div>'
            if talk_url
            else ""
        )

        toc_title = f"{title} — {speaker}" if speaker and speaker not in title else title
        xhtml = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="ko" lang="ko">
<head>
  <meta charset="UTF-8" />
  <title>{html.escape(title)}</title>
  <link rel="stylesheet" type="text/css" href="style.css" />
</head>
<body>
  <h1>{html.escape(title)}</h1>
  <div class="meta">{" · ".join(meta_bits)}</div>
  {paras_html}
  {link_html}
</body>
</html>
"""
        chapter_files.append((cid, fname, toc_title, xhtml))

    # EPUB 3 Navigation Document (nav.xhtml)
    nav_items = ['      <li><a href="cover.xhtml">표지</a></li>']
    for _, fname, toc_title, _ in chapter_files:
        nav_items.append(f'      <li><a href="{fname}">{html.escape(toc_title)}</a></li>')

    nav_xhtml = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="ko" lang="ko">
<head>
  <meta charset="UTF-8" />
  <title>목차</title>
  <link rel="stylesheet" type="text/css" href="style.css" />
</head>
<body>
  <nav epub:type="toc" id="toc">
    <h1>목차 ({len(chapter_files)}편)</h1>
    <ol>
{chr(10).join(nav_items)}
    </ol>
  </nav>
</body>
</html>
"""

    # EPUB 2 NCX for legacy Kindle / e-ink compatibility
    ncx_points = [
        """    <navPoint id="navPoint-0" playOrder="1">
      <navLabel><text>표지</text></navLabel>
      <content src="cover.xhtml" />
    </navPoint>"""
    ]
    for idx, (_, fname, toc_title, _) in enumerate(chapter_files, 1):
        ncx_points.append(
            f"""    <navPoint id="navPoint-{idx}" playOrder="{idx + 1}">
      <navLabel><text>{html.escape(toc_title)}</text></navLabel>
      <content src="{fname}" />
    </navPoint>"""
        )

    toc_ncx = f"""<?xml version="1.0" encoding="UTF-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head>
    <meta name="dtb:uid" content="{html.escape(book_uuid)}" />
    <meta name="dtb:depth" content="1" />
    <meta name="dtb:totalPageCount" content="0" />
    <meta name="dtb:maxPageNumber" content="0" />
  </head>
  <docTitle><text>{html.escape(book_title)}</text></docTitle>
  <navMap>
{chr(10).join(ncx_points)}
  </navMap>
</ncx>
"""

    manifest_items = [
        '    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav" />',
        '    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml" />',
        '    <item id="css" href="style.css" media-type="text/css" />',
        '    <item id="cover" href="cover.xhtml" media-type="application/xhtml+xml" />',
    ]
    spine_items = [
        '    <itemref idref="cover" />',
        '    <itemref idref="nav" />',
    ]
    for cid, fname, _, _ in chapter_files:
        manifest_items.append(f'    <item id="{cid}" href="{fname}" media-type="application/xhtml+xml" />')
        spine_items.append(f'    <itemref idref="{cid}" />')

    content_opf = f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="BookId" xml:lang="ko">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="BookId">{html.escape(book_uuid)}</dc:identifier>
    <dc:title>{html.escape(book_title)}</dc:title>
    <dc:creator>TED Talks</dc:creator>
    <dc:language>ko</dc:language>
    <dc:description>TED 공식 한글 스크립트 모음집 ({year_label}, 총 {len(chapter_files)}편)</dc:description>
    <meta property="dcterms:modified">{now_iso}</meta>
  </metadata>
  <manifest>
{chr(10).join(manifest_items)}
  </manifest>
  <spine toc="ncx">
{chr(10).join(spine_items)}
  </spine>
</package>
"""

    container_xml = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml" />
  </rootfiles>
</container>
"""

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_path, "w") as zf:
        # EPUB spec requires 'mimetype' as the first uncompressed entry
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container_xml, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/style.css", EPUB_CSS, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/cover.xhtml", cover_xhtml, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/nav.xhtml", nav_xhtml, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/toc.ncx", toc_ncx, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/content.opf", content_opf, compress_type=zipfile.ZIP_DEFLATED)
        for _, fname, _, xhtml in chapter_files:
            zf.writestr(f"OEBPS/{fname}", xhtml, compress_type=zipfile.ZIP_DEFLATED)


def main() -> int:
    parser = argparse.ArgumentParser(description="Build yearly Korean TED transcript EPUB 3 books.")
    parser.add_argument("--cache-dir", default="cache/epub_build", help="Directory for resumable caches")
    parser.add_argument("--out-dir", default="epubs", help="Output directory for yearly EPUB files")
    parser.add_argument("--resolve-workers", type=int, default=16, help="Workers for shortlink resolution")
    parser.add_argument("--gql-workers", type=int, default=4, help="Workers for TED GraphQL batches")
    parser.add_argument("--batch-size", type=int, default=12, help="Aliases per GraphQL request")
    args = parser.parse_args()

    cache_dir = Path(args.cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    slug_cache_path = cache_dir / "shortlinks.json"
    meta_cache_path = cache_dir / "video_meta.json"
    tr_cache_path = cache_dir / "transcripts_ko.json"

    shortlinks: dict[str, str] = load_json(slug_cache_path)
    meta_cache: dict[str, Any] = load_json(meta_cache_path)
    tr_cache: dict[str, Any] = load_json(tr_cache_path)

    # 1. Fetch RSS catalogs
    print("Fetching TED Talks Daily + Society & Culture RSS feeds ...")
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=40.0) as client:
        r_daily = client.get(TED_DAILY_FEED)
        r_daily.raise_for_status()
        r_soc = client.get(TED_SOCIETY_FEED)
        r_soc.raise_for_status()

    direct_slugs: dict[str, str] = {}  # slug -> fallback title
    direct_ids: dict[str, str] = {}  # numeric_id -> fallback title
    to_resolve: dict[str, str] = {}  # short_url -> fallback title

    for raw_xml in (r_daily.content, r_soc.content):
        root = ET.fromstring(raw_xml)
        for it in root.findall("./channel/item"):
            link = (it.findtext("link") or "").strip()
            title = (it.findtext("title") or "").strip()
            if not link:
                continue
            slug = extract_slug(link)
            if slug:
                direct_slugs.setdefault(slug, title)
                continue
            num_id = extract_numeric_id_from_url(link)
            if num_id:
                direct_ids.setdefault(num_id, title)
                continue
            host = urlparse(link).netloc.lower()
            if host in ("go.ted.com", "tedtalks.social"):
                if link in shortlinks:
                    if shortlinks[link]:
                        direct_slugs.setdefault(shortlinks[link], title)
                else:
                    to_resolve.setdefault(link, title)

    print(
        f"Catalog parsed: {len(direct_slugs)} direct slugs, {len(direct_ids)} numeric IDs, "
        f"{len(to_resolve)} shortlinks to resolve (cached shortlinks: {len(shortlinks)})."
    )

    # 2. Resolve go.ted.com shortlinks concurrently
    if to_resolve:
        resolved_ok = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.resolve_workers) as pool:
            futs = [pool.submit(resolve_short_url, u) for u in to_resolve]
            done = 0
            for fut in concurrent.futures.as_completed(futs):
                u, slug = fut.result()
                shortlinks[u] = slug
                if slug:
                    direct_slugs.setdefault(slug, to_resolve[u])
                    resolved_ok += 1
                done += 1
                if done % 150 == 0 or done == len(to_resolve):
                    print(f"  Resolved shortlinks {done}/{len(to_resolve)} (talks found: {resolved_ok})")
                    save_json(slug_cache_path, shortlinks)
        save_json(slug_cache_path, shortlinks)

    # 3. Fetch TED GraphQL video metadata in batches
    all_keys: list[tuple[str, str]] = [("slug", s) for s in direct_slugs] + [("id", i) for i in direct_ids]
    missing_meta = [kv for kv in all_keys if f"{kv[0]}:{kv[1]}" not in meta_cache]
    print(f"Total unique talk targets: {len(all_keys)} (meta cache hits: {len(all_keys) - len(missing_meta)}, fetching: {len(missing_meta)})")

    if missing_meta:
        batches = [missing_meta[i : i + args.batch_size] for i in range(0, len(missing_meta), args.batch_size)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.gql_workers) as pool:
            fut_map = {pool.submit(fetch_video_meta_batch, b): b for b in batches}
            done_b = 0
            for fut in concurrent.futures.as_completed(fut_map):
                b = fut_map[fut]
                try:
                    res = fut.result()
                except Exception as exc:
                    print(f"  Meta batch error: {exc}")
                    res = {}
                for kind, val in b:
                    k = f"{kind}:{val}"
                    meta_cache[k] = res.get(k)  # None marks missing/invalid
                done_b += 1
                if done_b % 20 == 0 or done_b == len(batches):
                    print(f"  Fetched metadata batches {done_b}/{len(batches)}")
                    save_json(meta_cache_path, meta_cache)
        save_json(meta_cache_path, meta_cache)

    # Deduplicate resolved videos by TED video.id
    videos_by_id: dict[str, dict[str, Any]] = {}
    for kind, val in all_keys:
        v = meta_cache.get(f"{kind}:{val}")
        if not isinstance(v, dict) or not v.get("id"):
            continue
        vid = str(v["id"])
        if vid not in videos_by_id:
            fallback_t = direct_slugs.get(val, "") if kind == "slug" else direct_ids.get(val, "")
            videos_by_id[vid] = {
                "id": vid,
                "slug": v.get("slug") or (val if kind == "slug" else ""),
                "title": (v.get("title") or "").strip(),
                "fallback_title": fallback_t,
                "speaker": (v.get("presenterDisplayName") or "").strip(),
                "duration": v.get("duration") or 0,
                "published_at": (v.get("publishedAt") or "").strip(),
            }

    print(f"Deduplicated valid TED talks: {len(videos_by_id)}")

    # 4. Fetch official Korean transcripts in GraphQL batches
    missing_tr = [vid for vid in videos_by_id if vid not in tr_cache]
    print(f"Transcript cache hits: {len(videos_by_id) - len(missing_tr)}, fetching Korean transcripts for {len(missing_tr)} talks...")

    if missing_tr:
        tr_batches = [missing_tr[i : i + args.batch_size] for i in range(0, len(missing_tr), args.batch_size)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.gql_workers) as pool:
            fut_map = {pool.submit(fetch_transcript_batch, b): b for b in tr_batches}
            done_b = 0
            for fut in concurrent.futures.as_completed(fut_map):
                b = fut_map[fut]
                try:
                    res = fut.result()
                except Exception as exc:
                    print(f"  Transcript batch error: {exc}")
                    res = {}
                for vid in b:
                    tr_cache[vid] = res.get(vid, [])
                done_b += 1
                if done_b % 20 == 0 or done_b == len(tr_batches):
                    ko_so_far = sum(1 for v in tr_cache.values() if isinstance(v, list) and len(v) > 0)
                    print(f"  Fetched transcript batches {done_b}/{len(tr_batches)} (Korean transcripts found: {ko_so_far})")
                    save_json(tr_cache_path, tr_cache)
        save_json(tr_cache_path, tr_cache)

    # 5. Group talks with official Korean transcripts by publication year
    by_year: dict[str, list[dict[str, Any]]] = defaultdict(list)
    total_ko_talks = 0
    for vid, v in videos_by_id.items():
        paras = tr_cache.get(vid)
        if not isinstance(paras, list) or not paras:
            continue
        # Ensure it's genuinely Korean text
        sample_txt = " ".join(paras[:3])
        if not has_korean(sample_txt):
            continue
        pub = v.get("published_at") or ""
        yr_match = re.match(r"^(\d{4})", pub)
        yr_num = int(yr_match.group(1)) if yr_match else 0
        if yr_num >= 2017:
            yr_label = str(yr_num)
        elif yr_num > 0:
            yr_label = "2016_and_earlier"
        else:
            yr_label = "unknown"
        by_year[yr_label].append({**v, "paragraphs_ko": paras})
        total_ko_talks += 1

    print(f"\nFound {total_ko_talks} TED talks with official Korean transcripts across {len(by_year)} year groups!")

    manifest_summary = []
    for yr_label in sorted(by_year.keys(), reverse=True):
        talks_in_year = by_year[yr_label]
        epub_name = f"TED_Korean_{yr_label}.epub"
        epub_path = out_dir / epub_name
        build_epub_for_year(yr_label, talks_in_year, epub_path)
        # Validate archive integrity
        with zipfile.ZipFile(epub_path, "r") as zf:
            bad = zf.testzip()
            if bad is not None:
                raise RuntimeError(f"Corrupt EPUB {epub_name}: {bad}")
        size_kb = epub_path.stat().st_size / 1024
        print(f"  Built {epub_name:32s} | {len(talks_in_year):4d} talks | {size_kb:7.1f} KB")
        manifest_summary.append(
            {
                "year": yr_label,
                "filename": epub_name,
                "talks": len(talks_in_year),
                "size_bytes": epub_path.stat().st_size,
            }
        )

    # Also build a single convenience ZIP of all yearly EPUBs
    zip_all_path = out_dir / "TED_Korean_All_Years_EPUB.zip"
    with zipfile.ZipFile(zip_all_path, "w", compression=zipfile.ZIP_STORED) as zf:
        for item in manifest_summary:
            zf.write(out_dir / item["filename"], arcname=item["filename"])
    print(f"  Built {zip_all_path.name:32s} | {total_ko_talks:4d} talks | {zip_all_path.stat().st_size / (1024 * 1024):.2f} MB")

    (out_dir / "manifest.json").write_text(
        json.dumps(
            {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "total_talks": total_ko_talks,
                "books": manifest_summary,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
