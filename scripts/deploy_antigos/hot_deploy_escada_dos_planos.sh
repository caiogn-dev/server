#!/usr/bin/env bash
# 02/12: escada de preço dos planos (servidor + dados). 3 containers, HUP sem 502.
set -euo pipefail
cd "$(dirname "$0")/.."
F="apps/stores/services/plano_de_saladas.py apps/stores/api/views/plano_views.py"
for c in pastita_web pastita_celery pastita_celery_beat; do
  for f in $F; do docker cp "$f" "$c:/app/$f"; done
done
docker exec pastita_web kill -HUP 1
docker restart pastita_celery pastita_celery_beat >/dev/null
for i in $(seq 1 30); do
  c=$(curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:8001/api/v1/public/ce-saladas/availability/ || true)
  [ "$c" = 200 ] && break; sleep 3
done
echo "web=$c"
sleep 3
docker exec -i pastita_web python manage.py shell < scripts/planos_ce_saladas_escada.py 2>&1 | tail -3
curl -s http://127.0.0.1:8001/api/v1/stores/ce-saladas/planos/ | grep -o '"precos_por_tamanho":{[^}]*}' | head -3
docker commit --no-pause pastita_web pastita_backend:latest >/dev/null && echo "imagem atualizada"
git push -q origin HEAD && echo "server2 pushado"
