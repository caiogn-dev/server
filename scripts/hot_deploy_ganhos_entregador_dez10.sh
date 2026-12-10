#!/usr/bin/env bash
# 10/12: aba Ganhos do app do entregador — GET /api/v1/entregador/ganhos/.
# entregador.py e urls_entregador.py estavam IGUAIS ao HEAD da9af79a nos 3 containers (conferido).
set -euo pipefail
cd "$(dirname "$0")/.."
ARQS=(apps/entregas/services/ganhos.py apps/entregas/api/entregador.py apps/entregas/urls_entregador.py)
for c in pastita_web pastita_celery pastita_celery_beat; do
  for a in "${ARQS[@]}"; do docker cp "$a" "$c:/app/$a"; done
  echo "copiado para $c"
done
docker exec pastita_web kill -HUP 1
docker restart pastita_celery pastita_celery_beat >/dev/null
sleep 8
docker exec pastita_web python manage.py shell -c "
from django.urls import reverse
from apps.stores.models import Entregador
from apps.entregas.services.ganhos import ganhos_do_entregador
print('ROTA', reverse('entregador-ganhos'))
for e in Entregador.objects.filter(is_active=True)[:5]:
    g = ganhos_do_entregador([e]); print('LINHA', e.nome[:14], 'hoje', g['hoje'], 'mes', g['mes'])
" 2>&1 | grep -E '^(ROTA|LINHA)' || true
echo "sem token (espera 401): $(docker exec pastita_web curl -s -o /dev/null -w '%{http_code}' http://localhost:8000/api/v1/entregador/ganhos/ 2>/dev/null || echo '?')"
docker ps --format '{{.Names}} {{.Status}}' | grep -E 'pastita_(web|celery)'
echo "502 no nginx nos últimos 2 min: $(docker logs --since 2m pastita_nginx 2>&1 | grep -c '" 502 ' || true)"
docker commit --no-pause pastita_web pastita_backend:latest >/dev/null && echo "imagem atualizada"
