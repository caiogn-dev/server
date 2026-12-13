#!/usr/bin/env bash
# Sobe para os 3 containers TUDO o que está commitado e ainda não está no ar.
# Substitui os hot_deploy_<feature>.sh (um por feature, copiando do working tree).
#
#   bash scripts/deploy_server2.sh           # só mostra o plano (não mexe em nada)
#   bash scripts/deploy_server2.sh --testar  # plano + carrega o Django num container descartável
#   bash scripts/deploy_server2.sh --subir   # testa num container descartável e sobe
#
# Regras que este script garante:
# - copia de `git show HEAD:arquivo`, nunca do working tree (o working tree costuma ter
#   trabalho de outra sessão sem commit);
# - descobre o que falta comparando o código DENTRO do container com o git, então nunca
#   sobe pela metade (12/12: o 1b2c9a9d subiu só um dos dois arquivos e quebrou o cartão
#   da sacola da casa);
# - commit listado em scripts/deploy_segurar.txt não sobe (nem o arquivo que ele tocou);
# - antes de copiar, carrega o Django com os arquivos novos num container descartável;
# - os 3 containers recebem a mesma coisa; migration roda; imagem é commitada no fim.
set -euo pipefail
cd "$(dirname "$0")/.."
MODO=${1:-plano}
CONTAINERS=(pastita_web pastita_celery pastita_celery_beat)
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
SEGURAR=$(grep -oE '^[0-9a-f]{7,40}' scripts/deploy_segurar.txt 2>/dev/null || true)

# ------------------------------------------------------------ o que falta subir
git archive HEAD apps config | tar -x -C "$T"
(cd "$T" && find apps config -name '*.py' -not -path '*/tests/*' | sort | xargs md5sum) > "$T/.head"
docker exec pastita_web sh -c 'cd /app && find apps config -name "*.py" -not -path "*/tests/*" | sort | xargs md5sum' > "$T/.web"
awk 'NR==FNR{h[$2]=$1;next}{w[$2]=$1}
     END{for(f in h){ if(!(f in w)) print f, "-"; else if(h[f]!=w[f]) print f, w[f] }}' "$T/.head" "$T/.web" | sort > "$T/.difs"

: > "$T/.sobe"; : > "$T/.segura"; : > "$T/.commits"
while read -r f m; do
  if [ "$m" = - ]; then pend=$(git log --format=%h -- "$f")
  else
    docker exec pastita_web cat "/app/$f" > "$T/.cont"
    melhor=""; menor=999999
    for c in $(git log --format=%h -30 -- "$f"); do
      n=$(git show "$c:$f" 2>/dev/null | diff - "$T/.cont" | grep -c '^[<>]' || true)
      [ "$n" -lt "$menor" ] && { menor=$n; melhor=$c; }
      [ "$n" -eq 0 ] && break
    done
    pend=$(git log --format=%h "${melhor:-HEAD}..HEAD" -- "$f")
  fi
  preso=""
  for c in $pend; do for s in $SEGURAR; do [[ "$s" == "$c"* || "$c" == "$s"* ]] && preso=$c; done; done
  if [ -n "$preso" ]; then echo "$f (segurado: $preso)" >> "$T/.segura"
  else echo "$f" >> "$T/.sobe"; printf '%s\n' $pend >> "$T/.commits"; fi
done < "$T/.difs"

echo "== server2: HEAD $(git log -1 --format='%h %s' | cut -c1-90)"
if [ ! -s "$T/.sobe" ]; then
  echo "✅ nada para subir: os containers já têm tudo o que está commitado."
  [ -s "$T/.segura" ] && { echo "segurados (scripts/deploy_segurar.txt):"; sed 's/^/   /' "$T/.segura"; }
  exit 0
