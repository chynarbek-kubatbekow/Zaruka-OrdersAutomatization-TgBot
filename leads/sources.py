import os
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree

from pydantic import ValidationError
from leads.contracts import Listing, UndatedListing, strip_html
from leads.network import ExternalError, request, request_json

STATIC_SEARCH_PROMPT = """ZARUKA SEARCH — Найди реальные заявки на контрактный пошив во всех доступных разрешённых публичных источниках. Самостоятельно обнаруживай новые сайты, каналы и биржи. Приоритет: женская одежда второго слоя и партии от 200 единиц, но не исключай меньшие тиражи или отсутствие объёма. Проверяй дату оригинального объявления, контакт, ТЗ, географию, дубли и пригодность для Кыргызстана. Передавай только подтверждённые свежие объявления до 24 часов; потенциальных покупателей без активной заявки веди отдельно.
Используй Google Search обязательно. Найди конкретные оригинальные публикации
покупателей с прямыми ссылками, не рекламу цехов и не вымышленные примеры.
Приведи найденные источники с цитированием. Не утверждай наличие свежего заказа,
если нет оригинала и точного времени; сервер отдельно проверяет страницы.
Не связывайся с людьми. Ключи и внутренние сведения Zaruka в поиск не передаются."""


def grounded_links(source, query, window_end):
    key = os.getenv(source.key_env, "")
    if not key:
        raise ExternalError("source_key_missing", False)
    from datetime import timedelta
    data = request_json(f"https://generativelanguage.googleapis.com/v1beta/models/{source.search_model}:generateContent",
        headers={"x-goog-api-key": key}, max_bytes=300000, payload={
            "contents": [{"role": "user", "parts": [{"text": STATIC_SEARCH_PROMPT + "\nНаправление: " + query +
                "\nОкно оригинальной публикации UTC: " + (window_end - timedelta(hours=24)).isoformat() + " — " + window_end.isoformat()}]}],
            "tools": [{"googleSearch": {}}],
            "generationConfig": {"maxOutputTokens": 1600, "thinkingConfig": {"thinkingLevel": "minimal"}},
        })
    try:
        choice = data["candidates"][0]
        if choice.get("finishReason") != "STOP":
            raise ExternalError("incomplete_grounded_search")
        metadata = choice.get("groundingMetadata", {})
        if not metadata.get("webSearchQueries") and not metadata.get("groundingChunks"):
            raise ExternalError("search_not_performed")
        return list(dict.fromkeys(chunk["web"]["uri"] for chunk in metadata.get("groundingChunks", [])
            if isinstance(chunk.get("web", {}).get("uri"), str)))[:12]
    except (KeyError, TypeError, IndexError):
        raise ExternalError("invalid_grounded_search") from None


def tavily_links(source, query, limit):
    """Find original URLs, including undated search hits; verify their pages later."""
    key = os.getenv(source.key_env, '')
    if not key:
        raise ExternalError('source_key_missing', False)
    payload = {'query':query, 'search_depth':'basic', 'topic':'general',
        'max_results':min(10, limit), 'include_answer':False, 'include_raw_content':False,
        'include_published_date':True, 'include_usage':True}
    if source.search_time_range:
        payload['time_range'] = source.search_time_range
    if source.domains:
        payload['include_domains'] = source.domains
    data = request_json('https://api.tavily.com/search', headers={'Authorization':'Bearer '+key}, payload=payload)
    if not isinstance(data, dict) or not isinstance(data.get('results'), list):
        raise ExternalError('invalid_search_response', False)
    from leads.contracts import canonical_url
    links = []
    for item in data['results'][:min(20, limit)]:
        try:
            links.append(canonical_url(item['url']))
        except (KeyError, TypeError, ValueError):
            continue
    return list(dict.fromkeys(links))


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError("Missing timestamp")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        result = parsedate_to_datetime(value)
    if result.tzinfo is None:
        raise ValueError("Publication timezone required")
    return result.astimezone(timezone.utc)


def feed_items(body):
    # No DTD/entities, external resources, or compressed XML expansion.
    if b"<!DOCTYPE" in body.upper() or b"<!ENTITY" in body.upper() or b"\x00" in body:
        raise ExternalError("unsafe_feed", False)
    try:
        root = ElementTree.fromstring(body)
    except ElementTree.ParseError:
        raise ExternalError("invalid_feed", False) from None
    ns = "{http://www.w3.org/2005/Atom}"
    if root.tag == ns + "feed":
        for item in root.findall(ns + "entry"):
            link = next((link.get("href") for link in item.findall(ns + "link")
                         if link.get("rel", "alternate") == "alternate"), None)
            yield {"url": link, "title": item.findtext(ns + "title"),
                   "content": item.findtext(ns + "content") or item.findtext(ns + "summary"),
                   "published_at": item.findtext(ns + "published")}
    else:
        for item in root.findall("./channel/item"):
            yield {"url": item.findtext("link"), "title": item.findtext("title"),
                   "content": item.findtext("{http://purl.org/rss/1.0/modules/content/}encoded") or item.findtext("description"),
                   "published_at": item.findtext("pubDate")}


def search(source, query, limit):
    headers = {}
    if source.key_env:
        key = os.getenv(source.key_env)
        if not key:
            raise ExternalError("source_key_missing", False)
        headers["Authorization"] = "Bearer " + key
    if source.kind == "tavily":
        data = request_json("https://api.tavily.com/search", headers=headers, payload={
            "query": query, "search_depth": "advanced", "topic": "general", "time_range": "day",
            "max_results": min(20, limit), "include_raw_content": "text", "include_answer": False,
            "include_domains": source.domains, "include_published_date": True,
            "filter_by_published_date": True, "max_age_hours": 24,
        })
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise ExternalError("invalid_search_response", False)
        # Search dates are only preliminary. Strict mode verifies the original
        # page in its own bounded assessment job, before invoking any AI.
        items = ({"url": item.get("url"), "title": item.get("title"),
                  "content": item.get("raw_content") or item.get("content"),
                  "published_at": item.get("published_date")}
                 for item in data["results"][:limit] if isinstance(item, dict))
    elif source.kind == "rss":
        items = feed_items(request(source.url, headers=headers))
    else:
        data = request_json(source.url, headers=headers)
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise ExternalError("invalid_source_response", False)
        items = data["items"]
    result, invalid = [], 0
    # Bounded input, and one malformed listing never poisons the batch.
    for number, item in enumerate(items):
        if number >= 2000 or len(result) >= limit:
            break
        try:
            if not isinstance(item, dict):
                raise ValueError("Invalid listing")
            if source.include_terms and not any(term.casefold() in ((item.get('title') or '')+' '+strip_html(item.get('content') or '')).casefold() for term in source.include_terms):
                continue
            try:published = timestamp(item.get("published_at"))
            except (ValueError,TypeError,OverflowError):published=None
            if published is None:
                result.append(UndatedListing(url=item.get('original_url') or item.get('url'),title=strip_html(item.get('title') or '')[:500],
                    content=strip_html(item.get('content') or ''),reply_available=item.get('reply_available',False)))
                continue
            listing = Listing(url=item.get("url"), title=strip_html(item.get("title") or "")[:500],
                              content=strip_html(item.get("content") or ""), published_at=published,
                              original_url=item.get("original_url"),
                              original_published_at=timestamp(item["original_published_at"]) if item.get("original_published_at") else None,
                              reply_available=item.get("reply_available", False))
            result.append(listing)
        except (ValueError, TypeError, ValidationError):
            invalid += 1
    return result, invalid
