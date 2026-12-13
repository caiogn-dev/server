#!/usr/bin/env bash
# 12/12: a sacola da casa (LIGADA em agriao, ivoneth, pastita) quebrava no CARTÃO.
# O sacola_da_casa.py do 1b2c9a9d (05/12) subiu, o apps/stores/tasks.py do mesmo
# commit não: o import de CONFERENCIA_DA_CASA_EM dá ImportError, fora do try, e o
# pagamento no cartão vira 500. Achado pelo scripts/no_ar.sh na raiz do WORK.
# Leva SÓ o tasks.py, copiado do HEAD (não do working tree, que tem trabalho
# alheio sem commit). Entre o que está no container (7f687051) e o HEAD, a única
# mudança nesse arquivo é o 1b2c9a9d. Import conferido num container descartável.
set -euo pipefail
cd "$(dirname "$0")/.."
A=apps/stores/tasks.py
TMP=$(mktemp); trap 'rm -f "$TMP"' EXIT
git show HEAD:$A > "$TMP"
for c in pastita_web pastita_celery pastita_celery_beat; do
  docker cp "$TMP" "$c:/app/$A"
done
echo "copiado: $A ($(git log -1 --format=%h -- $A))"
docker exec pastita_web kill -HUP 1
docker restart pastita_celery pastita_celery_beat >/dev/null
sleep 10
docker ps --format '{{.Names}} {{.Status}}' | grep -E 'pastita_(web|celery)'
docker exec pastita_web /opt/venv/bin/python manage.py shell -c \
  "from apps.stores.tasks import CONFERENCIA_DA_CASA_EM; print('import ok', CONFERENCIA_DA_CASA_EM)"
docker exec pastita_celery /opt/venv/bin/celery -A config.celery inspect registered 2>/dev/null \
  | grep -q conferir_cobranca_da_casa && echo "celery conhece conferir_cobranca_da_casa" \
  || echo "⚠ celery ainda não listou a tarefa — rode de novo em 30 s: docker exec pastita_celery /opt/venv/bin/celery -A config.celery inspect registered | grep casa"
docker commit --no-pause pastita_web pastita_backend:latest >/dev/null && echo "imagem atualizada"