fi
echo "commits que entram no ar:"
git log --no-walk=sorted --format='   %h %ad %s' --date=format:'%d/%m' $(sort -u "$T/.commits") | cut -c1-110
echo "arquivos ($(wc -l < "$T/.sobe")):"; sed 's/^/   /' "$T/.sobe"
MIGS=$(grep '/migrations/' "$T/.sobe" || true)
[ -n "$MIGS" ] && { echo "migrations:"; echo "$MIGS" | sed 's/^/   /'; }
[ -s "$T/.segura" ] && { echo "ficam de fora (scripts/deploy_segurar.txt):"; sed 's/^/   /' "$T/.segura"; }
if [ "$MODO" != --subir ] && [ "$MODO" != --testar ]; then echo; echo "Só o plano. Para subir: bash scripts/deploy_server2.sh --subir"; exit 0; fi

# ------------------------------------------------------------ teste num container descartável
mkdir -p "$T/novo"; VOL=()
while read -r f; do
  mkdir -p "$T/novo/$(dirname "$f")"; git show "HEAD:$f" > "$T/novo/$f"; chmod 644 "$T/novo/$f"
  VOL+=(-v "$T/novo/$f:/app/$f:ro")
done < "$T/.sobe"
MODS=$(grep -v '/migrations/' "$T/.sobe" | sed 's#\.py$##; s#/__init__$##; s#/#.#g' | tr '\n' ' ')
echo; echo "-- teste: Django carrega com os arquivos novos?"
if docker run --rm --network none "${VOL[@]}" --env-file .env -e DJANGO_SETTINGS_MODULE=config.settings.production \
     --entrypoint /opt/venv/bin/python pastita_backend:latest -c "
import django, importlib; django.setup()
from django.core.management import call_command
call_command('check')
mods = '$MODS'.split()
for m in mods: importlib.import_module(m)
print('ok: check + import de', len(mods), 'módulos')" > "$T/.teste" 2>&1; then
  grep '^ok:' "$T/.teste" || true
else
  grep -v -E 'Warning|langchain' "$T/.teste" | tail -15
  echo "❌ não carregou — NADA foi copiado."; exit 1
fi

[ "$MODO" = --testar ] && { echo "Só teste, nada copiado. Para subir: bash scripts/deploy_server2.sh --subir"; exit 0; }

# ------------------------------------------------------------ sobe
echo "-- copiando para ${CONTAINERS[*]}"
while read -r f; do
  for c in "${CONTAINERS[@]}"; do
    docker exec "$c" mkdir -p "/app/$(dirname "$f")"
    docker cp "$T/novo/$f" "$c:/app/$f"
  done
done < "$T/.sobe"
if [ -n "$MIGS" ]; then
  echo "-- migrations"
  if docker exec pastita_web python manage.py migrate --noinput > "$T/.mig" 2>&1; then
    grep -E 'Applying|No migrations' "$T/.mig" || true
  else
    tail -20 "$T/.mig"
    echo "❌ migration falhou. Os arquivos já estão nos containers, mas web/celery ainda rodam o código"
    echo "   velho em memória (não houve HUP). Mande essa saída ao Claude antes de qualquer outra coisa."
    exit 1
  fi
fi
docker exec pastita_web kill -HUP 1
docker restart pastita_celery pastita_celery_beat >/dev/null
for i in $(seq 1 30); do
  curl -sf -o /dev/null --max-time 8 http://127.0.0.1:8001/api/v1/public/ce-saladas/availability/ && break
  sleep 4
done
curl -s -o /dev/null -w "-- API: %{http_code}\n" --max-time 8 http://127.0.0.1:8001/api/v1/public/ce-saladas/availability/
docker ps --format '   {{.Names}} {{.Status}}' | grep -E 'pastita_(web|celery)'

# ------------------------------------------------------------ confere e grava a imagem
erro=0
for c in "${CONTAINERS[@]}"; do
  while read -r f; do
    [ "$(docker exec "$c" md5sum "/app/$f" | cut -d' ' -f1)" = "$(md5sum < "$T/novo/$f" | cut -d' ' -f1)" ] \
      || { echo "❌ $c: $f diferente"; erro=1; }
  done < "$T/.sobe"
done
[ "$erro" = 0 ] && echo "-- conferido: os 3 containers têm o HEAD nesses arquivos"
docker commit --no-pause pastita_web pastita_backend:latest >/dev/null && echo "-- imagem atualizada"
echo "✅ no ar. Para ver o estado: bash ~/WORK/scripts/no_ar.sh"
