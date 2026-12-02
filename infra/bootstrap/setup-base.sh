#!/bin/bash
# =============================================================================
# setup-base.sh  —  Fase 1 di Social Autopilot
# =============================================================================
# Prepara il VPS (Hostinger KVM 2, Ubuntu 24.04) senza installare ancora
# Postiz, n8n o Hermes. Quelle arrivano nelle fasi successive.
#
# Da eseguire come root, per esempio:
#   bash setup-base.sh
#
# Lo script è idempotente: se lo rilanci, salta i passi già fatti
# (utente, swap, cartelle, repository Docker, regole UFW).
#
# Server previsto:
#   2 vCPU, 8 GB RAM, 100 GB disco, accesso SSH come root
#   IP:       <YOUR_SERVER_IP>
#   Hostname: autopilot.example.com
#
# Riferimenti ufficiali usati per scrivere i comandi:
#   - Docker Engine su Ubuntu:
#     https://docs.docker.com/engine/install/ubuntu/
#   - Post-installazione Docker (gruppo docker, avvio all'accensione):
#     https://docs.docker.com/engine/install/linux-postinstall/
#   - Docker e UFW (le porte pubblicate dai container bypassano UFW):
#     https://docs.docker.com/engine/network/packet-filtering-firewalls/
#   - Aggiornamenti automatici Ubuntu (unattended-upgrades):
#     https://documentation.ubuntu.com/server/how-to/software/automatic-updates/
#
# IMPORTANTE: questo script NON disabilita il login di root e NON toglie
# l'accesso con password. Quel passo è solo commentato in fondo, da fare
# a mano dopo aver verificato l'accesso con l'utente autopilot.
# =============================================================================

set -euo pipefail

trap 'echo "ERRORE: lo script si è interrotto alla riga $LINENO." >&2' ERR

# Nomi e percorsi usati più avanti (modifica solo se sai perché).
UTENTE="autopilot"
BASE_DIR="/opt/autopilot"
SWAPFILE="/swapfile"
SWAP_SIZE_GB="4"
SWAPPINESS="10"
DOCKER_KEY="/etc/apt/keyrings/docker.asc"
DOCKER_SOURCE="/etc/apt/sources.list.d/docker.sources"

log() {
  printf '\n==> %s\n' "$*"
}

avviso() {
  printf 'AVVISO: %s\n' "$*" >&2
}

# -----------------------------------------------------------------------------
# Controlli iniziali
# -----------------------------------------------------------------------------
if [[ "${EUID}" -ne 0 ]]; then
  echo "Questo script va eseguito come root (sei entrato con SSH come root, oppure usa sudo)." >&2
  exit 1
fi

if [[ ! -f /etc/os-release ]]; then
  echo "Impossibile leggere /etc/os-release: non sembra un sistema Debian/Ubuntu." >&2
  exit 1
fi

# shellcheck source=/dev/null
. /etc/os-release

if [[ "${ID:-}" != "ubuntu" ]]; then
  echo "Questo script è pensato per Ubuntu (procedura Docker ufficiale per Ubuntu)." >&2
  echo "Sistema rilevato: ${PRETTY_NAME:-sconosciuto}" >&2
  exit 1
fi

if [[ "${VERSION_ID:-}" != "24.04" ]]; then
  avviso "Lo script è stato scritto per Ubuntu 24.04. Sistema rilevato: ${PRETTY_NAME:-sconosciuto}."
  avviso "Provo comunque, ma la procedura Docker va verificata se la versione è diversa."
fi

# Evita domande interattive di apt e impedisce a needrestart di riavviare
# servizi (in particolare SSH) a metà script, chiudendo la sessione.
export DEBIAN_FRONTEND=noninteractive
export NEEDRESTART_MODE=l
export NEEDRESTART_SUSPEND=1

log "Avvio Fase 1 su ${PRETTY_NAME} (hostname: $(hostname))"

# -----------------------------------------------------------------------------
# 1. Aggiornamento del sistema
# -----------------------------------------------------------------------------
log "Aggiorno l'elenco dei pacchetti e applico gli aggiornamenti disponibili"
apt-get update
apt-get -y \
  -o Dpkg::Options::="--force-confdef" \
  -o Dpkg::Options::="--force-confold" \
  upgrade

