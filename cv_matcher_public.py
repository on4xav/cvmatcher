#!/usr/bin/env python3
"""
cv_matcher_public.py — Version publique du CV Matcher, pour tous les demandeurs d'emploi.

Principe "zéro stockage" :
  - le PDF du CV est lu en mémoire vive (jamais écrit sur disque), seul son
    texte est gardé, dans un cache en RAM lié à la session du navigateur ;
  - à la fermeture de la page, le navigateur demande l'effacement du cache ;
  - filet de sécurité : toute session inactive depuis SESSION_TTL_MIN minutes
    est effacée automatiquement (onglet planté, téléphone en veille...).

Offres : open data officiel du Forem (portail ODWB), filtrées par distance.
Classement : similarité de texte (TF-IDF), rapide et local.
Analyse détaillée d'une offre (à la demande), selon LLM_BACKEND :
  - auto (défaut)     -> IA locale Ollama si elle répond et que le modèle est
                         installé, sinon mots-clés. Le choix s'affiche au démarrage.
  - motscles          -> comparaison des exigences repérées (permis, VCA, langues,
                         diplômes, compétences techniques...) : instantané, sans IA,
                         tout reste sur le serveur. Tourne sur un VPS de 2 Go.
  - ollama            -> modèle local (OLLAMA_MODEL, défaut qwen2.5:3b)
  - claude            -> API Claude (le texte du CV est alors envoyé à Anthropic,
                         la page l'annonce automatiquement)

Installation (dans /opt/cvmatcher) :
    python3 -m venv venv
    venv/bin/pip install flask requests pdfplumber scikit-learn gunicorn
    # table des codes postaux belges (GeoNames), une seule fois :
    wget https://download.geonames.org/export/zip/BE.zip && unzip BE.zip BE.txt

Lancement manuel :
    venv/bin/python cv_matcher_public.py
    -> écoute sur 127.0.0.1:8001, publié par Apache (HTTPS)
    Test sur le réseau local (ex. Raspberry Pi) : HOST=0.0.0.0 venv/bin/python cv_matcher_public.py

Plus tard avec gunicorn : UN SEUL processus (le cache est en mémoire de ce processus)
    venv/bin/gunicorn -w 1 --threads 8 -b 127.0.0.1:8001 --timeout 300 cv_matcher_public:app
"""

import hashlib
import hmac
import html
import io
import json
import math
import os
import re
import secrets
import threading
import time
from pathlib import Path

import requests
from flask import (Flask, Request, Response, jsonify, make_response, redirect, render_template_string,
                   request, url_for)
from itsdangerous import BadData, URLSafeTimedSerializer          # installé avec Flask
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash

import pdfplumber
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

import carnet

# ============================================================================
# Configuration
# ============================================================================
BASE_DIR = Path(__file__).parent
POSTCODES_FILE = Path(os.environ.get("POSTCODES_FILE", BASE_DIR / "BE.txt"))

SESSION_TTL_MIN = int(os.environ.get("SESSION_TTL_MIN", "20"))
MAX_CV_MO = 5
MAX_ANALYSES_PAR_SESSION = int(os.environ.get("MAX_ANALYSES", "10"))
NB_CHOIX = (30, 50, 100)          # nombre d'offres affichées, au choix de la personne
# Similarité de texte (0 à 1) considérée comme une correspondance « pleine ».
# À ajuster après quelques essais réels si les pourcentages semblent trop hauts ou trop bas.
SCORE_REF = float(os.environ.get("SCORE_REF", "0.30"))

HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8001"))
# En-têtes X-Forwarded-* d'Apache : on ne s'y fie que derrière un proxy.
# Exposé directement (HOST=0.0.0.0), n'importe qui pourrait les falsifier.
TRUST_PROXY = os.environ.get("TRUST_PROXY", "1" if HOST in ("127.0.0.1", "localhost") else "0") == "1"

# Protection contre la surcharge : lire un CV scanné (OCR) peut prendre plus d'une minute.
LECTURES_SIMULTANEES = int(os.environ.get("LECTURES_SIMULTANEES", "2"))
MAX_CV_PAR_IP = int(os.environ.get("MAX_CV_PAR_IP", "10"))        # envois de CV...
FENETRE_IP_MIN = int(os.environ.get("FENETRE_IP_MIN", "10"))      # ...par tranche de N minutes

# "auto" (défaut) : utilise l'IA locale (Ollama) si elle répond et que le modèle
# est installé, sinon l'analyse par mots-clés. Le choix est affiché au démarrage.
LLM_BACKEND = os.environ.get("LLM_BACKEND", "auto").lower()
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY")
CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "claude-haiku-5-5")
# Réflexion de Claude avant de répondre : « low » suffit pour comparer un CV à une
# offre et garde des réponses rapides et bon marché (low, medium, high).
EFFORT_CLAUDE = os.environ.get("EFFORT_CLAUDE", "low")
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "qwen2.5:3b")

ODWB_URL = "https://www.odwb.be/api/explore/v2.1/catalog/datasets/offres-d-emploi-forem/records"

COOKIE = "cvm_sid"


# ============================================================================
# Upload 100 % en mémoire
# ============================================================================
class RequeteEnMemoire(Request):
    """Par défaut, Werkzeug écrit sur disque (fichier temporaire) les fichiers
    envoyés de plus de 500 Ko. On force ici un tampon en RAM : le PDF ne
    touche jamais le disque du serveur."""

    def _get_file_stream(self, total_content_length, content_type, filename=None, content_length=None):
        return io.BytesIO()


app = Flask(__name__)
app.request_class = RequeteEnMemoire
app.config["MAX_CONTENT_LENGTH"] = MAX_CV_MO * 1024 * 1024
if TRUST_PROXY:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)


# ============================================================================
# Limites anti-surcharge (en mémoire, aucune donnée personnelle conservée
# au-delà de l'adresse IP et de l'heure, effacées après FENETRE_IP_MIN minutes)
# ============================================================================
LECTURES = threading.BoundedSemaphore(LECTURES_SIMULTANEES)
ENVOIS_PAR_IP: dict[str, list[float]] = {}
VERROU_IP = threading.Lock()


def ip_autorisee(ip: str) -> bool:
    maintenant = time.time()
    limite = maintenant - FENETRE_IP_MIN * 60
    with VERROU_IP:
        for k in [k for k, v in ENVOIS_PAR_IP.items() if not v or v[-1] < limite]:
            del ENVOIS_PAR_IP[k]  # ménage des IP inactives
        envois = [t for t in ENVOIS_PAR_IP.get(ip, []) if t >= limite]
        if len(envois) >= MAX_CV_PAR_IP:
            ENVOIS_PAR_IP[ip] = envois
            return False
        envois.append(maintenant)
        ENVOIS_PAR_IP[ip] = envois
        return True


def _nombre(valeur, mini: float, maxi: float) -> float | None:
    """Convertit une saisie en nombre borné ; None si invalide (au lieu d'une erreur 500)."""
    try:
        x = float(valeur)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) and mini <= x <= maxi else None


# ============================================================================
# Cache des sessions (RAM uniquement)
# ============================================================================
SESSIONS: dict[str, dict] = {}
VERROU = threading.Lock()


def session_courante() -> dict | None:
    sid = request.cookies.get(COOKIE)
    with VERROU:
        s = SESSIONS.get(sid) if sid else None
        if s:
            s["vu"] = time.time()
        return s


def effacer_session(sid: str | None):
    if not sid:
        return
    with VERROU:
        SESSIONS.pop(sid, None)


def nettoyeur():
    """Efface toutes les minutes les sessions inactives."""
    while True:
        limite = time.time() - SESSION_TTL_MIN * 60
        with VERROU:
            for sid in [k for k, v in SESSIONS.items() if v["vu"] < limite]:
                del SESSIONS[sid]
        time.sleep(60)


threading.Thread(target=nettoyeur, daemon=True).start()


# ============================================================================
# Accès protégé (facultatif) : un identifiant et un mot de passe communs
# ============================================================================
# Réglés par deploy/mot_de_passe.sh, qui n'enregistre dans .env qu'une empreinte du
# mot de passe. Sans ces deux réglages, le site reste ouvert à tous.
SITE_LOGIN = os.environ.get("SITE_LOGIN", "").strip()
SITE_MDP_HASH = os.environ.get("SITE_MDP_HASH", "").strip()
# Un seul des deux réglages : on protège quand même (personne n'entre) plutôt que d'ouvrir.
ACCES_PROTEGE = bool(SITE_LOGIN or SITE_MDP_HASH)
app.config["ACCES_PROTEGE"] = ACCES_PROTEGE
app.register_blueprint(carnet.bp)              # carnet de bord : seulement sur un site protégé
CONNEXION_JOURS = int(os.environ.get("CONNEXION_JOURS", "30"))
COOKIE_ACCES = "cvm_acces"
MAX_ESSAIS = 5                                 # mots de passe essayés par IP...
FENETRE_ESSAIS = 15 * 60                       # ...par quart d'heure
ESSAIS_PAR_IP: dict[str, list[float]] = {}
# Pages nécessaires avant la connexion (icônes et installation de l'appli : rien de privé)
PAGES_LIBRES = {"connexion", "static", "manifeste", "service_worker"}
# Le cookie est signé avec une clé tirée de l'empreinte : il survit aux redémarrages
# (mises à jour), et changer le mot de passe déconnecte tout le monde.
_SIGNATURE = URLSafeTimedSerializer(
    hashlib.sha256(f"cvmatcher|{SITE_LOGIN}|{SITE_MDP_HASH}".encode()).digest(), salt="acces")


def est_connecte() -> bool:
    if not (SITE_LOGIN and SITE_MDP_HASH):
        return False                           # réglage incomplet : clé de signature devinable
    try:
        return _SIGNATURE.loads(request.cookies.get(COOKIE_ACCES, ""),
                                max_age=CONNEXION_JOURS * 86400) == "ok"
    except BadData:
        return False


def _essai_autorise(ip: str) -> bool:
    """Compte l'essai AVANT de vérifier : des essais simultanés ne passent pas la limite."""
    limite = time.time() - FENETRE_ESSAIS
    with VERROU_IP:
        for k in [k for k, v in ESSAIS_PAR_IP.items() if v[-1] < limite]:
            del ESSAIS_PAR_IP[k]
        essais = [t for t in ESSAIS_PAR_IP.get(ip, []) if t >= limite]
        if len(essais) >= MAX_ESSAIS:
            return False
        ESSAIS_PAR_IP[ip] = essais + [time.time()]
        return True


def _identifiants_valides(login: str, mdp: str) -> bool:
    if not (SITE_LOGIN and SITE_MDP_HASH) or len(mdp) > 200:
        return False
    try:
        mdp_ok = check_password_hash(SITE_MDP_HASH, mdp)
    except ValueError:                         # empreinte abîmée dans .env
        print("ATTENTION : SITE_MDP_HASH illisible, relancez deploy/mot_de_passe.sh")
        return False
    return hmac.compare_digest(login.strip().lower().encode(), SITE_LOGIN.lower().encode()) and mdp_ok


@app.before_request
def verifier_acces():
    if not ACCES_PROTEGE or request.endpoint in PAGES_LIBRES or est_connecte():
        return None
    if request.path.startswith("/api/"):
        return jsonify(erreur="Vous n'êtes plus connecté : rechargez la page pour vous reconnecter."), 401
    return redirect(url_for("connexion"))


@app.route("/connexion", methods=["GET", "POST"])
def connexion():
    if not ACCES_PROTEGE or est_connecte():
        return redirect(url_for("accueil"))
    erreur, code = "", 200
    if request.method == "POST":
        ip = request.remote_addr or "?"
        if not _essai_autorise(ip):
            erreur, code = f"Trop d'essais : réessayez dans {FENETRE_ESSAIS // 60} minutes.", 429
        elif _identifiants_valides(request.form.get("login", ""), request.form.get("mdp", "")):
            with VERROU_IP:
                ESSAIS_PAR_IP.pop(ip, None)
            reponse = redirect(url_for("accueil"))
            # Lax et non Strict : sinon, en arrivant par un lien d'un autre site, il
            # faudrait se reconnecter. Les envois (POST) venus d'ailleurs restent bloqués.
            reponse.set_cookie(COOKIE_ACCES, _SIGNATURE.dumps("ok"), max_age=CONNEXION_JOURS * 86400,
                               httponly=True, secure=request.is_secure, samesite="Lax")
            return reponse
        else:
            erreur, code = "Identifiant ou mot de passe incorrect.", 401
    reponse = make_response(render_template_string(PAGE_CONNEXION, erreur=erreur), code)
    reponse.headers["Cache-Control"] = "no-store"
    return reponse


@app.route("/deconnexion", methods=["POST"])
def deconnexion():
    effacer_session(request.cookies.get(COOKIE))
    reponse = redirect(url_for("connexion"))
    reponse.delete_cookie(COOKIE)
    reponse.delete_cookie(COOKIE_ACCES)
    return reponse


PAGE_TUILES = r"""<!doctype html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CV Matcher – accueil</title>
<meta name="theme-color" content="#0B5E57">
<link rel="manifest" href="manifest.webmanifest">
<link rel="icon" type="image/png" sizes="192x192" href="static/icone-192.png">
<link rel="apple-touch-icon" href="static/apple-touch-icon.png">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="CV Matcher">
<style>
  * { box-sizing:border-box; }
  body { margin:0; background:#F6F5F1; color:#1C2430; font:16px/1.5 "Atkinson Hyperlegible",system-ui,sans-serif; }
  main { max-width:720px; margin:0 auto; padding:32px 16px; }
  h1 { font-size:1.7rem; line-height:1.2; margin:0 0 20px; }
  .tuiles { display:grid; grid-template-columns:repeat(auto-fit,minmax(260px,1fr)); gap:16px; }
  .tuile { display:block; background:#fff; border:1px solid #DDDAD2; border-radius:16px; padding:22px; color:inherit;
           text-decoration:none; }
  .tuile:hover, .tuile:focus-visible { border-color:#0B5E57; outline:2px solid #0B5E57; }
  .tuile svg { display:block; margin-bottom:10px; }
  .tuile strong { display:block; font-size:1.25rem; color:#0B5E57; }
  .petit { font-size:.85rem; color:#4A5563; margin-top:28px; }
  button { background:none; border:none; padding:8px 0; color:#0B5E57; text-decoration:underline; font:inherit; cursor:pointer; }
</style></head><body><main>
<h1>Ma recherche d'emploi</h1>
<div class="tuiles">
  <a class="tuile" href="matcher"><svg width="44" height="44" viewBox="0 0 24 24" fill="none" stroke="#0B5E57" stroke-width="1.7" stroke-linecap="round" aria-hidden="true"><circle cx="10.5" cy="10.5" r="6.5"/><path d="M15.5 15.5L21 21M8 10.5l2 2 3.5-4"/></svg>
    <strong>CV Matcher</strong>Comparer mon CV aux offres du Forem</a>
  <a class="tuile" href="carnet"><svg width="44" height="44" viewBox="0 0 24 24" fill="none" stroke="#0B5E57" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 3h13v18H6zM9 3v18M3.5 7H6M3.5 12H6M3.5 17H6M12 8h4M12 12h4"/></svg>
    <strong>Carnet de bord</strong>Noter mes démarches et les imprimer pour le Forem</a>
</div>
<p class="petit">Version {{ version }}</p>
<form method="post" action="deconnexion"><button>Se déconnecter</button></form>
</main></body></html>"""


PAGE_CONNEXION = r"""<!doctype html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CV Matcher – connexion</title>
<meta name="robots" content="noindex">
<meta name="theme-color" content="#0B5E57">
<link rel="manifest" href="manifest.webmanifest">
<link rel="icon" type="image/png" sizes="192x192" href="static/icone-192.png">
<link rel="apple-touch-icon" href="static/apple-touch-icon.png">
<style>
  * { box-sizing:border-box; }
  body { margin:0; background:#F6F5F1; color:#1C2430; font:16px/1.5 "Atkinson Hyperlegible",system-ui,sans-serif; }
  main { max-width:400px; margin:0 auto; padding:40px 16px; }
  h1 { font-size:1.6rem; margin:0 0 4px; color:#0B5E57; }
  form { background:#fff; border:1px solid #DDDAD2; border-radius:16px; padding:18px; margin-top:16px; }
  label { display:block; font-weight:700; margin-bottom:14px; }
  input { display:block; width:100%; min-height:48px; margin-top:6px; padding:0 12px; font:inherit;
          font-weight:400; border:1.5px solid #9AA6A3; border-radius:10px; }
  button { width:100%; min-height:56px; border:none; border-radius:12px; background:#0B5E57; color:#fff;
           font:inherit; font-size:1.1rem; font-weight:700; cursor:pointer; }
  .erreur { background:#FBEAE4; color:#7A2E12; border-radius:10px; padding:10px 12px; margin:0 0 14px; }
</style></head><body><main>
<h1>CV Matcher</h1>
<p style="margin:0">Accès réservé : connectez-vous pour continuer.</p>
<form method="post" action="connexion">
  {% if erreur %}<p class="erreur" role="alert">{{ erreur }}</p>{% endif %}
  <label>Identifiant<input name="login" autocomplete="username" autocapitalize="none" spellcheck="false" required autofocus></label>
  <label>Mot de passe<input name="mdp" type="password" autocomplete="current-password" required></label>
  <button type="submit">Se connecter</button>
</form>
</main></body></html>"""


# ============================================================================
# Codes postaux belges (GeoNames, chargés une fois en mémoire)
# ============================================================================
def charger_codes_postaux() -> list[dict]:
    lieux = []
    if not POSTCODES_FILE.exists():
        print(f"ATTENTION : {POSTCODES_FILE} introuvable, la recherche par code postal sera indisponible.")
        return lieux
    for ligne in POSTCODES_FILE.read_text(encoding="utf-8").splitlines():
        c = ligne.split("\t")
        if len(c) >= 11 and c[9] and c[10]:
            lieux.append({"cp": c[1], "nom": c[2], "lat": float(c[9]), "lon": float(c[10])})
    print(f"{len(lieux)} localités belges chargées.")
    return lieux


