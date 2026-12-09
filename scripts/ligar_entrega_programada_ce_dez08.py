"""Liga a entrega programada na Cê Saladas (dono, 08/12/2026).

Rodar DEPOIS do hot_deploy_entrega_programada_dez08.sh:
    docker exec -i pastita_web python manage.py shell < scripts/ligar_entrega_programada_ce_dez08.py

Desligar (volta tudo como era — a entrega do dia nunca mudou):
    docker exec pastita_web python manage.py shell -c "from apps.stores.models import Store; s=Store.objects.get(slug='ce-saladas'); m=dict(s.metadata); m['entrega_programada']['ativo']=False; s.metadata=m; s.save(update_fields=['metadata'])"

Regra (decidida com o dono, a partir da proposta da Aurora Entregas):
- Pedido feito até 17h do dia ANTERIOR à entrega (sábado/domingo valem para
  segunda); o cliente escolhe a faixa de horário.
- A entrega do dia não muda: frete grátis até 10 km a partir de R$ 32,99 e a
  taxa de hoje acima disso (Taquaralto R$ 40 etc.).
- Programada: taxa da rota agrupada da Aurora — por bairro distante (casado
  pelo PINO) ou por faixa de km — e o cliente paga 80% / 48% / 20% / 0% dela
  conforme o valor do pedido (R$ 0 / 59,90 / 99,90 / 129,90).
- Nunca cobra mais que a entrega do dia; perto de casa o grátis continua.
"""
from django.db import transaction

from apps.stores.models import Store
from apps.stores.services import entrega_programada as ep

CONFIG = {
    'ativo': True,
    'corte': '17:00',
    # Dono 08/12 noite: "libera esses bairros apenas como programadas" — bairro
    # da lista além dos 16 km do dia (Taquari, Bertaville…) entra SÓ programado,
    # até 30 km de rota.
    'alcance_km': 30,
    # Tabela "programada" da Aurora por km de ROTA (ate_km inclusivo).
    'faixas': [
        {'ate_km': 3, 'taxa': 7},
        {'ate_km': 5, 'taxa': 8},
        {'ate_km': 8.99, 'taxa': 10},
        {'ate_km': 10.99, 'taxa': 12},
        {'ate_km': 12.99, 'taxa': 13},
        {'ate_km': 14.99, 'taxa': 16},
        {'ate_km': 16.99, 'taxa': 17},
        {'ate_km': 17.99, 'taxa': 18},
    ],
    # Bairros da Aurora. A primeira que casar vence: as mais baratas antes.
    'regioes': [
        {'name': 'Bertaville / Irmã Dulce / União Sul', 'taxa': 18,
         'keywords': ['bertaville', 'bertha ville', 'jardim bertaville', 'irma dulce', 'uniao sul']},
        {'name': 'Água Fria / Mirante / Caribe / Polinésia', 'taxa': 18,
         'keywords': ['agua fria', 'mirante', 'caribe', 'polinesia']},
        {'name': 'Aureny', 'taxa': 20, 'keywords': ['aureny', 'aurenys', 'aureni']},  # Google: "Jardim Aureni II"
        {'name': 'Setor Universitário', 'taxa': 20, 'keywords': ['setor universitario']},
        {'name': 'Taquaralto', 'taxa': 25, 'keywords': ['taquaralto', 'morada do sol', 'santa fe']},  # Google: "Santa Fe VI"
        {'name': 'Taquari', 'taxa': 28, 'keywords': ['taquari']},
        {'name': 'Aeroporto / Luzimangues', 'taxa': 35, 'keywords': ['aeroporto', 'luzimangues']},
        # O Google devolve "Porto Nacional" para Luzimangues; só a distância
        # (linha reta) separa o distrito da cidade de Porto (Agrião, 06/10).
        {'name': 'Aeroporto / Luzimangues', 'taxa': 35, 'keywords': ['porto nacional'], 'ate_km': 30},
    ],
    'progressivo': [
        {'a_partir_de': 0, 'cliente_paga': 80},
        {'a_partir_de': 59.90, 'cliente_paga': 48},
        {'a_partir_de': 99.90, 'cliente_paga': 20},
        {'a_partir_de': 129.90, 'cliente_paga': 0},
    ],
}

with transaction.atomic():
    loja = Store.objects.select_for_update().get(slug='ce-saladas')
    meta = dict(loja.metadata or {})
    antes = meta.get('entrega_programada')
    meta['entrega_programada'] = CONFIG
    loja.metadata = meta
    loja.save(update_fields=['metadata'])

loja.refresh_from_db()
print('antes :', antes)
print('vitrine:', ep.para_vitrine(loja))
print('1ª data programada a partir de agora:', ep.primeira_data(loja))
cfg = ep.config(loja)
for nome, km, subtotal, taxa_do_dia in [
    ('Taquaralto, R$ 39,99', 19, 39.99, 40), ('Taquaralto, R$ 59,90', 19, 59.90, 40),
    ('Taquaralto, R$ 129,90', 19, 129.90, 40), ('12 km sem bairro, R$ 30', 12, 30, 19),
]:
    regiao = next((r for r in cfg.regioes if r['name'] == 'Taquaralto'), None) if 'Taquaralto' in nome else None
    base = ep.taxa_base(cfg, km, regiao)
    pct = ep.percentual(cfg, subtotal)
    print(f'  {nome}: hoje R$ {taxa_do_dia} → programada R$ {base * pct / 100:.2f} ({pct}% de {base})')