# Strumenti di base usati anche dai passi successivi (curl serve al repo Docker).
log "Installo i pacchetti di base: git, curl, ffmpeg, python3-venv, fail2ban, unattended-upgrades"
apt-get install -y \
  ca-certificates \
  curl \
  git \
  ffmpeg \
  python3-venv \
  fail2ban \
  unattended-upgrades \
  ufw

# -----------------------------------------------------------------------------
# 2. Aggiornamenti di sicurezza automatici (unattended-upgrades)
#    Documentazione Ubuntu Server: dopo l'installazione gli aggiornamenti
#    di sicurezza sono già previsti. Ci assicuriamo che il file di avvio
#    esista e abbia i due interruttori a "1".
#    Non attiviamo il riavvio automatico: lo decidi tu quando serve.
# -----------------------------------------------------------------------------
log "Verifico che unattended-upgrades sia attivo"
AUTO_UPGRADES="/etc/apt/apt.conf.d/20auto-upgrades"
if [[ ! -f "${AUTO_UPGRADES}" ]] \
  || ! grep -q 'APT::Periodic::Unattended-Upgrade "1"' "${AUTO_UPGRADES}"; then
  cat > "${AUTO_UPGRADES}" << 'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
EOF
  echo "Scritto ${AUTO_UPGRADES}"
else
  echo "unattended-upgrades risulta già abilitato in ${AUTO_UPGRADES}"
fi

# -----------------------------------------------------------------------------
# 3. Utente non-root "autopilot" con sudo
# -----------------------------------------------------------------------------
log "Creo (se manca) l'utente ${UTENTE} e lo aggiungo al gruppo sudo"
if id -u "${UTENTE}" >/dev/null 2>&1; then
  echo "L'utente ${UTENTE} esiste già."
else
  # --disabled-password: niente password all'inizio (si entra con la chiave SSH).
  # --gecos: evita le domande interattive di adduser (nome, telefono, ecc.).
  adduser --disabled-password --gecos "Social Autopilot" "${UTENTE}"
fi

usermod -aG sudo "${UTENTE}"

