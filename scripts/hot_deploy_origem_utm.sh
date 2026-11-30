#!/usr/bin/env bash
# Hot-deploy da origem da venda (UTM do anúncio, 30/11): 3 containers, migr 0113,
# gunicorn HUP (sem 502), celery reiniciado, imagem atualizada.
set -euo pipefail
cd "$(dirname "$0")/.."
F="apps/stores/services/origem_utm.py apps/stores/migrations/0113_plano_utm.py
   apps/stores/models/plano_de_saladas.py apps/stores/services/plano_de_saladas.py
   apps/stores/api/views/plano_views.py apps/stores/api/views/storefront_views.py"
for c in pastita_web pastita_celery pastita_celery_beat; do
  for f in $F; do docker cp "$f" "$c:/app/$f"; done
done
docker exec pastita_web python manage.py migrate stores 0113 2>&1 | tail -2
docker exec pastita_web kill -HUP 1
docker restart pastita_celery pastita_celery_beat >/dev/null
for i in $(seq 1 30); do
  c=$(curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:8001/api/v1/public/ce-saladas/availability/ || true)
  [ "$c" = 200 ] && break; sleep 3
done
echo "web=$c"
docker exec pastita_web python manage.py shell -c "
from apps.stores.services.origem_utm import limpar_utm
from apps.stores.models import StoreSaladPlan
assert limpar_utm({'utm_source':'meta','x':1}) == {'utm_source':'meta'}
StoreSaladPlan._meta.get_field('utm'); print('origem utm no ar')" 2>&1 | tail -1
docker commit --pause=false pastita_web pastita_backend:latest >/dev/null && echo "imagem atualizada"
