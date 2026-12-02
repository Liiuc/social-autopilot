#!/usr/bin/env bash
# Controlla il file cookie YouTube (formato Netscape) SENZA stamparne il contenuto.
#   bash /opt/autopilot/verifica-youtube.sh
set -euo pipefail
DIR=/opt/autopilot/segreti
KEY=$DIR/youtube-cookies.txt
mkdir -p "$DIR"
chown root:autopilot "$DIR"
chmod 750 "$DIR"

if [ ! -f "$KEY" ]; then
  echo "MANCA $KEY"
  echo "Esporta i cookie (formato Netscape) dall'account YouTube secondario, poi da PowerShell:"
  echo "  scp -o BatchMode=yes \"\$HOME\\Downloads\\youtube-cookies.txt\" root@<YOUR_SERVER_IP>:/opt/autopilot/segreti/youtube-cookies.txt"
  echo "Poi rilancia:  ssh root@<YOUR_SERVER_IP> \"bash /opt/autopilot/verifica-youtube.sh\""
  echo "Non incollare i cookie in chat."
  exit 1
fi

chown root:autopilot "$KEY"
chmod 640 "$KEY"

# Validazione minima Netscape, senza stampare righe o valori.
python3 - "$KEY" <<'PY'
import sys
from pathlib import Path
p = Path(sys.argv[1])
text = p.read_bytes().decode("utf-8-sig", errors="replace")
header = False
cookies = 0
youtube = 0
for line in text.splitlines():
    s = line.strip()
    if not s:
        continue
    if s.startswith("#"):
        if "netscape" in s.lower():
            header = True
        continue
    parts = line.split("\t")
    if len(parts) >= 7:
        cookies += 1
        domain = parts[0].lstrip(".").lower()
        if "youtube.com" in domain or "google.com" in domain:
            youtube += 1
print("file ok, permessi 640 root:autopilot")
print("intestazione Netscape:", "si" if header else "non trovata (puo funzionare lo stesso)")
print("righe cookie:", cookies)
print("righe su domini YouTube/Google:", youtube)
if cookies == 0:
    raise SystemExit("Il file non sembra in formato Netscape (nessuna riga con 7 campi separati da tab).")
PY

echo
echo "== il container riesce a leggere il file? =="
if docker exec -u hermes editing-hermes python -c "from pathlib import Path; b=Path('/secrets/youtube-cookies.txt').read_bytes(); print('leggibile, dimensione_byte', len(b))"; then
  echo "OK. yt-dlp usera una copia temporanea (il file originale resta intatto, montato in sola lettura)."
else
  echo "Il container non riesce a leggere il file. Ricrea editing-hermes oppure controlla i permessi."
  exit 2
fi
