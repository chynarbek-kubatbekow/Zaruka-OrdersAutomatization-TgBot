import os
import unittest
from datetime import timedelta
from unittest.mock import patch
from sqlalchemy import event, select
from sqlalchemy.orm import Session
from leads.maintenance import compact_history
from leads.models import Candidate, Job, LeadAlias, LeadRecord, SearchRun
from leads.pipeline import report_completed
from orders_sender.models import Outbox, now
from tests import test_leads as fixtures


class RetentionTests(unittest.TestCase):
    setUp = fixtures.LeadTests.setUp
    tearDown = fixtures.LeadTests.tearDown
    listing = fixtures.LeadTests.listing
    seed = fixtures.LeadTests.seed
    run_jobs = fixtures.LeadTests.run_jobs
    finish_source_jobs = fixtures.LeadTests.finish_source_jobs

    def test_compaction_keeps_active_work_and_delivery_identities(self):
        self.seed()
        current = now()
        with Session(self.engine) as db, db.begin():
            run = db.scalar(select(SearchRun))
            run.created_at = current-timedelta(days=8)
            run.reported = True
            card = db.scalar(select(Candidate))
            card.status = 'expired'
            card.expires_at = current-timedelta(days=7)
            card.result = {'content':'old model body'}
            record = db.scalar(select(LeadRecord))
            record.created_at = current-timedelta(days=8)
            for job in db.scalars(select(Job)):
                job.status = 'done'
                job.error_code = 'diagnostic_kept'
            db.add(Outbox(id='uncertain',event_key='lead:original:000',method='sendMessage',
                payload={'text':'needs reconciliation'},status='uncertain',created_at=current-timedelta(days=8)))
            # A separate old run with active work must retain its payload.
            db.add(SearchRun(id='active',slot=999,chat_id=run.chat_id,criteria=run.criteria,
                config=run.config,created_at=current-timedelta(days=8),reported=True))
            db.flush()
            db.add(Job(id='pending',run_id='active',task_key='pending',kind='search',
                payload={'source':'orders'},status='pending'))
        with Session(self.engine) as db, db.begin():
            stats = compact_history(db,current)
            self.assertGreater(stats['job_payloads'],0)
        with Session(self.engine) as db:
            self.assertEqual(db.get(Job,'pending').payload,{'source':'orders'})
            self.assertEqual(db.get(Outbox,'uncertain').payload,{'text':'needs reconciliation'})
            self.assertEqual(db.scalar(select(Candidate)).content,'')
            self.assertIsNone(db.scalar(select(Candidate)).result)
            self.assertEqual(db.scalar(select(LeadRecord)).normalized_text,'')
            self.assertIsNotNone(db.scalar(select(LeadAlias)))
            job = db.scalar(select(Job).where(Job.id!='pending'))
            self.assertEqual(job.payload,{})
            self.assertEqual(job.error_code,'diagnostic_kept')

    def test_empty_success_report_is_suppressed_but_error_is_reported(self):
        config = self.config.model_copy(update={'send_run_reports':True,'send_empty_run_reports':False})
        self.seed(config=config)
        with Session(self.engine) as db, db.begin():
            for job in db.scalars(select(Job)):
                job.status = 'done'
            db.scalar(select(Candidate)).status = 'rejected'
        report_completed(self.engine)
        with Session(self.engine) as db, db.begin():
            self.assertIsNone(db.scalar(select(Outbox)))
            self.assertTrue(db.scalar(select(SearchRun)).reported)
            db.scalar(select(SearchRun)).reported = False
            job = db.scalar(select(Job))
            job.status,job.error_code = 'failed','http_503'
        report_completed(self.engine)
        with Session(self.engine) as db:
            self.assertIn('охват ограничен',db.scalar(select(Outbox)).payload['text'])

    def test_batch_fuzzy_dedup_reads_recent_bodies_once(self):
        statements = []
        def capture(conn,cursor,statement,parameters,context,executemany):
            if 'FROM lead_records' in statement and 'ORDER BY lead_records.created_at' in statement:
                statements.append(statement)
        event.listen(self.engine,'before_cursor_execute',capture)
        try:
            self.seed(listings=[self.listing(url=f'https://example.com/order/{i}',
                content=f'Требуется пошив {200+i} изделий, разные условия {i}, заказчик @customer{i}') for i in range(20)])
        finally:
            event.remove(self.engine,'before_cursor_execute',capture)
        self.assertEqual(len(statements),1)

    def test_pre_move_order_requires_manual_reconciliation(self):
        self.seed()
        self.finish_source_jobs()
        with patch.dict(os.environ,{'LEADS_AUTO_PUBLISH_NOT_BEFORE':str(int(now().timestamp()))}):
            self.run_jobs(fixtures.assessment())
        with Session(self.engine) as db:
            card = db.scalar(select(Candidate))
            self.assertEqual(card.status,'manual')
            self.assertTrue(card.result['_migration_review'])
            self.assertIsNone(db.scalar(select(Outbox)))


if __name__ == '__main__':
    unittest.main()
