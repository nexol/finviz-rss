#!/usr/bin/env python3
"""Generate English and Korean full-text RSS 2.0 feeds from Yahoo Finance.

Sources:
  - https://finance.yahoo.com/news/
  - https://finance.yahoo.com/economy/

Outputs under <out-dir>:
  - yahoo-ko.rss  (Yahoo Finance Korean full-text RSS 2.0 — primary Korean feed)
  - yahoo-en.rss  (Yahoo Finance English full-text RSS 2.0 — primary English feed)
  - yahoo.rss     (Alias of yahoo-ko.rss for existing subscribers)
  - yahoo.opml    (OPML 2.0 file with both Yahoo Finance EN & KO feeds)
  - articles/ko/<id>.html (Standalone Korean pages for Pluma Reader Mode)
  - articles/en/<id>.html (Standalone English pages for Pluma Reader Mode)
  - index.html    (Subscription landing page)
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

YAHOO_SOURCE_PAGES = (
    ("News", "https://finance.yahoo.com/news/"),
    ("Economy", "https://finance.yahoo.com/economy/"),
)
YAHOO_HOME_URL = "https://finance.yahoo.com/news/"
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

TRACKING_QUERY_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "guccounter",
    "guce_referrer",
    "guce_referrer_sig",
    "ncid",
    "ref",
}

XML_ILLEGAL_RE = re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]")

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
)

PAYWALL_TEXT_MARKERS = (
    "please verify you are a human",
    "enable javascript and cookies to continue",
    "access to this page has been denied",
    "pardon our interruption",
    "this post is for paid subscribers",
    "subscribe to continue reading",
    "already a paid subscriber",
    "sign in to read the full",
    "this article is for subscribers",
    "for subscribers only",
    "unlock this article",
)

TRANSLATABLE_BLOCK_TAGS = (
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "p",
    "li",
    "blockquote",
    "figcaption",
    "td",
    "th",
)


@dataclass
class NewsItem:
    section: str
    source: str
    time_label: str
    title: str
    url: str
    canonical_url: str
    pub_date_iso: str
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
    extract_ver: int = 2


ARTICLE_FIELDS = {f.name for f in fields(ExtractedArticle)}


def article_from_cache_dict(data: dict[str, Any]) -> ExtractedArticle:
    filtered = {k: v for k, v in data.items() if k in ARTICLE_FIELDS}
    return ExtractedArticle(**filtered)


def clean_xml_text(text: str) -> str:
    return XML_ILLEGAL_RE.sub("", text or "")


def escape_cdata(text: str) -> str:
    return clean_xml_text(text).replace("]]>", "]]]]><![CDATA[>")


def has_korean(text: str) -> bool:
    return any("\uac00" <= ch <= "\ud7a3" for ch in (text or ""))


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
    return False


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


def _translate_via_gtx(text: str, client: httpx.Client) -> str:
    resp = client.post(
        "https://translate.googleapis.com/translate_a/single",
        params={"client": "gtx", "sl": "en", "tl": "ko", "dt": "t"},
        data={"q": text},
        timeout=18.0,
    )
    resp.raise_for_status()
    payload = resp.json()
    if isinstance(payload, list) and payload and isinstance(payload[0], list):
        out = "".join(seg[0] for seg in payload[0] if isinstance(seg, list) and seg and seg[0])
        return out.strip()
    return ""


def _translate_via_clients5(text: str, client: httpx.Client) -> str:
    resp = client.post(
        "https://clients5.google.com/translate_a/t",
        params={"client": "dict-chrome-ex", "sl": "en", "tl": "ko"},
        data={"q": text},
        timeout=18.0,
    )
    resp.raise_for_status()
    payload = resp.json()
    if isinstance(payload, list) and payload:
        first = payload[0]
        if isinstance(first, str):
            return first.strip()
        if isinstance(first, list) and first and isinstance(first[0], str):
            return first[0].strip()
    return ""


def _translate_via_mobile(text: str, client: httpx.Client) -> str:
    if len(text) > 1800:
        return ""
    resp = client.get(
        "https://translate.google.com/m",
        params={"sl": "en", "tl": "ko", "q": text},
        timeout=18.0,
    )
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "lxml")
    box = soup.select_one("div.result-container")
    return box.get_text("\n", strip=True).strip() if box else ""


def google_translate_chunk(text: str, client: httpx.Client, retries: int = 2) -> str:
    """Translate English text into Korean with multi-endpoint Google Translate fallback."""
    cleaned = text.strip()
    if not cleaned:
        return ""

    endpoints = (
        ("clients5", _translate_via_clients5),
        ("gtx", _translate_via_gtx),
        ("mobile", _translate_via_mobile),
    )
    last_err: Exception | None = None
    for attempt in range(retries):
        for _, fn in endpoints:
            try:
                translated = fn(cleaned, client)
                if translated:
                    time.sleep(0.2)
                    return translated
            except httpx.HTTPStatusError as exc:
                last_err = exc
                if exc.response.status_code == 429:
                    time.sleep(1.5 * (attempt + 1))
                continue
            except Exception as exc:
                last_err = exc
                continue
        time.sleep(1.2 * (attempt + 1))

    raise RuntimeError(f"All free Google Translate endpoints failed: {last_err}")


def split_long_text(text: str, max_len: int = 3400) -> list[str]:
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
    parts = split_long_text(text, max_len=3400)
    translated_parts = [google_translate_chunk(p, client) for p in parts]
    return " ".join(translated_parts).strip()


def translate_blocks_to_ko(
    texts: list[str],
    client: httpx.Client,
    max_batch_chars: int = 3800,
    max_batch_items: int = 16,
) -> list[str]:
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


def sanitize_html_fragment(raw_html: str, base_url: str = "") -> str:
    soup = BeautifulSoup(raw_html, "lxml")
    body = soup.body if soup.body else soup
    for tag in body.select("script, style, noscript, iframe, form, button, input"):
        tag.decompose()
    for tag in body.find_all(True):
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


def translate_article_to_ko(item: NewsItem, article: ExtractedArticle) -> ExtractedArticle:
    """Translate article title and sanitized HTML body into Korean."""
    base_url = article.final_url or item.url
    cleaned_html = sanitize_html_fragment(article.content_html, base_url=base_url)
    soup = BeautifulSoup(f"<div>{cleaned_html}</div>", "lxml")
    container = soup.body.div if (soup.body and soup.body.div) else soup

    target_tags = []
    for tag in container.find_all(TRANSLATABLE_BLOCK_TAGS):
        if tag.find(TRANSLATABLE_BLOCK_TAGS):
            continue
        text = re.sub(r"\s+", " ", tag.get_text(" ", strip=True)).strip()
        if len(text) < 2:
            continue
        target_tags.append((tag, text))

    texts_to_translate = [item.title] + [txt for _, txt in target_tags]

    try:
        with httpx.Client(headers=BROWSER_HEADERS, follow_redirects=True, timeout=18.0) as client:
            translated_list = translate_blocks_to_ko(texts_to_translate, client)
    except Exception as exc:
        print(f"  [translate failed] {item.url}: {exc}")
        return article

    if not translated_list or len(translated_list) != len(texts_to_translate):
        print(f"  [translate mismatch] {item.url}: expected {len(texts_to_translate)}, got {len(translated_list)}")
        return article

    title_ko = translated_list[0].strip() or item.title
    for (tag, _), ko_text in zip(target_tags, translated_list[1:]):
        if not ko_text:
            continue
        imgs = tag.find_all("img")
        detached_imgs = [img.extract() for img in imgs]
        tag.clear()
        for img in detached_imgs:
            tag.append(img)
        tag.append(ko_text)

    content_html_ko = container.decode_contents().strip()
    plain_ko = re.sub(r"\s+", " ", BeautifulSoup(content_html_ko, "lxml").get_text(" ", strip=True)).strip()
    if not has_korean(plain_ko):
        print(f"  [translate non-korean] {item.url}")
        return article

    summary_ko = (plain_ko[:279].rstrip() + "…") if len(plain_ko) > 280 else plain_ko
    article.title_ko = title_ko
    article.content_html_ko = content_html_ko
    article.summary_ko = summary_ko
    article.translated_ko = True
    return article


def parse_relative_time(label: str, now_et: datetime, row_index: int) -> datetime:
    text = (label or "").strip()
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
    return (now_et - timedelta(seconds=row_index)).astimezone(timezone.utc)


def fetch_yahoo_finance_items(client: httpx.Client, limit: int | None = None) -> list[NewsItem]:
    """Collect free financial news articles directly from Yahoo Finance pages."""
    now_et = datetime.now(ET_TZ)
    seen_urls: set[str] = set()
    items: list[NewsItem] = []

    for section_label, page_url in YAHOO_SOURCE_PAGES:
        try:
            resp = client.get(page_url, timeout=20.0)
            resp.raise_for_status()
        except Exception as exc:
            print(f"Warning: could not fetch {page_url}: {exc}")
            continue

        soup = BeautifulSoup(resp.text, "lxml")

        # 1) Prefer structured stream items (preserve publisher & relative time)
        for idx, box in enumerate(soup.select('section[data-testid="storyitem"], li.stream-item')):
            h = box.select_one("h3, h2")
            a = h.find_parent("a") if h else box.select_one("a[href]")
            if not a or not a.get("href"):
                continue
            href = urljoin("https://finance.yahoo.com", a["href"]).split("?")[0]
            parsed = urlparse(href)
            if parsed.netloc != "finance.yahoo.com" or "/video/" in parsed.path:
                continue
            if not any(seg in parsed.path for seg in ("/news/", "/article/", "/articles/")):
                continue
            title = (h.get_text(" ", strip=True) if h else a.get_text(" ", strip=True)).strip()
            if len(title) < 20:
                continue
            canonical = normalize_url(href)
            if canonical in seen_urls:
                continue
            seen_urls.add(canonical)

            pub_el = box.select_one(".publishing")
            pub_txt = pub_el.get_text(" ", strip=True) if pub_el else ""
            publisher = "Yahoo Finance"
            time_label = ""
            if "•" in pub_txt:
                parts = [p.strip() for p in pub_txt.split("•")]
                if parts[0]:
                    publisher = parts[0]
                if len(parts) > 1:
                    time_label = parts[-1]
            else:
                time_label = pub_txt

            pub_dt = parse_relative_time(time_label, now_et, idx)
            items.append(
                NewsItem(
                    section=section_label,
                    source=publisher,
                    time_label=time_label,
                    title=title,
                    url=href,
                    canonical_url=canonical,
                    pub_date_iso=pub_dt.isoformat(),
                    order_index=len(items),
                )
            )
            if limit and len(items) >= limit:
                return items

        # 2) Also scan remaining Yahoo Finance article links on the page (hero cards, featured news)
        for idx, a in enumerate(soup.select("a[href]")):
            href = urljoin("https://finance.yahoo.com", a["href"]).split("?")[0]
            parsed = urlparse(href)
            if parsed.netloc != "finance.yahoo.com" or "/video/" in parsed.path:
                continue
            if not any(seg in parsed.path for seg in ("/news/", "/article/", "/articles/")):
                continue
            if not (href.endswith(".html") or "/articles/" in parsed.path or "/article/" in parsed.path):
                continue
            # Exclude evergreen personal-finance guide pages (insurance/student-loan FAQ)
            if "/personal-finance/" in parsed.path:
                continue
            h = a.select_one("h3, h2")
            title = (h.get_text(" ", strip=True) if h else a.get_text(" ", strip=True)).strip()
            if len(title) < 24:
                continue
            canonical = normalize_url(href)
            if canonical in seen_urls:
                continue
            seen_urls.add(canonical)
            pub_dt = (now_et - timedelta(minutes=30, seconds=idx)).astimezone(timezone.utc)
            items.append(
                NewsItem(
                    section=section_label,
                    source="Yahoo Finance",
                    time_label="",
                    title=title,
                    url=href,
                    canonical_url=canonical,
                    pub_date_iso=pub_dt.isoformat(),
                    order_index=len(items),
                )
            )
            if limit and len(items) >= limit:
                return items

    return items


def extract_json_ld_info(soup: BeautifulSoup) -> tuple[str, str, str]:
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
    def first_meta(selectors: list[str]) -> str:
        for sel in selectors:
            tag = soup.select_one(sel)
            if tag and tag.get("content"):
                val = str(tag.get("content")).strip()
                if val:
                    return val
        return ""

    desc = first_meta(['meta[property="og:description"]', 'meta[name="twitter:description"]', 'meta[name="description"]'])
    img = first_meta(['meta[property="og:image"]', 'meta[name="twitter:image"]'])
    if img:
        img = urljoin(base_url, img)
    author = first_meta(['meta[name="author"]', 'meta[property="article:author"]'])
    pub_time = first_meta(['meta[property="article:published_time"]', 'meta[name="publish-date"]', 'meta[name="pubdate"]', 'meta[name="date"]'])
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

    frag = BeautifulSoup(str(container), "lxml")
    root = frag.select_one('div[data-testid="article-body"]') or frag.select_one("div.body")
    if not root:
        return ""

    for bad in root.select(
        'div.readmore, button, script, style, noscript, iframe, aside, '
        '[data-testid="inarticle-ad"], [data-testid^="ad-"], [data-testid$="-ad"], [data-testid="view-comments-button"]'
    ):
        bad.decompose()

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
        with httpx.Client(headers=BROWSER_HEADERS, follow_redirects=True, timeout=15.0) as client:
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

    extracted_html = extract_yahoo_finance_body(soup, final_url)
    author = meta_author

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
                extracted_html = sanitize_html_fragment(traf_html, base_url=final_url)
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
    if plain_len < 160 and len(ld_body) > plain_len:
        extracted_html = text_to_html_paragraphs(ld_body)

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
        extract_ver=2,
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


def save_cache(cache_path: Path, cache: dict[str, dict[str, Any]], max_entries: int = 800) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    sorted_items = sorted(
        cache.items(),
        key=lambda kv: float(kv[1].get("fetched_at", 0)),
        reverse=True,
    )[:max_entries]
    cache_path.write_text(json.dumps(dict(sorted_items), ensure_ascii=False, indent=2), encoding="utf-8")


def article_page_relpath(canonical_url: str, lang: str) -> str:
    digest = hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()[:16]
    return f"articles/{lang}/{digest}.html"


def article_page_url(base_url: str, canonical_url: str, lang: str, fallback_url: str) -> str:
    base = base_url.rstrip("/")
    if not base:
        return fallback_url
    return f"{base}/{article_page_relpath(canonical_url, lang)}"


def build_item_html(item: NewsItem, article: ExtractedArticle, lang: str) -> str:
    is_ko = lang == "ko" and article.translated_ko and bool(article.content_html_ko)
    parts: list[str] = []
    meta_bits = [f"<strong>{html.escape(item.source)}</strong>", html.escape(item.section)]
    if article.author:
        meta_bits.append(f"By {html.escape(article.author)}")
    parts.append(f'<p>{" · ".join(meta_bits)}</p>')

    body_source = article.content_html_ko if is_ko else article.content_html
    cleaned_body = sanitize_html_fragment(body_source, base_url=article.final_url or item.url)
    alt_title = (article.title_ko if is_ko and article.title_ko else item.title)

    if article.image_url and "<img" not in cleaned_body.lower():
        parts.append(
            f'<p><img src="{html.escape(article.image_url, quote=True)}" '
            f'alt="{html.escape(alt_title, quote=True)}" /></p>'
        )
    parts.append(cleaned_body)

    if is_ko:
        footer = (
            f"원문 제목: {html.escape(item.title)}<br />"
            f'<a href="{html.escape(item.url, quote=True)}">Yahoo Finance 원문 보기</a>'
        )
    else:
        footer = f'<a href="{html.escape(item.url, quote=True)}">Read on Yahoo Finance</a>'
    parts.append(f"<hr /><p>{footer}</p>")
    return "\n".join(parts)


def build_item_summary(item: NewsItem, article: ExtractedArticle, lang: str, max_chars: int = 280) -> str:
    if lang == "ko" and article.translated_ko and article.summary_ko:
        text = article.summary_ko.strip()
    elif article.summary_text:
        text = article.summary_text.strip()
    else:
        text = BeautifulSoup(article.content_html, "lxml").get_text(" ", strip=True)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    return clean_xml_text(text)


def display_item_title(item: NewsItem, article: ExtractedArticle, lang: str) -> str:
    if lang == "ko" and article.translated_ko and article.title_ko.strip():
        headline = article.title_ko.strip()
    else:
        headline = item.title
    return clean_xml_text(f"[{item.source}] {headline}")


def generate_article_page_html(
    item: NewsItem,
    article: ExtractedArticle,
    pub_dt: datetime,
    base_url: str,
    lang: str,
) -> str:
    is_ko = lang == "ko" and article.translated_ko and bool(article.content_html_ko)
    title = article.title_ko.strip() if (is_ko and article.title_ko.strip()) else item.title
    summary = build_item_summary(item, article, lang, max_chars=240)
    kst_str = pub_dt.astimezone(KST_TZ).strftime("%Y-%m-%d %H:%M KST")
    iso_pub = pub_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    page_url = article_page_url(base_url, item.canonical_url, lang, item.url)

    body_source = article.content_html_ko if is_ko else article.content_html
    cleaned_body = sanitize_html_fragment(body_source, base_url=article.final_url or item.url)
    lead_img = ""
    if article.image_url and "<img" not in cleaned_body.lower():
        lead_img = (
            f'<figure><img src="{html.escape(article.image_url, quote=True)}" '
            f'alt="{html.escape(title, quote=True)}" /></figure>'
        )
    og_img = (
        f'\n  <meta property="og:image" content="{html.escape(article.image_url, quote=True)}" />'
        if article.image_url
        else ""
    )
    meta_line = f"{html.escape(item.source)} · {html.escape(item.section)}"
    if article.author:
        meta_line += f" · By {html.escape(article.author)}"
    meta_line += f" · {html.escape(kst_str)}"

    if is_ko:
        footer_html = (
            f'<p>원문 제목: {html.escape(item.title)}<br />'
            f'<a href="{html.escape(item.url, quote=True)}" target="_blank" rel="noopener noreferrer">Yahoo Finance 영문 원문 보기</a></p>'
        )
    else:
        footer_html = (
            f'<p><a href="{html.escape(item.url, quote=True)}" target="_blank" rel="noopener noreferrer">Read original on Yahoo Finance</a></p>'
        )

    html_lang = "ko" if is_ko else "en"
    return f"""<!DOCTYPE html>