LIEUX = charger_codes_postaux()


def _normaliser(txt: str) -> str:
    import unicodedata
    txt = unicodedata.normalize("NFD", txt.lower())
    return "".join(ch for ch in txt if unicodedata.category(ch) != "Mn").strip()


def chercher_lieu(saisie: str) -> dict | None:
    """Accepte '4141', '4141 Louveigné' ou 'Louveigné'."""
    saisie = saisie.strip()
    cp = re.search(r"\b(\d{4})\b", saisie)
    if cp:
        for l in LIEUX:
            if l["cp"] == cp.group(1):
                return l
    nom = _normaliser(re.sub(r"\d", "", saisie))
    if nom:
        for l in LIEUX:
            if _normaliser(l["nom"]) == nom:
                return l
        for l in LIEUX:
            if _normaliser(l["nom"]).startswith(nom):
                return l
    return None


def distance_km(lat1, lon1, lat2, lon2) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin(math.radians(lat2 - lat1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 2 * r * math.asin(math.sqrt(a))


def lieu_le_plus_proche(lat: float, lon: float) -> dict | None:
    if not LIEUX:
        return None
    return min(LIEUX, key=lambda l: (l["lat"] - lat) ** 2 + (l["lon"] - lon) ** 2)


# ============================================================================
# Offres du Forem (open data ODWB)
# ============================================================================
# Pour ne pas dépasser le quota gratuit de l'API (erreur 429), on télécharge
# TOUTES les offres en un seul appel ("export") quelques fois par jour, et on
# filtre ensuite localement. Les offres sont des données publiques, pas des
# données personnelles : on peut les garder dans un fichier.
ODWB_EXPORT_URL = ODWB_URL.rsplit("/records", 1)[0] + "/exports/json"
ODWB_APIKEY = os.environ.get("ODWB_APIKEY")  # facultatif : compte gratuit odwb.be = quota plus large
OFFRES_FICHIER = Path(os.environ.get("OFFRES_FICHIER", BASE_DIR / "offres_cache.json"))
OFFRES_MAJ_HEURES = float(os.environ.get("OFFRES_MAJ_HEURES", "6"))
# Heure fixe (0 à 23, heure locale) du téléchargement quotidien. Le site ODWB limite
# le nombre de téléchargements par jour, pour tout le monde : tôt le matin, le quota
# n'est pas encore entamé et les offres de la veille sont là avant les visiteurs.
# Vide = toutes les OFFRES_MAJ_HEURES heures, comme avant.
OFFRES_MAJ_HEURE = os.environ.get("OFFRES_MAJ_HEURE", "5").strip()
# Badge « Nouveau » : offre publiée aujourd'hui ou dans les N-1 jours précédents.
OFFRES_NOUVELLES_JOURS = int(os.environ.get("OFFRES_NOUVELLES_JOURS", "2"))


def est_nouvelle(publiee: str) -> bool:
    from datetime import date, timedelta
    try:
        return date.fromisoformat(publiee) > date.today() - timedelta(days=OFFRES_NOUVELLES_JOURS)
    except ValueError:
        return False

OFFRES: list[dict] = []
OFFRES_MAJ: float = 0.0


def _convertir(rec: dict) -> dict | None:
    titre = rec.get("titreoffre")
    if not titre:
        return None

    def _txt(champ):
        v = rec.get(champ)
        return ", ".join(str(x) for x in v) if isinstance(v, list) else (str(v) if v else "")

    # Une offre peut avoir plusieurs lieux de travail : on garde chaque point
    # avec le nom de sa localité (les deux listes du Forem sont dans le même ordre).
    points = rec.get("lieuxtravailgeo") or []
    if isinstance(points, dict):
        points = [points]
    noms = rec.get("lieuxtravaillocalite") or []
    if not isinstance(noms, list):
        noms = [noms]
    geo = []
    for k, g in enumerate(points):
        if isinstance(g, dict) and g.get("lat") is not None and g.get("lon") is not None:
            nom = str(noms[k]) if len(noms) == len(points) else ""
            geo.append((float(g["lat"]), float(g["lon"]), nom))
    if not geo:
        return None  # sans localisation, impossible de filtrer par distance

    description = " | ".join(x for x in [
        _txt("metier"), _txt("secteurs"), _txt("typecontrat"), _txt("regimetravail"),
        _txt("niveauxetudes"), _txt("langues"), _txt("experiencerequise"),
        _txt("descriptionoffre"),
    ] if x)
    return {
        "titre": titre,
        "metier": _txt("metier"),
        "lieu": _txt("lieuxtravaillocalite"),
        "geo": geo,
        "contrat": _txt("typecontrat"),
        "employeur": _txt("nomemployeur"),
        "lien": rec.get("url"),
        "numero": str(rec.get("numerooffreforem") or ""),
        "reference": str(rec.get("referenceexterne") or ""),
        "description": description[:4000],
        "langues": _txt("langues"),
        "etudes": _txt("niveauxetudes"),
        "experience": _txt("experiencerequise"),
        "regime": _txt("regimetravail"),
        "publiee": str(rec.get("datedebutdiffusion") or "")[:10],     # AAAA-MM-JJ
    }


def _lire_offres(fichier: Path) -> list[dict]:
    """Offres utilisables du fichier ; une fiche mal formée est ignorée, pas les autres."""
    brut = json.loads(fichier.read_text(encoding="utf-8"))
    if not isinstance(brut, list):
        raise ValueError("le fichier ne contient pas une liste d'offres")
    offres = []
    for rec in brut:
        try:
            o = _convertir(rec)
        except (AttributeError, TypeError, ValueError):
            continue
        if o:
            offres.append(o)
    return offres


def _charger_fichier_offres():
    global OFFRES, OFFRES_MAJ
    if OFFRES_FICHIER.exists():
        try:
            OFFRES = _lire_offres(OFFRES_FICHIER)
        except (OSError, ValueError) as exc:       # coupure de courant pendant l'écriture...
            print(f"{OFFRES_FICHIER.name} illisible ({exc}) : les offres vont être retéléchargées.")
            return
        OFFRES_MAJ = OFFRES_FICHIER.stat().st_mtime
        print(f"{len(OFFRES)} offres chargées depuis {OFFRES_FICHIER.name} "
              f"(mise à jour : {time.strftime('%d/%m %H:%M', time.localtime(OFFRES_MAJ))})")


def telecharger_offres() -> bool:
    """Télécharge l'export complet. En cas d'échec (quota, réseau, export vide ou
    tronqué), on garde les offres déjà en mémoire et leur fichier."""
    global OFFRES, OFFRES_MAJ
    headers = {"Authorization": f"Apikey {ODWB_APIKEY}"} if ODWB_APIKEY else {}
    temporaire = OFFRES_FICHIER.with_suffix(".tmp")
    try:
        print("Téléchargement des offres du Forem (export complet)...")
        with requests.get(ODWB_EXPORT_URL, headers=headers, stream=True, timeout=(15, 300)) as r:
            if r.status_code == 429:
                print("Quota ODWB atteint (429) : on garde les offres actuelles, nouvel essai plus tard.")
                return False
            r.raise_for_status()
            with open(temporaire, "wb") as f:
                for bloc in r.iter_content(1024 * 256):
                    f.write(bloc)
                f.flush()
                os.fsync(f.fileno())    # sur le disque avant de remplacer l'ancien fichier
        offres = _lire_offres(temporaire)
        if not offres or len(offres) < len(OFFRES) / 10:
            raise ValueError(f"export anormal ({len(offres)} offres, {len(OFFRES)} auparavant)")
        temporaire.replace(OFFRES_FICHIER)
        OFFRES, OFFRES_MAJ = offres, time.time()
        print(f"{len(OFFRES)} offres téléchargées.")
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"Échec du téléchargement des offres : {exc}")
        temporaire.unlink(missing_ok=True)
        return False


def derniere_echeance(maintenant: float) -> float:
    """Dernier passage de l'heure fixe OFFRES_MAJ_HEURE (aujourd'hui ou hier)."""
    from datetime import datetime, timedelta
    h = min(23, max(0, int(OFFRES_MAJ_HEURE)))
    now = datetime.fromtimestamp(maintenant)
    echeance = now.replace(hour=h, minute=0, second=0, microsecond=0)
    if echeance > now:
        echeance -= timedelta(days=1)
    return echeance.timestamp()


def offres_a_mettre_a_jour(maintenant: float) -> bool:
    if not OFFRES_MAJ or not OFFRES:
        return True
    if OFFRES_MAJ_HEURE.isdigit():
        return OFFRES_MAJ < derniere_echeance(maintenant)
    return (maintenant - OFFRES_MAJ) / 3600 >= OFFRES_MAJ_HEURES


def mise_a_jour_offres_en_boucle():
    _charger_fichier_offres()
    while True:
        if offres_a_mettre_a_jour(time.time()):
            ok = telecharger_offres()
            time.sleep(60 if ok else 30 * 60)  # en cas d'échec : réessai dans 30 min
        else:
            time.sleep(10 * 60)


threading.Thread(target=mise_a_jour_offres_en_boucle, daemon=True).start()


def texte_synchro() -> str:
    if not OFFRES_MAJ:
        return "Offres en cours de chargement…"
    quand = time.strftime("%d/%m/%Y à %H:%M", time.localtime(OFFRES_MAJ))
    nb = f"{len(OFFRES):,}".replace(",", " ")
    return f"{nb} offres · dernière mise à jour le {quand}"


def recuperer_offres(lat: float, lon: float, rayon_km: int, mots_cles: str = "") -> list[dict]:
    if not OFFRES:
        raise RuntimeError("Les offres ne sont pas encore chargées.")
    mots = [_normaliser(m) for m in mots_cles.split() if m.strip()]
    resultat = []
    for o in OFFRES:
        km, pos = min((distance_km(lat, lon, g[0], g[1]), g) for g in o["geo"])
        if km > rayon_km:
            continue
        if mots:
            texte = _normaliser(o["titre"] + " " + o["description"])
            if not all(m in texte for m in mots):
                continue
        copie = {k: v for k, v in o.items() if k != "geo"}
        # On affiche la localité qui a servi au calcul de distance, pas la première de la liste
        autres = len(o["geo"]) - 1
        if pos[2]:
            copie["lieu"] = pos[2] + (f" (+ {autres} autre{'s' if autres > 1 else ''} lieu{'x' if autres > 1 else ''})"
                                      if autres else "")
        copie["km"] = round(km)
        copie["pos"] = [round(pos[0], 4), round(pos[1], 4)]  # lieu de travail, pour la carte
        resultat.append(copie)
    return resultat


# ============================================================================
# Classement local (TF-IDF)
# ============================================================================
# Mots qui ne disent rien du métier : grammaire, rubriques de CV, qualités
# passe-partout, mots d'annonce. Ils créaient des points communs avec
# n'importe quelle offre (faux positifs).
MOTS_VIDES = set("""
au aux avec ce ces cet cette dans de des du elle en et eux il ils je la le les leur leurs lui ma mais me
mes moi mon ne nos notre nous on ou par pas pour qu que qui sa se ses son sur ta te tes toi ton tu un une
vos votre vous ete etre meme avoir fait est sont ont tout tous toute toutes plus tres bien aussi ainsi dont
cdi cdd temps plein partiel heures semaine mois ans annee annees janvier fevrier mars avril mai juin juillet
aout septembre octobre novembre decembre aujourd hui depuis present actuel
curriculum vitae profil experience experiences professionnelle professionnelles professionnel formation
formations competence competences langue langues loisir loisirs interet interets centres information
informations personnelle personnelles coordonnee coordonnees contact adresse telephone mail email gsm
date naissance nationalite belge belgique etat civil celibataire marie permis references disponible
disponibilite immediate niveau notions bonne bonnes tres connaissance connaissances maitrise
rigoureux rigoureuse dynamique motive motivee motivation serieux serieuse autonome autonomie polyvalent
polyvalente ponctuel ponctuelle organise organisee sens esprit equipe travail travailler capacite
capacites qualite qualites aptitude aptitudes souriant souriante flexible flexibilite responsable
responsabilite responsabilites communication relationnel relationnelle ecoute curieux curieuse
societe entreprise emploi poste offre candidat candidate candidature recherche recherchons
mission missions tache taches fonction fonctions secteur secteurs regime contrat salaire avantages
wallonie bruxelles liege namur charleroi mons verviers
""".split())

RACINE = 7  # on ne garde que le début des mots : « électricien » ≈ « électricité » (electri)


def _racines(texte: str) -> list[str]:
    mots = re.findall(r"[a-z]{3,}", _sans_accents(texte))
    return [m[:RACINE] for m in mots if m not in MOTS_VIDES]


def nettoyer_cv(cv_texte: str) -> str:
    """Retire du CV ce qui n'est pas du métier : e-mails, liens, téléphones,
    adresses, dates. Le texte complet reste utilisé pour les exigences."""
    t = re.sub(r"\S+@\S+|https?://\S+|www\.\S+", " ", cv_texte)
    t = re.sub(r"(\+?\d[\d ./-]{7,}\d)", " ", t)                       # téléphones, périodes de dates
    t = re.sub(r"^\s*(?:B-)?(\d{4})\s+([A-ZÉÈ][\w' -]{1,30})\s*$",                # « 4141 Louveigné »,
               lambda m: " " if _cp_valide(m[1], m[2]) else m[0], t, flags=re.M)   # pas « 2019 Technicien »
    t = re.sub(r"^\s*(rue|avenue|av\.|chauss[ée]e|place|chemin|boulevard|bd|clos|all[ée]e|route|quai)\b.*$",
               " ", t, flags=re.M | re.I)                               # lignes d'adresse
    return t


def _vectoriseur() -> TfidfVectorizer:
    return TfidfVectorizer(tokenizer=_racines, preprocessor=None, lowercase=False,
                           token_pattern=None, sublinear_tf=True)


def classer(cv_texte: str, offres: list[dict], limite: int = 30) -> list[dict]:
    """Pourcentage de correspondance, combinaison de trois mesures :
       - MÉTIER (50 %) : le titre et le métier de l'offre se retrouvent-ils dans le CV ?
       - VOCABULAIRE (25 %) : proximité de l'ensemble du texte de l'offre et du CV ;
       - EXIGENCES (25 %) : part des exigences de l'offre présentes dans le CV,
         les compétences techniques comptant plus que les exigences génériques
         (permis B, langues, Excel, diplôme...).
    Si le métier n'a aucun point commun avec le CV, le score est plafonné à 30 %.
    C'est une estimation indicative, pas une note officielle."""
    if not offres:
        return []
    cv_propre = nettoyer_cv(cv_texte)
    vect = _vectoriseur()
    textes_metier = [o["titre"] + " " + o.get("metier", "") for o in offres]
    textes_complets = [o["titre"] + " " + o["description"] for o in offres]
    vect.fit([cv_propre] + textes_complets)
    v_cv = vect.transform([cv_propre])
    sim_metier = cosine_similarity(v_cv, vect.transform(textes_metier)).ravel()
    sim_texte = cosine_similarity(v_cv, vect.transform(textes_complets)).ravel()
    racines_cv = set(_racines(cv_propre))

    for i, (o, sm, st) in enumerate(zip(offres, sim_metier, sim_texte)):
        metier = min(1.0, float(sm) / (SCORE_REF * 1.5))
        texte = min(1.0, float(st) / SCORE_REF)
        mc = analyser_mots_cles(cv_texte, o)
        poids_total = sum(POIDS.get(x, 1.0) for x in mc["colle"] + mc["manque"])
        if poids_total:
            exig = sum(POIDS.get(x, 1.0) for x in mc["colle"]) / poids_total
            pct = 0.5 * metier + 0.25 * texte + 0.25 * exig
        else:
            pct = 0.65 * metier + 0.35 * texte
        communs_metier = racines_cv & set(_racines(textes_metier[i]))
        if not communs_metier:
            pct = min(pct, 0.30)
        o["pct"] = max(1, min(99, round(pct * 100)))
        o["niveau"] = 3 if o["pct"] >= 60 else 2 if o["pct"] >= 35 else 1
        o["pourquoi"] = _expliquer(racines_cv, o, mc)
    return sorted(offres, key=lambda o: o["pct"], reverse=True)[:limite]


def _expliquer(racines_cv: set, offre: dict, mc: dict) -> str:
    """Les mots de l'offre retrouvés dans le CV, sous leur forme lisible."""
    vus, mots = set(), []
    for mot in re.findall(r"[A-Za-zÀ-ÿ]{3,}", offre["titre"] + " " + offre["description"]):
        r = _sans_accents(mot)[:RACINE]
        if _sans_accents(mot) in MOTS_VIDES or r in vus or r not in racines_cv:
            continue
        vus.add(r)
        mots.append(mot.lower())
    morceaux = []
    if mots:
        morceaux.append("Mots en commun : " + ", ".join(mots[:6]))
    if mc["colle"]:
        morceaux.append("exigences présentes : " + ", ".join(mc["colle"][:4]))
    if mc["manque"]:
        morceaux.append("absentes : " + ", ".join(mc["manque"][:3]))
    return " · ".join(morceaux) or "Peu de points communs avec votre CV."


# ============================================================================
# Analyse détaillée par mots-clés (sans IA, instantanée)
# ============================================================================
# (libellé affiché, motifs recherchés dans le texte sans accents ni majuscules)
EXIGENCES = [
    ("Permis C (poids lourd)", [r"permis c\b", r"permis ce\b", r"poids lourds?"]),
    ("Permis D (bus)", [r"permis d\b"]),
    ("Permis B", [r"permis b\b", r"permis de conduire"]),
    ("Permis cariste", [r"cariste", r"chariot elevateur", r"elevateur a fourche"]),
    ("VCA (sécurité)", [r"\bvca\b"]),
    ("BA4 / BA5 (habilitation électrique)", [r"\bba ?4\b", r"\bba ?5\b", r"habilitation electrique"]),
    ("Électricité", [r"electricit", r"electricien"]),
    ("Électronique", [r"electroni"]),
    ("Automates (PLC)", [r"\bplc\b", r"automate", r"\bs7\b", r"tia portal"]),
    ("Mécanique", [r"mecani"]),
    ("Hydraulique / pneumatique", [r"hydrauli", r"pneumati"]),
    ("Soudure", [r"soudure", r"soudeur", r"souder"]),
    ("Maintenance", [r"maintenance", r"depannage", r"entretien technique"]),
    ("Informatique / réseaux", [r"informati", r"reseaux? informatique", r"\bcisco\b", r"\btcp"]),
    ("Excel / bureautique", [r"\bexcel\b", r"bureautique", r"\bms office\b", r"\bword\b"]),
    ("SAP", [r"\bsap\b"]),
    ("DAO / CAO (AutoCAD...)", [r"autocad", r"\bdao\b", r"\bcao\b", r"solidworks"]),
    ("Encadrement d'équipe", [r"chef d.?equipe", r"encadrement", r"responsable d.?equipe", r"management d.?equipe"]),
    ("Accueil / service client", [r"service client", r"accueil (de la |des )?client", r"relation client",
                                  r"\bhote(sse)? d.?accueil"]),
    # « service après-vente » ne veut pas dire « vente »
    ("Vente", [r"(?<!apres[- ])(?<!apres)\bvente\b", r"\bvendeu(r|se)",
               r"(?<!centre )(?<!centres )\bcommercia(l|le|ux)\b"]),
    ("Comptabilité", [r"comptab"]),
    ("Néerlandais", [r"neerlandais", r"flamand"]),
    ("Anglais", [r"anglais"]),
    ("Allemand", [r"allemand"]),
    ("Bachelier / graduat", [r"bachelier", r"bachelor", r"graduat"]),
    ("Master / ingénieur", [r"\bmaster\b", r"ingenieur"]),
    ("CESS (secondaire supérieur)", [r"\bcess\b", r"secondaire superieur"]),
]

# Poids dans le pourcentage : les exigences génériques (que presque tout le
# monde a ou que presque toutes les offres citent) comptent peu.
POIDS = {
    "Permis B": 0.3, "Excel / bureautique": 0.3, "Accueil / service client": 0.5,
    "Anglais": 0.4, "Néerlandais": 0.5, "Allemand": 0.5,
    "CESS (secondaire supérieur)": 0.3, "Bachelier / graduat": 0.5, "Master / ingénieur": 0.6,
}
LANGUES = {"Néerlandais", "Anglais", "Allemand"}
# « notions d'anglais », « néerlandais : débutant »... ne valent pas une maîtrise
FAIBLE = r"(notions?|debutant|scolaire|elementaire|base|basique|a1|a2|faible|peu)"

CONDITIONS = [
    ("Travail de nuit", [r"\bnuit\b"]),
    ("Travail le week-end", [r"week.?end", r"samedi", r"dimanche"]),
    ("Travail en pauses / équipes", [r"en pauses?", r"\b[23] ?x ?8\b", r"feu continu", r"horaires? variables?"]),
    ("Déplacements", [r"deplacements?", r"itinerant", r"chez les clients"]),
]


def _sans_accents(txt: str) -> str:
    import unicodedata
    txt = unicodedata.normalize("NFD", (txt or "").lower())
    return "".join(ch for ch in txt if unicodedata.category(ch) != "Mn")


def _trouve(motifs: list[str], texte: str) -> bool:
    return any(re.search(m, texte) for m in motifs)


def _dans_cv(libelle: str, motifs: list[str], cv: str) -> bool:
    if libelle not in LANGUES:
        return _trouve(motifs, cv)
    # Langue : présente ET pas accompagnée d'un niveau faible juste avant ou après
    for m in motifs:
        for t in re.finditer(m, cv):
            autour = cv[max(0, t.start() - 25): t.end() + 25]
            if not re.search(r"\b" + FAIBLE + r"\b", autour):
                return True
    return False


# Le jeu de données ouvert du Forem ne contient PAS le texte de l'annonce (missions,
# profil demandé) : seulement le titre, le métier, le contrat... Sans lui, l'IA devinait
# des exigences. On lit donc l'annonce complète sur le site du Forem, au moment de
# l'analyse ou de la lettre (une requête par offre, seul le numéro de l'offre est envoyé).
FOREM_DETAIL_URL = "https://www.leforem.be/recherche-offres/api/Diffusion/DetailOffre/{}"
DETAILS_TTL = 6 * 3600
_DETAILS: dict[str, tuple[float, dict]] = {}
CIVILITES = {"mme": "Madame", "mme.": "Madame", "madame": "Madame", "mevr.": "Madame", "mevrouw": "Madame",
             "m.": "Monsieur", "mr": "Monsieur", "mr.": "Monsieur", "monsieur": "Monsieur", "dhr.": "Monsieur"}
_DETAILS_VERROU = threading.Lock()


def _html_en_texte(h: str) -> str:
    t = re.sub(r"(?i)<li[^>]*>", "\n- ", h or "")
    t = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</div>", "\n", t)
    t = html.unescape(re.sub(r"<[^>]+>", " ", t)).replace("\xa0", " ")
    t = re.sub(r"[ \t]+", " ", t)
    return re.sub(r"\s*\n\s*", "\n", t).strip()


def _libelles(v) -> list[str]:
    if isinstance(v, str):
        return [v] if v.strip() else []
    if isinstance(v, dict):
        lib = v.get("libelle") or v.get("label") or v.get("nom") or ""
        niv = v.get("experience") or v.get("niveau") or ""
        return [f"{lib} ({niv})" if lib and niv else lib] if lib else []
    if isinstance(v, list):
        return [x for e in v for x in _libelles(e)]
    return []


def _modalites(h: dict) -> dict:
    """« Modalités de candidature » du Forem : lien, e-mail, téléphone, personne de contact."""
    if not isinstance(h, dict):
        return {}
    m = {}
    lien = str(h.get("webAddress") or "").strip()
    if re.fullmatch(r"https?://[^\s<>\"']+", lien):
        m["lien"] = lien
    email = str(h.get("email") or "").strip()
    if RE_EMAIL.fullmatch(email):
        m["email"] = email
    tel = str(h.get("telephone") or "").strip()
    if re.fullmatch(r"\+?[\d ./()-]{8,20}", tel):
        m["tel"] = tel
    contact = re.sub(r"\s+", " ", str(h.get("formattedName") or "")).strip()
    if contact and len(contact) <= 60 and not re.search(r"[<>@]|\d", contact):
        if contact.isupper():
            contact = contact.title()
        contact = re.sub(r"(?i)\bresources\s+humaines\b", "ressources humaines", contact)
        civ = CIVILITES.get(str(h.get("personNameAffix") or "").strip().lower())
        if civ and not contact.lower().startswith(("mme", "madame", "m.", "monsieur", "mr")):
            contact = f"{civ} {contact}"
        m["contact"] = contact
    adr = h.get("postalAddress") or {}
    if isinstance(adr, dict):
        rue = ", ".join(str(x).strip() for x in (adr.get("adresse") or []) if str(x).strip())
        loc = " ".join(str(x).strip() for x in (adr.get("codePostal"), adr.get("municipalite")) if x and str(x).strip())
        if rue and loc:                                     # un code postal seul ne sert à rien
            m["adresse"] = f"{rue}\n{loc}"
    return m


def _detail_vide() -> dict:
    return {"texte": "", "postuler": {}}


def detail_forem(offre: dict) -> dict:
    """Missions, profil demandé et modalités de candidature, lus sur le site du Forem."""
    num = (offre.get("numero") or "").strip()
    if not num.isdigit():
        return _detail_vide()
    with _DETAILS_VERROU:
        en_cache = _DETAILS.get(num)
    if en_cache and time.time() - en_cache[0] < DETAILS_TTL:
        return en_cache[1]
    try:
        r = requests.get(FOREM_DETAIL_URL.format(num), timeout=8,
                         headers={"Accept": "application/json", "User-Agent": "CVMatcher"})
        r.raise_for_status()
        d = r.json()
    except Exception as exc:  # noqa: BLE001 — sans détail, on garde les données ouvertes
        print(f"Détail de l'offre {num} indisponible : {exc}")
        return _detail_vide()
    morceaux = []
    for titre, valeur in (("Missions", _html_en_texte(d.get("descriptionJob") or "")),
                          ("Profil demandé", _html_en_texte(d.get("commentaireGeneral") or "")),
                          ("Compétences", ", ".join(_libelles(d.get("competencies")))),
                          ("Certifications", ", ".join(_libelles(d.get("certifications")))),
                          ("Permis", d.get("permisConduireSimplified") or ", ".join(_libelles(d.get("permisConduire")))),
                          ("Expérience", ", ".join(_libelles(d.get("experience")))),
                          ("Études", ", ".join(_libelles(d.get("niveauxEtudes")) + _libelles(d.get("domainesEtudes")))),
                          ("Langues", ", ".join(_libelles(d.get("langues"))))):
        if valeur and str(valeur).strip():
            morceaux.append(f"{titre} : {str(valeur).strip()}")
    detail = {"texte": "\n".join(morceaux)[:3000], "postuler": _modalites(d.get("howToApply"))}
    with _DETAILS_VERROU:
        if len(_DETAILS) > 500:
            for cle in sorted(_DETAILS, key=lambda k: _DETAILS[k][0])[:100]:
                del _DETAILS[cle]
        _DETAILS[num] = (time.time(), detail)
    return detail


def offre_complete(offre: dict) -> dict:
    """L'offre avec le texte de l'annonce en tête de sa description."""
    detail = detail_forem(offre)
    if not detail["texte"]:
        return {**offre, "postuler": detail["postuler"]}
    return {**offre, "description": detail["texte"] + "\n" + offre.get("description", ""),
            "detail": True, "postuler": detail["postuler"]}


# Mots de liaison des phrases de l'IA (« certificat VCA », « maîtrise de SAP ») : ignorés
MOTS_GENERIQUES = {m[:RACINE] for m in ("certificat", "certification", "diplome", "attestation", "brevet",
                                        "maitrise", "savoir", "connaitre", "pratique", "utilisation",
                                        "domaine", "realisation", "gestion", "base", "bases")}


def _verifiable(phrase: str, texte: str, part: float) -> bool:
    """La phrase de l'IA s'appuie-t-elle sur le texte ? (part des mots utiles retrouvés)"""
    racines = set(_racines(phrase)) - MOTS_GENERIQUES
    if not racines:
        return True
    connues = set(_racines(texte))
    return sum(r in connues for r in racines) / len(racines) >= part


def analyser_mots_cles(cv_texte: str, offre: dict) -> dict:
    cv = _sans_accents(cv_texte)
    texte_offre = _sans_accents(" ".join(
        offre.get(k, "") for k in ("titre", "description", "langues", "etudes", "regime")))

    colle, manque = [], []
    for libelle, motifs in EXIGENCES:
        if _trouve(motifs, texte_offre):
            (colle if _dans_cv(libelle, motifs, cv) else manque).append(libelle)

    note = [libelle for libelle, motifs in CONDITIONS if _trouve(motifs, texte_offre)]
    if offre.get("experience"):
        note.append(f"Expérience demandée : {offre['experience']}")
    if offre.get("etudes"):
        note.append(f"Niveau d'études : {offre['etudes']}")

    if manque:
        conseil = (f"Si vous avez « {manque[0]} » ou une expérience proche, indiquez-le clairement "
                   "dans votre CV ou votre lettre : il n'apparaît pas dans le CV analysé.")
    elif colle:
        conseil = f"Votre profil couvre les exigences repérées : mettez « {colle[0]} » en avant dès le début de votre lettre."
    else:
        conseil = "Cette offre donne peu d'exigences détaillées : lisez l'annonce complète sur le site du Forem."

    return {"colle": colle[:6], "manque": manque[:5], "note": note[:5], "conseil": conseil}


# ============================================================================
# Analyse détaillée par modèle de langage (optionnelle)
# ============================================================================
PROMPT = """Tu es conseiller emploi en Belgique. Compare ce CV à cette offre d'emploi.

CV :
---
{cv}
---

Offre :
Titre : {titre}
Lieu : {lieu}
Détails : {description}

Réponds UNIQUEMENT par un objet JSON, sans texte autour :
{{"colle": ["2 à 4 points RÉELLEMENT présents dans le CV et utiles pour cette offre"],
  "manque": ["0 à 3 exigences ÉCRITES dans l'offre ci-dessus et absentes du CV"],
  "conseil": "une phrase concrète pour la candidature"}}
N'invente aucune exigence : si l'offre ne demande rien d'autre que ce que le CV contient,
laisse "manque" vide. Ne cite jamais le nom, l'adresse ou les coordonnées de la personne."""


_CLAUDE = None


def _client_claude():
    """Client de l'API Claude, créé au premier usage (la clé vient du .env)."""
    global _CLAUDE
    if _CLAUDE is None:
        import anthropic
        if not ANTHROPIC_API_KEY:
            raise RuntimeError("ANTHROPIC_API_KEY non défini")
        _CLAUDE = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY, timeout=120, max_retries=2)
    return _CLAUDE