# Copia le chiavi SSH di root, se presenti, così puoi entrare come autopilot
# con la stessa chiave che usi già per root. In caso di rilancio, aggiunge
# solo le chiavi che mancano e non sovrascrive quelle già messe a mano.
if [[ -f /root/.ssh/authorized_keys ]]; then
  install -d -m 700 -o "${UTENTE}" -g "${UTENTE}" "/home/${UTENTE}/.ssh"
  DEST_KEYS="/home/${UTENTE}/.ssh/authorized_keys"
  if [[ ! -f "${DEST_KEYS}" ]]; then
    install -m 600 -o "${UTENTE}" -g "${UTENTE}" /dev/null "${DEST_KEYS}"
  else
    chmod 600 "${DEST_KEYS}"
    chown "${UTENTE}:${UTENTE}" "${DEST_KEYS}"
  fi
  while IFS= read -r key || [[ -n "${key}" ]]; do
    [[ -z "${key}" || "${key}" == \#* ]] && continue
    if ! grep -qxF "${key}" "${DEST_KEYS}"; then
      printf '%s\n' "${key}" >> "${DEST_KEYS}"
    fi
  done < /root/.ssh/authorized_keys
  chown "${UTENTE}:${UTENTE}" "${DEST_KEYS}"
  echo "Chiavi SSH di root copiate (o già presenti) in ${DEST_KEYS}"
else
  avviso "Non ho trovato /root/.ssh/authorized_keys."
  avviso "Senza una chiave o una password, non potrai entrare via SSH come ${UTENTE}."
fi

# sudo chiede la password dell'utente. Se non è ancora impostata, la chiediamo
# ora (solo se lo script gira in un terminale interattivo).
if passwd -S "${UTENTE}" | awk '{exit !($2 == "P")}' ; then
  echo "L'utente ${UTENTE} ha già una password impostata."
else
  if [[ -t 0 ]]; then
    echo
    echo "Imposta una password per ${UTENTE}: ti servirà quando usi 'sudo'."
    passwd "${UTENTE}"
  else
    avviso "Nessuna password per ${UTENTE}. Da root, esegui:  passwd ${UTENTE}"
  fi
fi

# -----------------------------------------------------------------------------
# 4. Docker Engine + plugin Compose dal repository ufficiale
#    Procedura: https://docs.docker.com/engine/install/ubuntu/
# -----------------------------------------------------------------------------
log "Rimuovo eventuali pacchetti Docker non ufficiali che andrebbero in conflitto"
# Elenco ufficiale (non tocca docker-ce / containerd.io se già installati).
PACCHETTI_CONFLITTO=(
  docker.io
  docker-compose
  docker-compose-v2
  docker-doc
  docker-buildx
  podman-docker
  containerd
  runc
)
da_rimuovere=()
for pkg in "${PACCHETTI_CONFLITTO[@]}"; do
  if dpkg-query -W -f='${Status}' "${pkg}" 2>/dev/null | grep -q "install ok installed"; then
    da_rimuovere+=("${pkg}")
  fi
done
if ((${#da_rimuovere[@]} > 0)); then
  apt-get remove -y "${da_rimuovere[@]}"
else
  echo "Nessun pacchetto Docker non ufficiale da rimuovere."
fi

if command -v snap >/dev/null 2>&1 && snap list docker >/dev/null 2>&1; then
  avviso "È installato Docker tramite snap. Può andare in conflitto con Docker Engine ufficiale."
  avviso "Non lo rimuovo in automatico. Se docker non funziona, valuta: snap remove docker"
fi

log "Aggiungo la chiave GPG e il repository apt ufficiali di Docker"
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o "${DOCKER_KEY}"
chmod a+r "${DOCKER_KEY}"

# Formato DEB822 indicato dalla documentazione ufficiale attuale.
# Se esiste ancora il vecchio file docker.list, lo togliamo per evitare
# lo stesso repository dichiarato due volte.
if [[ -f /etc/apt/sources.list.d/docker.list ]]; then
  rm -f /etc/apt/sources.list.d/docker.list
  echo "Rimosso il vecchio file /etc/apt/sources.list.d/docker.list"
fi

CODENAME="${UBUNTU_CODENAME:-${VERSION_CODENAME}}"
ARCH="$(dpkg --print-architecture)"
cat > "${DOCKER_SOURCE}" << EOF
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: ${CODENAME}
Components: stable
Architectures: ${ARCH}
Signed-By: ${DOCKER_KEY}
EOF

apt-get update
log "Installo docker-ce, CLI, containerd.io, buildx e il plugin Compose"
apt-get install -y \
  docker-ce \
  docker-ce-cli \
  containerd.io \
  docker-buildx-plugin \
  docker-compose-plugin

# Su Ubuntu il servizio parte già all'accensione; lo abilitiamo comunque.
systemctl enable --now docker.service
systemctl enable --now containerd.service

# Post-installazione ufficiale: il gruppo "docker" dà accesso al socket
# (equivalente a privilegi di root: usalo solo per l'utente del progetto).
# https://docs.docker.com/engine/install/linux-postinstall/
getent group docker >/dev/null || groupadd docker
usermod -aG docker "${UTENTE}"
echo "Utente ${UTENTE} aggiunto al gruppo docker."
echo "Per usare 'docker' senza sudo deve chiudere e riallacciare la sessione SSH."

docker --version
docker compose version

# -----------------------------------------------------------------------------
# 5. Firewall UFW: solo 22, 80, 443
# -----------------------------------------------------------------------------
# NOTA IMPORTANTE (documentazione Docker, "Docker and ufw"):
# Quando un container pubblica una porta (es. -p 8080:80), Docker inserisce
# regole di NAT che intercettano il traffico PRIMA delle catene INPUT/OUTPUT
# usate da UFW. Quelle porte risultano raggiungibili dall'esterno anche se
# UFW non le consente.
#
# Cosa fare da Fase 2 in poi:
#   - Pubblicare i servizi (Postiz, n8n, ecc.) solo su 127.0.0.1,
#     per esempio:  "127.0.0.1:3000:3000"
#   - Esporre all'esterno soltanto 80 e 443 tramite un reverse proxy
#     (Caddy o analogo) installato sull'host, con HTTPS.
#
# https://docs.docker.com/engine/network/packet-filtering-firewalls/
log "Configuro UFW: in ingresso solo 22/tcp (SSH), 80/tcp e 443/tcp"

ufw default deny incoming
ufw default allow outgoing
ufw allow 22/tcp comment 'SSH'
ufw allow 80/tcp comment 'HTTP per ACME e reverse proxy'
ufw allow 443/tcp comment 'HTTPS'

# --force evita la domanda "Proceed with operation (y|n)?" che chiuderebbe
# lo script non interattivo, oppure ti lascerebbe senza conferma chiara.
ufw --force enable
ufw status verbose

# UFW modifica anche la catena FORWARD. Riavvio Docker perché reinserisca
# le sue regole iptables dopo l'attivazione del firewall.
systemctl restart docker

echo
avviso "UFW non filtra le porte pubblicate da Docker (vedi commento nello script)."
avviso "La porta 3389 (Remote Desktop / xrdp), se la usavi, ora è chiusa da UFW."
avviso "La console VNC dal pannello Hostinger in genere resta utilizzabile comunque."

# -----------------------------------------------------------------------------
# 6. File di swap da 4 GB (rete di sicurezza sulla RAM da 8 GB)
#    Su un KVM 2 con Postiz + n8n + Hermes la RAM sarà stretta.
#    Lo swap evita un blocco improvviso, ma se il sistema lo usa tanto
#    diventa lento: per questo mettiamo una swappiness bassa.
# -----------------------------------------------------------------------------
log "Configuro lo swap da ${SWAP_SIZE_GB} GB, se manca il file ${SWAPFILE}"

if [[ -e "${SWAPFILE}" ]]; then
  echo "${SWAPFILE} esiste già: non lo ricreo (potrebbe essere già in uso)."
else
  spazio_libero_kb="$(df -Pk / | awk 'NR==2 {print $4}')"
  necessario_kb=$((SWAP_SIZE_GB * 1024 * 1024 + 512 * 1024))
  if [[ "${spazio_libero_kb}" -lt "${necessario_kb}" ]]; then
    avviso "Spazio libero insufficiente per creare ${SWAP_SIZE_GB} GB di swap. Salto questo passo."
  else
    # fallocate è veloce su ext4. Se non è disponibile, usiamo dd
    # (metodo classico, senza "buchi" nel file, richiesti da mkswap).
    # fallocate è veloce su ext4. Un file di swap non deve avere "buchi":
    # se mkswap/swapon si rifiutano, ricreiamo il file con dd.
    if command -v fallocate >/dev/null 2>&1; then
      fallocate -l "${SWAP_SIZE_GB}G" "${SWAPFILE}"
    else
      dd if=/dev/zero of="${SWAPFILE}" bs=1M count=$((SWAP_SIZE_GB * 1024)) status=progress
    fi
    chmod 600 "${SWAPFILE}"
    if ! mkswap "${SWAPFILE}"; then
      avviso "mkswap non ha accettato il file (possibili buchi). Lo ricreo con dd."
      rm -f "${SWAPFILE}"
      dd if=/dev/zero of="${SWAPFILE}" bs=1M count=$((SWAP_SIZE_GB * 1024)) status=progress
      chmod 600 "${SWAPFILE}"
      mkswap "${SWAPFILE}"
    fi
    echo "Creato ${SWAPFILE}"
  fi
fi

if [[ -f "${SWAPFILE}" ]]; then
  if ! grep -qE "^${SWAPFILE}[[:space:]]" /etc/fstab; then
    echo "${SWAPFILE} none swap sw 0 0" >> /etc/fstab
    echo "Aggiunta la riga di ${SWAPFILE} in /etc/fstab"
  fi
  # /proc/swaps è l'elenco effettivo; evito opzioni non portabili di swapon --show.
  if ! grep -qE "^${SWAPFILE}[[:space:]]" /proc/swaps; then
    swapon "${SWAPFILE}"
  fi
fi

# Valore predefinito Ubuntu: 60. Qui usiamo 10 perché lo swap deve entrare
# in gioco soprattutto quando la RAM è davvero sotto pressione, non prima.
# (Su disco lo swap è molto più lento della RAM.)
# Persistenza consigliata: un file in /etc/sysctl.d/ piuttosto che
# aggiungere righe duplicate in /etc/sysctl.conf a ogni rilancio.
log "Imposto vm.swappiness=${SWAPPINESS}"
cat > /etc/sysctl.d/99-autopilot-swappiness.conf << EOF
vm.swappiness=${SWAPPINESS}
EOF
sysctl -p /etc/sysctl.d/99-autopilot-swappiness.conf
swapon --show
free -h

# -----------------------------------------------------------------------------
# 7. fail2ban (protezione SSH da tentativi ripetuti)
#    Sul pacchetto ufficiale Ubuntu 24.04 la jail "sshd" è già abilitata
#    in /etc/fail2ban/jail.d/defaults-debian.conf. Non sovrascriviamo
#    quella configurazione: installiamo, avviamo e verifichiamo.
# -----------------------------------------------------------------------------
log "Avvio e abilito fail2ban"
systemctl enable --now fail2ban
systemctl --no-pager --full status fail2ban || true
if command -v fail2ban-client >/dev/null 2>&1; then
  fail2ban-client status || true
  fail2ban-client status sshd || true
fi

# -----------------------------------------------------------------------------
# 8. Struttura delle cartelle del progetto
# -----------------------------------------------------------------------------
log "Creo la struttura in ${BASE_DIR} con proprietario ${UTENTE}"
install -d -o "${UTENTE}" -g "${UTENTE}" -m 755 \
  "${BASE_DIR}" \
  "${BASE_DIR}/postiz" \
  "${BASE_DIR}/n8n" \
  "${BASE_DIR}/hermes" \
  "${BASE_DIR}/editing" \
  "${BASE_DIR}/media" \
  "${BASE_DIR}/media/input" \
  "${BASE_DIR}/media/da_editare" \
  "${BASE_DIR}/media/pronti" \
  "${BASE_DIR}/media/pubblicati" \
  "${BASE_DIR}/logs" \
  "${BASE_DIR}/backups"

ls -la "${BASE_DIR}"
ls -la "${BASE_DIR}/media"

# -----------------------------------------------------------------------------
# 9. Remote Desktop preinstallato da Hostinger (solo informativo)
#    L'immagine "Ubuntu 24.04 with Remote Desktop" include di solito
#    xrdp e un desktop XFCE. A riposo può occupare alcune centinaia di MB
#    di RAM; con una sessione grafica aperta anche di più. Su 8 GB, con
#    Postiz + n8n + editing, quella RAM serve al progetto.
#    NON lo disattivo in automatico: potresti usarlo ancora dal pannello
#    o da un client RDP.
# -----------------------------------------------------------------------------
log "Controllo (solo lettura) se il Remote Desktop è attivo"
echo "Memoria adesso:"
free -h

if systemctl list-unit-files xrdp.service >/dev/null 2>&1; then
  echo "Servizio xrdp: $(systemctl is-active xrdp 2>/dev/null || true) (abilitato: $(systemctl is-enabled xrdp 2>/dev/null || true))"
fi
if systemctl list-unit-files xrdp-sesman.service >/dev/null 2>&1; then
  echo "Servizio xrdp-sesman: $(systemctl is-active xrdp-sesman 2>/dev/null || true)"
fi
for dm in lightdm gdm3 sddm; do
  if systemctl list-unit-files "${dm}.service" >/dev/null 2>&1; then
    echo "Display manager ${dm}: $(systemctl is-active "${dm}" 2>/dev/null || true) (abilitato: $(systemctl is-enabled "${dm}" 2>/dev/null || true))"
  fi
done

# Per vedere quali processi grafici stanno usando memoria:
#   ps aux --sort=-%mem | head -n 20
#   systemctl status xrdp xrdp-sesman lightdm
#
# Istruzioni OPZIONALI, da copiare e lanciare a mano solo se non usi più
# il desktop remoto e vuoi liberare RAM. Non vengono eseguite da questo script.
#
#   # Ferma e disabilita xrdp (niente più accesso RDP sulla porta 3389):
#   systemctl disable --now xrdp xrdp-sesman
#
#   # Ferma anche la schermata di login grafica, se c'è (spesso lightdm).
#   # Controlla prima quale è attiva con i comandi stampati qui sopra.
#   # systemctl disable --now lightdm
#
#   # Passa all'avvio testuale (senza interfaccia grafica) dal prossimo riavvio:
#   # systemctl set-default multi-user.target
#
#   # Non disinstallo XFCE in automatico: togliere i pacchetti del desktop
#   # è irreversibile senza reinstallarli e può essere lungo. Fallo solo
#   # se sei sicuro di non volere più il desktop.
#
#   # Se in futuro ti serve di nuovo RDP:
#   # systemctl set-default graphical.target
#   # systemctl enable --now xrdp
#
# Attenzione: con UFW attivo la porta 3389 è chiusa, quindi RDP dall'esterno
# non funziona già ora, anche se xrdp è acceso. La console dal pannello
# Hostinger di solito non passa da UFW.

# -----------------------------------------------------------------------------
# 10. Istruzioni commentate: irrigidire SSH (NON eseguire in automatico)
# -----------------------------------------------------------------------------
# Fai questi passi SOLO dopo aver verificato, da un secondo terminale
# (lascia aperta la sessione root attuale), che:
#   - riesci a entrare:    ssh ${UTENTE}@<YOUR_SERVER_IP>
#   - sudo funziona:       sudo -v
#   - docker funziona:     docker run --rm hello-world
#
# Poi, se vuoi, puoi ridurre la superficie di attacco. Su Ubuntu 24.04
# il servizio SSH si chiama "ssh" e conviene usare un file in
# /etc/ssh/sshd_config.d/ invece di modificare sshd_config per intero:
#
#   cat > /etc/ssh/sshd_config.d/99-autopilot-hardening.conf << 'EOF'
#   PasswordAuthentication no
#   PermitRootLogin no
#   EOF
#   sshd -t && systemctl reload ssh
#
# Se qualcosa va storto, dalla sessione root ancora aperta cancella quel file
# e fai di nuovo: systemctl reload ssh
# Non chiudere la sessione root finché il nuovo accesso non è verificato.

# -----------------------------------------------------------------------------
# Riepilogo
# -----------------------------------------------------------------------------
log "Fase 1 completata"
echo "Utente:           ${UTENTE} (gruppi: $(id -nG "${UTENTE}"))"
echo "Cartelle:         ${BASE_DIR}"
echo "Docker:           $(docker --version 2>/dev/null || echo 'non disponibile')"
echo "Docker Compose:   $(docker compose version 2>/dev/null || echo 'non disponibile')"
echo "Swap:             $(swapon --show 2>/dev/null || cat /proc/swaps)"
echo "Swappiness:       $(cat /proc/sys/vm/swappiness)"
echo
echo "Cosa controllare adesso (meglio da una NUOVA sessione SSH come ${UTENTE}):"
echo "  ssh ${UTENTE}@<YOUR_SERVER_IP>"
echo "  sudo -v"
echo "  docker run --rm hello-world"
echo "  docker compose version"
echo "  free -h"
echo "  sudo ufw status"
echo "  swapon --show"
echo
echo "Se un aggiornamento del kernel è stato installato, al momento opportuno"
echo "riavvia il server (reboot), ma solo dopo aver verificato l'accesso come ${UTENTE}."
echo
echo "La Fase 2 installerà Postiz dietro un reverse proxy con HTTPS su"
echo "https://autopilot.example.com  (servizi Docker in ascolto solo su 127.0.0.1)."
