#!/bin/bash
# Protège CV Matcher par un identifiant et un mot de passe.
#
#   sudo deploy/mot_de_passe.sh             (choisir ou changer le mot de passe)
#   sudo deploy/mot_de_passe.sh --retirer   (rouvrir le site à tous)
#
# Le mot de passe est demandé au clavier ; seule son empreinte est écrite dans .env.
set -euo pipefail

DIR="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FICHIER="$DIR/.env"

if [ "$(id -u)" -ne 0 ]; then echo "À lancer avec sudo : sudo $0" >&2; exit 1; fi
if [ ! -f "$ENV_FICHIER" ]; then echo "$ENV_FICHIER introuvable : lancez d'abord deploy/installer.sh" >&2; exit 1; fi

# Remplace les deux réglages dans .env (le reste, dont la clé API, est gardé tel quel)
ecrire() {
    local tmp
    tmp="$(mktemp "$DIR/.env.XXXXXX")"
    trap 'rm -f "$tmp"' EXIT
    # sed et non grep : ajoute aussi le retour à la ligne final s'il manquait
    sed -e '/^SITE_LOGIN=/d' -e '/^SITE_MDP_HASH=/d' -e '$a\' "$ENV_FICHIER" > "$tmp"
    if [ "$#" -gt 0 ]; then printf '%s\n' "$@" >> "$tmp"; fi
    chown --reference="$ENV_FICHIER" "$tmp"
    chmod 600 "$tmp"
    mv "$tmp" "$ENV_FICHIER"
    trap - EXIT
    systemctl restart cvmatcher.service
}

if [ "${1:-}" = "--retirer" ]; then
    ecrire
    echo "Mot de passe retiré : le site est ouvert à tous."
    exit 0
fi

read -rp "Identifiant : " LOGIN
[[ "$LOGIN" =~ ^[A-Za-z0-9._@-]{2,60}$ ]] \
    || { echo "Identifiant : 2 à 60 lettres sans accent, chiffres, ou . _ @ -" >&2; exit 1; }
read -rsp "Mot de passe (rien ne s'affiche) : " MDP; echo
read -rsp "Encore une fois : " MDP2; echo
[ "$MDP" = "$MDP2" ] || { echo "Les deux mots de passe sont différents, rien n'est changé." >&2; exit 1; }
if [ "${#MDP}" -lt 10 ] || [ "${#MDP}" -gt 100 ]; then
    echo "Choisissez entre 10 et 100 caractères, rien n'est changé." >&2; exit 1
fi

# Passé par l'entrée standard : un argument serait visible dans la liste des processus
EMPREINTE="$(printf '%s' "$MDP" | "$DIR/venv/bin/python" -c '
import sys
from werkzeug.security import generate_password_hash
print(generate_password_hash(sys.stdin.buffer.read().decode("utf-8")))')"
unset MDP MDP2
[ -n "$EMPREINTE" ] || { echo "Empreinte impossible à calculer, rien n'est changé." >&2; exit 1; }

ecrire "SITE_LOGIN=$LOGIN" "SITE_MDP_HASH=$EMPREINTE"
echo "C'est fait : le site demande maintenant l'identifiant « $LOGIN » et le mot de passe."
