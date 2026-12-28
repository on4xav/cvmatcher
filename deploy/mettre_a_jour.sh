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

    # Bibliothèques AVANT le code : si leur installation échoue, l'ancienne version reste
    # en place et la mise à jour est retentée à la prochaine vérification.
    if grep -qx "requirements.txt" <<<"$changes"; then
        echo "Nouvelles bibliothèques Python..."
        local liste ok=1
        liste="$(mktemp)"
        g show "$apres:requirements.txt" > "$liste"
        chmod 644 "$liste"
        runuser -u "$U" -- "$DIR/venv/bin/pip" install -q -r "$liste" || ok=0
        rm -f "$liste"
        if [ "$ok" = 0 ]; then
            echo "Bibliothèques non installées : mise à jour reportée à la prochaine vérification." >&2
            return 1
        fi
    fi

    g reset --hard --quiet "$apres"
    echo "Mise à jour ${avant:0:7} -> ${apres:0:7} :"
    g log --oneline "$avant..$apres"

    local code=0
    if grep -qE '^deploy/.*\.(service|timer|conf)$' <<<"$changes"; then
        echo "Fichiers systemd modifiés, réinstallation..."
        "$DIR/deploy/installer.sh" --unites || {
            echo "Fichiers systemd non réinstallés : sudo $DIR/deploy/installer.sh --unites" >&2
            code=1
        }
    fi

    # Seule l'appli Android (ou la compilation GitHub) a changé : le site n'a pas à redémarrer
    if ! grep -qvE '^(android/|\.github/)' <<<"$changes"; then
        echo "Changements limités à l'appli Android : pas de redémarrage."
        return "$code"
    fi

    systemctl restart cvmatcher.service
    echo "CV Matcher redémarré."
    return "$code"
}

main "$@"
exit $?