def _demande_claude(prompt: str, longueur: int) -> dict:
    # max_tokens compte aussi la réflexion du modèle : on laisse de la marge, seul
    # ce qui est réellement produit est facturé.
    return {"model": CLAUDE_MODEL, "max_tokens": max(4000, longueur * 4),
            "output_config": {"effort": EFFORT_CLAUDE},
            "messages": [{"role": "user", "content": prompt}]}


def _flux_claude(prompt: str, longueur: int):
    """Morceaux de texte écrits par Claude, dès qu'ils arrivent."""
    with _client_claude().messages.stream(**_demande_claude(prompt, longueur)) as flux:
        yield from flux.text_stream
        if flux.get_final_message().stop_reason == "refusal":
            raise RuntimeError("demande refusée par Claude")


def appeler_llm(prompt: str, en_json: bool = True, longueur: int = 250,
                temperature: float = 0.2, contexte: int = 2048) -> str:
    """en_json : réponse JSON (analyse) ou texte libre (lettre).
    longueur : nombre de « mots » (tokens) maximum de la réponse."""
    if MOTEUR == "claude":
        reponse = _client_claude().messages.create(**_demande_claude(prompt, longueur))
        if reponse.stop_reason == "refusal":
            raise RuntimeError("demande refusée par Claude")
        return "".join(b.text for b in reponse.content if b.type == "text")
    demande = {"model": OLLAMA_MODEL, "prompt": prompt, "stream": False,
               "keep_alive": "30m",                     # garde le modèle chargé entre deux analyses
               "options": _options_ollama(temperature, longueur, contexte)}
    if en_json:
        demande["format"] = "json"
    r = requests.post(f"{OLLAMA_URL}/api/generate", json=demande, timeout=OLLAMA_TIMEOUT)
    r.raise_for_status()
    return r.json().get("response", "")


# Un petit serveur (Raspberry Pi) lit lentement : on envoie au modèle local un
# CV allégé (sans coordonnées ni rubriques) plutôt que le document entier.
OLLAMA_CV_CARACTERES = int(os.environ.get("OLLAMA_CV_CARACTERES", "1800"))
OLLAMA_TIMEOUT = int(os.environ.get("OLLAMA_TIMEOUT", "600"))
# Cœurs donnés au modèle local. Par défaut on en laisse un libre, pour que le site
# et le système restent réactifs pendant que l'IA écrit (Raspberry Pi : 3 sur 4).
# 0 = laisser Ollama décider (il prend tous les cœurs).
OLLAMA_THREADS = int(os.environ.get("OLLAMA_THREADS", str(max(1, (os.cpu_count() or 2) - 1))))


def _options_ollama(temperature: float, longueur: int, contexte: int) -> dict:
    options = {"temperature": temperature,
               "num_predict": longueur,                 # réponse courte = beaucoup plus rapide
               "num_ctx": contexte}
    if OLLAMA_THREADS > 0:
        options["num_thread"] = OLLAMA_THREADS
    return options


def cv_pour_llm(cv_texte: str) -> str:
    if MOTEUR == "claude":
        # Les coordonnées (e-mail, téléphone, adresse) restent sur le serveur :
        # l'en-tête de la lettre est rempli ici, Claude n'en a pas besoin.
        propre = nettoyer_cv(RE_TEL.sub(" ", retirer_adresse(cv_texte)))
        return re.sub(r"\n\s*\n+", "\n", propre).strip()[:6000]
    texte = re.sub(r"\s+", " ", nettoyer_cv(cv_texte)).strip()
    cv = _sans_accents(cv_texte)
    acquis = [libelle for libelle, motifs in EXIGENCES if _dans_cv(libelle, motifs, cv)]
    entete = ("Compétences repérées : " + ", ".join(acquis) + "\n") if acquis else ""
    return entete + texte[:OLLAMA_CV_CARACTERES]


def detecter_moteur() -> str:
    """Décide au démarrage quel moteur sert au bouton « Analyser cette offre »."""
    voulu = LLM_BACKEND
    if voulu == "claude":
        if ANTHROPIC_API_KEY:
            return "claude"
        print("  !! LLM_BACKEND=claude mais ANTHROPIC_API_KEY absente -> mots-clés")
        return "motscles"
    if voulu in ("auto", "ollama"):
        try:
            noms = [m.get("name", "") for m in
                    requests.get(f"{OLLAMA_URL}/api/tags", timeout=3).json().get("models", [])]
        except Exception:  # noqa: BLE001
            print(f"  !! Ollama ne répond pas sur {OLLAMA_URL} (sudo systemctl start ollama ?)")
            return "motscles"
        if not any(n == OLLAMA_MODEL or n.split(":")[0] == OLLAMA_MODEL for n in noms):
            print(f"  !! Modèle {OLLAMA_MODEL} non installé (ollama pull {OLLAMA_MODEL}). "
                  f"Modèles présents : {', '.join(noms) or 'aucun'}")
            return "motscles"
        return "ollama"
    return "motscles"


