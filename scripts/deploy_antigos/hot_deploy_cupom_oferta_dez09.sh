#!/usr/bin/env bash
# 09/12: cupom não descontava em item "de/por" nem em combo (GRUPOVIP). Sem 502.
# Os 5 arquivos estavam IGUAIS ao HEAD~1 (de282928~1) nos 3 containers (conferido):
# o cp leva só o fix.
set -euo pipefail
cd "$(dirname "$0")/.."
for A in apps/stores/models/product.py apps/stores/models/cart.py apps/stores/models/coupon.py \
         apps/stores/services/checkout_service.py apps/stores/api/serializers.py; do
  for c in pastita_web pastita_celery pastita_celery_beat; do
    docker cp "$A" "$c:/app/$A"
  done
  echo "copiado: $A"
done
docker exec pastita_web kill -HUP 1
docker restart pastita_celery pastita_celery_beat >/dev/null
sleep 8
docker ps --format '{{.Names}} {{.Status}}' | grep -E 'pastita_(web|celery)'
docker commit --no-pause pastita_web pastita_backend:latest >/dev/null && echo "imagem atualizada"
