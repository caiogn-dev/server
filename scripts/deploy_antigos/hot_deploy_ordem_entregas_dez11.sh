#!/usr/bin/env bash
# 11/12: ordem das entregas muda na hora — pelo app do entregador
# (POST /entregador/rotas/<id>/ordem/) e pelo painel
# (POST /stores/<slug>/entregas/rotas/<id>/ordem/). Sem migration, sem 502.
#
# Confere ANTES de copiar: cada arquivo no ar tem que ser igual ao do commit
# anterior a este (HEAD~1). Assim o cp leva só esta mudança e nada da roleta.
set -euo pipefail
cd "$(dirname "$0")/.."
ARQS=(
  apps/entregas/services/fluxo.py
  apps/entregas/api/entregador.py
  apps/entregas/api/loja.py
  apps/entregas/urls_entregador.py
  apps/entregas/urls_loja.py
)
BASE=${BASE:-HEAD~1}
for c in pastita_web pastita_celery pastita_celery_beat; do
  for a in "${ARQS[@]}"; do
    if ! docker exec "$c" cat "/app/$a" | diff -q - <(git show "$BASE:$a") >/dev/null; then
      echo "PARE: $a em $c não é o de $BASE — confira antes de copiar"; exit 1
    fi
  done
done
echo "no ar = $BASE nos 3 containers"
for c in pastita_web pastita_celery pastita_celery_beat; do
  for a in "${ARQS[@]}"; do docker cp "$a" "$c:/app/$a"; done
  echo "copiado para $c"
done
docker exec pastita_web kill -HUP 1
sleep 8
docker exec pastita_web python -c "
import django, os; os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings.production'); django.setup()
from django.test import Client
from apps.entregas.services.fluxo import reordenar_paradas
c = Client(HTTP_HOST='backend.pastita.com.br')
nulo = '00000000-0000-0000-0000-000000000000'
print('app  sem token:', c.post(f'/api/v1/entregador/rotas/{nulo}/ordem/', secure=True).status_code, '(esperado 401)')
print('loja sem token:', c.post(f'/api/v1/stores/ce-saladas/entregas/rotas/{nulo}/ordem/', secure=True).status_code, '(esperado 401)')
"
docker ps --format '{{.Names}} {{.Status}}' | grep -E 'pastita_(web|celery)'
docker commit --no-pause pastita_web pastita_backend:latest >/dev/null && echo "imagem atualizada"
