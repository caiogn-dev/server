#!/usr/bin/env bash
# 11/12: roleta de descontos — fase 1 (backend). Commits 2d6635ef..(revisão final).
# Cupom de frete grátis + cupom preso ao telefone, configuração por loja,
# giro/vista públicos, painel (config + resultados) e resposta do bot.
# Os 11 arquivos já existentes estavam IGUAIS ao f7cb261f nos 3 containers
# (conferido por md5): o cp leva só a roleta. Nenhum cupom em produção tinha
# metadata.telefone (conferido): a trava nova não muda cupom existente. Migrations 0115 (choices do
# cupom) e 0116 (2 tabelas novas) — só adicionam, sem lock longo.
# A roleta nasce DESLIGADA em todas as lojas.
set -euo pipefail
cd "$(dirname "$0")/.."
ARQS=(
  apps/stores/models/coupon.py
  apps/stores/models/roleta.py
  apps/stores/models/__init__.py
  apps/stores/migrations/0115_cupom_frete_gratis.py
  apps/stores/migrations/0116_roleta.py
  apps/stores/services/checkout_service.py
  apps/stores/services/roleta_config.py
  apps/stores/services/roleta_giro.py
  apps/stores/services/roleta_resultados.py
  apps/stores/api/views/roleta_views.py
  apps/stores/api/views/storefront_views.py
  apps/stores/urls.py
  apps/whatsapp/intents/detector.py
  apps/whatsapp/intents/handlers/__init__.py
  apps/whatsapp/intents/handlers/roleta.py
  apps/stores/api/views/coupon_views.py
  apps/stores/api/serializers.py
  apps/stores/api/views/order_views.py
  config/settings/base.py
)
for A in "${ARQS[@]}"; do
  for c in pastita_web pastita_celery pastita_celery_beat; do
    docker cp "$A" "$c:/app/$A"
  done
  echo "copiado: $A"
done
docker exec pastita_web python manage.py migrate stores --noinput 2>&1 | grep -E "Applying|No migrations" || true
docker exec pastita_web kill -HUP 1
docker restart pastita_celery pastita_celery_beat >/dev/null
for i in $(seq 1 30); do
  curl -sf -o /dev/null --max-time 8 http://127.0.0.1:8001/api/v1/public/ce-saladas/availability/ && break
  sleep 4
done
curl -s -o /dev/null -w "availability: %{http_code}\n" --max-time 8 http://127.0.0.1:8001/api/v1/public/ce-saladas/availability/
docker ps --format '{{.Names}} {{.Status}}' | grep -E 'pastita_(web|celery)'
docker commit --no-pause pastita_web pastita_backend:latest >/dev/null && echo "imagem atualizada"