def analyser_offre(cv_texte: str, offre: dict) -> dict:
    offre = offre_complete(offre)
    postuler = dict(offre.get("postuler") or {})
    if postuler.get("email"):
        postuler["objet"] = f"Candidature : {' '.join(offre['titre'].split())}" + (
            f" (offre Le Forem n° {offre['numero']})" if offre.get("numero") else "")
    return {**_analyser(cv_texte, offre), "postuler": postuler}


def _phrases(v) -> list[str]:
    """Liste de phrases de l'IA, même si elle a répondu une phrase seule ou rien."""
    return [x.strip() for x in (v if isinstance(v, list) else [v]) if isinstance(x, str) and x.strip()]


def _analyser(cv_texte: str, offre: dict) -> dict:
    mc = analyser_mots_cles(cv_texte, offre)
    if not offre.get("detail"):
        mc["note"] = ["Texte de l'annonce indisponible : analyse sur le titre et le métier seulement"] + mc["note"]
    if MOTEUR not in ("ollama", "claude"):
        return mc
    try:
        texte = appeler_llm(PROMPT.format(cv=cv_pour_llm(cv_texte), titre=offre["titre"],
                                          lieu=offre["lieu"], description=offre["description"][:2000]))
        texte = texte.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        try:
            data = json.loads(texte)
        except json.JSONDecodeError:
            m = re.search(r"\{.*\}", texte, re.S)
            data = json.loads(m.group(0)) if m else {}
        if not isinstance(data, dict) or not {"colle", "manque", "conseil"} & data.keys():
            raise ValueError("réponse de forme inattendue")
    except Exception as exc:  # noqa: BLE001 — l'IA en panne ne doit pas bloquer la personne
        print(f"Erreur IA ({MOTEUR}) : {exc} -> analyse par mots-clés")
        mc["note"] = ["Analyse IA indisponible, résultat par mots-clés"] + mc["note"]
        return mc
    # L'IA rédige ; la grille de mots-clés complète ce qu'elle aurait oublié
    # Le petit modèle local invente parfois : on écarte ce qui ne se retrouve pas dans
    # le CV (« ce qui colle ») ou dans le texte de l'offre (« demandé, absent »).
    # Pas pour Claude : il reformule (« réparation de pannes » -> « dépannage »), et ce
    # contrôle mot à mot supprimait des remarques justes.
    verifier = _verifiable if MOTEUR == "ollama" else (lambda *_: True)
    texte_offre = " ".join(offre.get(k, "") for k in ("titre", "metier", "description"))
    colle = [x for x in _phrases(data.get("colle")) if verifier(x, cv_texte, 0.5)][:4] or mc["colle"]
    manque = [x for x in _phrases(data.get("manque")) if verifier(x, texte_offre, 0.6)][:3]
    for x in mc["manque"]:
        if len(manque) < 4 and not any(_sans_accents(x.split()[0]) in _sans_accents(m) for m in manque):
            manque.append(x)
    return {"colle": colle, "manque": manque, "note": mc["note"],
            "conseil": " ".join(_phrases(data.get("conseil"))) or mc["conseil"]}


# ============================================================================
# Lettre de motivation (à la demande, après l'analyse d'une offre)
# ============================================================================
# Les coordonnées ne passent jamais par l'IA : elles sont lues dans le CV ici même
# (sans IA) et placées dans l'en-tête. Ce qui n'est pas trouvé reste [entre crochets].
MAX_LETTRES_PAR_SESSION = int(os.environ.get("MAX_LETTRES", "5"))
MAX_RESUMES_PAR_SESSION = int(os.environ.get("MAX_RESUMES", "15"))
MOIS = ("janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
        "septembre", "octobre", "novembre", "décembre")

PROMPT_LETTRE = """Tu es conseiller emploi en Belgique. Rédige en français le CORPS d'une lettre de
motivation pour cette offre, à partir de ce CV.

CV :
---
{cv}
---

Offre :
Poste : {titre}
Employeur : {employeur}
Lieu : {lieu}
Détails : {description}

Points du CV qui correspondent à l'offre : {atouts}

Consignes :
- 3 paragraphes courts (150 à 200 mots au total), ton sincère et professionnel, vouvoiement.
- 1er paragraphe : le poste visé et pourquoi cet employeur ou ce poste intéresse.
- 2e paragraphe : 2 ou 3 expériences ou compétences RÉELLES du CV utiles pour ce poste.
  N'invente aucune expérience, aucun diplôme, aucune compétence absente du CV.
- 3e paragraphe : disponibilité pour un entretien.
- Termine par : « Je vous prie d'agréer, Madame, Monsieur, l'expression de mes salutations distinguées. »
- N'écris PAS d'en-tête, d'objet, de date, de « Madame, Monsieur, » ni de signature.
- N'écris jamais le nom, l'adresse, le téléphone ou l'e-mail de la personne.
Réponds uniquement par le texte de la lettre."""


def _date_du_jour() -> str:
    t = time.localtime()
    return f"{t.tm_mday} {MOIS[t.tm_mon - 1]} {t.tm_year}"


RE_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
RE_TEL = re.compile(r"(?<![\d+])(?:(?:\+|00)\s?\d{2,3}\s?(?:\(0\)\s?)?|0)[1-9](?:[\s./-]?\d){7,8}(?!\d)")
RE_RUE = re.compile(r"\b(rue|avenue|av\.|chauss[ée]e|place|chemin|boulevard|bd|clos|all[ée]e|route|quai|"
                    r"impasse|square|drève|dr[eè]ve|sentier|voie|cour|r[ée]sidence|cit[ée]|hameau|thier|"
                    r"[a-zà-ÿ]*straat|[a-zà-ÿ]*laan|[a-zà-ÿ]*weg|[a-zà-ÿ]*plein)\b", re.I)
RE_CP = re.compile(r"(?:\b[BbLlFf]\s?-\s?)?\b([1-9]\d{3})\s+([A-ZÀ-Ý][\wÀ-ÿ'’.-]*(?:[ -][\wÀ-ÿ'’.-]+){0,3})")
RE_ETIQUETTE = re.compile(r"^\s*(nom(?:\s+et\s+pr[ée]nom)?|pr[ée]nom(?:\s+et\s+nom)?|adresse|domicile|"
                          r"t[ée]l(?:[ée]phone)?\.?|gsm|portable|mobile|e-?mail|courriel|mail)\s*[:：]\s*(.+)$", re.I)
PARTICULES = {"de", "du", "des", "d'", "van", "der", "den", "le", "la", "von", "di", "da", "dos"}
PAS_UN_NOM = re.compile(r"curriculum|vitae|\bcv\b|profil|exp[ée]rience|formation|comp[ée]tence|langue|"
                        r"permis|n[ée]e? le|nationalit|objet|contact|coordonn|adresse|candidat|lettre|"
                        r"\bans\b|automobile|technique|recherche|disponible", re.I)


def _cp_valide(cp: str, localite: str) -> bool:
    """Le code postal existe-t-il, avec une localité qui ressemble ?"""
    noms = [_normaliser(l["nom"]) for l in LIEUX if l["cp"] == cp]
    if not noms:
        return False
    loc = _normaliser(localite)
    return any(n.startswith(loc[:4]) or loc.startswith(n[:4]) for n in noms)


def _forme_nom(brut: str) -> str | None:
    """« DUPONT Jean » -> « Jean Dupont » ; refuse ce qui ne ressemble pas à un nom."""
    brut = re.split(r"\s[-–|•·,]\s|\s{3,}|\t", brut.strip())[0].strip(" ,;:-–")
    mots = brut.split()
    if not 2 <= len(mots) <= 4 or PAS_UN_NOM.search(brut) or re.search(r"\d|@", brut):
        return None
    if not all(re.fullmatch(r"[A-ZÀ-Ý][A-Za-zÀ-ÿ'’-]+", m) or m.lower() in PARTICULES for m in mots):
        return None
    if any(_sans_accents(m.lower()) in MOTS_VIDES for m in mots if m.lower() not in PARTICULES):
        return None
    if all(m.isupper() or m.lower() in PARTICULES for m in mots):
        return " ".join(m if m.lower() in PARTICULES else m.capitalize() for m in mots)
    noms = [m for m in mots if m.isupper() and len(m) > 1]
    prenoms = [m for m in mots if m not in noms]
    if noms and prenoms and mots[0] in noms:                       # NOM Prénom -> Prénom Nom
        return " ".join(prenoms + [n.capitalize() for n in noms])
    return " ".join(m.capitalize() if m.isupper() and len(m) > 1 else m for m in mots)


def extraire_coordonnees(cv_texte: str) -> dict:
    """Nom, adresse, téléphone et e-mail lus dans le CV, sans IA (rien ne sort du serveur).
    Ce qui n'est pas trouvé est absent du résultat."""
    coord = {}
    lignes = [l.strip() for l in cv_texte.splitlines() if l.strip()]
    etiquettes = {}
    for l in lignes[:60]:
        m = RE_ETIQUETTE.match(l)
        if m:
            etiquettes.setdefault(_sans_accents(m.group(1).lower())[:3], m.group(2).strip())
    if m := RE_EMAIL.search(cv_texte):
        coord["email"] = m.group(0).rstrip(".")
    for m in RE_TEL.finditer(cv_texte):
        chiffres = re.sub(r"\D", "", m.group(0))
        if 9 <= len(chiffres) <= 13:
            coord["tel"] = re.sub(r"\s+", " ", m.group(0)).strip()
            break

    # Nom : étiquette « Nom : », sinon une des premières lignes qui ressemble à un nom
    if "nom" in etiquettes:
        nom = etiquettes["nom"]
        if "pre" in etiquettes and etiquettes["pre"].lower() not in nom.lower():
            nom = f"{etiquettes['pre']} {nom}"
        coord["nom"] = _forme_nom(nom) or nom.strip()
    else:
        for l in lignes[:8]:
            if RE_EMAIL.search(l) or RE_TEL.search(l):
                continue
            if nom := _forme_nom(l):
                coord["nom"] = nom
                break

    # Adresse : « 4141 Louveigné » (code postal belge existant), avec la rue juste avant
    zone = [etiquettes["adr"]] if "adr" in etiquettes else []
    zone += [l for l in lignes[:40]]
    for k, l in enumerate(zone):
        m = RE_CP.search(l)
        if not m:
            continue
        cp, localite = m.group(1), m.group(2).strip(" .,")
        localite = re.split(r"\s[-–|•·]\s|\s{2,}|[,;(]|\s(?:t[ée]l|gsm|e-?mail)\b", localite, flags=re.I)[0].strip()
        avant = l[:m.start()].strip(" ,–-|")
        if not (_cp_valide(cp, localite) or (RE_RUE.search(avant) and len(localite) > 1)):
            continue
        avant = re.split(r"\s[|•·]\s", avant)[-1].strip(" ,–-")
        avant = re.sub(r"^(adresse|domicile)\s*[:：]\s*", "", avant, flags=re.I)
        if RE_RUE.search(avant) or re.search(r"\d", avant):
            coord["rue"] = avant
        elif k > 0 and RE_RUE.search(zone[k - 1]) and len(zone[k - 1]) < 70:
            coord["rue"] = re.sub(r"^(adresse|domicile)\s*[:：]\s*", "", zone[k - 1], flags=re.I).strip(" ,")
        coord["localite"] = localite if not localite.isupper() else localite.title()
        coord["cp"] = cp
        break
    return coord


# Adresse : retirée du CV avant tout envoi à Claude, où qu'elle soit dans la ligne.
# Un peu trop vaut mieux que pas assez : la page promet que l'adresse n'est pas transmise.
_VOIES_SURES = (r"(?:rue|avenue|av[.]?|chauss[ée]e|chemin|boulevard|bd[.]?|all[ée]e|grand[- ]?route|quai|impasse|"
                r"dr[eè]ve|sentier|hameau|thier|ruelle|venelle|esplanade)")
_VOIES_AMBIGUES = r"(?:place|route|clos|square|voie|cour|r[ée]sidence|cit[ée])"       # aussi des mots de métier
_NOM_VOIE = r"[^:,;|•·0-9]{2,45}?"
_NUMERO = r"[0-9]{1,4}(?:[ ]?[A-Za-z])?(?![0-9A-Za-zÀ-ÿ])(?:[ ]*[/,-]?[ ]*(?:bte|bo[iî]te|bus|b)[.]?[ ]*[0-9A-Z]{1,4}(?![0-9A-Za-z])|/[0-9]{1,3})?"
RE_ADRESSES = [
    # « Rue des Tests 12 », « rue des Tests, n° 12 bte 3 »
    re.compile(rf"(?<![A-Za-zÀ-ÿ]){_VOIES_SURES} +{_NOM_VOIE},? *(?:n[°o] *)?{_NUMERO}", re.I),
    # « Place du Marché 12 », mais pas « mise en place de 12 machines »
    re.compile(rf"(?<![A-Za-zÀ-ÿ]){_VOIES_AMBIGUES} +{_NOM_VOIE},? *(?:n[°o] *)?{_NUMERO}"
               r"(?! +(?-i:(?!à |t[ée]l|gsm|belgique)[a-zà-ÿ]))", re.I),
    # « 12, rue des Tests »
    re.compile(rf"(?<![0-9]){_NUMERO} *,? *(?:{_VOIES_SURES}|{_VOIES_AMBIGUES}) +[^:,;|•·0-9]{{2,45}}", re.I),
    # « Kerkstraat 12 »
    re.compile(rf"[A-Za-zÀ-ÿ-]*(?:straat|laan|steenweg|weg|plein|dreef) +{_NUMERO}", re.I),
]
RE_LIGNE_ADRESSE = re.compile(r"^\W*(?:adresse(?!\s+(?:e-?)?mail)|domicile|domicili[ée]e?|adres)\b(?:\s+\w+)?\s*[:：]?\s*(.*)$", re.I)
RE_LIEU_DIT = re.compile(r"^[A-ZÀ-Ý][^\d:@]{2,45}\s(?:[1-9]\d{0,2})\s?[A-Za-z]?$")      # « Au Fond du Bois 7 »


def _retirer_localite(m: re.Match) -> str:
    """Enlève « 4141 Louveigné » et rien de plus : la suite de la ligne peut parler du métier."""
    cp, reste = m.group(1), m.group(2)
    if not _cp_valide(cp, reste):
        return m.group(0)                                  # « 2019 Technicien » : une année
    noms = [len(l["nom"]) for l in LIEUX
            if l["cp"] == cp and _normaliser(reste).startswith(_normaliser(l["nom"]))]
    return " " + (reste[max(noms):] if noms else reste.partition(" ")[2])


def retirer_adresse(cv_texte: str) -> str:
    rue = extraire_coordonnees(cv_texte).get("rue")        # celle reprise dans l'en-tête de la lettre
    lignes, sauter = [], False
    for l in cv_texte.splitlines():
        if sauter and l.strip():
            sauter = False
            if re.search(r"\d", l):                        # « Adresse : » seul, l'adresse est dessous
                continue
        m = RE_LIGNE_ADRESSE.match(l)
        if m and (not m.group(1).strip() or re.search(r"\d|[:：]", l)):
            sauter = not m.group(1).strip()
            continue
        if rue:
            l = l.replace(rue, " ")
        for motif in RE_ADRESSES:
            l = motif.sub(" ", l)
        sans_cp = RE_CP.sub(_retirer_localite, l)
        if sans_cp != l and lignes and RE_LIEU_DIT.match(lignes[-1].strip()):
            lignes.pop()                                   # rue sans mot « rue », juste au-dessus
        lignes.append(sans_cp)
    return "\n".join(lignes)


def _entete_lettre(offre: dict, coord: dict | None = None) -> str:
    c = coord or {}
    contact = " – ".join(x for x in (c.get("tel"), c.get("email")) if x) or "[Téléphone] – [E-mail]"
    if c.get("tel") and not c.get("email"):
        contact += " – [E-mail]"
    elif c.get("email") and not c.get("tel"):
        contact = "[Téléphone] – " + contact
    localite = f"{c['cp']} {c['localite']}" if c.get("localite") else "[Code postal et localité]"
    expediteur = "\n".join((c.get("nom") or "[Prénom Nom]", c.get("rue") or "[Adresse]", localite, contact))
    po = offre.get("postuler") or {}
    lignes_dest = [offre.get("employeur") or "[Nom de l'employeur]"]
    contact = po.get("contact") or ""
    if re.search(r"(?i)ressources humaines|\brh\b|\bhr\b|recrutement", contact):
        lignes_dest.append("À l'attention du service des ressources humaines")
    elif re.search(r"(?i)\b(responsable|service|direction|directeur|directrice|gérant|manager)\b", contact):
        lignes_dest.append(f"À l'attention de : {contact}")
    elif contact:
        lignes_dest.append(f"À l'attention de {contact}")
    lignes_dest.append(po.get("adresse") or (offre.get("lieu") or "").split(" (+")[0].title())
    destinataire = "\n".join(x for x in lignes_dest if x)
    refs = []
    if offre.get("numero"):
        refs.append(f"offre Le Forem n° {offre['numero']}")
    if offre.get("reference") and (offre.get("numero") or "?") not in offre["reference"] \
            and "FOREM" not in offre["reference"].upper():             # réf. du site d'origine (Jobat...)
        refs.append(f"réf. {offre['reference']}" if refs else offre["reference"])
    ref = f"Réf. : {', '.join(refs)}\n" if refs else ""
    return (f"{expediteur}\n\n{destinataire}\n\n"
            f"{c.get('localite') or '[Localité]'}, le {_date_du_jour()}\n\n"
            f"Objet : candidature au poste de {' '.join(offre['titre'].split())}\n{ref}\n"
            "Madame, Monsieur,\n\n")


def _nettoyer_lettre(texte: str) -> str:
    """Retire ce que le modèle ajoute parfois malgré les consignes."""
    t = texte.strip().strip("`").strip()
    lignes = t.splitlines()
    while lignes and re.match(r"^\s*(voici|lettre de motivation|objet\s*:|madame|monsieur|\[?pr[ée]nom)",
                              lignes[0], re.I):
        lignes.pop(0)
    while lignes and re.match(r"^\s*(\[.*\]|cordialement,?|signature)\s*$", lignes[-1], re.I):
        lignes.pop()
    t = "\n".join(lignes).strip()
    return re.sub(r"\n{3,}", "\n\n", t)


