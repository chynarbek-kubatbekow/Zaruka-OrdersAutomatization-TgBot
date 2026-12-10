"""Bounded source registry. No private channels, contact profiles or credentials."""
import re
from datetime import timedelta
from urllib.parse import urlsplit
from sqlalchemy import select
from leads.config import SourceProfile
from leads.contracts import digest, utc, canonical_url
from leads.models import SourceRecord
from orders_sender.models import now


def source_id(url):
    return digest('monitor:' + url)


def registry_url(source):
    if source.url:
        return source.url
    host = {'gemini_search':'generativelanguage.googleapis.com','telegram_api':'core.telegram.org'}.get(source.kind,'api.tavily.com')
    return f'https://{host}/#{source.id}'


def record_source(db, source, status, error_code=None, retry_at=None):
    from leads.pipeline import once
    url = registry_url(source)
    key = source_id(url)
    once(db, SourceRecord, {'id': key, 'url': url,
        'domain': urlsplit(url).hostname, 'access_method': source.kind,
        'status': status, 'last_seen_at': now(), 'observations': 0})
    record = db.get(SourceRecord, key)
    # A mere mention never reactivates an unavailable/rejected source.
    if status != 'candidate' or record.status == 'candidate':
        record.status = status
    record.last_seen_at = now()
    record.observations += 1
    if status != 'candidate':
        record.error_code, record.retry_at, record.checked_at = error_code, retry_at, now()


def paused(db, source):
    record = db.get(SourceRecord, source_id(registry_url(source)))
    return bool(record and record.status == 'paused' and record.retry_at and utc(record.retry_at) > now())


def date_failure_cached(db, url):
    record = db.get(SourceRecord, source_id(canonical_url(url)))
    return bool(record and record.access_method == 'publication_metadata' and record.error_code=='publication_date_unverified_v2'
        and record.retry_at and utc(record.retry_at) > now())


def remember_date_failure(db, url):
    from types import SimpleNamespace
    record_source(db, SimpleNamespace(url=canonical_url(url), kind='publication_metadata'),
        'unverified', 'publication_date_unverified_v2', now() + timedelta(hours=1))


def channel_references(html, own_url):
    from leads.crawler import PageLinks
    parser = PageLinks()
    parser.feed(html)
    result = []
    own = urlsplit(own_url).path.removeprefix('/s/').strip('/').casefold()
    for href in parser.links:
        # Only explicit public message/channel-preview links, never bare buyer contacts.
        match = re.fullmatch(r'https://t\.me/(?:s/([A-Za-z][A-Za-z0-9_]{4,31})(?:/\d+)?|([A-Za-z][A-Za-z0-9_]{4,31})/\d+)', href)
        if match:
            channel = (match[1] or match[2]).casefold()
            if channel != own:
                result.append('https://t.me/s/' + channel)
    return list(dict.fromkeys(result))[:12]


def expanded_config(db, config):
    if not config.discover_public_channels:
        return config
    known = {source.url for source in config.sources}
    dynamic = []
    for record in db.scalars(select(SourceRecord).where(SourceRecord.access_method == 'telegram_public',
            SourceRecord.status.in_(['active', 'candidate'])).order_by(SourceRecord.last_seen_at.desc()).limit(200)):
        if record.url in known or not re.fullmatch(r'https://t\.me/s/[a-zA-Z][A-Za-z0-9_]{4,31}', record.url):
            continue
        dynamic.append(SourceProfile(id='tg-' + source_id(record.url)[:20], kind='telegram_public', url=record.url, max_pages=6))
        known.add(record.url)
        if len(dynamic) >= config.max_discovered_sources:
            break
    return config.model_copy(update={'sources': config.sources + dynamic})
