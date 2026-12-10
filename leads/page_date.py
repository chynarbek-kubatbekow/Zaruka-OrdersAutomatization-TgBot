"""Read publication metadata from a domain explicitly chosen by the operator."""
import json
from html.parser import HTMLParser
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser
from time import monotonic

from leads.network import ExternalError, request
from leads.contracts import canonical_url
from leads.sources import timestamp


class PublicationParser(HTMLParser):
    def __init__(self, url=None):
        super().__init__()
        self.dates, self.jsonld, self.script = [], [], None
        self.url, self.post_anchor = url, False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a":
            try:
                self.post_anchor = "tgme_widget_message_date" in attrs.get("class", "").split() and canonical_url(attrs.get("href", "")) == self.url
            except ValueError:
                self.post_anchor = False
        if tag == "time" and self.post_anchor and attrs.get("datetime"):
            self.dates.append(attrs["datetime"])
        if tag == "meta" and (attrs.get("property") or attrs.get("name") or "").lower() in {
            "article:published_time", "datepublished", "dateposted", "pubdate"
        }:
            self.dates.append(attrs.get("content", ""))
        if tag == "script" and (attrs.get("type") or "").lower() == "application/ld+json":
            self.script = ""

    def handle_data(self, data):
        if self.script is not None:
            self.script += data

    def handle_endtag(self, tag):
        if tag == "a":
            self.post_anchor = False
        if tag == "script" and self.script is not None:
            self.jsonld.append(self.script)
            self.script = None


def verified_date(url, domains):
    host = urlsplit(url).hostname or ""
    if not domains or not any(host == domain or host.endswith("." + domain) for domain in domains):
        raise ExternalError("publication_domain_not_allowed", False)
    started = monotonic()
    robots = RobotFileParser()
    robots_url = "https://" + host + "/robots.txt"
    try:
        rules = request(robots_url, max_bytes=100000, budget=5).decode("utf-8", errors="replace")
    except ExternalError as error:
        if error.code not in {"http_404", "http_410"}:
            raise
        rules = ""
    robots.parse(rules.splitlines())
    if not robots.can_fetch("ZarukaOrdersBot", url):
        raise ExternalError("robots_disallowed", False)
    parser = PublicationParser(canonical_url(url))
    parser.feed(request(url, max_bytes=1_000_000, budget=max(1, 20 - (monotonic() - started))).decode("utf-8", errors="replace"))
    dates = parsed_dates(parser)
    if len(dates) != 1:
        raise ExternalError("publication_date_unverified", False)
    return dates.pop()


def parsed_dates(parser):
    values = list(parser.dates)

    def visit(value, depth=0):
        if depth > 8:
            return
        if isinstance(value, list):
            for item in value[:50]:
                visit(item, depth + 1)
        elif isinstance(value, dict):
            for key in ("datePublished", "datePosted"):
                if key in value:
                    values.append(value[key])
            for key in ("@graph", "mainEntity"):
                if key in value:
                    visit(value[key], depth + 1)

    for block in parser.jsonld[:20]:
        try:
            visit(json.loads(block))
        except (ValueError, RecursionError):
            continue
    dates = set()
    for value in values:
        try:
            dates.add(timestamp(value))
        except (ValueError, TypeError):
            continue
    return dates