<html lang="{html_lang}">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>[{html.escape(item.source)}] {html.escape(title)}</title>
  <meta name="description" content="{html.escape(summary, quote=True)}" />
  <meta name="author" content="{html.escape(article.author or item.source, quote=True)}" />
  <meta property="og:type" content="article" />
  <meta property="og:title" content="{html.escape(title, quote=True)}" />
  <meta property="og:description" content="{html.escape(summary, quote=True)}" />
  <meta property="og:url" content="{html.escape(page_url, quote=True)}" />{og_img}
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
    footer {{ margin-top:2rem; padding-top:1rem; border-top:1px solid var(--border); font-size:.9rem; color:var(--muted); }}
    a {{ color:var(--accent); text-decoration:none; }}
    a:hover {{ text-decoration:underline; }}
  </style>
</head>
<body>
  <main>
    <article>
      <header>
        <h1>{html.escape(title)}</h1>
        <p class="meta">{meta_line}</p>
      </header>
      {lead_img}
      <div class="article-body">
        {cleaned_body}
      </div>
      <footer>
        {footer_html}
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
    lang: str,
    entries: list[tuple[NewsItem, ExtractedArticle, datetime]],
) -> str:
    now_rfc = email.utils.format_datetime(datetime.now(timezone.utc))
    channel_link = base_url.rstrip("/") + "/" if base_url else YAHOO_HOME_URL
    rss_lang = "ko" if lang == "ko" else "en-us"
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
        f"    <language>{rss_lang}</language>",
        f"    <lastBuildDate>{now_rfc}</lastBuildDate>",
        "    <ttl>30</ttl>",
    ]
    if self_url:
        lines.append(
            f'    <atom:link href="{html.escape(self_url, quote=True)}" '
            'rel="self" type="application/rss+xml" />'
        )

    for item, article, pub_dt in entries:
        content_html = build_item_html(item, article, lang)
        cdata = escape_cdata(content_html)
        summary_text = build_item_summary(item, article, lang)
        pub_rfc = email.utils.format_datetime(pub_dt.astimezone(timezone.utc))
        title_text = display_item_title(item, article, lang)
        author_text = clean_xml_text(article.author or item.source)
        hosted_url = article_page_url(base_url, item.canonical_url, lang, item.url)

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


