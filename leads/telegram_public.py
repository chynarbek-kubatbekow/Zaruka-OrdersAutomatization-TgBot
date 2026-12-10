"""Read only original public Telegram posts; forwarded undated text is rejected."""
import re
from urllib.parse import urlsplit, parse_qs
from html.parser import HTMLParser
from leads.contracts import Listing, UndatedListing, canonical_url, plain
from leads.page_date import PublicationParser, parsed_dates


class PostText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.level, self.text_level = 0, None
        self.parts, self.forward = [], None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag not in {"br", "img", "meta", "input", "hr", "link", "source", "wbr"}:
            self.level += 1
        if tag == "div" and "tgme_widget_message_text" in attrs.get("class", "").split():
            self.text_level = self.level
        if tag == "a" and "tgme_widget_message_forwarded_from" in attrs.get("class", "").split():
            self.forward = attrs.get("href")
        if tag == "br" and self.text_level is not None:
            self.parts.append("\n")
        if tag == "a" and self.text_level is not None:
            href = attrs.get("href", "")
            if href.startswith(("mailto:", "tel:")):
                self.parts.append(href.split(":", 1)[1])
            elif re.fullmatch(r"https://t.me/[A-Za-z][A-Za-z0-9_]{4,31}", href):
                self.parts.append("@" + href.rsplit("/", 1)[1])

    def handle_endtag(self, tag):
        if self.text_level == self.level and tag == "div":
            self.text_level = None
        if tag not in {"br", "img", "meta", "input", "hr", "link", "source", "wbr"}:
            self.level = max(0, self.level - 1)

    def handle_data(self, value):
        if self.text_level is not None:
            self.parts.append(value)


def parse_posts(html):
    markers = list(re.finditer(r'<div\b[^>]*\bdata-post="([A-Za-z0-9_]+/\d+)"[^>]*>', html))
    listings, originals = [], []
    for index, marker in enumerate(markers):
        block = html[marker.start():markers[index + 1].start() if index + 1 < len(markers) else len(html)]
        url = canonical_url("https://t.me/" + marker[1])
        parser = PostText()
        parser.feed(block)
        if parser.forward:
            if re.fullmatch(r"https://t.me/(?:s/)?[A-Za-z0-9_]+/\d+", parser.forward):
                originals.append(canonical_url(parser.forward))
            continue
        content = plain("".join(parser.parts))
        dates = PublicationParser(url)
        dates.feed(block)
        values = parsed_dates(dates)
        if len(values) != 1 or not 5 <= len(content) <= 40000:
            continue
        listings.append(Listing(url=url, title=content.splitlines()[0][:500], content=content, published_at=values.pop()))
    return listings, list(dict.fromkeys(originals))


def undated_posts(html):
    markers=list(re.finditer(r'<div\b[^>]*\bdata-post="([A-Za-z0-9_]+/\d+)"[^>]*>',html))
    result=[]
    for index,marker in enumerate(markers):
        block=html[marker.start():markers[index+1].start() if index+1<len(markers) else len(html)]
        parser=PostText()
        parser.feed(block)
        if parser.forward:
            continue
        url=canonical_url('https://t.me/'+marker[1])
        dates=PublicationParser(url)
        dates.feed(block)
        content=plain(''.join(parser.parts))
        if len(parsed_dates(dates))!=1 and 5<=len(content)<=40000:
            result.append(UndatedListing(url=url,title=content.splitlines()[0][:500],content=content))
    return result


def previous_page(html, url, window_start):
    """Walk the original channel backwards; never follow arbitrary next links."""
    parts = urlsplit(url)
    channel = parts.path.removeprefix('/s/').strip('/')
    if parts.hostname != 't.me' or not re.fullmatch(r'[A-Za-z0-9_]+', channel):
        return None
    markers = list(re.finditer(r'<div\b[^>]*\bdata-post="([A-Za-z0-9_]+)/(\d+)"[^>]*>', html))
    ids = [int(marker[2]) for marker in markers if marker[1].casefold() == channel.casefold()]
    if not ids:
        return None
    before = parse_qs(parts.query).get('before', [])
    if before and (not before[0].isdigit() or min(ids) >= int(before[0])):
        return None
    dates = PublicationParser()
    # Dates in the original permalink anchors include forwarded posts too.
    for index, marker in enumerate(markers):
        name, number = marker[1], marker[2]
        if name.casefold() == channel.casefold():
            parser = PublicationParser(canonical_url(f'https://t.me/{name}/{number}'))
            parser.feed(html[marker.start():markers[index+1].start() if index+1 < len(markers) else len(html)])
            dates.dates.extend(parser.dates)
    values = parsed_dates(dates)
    if not values or max(values) <= window_start:
        return None
    return f'https://t.me/s/{channel}?before={min(ids)}'
