import asyncio
from datetime import datetime, timezone
import unittest
from unittest.mock import patch

from leads.cloud_schedule import next_boundaries
from leads.crawler import public_page, public_get
from leads.network import ExternalError
from leads.telegram_public import parse_posts


class PublicSearchTests(unittest.TestCase):
    def test_valueless_html_attributes_do_not_drop_potential_order(self):
        from leads.crawler import PageText
        from leads.page_date import PublicationParser
        html='<meta name><script type></script><a href>Need sewing 500 dresses</a>'
        text=PageText();text.feed(html)
        dates=PublicationParser();dates.feed(html)
        self.assertIn('Need sewing', ' '.join(text.text))

    def test_invalid_redirect_is_reported_as_access_failure_without_retry(self):
        with patch('leads.crawler.public_get',side_effect=[(404,{},b''),(302,{'location':'http://example.com/unsafe'},b'')]):
            with self.assertRaises(ExternalError) as error:
                public_page('https://example.com/start')
        self.assertEqual(error.exception.code,'invalid_source_url')
        self.assertFalse(error.exception.retryable)
    def test_original_without_date_keeps_text_and_url_without_fake_timestamp(self):
        from leads.crawler import fetch_listing, UndatedPage
        html='<title>Нужен пошив</title><article>Ищу производство для партии 500 платьев.</article>'
        with patch('leads.crawler.public_page',return_value=('https://example.com/order',html)):
            with self.assertRaises(UndatedPage) as error:
                fetch_listing('https://example.com/order')
        listing=error.exception.listing
        self.assertEqual(listing.url,'https://example.com/order')
        self.assertIn('500',listing.content)
        self.assertFalse(hasattr(listing,'published_at'))

    def test_undated_telegram_posts_do_not_guess_forwarded_original_dates(self):
        from leads.telegram_public import undated_posts
        html='<div data-post="orders/42"><div class="tgme_widget_message_text">Ищу цех для 500 платьев</div></div>'
        self.assertEqual(undated_posts(html)[0].url,'https://t.me/orders/42')
        forwarded=html.replace('<div class="tgme_widget_message_text">','<a class="tgme_widget_message_forwarded_from" href="https://t.me/other/1">forward</a><div class="tgme_widget_message_text">')
        self.assertEqual(undated_posts(forwarded),[])

    def test_clock_follows_whole_hours_in_bishkek(self):
        current = datetime(2026, 12, 7, 14, 5, tzinfo=timezone.utc)
        self.assertEqual([d.strftime('%H:%M') for d in next_boundaries(current)], ['15:00', '16:00'])
        self.assertEqual(next_boundaries(current.replace(minute=0))[0].strftime('%H:%M'), '15:00')
        from zoneinfo import ZoneInfo
        local=current.astimezone(ZoneInfo('Asia/Bishkek'))
        self.assertEqual([d.astimezone(local.tzinfo).strftime('%H:%M') for d in next_boundaries(local)], ['21:00','22:00'])

    def test_robots_checked_before_original_page(self):
        with patch('leads.crawler.public_get', return_value=(200, {}, b'User-agent: *\nDisallow: /')) as request:
            with self.assertRaisesRegex(ExternalError, 'robots_disallowed'):
                public_page('https://example.com/order/1')
        self.assertEqual(request.call_count, 1)
        self.assertEqual(request.call_args.args[0], 'https://example.com/robots.txt')

    def test_private_dns_answer_is_rejected_before_connection(self):
        with patch('leads.crawler.socket.getaddrinfo', return_value=[(2,1,6,'',('127.0.0.1',443))]), patch('leads.crawler.httpx.Client') as client:
            with self.assertRaisesRegex(ExternalError, 'private_source_address'):
                public_get('https://example.com/order', budget=5)
            client.assert_not_called()

    def test_redirect_to_private_address_cannot_be_read(self):
        with patch('leads.crawler.public_get', side_effect=[(404, {}, b''), (302, {'location':'https://127.0.0.1/secret'}, b'')]) as request:
            with self.assertRaises(ExternalError) as error:
                public_page('https://example.com/order')
            self.assertEqual(request.call_count, 2)
            self.assertEqual(error.exception.code,'invalid_source_url')
            self.assertFalse(error.exception.retryable)

    def test_telegram_original_dates_and_forward_boundaries(self):
        block = '''<div data-post="sewing_orders/20"><div class="tgme_widget_message_text">Ищем цех, платья 300 шт<br><a href="https://t.me/buyer01">заказчик</a></div><a class="tgme_widget_message_date" href="https://t.me/sewing_orders/20"><time datetime="2026-12-07T08:00:00+00:00"></time></a></div>'''
        forwarded = '''<div data-post="sewing_orders/21"><a class="tgme_widget_message_forwarded_from" href="https://t.me/original/5">автор</a><div class="tgme_widget_message_text">переслано</div></div>'''
        posts, originals = parse_posts(block + forwarded)
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0].url, 'https://t.me/sewing_orders/20')
        self.assertEqual(posts[0].published_at.hour, 8)
        self.assertIn('@buyer01', posts[0].content)
        self.assertEqual(originals, ['https://t.me/original/5'])

    def test_repeated_queue_publish_uses_same_durable_key(self):
        from leads.cloud_schedule import send_once
        from vercel.queue import DuplicateIdempotencyKeyError
        async def duplicate(*args, **kwargs):
            raise DuplicateIdempotencyKeyError('duplicate')
        with patch('vercel.queue.QueueClient.send', side_effect=duplicate):
            asyncio.run(send_once('zaruka-ticks', {'at': 1}, 'tick-1', 10))

    def test_failed_model_uses_backup_and_review_excludes_assessor(self):
        from leads.ai import pick_profile
        from leads.config import load
        config, _ = load()
        primary = pick_profile(config, 'assess', 'order', 1)
        backup = pick_profile(config, 'assess', 'order', 2)
        self.assertEqual(primary.role, 'assess')
        self.assertNotEqual(primary.id, backup.id)
        review = pick_profile(config, 'review', 'order', 2, exclude=backup.id)
        self.assertNotEqual(review.id, backup.id)

    def test_html_base_preserves_original_listing_link(self):
        from leads.crawler import index_links
        html = '<base href="https://example.com/"><a href="projects/woman/order">order</a>'
        with patch('leads.crawler.public_page', return_value=('https://example.com/projects/woman', html)):
            self.assertEqual(index_links('https://example.com/projects/woman', ['/projects/woman/']),
                ['https://example.com/projects/woman/order'])

    def test_telegram_pagination_stops_at_window_and_rejects_other_channel(self):
        from leads.telegram_public import previous_page
        html = '<div data-post="sewing_orders/20"><a class="tgme_widget_message_date" href="https://t.me/sewing_orders/20"><time datetime="2026-12-07T08:00:00+00:00"></time></a></div>'
        cutoff = datetime(2026, 12, 6, 8, 0, tzinfo=timezone.utc)
        self.assertEqual(previous_page(html, 'https://t.me/s/sewing_orders', cutoff), 'https://t.me/s/sewing_orders?before=20')
        self.assertIsNone(previous_page(html, 'https://t.me/s/another_channel', cutoff))
        self.assertIsNone(previous_page(html, 'https://t.me/s/sewing_orders?before=20', cutoff))
        self.assertIsNone(previous_page(html, 'https://t.me/s/sewing_orders', cutoff.replace(day=7)))

    def test_discovery_uses_public_message_links_not_buyer_profiles(self):
        from leads.discovery import channel_references
        html = '<a href="https://t.me/buyer_name">contact</a><a href="https://t.me/new_channel/20">post</a><a href="https://t.me/+private">invite</a><a href="https://t.me/c/123/5">private post</a><a href="https://t.me/own_channel/2">self</a>'
        self.assertEqual(channel_references(html, 'https://t.me/s/own_channel'), ['https://t.me/s/new_channel'])

    def test_tavily_undated_hits_are_fetched_not_claimed_as_fresh(self):
        from leads.sources import tavily_links
        from leads.config import SourceProfile
        source = SourceProfile(id='web',kind='tavily_links',key_env='TEST_SEARCH',queries=['пошив'],search_time_range=None)
        import os
        with patch.dict(os.environ,{'TEST_SEARCH':'test-key'}),patch('leads.sources.request_json',return_value={
            'results':[{'url':'https://example.com/undated'},{'url':'https://127.0.0.1/private'}]}) as api:
            self.assertEqual(tavily_links(source,'пошив',10),['https://example.com/undated'])
            self.assertNotIn('filter_by_published_date',api.call_args.kwargs['payload'])
            self.assertNotIn('time_range',api.call_args.kwargs['payload'])


if __name__ == '__main__':
    unittest.main()
