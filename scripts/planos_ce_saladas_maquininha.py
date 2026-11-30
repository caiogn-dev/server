"""Cê Saladas (30/11): plano também na maquininha — cartão e vales.

Dono: "aceitamos vales também, alelo, vr, pluxee, a porra toda".
LeCard AINDA NÃO é aceita: a maquininha dela chega em ~3 dias (dono 30/11).
Quando chegar, acrescentar 'LeCard' em `vales` e rodar de novo.
Rodar: docker exec pastita_web python manage.py shell -c "exec(open('/tmp/m.py').read())"
"""
from apps.stores.models import Store

s = Store.objects.get(slug='ce-saladas')
md = dict(s.metadata or {})
cfg = dict(md.get('planos_de_saladas') or {})
cfg['maquininha'] = {'cartao': True, 'vales': ['Alelo', 'VR', 'Pluxee', 'Ticket']}
md['planos_de_saladas'] = cfg
s.metadata = md
s.save(update_fields=['metadata'])
print('maquininha:', s.metadata['planos_de_saladas']['maquininha'])
