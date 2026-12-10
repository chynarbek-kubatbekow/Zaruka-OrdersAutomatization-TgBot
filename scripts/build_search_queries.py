"""Generate the reviewed static product/language/region query banks."""
import json
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
PRODUCTS={
 'dresses':('женские платья','көйнөк','көйлек',"ayollar ko'ylagi",'dresses'),
 'trousers':('женские брюки','шым','шалбар','shim','trousers'),
 'suits':('женские костюмы','костюм','костюм','kostyum','suits'),
 'shirts':('рубашки блузки','рубашка','жейде',"ko'ylak bluzka",'shirts blouses'),
 'knitwear':('трикотаж одежда','трикотаж кийим','трикотаж киім','trikotaj kiyim','knitwear'),
}
RU_INTENTS=['ищем цех','разместим заказ','требуется контрактный пошив','нужен производитель']
REGIONS=['Кыргызстан Бишкек','Россия Москва','Россия Санкт-Петербург','Казахстан Алматы','Узбекистан Ташкент','Беларусь Минск']
OTHER={
 'ky':('Кыргызстан Бишкек',['тигүү цехи керек','тигүүгө заказ беребиз','кийим тигүү өндүрүшүн издейбиз','кийим өндүрүүчү керек']),
 'kk':('Қазақстан Алматы',['тігін цехын іздейміз','киім тігуге тапсырыс береміз','келісімшартпен тігу қажет','киім өндіруші керек']),
 'uz':("O‘zbekiston Toshkent",['tikuv sexi kerak','tikishga buyurtma beramiz','kontrakt asosida tikish kerak','kiyim ishlab chiqaruvchi izlaymiz']),
 'en':('international',['brand looking for sewing factory','place garment manufacturing order','contract sewing services wanted','clothing manufacturer needed']),
}


def build():
 config_path=ROOT/'config/leads.json'
 config=json.loads(config_path.read_text(encoding='utf-8'))
 rows=[];sources=[]
 for offset,(product,terms) in enumerate(PRODUCTS.items()):
  groups={'ru':[{'language':'ru','region':region,'intent':intent,'query':f'{intent} {terms[0]} пошив партия {region}'} for region in REGIONS for intent in RU_INTENTS]}
  for idx,(language,(region,intents)) in enumerate(OTHER.items(),1):
   groups[language]=[{'language':language,'region':region,'intent':intent,'query':f'{intent} {terms[idx]}'+(' bulk order' if language=='en' else ' '+region)} for intent in intents]
  # Interleave languages instead of waiting for all Russian queries to finish.
  bank=[]
  for index in range(24):
   for values in groups.values():
    if index<len(values):bank.append(values[index])
  sid='web-'+product
  for index,row in enumerate(bank):rows.append({'source':sid,'index':index,'product':product,**row})
  sources.append({'id':sid,'kind':'tavily_links','key_env':'TAVILY_API_KEY','search_time_range':'day',
    'queries_per_run':2,'rotation_offset':offset*7,'queries':[row['query'] for row in bank]})
 config['sources']=[s for s in config['sources'] if s['id'] not in {'tavily-fresh',*{s['id'] for s in sources}}]
 discovery=next(s for s in config['sources'] if s['id']=='tavily-discovery')
 discovery.update(queries_per_run=2,rotation_offset=3,queries=[
  'заказы на пошив одежды биржа ищем производство',
  'разместить заказ на пошив платья брюки производство',
  'site:t.me/s/ ищу цех пошив партия',
  'швейные заказы Кыргызстан Казахстан заказчик',
  'garment manufacturing orders buyer requests sewing',
  'тігін тапсырыс өндіріс іздейміз',
  'тигүүгө заказ өндүрүш керек',
  'tikuv buyurtmalari ishlab chiqaruvchi kerak'])
 config['sources'].extend(sources)
 config['max_web_queries_per_run']=12
 config_path.write_text(json.dumps(config,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
 (ROOT/'config/search_matrix.json').write_text(json.dumps({'version':1,'products':list(PRODUCTS),'rows':rows},ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
 print(json.dumps({'product_queries':len(rows),'products':len(PRODUCTS),'languages':5,'web_queries_per_run':12}))


if __name__=='__main__':build()
