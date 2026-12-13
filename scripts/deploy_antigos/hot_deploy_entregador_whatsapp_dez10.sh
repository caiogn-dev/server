#!/usr/bin/env bash
# 10/12: app do entregador — entrar pelo WhatsApp (só número cadastrado) +
# código da loja vale os 30 min mesmo depois de usado. Substitui
# hot_deploy_codigo_reusavel_dez10.sh (este já leva o acesso.py).
# entregador.py e urls_entregador.py estavam IGUAIS ao HEAD 24303ba1 nos 3 containers (conferido).
set -euo pipefail
cd "$(dirname "$0")/.."
# + clientes (8ec7b9d2): lixeirinha do endereço na ficha e pedido sem rua não cria "Palmas, TO".
# order_views.py e customer_identity.py estavam IGUAIS a f11c19c3 nos 3 containers (conferido).
ARQS=(apps/entregas/services/acesso.py apps/entregas/services/pelo_whatsapp.py
      apps/entregas/api/entregador.py apps/entregas/urls_entregador.py
      apps/stores/api/views/order_views.py apps/core/services/customer_identity.py)
for c in pastita_web pastita_celery pastita_celery_beat; do
  for a in "${ARQS[@]}"; do docker cp "$a" "$c:/app/$a"; done
  echo "copiado para $c"
done
docker exec pastita_web kill -HUP 1
docker restart pastita_celery pastita_celery_beat >/dev/null
sleep 8
# Número fora do cadastro: tem de recusar SEM mandar WhatsApp (404).
echo "número não cadastrado (espera 404): $(docker exec pastita_web curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' -d '{"telefone":"63 90000-0001"}' http://localhost:8000/api/v1/entregador/whatsapp/enviar/ 2>/dev/null || echo '?')"
echo "entrar sem código (espera 400/404): $(docker exec pastita_web curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' -d '{"telefone":"63 90000-0001","codigo":"000000"}' http://localhost:8000/api/v1/entregador/whatsapp/entrar/ 2>/dev/null || echo '?')"
echo "excluir endereço sem login (espera 401): $(docker exec pastita_web curl -s -o /dev/null -w '%{http_code}' -X DELETE http://localhost:8000/api/v1/stores/customers/00000000-0000-0000-0000-000000000000/enderecos/00000000-0000-0000-0000-000000000000/ 2>/dev/null || echo '?')"
docker ps --format '{{.Names}} {{.Status}}' | grep -E 'pastita_(web|celery)'
echo "502 no nginx nos últimos 2 min: $(docker logs --since 2m pastita_nginx 2>&1 | grep -c '" 502 ' || true)"
docker commit --no-pause pastita_web pastita_backend:latest >/dev/null && echo "imagem atualizada"
