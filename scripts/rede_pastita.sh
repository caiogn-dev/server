#!/usr/bin/env bash
# rede_pastita.sh — blinda o pastita_network contra a "corrida de IP" do boot.
#
#   bash server2/scripts/rede_pastita.sh            # só confere (não mexe em nada)
#   bash server2/scripts/rede_pastita.sh --aplicar  # recria a rede com o pool separado
#
# O problema (5 quedas: 04/ago, 09/set, 21/nov, 23/nov, 15/dez): o pastita_db tem IP
# fixo 172.20.0.2 (o pgbouncer não resolve DNS do Docker e aponta p/ o IP via
# extra_hosts). Depois de um reboot/queda de energia, quem sobe antes dele pega o .2
# no sorteio, o banco morre com "Address already in use" e a API dá 502.
#
# A cura: a rede continua 172.20.0.0/16, mas o sorteio passa a sair só de
# 172.20.10.0/24. O .2 fica fora do sorteio e ninguém mais rouba, em qualquer ordem
# de boot. A rede é "external" no compose, então isto mora na rede, não no yaml.
#
# Sem reiniciar container: cada um é desligado e religado na rede nova com os
# mesmos apelidos (piscada de segundos). Só o nginx é reiniciado, p/ re-resolver.
set -euo pipefail

REDE=${REDE:-pastita_network}
SUBNET=${SUBNET:-172.20.0.0/16}
GATEWAY=${GATEWAY:-172.20.0.1}
FAIXA=${FAIXA:-172.20.10.0/24}
BANCO=${BANCO:-pastita_db}
IP_BANCO=${IP_BANCO:-172.20.0.2}
NGINX=${NGINX:-pastita_nginx}   # reinicia no fim p/ re-resolver os upstreams
# O worker do celery NÃO se recupera da troca: em 15/12 20:18 perdeu o Redis no
# meio da troca e ficou 15 h mudo (fila 6 mil, bot sem resposta, iFood parado).
CELERY=${CELERY:-pastita_celery}

faixa_atual() { docker network inspect "$REDE" -f '{{range .IPAM.Config}}{{.IPRange}}{{end}}'; }

mostrar() {
  docker network inspect "$REDE" -f '{{range .Containers}}   {{.Name}} {{.IPv4Address}}{{println}}{{end}}' | sort -k2 -V
}

if [ "$(faixa_atual)" = "$FAIXA" ]; then
  echo "✅ $REDE blindada: sorteio só em $FAIXA, $BANCO fixo em $IP_BANCO"
  mostrar
  exit 0
fi

echo "⚠️  $REDE SEM blindagem (sorteio na /16 inteira): o próximo reboot pode roubar o $IP_BANCO do banco."
mostrar
if [ "${1:-}" != "--aplicar" ]; then
  echo "   Para blindar: bash server2/scripts/rede_pastita.sh --aplicar"
  exit 1
fi

# 1. Foto de quem está na rede (rodando E parado), com apelidos e IP fixo.
#    Separador "|" de propósito: com tab, o read junta tabs seguidos e o IP vazio some.
FOTO_DIR="$HOME/.local/state/rede_pastita"; mkdir -p "$FOTO_DIR"
FOTO="$FOTO_DIR/foto-$(date +%Y%m%d-%H%M%S).txt"
for c in $(docker ps -a --filter network="$REDE" --format '{{.Names}}'); do
  docker inspect "$c" -f "{{with index .NetworkSettings.Networks \"$REDE\"}}{{\$.Name}}|{{with .IPAMConfig}}{{.IPv4Address}}{{end}}|{{range .Aliases}}{{.}},{{end}}{{end}}" \
    | sed 's#^/##'
done | awk -F'|' -v OFS='|' '$2 !~ /^[0-9]+(\.[0-9]+){3}$/ {$2=""} 1' > "$FOTO"
# (o awk: IPAMConfig vazio sai "invalid IP" no Docker 29 — sem IP fixo, fica vazio)
echo "📸 foto salva em $FOTO"
column -t -s '|' "$FOTO" | sed 's/^/   /'

grep -q "^$BANCO|$IP_BANCO|" "$FOTO" || { echo "❌ $BANCO não está com IP fixo $IP_BANCO na rede — parei sem mexer."; exit 1; }

ligar() {  # ligar <nome> <ip_fixo|vazio> <apelidos,>
  local args=()
  [ -n "$2" ] && args+=(--ip "$2")
  IFS=',' read -ra apelidos <<< "$3"
  for a in "${apelidos[@]}"; do [ -n "$a" ] && args+=(--alias "$a"); done
  docker network connect "${args[@]}" "$REDE" "$1"
}

religar_todos() {  # banco primeiro, depois o resto
  grep "^$BANCO|" "$FOTO" | while IFS='|' read -r n ip al; do ligar "$n" "$ip" "$al"; done
  grep -v "^$BANCO|" "$FOTO" | while IFS='|' read -r n ip al; do ligar "$n" "$ip" "$al"; done
}

socorro() {  # se algo falhar no meio: rede do jeito antigo + todos religados
  trap - ERR
  echo "❌ falhou no meio — garantindo a rede e religando todos (foto: $FOTO)"
  docker network inspect "$REDE" >/dev/null 2>&1 || \
    docker network create --driver bridge --subnet "$SUBNET" --gateway "$GATEWAY" "$REDE" >/dev/null
  while IFS='|' read -r n _ _; do
    docker network disconnect "$REDE" "$n" >/dev/null 2>&1 || true
  done < "$FOTO"
  religar_todos
  docker restart "$NGINX" "$CELERY" >/dev/null
  mostrar
  exit 1
}

# 2. Troca: desliga todos, recria a rede com o pool separado, religa (banco 1º).
trap socorro ERR
while IFS='|' read -r n _ _; do docker network disconnect "$REDE" "$n"; done < "$FOTO"
docker network rm "$REDE" >/dev/null
docker network create --driver bridge --subnet "$SUBNET" --gateway "$GATEWAY" --ip-range "$FAIXA" "$REDE" >/dev/null
religar_todos
trap - ERR
docker restart "$NGINX" "$CELERY" >/dev/null

echo "✅ $REDE recriada com sorteio em $FAIXA:"
mostrar
