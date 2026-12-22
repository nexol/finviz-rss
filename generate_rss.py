#!/usr/bin/env python3
"""Generate full-text RSS 2.0 feeds from https://finviz.com/news.

Outputs:
  - <out-dir>/rss.xml   (All: News + Blogs)
  - <out-dir>/news.xml  (Finviz News column)
  - <out-dir>/blogs.xml (Finviz Blogs column)
  - <out-dir>/index.html (Landing page with subscription links & status)
"""

from __future__ import annotations

import argparse
import concurrent.futures
import email.utils
import html
import json
import os
import re
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse
from zoneinfo import ZoneInfo

import httpx
import trafilatura
from bs4 import BeautifulSoup

FINVIZ_NEWS_URL = "https://finviz.com/news"
ET_TZ = ZoneInfo("America/New_York")
KST_TZ = ZoneInfo("Asia/Seoul")

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

SOURCE_DISPLAY_NAMES = {
    "cnbc": "CNBC",
    "bloomberg": "Bloomberg",
    "reuters": "Reuters",
    "bbc": "BBC",
    "wsj": "WSJ",
    "the-ny-times": "New York Times",
    "yahoo": "Yahoo Finance",
    "marketwatch": "MarketWatch",
    "fox-business": "Fox Business",
    "foxbusiness": "Fox Business",
    "seeking-alpha": "Seeking Alpha",
    "zero-hedge": "ZeroHedge",
    "barrons": "Barron's",
    "ft": "Financial Times",
    "cnn": "CNN",
    "investing": "Investing.com",
    "motley-fool": "Motley Fool",
    "benzinga": "Benzinga",
    "thestreet": "TheStreet",
    "ibd": "Investor's Business Daily",
    "semianalysis": "SemiAnalysis",
}

TRACKING_QUERY_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "at_medium",
    "at_campaign",
    "mod",
    "ocid",
    "cmpid",
    "ref",
    "ncid",
}

XML_ILLEGAL_RE = re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]")

# Paid / hard-paywall / login-wall news outlets excluded from the free full-text feed
PAYWALLED_DOMAINS = (
    "bloomberg.com",
    "wsj.com",
    "barrons.com",
    "ft.com",
    "nytimes.com",
    "reuters.com",
    "marketwatch.com",
    "seekingalpha.com",
    "economist.com",
    "theinformation.com",
    "investors.com",
    "businessinsider.com",
    "washingtonpost.com",
    "hbr.org",
    "theglobeandmail.com",
    "telegraph.co.uk",
    "thetimes.co.uk",
    "thetimes.com",
)

PAYWALL_TEXT_MARKERS = (
    "please verify you are a human",
    "enable javascript and cookies to continue",
    "access to this page has been denied",
    "pardon our interruption",
    "checking if the site connection is secure",
    "this post is for paid subscribers",
    "subscribe to continue reading",
    "already a paid subscriber",
    "sign in to read the full",
    "upgrade to paid",
    "become a paid subscriber",
    "this article is for subscribers",
    "for subscribers only",
    "unlock this article",
    "create a free account to continue reading",
)


def is_paywalled_url(url: str) -> bool:
    host = urlparse(url or "").netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    return any(host == d or host.endswith("." + d) for d in PAYWALLED_DOMAINS)


def is_paywall_or_non_article_content(content_html: str, url: str = "") -> bool:
    if not content_html:
        return True
    plain = BeautifulSoup(content_html, "lxml").get_text(" ", strip=True)
    plain_len = len(plain)
    if plain_len < 180:
        return True
    low = plain.lower()
    if plain_len < 2200 and any(marker in low for marker in PAYWALL_TEXT_MARKERS):
        return True
    # Fox Business /video/ pages often only scrape the live TV schedule sidebar
    if "foxbusiness.com/video/" in (url or "").lower() and "all times eastern" in low and "fox business channel" in low:
        return True
    return False


@dataclass
class NewsItem:
    section: str  # "News" or "Blogs"
    source: str
    time_label: str
    title: str
    url: str
    canonical_url: str
    pub_date_iso: str  # ISO 8601 UTC
    order_index: int


@dataclass
class ExtractedArticle:
    url: str
    final_url: str
    status_code: int
    full_text: bool
    content_html: str
    summary_text: str
    author: str
    image_url: str
    published_iso: str
    fetched_at: float
    error: str = ""


def clean_xml_text(text: str) -> str:
    return XML_ILLEGAL_RE.sub("", text or "")


def escape_cdata(text: str) -> str:
    return clean_xml_text(text).replace("]]>", "]]]]><![CDATA[>")


