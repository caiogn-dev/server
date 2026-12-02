"""02/12: Especial Filé de Frango entra no Clássico (1 sabor 33,90 · 2 sabores 34,90).

Na quinta o Filé está a 32,99 na promoção do dia — mais barato que o plano —,
e aí o checkout cobra a promoção e guarda o crédito (regra de 28/11).
Rodar: docker exec -i pastita_web python manage.py shell < scripts/plano_classico_com_file.py
"""
import json
from apps.stores.models import Store

FILE = 'a3ce3418-9bbb-44da-bef9-e62a173fa48e'   # Especial Filé de Frango
loja = Store.objects.get(slug='ce-saladas')
cfg = (loja.metadata or {}).get('planos_de_saladas') or {}
print('antes:', json.dumps([f for f in cfg.get('faixas', []) if f.get('id') == 'classico'], ensure_ascii=False))
for f in cfg.get('faixas', []):
    if f.get('id') == 'classico' and FILE not in f.get('produtos', []):
        f['produtos'] = [*f['produtos'], FILE]
Store.objects.filter(id=loja.id).update(metadata={**loja.metadata, 'planos_de_saladas': cfg})
loja.refresh_from_db()
print('depois:', [f['produtos'] for f in loja.metadata['planos_de_saladas']['faixas'] if f['id'] == 'classico'])
