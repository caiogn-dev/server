#!/usr/bin/env bash
# Hot-deploy dos planos: Assinantes (29/11) + cartão/vale online (30/11): 3 containers, migr 0111+0112,
# gunicorn HUP (sem 502), celery reiniciado, imagem atualizada.
set -euo pipefail
cd "$(dirname "$0")/.."
F="apps/stores/models/plano_de_saladas.py apps/stores/migrations/0111_plano_ajustes.py
   apps/stores/migrations/0112_plano_forma_pagamento.py
   apps/stores/services/assinantes_do_plano.py apps/stores/services/plano_de_saladas.py
   apps/stores/api/views/plano_views.py apps/stores/urls.py apps/stores/tasks.py apps/stores/signals.py
   apps/stores/services/cashback_service.py"
for c in pastita_web pastita_celery pastita_celery_beat; do
  for f in $F; do docker cp "$f" "$c:/app/$f"; done
done
docker exec pastita_web python manage.py migrate stores 0112 2>&1 | tail -2
docker exec pastita_web kill -HUP 1
docker restart pastita_celery pastita_celery_beat >/dev/null
for i in $(seq 1 30); do
  c=$(curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:8001/api/v1/public/ce-saladas/availability/ || true)
  [ "$c" = 200 ] && break; sleep 3
done
echo "web=$c"
curl -s -o /dev/null -w "assinantes sem login (esperado 401)=%{http_code}\n" \
  http://127.0.0.1:8001/api/v1/stores/ce-saladas/planos/assinantes/
docker cp scripts/planos_ce_saladas_maquininha.py pastita_web:/tmp/m.py
docker exec pastita_web python manage.py shell -c "exec(open('/tmp/m.py').read())" 2>&1 | tail -1
curl -s http://127.0.0.1:8001/api/v1/stores/ce-saladas/planos/ | grep -o '"maquininha":[a-z]*' || true
curl -s -o /dev/null -w "compra com forma inválida (esperado 400)=%{http_code}\n" -H 'Content-Type: application/json' \
  -d '{"phone":"63999990000","tamanho":"x","faixa":"x","pagamento":"boleto"}' \
  http://127.0.0.1:8001/api/v1/stores/ce-saladas/planos/comprar/
docker commit --pause=false pastita_web pastita_backend:latest >/dev/null && echo "imagem atualizada"
git push -q origin HEAD && echo "server2 pushado"
git -C ../pastita-dash push -q origin main && echo "painel pushado (timer publica)"
