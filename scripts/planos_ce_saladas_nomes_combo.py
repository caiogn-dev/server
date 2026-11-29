"""29/11 — dono escolheu: tamanhos do plano viram "Combo 5/10/15".

"Mensal" soava como 30 saladas; o nome agora é a quantidade. Só muda `nome`
em metadata.planos_de_saladas.tamanhos — ids, preços e planos já vendidos ficam.
Rodar: docker exec -i pastita_web python manage.py shell < scripts/planos_ce_saladas_nomes_combo.py
"""
from apps.stores.models import Store

s = Store.objects.get(slug='ce-saladas')
cfg = s.metadata.get('planos_de_saladas') or {}
for t in cfg.get('tamanhos', []):
    if not t.get('oculto'):
        t['nome'] = f"Combo {int(t['saladas'])}"
s.metadata['planos_de_saladas'] = cfg
s.save(update_fields=['metadata'])
print([(t['id'], t['nome'], t['saladas']) for t in cfg.get('tamanhos', [])])
