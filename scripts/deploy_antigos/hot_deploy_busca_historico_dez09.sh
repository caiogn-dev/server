#!/usr/bin/env bash
# 09/12: busca do Histórico de pedidos tolerante ("marinete" acha "Marinette",
# "raylane" acha pelo nome do WhatsApp) — sem 502.
# order_views.py estava IGUAL ao HEAD anterior (bda3f386) nos 3 containers (conferido).
set -euo pipefail
cd "$(dirname "$0")/.."
ARQS=(apps/stores/api/views/order_views.py apps/stores/services/busca_de_pedidos.py)
for c in pastita_web pastita_celery pastita_celery_beat; do
  for a in "${ARQS[@]}"; do docker cp "$a" "$c:/app/$a"; done
  echo "copiado para $c"
done
docker exec pastita_web kill -HUP 1
docker restart pastita_celery pastita_celery_beat >/dev/null
sleep 8
docker exec pastita_web python manage.py shell -c "
from rest_framework.test import APIRequestFactory, force_authenticate
from django.contrib.auth import get_user_model
from apps.stores.api.views.order_views import StoreOrderViewSet
u = get_user_model().objects.get(pk=14)
for termo in ['marinete', 'marines', 'raylane']:
    req = APIRequestFactory().get('/x', {'store': 'ce-saladas', 'search': termo}); force_authenticate(req, user=u)
    r = StoreOrderViewSet.as_view({'get': 'list'})(req)
    print(termo, r.status_code, r.data['count'])
" 2>&1 | grep -E '^(marinete|marines|raylane)'
docker ps --format '{{.Names}} {{.Status}}' | grep -E 'pastita_(web|celery)'
echo "502 no nginx nos últimos 2 min: $(docker logs --since 2m pastita_nginx 2>&1 | grep -c '" 502 ' || true)"
docker commit --no-pause pastita_web pastita_backend:latest >/dev/null && echo "imagem atualizada"
