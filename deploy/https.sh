#!/bin/bash
# Met CV Matcher en HTTPS avec Caddy et un certificat Let's Encrypt gratuit,
# sur un port autre que 443 (déjà utilisé par Home Assistant).
#
#   sudo deploy/https.sh ton-nom.duckdns.org          (port 8443 par défaut)
#   sudo deploy/https.sh ton-nom.duckdns.org 9443     (autre port)
#   sudo deploy/https.sh ton-nom.duckdns.org --nouveau-jeton   (changer le jeton)
#
# Le certificat est obtenu par « validation DNS » avec le jeton DuckDNS :
# pas besoin des ports 80 ni 443. Le jeton est demandé au clavier la première
# fois et stocké dans /etc/caddy/duckdns.env (lisible par root uniquement).
#
# Sur la box : rediriger le port choisi (TCP) vers ce Raspberry, même port.
set -euo pipefail

DIR="$(cd "$(dirname "$0")/.." && pwd)"
NOUVEAU_JETON=0
ARGS=()
for a in "$@"; do
    if [ "$a" = "--nouveau-jeton" ]; then NOUVEAU_JETON=1; else ARGS+=("$a"); fi
done
DOMAINE="${ARGS[0]:-}"
PORT="${ARGS[1]:-8443}"

if [ "$(id -u)" -ne 0 ]; then echo "À lancer avec sudo : sudo $0 ton-nom.duckdns.org" >&2; exit 1; fi
if [[ ! "$DOMAINE" =~ ^[a-z0-9-]+\.duckdns\.org$ ]]; then
    echo "Usage : sudo $0 ton-nom.duckdns.org [port]" >&2; exit 1
fi
if [[ ! "$PORT" =~ ^[0-9]+$ ]] || [ "$PORT" = "443" ] || [ "$PORT" = "8001" ]; then
    echo "Port invalide : $PORT (443 est pris par Home Assistant, 8001 par CV Matcher)" >&2; exit 1
fi

echo "== 1/5 Installation de Caddy"
if ! dpkg -s caddy >/dev/null 2>&1; then
    apt-get update -q
    apt-get install -y -q caddy curl
fi

echo "== 2/5 Ajout du module DuckDNS à Caddy"
if ! caddy list-modules 2>/dev/null | grep -q '^dns.providers.duckdns$'; then
    case "$(dpkg --print-architecture)" in
        arm64) ARCH="arch=arm64" ;;
        armhf) ARCH="arch=arm&arm=7" ;;
        amd64) ARCH="arch=amd64" ;;
        *) echo "Architecture non gérée : $(dpkg --print-architecture)" >&2; exit 1 ;;
    esac
    # Version officielle de Caddy avec le module DuckDNS, compilée par caddyserver.com
    curl -fsSL -o /usr/bin/caddy.nouveau \
        "https://caddyserver.com/api/download?os=linux&${ARCH}&p=github.com%2Fcaddy-dns%2Fduckdns"
    chmod 755 /usr/bin/caddy.nouveau
    /usr/bin/caddy.nouveau list-modules | grep -q '^dns.providers.duckdns$' \
        || { echo "Le Caddy téléchargé ne contient pas le module DuckDNS" >&2; rm -f /usr/bin/caddy.nouveau; exit 1; }
    mv /usr/bin/caddy.nouveau /usr/bin/caddy
    apt-mark hold caddy >/dev/null   # sinon une mise à jour apt remettrait un Caddy sans le module
fi

echo "== 3/5 Jeton DuckDNS"
if [ ! -s /etc/caddy/duckdns.env ] || [ "$NOUVEAU_JETON" = 1 ]; then
    echo "Colle ton jeton DuckDNS (en haut de la page duckdns.org après connexion)."
    read -rsp "Jeton (rien ne s'affiche) : " JETON; echo
    [[ "$JETON" =~ ^[0-9a-f-]{36}$ ]] || { echo "Ce jeton n'a pas le bon format." >&2; exit 1; }
    install -m 600 -o root -g root /dev/null /etc/caddy/duckdns.env
    printf 'DUCKDNS_TOKEN=%s\n' "$JETON" > /etc/caddy/duckdns.env
    unset JETON
else
    echo "Jeton déjà enregistré (/etc/caddy/duckdns.env)."
fi
mkdir -p /etc/systemd/system/caddy.service.d
# Le service Caddy de Debian démarre avec « --environ », qui écrit toutes les
# variables (donc le jeton !) dans le journal. On le relance sans cette option.
cat > /etc/systemd/system/caddy.service.d/duckdns.conf <<'EOT'
[Service]
EnvironmentFile=/etc/caddy/duckdns.env
ExecStart=
ExecStart=/usr/bin/caddy run --config /etc/caddy/Caddyfile
EOT

echo "== 4/5 Configuration de Caddy"
if [ -f /etc/caddy/Caddyfile ] && ! grep -q "CV Matcher" /etc/caddy/Caddyfile; then
    cp /etc/caddy/Caddyfile "/etc/caddy/Caddyfile.avant-cvmatcher"
    echo "Ancienne configuration sauvegardée : /etc/caddy/Caddyfile.avant-cvmatcher"
fi
cat > /etc/caddy/Caddyfile <<EOT
# CV Matcher en HTTPS — généré par deploy/https.sh
{
	# Le port 80 n'est pas utilisé (pas de redirection http -> https)
	auto_https disable_redirects
	# Pas de HTTP/3 : il passe par UDP, que la box ne redirige pas. Chrome tentait
	# HTTP/3, et un envoi de formulaire raté n'est pas réessayé -> « Connexion impossible ».
	servers {
		protocols h1 h2
	}
}

${DOMAINE}:${PORT} {
	tls {
		dns duckdns {env.DUCKDNS_TOKEN}
		resolvers 1.1.1.1 9.9.9.9
	}
	# Fait oublier aux téléphones l'ancienne annonce HTTP/3 (gardée 30 jours)
	header Alt-Svc "clear"
	encode gzip
	reverse_proxy 127.0.0.1:8001
}
EOT
( set -a; . /etc/caddy/duckdns.env; caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null )

echo "== 5/5 CV Matcher accessible uniquement via Caddy"
if [ -f "$DIR/.env" ]; then
    if grep -q '^HOST=' "$DIR/.env"; then
        sed -i 's/^HOST=.*/HOST=127.0.0.1/' "$DIR/.env"
    else
        echo "HOST=127.0.0.1" >> "$DIR/.env"
    fi
fi
systemctl daemon-reload
systemctl enable caddy >/dev/null
systemctl restart caddy cvmatcher

echo
echo "C'est prêt côté Raspberry. Il reste à faire sur ta box :"
echo "  rediriger le port TCP ${PORT} vers ce Raspberry ($(hostname -I | awk '{print $1}')), port ${PORT}."
echo
echo "Adresse : https://${DOMAINE}:${PORT}"
echo "Le premier certificat prend 1 à 2 minutes. Suivi : journalctl -u caddy -f"
