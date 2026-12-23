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
import hashlib
import html
import json
import os
import re
import sys
import time
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse
from zoneinfo import ZoneInfo

import httpx
import trafilatura
from bs4 import BeautifulSoup

FINVIZ_NEWS_URL = "https://finviz.com/news"
FINVIZ_STOCKS_NEWS_URL = "https://finviz.com/news?v=3"
YAHOO_FINANCE_NEWS_URL = "https://finance.yahoo.com/news/"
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

DOMAIN_DISPLAY_NAMES = {
    "finance.yahoo.com": "Yahoo Finance",
    "cnbc.com": "CNBC",
    "bbc.co.uk": "BBC",
    "bbc.com": "BBC",
    "foxbusiness.com": "Fox Business",
    "fool.com": "Motley Fool",
    "benzinga.com": "Benzinga",
    "investing.com": "Investing.com",
    "insidermonkey.com": "Insider Monkey",
    "thestreet.com": "TheStreet",
    "zacks.com": "Zacks",
    "247wallst.com": "24/7 Wall St.",
    "zerohedge.com": "ZeroHedge",
    "realinvestmentadvice.com": "RIA",
    "abnormalreturns.com": "Abnormal Returns",
    "dailyreckoning.com": "Daily Reckoning",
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
    title_ko: str = ""
    content_html_ko: str = ""
    summary_ko: str = ""
    translated_ko: bool = False
    extract_ver: int = 1


ARTICLE_FIELDS = {f.name for f in fields(ExtractedArticle)}
GOOGLE_TRANSLATE_URL = "https://translate.googleapis.com/translate_a/single"
TRANSLATABLE_BLOCK_TAGS = ("h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "blockquote", "figcaption", "td", "th")


def article_from_cache_dict(data: dict[str, Any]) -> ExtractedArticle:
    filtered = {k: v for k, v in data.items() if k in ARTICLE_FIELDS}
    return ExtractedArticle(**filtered)


def google_translate_chunk(text: str, client: httpx.Client, retries: int = 3) -> str:
    """Translate an English text chunk into Korean using Google Translate free endpoint."""
    cleaned = text.strip()
    if not cleaned:
        return ""
    params = {"client": "gtx", "sl": "en", "tl": "ko", "dt": "t"}
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            resp = client.post(GOOGLE_TRANSLATE_URL, params=params, data={"q": cleaned}, timeout=15.0)
            if resp.status_code == 429:
                time.sleep(1.5 * (attempt + 1))
                continue
            resp.raise_for_status()
            payload = resp.json()
            if isinstance(payload, list) and payload and isinstance(payload[0], list):
                translated = "".join(seg[0] for seg in payload[0] if isinstance(seg, list) and seg and seg[0])
                if translated.strip():
                    time.sleep(0.12)
                    return translated.strip()
        except Exception as exc:
            last_err = exc
            time.sleep(0.8 * (attempt + 1))
    raise RuntimeError(f"Google Translate failed: {last_err}")


def split_long_text(text: str, max_len: int = 3200) -> list[str]:
    if len(text) <= max_len:
        return [text]
    sentences = re.split(r"(?<=[.!?])\s+", text)
    chunks: list[str] = []
    cur = ""
    for sent in sentences:
        if len(sent) > max_len:
            if cur:
                chunks.append(cur.strip())
                cur = ""
            for i in range(0, len(sent), max_len):
                chunks.append(sent[i : i + max_len])
        elif len(cur) + len(sent) + 1 > max_len:
            chunks.append(cur.strip())
            cur = sent
        else:
            cur = f"{cur} {sent}".strip() if cur else sent
    if cur:
        chunks.append(cur.strip())
    return chunks


def translate_single_block(text: str, client: httpx.Client) -> str:
    parts = split_long_text(text, max_len=3200)
    translated_parts = [google_translate_chunk(p, client) for p in parts]
    return " ".join(translated_parts).strip()


def translate_blocks_to_ko(texts: list[str], client: httpx.Client, max_batch_chars: int = 3400, max_batch_items: int = 12) -> list[str]:
    """Batch-translate leaf text blocks while preserving 1-to-1 alignment."""
    results: list[str] = []
    batch: list[str] = []
    batch_len = 0

    def flush_batch() -> None:
        nonlocal batch, batch_len
        if not batch:
            return
        if len(batch) == 1:
            results.append(translate_single_block(batch[0], client))
        else:
            joined = "\n\n".join(batch)
            translated = google_translate_chunk(joined, client)
            pieces = [p.strip() for p in re.split(r"\n{2,}", translated) if p.strip()]
            if len(pieces) == len(batch):
                results.extend(pieces)
            else:
                # Fallback to per-block translation to guarantee exact 1-to-1 alignment
                for single in batch:
                    results.append(translate_single_block(single, client))
        batch = []
        batch_len = 0

    for raw in texts:
        norm = re.sub(r"\s+", " ", raw).strip()
        if not norm:
            flush_batch()
            results.append("")
            continue
        if len(norm) > max_batch_chars:
            flush_batch()
            results.append(translate_single_block(norm, client))
            continue
        if batch and (batch_len + len(norm) + 2 > max_batch_chars or len(batch) >= max_batch_items):
            flush_batch()
        batch.append(norm)
        batch_len += len(norm) + 2

    flush_batch()
    return results


def translate_article_to_ko(item: NewsItem, article: ExtractedArticle) -> ExtractedArticle:
    """Translate article title and sanitized HTML body into Korean, preserving structure and images."""
    base_url = article.final_url or item.url
    cleaned_html = sanitize_html_fragment(article.content_html, base_url=base_url)
    soup = BeautifulSoup(f"<div>{cleaned_html}</div>", "lxml")
    container = soup.body.div if (soup.body and soup.body.div) else soup

    # Collect leaf block elements that contain translatable text
    target_tags = []
    for tag in container.find_all(TRANSLATABLE_BLOCK_TAGS):
        if tag.find(TRANSLATABLE_BLOCK_TAGS):
            continue
        text = re.sub(r"\s+", " ", tag.get_text(" ", strip=True)).strip()
        if len(text) < 2:
            continue
        target_tags.append((tag, text))

    # Index 0 is the headline, remaining indices are leaf HTML blocks
    texts_to_translate = [item.title] + [txt for _, txt in target_tags]

    try:
        with httpx.Client(headers=BROWSER_HEADERS, follow_redirects=True, timeout=15.0) as client:
            translated_list = translate_blocks_to_ko(texts_to_translate, client)
    except Exception:
        return article

    if not translated_list or len(translated_list) != len(texts_to_translate):
        return article

    title_ko = translated_list[0].strip() or item.title
    for (tag, _), ko_text in zip(target_tags, translated_list[1:]):
        if not ko_text:
            continue
        # Preserve any inline <img> tags inside the block before replacing text
        imgs = tag.find_all("img")
        detached_imgs = [img.extract() for img in imgs]
        tag.clear()
        for img in detached_imgs:
            tag.append(img)
        tag.append(ko_text)

    content_html_ko = container.decode_contents().strip()
    plain_ko = re.sub(r"\s+", " ", BeautifulSoup(content_html_ko, "lxml").get_text(" ", strip=True)).strip()
    summary_ko = (plain_ko[:279].rstrip() + "…") if len(plain_ko) > 280 else plain_ko

    article.title_ko = title_ko
    article.content_html_ko = content_html_ko
    article.summary_ko = summary_ko
    article.translated_ko = True
    return article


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
    if host in DOMAIN_DISPLAY_NAMES:
        return DOMAIN_DISPLAY_NAMES[host]
    for dom, label in DOMAIN_DISPLAY_NAMES.items():
        if host.endswith("." + dom):
            return label
    return host or "Finviz"


def parse_finviz_time(label: str, now_et: datetime, row_index: int) -> datetime:
    """Parse Finviz/Yahoo time labels: '04:06AM', 'Dec-21', '13 min', '2h ago', '1d ago'."""
    text = (label or "").strip()

    # Format 0: Relative times ('13 min', '2 hours', '16h ago', '1d ago', '45m ago')
    m_rel = re.search(
        r"(\d+)\s*(min|mins|minute|minutes|m|hr|hrs|hour|hours|h|day|days|d)(?:\s+ago)?\b",
        text,
        re.IGNORECASE,
    )
    if m_rel:
        val = int(m_rel.group(1))
        unit = m_rel.group(2).lower()
        if unit.startswith("m"):
            delta = timedelta(minutes=val)
        elif unit.startswith("h"):
            delta = timedelta(hours=val)
        else:
            delta = timedelta(days=val)
        return (now_et - delta - timedelta(seconds=row_index)).astimezone(timezone.utc)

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


def _parse_finviz_tables(
    html_text: str,
    section_names: list[str],
    now_et: datetime,
    seen_urls: set[str],
    limit_per_section: int | None = None,
) -> list[NewsItem]:
    soup = BeautifulSoup(html_text, "lxml")
    news_div = soup.find("div", id="news")
    if not news_div:
        return []

    tables = news_div.select("table.styled-table-new")
    items: list[NewsItem] = []

    for idx, tbl in enumerate(tables[: len(section_names)]):
        section = section_names[idx]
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


def fetch_finviz_items(client: httpx.Client, limit_per_section: int | None = None) -> list[NewsItem]:
    now_et = datetime.now(ET_TZ)
    seen_urls: set[str] = set()

    resp = client.get(FINVIZ_NEWS_URL, timeout=20.0)
    resp.raise_for_status()
    items = _parse_finviz_tables(resp.text, ["News", "Blogs"], now_et, seen_urls, limit_per_section)

    # Also scrape Finviz Stocks News (v=3), rich in free Yahoo Finance & stock news
    try:
        resp_v3 = client.get(FINVIZ_STOCKS_NEWS_URL, timeout=20.0)
        if resp_v3.status_code == 200:
            v3_items = _parse_finviz_tables(resp_v3.text, ["News"], now_et, seen_urls, limit_per_section)
            items.extend(v3_items)
    except Exception as exc:
        print(f"Warning: could not fetch Finviz v=3 stocks news: {exc}")

    return items


def fetch_yahoo_finance_items(
    client: httpx.Client,
    seen_urls: set[str],
    limit: int | None = None,
) -> list[NewsItem]:
    """Fetch free financial news articles directly from https://finance.yahoo.com/news/."""
    now_et = datetime.now(ET_TZ)
    items: list[NewsItem] = []
    try:
        resp = client.get(YAHOO_FINANCE_NEWS_URL, timeout=20.0)
        resp.raise_for_status()
    except Exception as exc:
        print(f"Warning: could not fetch Yahoo Finance news page: {exc}")
        return items

    soup = BeautifulSoup(resp.text, "lxml")
    for idx, box in enumerate(soup.select('section[data-testid="storyitem"], li.stream-item')):
        h = box.select_one("h3, h2")
        a = h.find_parent("a") if h else None
        if not a:
            a = box.select_one("a[href]")
        if not a or not a.get("href"):
            continue

        href = urljoin("https://finance.yahoo.com", a["href"]).split("?")[0]
        parsed = urlparse(href)
        if parsed.netloc != "finance.yahoo.com" or "/video/" in parsed.path:
            continue
        if not any(seg in parsed.path for seg in ("/news/", "/article/", "/articles/")):
            continue

        title = (h.get_text(" ", strip=True) if h else a.get_text(" ", strip=True)).strip()
        if len(title) < 15:
            continue

        canonical = normalize_url(href)
        if canonical in seen_urls:
            continue
        seen_urls.add(canonical)

        pub_el = box.select_one(".publishing")
        pub_txt = pub_el.get_text(" ", strip=True) if pub_el else ""
        # e.g. "Fortune • 13h ago" or "Yahoo Finance • 12h ago"
        time_label = pub_txt.split("•")[-1].strip() if "•" in pub_txt else pub_txt
        pub_dt = parse_finviz_time(time_label, now_et, idx)

        items.append(
            NewsItem(
                section="News",
                source="Yahoo Finance",
                time_label=time_label,
                title=title,
                url=href,
                canonical_url=canonical,
                pub_date_iso=pub_dt.isoformat(),
                order_index=idx,
            )
        )
        if limit and len(items) >= limit:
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


def extract_yahoo_finance_body(soup: BeautifulSoup, base_url: str) -> str:
    """Extract the complete Yahoo Finance article body including content inside read-more-wrapper."""
    container = soup.select_one('div[data-testid="article-body"]') or soup.select_one("div.body")
    if not container:
        return ""

    # Clone into an isolated BeautifulSoup fragment so we don't mutate the caller's soup
    frag = BeautifulSoup(str(container), "lxml")
    root = frag.select_one('div[data-testid="article-body"]') or frag.select_one("div.body")
    if not root:
        return ""

    for bad in root.select(
        'div.readmore, button, script, style, noscript, iframe, aside, '
        '[data-testid="inarticle-ad"], [data-testid^="ad-"], [data-testid$="-ad"], [data-testid="view-comments-button"]'
    ):
        bad.decompose()

    # Unwrap Yahoo's split wrappers so pre- and post-"Story Continues" blocks merge seamlessly
    for wrapper in root.select(
        'div.bodyItems-wrapper, div.read-more-wrapper, div[data-testid="read-more"], div.atoms-wrapper'
    ):
        wrapper.unwrap()

    kept_parts: list[str] = []
    allowed_tags = {"p", "h2", "h3", "h4", "ul", "ol", "blockquote", "figure", "table"}
    for child in root.find_all(recursive=False):
        if child.name not in allowed_tags:
            continue
        txt = child.get_text(" ", strip=True)
        low = txt.lower()
        # Stop at trailing related-links section
        if child.name == "p" and low in ("related:", "related stories", "recommended stories", "read more:"):
            break
        if child.name in ("p", "h2", "h3", "h4", "blockquote") and not txt and not child.find("img"):
            continue
        kept_parts.append(str(child))

    if not kept_parts:
        return ""
    return sanitize_html_fragment("\n".join(kept_parts), base_url=base_url)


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
    is_yahoo = "yahoo.com" in urlparse(final_url).netloc.lower()

    if is_yahoo:
        extracted_html = extract_yahoo_finance_body(soup, final_url)

    try:
        if not extracted_html:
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

    # Fallback to JSON-LD articleBody if extractor missed the body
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
        extract_ver=2 if is_yahoo else 1,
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


def save_cache(cache_path: Path, cache: dict[str, dict[str, Any]], max_entries: int = 1000) -> None:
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

    body_source = (
        article.content_html_ko
        if (article.translated_ko and article.content_html_ko)
        else article.content_html
    )

    if article.full_text and body_source:
        cleaned_body = sanitize_html_fragment(body_source, base_url=article.final_url or item.url)
        if article.image_url and "<img" not in cleaned_body.lower():
            parts.append(
                f'<p><img src="{html.escape(article.image_url, quote=True)}" '
                f'alt="{html.escape(article.title_ko or item.title, quote=True)}" /></p>'
            )
        parts.append(cleaned_body)
    else:
        if article.image_url:
            parts.append(
                f'<p><img src="{html.escape(article.image_url, quote=True)}" '
                f'alt="{html.escape(article.title_ko or item.title, quote=True)}" /></p>'
            )
        if article.summary_text:
            parts.append(f"<p>{html.escape(article.summary_text)}</p>")

    footer_bits = []
    if article.translated_ko and article.title_ko:
        footer_bits.append(f"원문 제목: {html.escape(item.title)}")
    footer_bits.append(
        f'<a href="{html.escape(item.url, quote=True)}">원문 보기 ({html.escape(item.source)})</a>'
    )
    parts.append(f'<hr /><p>{"<br />".join(footer_bits)}</p>')
    return "\n".join(parts)


def build_item_summary(item: NewsItem, article: ExtractedArticle, max_chars: int = 280) -> str:
    if article.translated_ko and article.summary_ko:
        text = article.summary_ko.strip()
    elif article.summary_text:
        text = article.summary_text.strip()
    elif article.full_text and article.content_html:
        text = BeautifulSoup(article.content_html, "lxml").get_text(" ", strip=True)
    else:
        text = f"{item.source} ({item.section}) — {item.title}"
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    return clean_xml_text(text)


def display_item_title(item: NewsItem, article: ExtractedArticle) -> str:
    headline = article.title_ko.strip() if (article.translated_ko and article.title_ko.strip()) else item.title
    return clean_xml_text(f"[{item.source}] {headline}")


def resolve_item_pubdate(item: NewsItem, article: ExtractedArticle) -> datetime:
    finviz_dt = parse_iso_datetime(item.pub_date_iso) or datetime.now(timezone.utc)
    # If Finviz only gave a date like 'Dec-21' (no clock time), prefer article's exact timestamp
    if not re.match(r"^\d{1,2}:\d{2}(AM|PM)$", item.time_label, re.IGNORECASE):
        art_dt = parse_iso_datetime(article.published_iso)
        if art_dt:
            return art_dt
    return finviz_dt


def article_page_relpath(canonical_url: str) -> str:
    digest = hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()[:16]
    return f"articles/{digest}.html"


def article_page_url(base_url: str, canonical_url: str, fallback_url: str) -> str:
    base = base_url.rstrip("/")
    if not base:
        return fallback_url
    return f"{base}/{article_page_relpath(canonical_url)}"


def generate_article_page_html(
    item: NewsItem,
    article: ExtractedArticle,
    pub_dt: datetime,
    base_url: str,
) -> str:
    ko_title = article.title_ko.strip() if (article.translated_ko and article.title_ko.strip()) else item.title
    summary = build_item_summary(item, article, max_chars=240)
    kst_str = pub_dt.astimezone(KST_TZ).strftime("%Y-%m-%d %H:%M KST")
    iso_pub = pub_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    page_url = article_page_url(base_url, item.canonical_url, item.url)

    body_source = (
        article.content_html_ko
        if (article.translated_ko and article.content_html_ko)
        else article.content_html
    )
    cleaned_body = sanitize_html_fragment(body_source, base_url=article.final_url or item.url)

    lead_img_html = ""
    if article.image_url and "<img" not in cleaned_body.lower():
        lead_img_html = (
            f'<figure><img src="{html.escape(article.image_url, quote=True)}" '
            f'alt="{html.escape(ko_title, quote=True)}" /></figure>'
        )

    og_image_tag = (
        f'\n  <meta property="og:image" content="{html.escape(article.image_url, quote=True)}" />'
        if article.image_url
        else ""
    )
    author_text = article.author or item.source
    meta_line = f"{html.escape(item.source)} · {html.escape(item.section)}"
    if article.author:
        meta_line += f" · By {html.escape(article.author)}"
    meta_line += f" · {html.escape(kst_str)}"

    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>[{html.escape(item.source)}] {html.escape(ko_title)}</title>
  <meta name="description" content="{html.escape(summary, quote=True)}" />
  <meta name="author" content="{html.escape(author_text, quote=True)}" />
  <meta property="og:type" content="article" />
  <meta property="og:title" content="{html.escape(ko_title, quote=True)}" />
  <meta property="og:description" content="{html.escape(summary, quote=True)}" />
  <meta property="og:url" content="{html.escape(page_url, quote=True)}" />{og_image_tag}
  <meta property="article:published_time" content="{iso_pub}" />
  <style>
    :root {{ color-scheme: light dark; --bg:#0f172a; --card:#1e293b; --fg:#f8fafc; --muted:#94a3b8; --accent:#38bdf8; --border:#334155; }}
    @media (prefers-color-scheme: light) {{ :root {{ --bg:#f8fafc; --card:#ffffff; --fg:#0f172a; --muted:#475569; --accent:#0284c7; --border:#e2e8f0; }} }}
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Noto Sans KR", sans-serif; background:var(--bg); color:var(--fg); margin:0; padding:1.5rem 1rem 3rem; line-height:1.75; }}
    main {{ max-width:760px; margin:0 auto; background:var(--card); border:1px solid var(--border); border-radius:14px; padding:1.75rem 1.5rem; }}
    h1 {{ margin:0 0 .6rem; font-size:1.55rem; line-height:1.35; }}
    .meta {{ color:var(--muted); font-size:.88rem; margin:0 0 1.4rem; }}
    article img {{ max-width:100%; height:auto; border-radius:8px; display:block; margin:1rem auto; }}
    article p {{ margin:0 0 1.05rem; }}
    article h2, article h3 {{ margin:1.6rem 0 .6rem; line-height:1.35; }}
    article blockquote {{ border-left:3px solid var(--accent); margin:1rem 0; padding:.2rem 1rem; color:var(--muted); }}
    footer {{ margin-top:2rem; padding-top:1rem; border-top:1px solid var(--border); font-size:.9rem; color:var(--muted); }}
    a {{ color:var(--accent); text-decoration:none; }}
    a:hover {{ text-decoration:underline; }}
  </style>
</head>
<body>
  <main>
    <article>
      <header>
        <h1>{html.escape(ko_title)}</h1>
        <p class="meta">{meta_line}</p>
      </header>
      {lead_img_html}
      <div class="article-body">
        {cleaned_body}
      </div>
      <footer>
        <p>원문 제목: {html.escape(item.title)}<br />
        <a href="{html.escape(item.url, quote=True)}" target="_blank" rel="noopener noreferrer">영문 원문 보기 ({html.escape(item.source)})</a></p>
      </footer>
    </article>
  </main>
</body>
</html>
"""


def generate_rss_xml(
    feed_title: str,
    feed_description: str,
    self_url: str,
    base_url: str,
    entries: list[tuple[NewsItem, ExtractedArticle, datetime]],
) -> str:
    now_rfc = email.utils.format_datetime(datetime.now(timezone.utc))
    channel_link = base_url.rstrip("/") + "/" if base_url else FINVIZ_NEWS_URL
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" '
        'xmlns:content="http://purl.org/rss/1.0/modules/content/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:atom="http://www.w3.org/2005/Atom">',
        "  <channel>",
        f"    <title>{html.escape(clean_xml_text(feed_title))}</title>",
        f"    <link>{html.escape(channel_link)}</link>",
        f"    <description>{html.escape(clean_xml_text(feed_description))}</description>",
        "    <language>ko</language>",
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
        title_text = display_item_title(item, article)
        author_text = clean_xml_text(article.author or item.source)
        hosted_url = article_page_url(base_url, item.canonical_url, item.url)

        lines.extend(
            [
                "    <item>",
                f"      <title>{html.escape(title_text)}</title>",
                f"      <link>{html.escape(hosted_url)}</link>",
                f'      <guid isPermaLink="true">{html.escape(hosted_url)}</guid>',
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
    base_url: str,
    entries: list[tuple[NewsItem, ExtractedArticle, datetime]],
) -> str:
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    feed_id = self_url or f"{FINVIZ_NEWS_URL}#atom"
    alt_link = base_url.rstrip("/") + "/" if base_url else FINVIZ_NEWS_URL
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<feed xmlns="http://www.w3.org/2005/Atom" xml:lang="ko">',
        f"  <id>{html.escape(feed_id)}</id>",
        f"  <title>{html.escape(clean_xml_text(feed_title))}</title>",
        f"  <subtitle>{html.escape(clean_xml_text(feed_subtitle))}</subtitle>",
        f"  <updated>{now_iso}</updated>",
        f'  <link href="{html.escape(alt_link, quote=True)}" rel="alternate" type="text/html" />',
    ]
    if self_url:
        lines.append(
            f'  <link href="{html.escape(self_url, quote=True)}" rel="self" type="application/atom+xml" />'
        )

    for item, article, pub_dt in entries:
        content_html = build_item_html(item, article)
        summary_text = build_item_summary(item, article)
        updated_iso = pub_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        title_text = display_item_title(item, article)
        author_text = clean_xml_text(article.author or item.source)
        hosted_url = article_page_url(base_url, item.canonical_url, item.url)

        lines.extend(
            [
                "  <entry>",
                f"    <id>{html.escape(hosted_url)}</id>",
                f"    <title>{html.escape(title_text)}</title>",
                f'    <link href="{html.escape(hosted_url, quote=True)}" rel="alternate" type="text/html" />',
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
    <title>Finviz &amp; Yahoo Finance 한글 원문 RSS 피드</title>
    <dateCreated>{now_rfc}</dateCreated>
  </head>
  <body>
    <outline text="Finviz &amp; Yahoo Finance" title="Finviz &amp; Yahoo Finance">
      <outline type="rss" text="Finviz 뉴스 &amp; 블로그 (한글 원문)" title="Finviz 뉴스 &amp; 블로그 (한글 원문)" xmlUrl="{html.escape(base + '/feed.rss', quote=True)}" htmlUrl="{html.escape(FINVIZ_NEWS_URL, quote=True)}" />
      <outline type="rss" text="Finviz 뉴스 (한글 원문)" title="Finviz 뉴스 (한글 원문)" xmlUrl="{html.escape(base + '/news.rss', quote=True)}" htmlUrl="{html.escape(FINVIZ_NEWS_URL, quote=True)}" />
      <outline type="rss" text="Yahoo Finance 뉴스 (한글 원문)" title="Yahoo Finance 뉴스 (한글 원문)" xmlUrl="{html.escape(base + '/yahoo.rss', quote=True)}" htmlUrl="{html.escape(YAHOO_FINANCE_NEWS_URL, quote=True)}" />
      <outline type="rss" text="Finviz 블로그 (한글 원문)" title="Finviz 블로그 (한글 원문)" xmlUrl="{html.escape(base + '/blogs.rss', quote=True)}" htmlUrl="{html.escape(FINVIZ_NEWS_URL, quote=True)}" />
    </outline>
  </body>
</opml>
"""


def generate_index_html(
    site_url: str,
    all_entries: list[tuple[NewsItem, ExtractedArticle, datetime]],
    news_count: int,
    yahoo_count: int,
    blogs_count: int,
) -> str:
    now_utc = datetime.now(timezone.utc)
    now_kst = now_utc.astimezone(KST_TZ)
    total_count = len(all_entries)
    ko_count = sum(1 for _, art, _ in all_entries if art.translated_ko)

    rows_html = []
    for item, article, pub_dt in all_entries[:40]:
        badge = (
            '<span class="badge ok">한글 원문</span>'
            if article.translated_ko
            else '<span class="badge partial">영문 원문</span>'
        )
        display_title = article.title_ko if (article.translated_ko and article.title_ko) else item.title
        rel_page = article_page_relpath(item.canonical_url)
        kst_str = pub_dt.astimezone(KST_TZ).strftime("%m-%d %H:%M")
        rows_html.append(
            f"""<tr>
              <td class="time">{html.escape(kst_str)}</td>
              <td class="src">{html.escape(item.source)}</td>
              <td class="sec">{html.escape(item.section)}</td>
              <td><a href="{html.escape(rel_page, quote=True)}" target="_blank" rel="noopener" title="{html.escape(item.title, quote=True)}">{html.escape(display_title)}</a> <a href="{html.escape(item.url, quote=True)}" target="_blank" rel="noopener" style="font-size:0.78em;opacity:0.7;">[원문]</a></td>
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
  <title>Finviz &amp; Yahoo Finance 한글 원문 RSS</title>
  <link rel="alternate" type="application/rss+xml" title="Finviz 뉴스 &amp; 블로그 (한글 원문)" href="{html.escape(abs_url('feed.rss'), quote=True)}" />
  <link rel="alternate" type="application/atom+xml" title="Finviz 뉴스 &amp; 블로그 (Atom)" href="{html.escape(abs_url('atom.xml'), quote=True)}" />
  <link rel="alternate" type="application/rss+xml" title="Finviz 뉴스 (한글 원문)" href="{html.escape(abs_url('news.rss'), quote=True)}" />
  <link rel="alternate" type="application/rss+xml" title="Yahoo Finance 뉴스 (한글 원문)" href="{html.escape(abs_url('yahoo.rss'), quote=True)}" />
  <link rel="alternate" type="application/rss+xml" title="Finviz 블로그 (한글 원문)" href="{html.escape(abs_url('blogs.rss'), quote=True)}" />
  <style>
    :root {{ color-scheme: light dark; --bg:#0f172a; --card:#1e293b; --fg:#f8fafc; --muted:#94a3b8; --accent:#38bdf8; --ok:#22c55e; --warn:#f59e0b; --border:#334155; }}
    @media (prefers-color-scheme: light) {{ :root {{ --bg:#f8fafc; --card:#ffffff; --fg:#0f172a; --muted:#475569; --accent:#0284c7; --ok:#16a34a; --warn:#d97706; --border:#e2e8f0; }} }}
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background:var(--bg); color:var(--fg); margin:0; padding:2rem 1rem; line-height:1.5; }}
    .wrap {{ max-width:980px; margin:0 auto; }}
    h1 {{ margin:0 0 .4rem; font-size:1.75rem; }}
    .sub {{ color:var(--muted); margin:0 0 1.5rem; font-size:.95rem; }}
    .feeds {{ display:grid; grid-template-columns:repeat(auto-fit, minmax(220px,1fr)); gap:1rem; margin-bottom:1.25rem; }}
    .card {{ background:var(--card); border:1px solid var(--border); border-radius:12px; padding:1rem 1.2rem; }}
    .card h2 {{ margin:0 0 .35rem; font-size:1.02rem; }}
    .card p {{ margin:0 0 .75rem; color:var(--muted); font-size:.86rem; }}
    .url-row {{ display:flex; gap:.5rem; align-items:center; }}
    .url-row input {{ flex:1; min-width:0; padding:.45rem .6rem; border-radius:8px; border:1px solid var(--border); background:var(--bg); color:var(--fg); font-size:.8rem; }}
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
    <h1>Finviz &amp; Yahoo Finance 한글 원문 RSS</h1>
    <p class="sub">
      <a href="{FINVIZ_NEWS_URL}" target="_blank" rel="noopener">finviz.com/news</a>(시장·종목 뉴스)와
      <a href="{YAHOO_FINANCE_NEWS_URL}" target="_blank" rel="noopener">Yahoo Finance</a>에서 유료 기사를 제외하고 무료 원문을 한글로 자동 번역해 제공합니다.
    </p>

    <div class="feeds">
      <div class="card">
        <h2>전체 피드 (통합)</h2>
        <p>최신 한글 원문 기사 {total_count}개 통합 구독</p>
        <div class="url-row">
          <input id="u-all" readonly value="{html.escape(abs_url('feed.rss'))}" />
          <button onclick="copyUrl('u-all', this)">복사</button>
        </div>
      </div>
      <div class="card">
        <h2>News 전용</h2>
        <p>Finviz 시장·종목 + Yahoo 뉴스 {news_count}개</p>
        <div class="url-row">
          <input id="u-news" readonly value="{html.escape(abs_url('news.rss'))}" />
          <button onclick="copyUrl('u-news', this)">복사</button>
        </div>
      </div>
      <div class="card">
        <h2>Yahoo Finance 전용</h2>
        <p>Yahoo Finance 무료 원문 기사 {yahoo_count}개</p>
        <div class="url-row">
          <input id="u-yahoo" readonly value="{html.escape(abs_url('yahoo.rss'))}" />
          <button onclick="copyUrl('u-yahoo', this)">복사</button>
        </div>
      </div>
      <div class="card">
        <h2>Blogs 전용</h2>
        <p>Finviz Blogs 한글 원문 글 {blogs_count}개</p>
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
      <a href="yahoo.xml">yahoo.xml</a>
      <a href="blogs.xml">blogs.xml</a>
      <a href="atom.xml">atom.xml</a>
      <a class="btn" href="finviz.opml" download="finviz.opml">OPML 다운로드</a>
      <a class="btn" href="ted.html" style="background:#e11d48;">TED 한글 대본 RSS →</a>
      <a class="btn" href="epub.html" style="background:#6366f1;">TED EPUB (1,819편)</a>
    </div>

    <div class="stats">
      최근 갱신: <strong>{now_kst.strftime('%Y-%m-%d %H:%M KST')}</strong> ({now_utc.strftime('%H:%M UTC')}) ·
      한글 번역 완료: <strong>{ko_count}/{total_count}건 (유료·접근제한 기사 제외)</strong>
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
      document.getElementById('u-yahoo').value = base + 'yahoo.rss';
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
    parser = argparse.ArgumentParser(description="Generate Korean full-text RSS feeds from Finviz News & Yahoo Finance.")
    parser.add_argument("--out-dir", default="dist", help="Output directory for RSS XML & HTML files")
    parser.add_argument("--cache-file", default="cache/articles.json", help="Path to article cache JSON")
    parser.add_argument("--site-url", default=os.environ.get("SITE_URL", ""), help="Public base URL of GitHub Pages")
    parser.add_argument("--limit", type=int, default=None, help="Optional max items per section to fetch")
    parser.add_argument("--max-all", type=int, default=60, help="Max items in combined rss.xml / atom.xml")
    parser.add_argument("--max-section", type=int, default=50, help="Max items in news.rss / yahoo.rss / blogs.rss")
    parser.add_argument("--workers", type=int, default=8, help="Concurrent article fetch workers")
    parser.add_argument("--translate-workers", type=int, default=3, help="Concurrent Google Translate workers")
    parser.add_argument("--no-translate", action="store_true", help="Skip Korean translation")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_path = Path(args.cache_file)
    cache = load_cache(cache_path)

    print(f"Fetching {FINVIZ_NEWS_URL}, {FINVIZ_STOCKS_NEWS_URL}, and {YAHOO_FINANCE_NEWS_URL} ...")
    with httpx.Client(headers=BROWSER_HEADERS, follow_redirects=True, timeout=20.0) as client:
        finviz_items = fetch_finviz_items(client, limit_per_section=args.limit)
        seen_urls = {it.canonical_url for it in finviz_items}
        yahoo_direct_items = fetch_yahoo_finance_items(client, seen_urls, limit=args.limit)

    raw_items = finviz_items + yahoo_direct_items
    items = [item for item in raw_items if not is_paywalled_url(item.url)]
    skipped_paywall_domains = len(raw_items) - len(items)
    print(
        f"Discovered {len(raw_items)} items (Finviz={len(finviz_items)}, YahooDirect={len(yahoo_direct_items)}; "
        f"excluded {skipped_paywall_domains} paywalled-domain items, keeping {len(items)})."
    )

    now_ts = time.time()
    to_fetch: list[NewsItem] = []
    articles_by_key: dict[str, ExtractedArticle] = {}

    for item in items:
        cached = cache.get(item.canonical_url)
        if cached:
            age_sec = now_ts - float(cached.get("fetched_at", 0))
            is_full = bool(cached.get("full_text", False))
            is_yahoo_item = "yahoo.com" in urlparse(item.url).netloc.lower()
            ver_ok = (not is_yahoo_item) or int(cached.get("extract_ver", 1)) >= 2
            # Reuse successful extractions for 7 days; retry failed ones after 6 hours
            if ver_ok and ((is_full and age_sec < 7 * 86400) or (not is_full and age_sec < 6 * 3600)):
                articles_by_key[item.canonical_url] = article_from_cache_dict(cached)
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
    yahoo_entries = [
        e
        for e in entries
        if "yahoo.com" in urlparse(e[1].final_url or e[0].url).netloc.lower()
    ][: args.max_section]
    blogs_entries = [e for e in entries if e[0].section == "Blogs"][: args.max_section]

    # Translate only active feed entries that are not yet translated in cache
    if not args.no_translate:
        active_map: dict[str, tuple[NewsItem, ExtractedArticle]] = {}
        for item, art, _ in all_entries + news_entries + yahoo_entries + blogs_entries:
            if item.canonical_url not in active_map:
                active_map[item.canonical_url] = (item, art)

        to_translate = [
            (item, art)
            for item, art in active_map.values()
            if not art.translated_ko or not art.content_html_ko
        ]
        print(
            f"Translation cache hits: {len(active_map) - len(to_translate)}, "
            f"translating {len(to_translate)} articles to Korean..."
        )
        if to_translate:
            with concurrent.futures.ThreadPoolExecutor(max_workers=args.translate_workers) as pool:
                future_map = {
                    pool.submit(translate_article_to_ko, item, art): item
                    for item, art in to_translate
                }
                done_tr = 0
                for fut in concurrent.futures.as_completed(future_map):
                    item = future_map[fut]
                    translated_art = fut.result()
                    articles_by_key[item.canonical_url] = translated_art
                    cache[item.canonical_url] = asdict(translated_art)
                    done_tr += 1
                    if done_tr % 10 == 0 or done_tr == len(to_translate):
                        print(f"  Translated {done_tr}/{len(to_translate)} articles")

    save_cache(cache_path, cache)

    base_url = args.site_url.rstrip("/")

    # Generate standalone Korean HTML pages for every active article
    articles_dir = out_dir / "articles"
    articles_dir.mkdir(parents=True, exist_ok=True)
    written_pages: set[str] = set()
    for item, art, pub_dt in all_entries + news_entries + yahoo_entries + blogs_entries:
        rel_path = article_page_relpath(item.canonical_url)
        if rel_path in written_pages:
            continue
        written_pages.add(rel_path)
        page_html = generate_article_page_html(item, art, pub_dt, base_url)
        (out_dir / rel_path).write_text(page_html, encoding="utf-8")

    rss_feeds = [
        (
            "rss.xml",
            "Finviz & Yahoo Finance 뉴스·블로그 (한글 원문)",
            "Finviz 시장·종목 뉴스, Yahoo Finance, 블로그 무료 기사 한글 번역 RSS 피드",
            all_entries,
        ),
        (
            "feed.rss",
            "Finviz & Yahoo Finance 뉴스·블로그 (한글 원문)",
            "Finviz 시장·종목 뉴스, Yahoo Finance, 블로그 무료 기사 한글 번역 RSS 피드",
            all_entries,
        ),
        (
            "news.xml",
            "Finviz & Yahoo Finance 뉴스 (한글 원문)",
            "Finviz 시장·종목 뉴스 + Yahoo Finance 무료 기사 한글 번역 RSS 피드",
            news_entries,
        ),
        (
            "news.rss",
            "Finviz & Yahoo Finance 뉴스 (한글 원문)",
            "Finviz 시장·종목 뉴스 + Yahoo Finance 무료 기사 한글 번역 RSS 피드",
            news_entries,
        ),
        (
            "yahoo.xml",
            "Yahoo Finance 뉴스 (한글 원문)",
            "Yahoo Finance 무료 원문 한글 번역 RSS 피드",
            yahoo_entries,
        ),
        (
            "yahoo.rss",
            "Yahoo Finance 뉴스 (한글 원문)",
            "Yahoo Finance 무료 원문 한글 번역 RSS 피드",
            yahoo_entries,
        ),
        (
            "blogs.xml",
            "Finviz 블로그 (한글 원문)",
            "Finviz Blogs 섹션 무료 글 원문 한글 번역 RSS 피드",
            blogs_entries,
        ),
        (
            "blogs.rss",
            "Finviz 블로그 (한글 원문)",
            "Finviz Blogs 섹션 무료 글 원문 한글 번역 RSS 피드",
            blogs_entries,
        ),
    ]

    for filename, title, desc, feed_entries in rss_feeds:
        self_url = f"{base_url}/{filename}" if base_url else ""
        xml_str = generate_rss_xml(title, desc, self_url, base_url, feed_entries)
        (out_dir / filename).write_text(xml_str, encoding="utf-8")

    atom_self = f"{base_url}/atom.xml" if base_url else ""
    atom_xml = generate_atom_xml(
        "Finviz & Yahoo Finance 뉴스·블로그 (한글 원문)",
        "Finviz 시장·종목 뉴스, Yahoo Finance, 블로그 무료 기사 한글 번역 Atom 피드",
        atom_self,
        base_url,
        all_entries,
    )
    (out_dir / "atom.xml").write_text(atom_xml, encoding="utf-8")

    (out_dir / "finviz.opml").write_text(generate_opml(base_url), encoding="utf-8")

    index_html = generate_index_html(
        base_url,
        all_entries,
        len(news_entries),
        len(yahoo_entries),
        len(blogs_entries),
    )
    (out_dir / "index.html").write_text(index_html, encoding="utf-8")

    ko_ok = sum(1 for _, art, _ in all_entries if art.translated_ko)
    print(
        f"Done! Excluded {skipped_paywall_domains} paywalled-domain + {skipped_unreadable} restricted/non-article items. "
        f"Korean translated: {ko_ok}/{len(all_entries)}. "
        f"Generated {len(written_pages)} Korean article pages, feed.rss ({len(all_entries)}), "
        f"news.rss ({len(news_entries)}), yahoo.rss ({len(yahoo_entries)}), blogs.rss ({len(blogs_entries)}), finviz.opml."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
