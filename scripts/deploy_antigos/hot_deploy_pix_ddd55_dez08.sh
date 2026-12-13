#!/usr/bin/env bash
# 08/12: fix PIX recusado por DDD vazio (DDD 55 tratado como DDI) — sem 502.
# mp_orders.py estava IGUAL ao HEAD~1 nos 3 containers (conferido): o cp leva só o fix.
set -euo pipefail
cd "$(dirname "$0")/.."
A=apps/stores/services/mp_orders.py
for c in pastita_web pastita_celery pastita_celery_beat; do
  docker cp "$A" "$c:/app/$A"; echo "copiado para $c"
done
docker exec pastita_web kill -HUP 1
docker restart pastita_celery pastita_celery_beat >/dev/null
sleep 8
docker exec pastita_web python -c "
import django, os; os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings.production'); django.setup()
from apps.stores.services.mp_orders import phone_parts
print('(55) 55511-1111 ->', phone_parts('(55) 55511-1111'), '| 5563999887766 ->', phone_parts('5563999887766'))
"
docker ps --format '{{.Names}} {{.Status}}' | grep -E 'pastita_(web|celery)'
docker commit --no-pause pastita_web pastita_backend:latest >/dev/null && echo "imagem atualizada"
