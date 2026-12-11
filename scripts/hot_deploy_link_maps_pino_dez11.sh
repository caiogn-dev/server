#!/usr/bin/env bash
# 11/12: link do Google Maps lia o CENTRO DA TELA (@lat,lng) antes do PINO
# (!3d!4d). No link do Colégio Adventista (pedido da Milla) o centro ficava
# 4 km a oeste: frete e entrega iam para o lugar errado.
#
# Produção NÃO tem a roleta (fase 1 aguarda hot_deploy_roleta_dez11.sh), e o
# storefront_views.py do HEAD já traz a roleta. Por isso este script NÃO copia
# o arquivo do repo: troca só a ordem dos padrões no arquivo que está no ar.
# Só a view da cotação usa a função: recarrega o web, sem reiniciar o celery.
set -euo pipefail
cd "$(dirname "$0")/.."
A=apps/stores/api/views/storefront_views.py
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT

docker cp "pastita_web:/app/$A" "$T/no_ar.py"
python3 - "$T/no_ar.py" "$T/novo.py" <<'EOF'
import ast, sys
s = open(sys.argv[1]).read()
velho = """    patterns = [
        r'[?&](?:query|q|destination)=(-?\\d{1,3}\\.\\d+)(?:%2C|,)\\s*(-?\\d{1,3}\\.\\d+)',
        r'@(-?\\d{1,3}\\.\\d+),(-?\\d{1,3}\\.\\d+)',
        r'!3d(-?\\d{1,3}\\.\\d+)!4d(-?\\d{1,3}\\.\\d+)',
    ]"""
novo = """    # Do mais confiável para o menos: `!3d!4d` é o PINO (o lugar); `@lat,lng`
    # é o centro da tela de quem gerou o link. No link do Colégio Adventista
    # (pedido da Milla, 11/12) o centro ficava 4 km a oeste do colégio.
    patterns = [
        r'!3d(-?\\d{1,3}\\.\\d+)!4d(-?\\d{1,3}\\.\\d+)',
        r'[?&](?:query|q|destination)=(-?\\d{1,3}\\.\\d+)(?:%2C|,)\\s*(-?\\d{1,3}\\.\\d+)',
        r'@(-?\\d{1,3}\\.\\d+),(-?\\d{1,3}\\.\\d+)',
    ]"""
if novo in s:
    sys.exit('já está no ar — nada a fazer')
if s.count(velho) != 1:
    sys.exit('o arquivo no ar não é o esperado — PARE e confira')
s = s.replace(velho, novo)
ast.parse(s)
open(sys.argv[2], 'w').write(s)
print('patch aplicado (só a ordem dos padrões)')
EOF

for c in pastita_web pastita_celery pastita_celery_beat; do
  docker cp "$T/novo.py" "$c:/app/$A"; echo "copiado para $c"
done
docker exec pastita_web kill -HUP 1
sleep 8
docker exec pastita_web python -c "
import django, os; os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings.production'); django.setup()
from apps.stores.api.views.storefront_views import _coords_from_maps_url
c = _coords_from_maps_url('https://maps.app.goo.gl/LaJr4qZTMQ1XVXtB6')
print('link da Milla ->', c, 'OK' if c == (-10.1949773, -48.3113451) else 'ERRADO')
"
docker ps --format '{{.Names}} {{.Status}}' | grep -E 'pastita_(web|celery)'
docker commit --no-pause pastita_web pastita_backend:latest >/dev/null && echo "imagem atualizada"
