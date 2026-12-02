"""02/12: escada de preço dos planos da Cê Saladas (dono aprovou).

Preço da salada cai com o tamanho; sabor mais caro soma o acréscimo (Lombo +1,
Filé +2); Combo 15 ganha 1 salada de presente e abre marcado. Reforçado fica só
com Almôndega e Tilápia. Backup: docs/backup-ce-saladas-planos-2026-12-02.json
Rodar: docker exec -i pastita_web python manage.py shell < scripts/planos_ce_saladas_escada.py
"""
from apps.stores.models import Store

Q = '371b3f96-35b4-4748-a56e-225fd791bbae'      # Queridinha (custo 14)
LOMBO = '30d4d80b-cddb-4318-a03e-e078dd3f7ee7'  # Basic Lombo (17)
FILE = 'a3ce3418-9bbb-44da-bef9-e62a173fa48e'   # Especial Filé (20)
ALMO = 'a3ad1c0c-f43f-4bc0-9903-4c1b3804a865'   # Almôndega Premium
TILA = '6ada795c-d8eb-4a9d-8d0e-a5df2c9c9910'   # Tilápia Suprema
SALMAO = 'a5ee438d-4531-46ff-8dd2-f913bc7697ed'
CAMARAO = '6bc13801-1dc4-43a7-aa24-fe255b214994'

loja = Store.objects.get(slug='ce-saladas')
cfg = dict((loja.metadata or {}).get('planos_de_saladas') or {})
tam = {t['id']: t for t in cfg.get('tamanhos', [])}
cfg['tamanhos'] = [
    {**tam.get('mensal', {}), 'id': 'mensal', 'nome': 'Combo 15', 'saladas': 15, 'entregas': 10,
     'dias': 30, 'bonus': 1, 'destaque': True},
    {**tam.get('quinzenal', {}), 'id': 'quinzenal', 'nome': 'Combo 10', 'saladas': 10, 'entregas': 5, 'dias': 15},
    {**tam.get('semanal', {}), 'id': 'semanal', 'nome': 'Combo 5', 'saladas': 5, 'entregas': 2, 'dias': 7},
]
cfg['faixas'] = [
    # 02/12 tarde: Clássico + Reforçado viraram UMA faixa; a mistura paga a
    # MÉDIA dos acréscimos (pelo custo: 14 · 17 · 20 · 24,90 · 27) e o sabor
    # acima da média fica com a parte dele.
    {'id': 'classico', 'nome': 'Monte o seu', 'produtos': [Q, LOMBO, FILE, ALMO, TILA],
     'max_sabores': 3, 'preco_pela_media': True,
     'precos_por_tamanho': {'semanal': '35.90', 'quinzenal': '33.90', 'mensal': '31.90'},
     'acrescimos': {LOMBO: '1.00', FILE: '2.00', ALMO: '6.00', TILA: '7.00'}},
    {'id': 'all', 'nome': 'ALL Inclusive', 'todos': True,
     'produtos': [Q, LOMBO, FILE, ALMO, TILA, SALMAO, CAMARAO],
     'precos_por_tamanho': {'semanal': '45.90', 'quinzenal': '43.90', 'mensal': '41.90'},
     'premium': [SALMAO, CAMARAO], 'premium_a_cada': 5},
]
Store.objects.filter(id=loja.id).update(metadata={**loja.metadata, 'planos_de_saladas': cfg})
from apps.stores.services.plano_de_saladas import PlanoDeSaladas
loja.refresh_from_db()
from apps.stores.models import StoreProduct
StoreProduct.objects.filter(id=ALMO).update(cost_price='24.90')
StoreProduct.objects.filter(id=TILA).update(cost_price='27.00')
from django.core.cache import cache
cache.delete(f'store:slug:{loja.slug}')
for t in ('semanal', 'quinzenal', 'mensal'):
    for s in ([Q], [Q, FILE], [Q, ALMO], [TILA]):
        c = PlanoDeSaladas.cotar(loja, t, 'classico', s)
        print(t, len(s), c['preco_unitario'], c['valor'], c['saladas'], 'cota', c['premium_limite'])
