#!/bin/bash
# Copia as fotos (/app/media) para o Google Drive e guarda as 4 cópias mais novas.
# Só LÊ o volume. Agendado aos domingos 04:00 (crontab -l).
#
# Uso: ./scripts/backup_fotos.sh
# Restaurar: rclone copy gdrive:backups/fotos/<arquivo>.tar . && tar xf <arquivo>.tar
set -uo pipefail

REMOTO="${PASTITA_FOTOS_REMOTE:-gdrive:backups/fotos}"
GUARDAR=4
PASTA=/home/graco/backups/fotos
NOME="pastita_fotos_$(date +%Y%m%d_%H%M%S).tar"
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }
falha() { log "❌ $*"; exit 1; }

mkdir -p "$PASTA"
exec 9> "$PASTA/.trava"; flock -n 9 || falha "já tem um backup de fotos rodando"
trap 'rm -f "$PASTA/$NOME"' EXIT

# O tar passa pelo disco porque o Drive recusa envio direto quando estoura o limite de requisições.
precisa=$(docker exec pastita_web du -sm /app/media | cut -f1) || falha "não li /app/media"
livre=$(df -m --output=avail "$PASTA" | tail -1)
[ "$livre" -gt $((precisa + 1024)) ] || falha "disco com ${livre} MB livres, preciso de $((precisa + 1024))"

docker exec pastita_web tar cf - -C /app media > "$PASTA/$NOME"
rc=$?
# tar devolve 1 quando um arquivo muda durante a leitura; o pacote continua válido.
[ "$rc" -le 1 ] && tar tf "$PASTA/$NOME" > /dev/null || falha "tar falhou ($rc)"

rclone copy "$PASTA/$NOME" "$REMOTO" --drive-chunk-size 64M --tpslimit 2 --retries 6 --retries-sleep 30s \
  || falha "envio ao Drive falhou"
aqui=$(md5sum < "$PASTA/$NOME" | cut -d' ' -f1)
la=$(rclone md5sum "$REMOTO/$NOME" | cut -d' ' -f1)
[ -n "$la" ] && [ "$aqui" = "$la" ] || falha "a cópia no Drive não bate; nada antigo foi apagado"
log "✅ $NOME: $(tar tf "$PASTA/$NOME" | grep -vc '/$') arquivos, $(du -m "$PASTA/$NOME" | cut -f1) MB"

# Só depois de conferir a nova. Os nomes têm data, então a ordem alfabética é a de tempo.
rclone lsf "$REMOTO" --files-only --include 'pastita_fotos_????????_??????.tar' | sort | head -n -"$GUARDAR" |
  while read -r velho; do rclone deletefile "$REMOTO/$velho" --drive-use-trash=false && log "🧹 saiu $velho"; done
