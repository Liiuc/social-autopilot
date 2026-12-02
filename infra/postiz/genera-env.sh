#!/bin/bash
# =============================================================================
# genera-env.sh — crea il file .env di Postiz da .env.example
# =============================================================================
# Da lanciare SUL SERVER, nella cartella /opt/autopilot/postiz, come utente
# autopilot (non serve root):
#
#   ./genera-env.sh                    # usa autopilot.example.com
#   ./genera-env.sh postiz.tuodominio.com   # se un giorno compri un dominio
#
# - Genera segreti casuali con openssl e NON li stampa a video.
# - Crea .env con permessi 600 (leggibile solo dal proprietario).
# - Se .env esiste già, NON lo tocca: i segreti sono legati ai database già
#   creati, rigenerarli romperebbe l'installazione.
# =============================================================================
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"

TEMPLATE=".env.example"
OUT=".env"
HOST_DEFAULT="autopilot.example.com"
HOST="${1:-${HOST_DEFAULT}}"

if [[ ! -f "${TEMPLATE}" ]]; then
  echo "Non trovo ${TEMPLATE} in $(pwd)." >&2
  exit 1
fi

if [[ -e "${OUT}" ]]; then
  echo "${OUT} esiste già: non lo sovrascrivo."
  echo "Se vuoi davvero ripartire da zero (perdendo i dati!): ferma lo stack, cancella ./data e ${OUT}, poi rilancia."
  exit 0
fi

if ! command -v openssl >/dev/null 2>&1; then
  echo "openssl non è installato (sudo apt install openssl)." >&2
  exit 1
fi

if [[ ! "${HOST}" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]]; then
  echo "Hostname non valido: ${HOST}" >&2
  exit 1
fi

# Permessi restrittivi già alla creazione del file.
umask 077

# Segreti: esadecimali per le password (sicure da mettere in un URL),
# base64 a 32 byte per la chiave di cifratura dei token.
JWT_SECRET="$(openssl rand -hex 48)"
POSTIZ_DB_PASSWORD="$(openssl rand -hex 24)"
TEMPORAL_DB_PASSWORD="$(openssl rand -hex 24)"
ENCRYPTION_KEY="$(openssl rand -base64 32)"

TMP="$(mktemp "${OUT}.XXXXXX")"
trap 'rm -f "${TMP}"' EXIT

# Sostituzione con espansione di bash (non con sed), così nessun carattere
# del segreto può rompere il comando.
while IFS= read -r line || [[ -n "${line}" ]]; do
  line="${line//__JWT_SECRET__/${JWT_SECRET}}"
  line="${line//__POSTIZ_DB_PASSWORD__/${POSTIZ_DB_PASSWORD}}"
  line="${line//__TEMPORAL_DB_PASSWORD__/${TEMPORAL_DB_PASSWORD}}"
  line="${line//__ENCRYPTION_KEY__/${ENCRYPTION_KEY}}"
  line="${line//${HOST_DEFAULT}/${HOST}}"
  printf '%s\n' "${line}" >> "${TMP}"
done < "${TEMPLATE}"

# Controllo: nessun segnaposto deve essere rimasto.
if grep -q '__[A-Z_]*__' "${TMP}"; then
  echo "Errore: è rimasto un segnaposto non sostituito in ${OUT}." >&2
  exit 1
fi

chmod 600 "${TMP}"
mv "${TMP}" "${OUT}"
trap - EXIT

unset JWT_SECRET POSTIZ_DB_PASSWORD TEMPORAL_DB_PASSWORD ENCRYPTION_KEY

echo "Creato ${OUT} (permessi $(stat -c '%a' "${OUT}")) per https://${HOST}"
echo "I segreti non sono stati stampati. Fai una copia sicura di ${OUT} (contiene ENCRYPTION_KEY)."
if [[ "${HOST}" != "${HOST_DEFAULT}" ]]; then
  echo "Ricorda di cambiare l'hostname anche nel Caddyfile."
fi
