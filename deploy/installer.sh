#!/bin/bash
# Installe CV Matcher comme service : démarrage automatique au boot,
# relance en cas d'arrêt, et mise à jour automatique depuis GitHub (toutes les heures).
#
#   cd /opt/cvmatcher && sudo deploy/installer.sh
#
# Option --unites : réinstalle seulement les fichiers systemd (utilisé par mettre_a_jour.sh).
set -euo pipefail

DIR="$(cd "$(dirname "$0")/.." && pwd)"
APP_USER="${SUDO_USER:-$(stat -c %U "$DIR")}"
[ "$APP_USER" = "root" ] && APP_USER="$(stat -c %U "$DIR")"

if [ "$(id -u)" -ne 0 ]; then
    echo "À lancer avec sudo : sudo $0" >&2
    exit 1
fi

installer_unites() {
    for f in cvmatcher.service cvmatcher-maj.service cvmatcher-maj.timer; do
        sed -e "s|@DIR@|$DIR|g" -e "s|@USER@|$APP_USER|g" "$DIR/deploy/$f" > "/etc/systemd/system/$f"
    done
    # Ollama passe après le site quand le processeur est saturé (Nice / CPUWeight)
    local ollama_redemarrer=0
    if [ -f /etc/systemd/system/ollama.service ] || [ -f /lib/systemd/system/ollama.service ] \
            || [ -f /usr/lib/systemd/system/ollama.service ]; then
        local dropin=/etc/systemd/system/ollama.service.d/cvmatcher-priorite.conf
        if ! cmp -s "$DIR/deploy/ollama-priorite.conf" "$dropin"; then
            install -D -m 644 "$DIR/deploy/ollama-priorite.conf" "$dropin"
            ollama_redemarrer=1
        fi
    fi
    systemctl daemon-reload
    if [ "$ollama_redemarrer" = 1 ]; then
        echo "Priorité d'Ollama abaissée, redémarrage d'Ollama."
        systemctl try-restart ollama.service || true
    fi
}

if [ "${1:-}" = "--unites" ]; then
    installer_unites
    exit 0
fi

if ! runuser -u "$APP_USER" -- git -C "$DIR" rev-parse --git-dir >/dev/null 2>&1; then
    echo "$DIR n'est pas relié à GitHub. Faites d'abord :" >&2
    echo "  git clone https://github.com/on4xav/cvmatcher.git $DIR" >&2
    exit 1
fi

echo "== Utilisateur : $APP_USER, dossier : $DIR"

if [ ! -x "$DIR/venv/bin/python" ]; then
    echo "== Création de l'environnement Python"
    runuser -u "$APP_USER" -- python3 -m venv "$DIR/venv"
fi
echo "== Installation des bibliothèques Python"
runuser -u "$APP_USER" -- "$DIR/venv/bin/pip" install -q -r "$DIR/requirements.txt"

if [ ! -f "$DIR/.env" ]; then
    echo "== Création de $DIR/.env (réglages)"
    install -m 600 -o "$APP_USER" "$DIR/deploy/cvmatcher.env.exemple" "$DIR/.env"
fi

echo "== Installation des services systemd"
installer_unites
systemctl enable --now cvmatcher.service cvmatcher-maj.timer
systemctl restart cvmatcher.service

echo
echo "C'est prêt. CV Matcher démarre au boot et se met à jour tout seul."
echo "  État        : systemctl status cvmatcher"
echo "  Journal     : journalctl -u cvmatcher -f"
echo "  Mises à jour: journalctl -u cvmatcher-maj"
echo "  Réglages    : $DIR/.env (puis sudo systemctl restart cvmatcher)"
