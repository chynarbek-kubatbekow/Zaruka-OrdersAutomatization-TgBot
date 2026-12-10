from types import SimpleNamespace as Obj
from datetime import timedelta
import unittest
from leads.mtproto import convert
from orders_sender.models import now


class TelegramApiTests(unittest.TestCase):
    def test_only_fresh_public_original_messages_reach_pipeline(self):
        current=now()
        def message(i,peer,date,forward=None):
            return Obj(id=i,peer_id=Obj(channel_id=peer),date=date,fwd_from=forward,message='Нужен пошив 500 платьев')
        result=Obj(chats=[Obj(id=1,username='publicorders'),Obj(id=2,username=None)],messages=[
            message(1,1,current-timedelta(minutes=15)),message(2,1,current-timedelta(hours=25)),
            message(3,2,current),message(4,1,current,Obj()),message(5,1,current+timedelta(minutes=2))])
        rows=convert(result,current)
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0].url,'https://t.me/publicorders/1')
        self.assertEqual(rows[0].published_at,current-timedelta(minutes=15))

    def test_public_group_exposes_public_author_and_reply_path(self):
        current=now()
        message=Obj(id=7,peer_id=Obj(channel_id=1),from_id=Obj(user_id=9),date=current,
            fwd_from=None,message='Ищу цех для партии одежды')
        result=Obj(chats=[Obj(id=1,username='publicorders',megagroup=True)],
            users=[Obj(id=9,username='public_buyer')],messages=[message])
        row=convert(result,current)[0]
        self.assertTrue(row.reply_available)
        self.assertIn('Публичный автор: @public_buyer',row.content)
