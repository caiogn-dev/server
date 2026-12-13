#!/usr/bin/env bash
# 12/12: rede da 99Food — as ~9 marcas da Agrião na 99 caem no painel da Agrião
# (mesmo esquema da rede do iFood). Store.metadata['rede_99'] = app_shop_id das
# marcas; o pedido guarda a marca e o código, e confirmar/pronto/cancelar voltam
# com o token DA MARCA. Sem migration.
# Os 3 arquivos estavam IGUAIS ao HEAD anterior nos 3 containers (md5 conferido):
# o cp leva só esta mudança.
set -euo pipefail
cd "$(dirname "$0")/.."
ARQS=(
  apps/stores/services/pedidos_da_99.py
  apps/webhooks/handlers/ninety_nine_food_handler.py
  apps/entregas/services/marca.py
)
for A in "${ARQS[@]}"; do
  for c in pastita_web pastita_celery pastita_celery_beat; do
    docker cp "$A" "$c:/app/$A"
  done
  echo "copiado: $A"
done
docker exec pastita_web kill -HUP 1
docker restart pastita_celery pastita_celery_beat >/dev/null
for i in $(seq 1 30); do
  curl -sf -o /dev/null --max-time 8 http://127.0.0.1:8001/api/v1/public/ce-saladas/availability/ && break
  sleep 4
done
curl -s -o /dev/null -w "availability: %{http_code}\n" --max-time 8 http://127.0.0.1:8001/api/v1/public/ce-saladas/availability/
docker exec pastita_web python -c "import django,os;os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings.production');django.setup();from apps.stores.services import pedidos_da_99 as p;print('rede no ar:', hasattr(p,'codigos_da_loja'))"
docker ps --format '{{.Names}} {{.Status}}' | grep -E 'pastita_(web|celery)'
docker commit --no-pause pastita_web pastita_backend:latest >/dev/null && echo "imagem atualizada"
