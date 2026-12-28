"""
carnet.py — Carnet de bord des recherches d'emploi (candidatures, relances, entretiens...),
à imprimer ou à exporter pour justifier ses démarches auprès du Forem.

Contrairement au CV, le carnet est ENREGISTRÉ sur le serveur : un fichier SQLite
(JOURNAL_FICHIER, défaut carnet.db à côté du programme), jamais envoyé sur GitHub ni à l'IA.
Il n'existe que si le site est protégé par un mot de passe (deploy/mot_de_passe.sh) ; toutes
les personnes qui ont ce mot de passe voient le même carnet.
"""

import csv
import io
import os
import re
import sqlite3
import threading
import time
from contextlib import closing
from datetime import date
from pathlib import Path

from flask import Blueprint, Response, abort, current_app, redirect, render_template_string, request, url_for

FICHIER = Path(os.environ.get("JOURNAL_FICHIER", Path(__file__).parent / "carnet.db"))

TYPES = ("Candidature", "Relance", "Entretien", "Réponse reçue", "Contact / réseau", "Agence d'intérim",
         "Salon / job day", "Formation", "Rendez-vous Forem", "Autre")
MOYENS = ("", "E-mail", "Site internet", "Téléphone", "Sur place", "Courrier", "Visioconférence")
RESULTATS = ("", "En attente", "Entretien obtenu", "Refus", "Sans réponse", "Engagé(e)")
# champ -> longueur maximale
TEXTES = {"employeur": 120, "poste": 160, "contact": 120, "reference": 60, "lien": 500, "notes": 1000}
CHAMPS = ("date", "type", "employeur", "poste", "moyen", "contact", "reference", "lien", "resultat", "notes")

bp = Blueprint("carnet", __name__)
_VERROU = threading.Lock()


