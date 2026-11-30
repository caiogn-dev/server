"""Cê Saladas (30/11): plano também na maquininha — cartão e vales.

Dono: "aceitamos vales também, alelo, vr, pluxee, a porra toda"; LeCard aguarda
a maquininha (3 dias) — até lá a loja leva a que aceita ou gera o QR.
Rodar: docker exec pastita_web python manage.py shell -c "exec(open('/tmp/m.py').read())"
"""
from apps.stores.models import Store

s = Store.objects.get(slug='ce-saladas')
md = dict(s.metadata or {})
cfg = dict(md.get('planos_de_saladas') or {})
cfg['maquininha'] = {'cartao': True, 'vales': ['Alelo', 'VR', 'Pluxee', 'Ticket', 'LeCard']}
md['planos_de_saladas'] = cfg
s.metadata = md
s.save(update_fields=['metadata'])
print('maquininha:', s.metadata['planos_de_saladas']['maquininha'])
