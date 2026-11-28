"""Cadastra os planos de saladas da Cê Saladas em MODO PRÉVIA (28/11).

Clientes não veem nada (`ativo: False`); o dono abre qualquer página com
?previa=1 e vê/compra, inclusive o plano "Teste" de R$ 1 (1 salada + 1 entrega).
Ligar para todos depois: ativo=True, previa=False e remover o tamanho 'teste'.

Rodar: docker exec -i pastita_web python manage.py shell < scripts/planos_ce_saladas_previa.py
"""
from apps.stores.models import Store

Q = '371b3f96-35b4-4748-a56e-225fd791bbae'      # Queridinha
LOMBO = '30d4d80b-cddb-4318-a03e-e078dd3f7ee7'  # Basic Lombo
FILE = 'a3ce3418-9bbb-44da-bef9-e62a173fa48e'   # Especial Filé
ALMO = 'a3ad1c0c-f43f-4bc0-9903-4c1b3804a865'   # Almôndega Premium
TILA = '6ada795c-d8eb-4a9d-8d0e-a5df2c9c9910'   # Tilápia Suprema
SALMAO = 'a5ee438d-4531-46ff-8dd2-f913bc7697ed'
CAMARAO = '6bc13801-1dc4-43a7-aa24-fe255b214994'

loja = Store.objects.get(slug='ce-saladas')
loja.metadata = {
    **(loja.metadata or {}),
    'planos_chamada': 'Queridinha a R$ 33,90 com entrega grátis',
    'planos_de_saladas': {
        'ativo': False,
        'previa': True,
        'tamanhos': [
            {'id': 'mensal', 'nome': 'Mensal', 'saladas': 15, 'entregas': 10, 'dias': 30},
            {'id': 'quinzenal', 'nome': 'Quinzenal', 'saladas': 10, 'entregas': 5, 'dias': 15},
            {'id': 'semanal', 'nome': 'Semanal', 'saladas': 5, 'entregas': 3, 'dias': 7},
            {'id': 'teste', 'nome': 'Teste (só prévia)', 'saladas': 1, 'entregas': 1, 'dias': 7,
             'oculto': True, 'preco_fixo': '1.00'},
        ],
        'faixas': [
            {'id': 'classico', 'nome': 'Clássico', 'produtos': [Q, LOMBO],
             'precos': {'1': '33.90', '2': '34.90'}},
            {'id': 'reforcado', 'nome': 'Reforçado', 'produtos': [FILE, ALMO, TILA, Q, LOMBO],
             'precos': {'1': '39.90', '2': '40.90', '3': '41.90'}},
            {'id': 'all', 'nome': 'ALL Inclusive',
             'produtos': [Q, LOMBO, FILE, ALMO, TILA, SALMAO, CAMARAO],
             'precos': {'todos': '43.90'}, 'premium': [SALMAO, CAMARAO], 'premium_a_cada': 5},
        ],
    },
}
loja.save(update_fields=['metadata'])
print('ok', loja.metadata['planos_de_saladas']['ativo'], loja.metadata['planos_de_saladas']['previa'])