def normalize_url(raw_url: str) -> str:
    parsed = urlparse(raw_url.strip())
    if not parsed.scheme:
        return raw_url.strip()
    filtered_query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() not in TRACKING_QUERY_PARAMS
    ]
    return urlunparse(
        (
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            parsed.params,
            urlencode(filtered_query),
            "",
        )
    )


def format_source_name(slug: str, url: str) -> str:
    slug_clean = (slug or "").strip().lower()
    if slug_clean in SOURCE_DISPLAY_NAMES:
        return SOURCE_DISPLAY_NAMES[slug_clean]
    if slug_clean:
        return " ".join(part.capitalize() for part in slug_clean.split("-"))
    host = urlparse(url).netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    return host or "Finviz"


def parse_finviz_time(label: str, now_et: datetime, row_index: int) -> datetime:
    """Parse Finviz Eastern Time labels such as '04:06AM' or 'Dec-21'."""
    text = (label or "").strip()
    # Format 1: HH:MMAM / HH:MMPM (today in US Eastern Time)
    m_time = re.match(r"^(\d{1,2}):(\d{2})(AM|PM)$", text, re.IGNORECASE)
    if m_time:
        hour = int(m_time.group(1))
        minute = int(m_time.group(2))
        ampm = m_time.group(3).upper()
        if ampm == "PM" and hour != 12:
            hour += 12
        elif ampm == "AM" and hour == 12:
            hour = 0
        dt = now_et.replace(hour=hour, minute=minute, second=0, microsecond=0)
        # Handle midnight rollover (e.g. 11:55PM displayed at 12:05AM)
        if dt > now_et + timedelta(minutes=15):
            dt -= timedelta(days=1)
        return dt.astimezone(timezone.utc)

    # Format 2: Mon-DD (e.g., Dec-21)
    m_date = re.match(r"^([A-Za-z]{3})-(\d{1,2})$", text)
    if m_date:
        month_str, day_str = m_date.group(1), m_date.group(2)
        for year in (now_et.year, now_et.year - 1):
            try:
                parsed = datetime.strptime(f"{year}-{month_str}-{day_str}", "%Y-%b-%d")
                dt = parsed.replace(
                    hour=12, minute=0, second=0, tzinfo=ET_TZ
                ) - timedelta(seconds=row_index)
                if dt <= now_et + timedelta(days=2):
                    return dt.astimezone(timezone.utc)
            except ValueError:
                continue

    return (now_et - timedelta(seconds=row_index)).astimezone(timezone.utc)


def fetch_finviz_items(client: httpx.Client, limit_per_section: int | None = None) -> list[NewsItem]:
    resp = client.get(FINVIZ_NEWS_URL, timeout=20.0)
    resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "lxml")
    news_div = soup.find("div", id="news")
    if not news_div:
        raise RuntimeError("Could not locate #news container on Finviz page.")

    tables = news_div.select("table.styled-table-new")
    section_names = ["News", "Blogs"]
    now_et = datetime.now(ET_TZ)

    items: list[NewsItem] = []
    seen_urls: set[str] = set()

    for idx, tbl in enumerate(tables[:2]):
        section = section_names[idx] if idx < len(section_names) else f"Section-{idx}"
        rows = tbl.select("tr.news_table-row")
        added_in_section = 0

        for row_idx, row in enumerate(rows):
            link = row.select_one("a.nn-tab-link")
            if not link:
                continue
            href = (link.get("href") or "").strip()
            title = link.get_text(" ", strip=True)
            if not href or not title:
                continue
            # Skip internal Finviz promo links if any ever appear
            if href.startswith("/") or "finviz.com/elite" in href.lower():
                continue

            canonical = normalize_url(href)
            if canonical in seen_urls:
                continue
            seen_urls.add(canonical)

            date_td = row.select_one("td.news_date-cell")
            time_label = date_td.get_text(strip=True) if date_td else ""

            use_tag = row.select_one("use")
            icon_href = use_tag.get("href", "") if use_tag else ""
            source_slug = ""
            if "#" in icon_href:
                source_slug = icon_href.split("#")[-1]
                source_slug = re.sub(r"-(light|dark)$", "", source_slug)
            source = format_source_name(source_slug, href)

            pub_dt = parse_finviz_time(time_label, now_et, row_idx)
            items.append(
                NewsItem(
                    section=section,
                    source=source,
                    time_label=time_label,
                    title=title,
                    url=href,
                    canonical_url=canonical,
                    pub_date_iso=pub_dt.isoformat(),
                    order_index=row_idx,
                )
            )
            added_in_section += 1
            if limit_per_section and added_in_section >= limit_per_section:
                break

    return items


