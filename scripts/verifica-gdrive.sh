#!/usr/bin/env bash
# Controlla la chiave del service account (senza stamparla), sistema i permessi
# e prova a elencare la cartella Drive. Da lanciare come root sul server:
#   bash /opt/autopilot/verifica-gdrive.sh
GDRIVE_FOLDER_ID="${GDRIVE_FOLDER_ID:?export GDRIVE_FOLDER_ID first}"
set -euo pipefail
DIR=/opt/autopilot/segreti
KEY=$DIR/gdrive-sa.json
mkdir -p "$DIR"
chown root:autopilot "$DIR"
chmod 750 "$DIR"

if [ ! -f "$KEY" ]; then
  echo "MANCA $KEY"
  echo "Da PowerShell sul tuo PC (sostituisci il percorso del file scaricato da Google):"
  echo "  scp -o BatchMode=yes \"\$HOME\\Downloads\\FILE-SCARICATO.json\" root@<YOUR_SERVER_IP>:/opt/autopilot/segreti/gdrive-sa.json"
  echo "Poi rilancia:  ssh root@<YOUR_SERVER_IP> \"bash /opt/autopilot/verifica-gdrive.sh\""
  exit 1
fi

chown root:autopilot "$KEY"
chmod 640 "$KEY"

# Mostra SOLO l'email del service account (serve per condividere la cartella). Mai la chiave privata.
EMAIL=$(python3 -c 'import json,sys; print(json.load(open("/opt/autopilot/segreti/gdrive-sa.json")).get("client_email",""))' 2>/dev/null || true)
if [ -z "$EMAIL" ]; then
  # fallback senza python3: jq o grep minimale della riga client_email
  EMAIL=$(grep -oE '"client_email":[[:space:]]*"[^"]+"' "$KEY" | head -1 | cut -d'"' -f4 || true)
fi
if [ -z "$EMAIL" ]; then
  echo "Il file esiste ma non sembra un JSON di service account valido (manca client_email)."
  exit 2
fi
echo "Service account: $EMAIL"
echo "Condividi la cartella Drive con QUESTA email, ruolo Visualizzatore:"
echo "  https://drive.google.com/drive/folders/$GDRIVE_FOLDER_ID"
echo

echo "== rclone lsd (elenco della cartella) =="
if docker exec -u hermes editing-hermes rclone lsd gdrive: --config /app/rclone.conf --drive-root-folder-id "$GDRIVE_FOLDER_ID" ; then
  echo
  echo "== file video visibili =="
  docker exec -u hermes editing-hermes rclone ls gdrive: --config /app/rclone.conf --drive-root-folder-id "$GDRIVE_FOLDER_ID" --ignore-case --filter "+ *.mp4" --filter "+ *.mov" --filter "+ *.mkv" --filter "+ *.webm" --filter "+ *.m4v" --filter "+ *.avi" --filter '- *'
  echo
  echo "OK. Per copiare ora i nuovi video in media/input (senza toccare Drive):"
  echo "  docker exec editing-hermes python -c 'import httpx,json; r=httpx.post(\"http://127.0.0.1:8000/sync-drive\",timeout=1800); print(r.status_code, r.text)'"
else
  echo
  echo "rclone non riesce a leggere la cartella. Controlla:"
  echo "  1) di aver attivato la Google Drive API nel progetto"
  echo "  2) di aver condiviso la cartella con $EMAIL come Visualizzatore"
  echo "     (dall'account Google che possiede la cartella; il link ha /u/1, quindi forse il secondo account nel browser)"
  exit 3
fi
