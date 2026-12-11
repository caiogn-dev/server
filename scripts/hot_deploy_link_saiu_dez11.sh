#!/usr/bin/env bash
# 11/12: aviso "saiu para entrega" leva o link da página do pedido (onde o
# cliente vê "Saiu com Felipe" e o mapa). Commit b14a1c6c. Sem 502.
# Os 3 arquivos estavam IGUAIS ao b14a1c6c~1 nos 3 containers (conferido):
# o cp leva só o link.
set -euo pipefail
cd "$(dirname "$0")/.."
for A in apps/automation/textos_de_aviso.py apps/stores/models/order.py \
         apps/whatsapp/tasks/automation_tasks.py; do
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
