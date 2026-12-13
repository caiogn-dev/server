#!/usr/bin/env bash
# 11/11 tarde: eco de robô, PIX de pedido aberto, lembrete de carrinho, trava 'ươ', limite de ferramentas.
# Reinicia SÓ o celery (bot e lembretes rodam lá) — web não cai.
set -euo pipefail
cd "$(dirname "$0")/.."
FILES="apps/agents/services/resposta_do_modelo.py apps/agents/graph/nodes.py apps/automation/services/sem_repeticao.py apps/automation/services/unified_service.py apps/whatsapp/intents/handlers/payment.py apps/whatsapp/tasks/automation_tasks.py"
for c in pastita_web pastita_celery pastita_celery_beat; do
  for f in $FILES; do docker cp "$f" "$c:/app/$f"; done
  echo "copiado para $c"
done
docker restart pastita_celery >/dev/null
sleep 20
for f in $FILES; do
  echo "$f local=$(md5sum "$f" | cut -c1-8)"
  for c in pastita_web pastita_celery pastita_celery_beat; do
    echo "  $c $(docker exec "$c" md5sum "/app/$f" | cut -c1-8)"
  done
done
docker exec pastita_celery python -c "import django,os;os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings.production');django.setup();import apps.automation.services.unified_service, apps.whatsapp.tasks.automation_tasks, apps.agents.graph.nodes;print('imports OK')"
docker ps --format '{{.Names}} {{.Status}}' | grep -E "pastita_(web|celery)"
