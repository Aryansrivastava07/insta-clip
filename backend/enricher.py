"""Link extraction, Instagram embed fallback, and SSRF-safe web crawling."""
import ipaddress
import json
import re
import socket
from html import unescape
from html.parser import HTMLParser
from typing import Dict, List
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

import requests

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)
URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+", re.I)
BARE_DOMAIN_RE = re.compile(
    r"(?<![/@\w.-])((?:linktr\.ee|bit\.ly|tinyurl\.com|t\.co|github\.com|boards\.greenhouse\.io|"
    r"job-boards\.greenhouse\.io|jobs\.lever\.co|jobs\.ashbyhq\.com|notion\.site|forms\.gle|"
    r"docs\.google\.com)/[A-Za-z0-9_./?=&%-]+)",
    re.I,
)
SKIP_HOST_SUBSTRINGS = ("instagram.com", "cdninstagram.com", "fbcdn.net", "facebook.com", "l.instagram.com")
HIGH_SIGNAL_LINK_RE = re.compile(
    r"(?:greenhouse\.io|lever\.co|ashbyhq\.com|workday|smartrecruiters|icims|apply|careers|jobs|github\.com|notion\.site|forms\.gle|docs\.google\.com)",
    re.I,
)


class _TextExtractor(HTMLParser):
    def __init__(self, base_url: str, career=False):
        super().__init__()
        self.base_url = base_url
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: List[str] = []
        self.meta_desc: List[str] = []
        self.text_parts: List[str] = []
        self.article_parts: List[str] = []
        self.article_depth = 0
        self.links: List[str] = []
        self.search_results: List[str] = []
        self.video_url = ""
        self.career = career
        self.structured = []
        self._in_json = False
        self._anchor = ""
        self.anchors = []
        self.headings = []
        self._in_heading = False

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if self.career:
            if tag == "script":
                self._in_json = attr_map.get("type", "").lower() == "application/ld+json"
            elif tag == "h1":
                self._in_heading = True
            elif tag == "a":
                self._anchor = attr_map.get("href", "")
        if tag in ("script", "style", "noscript", "svg", "nav", "footer"):
            self._skip_depth += 1
            return
        if tag == "title":
            self._in_title = True
        elif tag in ("main", "article"):
            self.article_depth += 1
        elif tag == "meta":
            name = (attr_map.get("name") or attr_map.get("property") or "").lower()
            if name in ("og:video", "og:video:url", "og:video:secure_url"):
                self.video_url = attr_map.get("content", "")
            if name in ("description", "og:description", "twitter:description"):
                content = attr_map.get("content", "").strip()
                if content:
                    self.meta_desc.append(content)
        elif tag == "a":
            href = attr_map.get("href", "").strip()
            if "result__a" in attr_map.get("class", "").split() and href:
                self.search_results.append(href)
            if href and not href.startswith(("#", "javascript:", "mailto:", "tel:")):
                abs_url = urljoin(self.base_url, href)
                if HIGH_SIGNAL_LINK_RE.search(abs_url):
                    self.links.append(abs_url)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "script":
            self._in_json = False
        elif tag == "h1":
            self._in_heading = False
        elif tag == "a":
            self._anchor = ""
        if tag in ("script", "style", "noscript", "svg", "nav", "footer") and self._skip_depth > 0:
            self._skip_depth -= 1
        elif tag == "title":
            self._in_title = False
        elif tag in ("main", "article") and self.article_depth:
            self.article_depth -= 1

    def handle_data(self, data):
        if self._in_json:
            try:
                self.structured.append(json.loads(data))
            except (ValueError, RecursionError):
                pass
        if self._skip_depth > 0:
            return
        cleaned = " ".join(data.split())
        if not cleaned:
            return
        if self._in_heading:
            self.headings.append(cleaned)
        if self._anchor and len(self.anchors) < 1000:
            self.anchors.append((self._anchor, cleaned))
        if self._in_title:
            self.title_parts.append(cleaned)
        else:
            self.text_parts.append(cleaned)
            if self.article_depth:
                self.article_parts.append(cleaned)


