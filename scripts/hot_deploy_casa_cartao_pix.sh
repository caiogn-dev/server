#!/usr/bin/env bash
# 04/12: sacola da casa — cartão (na loja que recebe), PIX dentro da transação,
# tela do PIX pelo token, frete pela loja do checkout. 3 containers, HUP sem 502.
set -euo pipefail
cd "$(dirname "$0")/.."
F="apps/stores/services/sacola_da_casa.py apps/stores/api/views/casa_views.py apps/stores/urls.py"
for c in pastita_web pastita_celery pastita_celery_beat; do
  for f in $F; do docker cp "$f" "$c:/app/$f"; done
done
docker exec pastita_web kill -HUP 1
docker restart pastita_celery pastita_celery_beat >/dev/null
for i in $(seq 1 30); do
  c=$(curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:8001/api/v1/public/ce-saladas/availability/ || true)
  [ "$c" = 200 ] && break; sleep 3
done
echo "web=$c"
curl -s http://127.0.0.1:8001/api/v1/stores/pastita/casa/; echo
curl -s -o /dev/null -w "pagamento sem token=%{http_code}\n" http://127.0.0.1:8001/api/v1/stores/pastita/casa/pagamento/x/
docker commit --no-pause pastita_web pastita_backend:latest >/dev/null && echo "imagem atualizada"
git push -q origin HEAD && echo "server2 pushado"
