#!/bin/bash
# Récupère la dernière version sur GitHub et redémarre CV Matcher si elle a changé.
# Lancé toutes les heures par cvmatcher-maj.timer ; peut aussi se lancer à la main :
#   sudo /opt/cvmatcher/deploy/mettre_a_jour.sh
#
# Tout est dans une fonction : bash la lit en entier avant de l'exécuter,
# ce script peut donc être remplacé par la mise à jour pendant qu'il tourne.
set -euo pipefail

main() {
    local DIR U avant apres
    DIR="$(cd "$(dirname "$0")/.." && pwd)"
    U="$(stat -c %U "$DIR")"
    g() { runuser -u "$U" -- git -C "$DIR" "$@"; }

    g fetch --quiet origin main
    avant="$(g rev-parse HEAD)"
    apres="$(g rev-parse origin/main)"
    if [ "$avant" = "$apres" ]; then
        echo "Déjà à jour (${avant:0:7})."
        return 0
    fi

    # Fichiers modifiés à la main sur le serveur : on ne les écrase pas.
    # (on ignore les droits « exécutable », que chmod +x peut avoir changés)
    if ! g -c core.fileMode=false diff --quiet HEAD; then
        echo "Modifications locales dans $DIR, mise à jour annulée :" >&2
        g status --short >&2
        echo "Pour les abandonner : cd $DIR && git checkout -- ." >&2
        return 1
    fi

    local changes
    changes="$(g diff --name-only "$avant" "$apres")"
    g reset --hard --quiet origin/main
    echo "Mise à jour ${avant:0:7} -> ${apres:0:7} :"
    g log --oneline "$avant..$apres"

    if grep -qx "requirements.txt" <<<"$changes"; then
        echo "Nouvelles bibliothèques Python..."
        runuser -u "$U" -- "$DIR/venv/bin/pip" install -q -r "$DIR/requirements.txt"
    fi
    if grep -qE '^deploy/.*\.(service|timer|conf)$' <<<"$changes"; then
        echo "Fichiers systemd modifiés, réinstallation..."
        "$DIR/deploy/installer.sh" --unites
    fi

    # Seule l'appli Android (ou la compilation GitHub) a changé : le site n'a pas à redémarrer
    if ! grep -qvE '^(android/|\.github/)' <<<"$changes"; then
        echo "Changements limités à l'appli Android : pas de redémarrage."
        return 0
    fi

    systemctl restart cvmatcher.service
    echo "CV Matcher redémarré."
}

main "$@"
exit $?
