import json
import yaml
import jsonschema
from jsonschema import Draft202012Validator
from pathlib import Path
from vintired_api.service import VintiredService
openapi=yaml.safe_load(open('openapi.yaml',encoding='utf-8'))
schemas=openapi['components']['schemas']
s=VintiredService()
def check(name, instance):
    schema=schemas[name]
    resolver=jsonschema.RefResolver.from_schema(openapi)
    try:
        Draft202012Validator(schema, resolver=resolver).validate(instance)
        print('OK',name)
    except Exception as e:
        print('FAIL',name,str(e)[:1200])
# actual stored bodies
for table,schema in [('listings','Listing'),('orders','Order'),('conversations','Conversation'),('notifications','Notification')]:
    for row in s.store.query(f'SELECT body FROM {table} LIMIT 5'):
        check(schema,json.loads(row['body']))
for row in s.store.query('SELECT body FROM messages LIMIT 5'):
    check('Message',json.loads(row['body']))
for row in s.store.query('SELECT body FROM offers LIMIT 5'):
    body=json.loads(row['body']); body={k:v for k,v in body.items() if not k.startswith('_')}
    check('Offer',body)
check('Account',s.account())
print('done')
