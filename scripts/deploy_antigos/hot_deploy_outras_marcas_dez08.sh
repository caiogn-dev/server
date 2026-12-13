#!/usr/bin/env bash
# 08/12: outras_marcas traz a cor da marca + descrição como frase ("Conheça
# nossas marcas" virou categoria no cardápio, web d06ea6e) — sem 502.
# outras_marcas.py estava IGUAL ao HEAD~1 nos 3 containers (conferido): o cp leva só isto.
set -euo pipefail
cd "$(dirname "$0")/.."
A=apps/stores/services/outras_marcas.py
for c in pastita_web pastita_celery pastita_celery_beat; do
  docker cp "$A" "$c:/app/$A"; echo "copiado para $c"
done
docker exec pastita_web kill -HUP 1
docker restart pastita_celery pastita_celery_beat >/dev/null
sleep 8
docker exec pastita_web python -c "
import django, os; os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings.production'); django.setup()
from apps.stores.models import Store
from apps.stores.services.outras_marcas import outras_marcas
for m in outras_marcas(Store.objects.get(slug='ce-saladas')): print(m['slug'], m['cor'], repr(m['chamada'][:50]))
"
docker ps --format '{{.Names}} {{.Status}}' | grep -E 'pastita_(web|celery)'
docker commit --no-pause pastita_web pastita_backend:latest >/dev/null && echo "imagem atualizada"