def _lettre_modele(cv_texte: str, offre: dict) -> str:
    """Sans IA : une lettre modèle construite à partir des exigences repérées."""
    mc = analyser_mots_cles(cv_texte, offre)
    chez = f" chez {offre['employeur']}" if offre.get("employeur") else ""
    p1 = (f"Votre offre pour le poste de {offre['titre']}{chez} a retenu toute mon attention, "
          "et je souhaite vous proposer ma candidature.")
    if mc["colle"]:
        p2 = ("Mon parcours correspond à plusieurs de vos attentes : "
              + ", ".join(mc["colle"][:4]) + ". [Ajoutez ici une expérience concrète liée à ce poste : "
              "où, combien de temps, ce que vous y faisiez.]")
    else:
        p2 = ("[Décrivez ici en deux ou trois phrases l'expérience ou la formation qui vous prépare "
              "le mieux à ce poste.]")
    if mc["manque"]:
        p2 += (f" Motivé(e) à progresser, je suis prêt(e) à compléter mes compétences, "
               f"notamment en matière de {mc['manque'][0].lower()}.")
    p3 = ("Je serais heureux(se) de vous rencontrer afin de vous exposer plus en détail ma motivation, "
          "et je reste à votre disposition pour un entretien.")
    fin = "Je vous prie d'agréer, Madame, Monsieur, l'expression de mes salutations distinguées."
    return "\n\n".join((p1, p2, p3, fin))


# Lettre courte et lecture allégée : sur un Raspberry Pi, chaque mot écrit par l'IA
# prend environ 0,2 s. Le texte est envoyé à la page au fur et à mesure.
LETTRE_LONGUEUR = 450          # tokens max de la réponse (~200 mots)
LETTRE_DESCRIPTION = 1200      # caractères de l'offre lus par l'IA (missions et profil en tête)


def _flux_ollama(prompt: str, longueur: int, temperature: float, contexte: int):
    """Morceaux de texte produits par Ollama, dès qu'ils arrivent."""
    demande = {"model": OLLAMA_MODEL, "prompt": prompt, "stream": True, "keep_alive": "30m",
               "options": _options_ollama(temperature, longueur, contexte)}
    with requests.post(f"{OLLAMA_URL}/api/generate", json=demande, stream=True,
                       timeout=(10, OLLAMA_TIMEOUT)) as r:
        r.raise_for_status()
        for ligne in r.iter_lines():
            if not ligne:
                continue
            d = json.loads(ligne)
            if d.get("error"):
                raise RuntimeError(d["error"])
            if d.get("response"):
                yield d["response"]
            if d.get("done"):
                break


def flux_lettre(cv_texte: str, offre: dict):
    """Lignes JSON envoyées à la page : {"debut": en-tête}, puis {"t": morceau} pendant
    que l'IA écrit, enfin {"lettre": texte complet nettoyé, "ia": bool}."""
    def ligne(obj):
        return json.dumps(obj, ensure_ascii=False) + "\n"

    offre = offre_complete(offre)
    coord = extraire_coordonnees(cv_texte)
    nom = coord.get("nom")
    entete = _entete_lettre(offre, coord)
    yield ligne({"debut": entete})
    corps, ia = None, False
    if MOTEUR in ("ollama", "claude"):
        atouts = analyser_mots_cles(cv_texte, offre)["colle"]
        prompt = PROMPT_LETTRE.format(
            cv=cv_pour_llm(cv_texte), titre=offre["titre"],
            employeur=offre.get("employeur") or "non précisé", lieu=offre.get("lieu") or "",
            description=offre["description"][:LETTRE_DESCRIPTION],
            atouts=", ".join(atouts) or "à déduire du CV")
        try:
            flux = (_flux_ollama(prompt, LETTRE_LONGUEUR, 0.5, 3072) if MOTEUR == "ollama"
                    else _flux_claude(prompt, LETTRE_LONGUEUR))
            morceaux = []
            for m in flux:
                morceaux.append(m)
                yield ligne({"t": m})
            texte = "".join(morceaux)
            corps = _nettoyer_lettre(texte)
            ia = len(corps) > 200
        except Exception as exc:  # noqa: BLE001 — l'IA en panne ne doit pas bloquer la personne
            print(f"Erreur IA lettre ({MOTEUR}) : {exc} -> lettre modèle")
    if not ia:
        corps = _lettre_modele(cv_texte, offre)
    yield ligne({"lettre": entete + corps + f"\n\n{nom or '[Prénom Nom]'}\n", "ia": ia})


# ============================================================================
# Résumé d'une annonce : missions, profil et conditions, lus dans le texte complet
# de l'offre chez le Forem. Le score de correspondance ne voit qu'un extrait de
# l'annonce : le résumé permet de juger soi-même une offre mal notée.
# Le CV n'est pas envoyé : seule l'annonce (publique) est résumée.
# ============================================================================
PROMPT_RESUME = """Tu es conseiller emploi en Belgique. Résume en français cette offre d'emploi
pour un demandeur d'emploi qui hésite à postuler.

Offre :
Poste : {titre}
Employeur : {employeur}
Lieu : {lieu}
Contrat : {contrat}
Texte de l'annonce : {description}

Présente le résumé exactement ainsi, en texte simple (pas de gras, pas de titre) :
Le poste : une ou deux phrases sur ce que fait la personne au quotidien.
Missions :
- 3 à 5 missions principales
Profil demandé :
- 2 à 5 exigences (diplôme, expérience, permis, langues, certificats…)
Conditions : contrat, horaire, salaire et avantages s'ils sont indiqués.

Environ 120 à 180 mots. Reprends uniquement ce qui est écrit dans l'annonce :
n'invente rien, et si une information manque, ne la mentionne pas."""
RESUME_LONGUEUR = 400          # tokens max de la réponse
RESUME_DESCRIPTION = 3500      # caractères de l'annonce lus par l'IA


def flux_resume(offre: dict):
    """Lignes JSON : {"t": morceau} pendant que l'IA écrit, puis {"resume": texte, "ia": bool}.
    Sans IA (ou en panne) : le texte de l'annonce tel que le Forem le donne."""
    def ligne(obj):
        return json.dumps(obj, ensure_ascii=False) + "\n"

    offre = offre_complete(offre)
    if MOTEUR in ("ollama", "claude"):
        prompt = PROMPT_RESUME.format(
            titre=offre["titre"], employeur=offre.get("employeur") or "non précisé",
            lieu=offre.get("lieu") or "non précisé", contrat=offre.get("contrat") or "non précisé",
            description=offre["description"][:RESUME_DESCRIPTION])
        try:
            flux = (_flux_ollama(prompt, RESUME_LONGUEUR, 0.2, 3072) if MOTEUR == "ollama"
                    else _flux_claude(prompt, RESUME_LONGUEUR))
            morceaux = []
            for m in flux:
                morceaux.append(m)
                yield ligne({"t": m})
            texte = re.sub(r"\*\*|^#+\s*", "", "".join(morceaux), flags=re.M).strip()
            if len(texte) > 80:
                yield ligne({"resume": texte, "ia": True})
                return
        except Exception as exc:  # noqa: BLE001 — l'IA en panne ne doit pas bloquer la personne
            print(f"Erreur IA résumé ({MOTEUR}) : {exc} -> texte de l'annonce")
    texte = offre["description"] if offre.get("detail") else offre.get("description", "")
    yield ligne({"resume": texte.strip()[:RESUME_DESCRIPTION] or "Texte de l'annonce indisponible.",
                 "ia": False})


# ============================================================================
# Classement affiné par Claude (second temps de la recherche)
# Le calcul par mots fait le premier tri ; Claude relit ensuite les meilleures
# offres avec le CV et les note sur 100. Il comprend les métiers proches (un
# électromécanicien peut convenir pour de la maintenance) que les mots ratent.
# Seulement avec l'API Claude (rapide) ; en cas de panne, le classement par mots reste.
# ============================================================================
AFFINER_IA = os.environ.get("AFFINER_IA", "1").strip() != "0"
AFFINER_OFFRES = int(os.environ.get("AFFINER_OFFRES", "60"))   # offres relues par l'IA (au moins celles affichées)
AFFINER_LOT = 20                                                # offres par appel (appels en parallèle)
AFFINER_SCHEMA = {
    "type": "object",
    "properties": {"offres": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "integer"}, "score": {"type": "integer"}, "raison": {"type": "string"}},
        "required": ["id", "score", "raison"], "additionalProperties": False}}},
    "required": ["offres"], "additionalProperties": False}
PROMPT_AFFINER = """Tu es conseiller emploi en Belgique. Voici le CV d'une personne et des offres
d'emploi proches de chez elle. Pour CHAQUE offre, estime de 0 à 100 à quel point elle lui convient.

Juge le travail réel, pas les mots du titre : un métier proche ou des compétences transférables
comptent (ex. électromécanicien pour de la maintenance). Baisse la note si une exigence
bloquante manque dans le CV (permis, diplôme, langue, certificat obligatoire) ou si le niveau
est très différent (débutant / cadre). 80 et plus : convient très bien ; 50 à 79 : à considérer ;
moins de 50 : peu adapté.

Pour chaque offre, « raison » : une phrase de 20 mots au plus, adressée à la personne
(« vous »), qui dit pourquoi. Ne cite jamais son nom ni ses coordonnées.

CV :
---
{cv}
---

Offres :
{offres}"""


def _noter_lot(cv: str, lot: list) -> dict:
    """{indice: (note, raison)} pour un lot de (indice, offre)."""
    textes = "\n\n".join(
        f"[id {k}] {o['titre']} ({o.get('employeur') or 'employeur non précisé'})\n"
        f"{' '.join(o.get('description', '').split())[:450]}" for k, o in lot)
    reponse = _client_claude().with_options(timeout=40, max_retries=1).messages.create(
        model=CLAUDE_MODEL, max_tokens=4000,
        output_config={"effort": EFFORT_CLAUDE, "format": {"type": "json_schema", "schema": AFFINER_SCHEMA}},
        messages=[{"role": "user", "content": PROMPT_AFFINER.format(cv=cv, offres=textes)}])
    if reponse.stop_reason == "refusal":
        raise RuntimeError("demande refusée par Claude")
    data = json.loads("".join(b.text for b in reponse.content if b.type == "text"))
    ids = {k for k, _ in lot}
    notes = {}
    for x in data.get("offres", []):
        k = x.get("id")
        if k in ids:
            notes[k] = (max(1, min(99, int(x.get("score", 0)))), " ".join(str(x.get("raison", "")).split())[:200])
    return notes


def affiner_classement(cv_texte: str, offres: list[dict], limite: int) -> tuple[list[dict], bool]:
    """offres : déjà triées par classer(). Renvoie (offres à afficher, affiné par l'IA ?)."""
    if MOTEUR != "claude" or not AFFINER_IA or not offres:
        return offres[:limite], False
    from concurrent.futures import ThreadPoolExecutor
    candidats = list(enumerate(offres[:max(AFFINER_OFFRES, limite)]))
    lots = [candidats[k:k + AFFINER_LOT] for k in range(0, len(candidats), AFFINER_LOT)]
    cv = cv_pour_llm(cv_texte)[:4000]

    def noter(lot):
        try:
            return _noter_lot(cv, lot)
        except Exception as exc:  # noqa: BLE001 — un lot raté garde le classement par mots
            print(f"Erreur IA classement : {exc}")
            return {}

    notes = {}
    with ThreadPoolExecutor(max_workers=len(lots)) as pool:
        for n in pool.map(noter, lots):
            notes.update(n)
    if not notes:
        return offres[:limite], False
    for k, (note, raison) in notes.items():
        o = offres[k]
        o["pourquoi"] = (f"{raison} " if raison else "") + f"(Score par mots-clés : {o['pct']} %.)"
        o["pct"] = note
        o["niveau"] = 3 if note >= 70 else 2 if note >= 45 else 1
    # Une offre non notée (lot en panne) garde son score par mots, à sa place dans la liste
    return sorted(offres, key=lambda o: o["pct"], reverse=True)[:limite], True


MOTEUR = detecter_moteur()
MOTEUR_LIBELLE = {"ollama": f"IA locale ({OLLAMA_MODEL})", "claude": f"IA Claude ({CLAUDE_MODEL})"
                  }.get(MOTEUR, "par mots-clés (sans IA)")


def lire_version() -> str:
    """Numéro de version tiré de git : nombre de commits (augmente à chaque mise à jour),
    date et identifiant court du commit. Ex. « 4 du 03/12/2026 (f565f21) »."""
    import subprocess
    if os.environ.get("APP_VERSION"):
        return os.environ["APP_VERSION"]
    try:
        def git(*args):
            return subprocess.run(["git", "-C", str(BASE_DIR), *args], capture_output=True,
                                  text=True, timeout=5, check=True).stdout.strip()
        numero = git("rev-list", "--count", "HEAD")
        ident, date = git("log", "-1", "--format=%h %cd", "--date=format:%d/%m/%Y").split(" ", 1)
        return f"{numero} du {date} ({ident})"
    except Exception:  # noqa: BLE001 — pas de git : on n'empêche pas le démarrage
        return "inconnue"


VERSION = lire_version()
print("=" * 60)
print(f"  CV Matcher version {VERSION}")
print(f"  Moteur d'analyse détaillée : {MOTEUR_LIBELLE}")
print("  Accès : " + ("protégé par mot de passe" if ACCES_PROTEGE else "ouvert à tous (deploy/mot_de_passe.sh)"))
if ACCES_PROTEGE and not (SITE_LOGIN and SITE_MDP_HASH):
    print("  !! SITE_LOGIN ou SITE_MDP_HASH manque : personne ne peut se connecter")
print("=" * 60)


# ============================================================================
# Routes
# ============================================================================
@app.route("/")
def accueil():
    """Site protégé : deux tuiles (CV Matcher, carnet de bord). Site ouvert : CV Matcher directement."""
    if not ACCES_PROTEGE:
        return matcher()
    return render_template_string(PAGE_TUILES, version=VERSION)


@app.route("/matcher")
def matcher():
    return render_template_string(PAGE, protege=ACCES_PROTEGE, backend=MOTEUR, ttl=SESSION_TTL_MIN, synchro=texte_synchro(),
                                  attente_recherche=(" — le classement est ensuite affiné par l’IA"
                                                     if MOTEUR == "claude" and AFFINER_IA else ""),
                                  moteur=MOTEUR_LIBELLE, version=VERSION, max_mo=MAX_CV_MO,
                                  attente={"ollama": "(1 à 3 minutes)", "claude": "(quelques secondes)"}
                                  .get(MOTEUR, ""),
                                  attente_lettre={"ollama": "(environ 2 minutes)", "claude": "(quelques secondes)"}
                                  .get(MOTEUR, ""),
                                  attente_resume={"ollama": "(environ 1 minute)", "claude": "(quelques secondes)"}
                                  .get(MOTEUR, ""))


@app.route("/api/lieu")
def api_lieu():
    """Après géolocalisation du navigateur : renvoie la commune la plus proche."""
    try:
        lat, lon = float(request.args["lat"]), float(request.args["lon"])
    except (KeyError, ValueError):
        return jsonify(erreur="Coordonnées invalides"), 400
    l = lieu_le_plus_proche(lat, lon)
    return jsonify(lieu=f"{l['cp']} {l['nom']}" if l else "position détectée")


# ============================================================================
# Lecture du CV : texte du PDF, sinon reconnaissance de caractères (OCR)
# ============================================================================
# L'OCR utilise Tesseract (logiciel libre, local). Les images passent par un
# tube (stdin/stdout) : rien n'est écrit sur le disque, rien ne sort du serveur.
#   sudo apt install tesseract-ocr tesseract-ocr-fra
import shutil
import subprocess

EXT_IMAGES = (".jpg", ".jpeg", ".png")
OCR_PAGES_MAX = 3          # un CV scanné dépasse rarement 3 pages
OCR_RESOLUTION = 250       # dpi : bon compromis lisibilité / vitesse sur un Raspberry Pi
OCR_DISPONIBLE = shutil.which("tesseract") is not None


def _langues_ocr() -> str:
    if not OCR_DISPONIBLE:
        return ""
    try:
        sortie = subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True, timeout=10).stdout
        dispo = set(sortie.split()[1:]) if sortie else set()
    except Exception:  # noqa: BLE001
        return "eng"
    voulues = [l for l in ("fra", "nld", "eng") if l in dispo]
    if "fra" not in dispo:
        print("ATTENTION : langue française de Tesseract absente -> sudo apt install tesseract-ocr-fra")
    return "+".join(voulues) or "eng"


OCR_LANGUES = _langues_ocr()
if not OCR_DISPONIBLE:
    print("ATTENTION : Tesseract absent, les CV scannés ne pourront pas être lus "
          "-> sudo apt install tesseract-ocr tesseract-ocr-fra")


def _tesseract(image, *options) -> str:
    """image : objet PIL. Envoyée à Tesseract en mémoire, résultat récupéré en mémoire."""
    tampon = io.BytesIO()
    image.save(tampon, format="PNG")
    r = subprocess.run(["tesseract", "stdin", "stdout", *options],
                       input=tampon.getvalue(), capture_output=True, timeout=120)
    return r.stdout.decode("utf-8", errors="ignore")


def _mots_lisibles(texte: str) -> int:
    """Nombre de « vrais » mots : sert à juger si l'OCR a produit du texte ou du charabia."""
    return len(re.findall(r"\b[^\W\d_]{3,}\b", texte))


def ocr_image(image) -> str:
    image = image.convert("L")
    texte = _tesseract(image, "-l", OCR_LANGUES, "--psm", "3")
    # Scan ou photo de travers ? Tesseract détecte l'orientation ; on garde la
    # lecture qui donne le plus de mots lisibles.
    try:
        osd = _tesseract(image, "--psm", "0")
        m = re.search(r"Rotate:\s*(\d+)", osd)
        angle = int(m.group(1)) if m else 0
    except Exception:  # noqa: BLE001
        angle = 0
    if angle:
        autre = _tesseract(image.rotate(-angle, expand=True), "-l", OCR_LANGUES, "--psm", "3")
        if _mots_lisibles(autre) > _mots_lisibles(texte):
            texte = autre
    return texte


