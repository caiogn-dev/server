#!/usr/bin/env bash
# 08/12 noite: bairro da lista da programada além do raio do dia (16 km na Cê)
# entra SÓ programado ("libera esses bairros apenas como programadas").
# Os dois arquivos estavam IGUAIS ao HEAD~1 nos 3 containers (conferido).
# Inerte até a loja ter `alcance_km` em metadata['entrega_programada'].
set -euo pipefail
cd "$(dirname "$0")/.."
for A in apps/stores/services/entrega_programada.py apps/stores/services/checkout_service.py; do
  for c in pastita_web pastita_celery pastita_celery_beat; do
    docker cp "$A" "$c:/app/$A"; echo "copiado $A para $c"
  done
done
docker exec pastita_web kill -HUP 1
docker restart pastita_celery pastita_celery_beat >/dev/null
sleep 8
docker ps --format '{{.Names}} {{.Status}}' | grep -E 'pastita_(web|celery)'
docker commit --no-pause pastita_web pastita_backend:latest >/dev/null && echo "imagem atualizada"