def sanitize_html_fragment(raw_html: str, base_url: str = "") -> str:
    soup = BeautifulSoup(raw_html, "lxml")
    body = soup.body if soup.body else soup
    for tag in body.select("script, style, noscript, iframe, form, button, input"):
        tag.decompose()
    for tag in body.find_all(True):
        # Strip style/class/id/event/data attributes to reduce size and avoid W3C warnings
        for attr in list(tag.attrs):
            if attr in ("style", "class", "id", "srcset", "sizes", "loading", "decoding") or attr.startswith(("on", "data-")):
                del tag.attrs[attr]
        if tag.name == "a":
            href = (tag.get("href") or "").strip()
            if not href or href.lower().startswith(("javascript:", "mailto:", "#")):
                tag.unwrap()
                continue
            if base_url:
                tag["href"] = urljoin(base_url, href)
        elif tag.name == "img":
            src = (tag.get("src") or "").strip()
            if not src or src.lower().startswith("data:"):
                tag.decompose()
                continue
            if base_url:
                tag["src"] = urljoin(base_url, src)
    return body.decode_contents().strip()


def unwrap_trafilatura_html(raw_html: str, base_url: str = "") -> str:
    return sanitize_html_fragment(raw_html, base_url=base_url)


def extract_json_ld_info(soup: BeautifulSoup) -> tuple[str, str, str]:
    """Return (article_body, date_published, image_url) from JSON-LD if present."""
    article_body = ""
    date_published = ""
    image_url = ""

    for script in soup.select('script[type="application/ld+json"]'):
        raw = script.string or script.get_text()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue

        nodes: list[dict[str, Any]] = []
        if isinstance(data, dict):
            if "@graph" in data and isinstance(data["@graph"], list):
                nodes.extend(n for n in data["@graph"] if isinstance(n, dict))
            nodes.append(data)
        elif isinstance(data, list):
            nodes.extend(n for n in data if isinstance(n, dict))

        for node in nodes:
            if not article_body and isinstance(node.get("articleBody"), str):
                candidate = node["articleBody"].strip()
                if len(candidate) > 150:
                    article_body = candidate
            if not date_published and isinstance(node.get("datePublished"), str):
                date_published = node["datePublished"].strip()
            if not image_url and node.get("image"):
                img = node["image"]
                if isinstance(img, str):
                    image_url = img
                elif isinstance(img, dict) and isinstance(img.get("url"), str):
                    image_url = img["url"]
                elif isinstance(img, list) and img:
                    first = img[0]
                    if isinstance(first, str):
                        image_url = first
                    elif isinstance(first, dict) and isinstance(first.get("url"), str):
                        image_url = first["url"]

    return article_body, date_published, image_url


def extract_meta_info(soup: BeautifulSoup, base_url: str) -> tuple[str, str, str, str]:
    """Return (description, image_url, author, published_time) from meta tags."""
    def first_meta(selectors: list[str]) -> str:
        for sel in selectors:
            tag = soup.select_one(sel)
            if tag and tag.get("content"):
                val = str(tag.get("content")).strip()
                if val:
                    return val
        return ""

    desc = first_meta(
        [
            'meta[property="og:description"]',
            'meta[name="twitter:description"]',
            'meta[name="description"]',
        ]
    )
    img = first_meta(
        [
            'meta[property="og:image"]',
            'meta[name="twitter:image"]',
        ]
    )
    if img:
        img = urljoin(base_url, img)
    author = first_meta(
        [
            'meta[name="author"]',
            'meta[property="article:author"]',
        ]
    )
    pub_time = first_meta(
        [
            'meta[property="article:published_time"]',
            'meta[name="publish-date"]',
            'meta[name="pubdate"]',
            'meta[name="date"]',
        ]
    )
    return desc, img, author, pub_time


