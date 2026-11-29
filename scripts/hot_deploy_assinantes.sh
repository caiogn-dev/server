#!/usr/bin/env bash
# Hot-deploy da tela Assinantes (29/11): arquivos nos 3 containers, migr 0111,
# gunicorn HUP (sem 502), celery reiniciado, imagem atualizada.
set -euo pipefail
cd "$(dirname "$0")/.."
F="apps/stores/models/plano_de_saladas.py apps/stores/migrations/0111_plano_ajustes.py
   apps/stores/services/assinantes_do_plano.py apps/stores/api/views/plano_views.py apps/stores/urls.py"
for c in pastita_web pastita_celery pastita_celery_beat; do
  for f in $F; do docker cp "$f" "$c:/app/$f"; done
done
docker exec pastita_web python manage.py migrate stores 0111 2>&1 | tail -2
docker exec pastita_web kill -HUP 1
docker restart pastita_celery pastita_celery_beat >/dev/null
for i in $(seq 1 30); do
  c=$(curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:8001/api/v1/public/ce-saladas/availability/ || true)
  [ "$c" = 200 ] && break; sleep 3
done
echo "web=$c"
curl -s -o /dev/null -w "assinantes sem login (esperado 401)=%{http_code}\n" \
  http://127.0.0.1:8001/api/v1/stores/ce-saladas/planos/assinantes/
docker commit --pause=false pastita_web pastita_backend:latest >/dev/null && echo "imagem atualizada"
git push -q origin HEAD && echo "server2 pushado"
git -C ../pastita-dash push -q origin main && echo "painel pushado (timer publica)"
