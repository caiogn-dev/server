#!/usr/bin/env bash
# 08/12: entrega programada (server2 0fbeca94 + fix de nomes) — hot-deploy sem 502.
# Os 4 arquivos alterados estavam IGUAIS ao HEAD~1 nos 3 containers (conferido
# antes de escrever este script): o cp leva só esta mudança.
# Loja sem metadata['entrega_programada'] não muda nada; a Cê só passa a ter
# depois de rodar scripts/ligar_entrega_programada_ce_dez08.py.
set -euo pipefail
cd "$(dirname "$0")/.."

ARQS=(
  apps/stores/services/entrega_programada.py
  apps/stores/services/checkout_service.py
  apps/stores/services/geo/service.py
  apps/stores/api/views/storefront_views.py
  apps/agents/services/contexto_comercial.py
)

for c in pastita_web pastita_celery pastita_celery_beat; do
  for a in "${ARQS[@]}"; do
    docker cp "$a" "$c:/app/$a"
  done
  echo "copiado para $c"
done

# Web: troca os workers sem derrubar a API. Celery/beat: restart (não dá 502).
docker exec pastita_web kill -HUP 1
docker restart pastita_celery pastita_celery_beat >/dev/null
sleep 10

docker exec pastita_web python -c "
import urllib.request, json
r = urllib.request.urlopen(urllib.request.Request(
    'http://127.0.0.1:8000/api/v1/stores/ce-saladas/app-config/',
    headers={'Host': 'backend.pastita.com.br'}), timeout=15)
d = json.load(r)['delivery']
print('app-config', r.status, '| entrega_programada =', d.get('entrega_programada'))
"
docker exec pastita_web grep -c "regiao_programada" /app/apps/stores/services/checkout_service.py
docker ps --format '{{.Names}} {{.Status}}' | grep -E 'pastita_(web|celery)'

# Imagem baked: sem isto, o próximo recreate volta o código antigo.
docker commit --no-pause pastita_web pastita_backend:latest >/dev/null && echo "imagem pastita_backend:latest atualizada"