def parse_iso_datetime(value: str) -> datetime | None:
    if not value:
        return None
    val = value.strip()
    if val.endswith("Z"):
        val = val[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(val)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def text_to_html_paragraphs(text: str) -> str:
    paragraphs = [p.strip() for p in re.split(r"\n{2,}", text.strip()) if p.strip()]
    if not paragraphs:
        paragraphs = [line.strip() for line in text.splitlines() if line.strip()]
    return "\n".join(f"<p>{html.escape(p)}</p>" for p in paragraphs)


def fetch_and_extract_article(url: str) -> ExtractedArticle:
    now_ts = time.time()
    try:
        with httpx.Client(
            headers=BROWSER_HEADERS,
            follow_redirects=True,
            timeout=12.0,
        ) as client:
            resp = client.get(url)
            status = resp.status_code
            final_url = str(resp.url)
            page_html = resp.text if resp.text else ""
    except Exception as exc:
        return ExtractedArticle(
            url=url,
            final_url=url,
            status_code=0,
            full_text=False,
            content_html="",
            summary_text="",
            author="",
            image_url="",
            published_iso="",
            fetched_at=now_ts,
            error=type(exc).__name__,
        )

    if status >= 400 or not page_html.strip():
        return ExtractedArticle(
            url=url,
            final_url=final_url,
            status_code=status,
            full_text=False,
            content_html="",
            summary_text="",
            author="",
            image_url="",
            published_iso="",
            fetched_at=now_ts,
            error=f"HTTP {status}",
        )

    soup = BeautifulSoup(page_html, "lxml")
    meta_desc, meta_img, meta_author, meta_pub = extract_meta_info(soup, final_url)
    ld_body, ld_pub, ld_img = extract_json_ld_info(soup)

    image_url = meta_img or ld_img
    published_iso = ""
    for candidate in (ld_pub, meta_pub):
        parsed_dt = parse_iso_datetime(candidate)
        if parsed_dt:
            published_iso = parsed_dt.isoformat()
            break

    extracted_html = ""
    author = meta_author
    try:
        traf_html = trafilatura.extract(
            page_html,
            url=final_url,
            output_format="html",
            include_comments=False,
            include_tables=True,
            include_images=True,
            include_links=True,
            include_formatting=True,
            favor_recall=True,
        )
        if traf_html:
            extracted_html = unwrap_trafilatura_html(traf_html, base_url=final_url)
        meta = trafilatura.extract_metadata(page_html, default_url=final_url)
        if meta:
            if not author and meta.author:
                author = meta.author
            if not image_url and meta.image:
                image_url = urljoin(final_url, meta.image)
            if not meta_desc and meta.description:
                meta_desc = meta.description
    except Exception:
        pass

    plain_len = len(BeautifulSoup(extracted_html, "lxml").get_text(" ", strip=True)) if extracted_html else 0

    # Fallback to JSON-LD articleBody if trafilatura missed the body
    if plain_len < 160 and len(ld_body) > plain_len:
        extracted_html = text_to_html_paragraphs(ld_body)
        plain_len = len(ld_body)

    full_text = (
        not is_paywalled_url(final_url)
        and not is_paywall_or_non_article_content(extracted_html, url=final_url)
    )
    if not full_text:
        extracted_html = ""

    return ExtractedArticle(
        url=url,
        final_url=final_url,
        status_code=status,
        full_text=full_text,
        content_html=extracted_html if full_text else "",
        summary_text=meta_desc,
        author=author,
        image_url=image_url,
        published_iso=published_iso,
        fetched_at=now_ts,
        error="" if full_text else "partial_or_restricted",
    )


def load_cache(cache_path: Path) -> dict[str, dict[str, Any]]:
    if not cache_path.exists():
        return {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def save_cache(cache_path: Path, cache: dict[str, dict[str, Any]], max_entries: int = 600) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    # Keep only the most recent max_entries items
    sorted_items = sorted(
        cache.items(),
        key=lambda kv: float(kv[1].get("fetched_at", 0)),
        reverse=True,
    )[:max_entries]
    pruned = dict(sorted_items)
    cache_path.write_text(
        json.dumps(pruned, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def build_item_html(item: NewsItem, article: ExtractedArticle) -> str:
    parts: list[str] = []
    meta_bits = [f"<strong>{html.escape(item.source)}</strong>", html.escape(item.section)]
    if article.author:
        meta_bits.append(f"By {html.escape(article.author)}")
    parts.append(f'<p>{" · ".join(meta_bits)}</p>')

    if article.full_text and article.content_html:
        cleaned_body = sanitize_html_fragment(article.content_html, base_url=article.final_url or item.url)
        if article.image_url and "<img" not in cleaned_body.lower():
            parts.append(
                f'<p><img src="{html.escape(article.image_url, quote=True)}" '
                f'alt="{html.escape(item.title, quote=True)}" /></p>'
            )
        parts.append(cleaned_body)
    else:
        if article.image_url:
            parts.append(
                f'<p><img src="{html.escape(article.image_url, quote=True)}" '
                f'alt="{html.escape(item.title, quote=True)}" /></p>'
            )
        if article.summary_text:
            parts.append(f"<p>{html.escape(article.summary_text)}</p>")
        parts.append(
            "<p><em>※ 이 기사는 유료 구독(페이월) 또는 언론사 접근 제한으로 본문 전체를 "
            "자동 추출하지 못했습니다. 아래 원문 링크에서 확인해 주세요.</em></p>"
        )

    parts.append(
        f'<hr /><p><a href="{html.escape(item.url, quote=True)}">원문 보기 ({html.escape(item.source)})</a></p>'
    )
    return "\n".join(parts)


def build_item_summary(item: NewsItem, article: ExtractedArticle, max_chars: int = 280) -> str:
    if article.summary_text:
        text = article.summary_text.strip()
    elif article.full_text and article.content_html:
        text = BeautifulSoup(article.content_html, "lxml").get_text(" ", strip=True)
    else:
        text = f"{item.source} ({item.section}) — {item.title}"
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    return clean_xml_text(text)


def resolve_item_pubdate(item: NewsItem, article: ExtractedArticle) -> datetime:
    finviz_dt = parse_iso_datetime(item.pub_date_iso) or datetime.now(timezone.utc)
    # If Finviz only gave a date like 'Dec-21' (no clock time), prefer article's exact timestamp
    if not re.match(r"^\d{1,2}:\d{2}(AM|PM)$", item.time_label, re.IGNORECASE):
        art_dt = parse_iso_datetime(article.published_iso)
        if art_dt:
            return art_dt
    return finviz_dt


def generate_rss_xml(
    feed_title: str,
    feed_description: str,
    self_url: str,
    entries: list[tuple[NewsItem, ExtractedArticle, datetime]],
) -> str:
    now_rfc = email.utils.format_datetime(datetime.now(timezone.utc))
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" '
        'xmlns:content="http://purl.org/rss/1.0/modules/content/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:atom="http://www.w3.org/2005/Atom">',
        "  <channel>",
        f"    <title>{html.escape(clean_xml_text(feed_title))}</title>",
        f"    <link>{html.escape(FINVIZ_NEWS_URL)}</link>",
        f"    <description>{html.escape(clean_xml_text(feed_description))}</description>",
        "    <language>en-us</language>",
        f"    <lastBuildDate>{now_rfc}</lastBuildDate>",
        "    <ttl>30</ttl>",
    ]
    if self_url:
        lines.append(
            f'    <atom:link href="{html.escape(self_url, quote=True)}" '
            'rel="self" type="application/rss+xml" />'
        )

    for item, article, pub_dt in entries:
        content_html = build_item_html(item, article)
        cdata = escape_cdata(content_html)
        summary_text = build_item_summary(item, article)
        pub_rfc = email.utils.format_datetime(pub_dt.astimezone(timezone.utc))
        title_text = clean_xml_text(f"[{item.source}] {item.title}")
        author_text = clean_xml_text(article.author or item.source)

        lines.extend(
            [
                "    <item>",
                f"      <title>{html.escape(title_text)}</title>",
                f"      <link>{html.escape(item.url)}</link>",
                f'      <guid isPermaLink="true">{html.escape(item.canonical_url)}</guid>',
                f"      <pubDate>{pub_rfc}</pubDate>",
                f"      <category>{html.escape(clean_xml_text(item.section))}</category>",
                f"      <category>{html.escape(clean_xml_text(item.source))}</category>",
                f"      <dc:creator>{html.escape(author_text)}</dc:creator>",
                f"      <description>{html.escape(summary_text)}</description>",
                f"      <content:encoded><![CDATA[{cdata}]]></content:encoded>",
                "    </item>",
            ]
        )

    lines.extend(["  </channel>", "</rss>", ""])
    return "\n".join(lines)


def generate_atom_xml(
    feed_title: str,
    feed_subtitle: str,
    self_url: str,
    entries: list[tuple[NewsItem, ExtractedArticle, datetime]],
) -> str:
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    feed_id = self_url or f"{FINVIZ_NEWS_URL}#atom"
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<feed xmlns="http://www.w3.org/2005/Atom">',
        f"  <id>{html.escape(feed_id)}</id>",
        f"  <title>{html.escape(clean_xml_text(feed_title))}</title>",
        f"  <subtitle>{html.escape(clean_xml_text(feed_subtitle))}</subtitle>",
        f"  <updated>{now_iso}</updated>",
        f'  <link href="{html.escape(FINVIZ_NEWS_URL, quote=True)}" rel="alternate" type="text/html" />',
    ]
    if self_url:
        lines.append(
            f'  <link href="{html.escape(self_url, quote=True)}" rel="self" type="application/atom+xml" />'
        )

    for item, article, pub_dt in entries:
        content_html = build_item_html(item, article)
        summary_text = build_item_summary(item, article)
        updated_iso = pub_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        title_text = clean_xml_text(f"[{item.source}] {item.title}")
        author_text = clean_xml_text(article.author or item.source)

        lines.extend(
            [
                "  <entry>",
                f"    <id>{html.escape(item.canonical_url)}</id>",
                f"    <title>{html.escape(title_text)}</title>",
                f'    <link href="{html.escape(item.url, quote=True)}" rel="alternate" type="text/html" />',
                f"    <updated>{updated_iso}</updated>",
                f"    <published>{updated_iso}</published>",
                f"    <author><name>{html.escape(author_text)}</name></author>",
                f'    <category term="{html.escape(clean_xml_text(item.section), quote=True)}" />',
                f'    <category term="{html.escape(clean_xml_text(item.source), quote=True)}" />',
                f"    <summary>{html.escape(summary_text)}</summary>",
                f'    <content type="html"><![CDATA[{escape_cdata(content_html)}]]></content>',
                "  </entry>",
            ]
        )

    lines.extend(["</feed>", ""])
    return "\n".join(lines)


def generate_opml(site_url: str) -> str:
    base = site_url.rstrip("/") if site_url else "https://nexol.github.io/finviz-rss"
    now_rfc = email.utils.format_datetime(datetime.now(timezone.utc))
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<opml version="2.0">
  <head>
    <title>Finviz News Full-Text RSS Feeds</title>
    <dateCreated>{now_rfc}</dateCreated>
  </head>
  <body>
    <outline text="Finviz" title="Finviz">
      <outline type="rss" text="Finviz News &amp; Blogs (Full Text)" title="Finviz News &amp; Blogs (Full Text)" xmlUrl="{html.escape(base + '/feed.rss', quote=True)}" htmlUrl="{html.escape(FINVIZ_NEWS_URL, quote=True)}" />
      <outline type="rss" text="Finviz News (Full Text)" title="Finviz News (Full Text)" xmlUrl="{html.escape(base + '/news.rss', quote=True)}" htmlUrl="{html.escape(FINVIZ_NEWS_URL, quote=True)}" />
      <outline type="rss" text="Finviz Blogs (Full Text)" title="Finviz Blogs (Full Text)" xmlUrl="{html.escape(base + '/blogs.rss', quote=True)}" htmlUrl="{html.escape(FINVIZ_NEWS_URL, quote=True)}" />
    </outline>
  </body>
</opml>
"""


def generate_index_html(
    site_url: str,
    all_entries: list[tuple[NewsItem, ExtractedArticle, datetime]],
    news_count: int,
    blogs_count: int,
) -> str:
    now_utc = datetime.now(timezone.utc)
    now_kst = now_utc.astimezone(KST_TZ)
    full_count = sum(1 for _, art, _ in all_entries if art.full_text)
    total_count = len(all_entries)
    pct = round((full_count / total_count) * 100) if total_count else 0

    rows_html = []
    for item, article, pub_dt in all_entries[:40]:
        badge = (
            '<span class="badge ok">원문 포함</span>'
            if article.full_text
            else '<span class="badge partial">요약/링크</span>'
        )
        kst_str = pub_dt.astimezone(KST_TZ).strftime("%m-%d %H:%M")
        rows_html.append(
            f"""<tr>
              <td class="time">{html.escape(kst_str)}</td>
              <td class="src">{html.escape(item.source)}</td>
              <td class="sec">{html.escape(item.section)}</td>
              <td><a href="{html.escape(item.url, quote=True)}" target="_blank" rel="noopener">{html.escape(item.title)}</a></td>
              <td>{badge}</td>
            </tr>"""
        )

    base_hint = site_url.rstrip("/") if site_url else ""
    def abs_url(fname: str) -> str:
        return f"{base_hint}/{fname}" if base_hint else fname

    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Finviz News Full-Text RSS</title>
  <link rel="alternate" type="application/rss+xml" title="Finviz All (News + Blogs)" href="{html.escape(abs_url('rss.xml'), quote=True)}" />
  <link rel="alternate" type="application/atom+xml" title="Finviz All (Atom)" href="{html.escape(abs_url('atom.xml'), quote=True)}" />
  <link rel="alternate" type="application/rss+xml" title="Finviz News" href="{html.escape(abs_url('news.xml'), quote=True)}" />
  <link rel="alternate" type="application/rss+xml" title="Finviz Blogs" href="{html.escape(abs_url('blogs.xml'), quote=True)}" />
  <style>
    :root {{ color-scheme: light dark; --bg:#0f172a; --card:#1e293b; --fg:#f8fafc; --muted:#94a3b8; --accent:#38bdf8; --ok:#22c55e; --warn:#f59e0b; --border:#334155; }}
    @media (prefers-color-scheme: light) {{ :root {{ --bg:#f8fafc; --card:#ffffff; --fg:#0f172a; --muted:#475569; --accent:#0284c7; --ok:#16a34a; --warn:#d97706; --border:#e2e8f0; }} }}
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background:var(--bg); color:var(--fg); margin:0; padding:2rem 1rem; line-height:1.5; }}
    .wrap {{ max-width:960px; margin:0 auto; }}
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
    .badge.partial {{ background:rgba(245,158,11,.16); color:var(--warn); }}
  </style>
</head>
<body>
  <div class="wrap">
    <h1>Finviz News 원문 RSS 구독</h1>
    <p class="sub">
      <a href="{FINVIZ_NEWS_URL}" target="_blank" rel="noopener">finviz.com/news</a>에서 유료·접근제한 뉴스를 제외하고 원문 전체를 읽을 수 있는 무료 기사만 모아 RSS 2.0 / Atom 1.0으로 제공합니다.
    </p>

    <div class="feeds">
      <div class="card">
        <h2>전체 피드 (News + Blogs)</h2>
        <p>최신 무료 원문 기사 {total_count}개 통합 구독</p>
        <div class="url-row">
          <input id="u-all" readonly value="{html.escape(abs_url('feed.rss'))}" />
          <button onclick="copyUrl('u-all', this)">복사</button>
        </div>
      </div>
      <div class="card">
        <h2>News 전용</h2>
        <p>Finviz News 무료 원문 기사 {news_count}개</p>
        <div class="url-row">
          <input id="u-news" readonly value="{html.escape(abs_url('news.rss'))}" />
          <button onclick="copyUrl('u-news', this)">복사</button>
        </div>
      </div>
      <div class="card">
        <h2>Blogs 전용</h2>
        <p>Finviz Blogs 무료 원문 글 {blogs_count}개</p>
        <div class="url-row">
          <input id="u-blogs" readonly value="{html.escape(abs_url('blogs.rss'))}" />
          <button onclick="copyUrl('u-blogs', this)">복사</button>
        </div>
      </div>
    </div>

    <div class="extra">
      <span>대체 형식:</span>
      <a href="rss.xml">rss.xml</a>
      <a href="news.xml">news.xml</a>
      <a href="blogs.xml">blogs.xml</a>
      <a href="atom.xml">atom.xml (Atom 1.0)</a>
      <a class="btn" href="finviz.opml" download="finviz.opml">OPML 다운로드 (Pluma 등 일괄 가져오기)</a>
    </div>

    <div class="stats">
      최근 갱신: <strong>{now_kst.strftime('%Y-%m-%d %H:%M KST')}</strong> ({now_utc.strftime('%H:%M UTC')}) ·
      무료 원문 기사: <strong>{full_count}건 (유료·접근제한 기사 제외)</strong>
    </div>

    <table>
      <thead>
        <tr><th>시간(KST)</th><th>출처</th><th>구분</th><th>제목</th><th>상태</th></tr>
      </thead>
      <tbody>
        {"".join(rows_html)}
      </tbody>
    </table>
  </div>
  <script>
    const base = window.location.origin + window.location.pathname.replace(/index\\.html$/, '').replace(/\\/?$/, '/');
    if (window.location.protocol.startsWith('http')) {{
      document.getElementById('u-all').value = base + 'feed.rss';
      document.getElementById('u-news').value = base + 'news.rss';
      document.getElementById('u-blogs').value = base + 'blogs.rss';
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


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate full-text RSS feeds from Finviz News.")
    parser.add_argument("--out-dir", default="dist", help="Output directory for RSS XML & HTML files")
    parser.add_argument("--cache-file", default="cache/articles.json", help="Path to article cache JSON")
    parser.add_argument("--site-url", default=os.environ.get("SITE_URL", ""), help="Public base URL of GitHub Pages")
    parser.add_argument("--limit", type=int, default=None, help="Optional max items per section to fetch")
    parser.add_argument("--max-all", type=int, default=60, help="Max items in combined rss.xml / atom.xml")
    parser.add_argument("--max-section", type=int, default=50, help="Max items in news.xml / blogs.xml")
    parser.add_argument("--workers", type=int, default=8, help="Concurrent article fetch workers")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_path = Path(args.cache_file)
    cache = load_cache(cache_path)

    print(f"Fetching {FINVIZ_NEWS_URL} ...")
    with httpx.Client(headers=BROWSER_HEADERS, follow_redirects=True, timeout=20.0) as client:
        raw_items = fetch_finviz_items(client, limit_per_section=args.limit)

    items = [item for item in raw_items if not is_paywalled_url(item.url)]
    skipped_paywall_domains = len(raw_items) - len(items)
    print(
        f"Discovered {len(raw_items)} items from Finviz News "
        f"(excluded {skipped_paywall_domains} paywalled-domain items, keeping {len(items)})."
    )

    now_ts = time.time()
    to_fetch: list[NewsItem] = []
    articles_by_key: dict[str, ExtractedArticle] = {}

    for item in items:
        cached = cache.get(item.canonical_url)
        if cached:
            age_sec = now_ts - float(cached.get("fetched_at", 0))
            is_full = bool(cached.get("full_text", False))
            # Reuse successful extractions for 7 days; retry failed ones after 6 hours
            if (is_full and age_sec < 7 * 86400) or (not is_full and age_sec < 6 * 3600):
                articles_by_key[item.canonical_url] = ExtractedArticle(**cached)
                continue
        to_fetch.append(item)

    print(f"Cache hits: {len(articles_by_key)}, fetching {len(to_fetch)} new/expired articles...")

    if to_fetch:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            future_map = {
                pool.submit(fetch_and_extract_article, item.url): item
                for item in to_fetch
            }
            done_count = 0
            for fut in concurrent.futures.as_completed(future_map):
                item = future_map[fut]
                article = fut.result()
                articles_by_key[item.canonical_url] = article
                cache[item.canonical_url] = asdict(article)
                done_count += 1
                if done_count % 20 == 0 or done_count == len(to_fetch):
                    print(f"  Fetched {done_count}/{len(to_fetch)} articles")

    save_cache(cache_path, cache)

    entries: list[tuple[NewsItem, ExtractedArticle, datetime]] = []
    skipped_unreadable = 0
    for item in items:
        art = articles_by_key[item.canonical_url]
        final_url = art.final_url or item.url
        if (
            not art.full_text
            or is_paywalled_url(final_url)
            or is_paywall_or_non_article_content(art.content_html, url=final_url)
        ):
            skipped_unreadable += 1
            continue
        pub_dt = resolve_item_pubdate(item, art)
        entries.append((item, art, pub_dt))

    entries.sort(key=lambda tup: tup[2], reverse=True)
    all_entries = entries[: args.max_all]
    news_entries = [e for e in entries if e[0].section == "News"][: args.max_section]
    blogs_entries = [e for e in entries if e[0].section == "Blogs"][: args.max_section]

    base_url = args.site_url.rstrip("/")
    rss_feeds = [
        (
            "rss.xml",
            "Finviz News & Blogs (Full Text)",
            "Free full-text RSS feed generated from https://finviz.com/news (paywalled articles excluded)",
            all_entries,
        ),
        (
            "feed.rss",
            "Finviz News & Blogs (Full Text)",
            "Free full-text RSS feed generated from https://finviz.com/news (paywalled articles excluded)",
            all_entries,
        ),
        (
            "news.xml",
            "Finviz News (Full Text)",
            "Free full-text RSS feed generated from https://finviz.com/news (News section, paywalled excluded)",
            news_entries,
        ),
        (
            "news.rss",
            "Finviz News (Full Text)",
            "Free full-text RSS feed generated from https://finviz.com/news (News section, paywalled excluded)",
            news_entries,
        ),
        (
            "blogs.xml",
            "Finviz Blogs (Full Text)",
            "Free full-text RSS feed generated from https://finviz.com/news (Blogs section, paywalled excluded)",
            blogs_entries,
        ),
        (
            "blogs.rss",
            "Finviz Blogs (Full Text)",
            "Free full-text RSS feed generated from https://finviz.com/news (Blogs section, paywalled excluded)",
            blogs_entries,
        ),
    ]

    for filename, title, desc, feed_entries in rss_feeds:
        self_url = f"{base_url}/{filename}" if base_url else ""
        xml_str = generate_rss_xml(title, desc, self_url, feed_entries)
        (out_dir / filename).write_text(xml_str, encoding="utf-8")

    atom_self = f"{base_url}/atom.xml" if base_url else ""
    atom_xml = generate_atom_xml(
        "Finviz News & Blogs (Full Text)",
        "Free full-text Atom feed generated from https://finviz.com/news (paywalled articles excluded)",
        atom_self,
        all_entries,
    )
    (out_dir / "atom.xml").write_text(atom_xml, encoding="utf-8")

    (out_dir / "finviz.opml").write_text(generate_opml(base_url), encoding="utf-8")

    index_html = generate_index_html(base_url, all_entries, len(news_entries), len(blogs_entries))
    (out_dir / "index.html").write_text(index_html, encoding="utf-8")

    print(
        f"Done! Excluded {skipped_paywall_domains} paywalled-domain + {skipped_unreadable} restricted/non-article items. "
        f"Generated feed.rss/rss.xml/atom.xml ({len(all_entries)}), "
        f"news.rss/news.xml ({len(news_entries)}), blogs.rss/blogs.xml ({len(blogs_entries)}), finviz.opml."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
