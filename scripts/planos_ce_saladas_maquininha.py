"""Cê Saladas (30/11): plano SEM maquininha — só Pix, cartão e vale online.

Dono: "tira maquininha, não é pra ter; é só cartão via pagamento online, ou pix".
Cartão (Mercado Pago) e vale (Pagar.me/Cielo) vêm do payment-config da loja,
igual ao checkout. Este script só remove `maquininha` da config do plano.
"""
from apps.stores.models import Store

s = Store.objects.get(slug='ce-saladas')
md = dict(s.metadata or {})
cfg = dict(md.get('planos_de_saladas') or {})
cfg.pop('maquininha', None)
md['planos_de_saladas'] = cfg
s.metadata = md
s.save(update_fields=['metadata'])
print('maquininha:', s.metadata['planos_de_saladas'].get('maquininha'))
