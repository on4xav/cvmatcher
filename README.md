# CV Matcher

Application web (Flask) qui compare un CV aux offres d'emploi publiques du Forem
(open data ODWB) autour d'un lieu, et les classe par pertinence.

- **Zéro stockage** : le CV est lu en mémoire, jamais écrit sur disque ; la session
  (en RAM) est effacée à la fermeture de la page ou après 20 min d'inactivité.
- **Classement local** : métier, vocabulaire (TF-IDF) et exigences (permis, VCA, langues…).
- **Analyse détaillée** d'une offre : IA locale Ollama, API Claude, ou mots-clés sans IA.
- **CV scannés / photos** : OCR local avec Tesseract (facultatif).

## Installation (Linux / Raspberry Pi)

```bash
python3 -m venv venv
venv/bin/pip install flask requests pdfplumber scikit-learn pillow gunicorn
sudo apt install tesseract-ocr tesseract-ocr-fra   # facultatif, pour les CV scannés
```

`BE.txt` (codes postaux belges, [GeoNames](https://www.geonames.org/), CC BY 4.0) est inclus.
Les offres sont téléchargées automatiquement au premier démarrage (`offres_cache.json`).

## Lancement

```bash
./lancer.sh                      # test en réseau local (HOST=0.0.0.0, sans HTTPS)
venv/bin/gunicorn -w 1 --threads 8 -b 127.0.0.1:8001 --timeout 300 cv_matcher_public:app
```

En production, publier derrière un proxy HTTPS (Apache) et garder **un seul processus**
(le cache des sessions est en mémoire).

## Variables d'environnement principales

| Variable | Défaut | Rôle |
|---|---|---|
| `LLM_BACKEND` | `auto` | `auto`, `ollama`, `claude` ou `motscles` |
| `OLLAMA_MODEL` | `qwen2.5:3b` | modèle local |
| `ANTHROPIC_API_KEY` | – | requis pour `claude` (le CV est alors envoyé à Anthropic) |
| `HOST` / `PORT` | `127.0.0.1` / `8001` | adresse d'écoute |
| `TRUST_PROXY` | `1` si HOST=127.0.0.1 | se fier aux en-têtes X-Forwarded-* |
| `OFFRES_MAJ_HEURES` | `6` | fréquence de mise à jour des offres |
| `MAX_CV_PAR_IP` / `FENETRE_IP_MIN` | `10` / `10` | envois de CV max par IP et par fenêtre |
| `LECTURES_SIMULTANEES` | `2` | lectures de CV (OCR) en parallèle |
