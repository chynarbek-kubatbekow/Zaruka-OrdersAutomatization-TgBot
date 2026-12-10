import json
import unittest
from datetime import datetime,timedelta,timezone
from pathlib import Path
from leads.config import load,LeadConfig
from leads.query_rotation import select_queries


class QueryRotationTests(unittest.TestCase):
 def test_product_language_region_matrix_is_real_and_covers_all_in_24_hours(self):
  config,_=load()
  matrix=json.loads((Path(__file__).resolve().parents[1]/'config/search_matrix.json').read_text(encoding='utf-8'))
  self.assertEqual(len(matrix['rows']),200)
  self.assertEqual({r['language'] for r in matrix['rows']},{'ru','ky','kk','uz','en'})
  self.assertEqual(len({r['product'] for r in matrix['rows']}),5)
  self.assertEqual({r['intent'] for r in matrix['rows'] if r['language']=='ru'},
    {'ищем цех','разместим заказ','требуется контрактный пошив','нужен производитель'})
  self.assertEqual(len({r['region'] for r in matrix['rows'] if r['language']=='ru'}),6)
  for row in matrix['rows']:
   source=next(s for s in config.sources if s.id==row['source'])
   self.assertEqual(source.queries[row['index']],row['query'])
  start=datetime(2026,12,8,11,tzinfo=timezone.utc)
  for source in [s for s in config.sources if s.id.startswith('web-')]:
   seen=set()
   for hour in range(24):
    picked=select_queries(source,start+timedelta(hours=hour))
    self.assertEqual(len(picked),2)
    seen.update(index for index,_ in picked)
   self.assertEqual(seen,set(range(len(source.queries))))
   self.assertEqual(select_queries(source,start),select_queries(source,start+timedelta(minutes=50)))
   self.assertFalse(set(select_queries(source,start)) & set(select_queries(source,start+timedelta(hours=1))))

 def test_cost_budget_is_bounded_and_misconfiguration_is_rejected(self):
  config,_=load()
  current=datetime(2026,12,8,11,tzinfo=timezone.utc)
  self.assertEqual(sum(len(select_queries(s,current)) for s in config.sources if s.kind=='tavily_links'),12)
  data=config.model_dump()
  data['max_web_queries_per_run']=11
  with self.assertRaises(ValueError):LeadConfig.model_validate(data)