def _base() -> sqlite3.Connection:
    if not FICHIER.exists():                               # lisible par le seul utilisateur du service
        os.close(os.open(FICHIER, os.O_CREAT | os.O_RDWR, 0o600))
    db = sqlite3.connect(FICHIER, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE IF NOT EXISTS actions (id INTEGER PRIMARY KEY AUTOINCREMENT, "
               + ", ".join(f"{c} TEXT NOT NULL DEFAULT ''" for c in CHAMPS)
               + ", cree_le TEXT NOT NULL, modifie_le TEXT NOT NULL DEFAULT '')")
    return db


def _date_valide(v: str) -> str:
    try:
        d = date.fromisoformat((v or "").strip())
    except ValueError:
        return ""
    return d.isoformat() if 2000 <= d.year <= 2100 else ""


def _lire_formulaire(f) -> tuple[dict, str]:
    """(valeurs nettoyées, message d'erreur)"""
    v = {c: (f.get(c) or "").replace("\r\n", "\n").strip()[:n] for c, n in TEXTES.items()}
    v["date"] = _date_valide(f.get("date"))
    for champ, choix in (("type", TYPES), ("moyen", MOYENS), ("resultat", RESULTATS)):
        v[champ] = f.get(champ) if f.get(champ) in choix else choix[0]
    if not v["date"]:
        return v, "Indiquez une date valide."
    if v["lien"] and not re.fullmatch(r"https?://\S+", v["lien"]):
        return v, "Le lien doit commencer par http:// ou https://"
    if not (v["employeur"] or v["poste"] or v["notes"]):
        return v, "Indiquez au moins un employeur, un poste ou une note."
    return v, ""


def ajouter(v: dict) -> int:
    with closing(_base()) as db, db:
        return db.execute(f"INSERT INTO actions ({', '.join(CHAMPS)}, cree_le) VALUES ({', '.join('?' * 11)})",
                          [v.get(c, "") for c in CHAMPS] + [time.strftime("%Y-%m-%d %H:%M")]).lastrowid


def candidatures() -> dict:
    """{numéro d'offre du Forem: date} des candidatures déjà notées."""
    with closing(_base()) as db:
        return {r["reference"]: r["date"] for r in db.execute(
            "SELECT reference, date FROM actions WHERE type = 'Candidature' AND reference != '' ORDER BY date DESC")}


def noter_candidature(offre: dict) -> str:
    """Bouton « J'ai postulé » de CV Matcher. Renvoie la date notée ; deux clics ne font qu'une ligne."""
    numero = offre.get("numero") or ""
    reference = f"Forem {numero}" if numero else ""
    with _VERROU:
        deja = candidatures().get(reference) if reference else None
        if deja:
            return deja
        lien = offre.get("lien") or ""
        jour = date.today().isoformat()
        ajouter({"date": jour, "type": "Candidature", "resultat": "En attente",
                 "employeur": (offre.get("employeur") or "")[:120],
                 "poste": " ".join((offre.get("titre") or "").split())[:160], "reference": reference,
                 "lien": lien[:500] if re.fullmatch(r"https?://\S+", lien) else "",
                 "notes": f"Lieu : {offre['lieu']}"[:1000] if offre.get("lieu") else ""})
        return jour


def _choisir(du: str, au: str) -> list:
    with closing(_base()) as db:
        return db.execute("SELECT * FROM actions WHERE date >= ? AND date <= ? ORDER BY date DESC, id DESC",
                          (du or "0000", au or "9999")).fetchall()


def _jour(iso: str) -> str:
    return f"{iso[8:10]}/{iso[5:7]}/{iso[:4]}" if iso else ""


@bp.before_request
def exiger_protection():
    """Des données personnelles enregistrées : jamais sur un site ouvert à tous."""
    if not current_app.config.get("ACCES_PROTEGE"):
        abort(404)


def _page(valeurs=None, erreur="", modifier=None, code=200):
    du, au = _date_valide(request.args.get("du")), _date_valide(request.args.get("au"))
    actions = _choisir(du, au)
    totaux = {}
    for a in actions:
        totaux[a["type"]] = totaux.get(a["type"], 0) + 1
    if du or au:
        periode = " ".join(x for x in (f"du {_jour(du)}" if du else "", f"au {_jour(au)}" if au else "") if x)
    else:
        periode = f"du {_jour(actions[-1]['date'])} au {_jour(actions[0]['date'])}" if actions else ""
    aujourdhui = date.today().isoformat()
    html = render_template_string(
        PAGE, actions=actions, totaux=sorted(totaux.items(), key=lambda t: -t[1]), periode=periode, du=du, au=au,
        v=valeurs or {"date": aujourdhui, "type": "Candidature"}, erreur=erreur, modifier=modifier, jour=_jour,
        aujourdhui=_jour(aujourdhui), types=TYPES, moyens=MOYENS, resultats=RESULTATS, max=TEXTES)
    return html, code, {"Cache-Control": "no-store"}


@bp.route("/carnet", methods=["GET", "POST"])
def page():
    if request.method == "POST":
        v, erreur = _lire_formulaire(request.form)
        if erreur:
            return _page(v, erreur, code=400)
        ajouter(v)
        return redirect(url_for("carnet.page"))
    return _page()


@bp.route("/carnet/<int:i>", methods=["GET", "POST"])
def modifier(i):
    with closing(_base()) as db:
        a = db.execute("SELECT * FROM actions WHERE id = ?", (i,)).fetchone()
    if not a:
        return redirect(url_for("carnet.page"))
    if request.method == "GET":
        return _page(dict(a), modifier=i)
    v, erreur = _lire_formulaire(request.form)
    if erreur:
        return _page(v, erreur, modifier=i, code=400)
    with closing(_base()) as db, db:
        db.execute(f"UPDATE actions SET {', '.join(c + ' = ?' for c in CHAMPS)}, modifie_le = ? WHERE id = ?",
                   [v[c] for c in CHAMPS] + [time.strftime("%Y-%m-%d %H:%M"), i])
    return redirect(url_for("carnet.page"))


@bp.route("/carnet/<int:i>/supprimer", methods=["POST"])
def supprimer(i):
    with closing(_base()) as db, db:
        db.execute("DELETE FROM actions WHERE id = ?", (i,))
    return redirect(url_for("carnet.page"))


@bp.route("/carnet/export.csv")
def exporter():
    def cellule(x):
        x = str(x or "")
        return "'" + x if x[:1] in "=+-@\t" and x else x  # Excel ne doit pas y voir une formule
    sortie = io.StringIO()
    w = csv.writer(sortie, delimiter=";")                  # séparateur d'Excel en français
    w.writerow(["Date", "Action", "Employeur", "Poste", "Moyen", "Contact", "Référence", "Lien", "Résultat",
                "Notes", "Enregistré le", "Modifié le"])
    for a in _choisir(_date_valide(request.args.get("du")), _date_valide(request.args.get("au"))):
        w.writerow([_jour(a["date"])] + [cellule(a[c]) for c in CHAMPS[1:]] + [a["cree_le"], a["modifie_le"]])
    return Response("\ufeff" + sortie.getvalue(), mimetype="text/csv", headers={
        "Content-Disposition": f"attachment; filename=carnet-de-bord-{date.today().isoformat()}.csv",
        "Cache-Control": "no-store"})


PAGE = r"""<!doctype html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Carnet de bord – recherche d'emploi</title>
<meta name="robots" content="noindex"><meta name="theme-color" content="#0B5E57">
<link rel="icon" type="image/png" sizes="192x192" href="{{ url_for('static', filename='icone-192.png') }}">
<style>
  :root { --vert:#0B5E57; --bord:#DDDAD2; --gris:#4A5563; }
  * { box-sizing:border-box; }
  body { margin:0; background:#F6F5F1; color:#1C2430; font:16px/1.5 "Atkinson Hyperlegible",system-ui,sans-serif; }
  main { max-width:1000px; margin:0 auto; padding:20px 16px 40px; }
  h1 { font-size:1.7rem; line-height:1.2; margin:10px 0 4px; }
  a { color:var(--vert); }
  .petit { font-size:.85rem; color:var(--gris); margin:4px 0; }
  .carte { background:#fff; border:1px solid var(--bord); border-radius:16px; padding:16px; margin-top:16px; }
  summary { cursor:pointer; font-weight:700; color:var(--vert); font-size:1.1rem; min-height:32px; }
  .grille { display:grid; grid-template-columns:repeat(auto-fit,minmax(210px,1fr)); gap:12px; margin-top:12px; }
  label { display:block; font-weight:700; font-size:.95rem; }
  .large { grid-column:1/-1; }
  input, select, textarea { display:block; width:100%; min-height:46px; margin-top:4px; padding:8px 12px; font:inherit;
          font-weight:400; border:1.5px solid #9AA6A3; border-radius:10px; background:#fff; color:inherit; }
  .btn { display:inline-flex; align-items:center; justify-content:center; min-height:46px; padding:0 18px; font:inherit;
         font-weight:700; border-radius:12px; border:1.5px solid var(--vert); background:#fff; color:var(--vert);
         cursor:pointer; text-decoration:none; }
  .plein { background:var(--vert); color:#fff; }
  .barre { display:flex; flex-wrap:wrap; gap:8px; align-items:flex-end; margin-top:12px; }
  .barre label { flex:1 1 130px; }
  .erreur { background:#FBEAE4; color:#7A2E12; border-radius:10px; padding:10px 12px; margin:12px 0 0; }
  table { width:100%; border-collapse:collapse; font-size:.92rem; }
  th, td { text-align:left; vertical-align:top; padding:8px; border-bottom:1px solid var(--bord); overflow-wrap:anywhere; }
  th { color:var(--gris); font-size:.85rem; }
  .date { white-space:nowrap; }
  .notes { white-space:pre-line; color:var(--gris); font-size:.88rem; }
  .outils { white-space:nowrap; } .outils form { display:inline; }
  .lien { background:none; border:none; padding:6px 4px; font:inherit; color:#A3401A; text-decoration:underline; cursor:pointer; }
  .imprime { display:none; }
  @media screen and (max-width:700px) {
    thead { display:none; } tr { display:block; padding:10px 0; border-bottom:1px solid var(--bord); }
    td { display:block; border:none; padding:2px 0; } td:empty { display:none; }
    .poste { font-weight:700; }
  }
  @page { size:A4 landscape; margin:12mm; }
  @media print {
    body { background:#fff; font-size:10.5pt; } main { max-width:none; padding:0; }
    .ecran { display:none !important; } .imprime { display:block; }
    .carte { border:none; padding:0; border-radius:0; } thead { display:table-header-group; }
    tr { break-inside:avoid; } th, td { border:1px solid #999; padding:4px 6px; } a { color:inherit; }
  }
</style></head><body><main>
<p class="ecran" style="margin:0"><a href="{{ url_for('accueil') }}">← Accueil</a></p>
<h1>Carnet de bord – recherche d'emploi</h1>
<p class="imprime" id="nom-imprime"></p>
{% if actions %}<p style="margin:4px 0"><strong>{{ actions|length }} action{{ 's' if actions|length > 1 }}</strong> {{ periode }} :
  {% for t, n in totaux %}{{ t }} ({{ n }}){{ ', ' if not loop.last }}{% endfor %}</p>{% endif %}
<p class="imprime petit">Document établi le {{ aujourdhui }} à partir de mon carnet de bord personnel.</p>

<details class="carte ecran" {{ 'open' if modifier or erreur or not actions }}>
  <summary>{{ "Modifier l'action" if modifier else "+ Ajouter une action" }}</summary>
  {% if erreur %}<p class="erreur" role="alert">{{ erreur }}</p>{% endif %}
  <form method="post" action="{{ url_for('carnet.modifier', i=modifier) if modifier else url_for('carnet.page') }}">
    {% macro liste(nom, choix) %}<select name="{{ nom }}">{% for c in choix %}<option value="{{ c }}" {{ 'selected' if v[nom] == c }}>{{ c or '—' }}</option>{% endfor %}</select>{% endmacro %}
    {% macro texte(nom, aide='') %}<input name="{{ nom }}" value="{{ v[nom] or '' }}" maxlength="{{ max[nom] }}" placeholder="{{ aide }}">{% endmacro %}
    <div class="grille">
      <label>Date<input type="date" name="date" value="{{ v.date }}" required></label>
      <label>Action{{ liste('type', types) }}</label>
      <label>Employeur ou organisme{{ texte('employeur') }}</label>
      <label>Poste{{ texte('poste') }}</label>
      <label>Moyen utilisé{{ liste('moyen', moyens) }}</label>
      <label>Personne de contact{{ texte('contact') }}</label>
      <label>Référence de l'offre{{ texte('reference', 'ex : Forem 2152898') }}</label>
      <label>Résultat{{ liste('resultat', resultats) }}</label>
      <label class="large">Lien{{ texte('lien', 'https://…') }}</label>
      <label class="large">Notes<textarea name="notes" rows="3" maxlength="{{ max.notes }}">{{ v.notes or '' }}</textarea></label>
    </div>
    <div class="barre"><button class="btn plein">Enregistrer</button>
      {% if modifier %}<a class="btn" href="{{ url_for('carnet.page') }}">Annuler</a>{% endif %}</div>
  </form>
</details>

<div class="carte ecran">
  <strong>Pour le Forem : choisir la période, puis imprimer ou exporter</strong>
  <form class="barre" method="get" action="{{ url_for('carnet.page') }}">
    <label>Du<input type="date" name="du" value="{{ du }}"></label>
    <label>Au<input type="date" name="au" value="{{ au }}"></label>
    <button class="btn">Afficher</button>
    {% if du or au %}<a class="btn" href="{{ url_for('carnet.page') }}">Tout</a>{% endif %}
  </form>
  <label style="margin-top:12px">Votre nom, imprimé en haut du document<input id="nom" autocomplete="name" maxlength="120"></label>
  <p class="petit">Le nom reste sur cet appareil.</p>
  <div class="barre"><button type="button" class="btn plein" id="imprimer">Imprimer / PDF</button>
    <a class="btn" href="{{ url_for('carnet.exporter', du=du or none, au=au or none) }}">Exporter (Excel)</a></div>
</div>

<div class="carte">
{% if actions %}
<table><thead><tr><th>Date</th><th>Action</th><th>Employeur</th><th>Poste et détails</th><th>Moyen / contact</th><th>Résultat</th><th class="ecran"></th></tr></thead><tbody>
{% for a in actions %}<tr>
  <td class="date">{{ jour(a.date) }}</td><td>{{ a.type }}</td><td>{{ a.employeur }}</td>
  <td><span class="poste">{{ a.poste }}</span>
    {%- if a.reference or a.lien %}<div class="petit">{% if a.lien %}<a href="{{ a.lien }}" target="_blank" rel="noopener noreferrer">{{ a.reference or "Voir l'offre" }}</a>{% else %}{{ a.reference }}{% endif %}</div>{% endif %}
    {%- if a.notes %}<div class="notes">{{ a.notes }}</div>{% endif %}</td>
  <td>{{ [a.moyen, a.contact]|select|join(' – ') }}</td><td>{{ a.resultat }}</td>
  <td class="outils ecran"><a href="{{ url_for('carnet.modifier', i=a.id) }}">Modifier</a>
    <form method="post" action="{{ url_for('carnet.supprimer', i=a.id) }}" class="suppr"><button class="lien">Supprimer</button></form></td>
</tr>{% endfor %}</tbody></table>
{% else %}<p style="margin:0">{{ 'Aucune action sur cette période.' if du or au else 'Le carnet est vide : ajoutez votre première action.' }}</p>{% endif %}
</div>
</main><script>
const nom = document.getElementById('nom'), imprime = document.getElementById('nom-imprime');
try { nom.value = localStorage.getItem('cvm-carnet-nom') || ''; } catch (_) {}
const reprendre = () => { imprime.textContent = nom.value ? 'Nom : ' + nom.value : ''; };
reprendre();
nom.addEventListener('input', () => { reprendre(); try { localStorage.setItem('cvm-carnet-nom', nom.value); } catch (_) {} });
document.getElementById('imprimer').addEventListener('click', () => window.print());
document.querySelectorAll('.suppr').forEach(f => f.addEventListener('submit', e => {
  if (!confirm('Supprimer définitivement cette action du carnet ?')) e.preventDefault();
}));
</script></body></html>"""
