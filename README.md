# CV Matcher

Application web (Flask) qui compare un CV aux offres d'emploi publiques du Forem
(open data ODWB) autour d'un lieu, et les classe par pertinence.

- **Zéro stockage** : le CV est lu en mémoire, jamais écrit sur disque ; la session
  (en RAM) est effacée à la fermeture de la page ou après 20 min d'inactivité.
- **Classement local** : métier, vocabulaire (TF-IDF) et exigences (permis, VCA, langues…).
- **Analyse détaillée** d'une offre : IA locale Ollama, API Claude, ou mots-clés sans IA.
- **Lettre de motivation** : après l'analyse d'une offre, un brouillon adapté au CV et à l'offre
  (modifiable, à copier ou télécharger ; rien n'est enregistré).
- **Carnet de bord** (site protégé par mot de passe) : démarches de recherche d'emploi, à imprimer
  ou exporter pour le Forem. Contrairement au CV, il est enregistré, dans `carnet.db` sur le serveur.
- **CV scannés / photos** : OCR local avec Tesseract (facultatif).
- **Installable sur téléphone** (PWA) depuis Chrome.

## Installation (Linux / Raspberry Pi)

```bash
sudo git clone https://github.com/on4xav/cvmatcher.git /opt/cvmatcher
sudo chown -R $USER: /opt/cvmatcher
cd /opt/cvmatcher
sudo deploy/installer.sh
sudo apt install tesseract-ocr tesseract-ocr-fra   # facultatif, pour les CV scannés
```

`installer.sh` crée l'environnement Python, le fichier de réglages `.env`, et installe :

- **`cvmatcher.service`** : démarre l'application au boot et la relance si elle s'arrête ;
- **`cvmatcher-maj.timer`** : vérifie GitHub toutes les heures ; s'il y a une nouvelle
  version, la télécharge, installe les bibliothèques ajoutées et redémarre l'application.
  Les fichiers modifiés à la main sur le serveur ne sont jamais écrasés (mise à jour annulée).

```bash
systemctl status cvmatcher                  # état
journalctl -u cvmatcher -f                  # journal de l'application
journalctl -u cvmatcher-maj                 # historique des mises à jour
sudo deploy/mettre_a_jour.sh                # forcer une mise à jour tout de suite
sudo systemctl disable --now cvmatcher-maj.timer   # couper les mises à jour automatiques
```

### HTTPS avec DuckDNS (port 443 déjà utilisé, ex. par Home Assistant)

```bash
sudo deploy/https.sh ton-nom.duckdns.org        # port 8443 par défaut
```

Installe [Caddy](https://caddyserver.com/) avec le module DuckDNS : le certificat
Let's Encrypt est obtenu et renouvelé par validation DNS (jeton DuckDNS demandé au clavier,
stocké dans `/etc/caddy/duckdns.env`), sans les ports 80/443. CV Matcher repasse en
`HOST=127.0.0.1` : il n'est plus joignable qu'en HTTPS. Sur la box, rediriger le port TCP
8443 vers le Raspberry. Adresse : `https://ton-nom.duckdns.org:8443`.

### Protéger l'accès par un mot de passe (facultatif)

```bash
sudo deploy/mot_de_passe.sh             # demande l'identifiant et le mot de passe
sudo deploy/mot_de_passe.sh --retirer   # rouvre le site à tous
```

Un seul compte, commun à toutes les personnes autorisées. Seule une empreinte du mot de passe
est enregistrée dans `.env`. La connexion dure 30 jours par appareil ; changer le mot de passe
déconnecte tout le monde. Cinq essais par adresse IP et par quart d'heure. À utiliser en HTTPS.

### Carnet de bord

Une fois le mot de passe choisi, l'accueil montre deux tuiles : CV Matcher et le carnet de bord.
Toutes les personnes qui ont le mot de passe voient **le même** carnet. Il est enregistré dans
`carnet.db` (jamais sur GitHub) : à sauvegarder, par exemple avec le bouton « Exporter ».

## Appli sur téléphone (PWA, recommandé)

Le site est installable comme une appli (HTTPS requis) : dans Chrome, bouton
« Installer l'appli sur ce téléphone » sur la page, ou menu ⋮ → « Installer l'application ».
Icône sur l'écran d'accueil, plein écran, toujours à jour, aucun avertissement Play Protect.
Le service worker (`/sw.js`) n'affiche qu'une page « hors connexion » : il ne met rien en cache.

## Appli Android (Obtainium) — remplacée par la PWA

Google Play Protect bloque cet APK (« Appli dangereuse bloquée ») : appli inconnue, signée
avec une clé personnelle, qui affiche un site sur duckdns.org. Conservé pour mémoire.

`android/` contient une appli qui affiche le site en plein écran, avec le choix du CV
(fichier PDF ou photo prise avec l'appareil photo), la position du téléphone, et les offres
du Forem ouvertes dans le navigateur. Le site se met à jour tout seul ; l'APK n'est
recompilé que quand `android/` change (GitHub Actions publie alors une Release `v1.0.N`).

- Clé de signature, **une seule fois** : `powershell -ExecutionPolicy Bypass -File android\creer_cle.ps1`
  (clé rangée dans `%USERPROFILE%\cles-android\`, à sauvegarder avec son mot de passe).
- Sur le téléphone : Obtainium → Ajouter → `https://github.com/on4xav/cvmatcher`.

`BE.txt` (codes postaux belges, [GeoNames](https://www.geonames.org/), CC BY 4.0) est inclus.
Les offres sont téléchargées automatiquement au premier démarrage (`offres_cache.json`).

## Lancement manuel (sans service)

```bash
./lancer.sh                      # test en réseau local (HOST=0.0.0.0, sans HTTPS)
```

En production, publier derrière un proxy HTTPS (Apache) et garder **un seul processus**
(le cache des sessions est en mémoire).

## Variables d'environnement principales

| Variable | Défaut | Rôle |
|---|---|---|
| `LLM_BACKEND` | `auto` | `auto`, `ollama`, `claude` ou `motscles` |
| `OLLAMA_MODEL` | `qwen2.5:3b` | modèle local |
| `OLLAMA_THREADS` | cœurs − 1 | cœurs donnés au modèle local (`0` = tous) ; Ollama tourne aussi avec une priorité plus basse que le site |
| `ANTHROPIC_API_KEY` | – | requis pour `claude` (le CV est alors envoyé à Anthropic) |
| `CLAUDE_MODEL` / `EFFORT_CLAUDE` | `claude-haiku-5-5` / `low` | modèle Claude et profondeur de sa réflexion |
| `HOST` / `PORT` | `127.0.0.1` / `8001` | adresse d'écoute |
| `TRUST_PROXY` | `1` si HOST=127.0.0.1 | se fier aux en-têtes X-Forwarded-* |
| `SITE_LOGIN` / `SITE_MDP_HASH` | – | accès protégé, écrits par `deploy/mot_de_passe.sh` (vides = site ouvert) |
| `CONNEXION_JOURS` | `30` | durée d'une connexion |
| `JOURNAL_FICHIER` | `carnet.db` | fichier du carnet de bord |
| `OFFRES_MAJ_HEURE` | `5` | heure fixe du téléchargement quotidien des offres (vide = toutes les `OFFRES_MAJ_HEURES` heures) |
| `OFFRES_NOUVELLES_JOURS` | `2` | badge « Nouveau » sur les offres publiées depuis N jours (aujourd'hui et hier) |
| `OFFRES_MAJ_HEURES` | `6` | fréquence de mise à jour des offres, si `OFFRES_MAJ_HEURE` est vide |
| `MAX_CV_PAR_IP` / `FENETRE_IP_MIN` | `10` / `10` | envois de CV max par IP et par fenêtre |
| `LECTURES_SIMULTANEES` | `2` | lectures de CV (OCR) en parallèle |
| `MAX_ANALYSES` | `10` | analyses IA max par session |
| `MAX_LETTRES` | `5` | lettres de motivation max par session |
| `MAX_RESUMES` | `15` | résumés d'annonce max par session |
| `AFFINER_IA` / `AFFINER_OFFRES` | `1` / `60` | avec l'API Claude : classement affiné par l'IA sur les N meilleures offres, et au moins sur toutes celles affichées (`0` = désactivé) |

Une analyse ou une lettre déjà faite pendant la visite n'est pas recalculée (ni décomptée) : si la connexion se coupe pendant l'attente, « Réessayer » reprend le résultat.