def is_safe_public_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        return False
    host = parsed.hostname.strip().lower()
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    for info in infos:
        ip_str = info[4][0].split("%")[0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            return False
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return False
    return True


def _unwrap_instagram_redirect(url: str) -> str:
    try:
        parsed = urlsplit(url)
        if parsed.hostname and parsed.hostname.lower().endswith("l.instagram.com"):
            u = parse_qs(parsed.query).get("u", [])
            if u:
                return unquote(u[0])
    except ValueError:
        pass
    return url


def extract_urls(*texts: str, include_instagram: bool = False) -> List[str]:
    found: List[str] = []
    combined = "\n".join(t for t in texts if t)
    for match in URL_RE.findall(combined):
        found.append(_unwrap_instagram_redirect(match.rstrip(".,;:")))
    for match in BARE_DOMAIN_RE.findall(combined):
        found.append("https://" + match.rstrip(".,;:"))

    deduped: List[str] = []
    for url in found:
        try:
            host = (urlsplit(url).hostname or "").lower()
        except ValueError:
            continue
        if not host:
            continue
        if not include_instagram and any(host == s or host.endswith("." + s) for s in SKIP_HOST_SUBSTRINGS):
            continue
        if url not in deduped:
            deduped.append(url)
    return deduped


def _unescape_ig_url(raw: str) -> str:
    val = raw or ""
    for _ in range(3):
        if "\\/" in val or "\\u" in val or "\\\\" in val:
            val = val.replace("\\\\", "\\").replace("\\/", "/").replace("\\u0026", "&").replace("\\u0025", "%")
    return unescape(val)


def _instagram_video_url(html, parser):
    if parser.video_url:
        return parser.video_url
    decoded = html.replace(r'\"', '"')
    for pattern in (r'"video_url"\s*:\s*"([^"]+)"',
                    r'"video_versions"\s*:\s*\[\s*\{[^{}]*?"url"\s*:\s*"([^"]+)"'):
        match = re.search(pattern, decoded)
        if match:
            url = _unescape_ig_url(match.group(1))
            if url.startswith("https://"):
                return url
    return ""


def fetch_instagram_embed_context(reel_url: str) -> Dict[str, object]:
    """Fetch public embed HTML, oEmbed JSON, and og:description to capture video_url, caption, handle, thumbnail, and links."""
    match = re.search(r"instagram\.com/(?:reel|reels|p)/([A-Za-z0-9_-]+)", reel_url, re.I)
    if not match:
        return {}
    code = match.group(1)
    canonical = f"https://www.instagram.com/reel/{code}/"
    embed_url = f"{canonical}embed/captioned/"
    caption = ""
    handle = ""
    video_url = ""
    thumbnail = ""
    posted_on = ""
    links: List[str] = []

    try:
        # The desktop browser variant can return a login shell for a public embed.
        res = requests.get(embed_url, timeout=8)
        if res.ok and isinstance(res.text, str):
            parser = _TextExtractor(embed_url)
            parser.feed(res.text)
            video_url = _instagram_video_url(res.text, parser)
            raw_text = " ".join(parser.text_parts)
            m = re.search(r'<div class="Caption"[^>]*>(.*?)</div>', res.text, re.S | re.I)
            if m:
                caption = re.sub(r"<[^>]+>", " ", m.group(1))
                caption = " ".join(unescape(caption).split())
                caption = re.sub(r"\s*View all [\d,]+ comments?\s*$", "", caption, flags=re.I).strip()
            h = re.search(r"instagram\.com/([A-Za-z0-9_.]+)/\?utm_source=ig_embed", res.text)
            if h:
                handle = h.group(1)
            if handle and caption.startswith(handle + " "):
                caption = caption[len(handle):].strip()
            links = extract_urls(caption, raw_text, *parser.links)
    except requests.RequestException:
        pass

    if not caption or not handle or not thumbnail:
        try:
            ores = requests.get(
                "https://www.instagram.com/api/v1/oembed/",
                params={"url": canonical},
                headers={"User-Agent": USER_AGENT},
                timeout=6,
            )
            if ores.ok:
                odata = ores.json()
                if not caption and isinstance(odata.get("title"), str):
                    caption = odata["title"].strip()
                if not handle and isinstance(odata.get("author_name"), str):
                    handle = odata["author_name"].strip().lstrip("@")
                if not thumbnail and isinstance(odata.get("thumbnail_url"), str):
                    thumbnail = odata["thumbnail_url"].strip()
        except (requests.RequestException, ValueError):
            pass

    if not caption or not handle or not video_url:
        try:
            mres = requests.get(canonical, headers={"User-Agent": USER_AGENT}, timeout=6)
            if mres.ok and isinstance(mres.text, str):
                parser = _TextExtractor(canonical)
                parser.feed(mres.text)
                video_url = video_url or _instagram_video_url(mres.text, parser)
                og = re.search(r'<meta[^>]+(?:property|name)=["\']og:description["\'][^>]+content=["\']([^"\']+)["\']', mres.text, re.I)
                if og:
                    desc = unescape(og.group(1)).strip()
                    dm = re.match(r"^(?:[\d,]+\s+likes?,\s+[\d,]+\s+comments?\s+-\s+)?([A-Za-z0-9_.]+)\s+on\s+([A-Za-z]+\s+\d+,\s+\d{4}):\s*\"?(.*?)\"?\.?\s*$", desc, re.S)
                    if dm:
                        if not handle:
                            handle = dm.group(1)
                        if not caption:
                            caption = dm.group(3).strip().rstrip('"')
        except requests.RequestException:
            pass

    if caption and not links:
        links = extract_urls(caption)

    return {
        "caption": caption,
        "creator": handle,
        "video_url": video_url,
        "thumbnail": thumbnail,
        "posted_on": posted_on,
        "links": links,
    }


def crawl_url(url: str, max_chars: int = 2500, *, career=False) -> Dict[str, object]:
    """Safely fetch a public URL and extract title, meta description, body snippet, and apply links."""
    if not is_safe_public_url(url):
        return {}
    try:
        for _ in range(6):
            res = requests.get(
                url, headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,text/plain"},
                timeout=8, allow_redirects=False, stream=career,
            )
            if res.status_code not in (301, 302, 303, 307, 308):
                break
            url = urljoin(url, res.headers.get("Location", ""))
            res.close()
            if not is_safe_public_url(url):
                return {}
        else:
            return {}
        final_url = res.url or url
        ctype = (res.headers.get("content-type") or "").lower()
        if (not res.ok or not is_safe_public_url(final_url)
                or not any(t in ctype for t in ("text", "html", "json"))):
            res.close()
            return {}
        if career:
            with res:
                raw = bytearray()
                for chunk in res.iter_content(32768):
                    raw.extend(chunk)
                    if len(raw) >= 1_000_000:
                        break
                body = raw.decode(res.encoding if "charset=" in ctype and res.encoding else "utf-8", errors="replace")
        else:
            body = res.text[:500_000]
        parser = _TextExtractor(final_url, career=career)
        parser.feed(body)
        title = " ".join(parser.title_parts)[:240]
        desc = " ".join(parser.meta_desc)[:500]
        snippet = " ".join(parser.article_parts or parser.text_parts)[:max_chars]
        nested = []
        for link in parser.links:
            if len(nested) >= 5 or career:
                break
            if link not in nested and is_safe_public_url(link):
                nested.append(link)
        return {
            **({"structured": parser.structured, "anchors": parser.anchors,
                "heading": " ".join(parser.headings)} if career else {}),
            "url": final_url,
            "title": title,
            "description": desc,
            "snippet": snippet,
            "links": nested[:5],
        }
    except (requests.RequestException, ValueError, LookupError):
        return {}


def search_and_crawl_web(query: str, max_results: int = 3, *, career=False) -> List[Dict[str, object]]:
    """Search DuckDuckGo HTML for sparse reels and crawl the top public result pages."""
    query = (query or "").strip()
    if len(query) < 3:
        return []
    try:
        res = requests.get(
            "https://html.duckduckgo.com/html/",
            params={"q": query},
            headers={"User-Agent": USER_AGENT},
            timeout=8,
        )
        if not res.ok or not isinstance(res.text, str):
            return []
        parser = _TextExtractor(res.url or "https://html.duckduckgo.com/")
        parser.feed(res.text)
        urls: List[str] = []
        for raw in parser.search_results:
            href = unescape(raw)
            if "uddg=" in href:
                qs = parse_qs(urlsplit(href).query).get("uddg", [])
                href = qs[0] if qs else href
            if href.startswith("//"):
                href = "https:" + href
            if not any(s in href.lower() for s in SKIP_HOST_SUBSTRINGS) and is_safe_public_url(href):
                if href not in urls:
                    urls.append(href)
            if len(urls) >= max_results:
                break
        crawled = []
        for target in urls:
            info = crawl_url(target, max_chars=8000, career=True) if career else crawl_url(target, max_chars=1500)
            if info:
                crawled.append(info)
        return crawled
    except requests.RequestException:
        return []