def lire_cv(flux, nom: str) -> tuple[str, str | None]:
    """Renvoie (texte, message_d_erreur)."""
    from PIL import Image, ImageOps

    if nom.endswith(EXT_IMAGES):
        if not OCR_DISPONIBLE:
            return "", "La lecture des photos de CV n'est pas disponible sur ce serveur. Envoyez un PDF."
        try:
            image = ImageOps.exif_transpose(Image.open(flux))  # remet droite une photo de téléphone
            image.thumbnail((3000, 3000))
            texte = ocr_image(image)
        except Exception:  # noqa: BLE001
            return "", "Cette image n'a pas pu être lue."
    else:
        try:
            with pdfplumber.open(flux) as pdf:
                texte = "\n".join((p.extract_text() or "") for p in pdf.pages[:6]).strip()
                if len(texte) < 100 and OCR_DISPONIBLE:
                    # PDF scanné : on « photographie » chaque page en mémoire puis OCR
                    texte = "\n".join(
                        ocr_image(p.to_image(resolution=OCR_RESOLUTION).original)
                        for p in pdf.pages[:OCR_PAGES_MAX])
        except subprocess.TimeoutExpired:
            return "", "La lecture du CV scanné a pris trop de temps. Essayez un fichier plus léger."
        except Exception:  # noqa: BLE001
            return "", "Ce fichier PDF n'a pas pu être lu."

    texte = re.sub(r"[ \t]+", " ", texte).strip()
    if len(texte) < 100 or _mots_lisibles(texte) < 15:
        if not OCR_DISPONIBLE:
            return "", ("Aucun texte trouvé dans ce PDF (CV scanné ?). "
                        "Essayez un PDF exporté depuis Word ou LibreOffice.")
        return "", ("Le texte du CV n'a pas pu être reconnu. Essayez un scan plus net, "
                    "bien droit et bien éclairé, ou un PDF exporté depuis Word ou LibreOffice.")
    return texte, None


@app.route("/api/analyser", methods=["POST"])
def api_analyser():
    fichier = request.files.get("cv")
    nom = (fichier.filename or "").lower() if fichier else ""
    if not nom.endswith((".pdf",) + EXT_IMAGES):
        return jsonify(erreur="Merci de choisir un CV en PDF, ou une photo (JPG, PNG)."), 400
    if not ip_autorisee(request.remote_addr or "?"):
        return jsonify(erreur=f"Trop d'envois de CV : réessayez dans {FENETRE_IP_MIN} minutes."), 429

    # Saisies vérifiées AVANT la lecture du CV (qui peut être longue)
    lat = _nombre(request.form.get("lat"), -90, 90)
    lon = _nombre(request.form.get("lon"), -180, 180)
    rayon = _nombre(request.form.get("rayon", "25"), 0, 1e6)
    rayon = 25 if rayon is None else int(min(max(rayon, 5), 150))

    # 1. Texte du CV, lu en mémoire ; le fichier est oublié juste après.
    #    Nombre de lectures simultanées limité : l'OCR occupe tout un cœur.
    if not LECTURES.acquire(timeout=30):
        fichier.stream.close()
        return jsonify(erreur="Le serveur est très occupé, réessayez dans une minute."), 503
    try:
        cv_texte, erreur_lecture = lire_cv(fichier.stream, nom)
    finally:
        LECTURES.release()
        fichier.stream.close()
    if erreur_lecture:
        return jsonify(erreur=erreur_lecture), 400

    # 2. Localisation : coordonnées du navigateur, sinon code postal / commune
    if lat is not None and lon is not None:
        l = lieu_le_plus_proche(lat, lon)
        nom_lieu = f"{l['nom']} ({l['cp']})" if l else "votre position"
    else:
        l = chercher_lieu(request.form.get("cp", ""))
        if not l:
            return jsonify(erreur="Code postal ou commune introuvable."), 400
        # Code postal affiché : si un nom de commune existe deux fois, l'erreur se voit
        lat, lon, nom_lieu = l["lat"], l["lon"], f"{l['nom']} ({l['cp']})"

    mots =request.form.get("mots", "").strip()[:100]
    nb_voulu = int(request.form.get("nb", "30")) if request.form.get("nb", "").isdigit() else 30
    nb_voulu = nb_voulu if nb_voulu in NB_CHOIX else 30

    # 3. Offres proches puis classement
    try:
        offres = recuperer_offres(lat, lon, rayon, mots)
    except Exception as exc:  # noqa: BLE001
        print(f"Erreur offres : {exc}")
        return jsonify(erreur="Les offres sont en cours de chargement, réessayez dans quelques minutes."), 503
    nb_trouvees = len(offres)
    affine = False
    if MOTEUR == "claude" and AFFINER_IA:
        # Premier tri par mots sur plus d'offres, puis Claude relit les meilleures
        offres, affine = affiner_classement(cv_texte, classer(cv_texte, offres, max(nb_voulu, AFFINER_OFFRES)),
                                            nb_voulu)
    else:
        offres = classer(cv_texte, offres, nb_voulu)

    postulees = {}
    if ACCES_PROTEGE:
        try:
            postulees = carnet.candidatures()
        except Exception as exc:  # noqa: BLE001 — le carnet ne doit pas bloquer la recherche
            print(f"Carnet illisible : {exc}")

    # 4. Cache en mémoire, lié à un identifiant aléatoire
    effacer_session(request.cookies.get(COOKIE))
    sid = secrets.token_urlsafe(32)
    with VERROU:
        SESSIONS[sid] = {"cv": cv_texte, "offres": offres, "analyses": 0, "vu": time.time()}

    reponse = make_response(jsonify(
        lieu=nom_lieu, rayon=rayon, nb=len(offres), nb_trouvees=nb_trouvees, affine=affine,
        synchro=texte_synchro(), centre=[round(lat, 3), round(lon, 3)],
        offres=[{**{k: o.get(k) for k in ("titre", "lieu", "km", "contrat", "employeur", "lien",
                                           "niveau", "pct", "pos", "pourquoi", "publiee")},
                 "nouveau": est_nouvelle(o.get("publiee", "")),
                 "postulee": postulees.get(f"Forem {o.get('numero')}", "")}
                for o in offres],
    ))
    reponse.set_cookie(COOKIE, sid, httponly=True, secure=request.is_secure, samesite="Strict")
    return reponse


# Une analyse ou une lettre déjà faite pendant la visite n'est pas recalculée : sur
# téléphone, l'écran qui se met en veille coupe souvent la connexion pendant les deux
# minutes d'attente, et « Réessayer » relançait tout le calcul (processeur du Pi à 100 %).
# Le travail continue sur le serveur ; le nouvel essai reprend le résultat, ou attend
# celui qui est en cours. Tout est effacé avec la session.
class Travail:
    """Calcul (analyse ou lettre) d'une offre, partagé entre les essais successifs."""

    def __init__(self):
        self.cond = threading.Condition()
        self.lignes: list = []      # lettre : lignes NDJSON déjà produites
        self.resultat = None        # analyse : réponse JSON
        self.fini = False
        self.echec = False
        self.refaire = False        # résultat de secours (IA en panne) : recalculé au prochain essai

    def ajouter(self, ligne):
        with self.cond:
            self.lignes.append(ligne)
            self.cond.notify_all()

    def terminer(self, resultat=None, echec=False, refaire=False):
        with self.cond:
            self.resultat, self.echec, self.refaire, self.fini = resultat, echec, echec or refaire, True
            self.cond.notify_all()

    def attendre_fin(self) -> bool:
        with self.cond:
            return self.cond.wait_for(lambda: self.fini, timeout=OLLAMA_TIMEOUT + 60)

    def suivre(self):
        """Toutes les lignes, depuis le début, au fur et à mesure qu'elles arrivent."""
        n = 0
        while True:
            with self.cond:
                self.cond.wait_for(lambda: n < len(self.lignes) or self.fini, timeout=OLLAMA_TIMEOUT + 60)
                nouvelles, fini = self.lignes[n:], self.fini
            n += len(nouvelles)
            yield from nouvelles
            if fini and not nouvelles:
                return


def _travail(s: dict, sorte: str, i: int, limite: int, compteur: str):
    """(travail, nouveau) ; travail None + message si la limite de la visite est atteinte.
    Un travail échoué, ou fait sans IA parce qu'elle était en panne, est relancé au prochain essai."""
    with VERROU:  # deux clics simultanés ne lancent qu'un calcul
        travaux = s.setdefault(sorte, {})
        t = travaux.get(i)
        if t and not (t.fini and t.refaire):
            return t, False
        if MOTEUR in ("ollama", "claude"):  # la limite ne sert qu'à protéger le LLM
            if s.get(compteur, 0) >= limite:
                return None, False
            s[compteur] = s.get(compteur, 0) + 1
        t = travaux[i] = Travail()
        return t, True


@app.route("/api/detail/<int:i>", methods=["POST"])
def api_detail(i):
    s = session_courante()
    if not s:
        return jsonify(erreur="Session expirée : vos données ont été effacées. Rechargez votre CV."), 410
    if not 0 <= i < len(s["offres"]):
        return jsonify(erreur="Offre inconnue."), 404
    t, nouveau = _travail(s, "travaux_analyse", i, MAX_ANALYSES_PAR_SESSION, "analyses")
    if t is None:
        return jsonify(erreur=f"Limite de {MAX_ANALYSES_PAR_SESSION} analyses atteinte pour cette visite."), 429
    if nouveau:
        try:
            r = analyser_offre(s["cv"], s["offres"][i])
            t.terminer(r, refaire=any("Analyse IA indisponible" in n for n in r.get("note", [])))
        except Exception as exc:  # noqa: BLE001
            print(f"Erreur LLM : {exc}")
            t.terminer(echec=True)
    elif not t.attendre_fin():
        return jsonify(erreur="L'analyse prend trop de temps, réessayez dans un instant."), 504
    if t.echec:
        return jsonify(erreur="L'analyse a échoué, réessayez dans un instant."), 502
    return jsonify(t.resultat)


@app.route("/api/lettre/<int:i>", methods=["POST"])
def api_lettre(i):
    s = session_courante()
    if not s:
        return jsonify(erreur="Session expirée : vos données ont été effacées. Rechargez votre CV."), 410
    if not 0 <= i < len(s["offres"]):
        return jsonify(erreur="Offre inconnue."), 404
    t, nouveau = _travail(s, "travaux_lettre", i, MAX_LETTRES_PAR_SESSION, "lettres")
    if t is None:
        return jsonify(erreur=f"Limite de {MAX_LETTRES_PAR_SESSION} lettres atteinte pour cette visite."), 429
    if nouveau:
        _en_fond(t, flux_lettre(s["cv"], s["offres"][i]), "lettre")
    return _reponse_flux(t)


def _en_fond(t: Travail, flux, cle: str):
    """Rédige à part : si la page se coupe (écran en veille), le texte se termine
    quand même et le prochain essai le reçoit sans tout recalculer."""
    def travailler():
        ia = False
        try:
            for ligne in flux:
                if ligne.startswith('{"' + cle + '"'):
                    ia = json.loads(ligne).get("ia", False)
                t.ajouter(ligne)
        except Exception as exc:  # noqa: BLE001
            print(f"Erreur {cle} : {exc}")
        t.terminer(refaire=not ia)          # fait sans IA (IA en panne) : on réessaiera l'IA

    threading.Thread(target=travailler, daemon=True).start()


def _reponse_flux(t: Travail) -> Response:
    # application/x-ndjson n'est pas compressé par Caddy (encode gzip) : rien n'est retenu
    # en route, chaque morceau arrive tout de suite dans la page.
    return Response(t.suivre(), mimetype="application/x-ndjson",
                    headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})


@app.route("/api/resume/<int:i>", methods=["POST"])
def api_resume(i):
    s = session_courante()
    if not s:
        return jsonify(erreur="Session expirée : vos données ont été effacées. Rechargez votre CV."), 410
    if not 0 <= i < len(s["offres"]):
        return jsonify(erreur="Offre inconnue."), 404
    t, nouveau = _travail(s, "travaux_resume", i, MAX_RESUMES_PAR_SESSION, "resumes")
    if t is None:
        return jsonify(erreur=f"Limite de {MAX_RESUMES_PAR_SESSION} résumés atteinte pour cette visite."), 429
    if nouveau:
        _en_fond(t, flux_resume(s["offres"][i]), "resume")
    return _reponse_flux(t)


@app.route("/api/postule/<int:i>", methods=["POST"])
def api_postule(i):
    """« J'ai postulé » : note la candidature dans le carnet de bord."""
    if not ACCES_PROTEGE:
        return jsonify(erreur="Le carnet de bord demande un site protégé par mot de passe."), 404
    s = session_courante()
    if not s:
        return jsonify(erreur="Session expirée : notez cette candidature dans le carnet de bord."), 410
    if not 0 <= i < len(s["offres"]):
        return jsonify(erreur="Offre inconnue."), 404
    try:
        return jsonify(date=carnet.noter_candidature(s["offres"][i]))
    except Exception as exc:  # noqa: BLE001
        print(f"Erreur carnet : {exc}")
        return jsonify(erreur="Le carnet n'a pas pu être enregistré, réessayez."), 500


@app.route("/api/effacer", methods=["POST"])
def api_effacer():
    effacer_session(request.cookies.get(COOKIE))
    reponse = make_response(jsonify(ok=True))
    reponse.delete_cookie(COOKIE)
    return reponse


@app.errorhandler(413)
def trop_gros(_):
    return jsonify(erreur=f"Fichier trop lourd ({MAX_CV_MO} Mo maximum)."), 413


