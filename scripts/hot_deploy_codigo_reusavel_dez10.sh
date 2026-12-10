#!/usr/bin/env bash
# 10/12: código do app do entregador vale os 30 min inteiros, mesmo depois de usado.
# acesso.py estava IGUAL ao HEAD 63e710ed nos 3 containers (conferido).
set -euo pipefail
cd "$(dirname "$0")/.."
ARQS=(apps/entregas/services/acesso.py)
for c in pastita_web pastita_celery pastita_celery_beat; do
  for a in "${ARQS[@]}"; do docker cp "$a" "$c:/app/$a"; done
  echo "copiado para $c"
done
docker exec pastita_web kill -HUP 1
docker restart pastita_celery pastita_celery_beat >/dev/null
sleep 8
docker exec pastita_web grep -c "vale os 30 minutos inteiros" /app/apps/entregas/services/acesso.py | sed 's/^/acesso.py novo no web: /'
docker ps --format '{{.Names}} {{.Status}}' | grep -E 'pastita_(web|celery)'
echo "502 no nginx nos últimos 2 min: $(docker logs --since 2m pastita_nginx 2>&1 | grep -c '" 502 ' || true)"
docker commit --no-pause pastita_web pastita_backend:latest >/dev/null && echo "imagem atualizada"
