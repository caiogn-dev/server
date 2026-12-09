#!/usr/bin/env bash
# 09/12: módulo de entregas (apps/entregas — rotas da casa, recomendação pelas
# ruas, app do entregador, entrega na página do pedido, comanda com a submarca
# do iFood) — sem 502.
# Os 8 arquivos modificados estavam IGUAIS ao commit de antes do módulo
# (de282928) nos 3 containers (conferido): o cp não desfaz hot-deploy alheio.
# Ordem: cp → migrate (aditiva: 5 colunas no Entregador + 2 tabelas novas) → HUP.
set -euo pipefail
cd "$(dirname "$0")/.."
ANTES=de282928
MODIFICADOS=(
  config/settings/base.py config/urls.py apps/stores/urls.py apps/stores/models/entregador.py
  apps/stores/services/geo/google_provider.py apps/stores/services/mensagem_do_entregador.py
  apps/stores/services/print_service.py apps/stores/api/webhooks.py
)
CONTAINERS=(pastita_web pastita_celery pastita_celery_beat)

for c in "${CONTAINERS[@]}"; do
  for a in "${MODIFICADOS[@]}"; do
    vivo=$(docker exec "$c" cat "/app/$a")
    if [[ "$vivo" != "$(git show "$ANTES:$a")" && "$vivo" != "$(cat "$a")" ]]; then
      echo "PARE: $c:/app/$a mudou desde $ANTES (hot-deploy de outra sessão?)"; exit 1
    fi
  done
done

for c in "${CONTAINERS[@]}"; do
  docker exec "$c" rm -rf /app/apps/entregas
  docker cp apps/entregas "$c:/app/apps/"
  for a in "${MODIFICADOS[@]}" apps/stores/migrations/0114_entregador_app.py; do
    docker cp "$a" "$c:/app/$a"
  done
  echo "copiado para $c"
done

docker exec pastita_web python manage.py migrate stores 0114_entregador_app --noinput
docker exec pastita_web python manage.py migrate entregas --noinput

docker exec pastita_web kill -HUP 1
docker restart pastita_celery pastita_celery_beat >/dev/null
sleep 8

docker ps --format '{{.Names}} {{.Status}}' | grep -E 'pastita_(web|celery)'
echo "GET /api/v1/entregador/rotas/ sem token (esperado 401): $(curl -s -o /dev/null -w '%{http_code}' \
  https://backend.pastita.com.br/api/v1/entregador/rotas/)"
echo "502 no nginx nos últimos 2 min: $(docker logs --since 2m pastita_nginx 2>&1 | grep -c '" 502 ' || true)"
docker commit --no-pause pastita_web pastita_backend:latest >/dev/null && echo "imagem atualizada"