def generate_opml(site_url: str) -> str:
    base = site_url.rstrip("/") if site_url else "https://nexol.github.io/finviz-rss"
    now_rfc = email.utils.format_datetime(datetime.now(timezone.utc))
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<opml version="2.0">
  <head>
    <title>Yahoo Finance Full-Text RSS Feeds (KO &amp; EN)</title>
    <dateCreated>{now_rfc}</dateCreated>
  </head>
  <body>
    <outline text="Yahoo Finance" title="Yahoo Finance">
      <outline type="rss" text="Yahoo Finance 뉴스 (한글 번역 원문)" title="Yahoo Finance 뉴스 (한글 번역 원문)" xmlUrl="{html.escape(base + '/yahoo-ko.rss', quote=True)}" htmlUrl="{html.escape(YAHOO_HOME_URL, quote=True)}" />
      <outline type="rss" text="Yahoo Finance News (English Full Text)" title="Yahoo Finance News (English Full Text)" xmlUrl="{html.escape(base + '/yahoo-en.rss', quote=True)}" htmlUrl="{html.escape(YAHOO_HOME_URL, quote=True)}" />
    </outline>
  </body>
</opml>
"""


def generate_index_html(
    site_url: str,
    en_entries: list[tuple[NewsItem, ExtractedArticle, datetime]],
    ko_entries: list[tuple[NewsItem, ExtractedArticle, datetime]],
) -> str:
    now_utc = datetime.now(timezone.utc)
    now_kst = now_utc.astimezone(KST_TZ)
    base_hint = site_url.rstrip("/") if site_url else ""

    def abs_url(fname: str) -> str:
        return f"{base_hint}/{fname}" if base_hint else fname

    rows_html = []
    for item, article, pub_dt in en_entries[:40]:
        ko_rel = article_page_relpath(item.canonical_url, "ko")
        en_rel = article_page_relpath(item.canonical_url, "en")
        kst_str = pub_dt.astimezone(KST_TZ).strftime("%m-%d %H:%M")
        if article.translated_ko and article.title_ko:
            title_cell = (
                f'<a href="{html.escape(ko_rel, quote=True)}" target="_blank" rel="noopener">{html.escape(article.title_ko)}</a> '
                f'<a href="{html.escape(en_rel, quote=True)}" target="_blank" rel="noopener" style="font-size:0.78em;opacity:0.75;">[EN]</a> '
                f'<a href="{html.escape(item.url, quote=True)}" target="_blank" rel="noopener" style="font-size:0.78em;opacity:0.65;">[원문]</a>'
            )
            badge = '<span class="badge ok">한글+영문</span>'
        else:
            title_cell = (
                f'<a href="{html.escape(en_rel, quote=True)}" target="_blank" rel="noopener">{html.escape(item.title)}</a> '
                f'<a href="{html.escape(item.url, quote=True)}" target="_blank" rel="noopener" style="font-size:0.78em;opacity:0.65;">[원문]</a>'
            )
            badge = '<span class="badge partial">영문만</span>'

        rows_html.append(
            f"""<tr>
              <td class="time">{html.escape(kst_str)}</td>
              <td class="src">{html.escape(item.source)}</td>
              <td>{title_cell}</td>
              <td>{badge}</td>
            </tr>"""
        )

    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Yahoo Finance 영문 · 한글 원문 RSS</title>
  <link rel="alternate" type="application/rss+xml" title="Yahoo Finance 뉴스 (한글 번역 원문)" href="{html.escape(abs_url('yahoo-ko.rss'), quote=True)}" />
  <link rel="alternate" type="application/rss+xml" title="Yahoo Finance News (English Full Text)" href="{html.escape(abs_url('yahoo-en.rss'), quote=True)}" />
  <style>
    :root {{ color-scheme: light dark; --bg:#0f172a; --card:#1e293b; --fg:#f8fafc; --muted:#94a3b8; --accent:#38bdf8; --ok:#22c55e; --warn:#f59e0b; --border:#334155; }}
    @media (prefers-color-scheme: light) {{ :root {{ --bg:#f8fafc; --card:#ffffff; --fg:#0f172a; --muted:#475569; --accent:#0284c7; --ok:#16a34a; --warn:#d97706; --border:#e2e8f0; }} }}
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background:var(--bg); color:var(--fg); margin:0; padding:2rem 1rem; line-height:1.5; }}
    .wrap {{ max-width:960px; margin:0 auto; }}
    h1 {{ margin:0 0 .4rem; font-size:1.75rem; }}
    .sub {{ color:var(--muted); margin:0 0 1.5rem; font-size:.95rem; }}
    .feeds {{ display:grid; grid-template-columns:repeat(auto-fit, minmax(290px,1fr)); gap:1rem; margin-bottom:1.25rem; }}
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
    .time, .src {{ white-space:nowrap; color:var(--muted); }}
    .badge {{ display:inline-block; padding:.15rem .45rem; border-radius:999px; font-size:.75rem; font-weight:600; white-space:nowrap; }}
    .badge.ok {{ background:rgba(34,197,94,.16); color:var(--ok); }}
    .badge.partial {{ background:rgba(245,158,11,.16); color:var(--warn); }}
  </style>
</head>
<body>
  <div class="wrap">
    <h1>Yahoo Finance 원문 RSS (한글 · 영문)</h1>
    <p class="sub">
      <a href="{YAHOO_HOME_URL}" target="_blank" rel="noopener">Yahoo Finance</a> 무료 기사 전체(Story Continues 후반부 포함)를 추출해
      <strong>한글 번역 피드</strong>와 <strong>영문 원문 피드</strong> 2종으로 제공합니다.
    </p>

    <div class="feeds">
      <div class="card">
        <h2>Yahoo Finance 한글 번역 피드</h2>
        <p>한글 번역 원문 전체 {len(ko_entries)}개 기사</p>
        <div class="url-row">
          <input id="u-ko" readonly value="{html.escape(abs_url('yahoo-ko.rss'))}" />
          <button onclick="copyUrl('u-ko', this)">복사</button>
        </div>
      </div>
      <div class="card">
        <h2>Yahoo Finance 영문 원문 피드</h2>
        <p>English full-text {len(en_entries)} articles</p>
        <div class="url-row">
          <input id="u-en" readonly value="{html.escape(abs_url('yahoo-en.rss'))}" />
          <button onclick="copyUrl('u-en', this)">복사</button>
        </div>
      </div>
    </div>

    <div class="extra">
      <a class="btn" href="yahoo.opml" download="yahoo.opml">OPML 다운로드 (한글+영문)</a>
      <a class="btn" href="ted.html" style="background:#e11d48;">TED 한글 대본 RSS →</a>
      <a class="btn" href="epub.html" style="background:#6366f1;">TED EPUB (1,819편)</a>
    </div>

    <div class="stats">
      최근 갱신: <strong>{now_kst.strftime('%Y-%m-%d %H:%M KST')}</strong> ({now_utc.strftime('%H:%M UTC')}) ·
      한글 번역 성공: <strong>{len(ko_entries)}/{len(en_entries)}건</strong>
    </div>

    <table>
      <thead>
        <tr><th>시간(KST)</th><th>출처</th><th>제목</th><th>상태</th></tr>
      </thead>
      <tbody>
        {"".join(rows_html)}
      </tbody>
    </table>
  </div>
  <script>
    const base = window.location.origin + window.location.pathname.replace(/index\\.html$/, '').replace(/\\/?$/, '/');
    if (window.location.protocol.startsWith('http')) {{
      document.getElementById('u-ko').value = base + 'yahoo-ko.rss';
      document.getElementById('u-en').value = base + 'yahoo-en.rss';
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
    parser = argparse.ArgumentParser(description="Generate Yahoo Finance English & Korean full-text RSS feeds.")
    parser.add_argument("--out-dir", default="dist", help="Output directory")
    parser.add_argument("--cache-file", default="cache/articles.json", help="Article cache JSON path")
    parser.add_argument("--site-url", default=os.environ.get("SITE_URL", ""), help="GitHub Pages base URL")
    parser.add_argument("--limit", type=int, default=None, help="Optional max items to scrape (for testing)")
    parser.add_argument("--max-items", type=int, default=40, help="Max items per RSS feed")
    parser.add_argument("--workers", type=int, default=6, help="Concurrent article fetch workers")
    parser.add_argument("--translate-workers", type=int, default=2, help="Concurrent translation workers")
    parser.add_argument("--no-translate", action="store_true", help="Skip Korean translation")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_path = Path(args.cache_file)
    cache = load_cache(cache_path)

    print("Fetching Yahoo Finance news & economy pages ...")
    with httpx.Client(headers=BROWSER_HEADERS, follow_redirects=True, timeout=20.0) as client:
        raw_items = fetch_yahoo_finance_items(client, limit=args.limit)

    items = [it for it in raw_items if not is_paywalled_url(it.url)]
    print(f"Discovered {len(raw_items)} Yahoo Finance items (keeping {len(items)}).")

    now_ts = time.time()
    to_fetch: list[NewsItem] = []
    articles_by_key: dict[str, ExtractedArticle] = {}

    for item in items:
        cached = cache.get(item.canonical_url)
        if cached:
            age_sec = now_ts - float(cached.get("fetched_at", 0))
            is_full = bool(cached.get("full_text", False))
            ver_ok = int(cached.get("extract_ver", 1)) >= 2
            if ver_ok and ((is_full and age_sec < 7 * 86400) or (not is_full and age_sec < 6 * 3600)):
                articles_by_key[item.canonical_url] = article_from_cache_dict(cached)
                continue
        to_fetch.append(item)

    print(f"Cache hits: {len(articles_by_key)}, fetching {len(to_fetch)} new/expired articles...")

    if to_fetch:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            future_map = {pool.submit(fetch_and_extract_article, item.url): item for item in to_fetch}
            done_count = 0
            for fut in concurrent.futures.as_completed(future_map):
                item = future_map[fut]
                article = fut.result()
                articles_by_key[item.canonical_url] = article
                cache[item.canonical_url] = asdict(article)
                done_count += 1
                if done_count % 15 == 0 or done_count == len(to_fetch):
                    print(f"  Fetched {done_count}/{len(to_fetch)} articles")

    entries: list[tuple[NewsItem, ExtractedArticle, datetime]] = []
    for item in items:
        art = articles_by_key[item.canonical_url]
        final_url = art.final_url or item.url
        if (
            not art.full_text
            or is_paywalled_url(final_url)
            or is_paywall_or_non_article_content(art.content_html, url=final_url)
        ):
            continue
        pub_dt = parse_iso_datetime(art.published_iso) or parse_iso_datetime(item.pub_date_iso) or datetime.now(timezone.utc)
        entries.append((item, art, pub_dt))

    entries.sort(key=lambda tup: tup[2], reverse=True)
    en_entries = entries[: args.max_items]

    # Translate active entries to Korean with resilient multi-endpoint fallback
    if not args.no_translate:
        to_translate = [
            (item, art)
            for item, art, _ in en_entries
            if not (art.translated_ko and art.content_html_ko and has_korean(art.title_ko))
        ]
        print(
            f"Translation cache hits: {len(en_entries) - len(to_translate)}, "
            f"translating {len(to_translate)} articles to Korean..."
        )
        if to_translate:
            tr_ok = 0
            tr_fail = 0
            with concurrent.futures.ThreadPoolExecutor(max_workers=args.translate_workers) as pool:
                future_map = {
                    pool.submit(translate_article_to_ko, item, art): item
                    for item, art in to_translate
                }
                for done_tr, fut in enumerate(concurrent.futures.as_completed(future_map), 1):
                    item = future_map[fut]
                    translated_art = fut.result()
                    articles_by_key[item.canonical_url] = translated_art
                    cache[item.canonical_url] = asdict(translated_art)
                    if translated_art.translated_ko:
                        tr_ok += 1
                    else:
                        tr_fail += 1
                    if done_tr % 10 == 0 or done_tr == len(to_translate):
                        print(f"  Processed {done_tr}/{len(to_translate)} (ok={tr_ok}, fail={tr_fail})")

    save_cache(cache_path, cache)

    # Korean feed includes only genuinely translated Korean items (falls back to all if 0 succeeded)
    ko_only = [e for e in en_entries if e[1].translated_ko and has_korean(e[1].title_ko)]
    ko_entries = ko_only if ko_only else en_entries

    base_url = args.site_url.rstrip("/")

    # Generate standalone EN and KO article pages
    (out_dir / "articles" / "en").mkdir(parents=True, exist_ok=True)
    (out_dir / "articles" / "ko").mkdir(parents=True, exist_ok=True)
    for item, art, pub_dt in en_entries:
        en_html = generate_article_page_html(item, art, pub_dt, base_url, "en")
        (out_dir / article_page_relpath(item.canonical_url, "en")).write_text(en_html, encoding="utf-8")
        if art.translated_ko and art.content_html_ko:
            ko_html = generate_article_page_html(item, art, pub_dt, base_url, "ko")
            (out_dir / article_page_relpath(item.canonical_url, "ko")).write_text(ko_html, encoding="utf-8")

    # Build the 2 Yahoo Finance RSS feeds (+ yahoo.rss alias for yahoo-ko.rss)
    en_xml = generate_rss_xml(
        "Yahoo Finance News (English Full Text)",
        "Full-text English RSS feed from Yahoo Finance",
        f"{base_url}/yahoo-en.rss" if base_url else "",
        base_url,
        "en",
        en_entries,
    )
    (out_dir / "yahoo-en.rss").write_text(en_xml, encoding="utf-8")

    ko_xml = generate_rss_xml(
        "Yahoo Finance 뉴스 (한글 번역 원문)",
        "Yahoo Finance 무료 기사 전체 한글 번역 RSS 피드",
        f"{base_url}/yahoo-ko.rss" if base_url else "",
        base_url,
        "ko",
        ko_entries,
    )
    (out_dir / "yahoo-ko.rss").write_text(ko_xml, encoding="utf-8")

    # Compatibility alias for existing yahoo.rss subscribers
    ko_alias_xml = generate_rss_xml(
        "Yahoo Finance 뉴스 (한글 번역 원문)",
        "Yahoo Finance 무료 기사 전체 한글 번역 RSS 피드",
        f"{base_url}/yahoo.rss" if base_url else "",
        base_url,
        "ko",
        ko_entries,
    )
    (out_dir / "yahoo.rss").write_text(ko_alias_xml, encoding="utf-8")

    opml_str = generate_opml(base_url)
    (out_dir / "yahoo.opml").write_text(opml_str, encoding="utf-8")
    (out_dir / "index.html").write_text(generate_index_html(base_url, en_entries, ko_entries), encoding="utf-8")

    print(
        f"Done! Yahoo Finance EN={len(en_entries)} (yahoo-en.rss), "
        f"KO={len(ko_only)}/{len(en_entries)} translated (yahoo-ko.rss / yahoo.rss)."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
