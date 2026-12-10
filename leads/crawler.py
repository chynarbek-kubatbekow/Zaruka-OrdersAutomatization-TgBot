"""Grounded discovery links -> public original page, pinned DNS, robots, date.

Never sends model/provider credentials to source websites. Redirects are
validated at each hop; a public DNS answer is pinned through TLS SNI.
"""
import ipaddress
import socket
from time import monotonic
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from html.parser import HTMLParser
from leads.contracts import Listing, UndatedListing, canonical_url, plain
from leads.network import ExternalError
from leads.page_date import PublicationParser, parsed_dates


class UndatedPage(ExternalError):
    def __init__(self, listing):
        super().__init__('publication_date_unverified',False)
        self.listing = listing


def source_url(url):
    try:return canonical_url(url)
    except (ValueError,TypeError,AttributeError):
        raise ExternalError('invalid_source_url',False) from None


def public_get(url, *, budget, max_bytes=1_000_000):
    parsed = urlsplit(source_url(url))
    try:
        addresses = socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)
    except OSError:
        raise ExternalError("source_dns_unavailable") from None
    ips = list(dict.fromkeys(item[4][0] for item in addresses))
    if not ips or any(not ipaddress.ip_address(ip).is_global for ip in ips):
        raise ExternalError("private_source_address", False)
    ip = next((ip for ip in ips if ipaddress.ip_address(ip).version == 4), ips[0])
    pinned = httpx.URL(url).copy_with(host=ip)
    started, body = monotonic(), bytearray()
    try:
        with httpx.Client(timeout=httpx.Timeout(min(12, budget), connect=min(3, budget)), trust_env=False, follow_redirects=False) as client:
            with client.stream("GET", pinned, headers={"Host": parsed.hostname, "User-Agent": "ZarukaOrdersBot/0.1"},
                               extensions={"sni_hostname": parsed.hostname}) as response:
                for chunk in response.iter_bytes():
                    body.extend(chunk)
                    if len(body) > max_bytes or monotonic() - started > budget:
                        raise ExternalError("source_response_limit", False)
                return response.status_code, dict(response.headers), bytes(body)
    except httpx.HTTPError:
        raise ExternalError("source_network_unavailable") from None


class PageText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.skip, self.in_title, self.in_main = 0, False, 0
        self.title, self.text, self.main = [], [], []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "noscript", "svg"}:
            self.skip += 1
        if tag == "title":
            self.in_title = True
        if tag in {"main", "article"}:
            self.in_main += 1
        if tag == "a" and not self.skip:
            href = dict(attrs).get("href") or ""
            if href.startswith(("mailto:", "tel:")):
                self.handle_data(href.split(":", 1)[1])

    def handle_endtag(self, tag):
        if tag in {"script", "style", "noscript", "svg"}:
            self.skip = max(0, self.skip - 1)
        if tag == "title":
            self.in_title = False
        if tag in {"main", "article"}:
            self.in_main = max(0, self.in_main - 1)

    def handle_data(self, value):
        if not self.skip and value.strip():
            self.text.append(value.strip())
            if self.in_main:
                self.main.append(value.strip())
            if self.in_title:
                self.title.append(value.strip())


def public_page(url):
    started = monotonic()
    current = url
    # Google grounding URIs may be redirect links. Never trust their target IP.
    for _ in range(4):
        target = urlsplit(source_url(current))
        grounding_redirect = target.hostname == "vertexaisearch.cloud.google.com" and "/grounding-api-redirect/" in target.path
        if monotonic() - started >= 18:
            raise ExternalError("source_deadline")
        if not grounding_redirect:
            status, _, rules = public_get("https://" + target.hostname + "/robots.txt",
                budget=max(1, min(4, 18 - (monotonic() - started))), max_bytes=100000)
            if status not in {200, 404, 410}:
                raise ExternalError("source_robots_unavailable", status >= 500 or status == 429)
            robots = RobotFileParser()
            robots.parse(rules.decode("utf-8", errors="replace").splitlines() if status == 200 else [])
            if not robots.can_fetch("ZarukaOrdersBot", current):
                raise ExternalError("robots_disallowed", False)
        status, headers, body = public_get(current, budget=max(1, 18 - (monotonic() - started)))
        if status in {301, 302, 303, 307, 308} and headers.get("location"):
            current = urljoin(current, headers["location"])
            source_url(current)
            continue
        if status != 200:
            raise ExternalError("source_http_" + str(status), status == 429 or status >= 500)
        break
    else:
        raise ExternalError("source_redirect_limit", False)
    canonical = source_url(current)
    host = urlsplit(canonical).hostname
    if host.endswith("google.com") and "/grounding-api-redirect/" in canonical:
        raise ExternalError("unresolved_grounding_link", False)
    if "html" not in headers.get("content-type", "text/html"):
        raise ExternalError("source_not_html", False)
    return canonical, body.decode("utf-8", errors="replace")


def fetch_listing(url):
    if re_telegram_post(url):
        parts = urlsplit(canonical_url(url))
        url = "https://t.me/s" + parts.path
    canonical, html = public_page(url)
    from leads.platforms import sew_listing
    specific=sew_listing(canonical,html)
    if specific is not None:
        if isinstance(specific,UndatedListing):raise UndatedPage(specific)
        return specific
    if urlsplit(canonical).hostname == "t.me":
        from leads.telegram_public import parse_posts
        listings, _ = parse_posts(html)
        result = next((post for post in listings if post.url == canonical), None)
        if result is None:
            from leads.telegram_public import undated_posts
            unknown = next((post for post in undated_posts(html) if post.url==canonical),None)
            if unknown:
                raise UndatedPage(unknown)
            raise ExternalError("publication_date_unverified", False)
        return result
    parser = PublicationParser(canonical)
    parser.feed(html)
    dates = parsed_dates(parser)
    text = PageText()
    text.feed(html)
    content = plain("\n".join(text.main or text.text))
    if not 5 <= len(content) <= 40000:
        raise ExternalError("source_content_limit", False)
    if len(dates) != 1:
        raise UndatedPage(UndatedListing(url=canonical,title=plain(' '.join(text.title))[:500] or 'Объявление',content=content))
    return Listing(url=canonical, title=plain(" ".join(text.title))[:500] or "Объявление",
                   content=content, published_at=dates.pop())


def re_telegram_post(url):
    import re
    parts = urlsplit(canonical_url(url))
    return parts.hostname == "t.me" and bool(re.fullmatch(r"/[A-Za-z0-9_]+/\d+", parts.path))


class PageLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.base = None

    def handle_starttag(self, tag, attrs):
        if tag == "base" and self.base is None:
            self.base = dict(attrs).get("href")
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)


def index_links(url, fragments):
    canonical, html = public_page(url)
    parser = PageLinks()
    parser.feed(html)
    result = []
    for href in parser.links:
        try:
            link = canonical_url(urljoin(urljoin(canonical, parser.base or ""), href))
        except ValueError:
            continue
        if link != canonical and urlsplit(link).hostname == urlsplit(canonical).hostname and any(fragment in urlsplit(link).path for fragment in fragments):
            result.append(link)
    return list(dict.fromkeys(result))[:20]
