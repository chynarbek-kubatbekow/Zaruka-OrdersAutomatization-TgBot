import os
import unittest
from datetime import timedelta
from unittest.mock import patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from fastapi.testclient import TestClient
from leads.models import Candidate, SearchRun
from orders_sender.models import Base, Outbox, User, now
from orders_sender.services import BotService
from orders_sender.schemas import Update
from tests.test_bot import CONFIG, FakeTelegram


class LeadCommandTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://',connect_args={'check_same_thread':False},poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.env = patch.dict(os.environ, {'LEADS_TELEGRAM_CHAT_ID':'-10012345'})
        self.env.start()
        self.sequence = 0
        with Session(self.engine) as db, db.begin():
            for name, chat in [('ours',-10012345), ('other',-10067890)]:
                db.add(SearchRun(id=name,slot=chat,criteria='private requirements',config={},chat_id=chat))
            db.flush()
            for key, run in [('a','ours'),('b','other')]:
                db.add(Candidate(id=key*64,fingerprint=key*64,run_id=run,source_id='public',
                    url='https://example.com/'+run,title='Order '+run,
                    content='Original 😀 '+('long detail ' * 900),published_at=now()-timedelta(hours=1),
                    expires_at=now()+timedelta(hours=23),status='manual',result={
                        'content':'Need 500 dresses.', 'product':'Dresses', 'reason':'Missing public contact.'}))

    def tearDown(self):
        self.env.stop()
        self.engine.dispose()

    def message(self, text, actor=99, group=False, group_id=-10012345):
        self.sequence += 1
        update = Update.model_validate({'update_id':self.sequence,'message':{'from':{'id':actor},
            'chat':{'id':group_id if group else actor,'type':'supergroup' if group else 'private'},'text':text}})
        with Session(self.engine) as db, db.begin():
            for user in db.scalars(select(User)):
                user.last_action_at = now()-timedelta(seconds=2)
            BotService(db, CONFIG, self.sequence).handle(update)
            db.flush()
            items = db.scalars(select(Outbox).where(Outbox.event_key.like(f'update:{self.sequence}:%'))).all()
            return [row.payload for row in items]

    def test_admin_can_read_manual_card_and_original_pages(self):
        listing = self.message('/manual')[0]
        self.assertEqual(listing['chat_id'],99)
        self.assertNotIn('/lead ',listing['text'])
        self.assertIn('https://t.me/zarukarobot?start=l_', listing['reply_markup']['inline_keyboard'][0][0]['url'])
        self.assertNotIn('b'*64,listing['text'])
        card = self.message('/lead '+'a'*12)[0]['text']
        self.assertIn('Need 500 dresses.',card)
        self.assertIn('Missing public contact.',card)
        first = self.message('/original '+'a'*12)[0]['text']
        second = self.message('/original '+'a'*12+' 2')[0]['text']
        self.assertIn('Страница 1/', first)
        self.assertIn('Страница 2/', second)
        self.assertLessEqual(len(first.encode('utf-16-le'))//2,4096)

    def test_commands_is_one_clear_message_in_private_and_target_group(self):
        for actor,group in [(99,False),(99,True),(1,False),(1,True)]:
            result=self.message('/commands@zarukarobot' if group else '/commands',actor=actor,group=group)
            self.assertEqual(len(result),1)
            self.assertEqual(result[0]['chat_id'],-10012345 if group else actor)
            text=result[0]['text']
            for name in ['/manual','/search_status','/failed','/prospects','/tenders','/leads','/lead','/original']:
                self.assertIn(name,text)
            self.assertIn('каждый час',text)
            self.assertNotIn('Need 500 dresses.',text)
            self.assertLessEqual(len(text.encode('utf-16-le'))//2,4096)
        self.assertEqual(self.message('/commands@another_bot',group=True),[])
        self.assertEqual(self.message('/commands',group=True,group_id=-10099999),[])

    def test_non_admin_and_foreign_group_card_never_receive_contents(self):
        self.assertEqual(self.message('/manual',actor=1)[0]['text'],'Недостаточно прав.')
        text = self.message('/lead '+'b'*64)[0]['text']
        self.assertIn('не найдена',text)
        self.assertNotIn('Need 500',text)
        self.assertEqual(self.message('/manual',group=True,group_id=-10099999),[])

    def test_target_group_commands_require_admin_and_ignore_other_bot_mentions(self):
        result = self.message('/manual@zarukarobot', group=True)
        self.assertEqual(result[0]['chat_id'], -10012345)
        self.assertIn('start=l_', result[0]['reply_markup']['inline_keyboard'][0][0]['url'])
        denied = self.message('/manual', actor=1, group=True)
        self.assertEqual(denied[0]['text'], 'Недостаточно прав.')
        self.assertEqual(self.message('/manual@another_bot', group=True), [])

    def test_group_webhook_routes_command_before_source_ingestion(self):
        from orders_sender.api import create_app
        telegram = FakeTelegram()
        update = {'update_id':1001,'message':{'from':{'id':99},'chat':{'id':-10012345,'type':'supergroup'},
            'text':'/manual@zarukarobot','message_id':7,'date':int(now().timestamp())}}
        with TestClient(create_app(CONFIG,self.engine,telegram)) as client:
            response = client.post('/api/telegram/webhook',json=update,
                headers={'x-telegram-bot-api-secret-token':CONFIG.webhook_secret})
            self.assertEqual(response.status_code,200)
        self.assertEqual(telegram.calls[0][1]['chat_id'],-10012345)
        self.assertIn('start=l_',telegram.calls[0][1]['reply_markup']['inline_keyboard'][0][0]['url'])

    def test_group_link_opens_private_card_with_ordered_fields_and_original(self):
        from leads.links import decode
        listing = self.message('/manual',group=True)[0]
        url = listing['reply_markup']['inline_keyboard'][0][0]['url']
        payload = url.split('?start=')[1]
        self.assertLessEqual(len(payload),64)
        self.assertEqual(decode(payload)[0],'/lead')
        card = self.message('/start '+payload)[0]
        self.assertEqual(card['chat_id'],99)
        text = card['text']
        self.assertLess(text.index('Название:'), text.index('Содержание:'))
        self.assertLess(text.index('Содержание:'), text.index('Контакты'))
        self.assertLess(text.index('Контакты'), text.index('Ссылка на публикацию:'))
        self.assertEqual(card['reply_markup']['inline_keyboard'][0][0]['url'],'https://example.com/ours')
        self.assertEqual(self.message('/start '+payload,actor=1)[0]['text'],'Недостаточно прав.')

    def test_deep_links_cannot_escape_destination_scope_or_decode_arbitrary_input(self):
        from leads.links import link
        foreign = link('lead','b'*64).split('?start=')[1]
        self.assertIn('не найдена',self.message('/start '+foreign)[0]['text'])
        self.assertIn('повреждена',self.message('/start l_broken')[0]['text'])
        queue = link('leads','manual 1').split('?start=')[1]
        self.assertIn('Ручная проверка',self.message('/start '+queue)[0]['text'])

    def test_invalid_prefix_and_page_are_bounded(self):
        self.assertIn('Формат',self.message('/lead %')[0]['text'])
        self.assertIn('от 1 до 100',self.message('/manual 9999')[0]['text'])
        self.assertIn('страниц',self.message('/original '+'a'*64+' 100')[0]['text'])

    def test_manual_older_than_25_hours_is_removed_from_lists_and_old_links(self):
        with Session(self.engine) as db, db.begin():
            row = db.get(Candidate,'a'*64)
            row.published_at=now()-timedelta(hours=26)
            row.expires_at=now()-timedelta(hours=2)
        self.assertIn('карточек нет',self.message('/manual')[0]['text'])
        self.assertIn('не найдена',self.message('/lead '+'a'*64)[0]['text'])
        with Session(self.engine) as db:
            self.assertEqual(db.get(Candidate,'a'*64).status,'expired')
            self.assertEqual(db.get(Candidate,'b'*64).status,'manual')

    def test_undated_card_has_original_link_and_no_claim_of_freshness(self):
        with Session(self.engine) as db, db.begin():
            row=db.get(Candidate,'a'*64)
            row.published_at=None
            row.status='undated'
        self.assertIn('дата не указана',self.message('/manual')[0]['text'])
        card=self.message('/lead '+'a'*64)[0]
        self.assertIn('свежесть не подтверждена',card['text'])
        self.assertEqual(card['reply_markup']['inline_keyboard'][0][0]['url'],'https://example.com/ours')
        with Session(self.engine) as db, db.begin():
            db.get(Candidate,'a'*64).created_at=now()-timedelta(hours=26)
        self.message('/manual')
        with Session(self.engine) as db:
            self.assertEqual(db.get(Candidate,'a'*64).status,'expired')

    def test_read_commands_do_not_publish_or_change_candidate_status(self):
        self.message('/manual')
        self.message('/lead '+'a'*64)
        with Session(self.engine) as db:
            self.assertEqual(db.get(Candidate,'a'*64).status,'manual')
            self.assertTrue(all(row.payload['chat_id']==99 for row in db.scalars(select(Outbox))))


if __name__ == '__main__':
    unittest.main()