# ============================================================================
# Appli installable (PWA) : Chrome propose « Installer l'application »
# ============================================================================
@app.route("/manifest.webmanifest")
def manifeste():
    reponse = jsonify({
        "id": "./", "start_url": "./", "scope": "./",
        "name": "CV Matcher", "short_name": "CV Matcher",
        "description": "Comparez votre CV aux offres d'emploi du Forem près de chez vous.",
        "lang": "fr", "display": "standalone", "orientation": "portrait",
        "theme_color": "#0B5E57", "background_color": "#F6F5F1",
        "icons": [
            {"src": "static/icone-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "static/icone-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "static/icone-maskable-192.png", "sizes": "192x192", "type": "image/png", "purpose": "maskable"},
            {"src": "static/icone-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    })
    reponse.mimetype = "application/manifest+json"
    return reponse


# Service worker minimal : il rend l'appli installable et affiche une page
# « hors connexion ». Il ne met RIEN en cache : ni CV, ni résultats, ni page.
SERVICE_WORKER = r"""
const HORS_LIGNE = `<!doctype html><html lang="fr"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>CV Matcher</title>
<body style="font-family:system-ui,sans-serif;background:#F6F5F1;color:#1C2430;padding:32px;text-align:center">
<h2 style="color:#0B5E57">CV Matcher est injoignable</h2>
<p>Vérifiez votre connexion Internet, puis réessayez.</p>
<p><a href="./" style="display:inline-block;background:#0B5E57;color:#fff;padding:14px 28px;
border-radius:12px;text-decoration:none;font-weight:bold">Réessayer</a></p></body></html>`;
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', e => {
  if (e.request.mode !== 'navigate') return;          // le reste va directement au réseau
  e.respondWith(fetch(e.request).catch(() =>
    new Response(HORS_LIGNE, { headers: { 'Content-Type': 'text/html; charset=utf-8' } })));
});
"""


@app.route("/sw.js")
def service_worker():
    reponse = make_response(SERVICE_WORKER)
    reponse.mimetype = "text/javascript"
    reponse.headers["Cache-Control"] = "no-cache"
    return reponse


# ============================================================================
# Page web (une seule page, tout se passe en JavaScript)
# ============================================================================
PAGE = r"""<!doctype html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CV Matcher</title>
<link rel="manifest" href="manifest.webmanifest">
<meta name="theme-color" content="#0B5E57">
<link rel="icon" type="image/png" sizes="192x192" href="static/icone-192.png">
<link rel="apple-touch-icon" href="static/apple-touch-icon.png">
<!-- iPhone / iPad : appli plein écran une fois ajoutée à l'écran d'accueil -->
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="CV Matcher">
<meta name="apple-mobile-web-app-status-bar-style" content="default">
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"
      integrity="sha256-p4NxAoJBhIIN+hmNHrzRCf9tD/miZyoHS5obTRR9BMY=" crossorigin="">
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"
        integrity="sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo=" crossorigin=""></script>
<style>
  :root { --vert:#0B5E57; --vert-clair:#E3F0EE; --fond:#F6F5F1; --texte:#1C2430; --gris:#4A5563;
          --bord:#DDDAD2; --rouge:#A3401A; }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--fond); color:var(--texte);
         font-family: "Atkinson Hyperlegible", system-ui, sans-serif; font-size:16px; line-height:1.5; }
  main { max-width: 640px; margin: 0 auto; padding: 20px 16px 40px; }
  h1 { font-size: 1.7rem; line-height:1.2; margin: 8px 0; }
  h2 { font-size: 1.1rem; margin: 0 0 10px; }
  .bandeau { background:var(--vert-clair); color:#0E3F3A; border-radius:12px; padding:12px 14px; font-size:.9rem; }
  .carte { background:#fff; border:1px solid var(--bord); border-radius:16px; padding:18px; margin-top:16px; }
  label.depot { display:block; border:2px dashed #9AA6A3; border-radius:12px; padding:22px; text-align:center;
                cursor:pointer; color:var(--vert); font-weight:700; }
  input[type=file] { position:absolute; left:-9999px; }
  input[type=text] { width:100%; min-height:48px; border:1.5px solid #9AA6A3; border-radius:10px;
                     padding:0 12px; font:inherit; }
  .btn { min-height:48px; border-radius:12px; font:inherit; font-weight:700; cursor:pointer; width:100%; }
  .btn-plein { background:var(--vert); color:#fff; border:none; font-size:1.1rem; min-height:56px; }
  .btn-contour { background:#fff; color:var(--vert); border:1.5px solid var(--vert); }
  .postuler { margin-top:10px; display:grid; gap:8px; }
  .postuler strong { margin-bottom:-4px; }
  a.lien-btn { display:flex; align-items:center; justify-content:center; text-decoration:none;
               box-sizing:border-box; padding:0 12px; text-align:center; overflow-wrap:anywhere; }
  .btn-rouge { background:#fff; color:var(--rouge); border:1.5px solid var(--rouge); width:auto; padding:0 14px; min-height:40px; }
  .pilules { display:grid; grid-template-columns:repeat(4,1fr); gap:8px; }
  .pilules.trois { grid-template-columns:repeat(3,1fr); }
  .tete-offre { display:flex; justify-content:space-between; align-items:flex-start; gap:12px; }
  .pct { flex-shrink:0; width:58px; height:58px; border-radius:50%; display:flex; align-items:center;
         justify-content:center; font-weight:700; font-size:1.05rem; }
  .p3 { background:var(--vert-clair); color:var(--vert); } .p2 { background:#EEF0F2; color:#3B4655; }
  .p1 { background:#F4F1EA; color:#6A5A3A; }
  #carte { height:340px; border-radius:16px; border:1px solid var(--bord); margin-top:16px; z-index:0; }
  .lien-carte { background:none; border:none; padding:0; color:var(--vert); text-decoration:underline;
                font:inherit; font-size:.85rem; cursor:pointer; }
  .offre.surbrillance { outline:3px solid var(--vert); }
  details.pourquoi { font-size:.85rem; color:var(--gris); margin:0 0 10px; }
  details.pourquoi summary { cursor:pointer; color:var(--vert); min-height:32px; display:flex; align-items:center; }
  details.pourquoi p { margin:4px 0 0; }
  .leaflet-popup-content { font-family:inherit; font-size:.9rem; }
  .leaflet-popup-content ul { margin:4px 0 0; padding-left:18px; }
  .pilules button { min-height:44px; border-radius:22px; border:1.5px solid #9AA6A3; background:#fff; font:inherit; }
  .pilules button[aria-pressed=true] { background:var(--vert); border-color:var(--vert); color:#fff; font-weight:700; }
  .petit { font-size:.85rem; color:var(--gris); }
  .champ { display:flex; flex-direction:column; gap:6px; margin-top:12px; }
  .entete-res { display:flex; justify-content:space-between; align-items:center; gap:12px; }
  .offre h3 { margin:0; font-size:1.05rem; }
  .niveau { display:inline-block; padding:2px 10px; border-radius:12px; font-size:.8rem; font-weight:700; }
  .n3 { background:var(--vert-clair); color:var(--vert); } .n2 { background:#EEF0F2; color:#3B4655; }
  .n1 { background:#F4F1EA; color:#6A5A3A; }
  .nouveau { display:inline-block; margin-left:6px; padding:2px 10px; border-radius:12px; font-size:.8rem;
             font-weight:700; background:#D9480F; color:#fff; letter-spacing:.02em; }
  .analyse { background:var(--fond); border-radius:12px; padding:12px; margin-top:10px; font-size:.95rem; }
  .analyse ul { margin:4px 0 8px; padding-left:20px; }
  .ok { color:var(--vert); font-weight:700; } .ko { color:var(--rouge); font-weight:700; }
  textarea.lettre { width:100%; box-sizing:border-box; font:inherit; font-size:.95rem; line-height:1.45;
                    padding:12px; border:1px solid var(--bord); border-radius:12px; background:#fff; color:var(--texte); }
  .actions-lettre { display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-top:8px; }
  .resume { white-space:pre-wrap; overflow-wrap:anywhere; font-size:.95rem; line-height:1.45; padding:12px;
            border:1px solid var(--bord); border-radius:12px; background:#fff; color:var(--texte); margin-bottom:4px; }
  .erreur { background:#FBEAE4; color:#7A2E12; border-radius:10px; padding:10px 12px; margin-top:12px; }
  .cache { display:none; }
  a { color:var(--vert); }
</style>
</head>
<body>
<main>
  {% if protege %}<p style="margin:0 0 8px"><a href="./">← Accueil</a></p>{% endif %}
  <section id="ecran-depot">
    <h1>Trouvez les offres qui vous correspondent</h1>
    <p>Déposez votre CV : nous le comparons aux offres d'emploi du Forem près de chez vous.</p>
    <div class="bandeau">
      <strong>Votre CV n'est jamais enregistré.</strong>
      Il reste en mémoire le temps de votre visite et est effacé dès que vous fermez la page
      (au plus tard après {{ ttl }} minutes d'inactivité).
      {% if backend == 'claude' %}
      Pour classer les offres, les analyser et rédiger la lettre de motivation, le texte du CV est
      transmis au service d'IA Claude (Anthropic), sans votre e-mail, votre téléphone ni votre adresse.
      {% else %}
      L'analyse est faite sur notre serveur : votre CV n'est transmis à aucun service extérieur.
      {% endif %}
    </div>
    <p id="bloc-installer" class="cache" style="margin-top:12px">
      <button type="button" class="btn btn-contour" id="installer">Installer l'appli sur ce téléphone</button></p>
    <p id="aide-ios" class="bandeau cache" style="margin-top:12px">
      <button type="button" id="fermer-aide-ios" aria-label="Masquer cette aide"
              style="float:right;margin:-6px -4px 0 8px;border:none;background:none;font-size:1.4rem;line-height:1;cursor:pointer;color:inherit">×</button>
      <strong>Installer l'appli sur cet appareil :</strong> touchez le bouton
      <strong>Partager</strong>
      <svg width="16" height="18" viewBox="0 0 16 18" aria-hidden="true" style="vertical-align:-3px">
        <path d="M8 1v11M4 5l4-4 4 4M3 8H1.5v9h13V8H13" fill="none" stroke="currentColor"
              stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>
      puis <strong>« Sur l'écran d'accueil »</strong>.</p>

    <form id="formulaire">
      <div class="carte">
        <h2>1. Votre CV</h2>
        <label class="depot" for="cv" id="nom-fichier">Choisir mon CV<br>
          <span class="petit">PDF, scan ou photo (JPG, PNG) · 5 Mo maximum</span></label>
        <input type="file" id="cv" name="cv" accept="application/pdf,image/jpeg,image/png" required>
      </div>

      <div class="carte">
        <h2>2. Où cherchez-vous ?</h2>
        <button type="button" class="btn btn-contour" id="geo">Utiliser ma position</button>
        <p class="petit" id="geo-info"></p>
        <div class="champ">
          <label for="cp"><strong>ou code postal / commune</strong></label>
          <input type="text" id="cp" name="cp" placeholder="ex : 4141 ou Sprimont">
        </div>
        <div class="champ">
          <strong>Distance maximale</strong>
          <div class="pilules" id="rayons">
            <button type="button" data-r="10" aria-pressed="false">10 km</button>
            <button type="button" data-r="25" aria-pressed="true">25 km</button>
            <button type="button" data-r="50" aria-pressed="false">50 km</button>
            <button type="button" data-r="100" aria-pressed="false">100 km</button>
          </div>
        </div>
        <div class="champ">
          <label for="mots"><strong>Mot-clé (facultatif)</strong></label>
          <input type="text" id="mots" name="mots" placeholder="ex : technicien, magasinier...">
        </div>
        <div class="champ">
          <strong>Nombre d'offres à afficher</strong>
          <div class="pilules trois" id="nombres">
            <button type="button" data-n="30" aria-pressed="true">30</button>
            <button type="button" data-n="50" aria-pressed="false">50</button>
            <button type="button" data-n="100" aria-pressed="false">100</button>
          </div>
        </div>
      </div>

      <div id="erreur-depot" class="erreur cache"></div>
      <p style="margin-top:20px"><button type="submit" class="btn btn-plein" id="envoyer">Analyser mon CV</button></p>
    </form>
    <p class="petit">Offres : open data du Forem (ODWB). Pour postuler, vous êtes redirigé vers le site du Forem.<br>
      <strong>{{ synchro }}</strong><br>
      Analyse détaillée : {{ moteur }}<br>
      Version {{ version }}</p>
    {% if protege %}
    <form method="post" action="deconnexion"><button type="submit" class="lien-carte">Se déconnecter</button></form>
    {% endif %}
  </section>

  <section id="ecran-resultats" class="cache">
    <div class="entete-res">
      <button type="button" class="btn-rouge btn" id="recommencer">← Nouveau CV</button>
      <button type="button" class="btn-rouge btn" id="effacer">Effacer mes données</button>
    </div>
    <h1 id="titre-res"></h1>
    <p class="petit">Triées par pourcentage de correspondance avec votre CV (estimation indicative).
      Touchez « Analyser » pour le détail d'une offre.<br>
      <span id="synchro-res"></span></p>
    <div id="carte" role="region" aria-label="Carte des lieux de travail"></div>
    <p class="petit">Les points indiquent la commune du lieu de travail, pas l'adresse exacte de l'entreprise.</p>
    <div id="liste"></div>
  </section>
</main>

<script>
let coords = null, rayon = 25, nombre = 30, carte = null;
const $ = id => document.getElementById(id);

$('cv').addEventListener('change', e => {
  const f = e.target.files[0];
  if (f) $('nom-fichier').textContent = '✓ ' + f.name;
});

document.querySelectorAll('#rayons button').forEach(b => b.addEventListener('click', () => {
  document.querySelectorAll('#rayons button').forEach(x => x.setAttribute('aria-pressed', 'false'));
  b.setAttribute('aria-pressed', 'true');
  rayon = parseInt(b.dataset.r);
}));

document.querySelectorAll('#nombres button').forEach(b => b.addEventListener('click', () => {
  document.querySelectorAll('#nombres button').forEach(x => x.setAttribute('aria-pressed', 'false'));
  b.setAttribute('aria-pressed', 'true');
  nombre = parseInt(b.dataset.n);
}));

$('geo').addEventListener('click', () => {
  if (!navigator.geolocation) { $('geo-info').textContent = 'Géolocalisation non disponible.'; return; }
  $('geo-info').textContent = 'Recherche de votre position...';
  navigator.geolocation.getCurrentPosition(async pos => {
    // arrondi à ~1 km : assez pour les distances, jamais une adresse exacte
    coords = { lat: Math.round(pos.coords.latitude * 100) / 100,
               lon: Math.round(pos.coords.longitude * 100) / 100 };
    const r = await fetch(`api/lieu?lat=${coords.lat}&lon=${coords.lon}`).then(r => r.json());
    $('geo-info').textContent = `Position : ${r.lieu}. Pas correct ? Tapez votre code postal ci-dessous.`;
  }, () => { $('geo-info').textContent = 'Position refusée : indiquez votre code postal.'; });
});

$('cp').addEventListener('input', () => { coords = null; $('geo-info').textContent = ''; });

function erreur(id, msg) { const el = $(id); el.textContent = msg; el.classList.remove('cache'); }

// Une photo de téléphone pèse souvent 4 à 10 Mo : au-delà de la limite, le serveur
// coupe l'envoi et le navigateur n'affiche qu'une « connexion impossible ».
// On réduit donc les photos ici, avant l'envoi (largement assez net pour la lecture).
const MAX_OCTETS = {{ max_mo }} * 1024 * 1024;
async function preparerCv(fichier) {
  if (!fichier.type.startsWith('image/') || fichier.size < 1.5 * 1024 * 1024) return fichier;
  try {
    const img = await createImageBitmap(fichier, { imageOrientation: 'from-image' });
    const echelle = Math.min(1, 2800 / Math.max(img.width, img.height));
    const toile = document.createElement('canvas');
    toile.width = Math.round(img.width * echelle);
    toile.height = Math.round(img.height * echelle);
    toile.getContext('2d').drawImage(img, 0, 0, toile.width, toile.height);
    const blob = await new Promise(ok => toile.toBlob(ok, 'image/jpeg', 0.85));
    if (!blob) return fichier;
    return new File([blob], fichier.name.replace(/\.[^.]+$/, '') + '.jpg', { type: 'image/jpeg' });
  } catch { return fichier; }   // navigateur trop ancien : le serveur dira si c'est trop lourd
}

$('formulaire').addEventListener('submit', async e => {
  e.preventDefault();
  $('erreur-depot').classList.add('cache');
  if (!$('cv').files[0]) { erreur('erreur-depot', 'Choisissez d\'abord votre CV.'); return; }
  const cv = await preparerCv($('cv').files[0]);
  if (cv.size > MAX_OCTETS) {
    erreur('erreur-depot', `Fichier trop lourd (${(cv.size / 1048576).toFixed(1)} Mo, maximum {{ max_mo }} Mo). ` +
      'Pour un PDF, réenregistrez-le en « taille réduite » ou envoyez une photo du CV.');
    return;
  }
  const fd = new FormData();
  fd.append('cv', cv);
  fd.append('rayon', rayon);
  fd.append('mots', $('mots').value);
  fd.append('nb', nombre);
  if (coords) { fd.append('lat', coords.lat); fd.append('lon', coords.lon); }
  else if ($('cp').value.trim()) fd.append('cp', $('cp').value);
  else { erreur('erreur-depot', 'Indiquez votre position ou un code postal.'); return; }

  const bouton = $('envoyer');
  bouton.disabled = true;
  bouton.textContent = 'Analyse en cours... (un CV scanné peut prendre jusqu\'à une minute{{ attente_recherche }})';
  // Chaque étape a son propre message (avec le détail technique entre parenthèses),
  // pour savoir où ça coince : lecture du fichier, réseau, réponse du serveur ou affichage.
  const detail = ex => ` (${ex && ex.name || 'Erreur'} : ${ex && ex.message || ex})`;
  try {
    // On lit TOUT le fichier en mémoire et on envoie cette copie : sur Android, Chrome
    // relit sinon le fichier d'origine pendant l'envoi et l'annule si le fournisseur
    // (Téléchargements, Drive...) annonce une autre taille ou date -> « Failed to fetch ».
    try {
      const copie = new File([await cv.arrayBuffer()], cv.name, { type: cv.type || 'application/octet-stream' });
      fd.set('cv', copie);
    }
    catch (ex) { erreur('erreur-depot', 'Le fichier n\'a pas pu être lu sur cet appareil. ' +
                 'Copiez-le dans « Téléchargements » puis choisissez-le à nouveau.' + detail(ex)); return; }
    let r;
    try { r = await fetch('api/analyser', { method: 'POST', body: fd }); }
    catch (ex) { erreur('erreur-depot', 'Connexion impossible, réessayez.' + detail(ex)); return; }
    let data;
    try { data = await r.json(); }
    catch (ex) { erreur('erreur-depot', `Réponse inattendue du serveur (code ${r.status}), réessayez.`); return; }
    if (!r.ok) { erreur('erreur-depot', data.erreur || 'Erreur inattendue.'); return; }
    try { afficherResultats(data); }
    catch (ex) { console.error(ex); erreur('erreur-depot', 'Les résultats n\'ont pas pu être affichés.' + detail(ex)); }
  }
  finally { bouton.disabled = false; bouton.textContent = 'Analyser mon CV'; }
});

const NIVEAUX = { 3: 'Très pertinent', 2: 'Pertinent', 1: 'À voir' };

function el(tag, attrs = {}, ...enfants) {
  const n = document.createElement(tag);
  Object.entries(attrs).forEach(([k, v]) => k === 'class' ? n.className = v : n.setAttribute(k, v));
  enfants.forEach(c => n.append(c));
  return n;
}

function afficherResultats(data) {
  $('ecran-depot').classList.add('cache');
  $('ecran-resultats').classList.remove('cache');
  const affichees = data.nb < data.nb_trouvees ? `Les ${data.nb} meilleures sur ${data.nb_trouvees} offres`
                                               : `${data.nb} offre${data.nb > 1 ? 's' : ''}`;
  $('titre-res').textContent = `${affichees} à moins de ${data.rayon} km de ${data.lieu}`;
  $('synchro-res').textContent = (data.affine ? 'Classement affiné par l\'IA · ' : '') + (data.synchro || '');
  const liste = $('liste'); liste.innerHTML = '';
  if (!data.nb) liste.append(el('p', {}, 'Aucune offre trouvée : essayez une distance plus grande ou sans mot-clé.'));
  data.offres.forEach((o, i) => {
    const publiee = /^\d{4}-\d{2}-\d{2}$/.test(o.publiee || '')
      ? 'publiée le ' + o.publiee.slice(8, 10) + '/' + o.publiee.slice(5, 7) : '';
    const infos = [o.lieu, o.km != null ? o.km + ' km' : '', o.contrat, o.employeur, publiee].filter(Boolean).join(' · ');
    const zone = el('div');
    const btn = el('button', { type: 'button', class: 'btn btn-contour' }, 'Analyser cette offre');
    btn.addEventListener('click', () => analyser(i, btn, zone));
    const zoneResume = el('div');
    const btnResume = el('button', { type: 'button', class: 'btn btn-contour', style: 'margin-bottom:8px' },
                         'Résumé de l\'annonce');
    btnResume.addEventListener('click', () => resumer(i, btnResume, zoneResume));
    const voirCarte = el('button', { type: 'button', class: 'lien-carte' }, 'Voir sur la carte');
    voirCarte.addEventListener('click', () => montrerSurCarte(i));
    const fiche = el('article', { class: 'carte offre', id: `offre-${i}` },
      el('div', { class: 'tete-offre' },
        el('div', {},
          el('span', { class: `niveau n${o.niveau}` }, NIVEAUX[o.niveau]),
          o.nouveau ? el('span', { class: 'nouveau', title: 'Publiée ces derniers jours' }, 'Nouveau') : '',
          el('h3', {}, o.titre),
          el('p', { class: 'petit', style: 'margin:4px 0 4px' }, infos),
          o.pos ? voirCarte : ''),
        el('div', { class: `pct p${o.niveau}`, 'aria-label': `Correspondance ${o.pct} pour cent` }, `${o.pct}%`)),
      zoneResume, btnResume, zone, btn);
    fiche.querySelector('.tete-offre').style.marginBottom = '10px';
    if (o.pourquoi) {
      const details = el('details', { class: 'pourquoi' },
        el('summary', {}, 'Pourquoi ce score ?'), el('p', {}, o.pourquoi));
      fiche.insertBefore(details, zoneResume);
    }
    if (o.lien) fiche.append(el('p', { style: 'margin:10px 0 0' },
      el('a', { href: o.lien, target: '_blank', rel: 'noopener' }, 'Voir l\'offre sur le Forem ↗')));
    {% if protege %}
    const btnPostule = el('button', { type: 'button', class: 'btn btn-contour', style: 'margin-top:10px' });
    const dejaPostule = d => { btnPostule.disabled = true;
      btnPostule.textContent = `✓ Candidature du ${d.slice(8, 10)}/${d.slice(5, 7)} notée dans le carnet`; };
    btnPostule.textContent = 'J\'ai postulé : noter dans mon carnet';
    if (o.postulee) dejaPostule(o.postulee);
    btnPostule.addEventListener('click', async () => {
      btnPostule.disabled = true;
      let d = {};
      try { const r = await fetch(`api/postule/${i}`, { method: 'POST' }); d = await r.json(); } catch {}
      if (d.date) dejaPostule(d.date);
      else { btnPostule.disabled = false; btnPostule.textContent = d.erreur || 'Connexion impossible, réessayez'; }
    });
    fiche.append(btnPostule);
    {% endif %}
    liste.append(fiche);
  });
  window.scrollTo(0, 0);
  dessinerCarte(data);
}

// ---------------------------------------------------------------- Carte
const COULEURS = { 3: '#0B5E57', 2: '#5B6B7A', 1: '#A08A5C' };
let marqueurs = {};

function dessinerCarte(data) {
  if (typeof L === 'undefined') { $('carte').classList.add('cache'); return; }  // carte indisponible
  $('carte').classList.remove('cache');
  if (carte) { carte.remove(); carte = null; }
  marqueurs = {};
  carte = L.map('carte', { scrollWheelZoom: false });
  L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
    maxZoom: 18, attribution: '© contributeurs OpenStreetMap'
  }).addTo(carte);

  const centre = data.centre;
  L.circle(centre, { radius: data.rayon * 1000, color: '#0B5E57', weight: 1, fillOpacity: 0.04 }).addTo(carte);
  L.circleMarker(centre, { radius: 7, color: '#fff', weight: 2, fillColor: '#1C2430', fillOpacity: 1 })
    .addTo(carte).bindTooltip('Votre point de recherche');

  // Plusieurs offres dans la même commune : un seul point avec la liste
  const groupes = new Map();
  data.offres.forEach((o, i) => {
    if (!o.pos) return;
    const cle = o.pos.join(',');
    if (!groupes.has(cle)) groupes.set(cle, []);
    groupes.get(cle).push(i);
  });

  const points = [centre];
  groupes.forEach((indices, cle) => {
    const pos = cle.split(',').map(Number);
    const meilleur = Math.max(...indices.map(i => data.offres[i].niveau));
    const m = L.circleMarker(pos, {
      radius: Math.min(8 + (indices.length - 1) * 2, 16), color: '#fff', weight: 2,
      fillColor: COULEURS[meilleur], fillOpacity: 0.9
    }).addTo(carte);
    const contenu = el('div');
    contenu.append(el('strong', {}, data.offres[indices[0]].lieu || 'Lieu de travail'));
    const ul = el('ul');
    indices.sort((a, b) => data.offres[b].pct - data.offres[a].pct).forEach(i => {
      const lien = el('a', { href: `#offre-${i}` }, `${data.offres[i].pct}% · ${data.offres[i].titre}`);
      lien.addEventListener('click', ev => { ev.preventDefault(); allerVersOffre(i); });
      ul.append(el('li', {}, lien));
    });
    contenu.append(ul);
    m.bindPopup(contenu, { maxHeight: 200, maxWidth: 260 });
    indices.forEach(i => marqueurs[i] = m);
    points.push(pos);
  });

  carte.fitBounds(L.latLngBounds(points).pad(0.15));
  setTimeout(() => carte.invalidateSize(), 50);
}

function montrerSurCarte(i) {
  const m = marqueurs[i];
  if (!m || !carte) return;
  $('carte').scrollIntoView({ behavior: 'smooth', block: 'center' });
  carte.setView(m.getLatLng(), Math.max(carte.getZoom(), 12), { animate: false });
  m.openPopup();  // la carte se décale d'elle-même pour que la bulle tienne entièrement
}

function allerVersOffre(i) {
  const fiche = $(`offre-${i}`);
  if (!fiche) return;
  fiche.scrollIntoView({ behavior: 'smooth', block: 'start' });
  fiche.classList.add('surbrillance');
  setTimeout(() => fiche.classList.remove('surbrillance'), 2000);
}

async function analyser(i, btn, zone) {
  btn.disabled = true; btn.textContent = 'Analyse en cours {{ attente }}...';
  try {
    const r = await fetch(`api/detail/${i}`, { method: 'POST' });
    const d = await r.json();
    if (!r.ok) { zone.replaceChildren(el('div', { class: 'erreur' }, d.erreur)); btn.textContent = 'Réessayer'; btn.disabled = false; return; }
    const ul = items => { const u = el('ul'); items.forEach(t => u.append(el('li', {}, t))); return u; };
    const bloc = el('div', { class: 'analyse' });
    if (d.colle.length) bloc.append(el('div', { class: 'ok' }, '✓ Ce qui colle'), ul(d.colle));
    if (d.manque.length) bloc.append(el('div', { class: 'ko' }, '! Demandé, absent de votre CV'), ul(d.manque));
    if (d.note && d.note.length) bloc.append(el('strong', {}, 'À noter'), ul(d.note));
    if (!d.colle.length && !d.manque.length) bloc.append(el('p', { style: 'margin:0 0 6px' }, 'Aucune exigence précise repérée dans cette offre.'));
    if (d.conseil) bloc.append(el('strong', {}, 'Conseil'), el('p', { style: 'margin:4px 0 0' }, d.conseil));
    const po = d.postuler || {};
    const blocPostuler = el('div', { class: 'postuler' });
    if (po.lien || po.email || po.tel) {
      blocPostuler.append(el('strong', {}, 'Postuler'));
      if (po.contact) blocPostuler.append(el('p', { class: 'petit', style: 'margin:2px 0 6px' }, 'Contact : ' + po.contact));
      if (po.lien && /^https?:\/\//.test(po.lien))
        blocPostuler.append(el('a', { class: 'btn btn-plein lien-btn', href: po.lien, target: '_blank', rel: 'noopener' },
                               'Postuler en ligne ↗'));
      if (po.email)
        blocPostuler.append(el('a', { class: 'btn btn-contour lien-btn',
          href: 'mailto:' + po.email + '?subject=' + encodeURIComponent(po.objet || 'Candidature') }, 'Écrire à ' + po.email));
      if (po.tel)
        blocPostuler.append(el('a', { class: 'btn btn-contour lien-btn', href: 'tel:' + po.tel.replace(/[^\d+]/g, '') },
                               'Appeler le ' + po.tel));
      if (po.lien) blocPostuler.append(el('p', { class: 'petit', style: 'margin:4px 0 0' },
        'Si la page de candidature ne montre plus l\'offre, elle a été retirée chez le partenaire : vérifiez sur le Forem.'));
    }
    const zoneLettre = el('div');
    const btnLettre = el('button', { type: 'button', class: 'btn btn-contour', style: 'margin-top:10px' },
                         'Rédiger une lettre de motivation');
    btnLettre.addEventListener('click', () => rediger(i, btnLettre, zoneLettre));
    zone.replaceChildren(bloc, ...(blocPostuler.childElementCount ? [blocPostuler] : []), btnLettre, zoneLettre);
    btn.remove();
  } catch { btn.textContent = 'Réessayer'; btn.disabled = false; }
}

// Lit une réponse au fil de l'eau (une ligne JSON par morceau) ; appelle surMorceau(texte)
// à chaque morceau et renvoie la dernière ligne (le texte final).
async function lireFlux(r, surLigne) {
  const lecteur = r.body.getReader(), decodeur = new TextDecoder();
  let tampon = '', fin = null;
  for (;;) {
    const { value, done } = await lecteur.read();
    if (done) break;
    tampon += decodeur.decode(value, { stream: true });
    let n;
    while ((n = tampon.indexOf('\n')) >= 0) {
      const ligne = tampon.slice(0, n).trim(); tampon = tampon.slice(n + 1);
      if (!ligne) continue;
      const d = JSON.parse(ligne);
      if (surLigne(d)) fin = d;
    }
  }
  return fin;
}

function boutonCopier(libelle, texte) {
  const b = el('button', { type: 'button', class: 'btn btn-plein', style: 'font-size:1rem;min-height:48px' }, libelle);
  b.addEventListener('click', async () => {
    const valeur = typeof texte === 'function' ? texte() : texte;
    try { await navigator.clipboard.writeText(valeur); }
    catch {
      const t = el('textarea'); t.value = valeur; document.body.append(t); t.select();
      document.execCommand('copy'); t.remove();
    }
    b.textContent = 'Copié ✓'; setTimeout(() => b.textContent = libelle, 2000);
  });
  return b;
}

// Résumé de l'annonce : missions, profil et conditions, lus dans le texte complet du Forem.
async function resumer(i, btn, zone) {
  btn.disabled = true;
  const depart = Date.now();
  let etape = 'Lecture de l\'annonce';
  btn.textContent = `${etape} {{ attente_resume }}...`;
  const minuteur = setInterval(() => {
    btn.textContent = `${etape}... ${Math.round((Date.now() - depart) / 1000)} s`;
  }, 1000);
  const boite = el('div', { class: 'resume', 'aria-live': 'polite' });
  try {
    const r = await fetch(`api/resume/${i}`, { method: 'POST' });
    if (!r.ok) {
      let msg = 'Le résumé n\'a pas pu être fait, réessayez dans un instant.';
      try { msg = (await r.json()).erreur || msg; } catch {}
      clearInterval(minuteur);
      zone.replaceChildren(el('div', { class: 'erreur' }, msg)); btn.textContent = 'Réessayer'; btn.disabled = false; return;
    }
    const fin = await lireFlux(r, d => {
      if (d.t !== undefined) {
        if (!boite.isConnected) zone.replaceChildren(boite);
        etape = 'L\'IA résume l\'annonce';
        boite.textContent += d.t;
        return false;
      }
      return d.resume !== undefined;
    });
    clearInterval(minuteur);
    if (!fin) throw new Error('réponse incomplète');
    boite.textContent = fin.resume;
    const info = el('p', { class: 'petit', style: 'margin:6px 0' },
      fin.ia ? 'Résumé rédigé par l\'IA à partir du texte de l\'annonce sur le Forem : vérifiez les détails sur l\'offre.'
             : 'Texte de l\'annonce tel que le Forem le publie (résumé par l\'IA indisponible).');
    zone.replaceChildren(el('strong', {}, 'Résumé de l\'annonce'), info, boite,
                         el('div', { style: 'margin-top:8px' }, boutonCopier('Copier le résumé', () => boite.textContent)));
    btn.remove();
  } catch {
    clearInterval(minuteur);
    zone.replaceChildren(el('div', { class: 'erreur' }, 'Le résumé a été interrompu (connexion coupée ?).'));
    btn.textContent = 'Réessayer'; btn.disabled = false;
  }
}

// Lettre de motivation : rédigée par le serveur, modifiable ici, puis copiée ou téléchargée.
// Elle n'est enregistrée nulle part : fermer la page l'efface.
async function rediger(i, btn, zone) {
  btn.disabled = true; btn.textContent = 'Rédaction en cours {{ attente_lettre }}...';
  const depart = Date.now();
  let etape = 'L\'IA lit votre CV et l\'offre';
  const minuteur = setInterval(() => {
    btn.textContent = `${etape}... ${Math.round((Date.now() - depart) / 1000)} s`;
  }, 1000);
  const texte = el('textarea', { class: 'lettre', rows: '18', 'aria-label': 'Lettre de motivation (modifiable)' });
  try {
    const r = await fetch(`api/lettre/${i}`, { method: 'POST' });
    if (!r.ok) {
      let msg = 'La lettre n\'a pas pu être rédigée, réessayez dans un instant.';
      try { msg = (await r.json()).erreur || msg; } catch {}
      clearInterval(minuteur);
      zone.replaceChildren(el('div', { class: 'erreur' }, msg)); btn.textContent = 'Réessayer'; btn.disabled = false; return;
    }
    // Réponse au fil de l'eau : une ligne JSON par morceau de texte.
    texte.readOnly = true;
    const lecteur = r.body.getReader(), decodeur = new TextDecoder();
    let tampon = '', fin = null;
    for (;;) {
      const { value, done } = await lecteur.read();
      if (done) break;
      tampon += decodeur.decode(value, { stream: true });
      let n;
      while ((n = tampon.indexOf('\n')) >= 0) {
        const ligne = tampon.slice(0, n).trim(); tampon = tampon.slice(n + 1);
        if (!ligne) continue;
        const d = JSON.parse(ligne);
        if (d.debut !== undefined) { texte.value = d.debut; zone.replaceChildren(texte); }
        else if (d.t !== undefined) {
          etape = 'L\'IA écrit la lettre';
          const enBas = texte.scrollTop + texte.clientHeight >= texte.scrollHeight - 30;
          texte.value += d.t;
          if (enBas) texte.scrollTop = texte.scrollHeight;
        }
        else if (d.lettre !== undefined) fin = d;
      }
    }
    clearInterval(minuteur);
    if (!fin) throw new Error('réponse incomplète');
    texte.readOnly = false; texte.value = fin.lettre; texte.scrollTop = 0;
    const info = el('p', { class: 'petit', style: 'margin:6px 0' },
      (fin.ia ? 'Proposition rédigée par l\'IA à partir de votre CV : relisez-la et corrigez-la. '
              : 'Lettre modèle (sans IA) : personnalisez-la. ') +
      'Coordonnées et numéro de l\'offre repris de votre CV et du Forem : vérifiez-les et complétez ce qui reste [entre crochets]. Rien n\'est enregistré : copiez-la avant de fermer la page.');
    const copier = el('button', { type: 'button', class: 'btn btn-plein', style: 'font-size:1rem;min-height:48px' }, 'Copier la lettre');
    copier.addEventListener('click', async () => {
      try { await navigator.clipboard.writeText(texte.value); }
      catch { texte.select(); document.execCommand('copy'); }
      copier.textContent = 'Copiée ✓'; setTimeout(() => copier.textContent = 'Copier la lettre', 2000);
    });
    const telecharger = el('button', { type: 'button', class: 'btn btn-contour' }, 'Télécharger (.txt)');
    telecharger.addEventListener('click', () => {
      const blob = new Blob(['﻿' + texte.value], { type: 'text/plain;charset=utf-8' });
      const a = el('a', { href: URL.createObjectURL(blob), download: 'lettre-de-motivation.txt' });
      document.body.append(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(a.href), 1000);
    });
    zone.replaceChildren(info, texte, el('div', { class: 'actions-lettre' }, copier, telecharger));
    btn.remove();
  } catch {
    clearInterval(minuteur);
    zone.replaceChildren(el('div', { class: 'erreur' }, 'La rédaction a été interrompue (connexion coupée ?).'));
    btn.textContent = 'Réessayer'; btn.disabled = false;
  }
}

function effacer() { navigator.sendBeacon('api/effacer'); }

$('effacer').addEventListener('click', async () => {
  await fetch('api/effacer', { method: 'POST' });
  $('liste').innerHTML = '';
  if (carte) { carte.remove(); carte = null; }
  $('carte').classList.add('cache');
  $('titre-res').textContent = 'Vos données ont été effacées.';
});

$('recommencer').addEventListener('click', () => {
  effacer();
  $('ecran-resultats').classList.add('cache');
  $('ecran-depot').classList.remove('cache');
});

// Fermeture de l'onglet / de la page : effacement immédiat du cache
window.addEventListener('pagehide', effacer);

// Appli installable : bouton « Installer l'appli » quand le navigateur le permet
let invitation = null;
window.addEventListener('beforeinstallprompt', e => {
  e.preventDefault(); invitation = e; $('bloc-installer').classList.remove('cache');
});
$('installer').addEventListener('click', async () => {
  if (!invitation) return;
  invitation.prompt();
  await invitation.userChoice;
  invitation = null; $('bloc-installer').classList.add('cache');
});
window.addEventListener('appinstalled', () => $('bloc-installer').classList.add('cache'));

// iPhone / iPad : pas de bouton d'installation possible (Apple ne le permet pas),
// on explique le geste « Partager -> Sur l'écran d'accueil » tant que l'appli n'est pas installée.
const estIOS = /iPad|iPhone|iPod/.test(navigator.userAgent) ||
               (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);   // iPad récent
const dejaInstallee = window.navigator.standalone === true ||
                      window.matchMedia('(display-mode: standalone)').matches;
let aideMasquee = false;
try { aideMasquee = localStorage.getItem('cvm-aide-ios') === 'masquee'; } catch (_) {}
if (estIOS && !dejaInstallee && !aideMasquee) $('aide-ios').classList.remove('cache');
$('fermer-aide-ios').addEventListener('click', () => {
  $('aide-ios').classList.add('cache');
  try { localStorage.setItem('cvm-aide-ios', 'masquee'); } catch (_) {}
});
if ('serviceWorker' in navigator) navigator.serviceWorker.register('sw.js').catch(() => {});
</script>
</body>
</html>
"""


if __name__ == "__main__":
    # 127.0.0.1 : accessible uniquement par Apache. Jamais debug=True en public.
    if HOST not in ("127.0.0.1", "localhost"):
        print(f"  !! Écoute sur {HOST} sans HTTPS : les CV circulent en clair sur le réseau. "
              "Réservé aux tests en réseau local.")
    app.run(host=HOST, port=PORT, debug=False, threaded=True)
