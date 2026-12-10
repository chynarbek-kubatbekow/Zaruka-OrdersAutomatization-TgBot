import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from leads.config import LeadConfig, ModelProfile, SourceProfile
from leads.contracts import Assessment, Listing, canonical_url, fresh, render
from leads.models import Candidate, Job, SearchRun
from leads.network import ExternalError, public_endpoint
from leads.page_date import verified_date
from leads.pipeline import claim, execute, ingest, schedule, status, work
from leads.sources import feed_items, search
from leads.telegram import receive
from orders_sender.api import create_app
from orders_sender.models import Outbox, now
from orders_sender.outbox import drain
from tests.test_bot import CONFIG, FakeTelegram


PROFILE = ModelProfile(id="model-a", endpoint="https://api.openai.com/v1/chat/completions", model="test-model", key_env="TEST_AI_KEY")
SOURCE = SourceProfile(id="orders", kind="json", url="https://example.com/orders")
CRITERIA = "Ищем заказчиков на пошив партий одежды. Реклама цехов не подходит."


def assessment(**changes):
    return Assessment(relevant=True, is_customer_order=True, confidence=0.95, title="Пошив футболок",
        explanation="Нужен цех для партии", content="Нужно сшить 500 футболок. Материалы заказчика.",
        contacts=["@customer", "@invented"], reason="Заказ на пошив",
        product="Футболки", quantity="500 шт", **changes)


class LeadTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.engine = create_engine("sqlite:///" + str(Path(self.folder.name) / "test.db"))
        config = Config("alembic.ini")
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
        self.config = LeadConfig(enabled=True, models=[PROFILE], sources=[SOURCE], concurrency=2)
        self.env = patch.dict(os.environ, {"LEADS_TELEGRAM_CHAT_ID": "-10012345"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.engine.dispose()
        self.folder.cleanup()

    def listing(self, **changes):
        return Listing(**({"url": "https://example.com/order/42", "title": "Нужен цех",
            "content": "Нужен пошив партии футболок 500 шт. Контакт @customer.",
            "published_at": now() - timedelta(minutes=10)} | changes))

    def seed(self, config=None, listings=None):
        config = config or self.config
        return ingest(self.engine, config, CRITERIA, "orders", listings or [self.listing()])

    def run_jobs(self, result=None):
        return work(self.engine, self.config, budget=30,
                    search=lambda *_: ([], 0), assess=lambda *_: result or assessment())

    def finish_source_jobs(self):
        # These tests isolate assessment/date verification. Recent candidates
        # now intentionally outrank source jobs, so make discovery a fixture.
        with Session(self.engine) as db, db.begin():
            for job in db.scalars(select(Job).where(Job.kind.in_(['search', 'plan']))):
                job.status = 'done'

    def test_recent_candidate_is_claimed_before_old_candidate_and_backfill(self):
        self.seed(listings=[self.listing(url='https://example.com/old', content='Заказ старый, 500 футболок @customer', published_at=now()-timedelta(hours=6)),
            self.listing(url='https://example.com/new', content='Новый заказ: 200 платьев @other_buyer', published_at=now()-timedelta(minutes=10))])
        picked = claim(self.engine, 2)
        with Session(self.engine) as db:
            job = db.get(Job, picked[0])
            self.assertEqual(job.kind, 'assess')
            self.assertEqual(db.get(Candidate, job.payload['candidate']).url, 'https://example.com/new')

    def test_manual_refresh_does_not_consume_regular_slot_or_repeat(self):
        current = now()
        self.assertEqual(schedule(self.engine, self.config, CRITERIA, current, manual=True)['scheduled'], 1)
        self.assertEqual(schedule(self.engine, self.config, CRITERIA, current, manual=True)['scheduled'], 0)
        self.assertEqual(schedule(self.engine, self.config, CRITERIA, current)['scheduled'], 1)

    def test_initial_discovery_does_not_wait_for_older_ai_backlog(self):
        self.seed(listings=[self.listing(published_at=now()-timedelta(hours=6))])
        picked = claim(self.engine, 2)
        with Session(self.engine) as db:
            self.assertEqual(db.get(Job, picked[0]).kind, 'search')

    def test_changed_news_is_classified_before_entering_manual_queue(self):
        self.seed()
        self.finish_source_jobs()
        self.run_jobs(assessment().model_copy(update={'relevant':False,'is_customer_order':False,'routing':'exclude'}))
        self.seed(listings=[self.listing(content='Telegram сможет показывать публикации брендов людям, которые ещё не подписаны на их каналы.')])
        with Session(self.engine) as db:
            changed = db.scalar(select(Job).where(Job.kind=='assess', Job.status=='pending'))
            self.assertTrue(changed.payload['changed'])
            self.assertEqual(db.get(Candidate,changed.payload['candidate']).status,'pending')
        self.run_jobs(assessment().model_copy(update={'relevant':False,'is_customer_order':False,'routing':'exclude'}))
        with Session(self.engine) as db:
            self.assertTrue(all(c.status=='rejected' for c in db.scalars(select(Candidate))))
            self.assertEqual(db.scalar(select(func.count()).select_from(Outbox)),0)

    def test_google_quota_pauses_source_instead_of_repeating_all_queries(self):
        source = SourceProfile(id='google', kind='gemini_search', key_env='TEST_SEARCH', queries=['заказ платья', 'заказ брюки'])
        config = self.config.model_copy(update={'sources': [source], 'generate_queries': False})
        schedule(self.engine, config, CRITERIA)
        with patch('leads.sources.grounded_links', side_effect=ExternalError('http_429')) as search:
            execute(self.engine, claim(self.engine, 2))
            execute(self.engine, claim(self.engine, 2))
            self.assertEqual(search.call_count, 1)
        from leads.models import SourceRecord
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(SourceRecord)).status, 'paused')
            self.assertEqual(db.scalar(select(func.count()).select_from(Job).where(Job.status == 'pending')), 0)
            self.assertEqual(db.scalar(select(Job).where(Job.status == 'done')).error_code, 'source_cooldown')

    def test_telegram_session_jobs_are_serialized_across_claims(self):
        source = SourceProfile(id='telegram-api',kind='telegram_api',key_env='TELEGRAM_SESSION',
            queries=['channel:пошив','channel:швейные заказы'])
        config = self.config.model_copy(update={'sources':[source],'generate_queries':False})
        schedule(self.engine,config,CRITERIA)
        first = claim(self.engine,3)
        self.assertIsNotNone(first)
        self.assertIsNone(claim(self.engine,3))
        with Session(self.engine) as db, db.begin():
            db.get(Job,first[0]).status='done'
        self.assertIsNotNone(claim(self.engine,3))

    def test_tavily_plan_limit_pauses_remaining_queries_without_buying_credits(self):
        source=SourceProfile(id='web-limit',kind='tavily_links',key_env='TEST_SEARCH',queries=['first','second'])
        config=self.config.model_copy(update={'sources':[source],'generate_queries':False})
        schedule(self.engine,config,CRITERIA)
        with patch('leads.sources.tavily_links',side_effect=ExternalError('http_433',False)) as call:
            execute(self.engine,claim(self.engine,2))
            execute(self.engine,claim(self.engine,2))
        self.assertEqual(call.call_count,1)
        from leads.models import SourceRecord
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(SourceRecord)).status,'paused')

    def test_tavily_channel_hit_reads_current_feed_before_qualification(self):
        source = SourceProfile(id='tavily-public',kind='tavily_links',key_env='TEST_SEARCH',queries=['ищу цех'])
        config = self.config.model_copy(update={'sources':[source],'generate_queries':False})
        schedule(self.engine,config,CRITERIA)
        with patch('leads.sources.tavily_links',return_value=['https://t.me/neworders?before=50']):
            self.assertEqual(execute(self.engine,claim(self.engine,2)), 'grounded')
        # The listing timestamp precedes the fixed start of the scan.
        with Session(self.engine) as db:
            started = db.scalar(select(SearchRun)).created_at
        from leads.contracts import utc
        stamp = (utc(started)-timedelta(seconds=5)).isoformat()
        html = ('<div data-post="neworders/51"><div class="tgme_widget_message_text">Нужен пошив 500 платьев @buyer_orders</div>'
            '<a class="tgme_widget_message_date" href="https://t.me/neworders/51"><time datetime="'+stamp+'"></time></a></div>')
        with patch('leads.crawler.public_page',return_value=('https://t.me/neworders',html)):
            self.assertEqual(execute(self.engine,claim(self.engine,2)), 'telegram_posts')
        with Session(self.engine) as db:
            candidate = db.scalar(select(Candidate))
            self.assertEqual(candidate.url,'https://t.me/neworders/51')
            self.assertEqual(candidate.status,'pending')

    def test_date_failure_cache_avoids_duplicate_download_without_hiding_uncertainty(self):
        self.config = self.config.model_copy(update={'send_run_reports': True})
        schedule(self.engine, self.config, CRITERIA)
        self.finish_source_jobs()
        with Session(self.engine) as db, db.begin():
            run = db.scalar(select(SearchRun))
            for index in range(2):
                db.add(Job(id=f'fetch-{index}', run_id=run.id, task_key=f'fetch-{index}', kind='fetch',
                    payload={'url':'https://example.com/undated', 'source':'orders'}))
        with patch('leads.crawler.fetch_listing', side_effect=ExternalError('publication_date_unverified', False)) as fetch:
            execute(self.engine, claim(self.engine, 2))
            execute(self.engine, claim(self.engine, 2))
            self.assertEqual(fetch.call_count, 1)
        from leads.pipeline import report_completed
        report_completed(self.engine)
        with Session(self.engine) as db:
            text = db.scalar(select(Outbox)).payload['text']
            self.assertIn('Страниц без подтверждённой даты: 2', text)
            self.assertIn('других проверок: 0', text)
            self.assertIn('охват ограничен', text)

    def test_dynamic_public_channels_are_pinned_and_rejected_feeds_not_reenabled(self):
        from leads.discovery import record_source
        config = self.config.model_copy(update={'discover_public_channels': True})
        source = SourceProfile(id='neighbor', kind='telegram_public', url='https://t.me/s/neighbor_channel')
        with Session(self.engine) as db, db.begin():
            record_source(db, source, 'rejected')
            record_source(db, source, 'candidate')
        schedule(self.engine, config, CRITERIA)
        with Session(self.engine) as db:
            self.assertFalse(any(s['url'] == source.url for s in db.scalar(select(SearchRun)).config['sources']))

    def test_schedule_is_once_per_hour_and_pins_requirements(self):
        current = now().replace(minute=0,second=0,microsecond=0)
        self.assertEqual(schedule(self.engine, self.config, CRITERIA, current)["scheduled"], 1)
        self.assertEqual(schedule(self.engine, self.config, "changed", current)["scheduled"], 0)
        self.assertEqual(schedule(self.engine,self.config,CRITERIA,current+timedelta(minutes=30))['scheduled'],0)
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(SearchRun)).criteria, CRITERIA)
            self.assertEqual(db.scalar(select(func.count()).select_from(Job)), 1)

    def test_rotating_queries_are_saved_with_original_pool_indices(self):
        from leads.query_rotation import select_queries
        source=SourceProfile(id='rotating-web',kind='tavily_links',key_env='TEST_SEARCH',
            queries=['query '+str(i) for i in range(6)],queries_per_run=2)
        config=self.config.model_copy(update={'sources':[source],'generate_queries':False})
        current=now().replace(minute=0,second=0,microsecond=0)
        self.assertEqual(schedule(self.engine,config,CRITERIA,current)['scheduled'],2)
        with Session(self.engine) as db:
            jobs=db.scalars(select(Job)).all()
            self.assertEqual({(j.payload['query_index'],j.payload['query']) for j in jobs},set(select_queries(source,current)))
        self.assertEqual(schedule(self.engine,config,CRITERIA,current+timedelta(minutes=30))['scheduled'],0)

    def test_old_half_hour_ticks_are_ignored_and_delayed_hour_tick_runs_once(self):
        from datetime import datetime, timezone
        from unittest.mock import AsyncMock
        current=datetime(2026,12,8,8,30,tzinfo=timezone.utc)
        hour=int(current.replace(minute=0).timestamp())
        with patch('leads.routes.load',return_value=(self.config,CRITERIA)), \
             patch('leads.cloud_schedule.ensure_timers',new=AsyncMock(return_value={})), \
             patch('leads.cloud_schedule.enqueue_worker',new=AsyncMock()), \
             patch('orders_sender.models.now',return_value=current), \
             TestClient(create_app(CONFIG,self.engine,FakeTelegram())) as client:
            headers={'authorization':'Bearer '+CONFIG.jobs_secret}
            old=client.post('/api/jobs/leads/tick',headers=headers).json()
            self.assertEqual(old['scheduled'],0)
            old=client.post('/api/jobs/leads/tick?at='+str(hour+1800),headers=headers).json()
            self.assertEqual(old['skipped'],'obsolete_tick')
            valid=client.post('/api/jobs/leads/tick?at='+str(hour),headers=headers).json()
            self.assertEqual(valid['scheduled'],1)
            duplicate=client.post('/api/jobs/leads/tick?at='+str(hour),headers=headers).json()
            self.assertEqual(duplicate['scheduled'],0)
            stale=client.post('/api/jobs/leads/tick?at='+str(hour-3600),headers=headers).json()
            self.assertEqual(stale['skipped'],'obsolete_tick')
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(SearchRun)),1)

    def test_fixed_run_window_does_not_admit_later_publications(self):
        from leads.pipeline import add_candidates
        current = now()
        schedule(self.engine, self.config, CRITERIA, current)
        with Session(self.engine) as db, db.begin():
            run = db.scalar(select(SearchRun))
            late = self.listing(published_at=current + timedelta(seconds=5))
            self.assertEqual(add_candidates(db, run, self.config, SOURCE.id, [late],
                current + timedelta(seconds=10), window_end=current), 0)

    def test_completed_run_report_is_once_and_waits_for_all_jobs(self):
        from leads.pipeline import report_completed
        self.config = self.config.model_copy(update={"send_run_reports": True})
        schedule(self.engine, self.config, CRITERIA)
        report_completed(self.engine)
        with Session(self.engine) as db, db.begin():
            self.assertEqual(db.scalar(select(func.count()).select_from(Outbox)), 0)
            db.scalar(select(Job)).status = 'done'
        report_completed(self.engine)
        report_completed(self.engine)
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Outbox)), 1)
            self.assertTrue(db.scalar(select(SearchRun)).reported)
            self.assertIn('До готовности отчёта:',db.scalar(select(Outbox)).payload['text'])

    def test_report_discloses_partial_search_and_manual_refresh_requires_secret(self):
        from leads.pipeline import report_completed
        self.config = self.config.model_copy(update={'send_run_reports': True})
        schedule(self.engine, self.config, CRITERIA)
        with Session(self.engine) as db, db.begin():
            job = db.scalar(select(Job))
            job.status, job.error_code = 'failed', 'http_429'
        report_completed(self.engine)
        with Session(self.engine) as db:
            text = db.scalar(select(Outbox)).payload['text']
            self.assertIn('охват ограничен', text)
            self.assertIn('Нулевой результат не означает отсутствие заказов', text)
            self.assertIn('Не выполнено поисковых API-запросов: 1', text)
            self.assertIn('последние 30 минут', text)
        client = TestClient(create_app(CONFIG, self.engine, FakeTelegram()))
        self.assertEqual(client.post('/api/jobs/leads/rescan').status_code, 401)

    def test_cloud_worker_keeps_delivering_remaining_message_parts(self):
        from leads.cloud_schedule import pending
        expires = now() + timedelta(hours=1)
        with Session(self.engine) as db, db.begin():
            db.add(Outbox(id='first', event_key='first', method='sendMessage', payload={}, status='sent', expires_at=expires))
            db.add(Outbox(id='second', event_key='second', method='sendMessage', payload={}, status='pending', expires_at=expires, depends_on='first'))
        self.assertTrue(pending(self.engine))
        with Session(self.engine) as db, db.begin():
            db.get(Outbox, 'first').status = 'uncertain'
        self.assertFalse(pending(self.engine))

    def test_disabled_does_not_touch_database_or_send(self):
        disabled = LeadConfig()
        self.assertFalse(schedule(None, disabled, CRITERIA)["enabled"])
        self.assertEqual(work(None, disabled)["processed"], 0)

    def test_freshness_rejects_old_future_and_handles_local_midnight(self):
        current = datetime(2026, 12, 7, 0, 10, tzinfo=timezone.utc)
        self.assertTrue(fresh(current - timedelta(hours=23), self.config, current))
        self.assertFalse(fresh(current - timedelta(hours=24), self.config, current))
        self.assertFalse(fresh(current + timedelta(seconds=1), self.config, current))
        today = self.config.model_copy(update={"freshness": "today", "timezone": "Asia/Bishkek"})
        self.assertFalse(fresh(current - timedelta(hours=7), today, current))
        self.assertTrue(fresh(current - timedelta(hours=5), today, current))

    def test_duplicate_links_tracking_and_crossposts_are_deduplicated(self):
        self.assertEqual(self.seed(), 1)
        self.assertEqual(self.seed(listings=[self.listing(url="https://example.com/order/42?utm_source=tg#reply")]), 0)
        self.assertEqual(self.seed(listings=[self.listing(url="https://another.example/order/77")]), 0)

    def test_old_and_future_listings_never_reach_ai(self):
        self.assertEqual(self.seed(listings=[self.listing(published_at=now() - timedelta(hours=25)),
                                            self.listing(published_at=now() + timedelta(hours=1))]), 0)

    def test_undated_original_goes_to_manual_never_to_automatic_feed(self):
        from leads.crawler import UndatedPage
        from leads.contracts import UndatedListing
        from leads.pipeline import add_undated
        listing=UndatedListing(url='https://example.com/undated',title='Нужны платья',content='Бренд ищет пошив 500 платьев.')
        schedule(self.engine,self.config,CRITERIA)
        self.finish_source_jobs()
        with Session(self.engine) as db, db.begin():
            run=db.scalar(select(SearchRun))
            db.add(Job(id='unknown-fetch',run_id=run.id,task_key='unknown-fetch',kind='fetch',
                payload={'source':'orders','url':listing.url}))
        with patch('leads.crawler.fetch_listing',side_effect=UndatedPage(listing)):
            self.assertEqual(execute(self.engine,claim(self.engine,2)),'undated')
        self.run_jobs()
        with Session(self.engine) as db, db.begin():
            row=db.scalar(select(Candidate))
            self.assertEqual(row.status,'undated')
            self.assertIsNone(row.published_at)
            self.assertEqual(db.scalar(select(func.count()).select_from(Outbox)),0)
            original_expiry=row.expires_at
            add_undated(db,db.scalar(select(SearchRun)),self.config,'orders',[listing])
            db.flush()
            self.assertEqual(db.scalar(select(func.count()).select_from(Candidate)),1)
            self.assertEqual(row.expires_at,original_expiry)
        # Resolving a real, fresh date retires the unverified draft.
        self.seed(listings=[self.listing(url=listing.url,content=listing.content)])
        with Session(self.engine) as db:
            old=db.scalar(select(Candidate).where(Candidate.published_at.is_(None)))
            self.assertEqual(old.status,'expired')

    def test_undated_advertisement_is_rejected_and_unknown_date_cannot_render(self):
        from leads.contracts import UndatedListing, render
        from leads.pipeline import add_undated
        schedule(self.engine,self.config,CRITERIA)
        self.finish_source_jobs()
        with Session(self.engine) as db, db.begin():
            add_undated(db,db.scalar(select(SearchRun)),self.config,'orders',[
                UndatedListing(url='https://example.com/ad',title='Реклама',content='Предлагаем услуги швейного производства')])
        self.run_jobs(assessment().model_copy(update={'relevant':False,'is_customer_order':False}))
        with Session(self.engine) as db:
            row=db.scalar(select(Candidate))
            self.assertEqual(row.status,'rejected')
            with self.assertRaises(ValueError):
                render(row,assessment())

    def test_undated_page_remains_available_for_manual_review_after_ai_failure(self):
        from leads.contracts import UndatedListing
        from leads.pipeline import add_undated
        schedule(self.engine,self.config,CRITERIA)
        self.finish_source_jobs()
        with Session(self.engine) as db, db.begin():
            add_undated(db,db.scalar(select(SearchRun)),self.config,'orders',[
                UndatedListing(url='https://example.com/unknown',title='Заказ',content='Ищем производство платьев')])
            db.flush()
            db.scalar(select(Job).where(Job.kind=='assess')).attempts=3
        def unavailable(*_):
            raise ExternalError('http_503')
        execute(self.engine,claim(self.engine,2),assess=unavailable)
        with Session(self.engine) as db:
            row=db.scalar(select(Candidate))
            self.assertEqual(row.status,'undated')
            self.assertIn('ИИ недоступен',row.result['reason'])
            self.assertIsNone(row.published_at)

    def test_cleaner_undated_text_is_reassessed_without_renewing_retention(self):
        from leads.contracts import UndatedListing
        from leads.pipeline import add_undated
        schedule(self.engine,self.config,CRITERIA)
        self.finish_source_jobs()
        with Session(self.engine) as db, db.begin():
            run=db.scalar(select(SearchRun))
            first=UndatedListing(url='https://example.com/mixed',title='Заказ',content='Заказ и посторонние предложения поставщиков')
            add_undated(db,run,self.config,'orders',[first])
            db.flush()
            row=db.scalar(select(Candidate));expiry=row.expires_at
            clean=first.model_copy(update={'content':'Нужен пошив 500 платьев. Без комментариев поставщиков.'})
            add_undated(db,run,self.config,'orders',[clean])
            db.flush()
            self.assertEqual(row.expires_at,expiry)
            self.assertEqual(row.content,clean.content)
            self.assertEqual(db.scalar(select(func.count()).select_from(Job).where(Job.kind=='assess',Job.status=='pending')),1)
        self.run_jobs()
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(Candidate)).status,'undated')

    def test_official_public_tender_is_not_sent_as_regular_sewing_order(self):
        source=SourceProfile(id='uk',kind='uk_ocds',url='https://www.find-tender.service.gov.uk/api/1.0/ocdsReleasePackages')
        config=self.config.model_copy(update={'sources':[source]})
        schedule(self.engine,config,CRITERIA)
        with patch('leads.public_apis.uk_ocds',return_value=([self.listing()],0,True)):
            execute(self.engine,claim(self.engine,2))
        self.run_jobs()
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(Candidate)).status,'tender')
            self.assertEqual(db.scalar(select(func.count()).select_from(Outbox)),0)

    def test_manual_retention_uses_publication_age_and_preserves_dedup_record(self):
        from leads.maintenance import cleanup
        self.seed()
        self.finish_source_jobs()
        self.run_jobs(assessment().model_copy(update={'confidence':0.5}))
        current=now()
        with Session(self.engine) as db, db.begin():
            row=db.scalar(select(Candidate))
            row.published_at=current-timedelta(hours=25)
            candidate_id, record_id=row.id,row.record_id
        self.assertEqual(cleanup(self.engine,-10012345,current),0)
        self.assertEqual(cleanup(self.engine,-10012345,current+timedelta(seconds=1)),1)
        self.assertEqual(cleanup(self.engine,-10012345,current+timedelta(seconds=2)),0)
        from leads.models import LeadRecord
        with Session(self.engine) as db:
            self.assertEqual(db.get(Candidate,candidate_id).status,'expired')
            self.assertIsNotNone(db.get(LeadRecord,record_id))

    def test_recommended_order_is_automatically_sent_after_independent_review(self):
        from leads.contracts import Review
        self.config=self.config.model_copy(update={'require_review':True})
        self.seed()
        with patch('leads.ai.review',return_value=Review(approved=True,reason='Факты и контакт подтверждены')):
            self.run_jobs()
        telegram=FakeTelegram()
        self.assertEqual(drain(self.engine,telegram),1)
        payload=telegram.calls[0][1]
        self.assertEqual(payload['chat_id'],-10012345)
        self.assertIn('Рекомендация: связаться с заказчиком',payload['text'])
        self.assertIn('Контакты: @customer',payload['text'])
        self.assertIn('https://example.com/order/42',payload['text'])

    def test_end_to_end_discovery_ai_queue_and_telegram_delivery(self):
        schedule(self.engine, self.config, CRITERIA)
        work(self.engine, self.config, budget=30, search=lambda *_: ([self.listing()], 0), assess=lambda *_: assessment())
        telegram = FakeTelegram()
        self.assertEqual(drain(self.engine, telegram), 1)
        text = telegram.calls[0][1]["text"]
        self.assertIn("Название: Пошив футболок\n(Нужен цех для партии)", text)
        self.assertLess(text.index('Содержание:'),text.index('Контакты:'))
        self.assertLess(text.index('Контакты:'),text.index('Ссылка на объявление:'))
        self.assertIn("Контакты: @customer", text)
        self.assertNotIn("@invented", text)
        self.assertIn("Ссылка на объявление:\nhttps://example.com/order/42", text)
        self.assertEqual(telegram.calls[0][1]["chat_id"], -10012345)

    def test_manual_report_contains_private_card_links_and_no_long_commands(self):
        from leads.pipeline import report_completed
        from leads.links import decode
        self.config = self.config.model_copy(update={'send_run_reports':True})
        self.seed()
        self.finish_source_jobs()
        self.run_jobs(assessment().model_copy(update={'confidence':0.5}))
        report_completed(self.engine)
        with Session(self.engine) as db:
            row=db.scalar(select(Outbox).where(Outbox.event_key.like('lead-report:%')))
            payload=row.payload
            self.assertIn('На ручной проверке: 1',payload['text'])
            link=payload['reply_markup']['inline_keyboard'][0][0]['url']
            self.assertEqual(decode(link.split('?start=')[1])[0],'/lead')
            self.assertNotIn('/lead ',payload['text'])

    def test_non_order_and_low_confidence_cannot_publish(self):
        self.seed()
        rejected = assessment().model_copy(update={"is_customer_order": False})
        self.run_jobs(rejected)
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Outbox)), 0)
            self.assertEqual(db.scalar(select(Candidate)).status, "rejected")

    def test_low_confidence_order_is_not_queued(self):
        self.seed()
        self.run_jobs(assessment().model_copy(update={"confidence": 0.5}))
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Outbox)), 0)

    def test_ai_planner_uses_requirements_and_bounds_generated_searches(self):
        from leads.contracts import QueryPlan
        source = SourceProfile(id="web", kind="tavily", key_env="TEST_SEARCH", queries=[])
        config = self.config.model_copy(update={"sources": [source], "max_queries_per_source": 2})
        schedule(self.engine, config, CRITERIA)
        with patch("leads.ai.plan_queries", return_value=QueryPlan(queries=["заказ футболки", "заказ платья", "заказ худи"])) as planner:
            execute(self.engine, claim(self.engine, 2))
            self.assertEqual(planner.call_args.args[1], CRITERIA)
        with Session(self.engine) as db:
            jobs = db.scalars(select(Job).where(Job.kind == "search")).all()
            self.assertEqual(len(jobs), 2)
            self.assertEqual(jobs[0].payload["query"], "заказ футболки")

    def test_search_date_is_verified_before_ai_and_old_original_rejected(self):
        source = SourceProfile(id="web", kind="tavily", key_env="TEST_SEARCH", queries=["пошив заказ"], domains=["example.com"])
        config = self.config.model_copy(update={"sources": [source], "generate_queries": False})
        ingest(self.engine, config, CRITERIA, "web", [self.listing()])
        self.finish_source_jobs()
        with patch("leads.page_date.verified_date", return_value=now() - timedelta(days=3)), patch("leads.ai.assess") as model:
            execute(self.engine, claim(self.engine, 2))
            model.assert_not_called()
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(Candidate)).status, "expired")
            self.assertEqual(db.scalar(select(func.count()).select_from(Outbox)), 0)

    def test_verified_fresh_date_resumes_in_separate_lease(self):
        source = SourceProfile(id="web", kind="tavily", key_env="TEST_SEARCH", queries=["пошив заказ"], domains=["example.com"])
        config = self.config.model_copy(update={"sources": [source], "generate_queries": False})
        ingest(self.engine, config, CRITERIA, "web", [self.listing()])
        self.finish_source_jobs()
        with patch("leads.page_date.verified_date", return_value=now() - timedelta(minutes=5)):
            self.assertEqual(execute(self.engine, claim(self.engine, 2)), "date_verified")
        self.assertEqual(execute(self.engine, claim(self.engine, 2), assess=lambda *_: assessment()), "qualified")
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(Candidate)).status, "queued")

    def test_verified_source_timestamp_replaces_search_estimate_exactly(self):
        source = SourceProfile(id="web", kind="tavily", key_env="TEST_SEARCH", queries=["пошив заказ"], domains=["example.com"])
        config = self.config.model_copy(update={"sources": [source], "generate_queries": False})
        actual = now() - timedelta(minutes=2)
        ingest(self.engine, config, CRITERIA, "web", [self.listing(published_at=now() - timedelta(hours=10))])
        self.finish_source_jobs()
        with patch("leads.page_date.verified_date", return_value=actual):
            execute(self.engine, claim(self.engine, 2))
        from leads.contracts import utc
        with Session(self.engine) as db:
            self.assertEqual(utc(db.scalar(select(Candidate)).published_at), actual)

    def test_future_source_date_is_not_hidden_by_an_older_search_estimate(self):
        source = SourceProfile(id="web", kind="tavily", key_env="TEST_SEARCH", queries=["пошив заказ"], domains=["example.com"])
        config = self.config.model_copy(update={"sources": [source], "generate_queries": False})
        ingest(self.engine, config, CRITERIA, "web", [self.listing()])
        self.finish_source_jobs()
        with patch("leads.page_date.verified_date", return_value=now() + timedelta(hours=3)):
            self.assertEqual(execute(self.engine, claim(self.engine, 2)), "date_invalid")
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(Candidate)).status, "manual")
            self.assertEqual(db.scalar(select(func.count()).select_from(Outbox)), 0)

    def test_expired_outbox_is_not_delivered(self):
        self.seed()
        self.run_jobs()
        with Session(self.engine) as db, db.begin():
            db.scalar(select(Outbox)).expires_at = now() - timedelta(seconds=1)
        telegram = FakeTelegram()
        self.assertEqual(drain(self.engine, telegram), 0)
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(Outbox)).status, "expired")
            self.assertEqual(db.scalar(select(Outbox)).payload, {})

    def test_global_concurrency_and_stolen_lease_fencing(self):
        self.seed()
        one = claim(self.engine, 1)
        self.assertIsNone(claim(self.engine, 1))
        with Session(self.engine) as db, db.begin():
            db.get(Job, one[0]).available_at = now() - timedelta(seconds=1)
        two = claim(self.engine, 1)
        self.assertNotEqual(one[1], two[1])
        self.assertEqual(execute(self.engine, one, search=lambda *_: ([self.listing()], 0)), "lease_lost")
        with Session(self.engine) as db:
            self.assertEqual(db.get(Job, two[0]).lease, two[1])

    def test_permanent_failure_and_retry_after_are_persisted(self):
        schedule(self.engine, self.config, CRITERIA)
        def fail(*_):
            raise ExternalError("http_429", True, 500)
        execute(self.engine, claim(self.engine, 2), search=fail)
        with Session(self.engine) as db:
            job = db.scalar(select(Job))
            self.assertEqual(job.status, "pending")
            self.assertGreater((job.available_at.replace(tzinfo=timezone.utc) - now()).total_seconds(), 490)
            self.assertEqual(job.error_code, "http_429")

    def test_run_candidate_and_job_budgets(self):
        config = self.config.model_copy(update={"max_candidates_per_run": 1})
        self.assertEqual(self.seed(config=config, listings=[self.listing(), self.listing(
            url="https://example.com/different", content="Заказ на пошив 100 платьев, ищу исполнителя")]), 1)

    def test_multipart_messages_keep_content_and_wait_for_predecessor(self):
        self.seed()
        long = assessment().model_copy(update={"content": ("Подробности заказа 🧵\n" * 400)})
        self.run_jobs(long)
        with Session(self.engine) as db:
            cards = db.scalars(select(Outbox).order_by(Outbox.created_at)).all()
            self.assertGreater(len(cards), 1)
            self.assertTrue(all(len(card.payload["text"].encode("utf-16-le")) // 2 <= 4096 for card in cards))
            self.assertIn(long.content.strip(), "".join(card.payload["text"] for card in cards))
            first_id = cards[0].id
        self.assertEqual(drain(self.engine, FakeTelegram(fail=True)), 0)
        with Session(self.engine) as db:
            self.assertEqual(db.get(Outbox, first_id).attempts, 1)
            self.assertTrue(all(card.attempts == 0 for card in db.scalars(select(Outbox).where(Outbox.depends_on.is_not(None)))))

    def test_staff_routes_require_job_secret_and_hide_content(self):
        self.seed()
        with TestClient(create_app(CONFIG, self.engine, FakeTelegram())) as client:
            for path in ("/api/jobs/leads", "/api/jobs/leads/work", "/api/jobs/leads/status"):
                self.assertEqual(client.get(path).status_code, 401)
            response = client.get("/api/jobs/leads/status", headers={"Authorization": "Bearer " + CONFIG.jobs_secret})
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("@customer", response.text)
            self.assertIn("jobs", response.json())

    def test_telegram_sources_allowlist_and_forwarded_original_date(self):
        config = self.config.model_copy(update={"telegram_source_chat_ids": [-1002222]})
        raw = {"channel_post": {"message_id": 22, "date": int(now().timestamp()),
            "chat": {"id": -1002222, "type": "channel", "username": "sewing_orders"},
            "text": "Ищем цех на пошив 500 футболок @customer"}}
        with patch("leads.telegram.load", return_value=(config, CRITERIA)):
            self.assertTrue(receive(self.engine, raw))
            self.assertTrue(receive(self.engine, raw))
            with Session(self.engine) as db:
                self.assertEqual(db.scalar(select(func.count()).select_from(Candidate)), 1)
            raw["channel_post"]["message_id"] = 23
            raw["channel_post"]["forward_origin"] = {"date": int((now() - timedelta(days=3)).timestamp())}
            self.assertTrue(receive(self.engine, raw))
            raw["channel_post"]["chat"]["id"] = -1009999
            self.assertTrue(receive(self.engine, raw))
            with Session(self.engine) as db:
                self.assertEqual(db.scalar(select(func.count()).select_from(Candidate)), 1)

    def test_reconfigured_requirements_do_not_resend_same_link(self):
        self.seed()
        self.run_jobs()
        with Session(self.engine) as db, db.begin():
            old = db.scalar(select(SearchRun))
            old.slot -= 1
        ingest(self.engine, self.config, CRITERIA + " Новые требования", "orders", [self.listing()])
        self.run_jobs()
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Outbox)), 1)

    def test_three_stage_pipeline_requires_reviewer_before_delivery(self):
        from leads.contracts import Review
        planner = PROFILE.model_copy(update={"id": "planner", "role": "plan"})
        analyst = PROFILE.model_copy(update={"id": "analyst", "role": "assess"})
        reviewer = PROFILE.model_copy(update={"id": "reviewer", "role": "review"})
        self.config = self.config.model_copy(update={"require_review": True, "models": [planner, analyst, reviewer]})
        self.seed()
        self.finish_source_jobs()
        with patch("leads.ai.assess", return_value=assessment()) as model:
            self.assertEqual(execute(self.engine, claim(self.engine, 2)), "awaiting_review")
            self.assertEqual(model.call_args.args[0].id, "analyst")
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Outbox)), 0)
        with patch("leads.ai.review", return_value=Review(approved=True, reason="Соответствует исходнику")) as model:
            self.assertEqual(execute(self.engine, claim(self.engine, 2)), "reviewed")
            self.assertEqual(model.call_args.args[0].id, "reviewer")
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Outbox)), 1)

    def test_reviewer_rejection_cannot_send_unverified_card(self):
        from leads.contracts import Review
        self.config = self.config.model_copy(update={"require_review": True})
        self.seed()
        with patch("leads.ai.review", return_value=Review(approved=False, reason="Цена выдумана")):
            self.run_jobs()
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(Candidate)).status, "manual")
            self.assertEqual(db.scalar(select(func.count()).select_from(Outbox)), 0)

    def test_reviewer_finishes_after_expiry_and_cannot_queue(self):
        from leads.contracts import Review
        self.config = self.config.model_copy(update={"require_review": True})
        self.seed()
        def finish_late(*_):
            with Session(self.engine) as db, db.begin():
                db.scalar(select(Candidate)).expires_at = now() - timedelta(seconds=1)
            return Review(approved=True, reason="Факты верны, но окно уже закрылось")
        with patch("leads.ai.review", side_effect=finish_late):
            self.run_jobs()
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(Candidate)).status, "expired")
            self.assertEqual(db.scalar(select(func.count()).select_from(Outbox)), 0)

    def test_crosspost_dedup_survives_changed_requirements_and_link(self):
        self.seed()
        self.run_jobs()
        with Session(self.engine) as db, db.begin():
            db.scalar(select(SearchRun)).slot -= 1
        added = ingest(self.engine, self.config, CRITERIA + " Добавлены платья", "new-source",
            [self.listing(url="https://another.example/another-id")])
        self.assertEqual(added, 0)
        self.run_jobs()
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Outbox)), 1)

    def test_near_duplicate_same_contact_is_suppressed_but_new_volume_is_not(self):
        text = "Наш бренд ищет швейное производство для пошива 500 женских платьев из нашего материала. Лекала готовы, контакт @customer."
        self.seed(listings=[self.listing(content=text)])
        self.assertEqual(self.seed(listings=[self.listing(url="https://another.example/1", content=text.replace("Наш бренд", "Бренд одежды"))]), 0)
        self.assertEqual(self.seed(listings=[self.listing(url="https://another.example/2", content=text.replace("500", "900"))]), 1)

    def test_earliest_original_invalidates_already_queued_repost(self):
        self.seed()
        self.run_jobs()
        self.seed(listings=[self.listing(url="https://another.example/old", published_at=now() - timedelta(days=3))])
        telegram = FakeTelegram()
        self.assertEqual(drain(self.engine, telegram), 0)
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(Outbox)).status, "expired")

    def test_explicit_old_original_of_fresh_repost_is_not_qualified(self):
        self.assertEqual(self.seed(listings=[self.listing(original_url="https://another.example/original",
            original_published_at=now() - timedelta(days=2))]), 0)
        # A fresh copy of that same text cannot reset the known earliest timestamp.
        self.assertEqual(self.seed(), 0)

    def test_material_change_to_same_url_is_saved_as_update_not_new_card(self):
        self.seed()
        self.run_jobs()
        self.assertEqual(self.seed(listings=[self.listing(content="Нужен пошив партии футболок 900 шт. Контакт @customer.")]), 1)
        self.run_jobs()
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Outbox)), 1)
            self.assertEqual(db.scalar(select(Candidate).where(Candidate.status == "update")).content.count("900"), 1)

    def test_small_b2b_volume_is_not_excluded_but_class_c_is_manual(self):
        self.seed(listings=[self.listing(content="Нужен пошив партии футболок 50 шт. Контакт @customer.")])
        self.run_jobs(assessment().model_copy(update={"quantity": "50 шт", "lead_class": "B"}))
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(Candidate)).status, "queued")
        self.seed(listings=[self.listing(url="https://example.com/medical", content="Нужно производство партии медицинских халатов с сертификатом, контакт @medicalbuyer")])
        self.run_jobs(assessment().model_copy(update={"lead_class": "C"}))
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Outbox)), 1)
            self.assertEqual(db.scalar(select(func.count()).select_from(Candidate).where(Candidate.status == "manual")), 1)

    def test_forbidden_country_is_rejected_but_missing_contact_is_allowed(self):
        self.seed()
        self.run_jobs(assessment().model_copy(update={"kyrgyzstan": "forbidden"}))
        self.seed(listings=[self.listing(url="https://example.com/no-contact", content="Заказ на пошив 400 платьев из шёлка, нужен надёжный производитель")])
        self.run_jobs(assessment().model_copy(update={'contacts':[]}))
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Outbox)), 1)
            payload=db.scalar(select(Outbox)).payload
            self.assertIn('Контакты: не указан',payload['text'])
            self.assertNotIn('@invented',payload['text'])
            self.assertEqual(db.scalar(select(Candidate).where(Candidate.url=='https://example.com/order/42')).status,'rejected')

    def test_order_without_contact_is_sent_after_independent_review(self):
        from leads.contracts import Review
        self.config=self.config.model_copy(update={'require_review':True})
        self.seed(listings=[self.listing(content='Бренд ищет производство для партии 500 платьев. Лекала и материал готовы.')])
        with patch('leads.ai.review',return_value=Review(approved=True,reason='Подходящий заказ, контакт не обязателен')):
            self.run_jobs(assessment().model_copy(update={'contacts':[]}))
        telegram=FakeTelegram()
        self.assertEqual(drain(self.engine,telegram),1)
        self.assertIn('Контакты: не указан',telegram.calls[0][1]['text'])
        self.assertIn('https://example.com/order/42',telegram.calls[0][1]['text'])

    def test_optional_contact_policy_reaches_both_ai_roles_for_existing_snapshots(self):
        from leads import ai
        from leads.contracts import Review
        candidate=self.listing()
        with patch('leads.ai.generate',side_effect=[assessment(),Review(approved=True,reason='Проверено')]) as generate:
            ai.assess(PROFILE,'Старая версия: контакт обязателен',candidate)
            ai.review(PROFILE,'Старая версия: контакт обязателен',candidate,assessment())
        for call in generate.call_args_list:
            self.assertIn(ai.CONTACT_POLICY,call.args[1])

    def test_ambiguous_telegram_delivery_is_not_automatically_retried(self):
        from orders_sender.telegram import TelegramError
        self.seed()
        self.run_jobs()
        class UnknownDelivery:
            def call(self, *_):
                raise TelegramError(retryable=True, ambiguous=True)
        self.assertEqual(drain(self.engine, UnknownDelivery()), 0)
        self.assertEqual(drain(self.engine, FakeTelegram()), 0)
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(Outbox)).status, "uncertain")

    def test_crashed_telegram_sender_does_not_replay_lead_card(self):
        self.seed()
        self.run_jobs()
        with Session(self.engine) as db, db.begin():
            item = db.scalar(select(Outbox))
            item.status, item.available_at = "sending", now() - timedelta(seconds=1)
        self.assertEqual(drain(self.engine, FakeTelegram()), 0)
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(Outbox)).status, "uncertain")

    def test_reviewer_can_hold_rewritten_crosspost_for_duplicate_check(self):
        from leads.contracts import Review
        self.config = self.config.model_copy(update={"require_review": True})
        self.seed()
        with patch("leads.ai.review", return_value=Review(approved=True, reason="Оригинальный заказ")):
            self.run_jobs()
        self.seed(listings=[self.listing(url="https://another.example/rewrite",
            content="Бренд разыскивает подрядчика: необходимо изготовление пяти сотен футболок. Для обсуждения пишите @customer.")])
        def possible_duplicate(profile, criteria, candidate, draft, neighbors):
            self.assertEqual(len(neighbors), 1)
            return Review(approved=False, reason="Вероятный пересказ того же заказа", duplicate_of=neighbors[0]["id"])
        with patch("leads.ai.review", side_effect=possible_duplicate):
            self.run_jobs()
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Outbox)), 1)
            self.assertEqual(db.scalar(select(func.count()).select_from(Candidate).where(Candidate.status == "possible_duplicate")), 1)

    def test_hallucinated_duplicate_id_cannot_suppress_another_real_record(self):
        from leads.contracts import Review
        self.config = self.config.model_copy(update={"require_review": True})
        self.seed()
        with patch("leads.ai.review", return_value=Review(approved=False, reason="Дубль", duplicate_of="x" * 64)):
            self.run_jobs()
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Outbox)), 0)
            self.assertEqual(db.scalar(select(Job).where(Job.kind == "review")).error_code, "invalid_duplicate_reference")


