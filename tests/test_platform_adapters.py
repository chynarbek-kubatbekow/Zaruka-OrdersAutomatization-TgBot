import json
import unittest
from datetime import datetime,timezone
from unittest.mock import patch
from leads.platforms import sew_listing,bee_orders
from leads.contracts import UndatedListing
from leads.config import SourceProfile
from leads.public_apis import uk_ocds
from leads.sources import search


class PlatformAdapterTests(unittest.TestCase):
 def test_sew_extracts_buyer_text_without_supplier_comments(self):
  html='''<div class="tp-block-background-white tp-padding-large-small uk-margin-bottom"><h2>Нужны платья</h2>
  <p>Требуется пошив 300 платьев. Материал исполнителя.</p><p>_______________________________________</p><p>Регистрация</p></div>
  <div id="offers">Швейный цех предлагает услуги @supplier</div>'''
  result=sew_listing('https://sew.ooo/projects/woman/order-1',html)
  self.assertIsInstance(result,UndatedListing)
  self.assertIn('300',result.content)
  self.assertNotIn('@supplier',result.content)
  self.assertNotIn('Регистрация',result.content)

 def test_bee_never_substitutes_creation_or_update_for_publication(self):
  data=[{'id':1,'name':2,'description':3,'batch':4,'active_from':5,'created_at':6,'updated_at':7,'user_id':8},
        42,'Заказ на пошив','Нужна партия платьев',500,'2026-12-08 12:00:00',
        '2026-12-08T10:00:00Z','2026-12-08T11:00:00Z','not-a-public-buyer-contact']
  html='<script id="__NUXT_DATA__" type="application/json">'+json.dumps(data)+'</script>'
  result=bee_orders(html)[0]
  self.assertIsInstance(result,UndatedListing)
  self.assertEqual(result.url,'https://bee-online.ru/orders/42')
  self.assertNotIn('not-a-public',result.content)
  self.assertIn('500',result.content)

 def test_uk_api_rejects_amendments_awards_and_unrelated_goods(self):
  source=SourceProfile(id='uk',kind='uk_ocds',url='https://www.find-tender.service.gov.uk/api/1.0/ocdsReleasePackages')
  original={'id':'123456-2026','date':'2026-12-08T10:00:00Z','tag':['tender'],
    'tender':{'title':'Uniform sewing','description':'Make uniforms','status':'active','classification':{'id':'18100000'}},
    'parties':[{'roles':['buyer'],'contactPoint':{'email':'buyer@example.com'}},
               {'roles':['supplier'],'contactPoint':{'email':'supplier@example.com'}}]}
  amended={**original,'id':'123457-2026','tag':['tenderUpdate']}
  awarded={**original,'id':'123458-2026','tag':['award']}
  with patch('leads.public_apis.request_json',return_value={'releases':[original,amended,awarded],'links':{'next':'next-page'}}) as call:
   rows,invalid,limited=uk_ocds(source,datetime(2026,12,8,12,tzinfo=timezone.utc),30)
  self.assertEqual(len(rows),1)
  self.assertEqual(invalid,0)
  self.assertTrue(limited)
  self.assertIn('buyer@example.com',rows[0].content)
  self.assertNotIn('supplier@example.com',rows[0].content)
  self.assertIn('stages=tender',call.call_args.args[0])
  self.assertNotIn('Authorization',str(call.call_args))

 def test_rss_keyword_filter_runs_before_result_limit(self):
  xml=b'<rss><channel>'+b''.join(b'<item><title>Web job</title><link>https://example.com/web</link><description>Software</description></item>' for _ in range(40))+b'<item><title>Sewing order</title><link>https://example.com/sewing</link><description>Need sewing factory</description></item></channel></rss>'
  source=SourceProfile(id='rss',kind='rss',url='https://example.com/rss',include_terms=['sewing'])
  with patch('leads.sources.request',return_value=xml):rows,invalid=search(source,'',1)
  self.assertEqual(len(rows),1)
  self.assertEqual(rows[0].url,'https://example.com/sewing')
  self.assertIsInstance(rows[0],UndatedListing)
