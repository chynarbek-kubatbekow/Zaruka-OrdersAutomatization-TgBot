"""Recheck fresh manual cards affected by the missing product schema bug."""
import argparse
import json
from uuid import uuid4


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    try:
        from sqlalchemy import select
        from sqlalchemy.orm import Session
        from leads.models import Candidate, Job
        from leads.pipeline import once, runtime_lock
        from orders_sender.db import engine
        from orders_sender.models import now
        selected = queued = 0
        with Session(engine()) as db, db.begin():
            runtime_lock(db)
            rows = db.scalars(select(Candidate).where(Candidate.status == 'manual',
                Candidate.expires_at > now()).order_by(Candidate.created_at.desc()).limit(100))
            for row in rows:
                result = row.result or {}
                if not result.get('relevant') or not result.get('is_customer_order'):
                    continue
                if str(result.get('product', '')).strip().casefold() not in {'', 'не указано', 'не указан', 'unknown'}:
                    continue
                selected += 1
                if args.apply and once(db, Job, {'id': uuid4().hex, 'run_id': row.run_id,
                    'task_key': 'schema-v2:' + row.id, 'kind': 'assess',
                    'payload': {'candidate': row.id, 'priority': 100}}):
                    row.status = 'pending'
                    queued += 1
        print(json.dumps({'eligible': selected, 'queued': queued, 'applied': args.apply}))
    except Exception as error:
        raise SystemExit('Recheck failed: ' + type(error).__name__ + '; details omitted.') from None


if __name__ == '__main__':
    main()