class SourceBoundaryTests(unittest.TestCase):
    def test_assessment_cannot_silently_default_missing_product(self):
        import json
        from leads.ai import generate
        complete = assessment().model_dump()
        missing = {key: value for key, value in complete.items() if key != 'product'}
        profile = PROFILE.model_copy(update={'protocol':'gemini'})
        def reply(value):
            return {'candidates':[{'finishReason':'STOP','content':{'parts':[{'text':json.dumps(value)}]}}]}
        with patch.dict(os.environ, {'TEST_AI_KEY':'test-key'}), patch('leads.ai.request_json', return_value=reply(missing)) as provider:
            with self.assertRaisesRegex(ExternalError, 'invalid_model_output'):
                generate(profile, 'system', 'user', Assessment)
            sent_schema = provider.call_args.kwargs['payload']['generationConfig']['responseFormat']['text']['schema']
            self.assertIn('product', sent_schema['required'])
            self.assertIn('quantity', sent_schema['required'])
        with patch.dict(os.environ, {'TEST_AI_KEY':'test-key'}), patch('leads.ai.request_json', return_value=reply(complete)):
            self.assertEqual(generate(profile, 'system', 'user', Assessment).product, complete['product'])

    def test_gemini_native_schema_role_configuration_and_truncated_response(self):
        from leads.ai import generate
        from leads.config import load
        config, criteria = load()
        self.assertEqual({p.role for p in config.models}, {"plan", "assess", "review"})
        self.assertGreater(len(criteria), 30000)
        # Live search was explicitly enabled by the administrator. The schema
        # remains testable independently of this operational switch.
        self.assertFalse(config.generate_queries)
        profile = config.models[0]
        payload = {"candidates": [{"finishReason": "STOP", "content": {"parts": [
            {"thought": True, "text": "not part of JSON"}, {"text": '{"queries":["заказ пошив платья"]}'}]}}]}
        from leads.contracts import QueryPlan
        with patch.dict(os.environ, {profile.key_env: "test-key"}), patch("leads.ai.request_json", return_value=payload) as client:
            self.assertEqual(generate(profile, "system", "user", QueryPlan).queries, ["заказ пошив платья"])
            kwargs = client.call_args.kwargs
            self.assertEqual(kwargs["headers"], {"x-goog-api-key": "test-key"})
            self.assertIn("schema", kwargs["payload"]["generationConfig"]["responseFormat"]["text"])
            self.assertEqual(kwargs["payload"]["generationConfig"]["thinkingConfig"]["thinkingLevel"], "minimal")
            self.assertNotIn("test-key", client.call_args.args[0])
            payload["candidates"][0]["finishReason"] = "MAX_TOKENS"
            with self.assertRaises(ExternalError):
                generate(profile, "system", "user", QueryPlan)

    def test_robots_block_prevents_page_fetch_and_telegram_date_matches_permalink(self):
        with patch("leads.page_date.request", return_value=b"User-agent: *\nDisallow: /\n") as request:
            with self.assertRaises(ExternalError):
                verified_date("https://example.com/post", ["example.com"])
            self.assertEqual(request.call_count, 1)
        body = b'<a class="tgme_widget_message_date" href="https://t.me/sewing_orders/42"><time datetime="2026-12-07T10:00:00+06:00"></time></a>'
        with patch("leads.page_date.request", side_effect=[b"User-agent: *\nAllow: /", body]):
            self.assertEqual(verified_date("https://t.me/s/sewing_orders/42", ["t.me"]).hour, 4)

    def test_telegram_url_aliases_and_phone_formats_normalize(self):
        from leads.dedup import normalized
        self.assertEqual(canonical_url("https://telegram.me/s/OrdersFeed/42?single=1"), "https://t.me/ordersfeed/42")
        self.assertEqual(normalized("Контакт +7 (999) 123-45-67"), normalized("Контакт +79991234567"))
    def test_rss_publication_not_update_time_and_malformed_items_isolated(self):
        xml = b'''<rss><channel><item><title>Order</title><link>https://example.com/1</link>
            <description>Need sewing factory</description><pubDate>Mon, 07 Dec 2026 10:00:00 GMT</pubDate></item>
            <item><title>Undated</title><link>https://example.com/2</link><description>Order</description></item>
            <item><title>Broken</title></item></channel></rss>'''
        profile = SourceProfile(id="rss", kind="rss", url="https://example.com/rss")
        with patch("leads.sources.request", return_value=xml):
            items, invalid = search(profile, "", 30)
        self.assertEqual(len(items), 2)
        self.assertEqual(invalid, 1)
        self.assertFalse(hasattr(items[1],'published_at'))
        with self.assertRaises(ExternalError):
            list(feed_items(b'<!DOCTYPE rss [<!ENTITY data "boom">]><rss/>'))

    def test_private_endpoints_and_unsafe_listing_links_rejected(self):
        for url in ("http://example.com/", "https://user:pass@example.com", "https://127.0.0.1/orders", "https://localhost/"):
            with self.assertRaises((ValueError, ExternalError)):
                canonical_url(url)
        with patch("socket.getaddrinfo", return_value=[(0, 0, 0, "", ("127.0.0.1", 443))]):
            with self.assertRaises(ExternalError):
                public_endpoint("https://example.com/")

    def test_source_date_metadata_is_required_and_domain_allowlisted(self):
        with patch("leads.page_date.request", return_value=b'<meta property="article:published_time" content="2026-12-07T10:00:00Z">'):
            self.assertEqual(verified_date("https://orders.example/42", ["orders.example"]).hour, 10)
            with self.assertRaises(ExternalError):
                verified_date("https://evil.example/42", ["orders.example"])
        with patch("leads.page_date.request", return_value=b'<meta property="article:modified_time" content="2026-12-07T10:00:00Z">'):
            with self.assertRaises(ExternalError):
                verified_date("https://orders.example/42", ["orders.example"])

    def test_ai_response_requires_schema_and_has_no_action_fields(self):
        from leads.ai import assess
        from types import SimpleNamespace
        candidate = SimpleNamespace(title="Order", content="Need sewing factory")
        with patch.dict(os.environ, {"TEST_AI_KEY": "test-key"}), patch("leads.ai.request_json", return_value={
            "choices": [{"finish_reason": "stop", "message": {"content": '{"relevant": true, "chat_id": 1}'}}]}):
            with self.assertRaises(ExternalError):
                assess(PROFILE, CRITERIA, candidate)
