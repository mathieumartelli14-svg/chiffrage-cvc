"""
=============================================================================
 MODULE CHIFFRAGE CVC — SCAFFOLD
=============================================================================
"""

import base64
import json
import hashlib
import os
import re
import secrets as pysecrets
import smtplib
import ssl
import tempfile
from email.message import EmailMessage
from html.parser import HTMLParser
from collections import OrderedDict
from datetime import date, datetime, timedelta
from io import BytesIO, StringIO
from pathlib import Path

import pandas as pd
import streamlit as st
import streamlit.components.v1 as _components
try:
    from streamlit_quill import st_quill
    _QUILL_OK = True
except Exception:   # module optionnel : repli sur l'éditeur par clic si indisponible
    _QUILL_OK = False
try:
    from facturx import generate_from_binary as _facturx_generate
    _FACTURX_OK = True
except Exception:   # module optionnel : l'export Factur-X est masqué s'il est absent
    _FACTURX_OK = False
from fpdf import FPDF
from sqlalchemy import create_engine, inspect, text

# Éditeur de texte riche « maison » (composant Streamlit) : barre gras/italique/souligné
# + insertion de symboles à l'endroit du curseur. Repli automatique si indisponible.
try:
    _RICH_DIR = Path(__file__).resolve().parent / "rich_editor"
    _rich_component = (_components.declare_component("cvc_rich_editor", path=str(_RICH_DIR))
                       if _RICH_DIR.exists() else None)
except Exception:
    _rich_component = None

DB_PATH = Path("chiffrage.db")
ENTREPRISE_PATH = Path("entreprise.json")
LOGO_PATH = Path("logo.png")

COLONNES = ["famille", "code", "designation", "unite", "prix_fourniture",
            "temps_mo", "nb_poseurs", "taux_horaire", "favori"]
UNITES = ["u", "ml", "m2", "m3", "h", "ens", "forfait", "kg"]
FAMILLES = ["Chauffage", "Ventilation", "Climatisation", "Plomberie", "Régulation", "Divers"]
CLIENT_COLS = ["nom", "adresse", "telephone", "email", "siret"]
DEVIS_COLS = ["numero", "date_devis", "client_nom", "client_adresse", "date_debut",
              "duree", "marge_pct", "tva_pct", "lignes_json", "statut", "montant_forfait"]
STATUTS = ["En attente", "Accepté", "Refusé"]
TVA_AUTORISEES = [0.0, 5.5, 10.0, 20.0]
# Factures : snapshot figé d'un devis (lignes/totaux copiés à la création,
# ils ne bougent plus si le devis change ensuite).
FACTURE_COLS = ["numero", "numero_devis", "date_facture", "client_nom", "client_adresse",
                "lignes_json", "marge_pct", "tva_pct", "remise_type", "remise_valeur",
                "type_facture", "acompte_pct", "acompte_verse", "mentions", "mise_en_forme",
                "statut_paiement", "date_paiement", "date_modif"]
STATUTS_PAIEMENT = ["À payer", "Payée"]
TYPES_FACTURE = {"totale": "Facture totale", "acompte": "Facture d'acompte",
                 "solde": "Facture de solde"}
# Table annexe (remise, mentions, date de modif) : la table `devis` reste inchangée.
COMPLEMENT_COLS = ["numero", "remise_type", "remise_valeur", "mentions", "date_modif",
                   "mise_en_forme", "options_variantes"]
# Colonnes de l'éditeur de lignes (les 3 dernières sont conservées mais masquées)
COLS_EDITION = ["_id", "ordre", "option", "groupe", "designation", "unite", "quantite",
                "prix_unitaire", "prix_fourniture", "mo_unit", "mo_active"]
ENTREPRISE_CHAMPS = [
    "raison_sociale", "forme_juridique", "adresse", "siret", "tva_intra",
    "assurance_nom", "assurance_police", "assurance_couverture",
    "conditions_reglement", "validite_jours",
    # en-tête PDF (tous facultatifs)
    "capital", "telephone", "email", "site_web", "code_ape",
    "rc_pro_nom", "rc_pro_police", "qualifications",
    # mentions du devis (la mise en forme vit sous la clé « mise_en_forme »)
    "acompte_pct", "mention_devis",
    # facturation (coordonnées bancaires : sur la facture, jamais sur le devis)
    "iban", "bic", "penalites_retard", "mention_facture",
]


# ----------------------------------------------------------------------------
# STOCKAGE  (Supabase / Postgres via SQLAlchemy)
# ----------------------------------------------------------------------------
@st.cache_resource
def get_engine():
    # Base injectable pour les tests / environnement isole : si CHIFFRAGE_DB_URL
    # est definie (ex. sqlite:///chemin), on l'utilise ; sinon on garde la prod (secrets).
    url = os.environ.get("CHIFFRAGE_DB_URL")
    if url:
        return create_engine(url)
    db = st.secrets["db"]
    url = (
        f"postgresql+psycopg2://{db['user']}:{db['password']}"
        f"@{db['host']}:{db['port']}/{db['dbname']}"
    )
    return create_engine(url, pool_pre_ping=True)


# --- Isolation par compte -----------------------------------------------------
# Chaque compte ne voit que SES données : une colonne « owner » sur chaque table
# métier, et toutes les lectures/écritures filtrées sur le compte connecté.
OWNER_TABLES = {"ouvrages", "ensembles", "clients", "devis", "devis_complements",
                "favoris", "factures"}


def _admin_owner() -> str:
    """Identifiant du compte administrateur (= st.secrets['APP_USER'])."""
    try:
        return st.secrets["APP_USER"] or "admin"
    except Exception:
        return "admin"


def _owner() -> str:
    """Compte dont on lit/écrit les données cette session. En « mode support »,
    un administrateur peut consulter/corriger le compte d'un client."""
    sup = _texte(st.session_state.get("support_owner"))
    if sup and st.session_state.get("is_admin"):
        return sup
    o = _texte(st.session_state.get("user"))
    return o or _admin_owner()


def _slug(valeur) -> str:
    s = "".join(c if c.isalnum() else "_" for c in str(valeur).lower())
    return s or "defaut"


def _fichier_entreprise(owner=None) -> Path:
    return Path(f"entreprise_{_slug(owner or _owner())}.json")


def logo_path(owner=None) -> Path:
    return Path(f"logo_{_slug(owner or _owner())}.png")


# --- Réglages persistants en base (fiche entreprise, logo, notifications) -----
# Stockés dans Supabase pour survivre à un hébergement en ligne (système de
# fichiers éphémère). Clé (owner, cle) ; « valeur » = texte, « blob » = binaire.
_LOGO_CACHE_DIR = Path(tempfile.gettempdir()) / "chiffrage_logos"


def _reglage_lire(owner, cle):
    """Renvoie (valeur, blob, maj) pour ce réglage, ou None."""
    try:
        with get_engine().begin() as con:
            return con.execute(
                text("SELECT valeur, blob, maj FROM reglages WHERE owner=:o AND cle=:c"),
                {"o": owner, "c": cle}).fetchone()
    except Exception:
        return None


def _reglage_ecrire(owner, cle, valeur=None, blob=None, maj=None):
    with get_engine().begin() as con:
        con.execute(text("DELETE FROM reglages WHERE owner=:o AND cle=:c"),
                    {"o": owner, "c": cle})
        con.execute(text("INSERT INTO reglages (owner, cle, valeur, blob, maj) "
                         "VALUES (:o, :c, :v, :b, :m)"),
                    {"o": owner, "c": cle, "v": valeur, "b": blob, "m": maj})


def enregistrer_logo(donnees: bytes, owner=None):
    maj = datetime.now().strftime("%Y%m%d%H%M%S")
    _reglage_ecrire(owner or _owner(), "logo", valeur=maj, blob=donnees, maj=maj)


def logo_actuel(owner=None) -> Path:
    """Chemin d'un fichier logo utilisable (image PDF/aperçu). Le logo est stocké
    en base ; on le matérialise dans un fichier temporaire. Migration douce depuis
    les anciens fichiers locaux (logo_<compte>.png, logo.png)."""
    owner = owner or _owner()
    row = _reglage_lire(owner, "logo")
    if not (row and row[1]):
        anc = logo_path(owner)
        if not anc.exists() and owner == _admin_owner() and LOGO_PATH.exists():
            anc = LOGO_PATH
        if anc.exists():
            try:
                enregistrer_logo(anc.read_bytes(), owner)
                row = _reglage_lire(owner, "logo")
            except Exception:
                return anc
    if row and row[1]:
        maj = row[2] or "0"
        cible = _LOGO_CACHE_DIR / f"logo_{_slug(owner)}_{maj}.png"
        if not cible.exists():
            try:
                _LOGO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                cible.write_bytes(bytes(row[1]))
            except Exception:
                pass
        if cible.exists():
            return cible
    return _LOGO_CACHE_DIR / f"__absent_{_slug(owner)}.png"   # chemin inexistant


def init_db():
    eng = get_engine()
    with eng.begin() as con:
        con.execute(text("""CREATE TABLE IF NOT EXISTS ouvrages (
            owner TEXT, famille TEXT, code TEXT, designation TEXT, unite TEXT,
            prix_fourniture DOUBLE PRECISION, temps_mo DOUBLE PRECISION,
            nb_poseurs DOUBLE PRECISION, taux_horaire DOUBLE PRECISION, favori BOOLEAN)"""))
        con.execute(text("""CREATE TABLE IF NOT EXISTS ensembles (
            owner TEXT, nom TEXT, designation TEXT, quantite DOUBLE PRECISION)"""))
        con.execute(text("""CREATE TABLE IF NOT EXISTS clients (
            owner TEXT, nom TEXT, adresse TEXT, telephone TEXT, email TEXT, siret TEXT)"""))
        con.execute(text("""CREATE TABLE IF NOT EXISTS devis (
            owner TEXT, numero TEXT, date_devis TEXT, client_nom TEXT, client_adresse TEXT,
            date_debut TEXT, duree TEXT, marge_pct DOUBLE PRECISION,
            tva_pct DOUBLE PRECISION, lignes_json TEXT, statut TEXT)"""))
        con.execute(text("""CREATE TABLE IF NOT EXISTS devis_complements (
            owner TEXT, numero TEXT, remise_type TEXT, remise_valeur DOUBLE PRECISION,
            mentions TEXT, date_modif TEXT, mise_en_forme TEXT, options_variantes TEXT,
            PRIMARY KEY (owner, numero))"""))
        con.execute(text("CREATE TABLE IF NOT EXISTS favoris (owner TEXT, designation TEXT)"))
        con.execute(text("""CREATE TABLE IF NOT EXISTS factures (
            owner TEXT, numero TEXT, numero_devis TEXT, date_facture TEXT,
            client_nom TEXT, client_adresse TEXT, lignes_json TEXT,
            marge_pct DOUBLE PRECISION, tva_pct DOUBLE PRECISION,
            remise_type TEXT, remise_valeur DOUBLE PRECISION,
            type_facture TEXT, acompte_pct DOUBLE PRECISION, acompte_verse DOUBLE PRECISION,
            mentions TEXT, mise_en_forme TEXT,
            statut_paiement TEXT, date_paiement TEXT, date_modif TEXT,
            PRIMARY KEY (owner, numero))"""))
        con.execute(text("""CREATE TABLE IF NOT EXISTS reglages (
            owner TEXT, cle TEXT, valeur TEXT, blob BYTEA, maj TEXT,
            PRIMARY KEY (owner, cle))"""))
    # migration douce : colonnes ajoutées après coup (jamais supprimées)
    _ajouter_colonnes("ouvrages", {"famille": "TEXT", "favori": "BOOLEAN"})
    _ajouter_colonnes("devis", {"montant_forfait": "DOUBLE PRECISION"})
    _ajouter_colonnes("devis_complements", {"mise_en_forme": "TEXT", "options_variantes": "TEXT"})
    _migrer_isolation()
    init_utilisateurs()


def _migrer_isolation():
    """Ajoute la colonne « owner » aux bases créées avant l'isolation et attribue
    les données existantes à l'administrateur. Les factures/compléments/favoris
    (nouveaux, souvent vides) sont recréés avec une clé par compte."""
    eng = get_engine()
    admin = _admin_owner()
    insp = inspect(eng)
    with eng.begin() as con:
        for table in ("ouvrages", "ensembles", "clients", "devis", "factures",
                      "devis_complements", "favoris"):
            cols = {c["name"] for c in insp.get_columns(table)}
            if "owner" in cols:
                continue
            vide = con.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar() == 0
            if table in ("favoris", "factures", "devis_complements") and vide:
                # tables récentes et vides : on repart sur le schéma à clé par compte
                con.execute(text(f"DROP TABLE {table}"))
            else:
                con.execute(text(f"ALTER TABLE {table} ADD COLUMN owner TEXT"))
                con.execute(text(f"UPDATE {table} SET owner = :a WHERE owner IS NULL"),
                            {"a": admin})
    # recrée les tables récentes supprimées, avec le schéma à clé par compte
    init_db_tables_isolees()


def init_db_tables_isolees():
    with get_engine().begin() as con:
        con.execute(text("CREATE TABLE IF NOT EXISTS favoris (owner TEXT, designation TEXT)"))
        con.execute(text("""CREATE TABLE IF NOT EXISTS devis_complements (
            owner TEXT, numero TEXT, remise_type TEXT, remise_valeur DOUBLE PRECISION,
            mentions TEXT, date_modif TEXT, mise_en_forme TEXT, options_variantes TEXT,
            PRIMARY KEY (owner, numero))"""))
        con.execute(text("""CREATE TABLE IF NOT EXISTS factures (
            owner TEXT, numero TEXT, numero_devis TEXT, date_facture TEXT,
            client_nom TEXT, client_adresse TEXT, lignes_json TEXT,
            marge_pct DOUBLE PRECISION, tva_pct DOUBLE PRECISION,
            remise_type TEXT, remise_valeur DOUBLE PRECISION,
            type_facture TEXT, acompte_pct DOUBLE PRECISION, acompte_verse DOUBLE PRECISION,
            mentions TEXT, mise_en_forme TEXT,
            statut_paiement TEXT, date_paiement TEXT, date_modif TEXT,
            PRIMARY KEY (owner, numero))"""))


def _ajouter_colonnes(table, colonnes: dict):
    """Ajoute les colonnes manquantes (Postgres comme SQLite)."""
    from sqlalchemy import inspect
    eng = get_engine()
    existantes = {c["name"] for c in inspect(eng).get_columns(table)}
    with eng.begin() as con:
        for nom, type_sql in colonnes.items():
            if nom not in existantes:
                con.execute(text(f"ALTER TABLE {table} ADD COLUMN {nom} {type_sql}"))


def _lire(table, cols):
    """Lit une table. Pour les tables métier, ne renvoie que les lignes du compte
    connecté (la colonne owner est retirée du résultat)."""
    eng = get_engine()
    try:
        if table in OWNER_TABLES:
            df = pd.read_sql_query(text(f"SELECT * FROM {table} WHERE owner = :o"),
                                   eng, params={"o": _owner()})
        else:
            df = pd.read_sql_query(f"SELECT * FROM {table}", eng)
    except Exception:
        return pd.DataFrame(columns=cols)
    if "owner" in df.columns:
        df = df.drop(columns=["owner"])
    return df if not df.empty else pd.DataFrame(columns=cols)


def _ecrire(table, df):
    """Écrit une table. Pour les tables métier, ne remplace QUE les lignes du
    compte connecté (les données des autres comptes ne sont jamais touchées)."""
    eng = get_engine()
    if table in OWNER_TABLES:
        df = df.copy()
        df["owner"] = _owner()
        with eng.begin() as con:
            con.execute(text(f"DELETE FROM {table} WHERE owner = :o"), {"o": _owner()})
            df.to_sql(table, con, if_exists="append", index=False)
    else:
        df.to_sql(table, eng, if_exists="replace", index=False)


def _normaliser_biblio(df):
    """Garantit les colonnes famille / favori (migration des anciennes bases)."""
    for c in COLONNES:
        if c not in df.columns:
            df[c] = False if c == "favori" else ("" if c == "famille" else None)
    df["famille"] = df["famille"].fillna("")
    df["favori"] = df["favori"].fillna(False).astype(bool)
    return df[COLONNES]


def charger_bibliotheque():
    return _normaliser_biblio(_lire("ouvrages", COLONNES))


def enregistrer_bibliotheque(df):
    _ecrire("ouvrages", _normaliser_biblio(df.copy()))


def charger_favoris() -> list:
    """Désignations des ouvrages marqués « postes fréquents »."""
    return [d for d in _lire("favoris", ["designation"])["designation"].tolist() if not _vide(d)]


def enregistrer_favoris(designations):
    with get_engine().begin() as con:
        con.execute(text("DELETE FROM favoris WHERE owner = :o"), {"o": _owner()})
        for d in dict.fromkeys(designations):
            con.execute(text("INSERT INTO favoris (owner, designation) VALUES (:o, :d)"),
                        {"o": _owner(), "d": d})


def charger_ensembles():
    return _lire("ensembles", ["nom", "designation", "quantite"])


def enregistrer_ensemble(nom, composants):
    tous = charger_ensembles()
    tous = tous[tous["nom"] != nom]
    nouveaux = composants.copy()
    nouveaux = nouveaux[nouveaux["designation"].notna() & (nouveaux["designation"] != "")]
    nouveaux["nom"] = nom
    _ecrire("ensembles", pd.concat([tous, nouveaux[["nom", "designation", "quantite"]]], ignore_index=True))


def charger_clients():
    return _lire("clients", CLIENT_COLS)


def enregistrer_clients(df):
    df = df.copy()
    for c in CLIENT_COLS:
        if c not in df.columns:
            df[c] = None
    df = df[df["nom"].notna() & (df["nom"] != "")]
    _ecrire("clients", df[CLIENT_COLS])


def charger_devis():
    df = _lire("devis", DEVIS_COLS)
    if "statut" not in df.columns:
        df["statut"] = "En attente"
    df["statut"] = df["statut"].fillna("En attente")
    return df


def sauvegarder_devis(record) -> bool:
    df = charger_devis()
    if record["numero"] in df["numero"].values:
        return False
    _ecrire("devis", pd.concat([df, pd.DataFrame([record])], ignore_index=True))
    return True


def maj_statuts(numero_to_statut: dict):
    df = charger_devis()
    df["statut"] = df["numero"].map(numero_to_statut).fillna(df["statut"])
    _ecrire("devis", df)


def mettre_a_jour_devis(numero: str, champs: dict) -> bool:
    """Réécrit les champs d'un devis existant (même numéro). Même mécanique que maj_statuts."""
    df = charger_devis()
    masque = df["numero"] == numero
    if not masque.any():
        return False
    for col, val in champs.items():
        if col in DEVIS_COLS and col != "numero":
            df.loc[masque, col] = val
    _ecrire("devis", df)
    return True


def charger_complements():
    return _lire("devis_complements", COMPLEMENT_COLS)


def complement_devis(numero: str) -> dict:
    """Remise / mentions / date de modif d'un devis (valeurs neutres si absent)."""
    res = {"remise_type": "%", "remise_valeur": 0.0, "mentions": "", "date_modif": "",
           "mise_en_forme": None, "options_variantes": ""}
    df = charger_complements()
    sel = df[df["numero"] == numero]
    if not sel.empty:
        r = sel.iloc[0]
        res["remise_type"] = "€" if r.get("remise_type") == "€" else "%"
        res["remise_valeur"] = _num(r.get("remise_valeur"))
        res["mentions"] = _texte(r.get("mentions"))
        res["date_modif"] = _texte(r.get("date_modif"))
        res["mise_en_forme"] = surcharge_mise_en_forme(r.get("mise_en_forme"))
        res["options_variantes"] = _texte(r.get("options_variantes"))
    return res


def surcharge_mise_en_forme(valeur):
    """JSON stocké avec le devis -> dict, ou None (= préférences de l'entreprise)."""
    if _vide(valeur):
        return None
    try:
        d = json.loads(valeur) if isinstance(valeur, str) else valeur
    except ValueError:
        return None
    return d if isinstance(d, dict) and d else None


def enregistrer_mise_en_forme(numero: str, surcharge, options: str):
    """Mise en forme propre à un devis (None = suit l'entreprise) + options non chiffrées."""
    with get_engine().begin() as con:
        con.execute(text("""INSERT INTO devis_complements (owner, numero, mise_en_forme, options_variantes)
            VALUES (:ow, :n, :f, :o)
            ON CONFLICT (owner, numero) DO UPDATE SET
              mise_en_forme = EXCLUDED.mise_en_forme,
              options_variantes = EXCLUDED.options_variantes"""),
            {"ow": _owner(), "n": numero,
             "f": json.dumps(surcharge, ensure_ascii=False) if surcharge else None,
             "o": (options or "").strip() or None})


def enregistrer_complement(numero: str, remise_type: str, remise_valeur: float, mentions: str):
    """Upsert de la ligne annexe + horodatage de la modification."""
    with get_engine().begin() as con:
        con.execute(text("""INSERT INTO devis_complements
            (owner, numero, remise_type, remise_valeur, mentions, date_modif)
            VALUES (:ow, :n, :t, :v, :m, :d)
            ON CONFLICT (owner, numero) DO UPDATE SET
              remise_type = EXCLUDED.remise_type, remise_valeur = EXCLUDED.remise_valeur,
              mentions = EXCLUDED.mentions, date_modif = EXCLUDED.date_modif"""),
            {"ow": _owner(), "n": numero, "t": remise_type, "v": float(remise_valeur), "m": mentions,
             "d": datetime.now().strftime("%Y-%m-%d %H:%M")})


def prochain_numero() -> str:
    annee = date.today().year
    prefixe = f"DEV-{annee}-"
    df = charger_devis()
    nums = [int(n[len(prefixe):]) for n in df["numero"]
            if isinstance(n, str) and n.startswith(prefixe) and n[len(prefixe):].isdigit()]
    return f"{prefixe}{(max(nums) + 1) if nums else 1:03d}"


# ----------------------------------------------------------------------------
# FACTURES  (snapshot d'un devis ; écriture ciblée, pas de réécriture globale)
# ----------------------------------------------------------------------------
def charger_factures():
    return _lire("factures", FACTURE_COLS)


def prochain_numero_facture() -> str:
    """Numérotation continue et sans trou : max + 1. Les factures ne sont jamais
    supprimées, donc la suite ne saute aucun numéro (obligation légale)."""
    prefixe = f"FAC-{date.today().year}-"
    df = charger_factures()
    nums = [int(n[len(prefixe):]) for n in df["numero"]
            if isinstance(n, str) and n.startswith(prefixe) and n[len(prefixe):].isdigit()]
    return f"{prefixe}{(max(nums) + 1) if nums else 1:03d}"


def sauvegarder_facture(record) -> bool:
    champs = {c: record.get(c) for c in FACTURE_COLS}
    champs["owner"] = _owner()
    cols = "owner, " + ", ".join(FACTURE_COLS)
    params = ":owner, " + ", ".join(f":{c}" for c in FACTURE_COLS)
    try:
        with get_engine().begin() as con:
            con.execute(text(f"INSERT INTO factures ({cols}) VALUES ({params})"), champs)
    except Exception:
        return False  # numéro déjà pris : l'appelant réessaie avec le suivant
    return True


def mettre_a_jour_facture(numero: str, champs: dict) -> bool:
    champs = {c: v for c, v in champs.items() if c in FACTURE_COLS and c != "numero"}
    if not champs:
        return False
    set_clause = ", ".join(f"{c} = :{c}" for c in champs)
    with get_engine().begin() as con:
        res = con.execute(
            text(f"UPDATE factures SET {set_clause} WHERE owner = :owner AND numero = :numero"),
            {**champs, "owner": _owner(), "numero": numero})
    return res.rowcount > 0


def factures_du_devis(numero_devis: str):
    df = charger_factures()
    return df[df["numero_devis"] == numero_devis] if not df.empty else df


def montants_facture(rec) -> dict:
    """Totaux de la facture (figés) : HT, TVA, TTC, puis net à payer selon le type
    (totale, acompte au %, solde = TTC moins acompte déjà facturé)."""
    try:
        lignes = json.loads(rec["lignes_json"]) if not _vide(rec.get("lignes_json")) else []
    except (ValueError, TypeError):
        lignes = []
    # Sur une facture, tout est facturé : les options du devis redeviennent des lignes normales.
    lignes = [{**l, "option": False} for l in lignes]
    t = calculer_totaux(lignes, rec.get("marge_pct"), rec.get("tva_pct"),
                        rec.get("remise_type"), rec.get("remise_valeur"))
    t["type_facture"] = rec.get("type_facture") or "totale"
    t["acompte_pct"] = _num(rec.get("acompte_pct"))
    t["acompte_verse"] = _num(rec.get("acompte_verse"))
    t["lignes"] = lignes
    if t["type_facture"] == "acompte":
        t["net_a_payer"] = t["total_ttc"] * t["acompte_pct"] / 100
    elif t["type_facture"] == "solde":
        t["net_a_payer"] = t["total_ttc"] - t["acompte_verse"]
    else:
        t["net_a_payer"] = t["total_ttc"]
    return t


def acompte_deja_facture(numero_devis: str) -> float:
    """Somme des factures d'acompte déjà émises pour ce devis (pour le solde)."""
    df = factures_du_devis(numero_devis)
    return sum(montants_facture(r)["net_a_payer"]
               for _, r in df.iterrows() if (r.get("type_facture") or "") == "acompte")


def creer_facture(rec_devis, type_facture: str, acompte_pct: float) -> tuple:
    """Crée une facture (snapshot du devis) et renvoie (ok, numero). Reprend les
    lignes, totaux, remise et mise en forme du devis d'origine."""
    comp = complement_devis(_texte(rec_devis.get("numero")))
    verse = acompte_deja_facture(_texte(rec_devis.get("numero"))) if type_facture == "solde" else 0.0
    record = {"numero": prochain_numero_facture(), "numero_devis": _texte(rec_devis.get("numero")),
              "date_facture": str(date.today()), "client_nom": _texte(rec_devis.get("client_nom")),
              "client_adresse": _texte(rec_devis.get("client_adresse")),
              "lignes_json": rec_devis.get("lignes_json") or "[]",
              "marge_pct": _num(rec_devis.get("marge_pct")), "tva_pct": _num(rec_devis.get("tva_pct"), 20.0),
              "remise_type": comp["remise_type"], "remise_valeur": comp["remise_valeur"],
              "type_facture": type_facture, "acompte_pct": _num(acompte_pct), "acompte_verse": verse,
              "mentions": "", "mise_en_forme": (json.dumps(comp["mise_en_forme"], ensure_ascii=False)
                                                if comp["mise_en_forme"] else None),
              "statut_paiement": "À payer", "date_paiement": "",
              "date_modif": datetime.now().strftime("%Y-%m-%d %H:%M")}
    for _ in range(3):   # numéro pris entre-temps : on prend le suivant
        if sauvegarder_facture(record):
            return True, record["numero"]
        record["numero"] = prochain_numero_facture()
    return False, record["numero"]


def charger_entreprise():
    # Fiche entreprise propre au compte connecté, stockée en base. Migration douce
    # depuis l'ancien fichier (entreprise_<compte>.json, ou entreprise.json global
    # pour l'administrateur) : rapatriée en base à la première lecture.
    base = {c: "" for c in ENTREPRISE_CHAMPS}
    base["validite_jours"] = "30"
    base["mention_devis"] = MENTION_DEVIS_DEFAUT
    data = None
    row = _reglage_lire(_owner(), "entreprise")
    if row and row[0]:
        try:
            data = json.loads(row[0])
        except Exception:
            data = None
    if data is None:
        fichier = _fichier_entreprise()
        if not fichier.exists() and _owner() == _admin_owner() and ENTREPRISE_PATH.exists():
            fichier = ENTREPRISE_PATH
        if fichier.exists():
            try:
                data = json.loads(fichier.read_text(encoding="utf-8"))
                _reglage_ecrire(_owner(), "entreprise", json.dumps(data, ensure_ascii=False))
            except Exception:
                data = None
    if data:
        base.update(data)
    return base


def enregistrer_entreprise(d):
    _reglage_ecrire(_owner(), "entreprise", json.dumps(d, ensure_ascii=False))


# ----------------------------------------------------------------------------
# NOTIFICATIONS PAR MAIL (alertes à l'administrateur)
# ----------------------------------------------------------------------------
NOTIF_PATH = Path("notifications_admin.json")   # réglage global, modifiable par l'admin


def charger_notif() -> dict:
    # Réglage global (administrateur), stocké en base. Migration douce depuis
    # l'ancien fichier notifications_admin.json à la première lecture.
    base = {"email": "", "actif": False}
    data = None
    row = _reglage_lire(_admin_owner(), "notif")
    if row and row[0]:
        try:
            data = json.loads(row[0])
        except Exception:
            data = None
    if data is None and NOTIF_PATH.exists():
        try:
            data = json.loads(NOTIF_PATH.read_text(encoding="utf-8"))
            _reglage_ecrire(_admin_owner(), "notif", json.dumps(data, ensure_ascii=False))
        except Exception:
            data = None
    if data:
        base.update(data)
    return base


def enregistrer_notif(email, actif):
    _reglage_ecrire(_admin_owner(), "notif",
                    json.dumps({"email": _texte(email), "actif": bool(actif)}, ensure_ascii=False))


def _smtp_config():
    """Réglages SMTP depuis les secrets (None si non configuré)."""
    try:
        s = st.secrets["smtp"]
        return {"host": s["host"], "port": int(s.get("port", 587)), "user": s["user"],
                "password": s["password"], "from": s.get("from", s["user"]),
                "tls": bool(s.get("tls", True))}
    except Exception:
        return None


def smtp_pret() -> bool:
    return _smtp_config() is not None


def envoyer_mail_detail(destinataire, sujet, corps):
    """Envoie un mail. Essaie 587 (STARTTLS) puis 465 (SSL) pour contourner un
    port bloqué. Retourne (ok, message_erreur) ; message_erreur = "" si ok."""
    cfg = _smtp_config()
    if not cfg:
        return False, "SMTP non configuré (bloc [smtp] absent des secrets)."
    if not _texte(destinataire):
        return False, "Adresse de destination vide."
    # ordre d'essai : la config d'abord, puis l'autre méthode en secours
    essais = ([("starttls", cfg["port"] or 587), ("ssl", 465)] if cfg["tls"]
              else [("ssl", cfg["port"] or 465), ("starttls", 587)])
    derniere = ""
    for mode, port in essais:
        try:
            msg = EmailMessage()
            msg["Subject"], msg["From"], msg["To"] = sujet, cfg["from"], destinataire
            msg.set_content(corps)
            ctx = ssl.create_default_context()
            if mode == "starttls":
                with smtplib.SMTP(cfg["host"], port, timeout=20) as srv:
                    srv.starttls(context=ctx)
                    srv.login(cfg["user"], cfg["password"])
                    srv.send_message(msg)
            else:
                with smtplib.SMTP_SSL(cfg["host"], port, timeout=20, context=ctx) as srv:
                    srv.login(cfg["user"], cfg["password"])
                    srv.send_message(msg)
            return True, ""
        except smtplib.SMTPAuthenticationError as e:
            return False, f"Authentification refusée (mot de passe d'application à revérifier) : {e}"
        except Exception as e:
            derniere = f"{type(e).__name__} : {e}"
    return False, derniere


def envoyer_mail(destinataire, sujet, corps) -> bool:
    """Envoi best-effort (True/False) pour les alertes automatiques."""
    return envoyer_mail_detail(destinataire, sujet, corps)[0]


def notifier_admin(action: str, compte: str = None) -> bool:
    """Alerte générique à l'admin : quel compte, quelle action, quand. N'inclut
    AUCUNE donnée confidentielle (ni nom client, ni montant, ni contenu)."""
    notif = charger_notif()
    if not (notif["actif"] and notif["email"]):
        return False
    compte = compte or _owner()
    sujet = f"[Chiffrage CVC] {action} — compte {compte}"
    corps = (f"Une action a eu lieu dans ton logiciel de chiffrage.\n\n"
             f"Compte : {compte}\nAction : {action}\n"
             f"Date : {datetime.now().strftime('%d/%m/%Y %H:%M')}\n\n"
             f"(Alerte automatique — aucune information confidentielle du compte n'est incluse.)")
    return envoyer_mail(notif["email"], sujet, corps)


def envoyer_question_admin(compte: str, question: str) -> bool:
    """Un compte envoie une question à l'administrateur (le message part, car c'est
    une demande volontaire du client, pas une donnée confidentielle du compte)."""
    dest = charger_notif()["email"]
    if not (dest and _texte(question)):
        return False
    sujet = f"[Chiffrage CVC] Question du compte {compte}"
    corps = (f"Le compte « {compte} » t'a envoyé une question :\n\n{question}\n\n—\n"
             f"(Date : {datetime.now().strftime('%d/%m/%Y %H:%M')})")
    return envoyer_mail(dest, sujet, corps)


def to_excel_bytes(df) -> bytes:
    buf = BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as w:
        df.to_excel(w, index=False)
    return buf.getvalue()


def generer_excel_suivi(entreprise, vue) -> bytes:
    """Tableau de suivi des devis mis en forme (titre, en-tête bleu marine,
    Total TTC formaté, ligne de total, compteurs par statut)."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.worksheet.properties import PageSetupProperties

    NAVY = "1F3864"
    HEADER_FILL = "2E5B8C"
    ALT_FILL = "EEF3F9"
    thin = Side(style="thin", color="BFBFBF")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    wb = Workbook()
    ws = wb.active
    ws.title = "Suivi devis"
    for col, w in {"A": 16, "B": 13, "C": 34, "D": 16, "E": 14, "F": 18}.items():
        ws.column_dimensions[col].width = w

    def sc(ref, value, *, font=None, fill=None, align=None, border_=None):
        c = ws[ref]
        c.value = value
        if font:
            c.font = font
        if fill:
            c.fill = PatternFill("solid", fgColor=fill)
        if align:
            c.alignment = Alignment(horizontal=align, vertical="center")
        if border_:
            c.border = border_
        return c

    sc("A1", entreprise.get("raison_sociale") or "Mon entreprise",
       font=Font(bold=True, size=14, color=NAVY))
    sc("F1", f"Édité le {date.today().strftime('%d/%m/%Y')}",
       font=Font(size=9, color="808080"), align="right")
    sc("A2", "Suivi des devis", font=Font(bold=True, size=11, color=NAVY))

    entetes = ["N°", "Date", "Client", "Total TTC (€)", "Statut", "Modifié le"]
    for j, titre in enumerate(entetes):
        sc(f"{chr(65 + j)}4", titre, font=Font(bold=True, size=10, color="FFFFFF"),
           fill=HEADER_FILL, align="center" if j != 2 else "left", border_=border)

    r = 5
    total_ttc = 0.0
    for _, row in vue.iterrows():
        fill = ALT_FILL if (r % 2 == 1) else None
        sc(f"A{r}", _texte(row.get("numero")), font=Font(size=10), border_=border, fill=fill)
        sc(f"B{r}", _texte(row.get("date_devis")), font=Font(size=10), align="center",
           border_=border, fill=fill)
        sc(f"C{r}", _texte(row.get("client_nom")), font=Font(size=10), border_=border, fill=fill)
        ttc = _num(row.get("total_ttc"))
        total_ttc += ttc
        cttc = sc(f"D{r}", ttc, font=Font(size=10), align="right", border_=border, fill=fill)
        cttc.number_format = '#,##0.00 "€"'
        sc(f"E{r}", _texte(row.get("statut")), font=Font(size=10), align="center",
           border_=border, fill=fill)
        sc(f"F{r}", _texte(row.get("date_modif")), font=Font(size=9, color="606060"),
           align="center", border_=border, fill=fill)
        r += 1

    sc(f"C{r}", "TOTAL", font=Font(bold=True, size=10, color="FFFFFF"), fill=HEADER_FILL, align="right")
    ctot = sc(f"D{r}", total_ttc, font=Font(bold=True, size=10, color="FFFFFF"),
              fill=HEADER_FILL, align="right")
    ctot.number_format = '#,##0.00 "€"'

    statuts = [_texte(s) for s in vue.get("statut", [])]
    r += 2
    sc(f"A{r}", f"{len(vue)} devis", font=Font(bold=True, size=9, color=NAVY))
    for st_nom in ("En attente", "Accepté", "Refusé"):
        n = sum(1 for s in statuts if s == st_nom)
        if n:
            r += 1
            sc(f"A{r}", f"{st_nom} : {n}", font=Font(size=9, color="606060"))

    ws.freeze_panes = "A5"
    ws.sheet_view.showGridLines = False
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def to_excel_multi(feuilles: dict) -> bytes:
    """Exporte plusieurs tableaux dans un seul classeur (une feuille chacun)."""
    buf = BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as w:
        for nom, df in feuilles.items():
            (df if df is not None and not df.empty else pd.DataFrame()).to_excel(
                w, index=False, sheet_name=str(nom)[:31])
    return buf.getvalue()


def sauvegarde_base_excel() -> bytes:
    """Sauvegarde Excel de toute la base (un onglet par table)."""
    return to_excel_multi({"Ouvrages": charger_bibliotheque(),
                           "Ouvrages composés": charger_ensembles(),
                           "Clients": charger_clients(),
                           "Devis": charger_devis(),
                           "Factures": charger_factures()})


def _runs_mise_en_forme(texte):
    """Découpe un texte balisé **gras** / __italique__ / --souligné-- en segments
    (texte, gras, italique, souligné). Mêmes marqueurs que le PDF (markdown fpdf2)."""
    segments, buf, gras, italique, souligne, i = [], [], False, False, False, 0
    s = str(texte)
    while i < len(s):
        if s[i:i + 2] == "**":
            if buf:
                segments.append(("".join(buf), gras, italique, souligne)); buf = []
            gras = not gras; i += 2
        elif s[i:i + 2] == "__":
            if buf:
                segments.append(("".join(buf), gras, italique, souligne)); buf = []
            italique = not italique; i += 2
        elif s[i:i + 2] == "--":
            if buf:
                segments.append(("".join(buf), gras, italique, souligne)); buf = []
            souligne = not souligne; i += 2
        else:
            buf.append(s[i]); i += 1
    if buf:
        segments.append(("".join(buf), gras, italique, souligne))
    return segments


def _cellule_designation(texte, taille=9):
    """Valeur de cellule Excel : texte simple si aucun marqueur, sinon texte riche
    (gras/italique/souligné partiels) rendu directement dans Excel."""
    segments = _runs_mise_en_forme(texte)
    if not any(g or it or u for _, g, it, u in segments):
        return "".join(t for t, *_ in segments)   # aucun marqueur : texte brut
    from openpyxl.cell.rich_text import CellRichText, TextBlock
    from openpyxl.cell.text import InlineFont
    blocs = [TextBlock(InlineFont(b=g, i=it, u="single" if u else None, sz=taille), t)
             for t, g, it, u in segments if t]
    return CellRichText(blocs)


def _cellule_option(texte, taille=9):
    """Désignation d'option : préfixée d'un carré ☐ à cocher (texte riche conservé)."""
    from openpyxl.cell.rich_text import CellRichText, TextBlock
    from openpyxl.cell.text import InlineFont
    prefixe = TextBlock(InlineFont(sz=taille), "☐  ")
    cell = _cellule_designation(texte, taille)
    if isinstance(cell, CellRichText):
        return CellRichText([prefixe, *cell])
    return CellRichText([prefixe, TextBlock(InlineFont(sz=taille), str(cell))])


def _markers_to_html(texte) -> str:
    """Texte balisé -> HTML simple (<strong>/<em>/<u>) : aperçu et pré-chargement de l'éditeur."""
    import html as _html
    morceaux = []
    for t, g, it, u in _runs_mise_en_forme(texte):
        if not t:
            continue
        frag = _html.escape(t)
        if g:
            frag = f"<strong>{frag}</strong>"
        if it:
            frag = f"<em>{frag}</em>"
        if u:
            frag = f"<u>{frag}</u>"
        morceaux.append(frag)
    return "".join(morceaux)


def _segments_to_markers(segments) -> str:
    """Segments (texte, gras, italique, souligné) -> texte balisé **gras** / __italique__ / --souligné--."""
    out = []
    for t, g, it, u in segments:
        if not t:
            continue
        ouv = ("**" if g else "") + ("__" if it else "") + ("--" if u else "")
        fer = ("--" if u else "") + ("__" if it else "") + ("**" if g else "")
        out.append(ouv + t + fer)
    return "".join(out)


class _HTMLversMarqueurs(HTMLParser):
    """Convertit le HTML de l'éditeur riche (Quill) en texte balisé **/__/--."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.gras = self.italique = self.souligne = 0
        self.segments = []

    def handle_starttag(self, tag, attrs):
        if tag in ("b", "strong"):
            self.gras += 1
        elif tag in ("i", "em"):
            self.italique += 1
        elif tag in ("u", "ins"):
            self.souligne += 1
        elif tag == "br":
            self.segments.append((" ", False, False, False))

    def handle_endtag(self, tag):
        if tag in ("b", "strong"):
            self.gras = max(0, self.gras - 1)
        elif tag in ("i", "em"):
            self.italique = max(0, self.italique - 1)
        elif tag in ("u", "ins"):
            self.souligne = max(0, self.souligne - 1)
        elif tag == "p":
            self.segments.append((" ", False, False, False))

    def handle_data(self, data):
        if data:
            self.segments.append((data.replace("\xa0", " "),
                                  self.gras > 0, self.italique > 0, self.souligne > 0))


def _html_to_markers(html_str) -> str:
    """HTML de l'éditeur riche -> désignation balisée **gras** / --souligné--."""
    p = _HTMLversMarqueurs()
    p.feed(html_str or "")
    return _segments_to_markers(p.segments).strip()


def generer_excel_devis(entreprise, infos, lignes, totaux, afficher_ttc=True) -> bytes:
    """Devis Excel mis en forme (en-tête société, destinataire, tableau, totaux),
    calibré pour tenir sur une seule page A4 à l'impression / l'export PDF.
    `afficher_ttc` décoché : devis en HT seul (sans TVA ni TTC, total mis en avant = HT)."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.properties import PageSetupProperties

    NAVY = "1F3864"
    HEADER_FILL = "2E5B8C"
    BOX_FILL = "DCE6F1"
    thin = Side(style="thin", color="BFBFBF")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    wb = Workbook()
    ws = wb.active
    ws.title = "Devis"
    for col, w in {"A": 46, "B": 9, "C": 9, "D": 14, "E": 16}.items():
        ws.column_dimensions[col].width = w

    def sc(ref, value, *, font=None, fill=None, align=None, border_=None, wrap=False):
        c = ws[ref]
        c.value = value
        if font:
            c.font = font
        if fill:
            c.fill = PatternFill("solid", fgColor=fill)
        if align or wrap:
            c.alignment = Alignment(horizontal=align, vertical="center", wrap_text=wrap)
        if border_:
            c.border = border_
        return c

    r = 1
    sc(f"A{r}", entreprise.get("raison_sociale") or "Mon entreprise",
       font=Font(bold=True, size=15, color=NAVY))
    sc(f"D{r}", "DEVIS", font=Font(bold=True, size=22, color=NAVY), align="right")
    ws.merge_cells(f"D{r}:E{r}")
    r += 1

    gauche = []
    for champ in [entreprise.get("forme_juridique"), entreprise.get("adresse"),
                  f"SIRET : {entreprise.get('siret')}" if entreprise.get("siret") else None,
                  f"TVA : {entreprise.get('tva_intra')}" if entreprise.get("tva_intra") else None]:
        if champ:
            gauche.extend(str(champ).split("\n"))
    droite = [x for x in [
        f"N° {infos.get('numero', '')}",
        f"Date d'émission : {infos.get('date', '')}",
        (f"Valable jusqu'au : {infos.get('validite')}" if infos.get("validite")
         else (f"Validité : {infos.get('validite_jours')} jours" if infos.get("validite_jours") else None)),
    ] if x]
    for i in range(max(len(gauche), len(droite))):
        if i < len(gauche):
            sc(f"A{r}", gauche[i], font=Font(size=9, color="404040"))
        if i < len(droite):
            sc(f"D{r}", droite[i], font=Font(size=9, color="404040"), align="right")
            ws.merge_cells(f"D{r}:E{r}")
        r += 1

    r += 1
    deb = r
    sc(f"A{r}", "DESTINATAIRE", font=Font(bold=True, italic=True, size=10, color=NAVY))
    r += 1
    sc(f"A{r}", infos.get("client") or "", font=Font(bold=True, size=10))
    r += 1
    if infos.get("client_adresse"):
        sc(f"A{r}", infos.get("client_adresse"), font=Font(size=9), wrap=True)
        r += 1
    sc(f"A{r}", f"Tél : {infos.get('client_tel') or ''}", font=Font(size=9))
    r += 1
    for rr in range(deb, r):
        for col in "ABCDE":
            ws[f"{col}{rr}"].fill = PatternFill("solid", fgColor=BOX_FILL)
            ws[f"{col}{rr}"].border = border

    r += 1
    if infos.get("objet"):
        sc(f"A{r}", "Objet :", font=Font(bold=True, size=10))
        sc(f"B{r}", infos.get("objet"), font=Font(size=10))
        ws.merge_cells(f"B{r}:E{r}")
        r += 2
    else:
        r += 1

    for j, titre in enumerate(["Désignation", "Qté", "Unité", "PU HT (€)", "Total HT (€)"]):
        sc(f"{get_column_letter(j + 1)}{r}", titre,
           font=Font(bold=True, size=10, color="FFFFFF"), fill=HEADER_FILL,
           align="center" if j else "left", border_=border)
    r += 1

    forfait = bool(infos.get("forfait"))
    lignes = list(lignes or [])
    base = [l for l in lignes if not _est_option(l)]
    options = [l for l in lignes if _est_option(l)]
    for lg in base:
        sc(f"A{r}", _cellule_designation(lg.get("designation") or ""),
           font=Font(size=9), border_=border, wrap=True)
        sc(f"B{r}", lg.get("quantite") or 0, font=Font(size=9), align="center", border_=border)
        sc(f"C{r}", lg.get("unite") or "", font=Font(size=9), align="center", border_=border)
        d = sc(f"D{r}", "" if forfait else (lg.get("prix_unitaire") or 0),
               font=Font(size=9), align="right", border_=border)
        e = sc(f"E{r}", "" if forfait else (lg.get("montant_ht") or 0),
               font=Font(size=9), align="right", border_=border)
        if not forfait:
            d.number_format = '#,##0.00'
            e.number_format = '#,##0.00'
        r += 1

    if options:
        sc(f"A{r}", "Options en supplément — à cocher si retenues (non comprises dans le total)",
           font=Font(bold=True, italic=True, size=9, color=NAVY))
        ws.merge_cells(f"A{r}:E{r}")
        r += 1
        for lg in options:
            sc(f"A{r}", _cellule_option(lg.get("designation") or ""),
               font=Font(size=9), border_=border, wrap=True)
            sc(f"B{r}", lg.get("quantite") or 0, font=Font(size=9), align="center", border_=border)
            sc(f"C{r}", lg.get("unite") or "", font=Font(size=9), align="center", border_=border)
            d = sc(f"D{r}", lg.get("prix_unitaire") or 0, font=Font(size=9), align="right", border_=border)
            e = sc(f"E{r}", montant_ligne(lg), font=Font(size=9), align="right", border_=border)
            d.number_format = e.number_format = '#,##0.00'
            r += 1

    r += 1

    def total(label, valeur, *, bold=False, size=10, fill=None):
        nonlocal r
        sc(f"D{r}", label, font=Font(bold=bold, size=size), align="right")
        c = sc(f"E{r}", valeur, align="right", fill=fill, border_=border,
               font=Font(bold=bold, size=size, color="FFFFFF" if fill else "000000"))
        c.number_format = '#,##0.00 "€"'
        r += 1

    if not forfait:
        total("Sous-total HT", totaux.get("sous_total_ht", 0))
    if totaux.get("marge_pct"):
        total(f"Marge ({totaux['marge_pct']:g} %)",
              totaux.get("total_ht_brut", totaux.get("total_ht", 0)) - totaux.get("sous_total_ht", 0))
    if totaux.get("remise_montant"):
        total("Remise", -totaux["remise_montant"])
    if afficher_ttc:
        total("Total HT", totaux.get("total_ht", 0), bold=True)
        total(f"TVA ({totaux.get('tva_pct', 0):g} %)", totaux.get("montant_tva", 0))
        total("TOTAL TTC", totaux.get("total_ttc", 0), bold=True, size=12, fill=HEADER_FILL)
    else:
        total("TOTAL HT", totaux.get("total_ht", 0), bold=True, size=12, fill=HEADER_FILL)
    if totaux.get("options_ht"):
        r += 1
        total("Total HT avec options", totaux.get("total_ht_avec_options", 0), bold=True)
        if afficher_ttc:
            total("TOTAL TTC avec options", totaux.get("total_ttc_avec_options", 0), bold=True, size=11)

    ws.print_area = f"A1:E{r}"
    ws.page_setup.orientation = "portrait"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 1
    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    ws.page_margins.left = ws.page_margins.right = 0.4
    ws.page_margins.top = ws.page_margins.bottom = 0.5
    ws.sheet_view.showGridLines = False

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _texte_brut(s) -> str:
    """Désignation en texte simple : retire les marqueurs **/__/-- ou le HTML de l'éditeur."""
    if _est_html(s):
        return _sans_html(s)
    return "".join(t for t, *_ in _runs_mise_en_forme(s))


def generer_csv_devis(entreprise, infos, lignes, totaux, afficher_ttc=True) -> bytes:
    """Lignes du devis en CSV (séparateur « ; », décimales FR, UTF-8 BOM pour Excel français)."""
    import csv
    def fr(x):
        return f"{_num(x):.2f}".replace(".", ",")
    sortie = StringIO()
    w = csv.writer(sortie, delimiter=";")
    w.writerow(["Devis", infos.get("numero", "")])
    w.writerow(["Client", infos.get("client", "")])
    w.writerow(["Date", infos.get("date", "")])
    w.writerow([])
    w.writerow(["Type", "Désignation", "Quantité", "Unité", "PU HT (€)", "Montant HT (€)"])
    for lg in (lignes or []):
        option = _est_option(lg)
        montant = montant_ligne(lg) if option else _num(lg.get("montant_ht"))
        w.writerow(["Option" if option else "Ligne",
                    _texte_brut(lg.get("designation") or ""),
                    fr(lg.get("quantite")), lg.get("unite") or "",
                    fr(lg.get("prix_unitaire")), fr(montant)])
    w.writerow([])
    if afficher_ttc:
        w.writerow(["", "", "", "", "Total HT", fr(totaux.get("total_ht"))])
        w.writerow(["", "", "", "", f"TVA ({_num(totaux.get('tva_pct')):g} %)", fr(totaux.get("montant_tva"))])
        w.writerow(["", "", "", "", "Total TTC", fr(totaux.get("total_ttc"))])
    else:
        w.writerow(["", "", "", "", "Total HT", fr(totaux.get("total_ht"))])
    if totaux.get("options_ht"):
        w.writerow(["", "", "", "", "Total HT avec options", fr(totaux.get("total_ht_avec_options"))])
    return ("﻿" + sortie.getvalue()).encode("utf-8")


def generer_png_devis(entreprise, infos, lignes, totaux, mise_en_forme=None, echelle=2.5):
    """Toutes les pages du devis empilées en une seule image PNG (None si pypdfium2 absent)."""
    try:
        import pypdfium2 as pdfium
    except ImportError:
        return None
    from PIL import Image
    pdf = generer_pdf_devis(entreprise, infos, lignes, totaux, mise_en_forme=mise_en_forme)
    doc = pdfium.PdfDocument(pdf)
    pages = [doc[i].render(scale=echelle).to_pil() for i in range(len(doc))]
    if not pages:
        return None
    ecart = 12
    largeur = max(p.width for p in pages)
    hauteur = sum(p.height for p in pages) + ecart * (len(pages) - 1)
    canevas = Image.new("RGB", (largeur, hauteur), "white")
    y = 0
    for p in pages:
        canevas.paste(p, (0, y))
        y += p.height + ecart
    buf = BytesIO()
    canevas.save(buf, format="PNG")
    return buf.getvalue()


def generer_docx_devis(entreprise, infos, lignes, totaux, afficher_ttc=True):
    """Devis en document Word (.docx) modifiable et soigné (None si python-docx absent)."""
    try:
        from docx import Document
        from docx.shared import Pt, RGBColor, Cm, Twips
        from docx.enum.text import WD_ALIGN_PARAGRAPH
        from docx.enum.table import WD_TABLE_ALIGNMENT, WD_ALIGN_VERTICAL
        from docx.oxml.ns import qn
        from docx.oxml import OxmlElement
    except ImportError:
        return None

    NAVY = RGBColor(0x1F, 0x38, 0x64)
    NAVY_HEX = "1F3864"
    HEADER_HEX = "2E5B8C"
    BOX_HEX = "DCE6F1"
    GRIS = RGBColor(0x60, 0x60, 0x60)

    def _fond(cell, hexa):
        shd = OxmlElement("w:shd")
        shd.set(qn("w:val"), "clear"); shd.set(qn("w:color"), "auto"); shd.set(qn("w:fill"), hexa)
        cell._tc.get_or_add_tcPr().append(shd)

    def _bordures(table, couleur="BFBFBF", sz="4"):
        tblPr = table._tbl.tblPr
        b = OxmlElement("w:tblBorders")
        for cote in ("top", "left", "bottom", "right", "insideH", "insideV"):
            e = OxmlElement(f"w:{cote}")
            e.set(qn("w:val"), "single"); e.set(qn("w:sz"), sz)
            e.set(qn("w:space"), "0"); e.set(qn("w:color"), couleur)
            b.append(e)
        tblPr.append(b)

    def _sans_bordures(table):
        tblPr = table._tbl.tblPr
        b = OxmlElement("w:tblBorders")
        for cote in ("top", "left", "bottom", "right", "insideH", "insideV"):
            e = OxmlElement(f"w:{cote}"); e.set(qn("w:val"), "none")
            b.append(e)
        tblPr.append(b)

    def _largeurs(table, cm_list):
        # Layout FIXE : sans ça, Word ignore les largeurs et élargit le tableau
        # au-delà de la marge (désignation coupée à gauche, total coupé à droite).
        table.autofit = False
        table.allow_autofit = False
        tblPr = table._tbl.tblPr
        layout = OxmlElement("w:tblLayout"); layout.set(qn("w:type"), "fixed")
        tblPr.append(layout)
        tblW = tblPr.find(qn("w:tblW"))
        if tblW is None:
            tblW = OxmlElement("w:tblW"); tblPr.append(tblW)
        tblW.set(qn("w:type"), "dxa"); tblW.set(qn("w:w"), str(int(sum(cm_list) * 567)))
        # Marges de cellule resserrées pour que le contenu tienne.
        cellmar = OxmlElement("w:tblCellMar")
        for cote, val in (("left", 60), ("right", 60), ("top", 20), ("bottom", 20)):
            e = OxmlElement(f"w:{cote}"); e.set(qn("w:w"), str(val)); e.set(qn("w:type"), "dxa")
            cellmar.append(e)
        tblPr.append(cellmar)
        for row in table.rows:
            row.cells[0].width = Cm(cm_list[0])  # force la 1re, les autres suivent
            for cell, w in zip(row.cells, cm_list):
                cell.width = Cm(w)

    def _repeter_entete(row):
        trPr = row._tr.get_or_add_trPr()
        th = OxmlElement("w:tblHeader"); th.set(qn("w:val"), "true"); trPr.append(th)

    doc = Document()
    sec = doc.sections[0]
    sec.top_margin = sec.bottom_margin = Cm(1.5)
    sec.left_margin = sec.right_margin = Cm(1.5)
    LARG = 18.0  # largeur imprimable (A4 21 cm - 2 x 1,5 cm)
    normal = doc.styles["Normal"].font
    normal.name = "Calibri"; normal.size = Pt(10)

    def designation_runs(paragraphe, texte, cocher=False):
        if cocher:
            paragraphe.add_run("☐  ")
        if _est_html(texte):
            paragraphe.add_run(_sans_html(texte)); return
        for t, g, it, u in _runs_mise_en_forme(texte):
            if not t:
                continue
            run = paragraphe.add_run(t)
            run.bold, run.italic, run.underline = g, it, u

    # ---- Bandeau en-tête : société (gauche) / DEVIS + références (droite) ----
    entete = doc.add_table(rows=1, cols=2)
    entete.alignment = WD_TABLE_ALIGNMENT.LEFT
    _sans_bordures(entete)
    _largeurs(entete, [11.4, 6.6])
    gauche = entete.rows[0].cells[0]
    pg = gauche.paragraphs[0]
    r = pg.add_run(entreprise.get("raison_sociale") or "Mon entreprise")
    r.bold = True; r.font.size = Pt(18); r.font.color.rgb = NAVY
    for champ in [entreprise.get("forme_juridique"), entreprise.get("adresse"),
                  f"SIRET : {entreprise.get('siret')}" if entreprise.get("siret") else None,
                  f"TVA : {entreprise.get('tva_intra')}" if entreprise.get("tva_intra") else None]:
        if champ:
            for ligne_txt in str(champ).split("\n"):
                pp = gauche.add_paragraph(); pp.paragraph_format.space_after = Pt(0)
                rr = pp.add_run(ligne_txt); rr.font.size = Pt(9); rr.font.color.rgb = GRIS
    droite = entete.rows[0].cells[1]
    pd_ = droite.paragraphs[0]; pd_.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    rd = pd_.add_run("DEVIS"); rd.bold = True; rd.font.size = Pt(26); rd.font.color.rgb = NAVY
    for libelle in [f"N° {infos.get('numero', '')}", f"Date d'émission : {infos.get('date', '')}",
                    (f"Valable jusqu'au : {infos.get('validite')}" if infos.get("validite")
                     else (f"Validité : {infos.get('validite_jours')} jours"
                           if infos.get("validite_jours") else None))]:
        if libelle:
            pp = droite.add_paragraph(); pp.alignment = WD_ALIGN_PARAGRAPH.RIGHT
            pp.paragraph_format.space_after = Pt(0)
            rr = pp.add_run(libelle); rr.font.size = Pt(9); rr.font.color.rgb = GRIS

    doc.add_paragraph().paragraph_format.space_after = Pt(2)

    # ---- Cadre destinataire ----
    dest_t = doc.add_table(rows=1, cols=1)
    dest_t.alignment = WD_TABLE_ALIGNMENT.LEFT
    _bordures(dest_t, couleur=BOX_HEX, sz="6")
    _largeurs(dest_t, [LARG])
    _fond(dest_t.rows[0].cells[0], BOX_HEX)
    dcell = dest_t.rows[0].cells[0]
    p0 = dcell.paragraphs[0]; p0.paragraph_format.space_after = Pt(0)
    r0 = p0.add_run("DESTINATAIRE"); r0.bold = True; r0.italic = True
    r0.font.size = Pt(9); r0.font.color.rgb = NAVY
    p1 = dcell.add_paragraph(); p1.paragraph_format.space_after = Pt(0)
    r1 = p1.add_run(infos.get("client") or "—"); r1.bold = True
    if infos.get("client_adresse"):
        pa = dcell.add_paragraph(); pa.paragraph_format.space_after = Pt(0)
        pa.add_run(str(infos.get("client_adresse"))).font.size = Pt(9)

    if infos.get("objet"):
        po = doc.add_paragraph()
        po.add_run("Objet : ").bold = True
        po.add_run(_texte_brut(infos.get("objet")))

    forfait = bool(infos.get("forfait"))
    base = [l for l in (lignes or []) if not _est_option(l)]
    options = [l for l in (lignes or []) if _est_option(l)]
    COLS = [8.8, 1.5, 1.9, 2.7, 3.1]  # somme = 18,0 cm (zone imprimable)

    def ajouter_tableau(items, option=False):
        tbl = doc.add_table(rows=1, cols=5)
        tbl.alignment = WD_TABLE_ALIGNMENT.LEFT
        _bordures(tbl)
        _largeurs(tbl, COLS)
        entetes = ["Désignation", "Qté", "Unité", "PU HT (€)", "Total HT (€)"]
        for i, titre_col in enumerate(entetes):
            cell = tbl.rows[0].cells[i]
            _fond(cell, HEADER_HEX)
            para = cell.paragraphs[0]
            para.alignment = WD_ALIGN_PARAGRAPH.LEFT if i == 0 else WD_ALIGN_PARAGRAPH.CENTER
            run = para.add_run(titre_col); run.bold = True; run.font.size = Pt(9)
            run.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
        _repeter_entete(tbl.rows[0])
        for lg in items:
            cells = tbl.add_row().cells
            for c in cells:
                c.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
            designation_runs(cells[0].paragraphs[0], lg.get("designation") or "", cocher=option)
            qte = cells[1].paragraphs[0]; qte.alignment = WD_ALIGN_PARAGRAPH.CENTER
            qte.add_run(f"{_num(lg.get('quantite')):g}")
            uni = cells[2].paragraphs[0]; uni.alignment = WD_ALIGN_PARAGRAPH.CENTER
            uni.add_run(str(lg.get("unite") or ""))
            montant = montant_ligne(lg) if option else _num(lg.get("montant_ht"))
            pu = cells[3].paragraphs[0]; pu.alignment = WD_ALIGN_PARAGRAPH.RIGHT
            pu.add_run("" if (forfait and not option) else _eur(lg.get("prix_unitaire")))
            mt = cells[4].paragraphs[0]; mt.alignment = WD_ALIGN_PARAGRAPH.RIGHT
            mt.add_run("" if (forfait and not option) else _eur(montant))
            for c in cells:
                for para in c.paragraphs:
                    for run in para.runs:
                        run.font.size = Pt(9)

    ajouter_tableau(base)
    if options:
        po = doc.add_paragraph(); po.paragraph_format.space_before = Pt(6)
        ro = po.add_run("Options en supplément — à cocher si retenues (non comprises dans le total)")
        ro.bold = True; ro.italic = True; ro.font.size = Pt(9); ro.font.color.rgb = NAVY
        ajouter_tableau(options, option=True)

    # ---- Bloc totaux (tableau aligné à droite, TOTAL surligné) ----
    doc.add_paragraph().paragraph_format.space_after = Pt(2)
    rangs = []
    if not forfait:
        rangs.append(("Sous-total HT", totaux.get("sous_total_ht", 0), False, False))
    if totaux.get("remise_montant"):
        rangs.append(("Remise", -totaux["remise_montant"], False, False))
    if afficher_ttc:
        rangs.append(("Total HT", totaux.get("total_ht", 0), True, False))
        rangs.append((f"TVA ({_num(totaux.get('tva_pct')):g} %)", totaux.get("montant_tva", 0), False, False))
        rangs.append(("TOTAL TTC", totaux.get("total_ttc", 0), True, True))
    else:
        rangs.append(("TOTAL HT", totaux.get("total_ht", 0), True, True))
    if totaux.get("options_ht"):
        rangs.append(("Total HT avec options", totaux.get("total_ht_avec_options", 0), True, False))
        if afficher_ttc:
            rangs.append(("TOTAL TTC avec options", totaux.get("total_ttc_avec_options", 0), True, False))

    tt = doc.add_table(rows=0, cols=2)
    tt.alignment = WD_TABLE_ALIGNMENT.RIGHT
    _sans_bordures(tt)
    _largeurs(tt, [5.2, 3.6])
    for label, valeur, gras, surligne in rangs:
        cells = tt.add_row().cells
        pl = cells[0].paragraphs[0]; pl.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        pl.paragraph_format.space_after = Pt(1)
        rl = pl.add_run(label); rl.bold = gras
        pv = cells[1].paragraphs[0]; pv.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        pv.paragraph_format.space_after = Pt(1)
        rv = pv.add_run(_eur(valeur)); rv.bold = gras
        if surligne:
            _fond(cells[0], NAVY_HEX); _fond(cells[1], NAVY_HEX)
            rl.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF); rl.font.size = Pt(12)
            rv.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF); rv.font.size = Pt(12)

    # ---- Remarques ----
    mentions = infos.get("mentions") or infos.get("remarques")
    if mentions:
        pm = doc.add_paragraph(); pm.paragraph_format.space_before = Pt(8)
        pm.add_run("Remarques").bold = True
        doc.add_paragraph(_sans_html(mentions) if _est_html(mentions) else _texte_brut(mentions))

    # ---- Bon pour accord ----
    bpa = doc.add_table(rows=1, cols=1)
    _bordures(bpa, couleur="BFBFBF", sz="4")
    bcell = bpa.rows[0].cells[0]
    pb = bcell.paragraphs[0]; pb.paragraph_format.space_after = Pt(2)
    pb.add_run("BON POUR ACCORD").bold = True
    pi = bcell.add_paragraph(); pi.paragraph_format.space_after = Pt(2)
    ri = pi.add_run("Daté, signé et précédé de la mention manuscrite : "
                    "« Devis reçu avant l'exécution des travaux, bon pour accord »")
    ri.italic = True; ri.font.size = Pt(9); ri.font.color.rgb = GRIS
    bcell.add_paragraph("Date :").paragraph_format.space_after = Pt(2)
    bcell.add_paragraph("Signature du client :")

    # ---- Mentions légales ----
    pml = doc.add_paragraph(); pml.paragraph_format.space_before = Pt(8)
    rml = pml.add_run("Devis gratuit, établi avant tout commencement des travaux.")
    rml.font.size = Pt(8); rml.font.color.rgb = GRIS

    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()


def generer_zip_tous_devis(entreprise, saved, suivi_vue):
    """Archive ZIP de TOUS les devis : le tableau de suivi (Excel) à la racine,
    puis un dossier par devis contenant son Excel et son Word."""
    import zipfile
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("Suivi des devis.xlsx", generer_excel_suivi(entreprise, suivi_vue))
        for _, rec in saved.iterrows():
            numero = _texte(rec.get("numero")) or "devis"
            try:
                lignes = json.loads(rec["lignes_json"]) if rec.get("lignes_json") else []
            except Exception:
                lignes = []
            forfait = _num(rec.get("montant_forfait"))
            totaux = calculer_totaux(lignes, rec.get("marge_pct"), rec.get("tva_pct"),
                                     rec.get("remise_type"), rec.get("remise_valeur"),
                                     forfait=forfait if forfait > 0 else None)
            infos = {"numero": numero, "client": _texte(rec.get("client_nom")),
                     "client_adresse": _texte(rec.get("client_adresse")),
                     "date": _texte(rec.get("date_devis")),
                     "validite_jours": entreprise.get("validite_jours"),
                     "date_debut": _texte(rec.get("date_debut")), "duree": _texte(rec.get("duree")),
                     "mentions": _texte(rec.get("mentions")),
                     "options": _texte(rec.get("options_variantes")),
                     "forfait": "oui" if forfait > 0 else ""}
            mef = surcharge_mise_en_forme(rec.get("mise_en_forme")) or {}
            ttc = mef.get("afficher_ttc", True)
            nom = f"{numero} - {infos['client']}".strip(" -")
            dossier = re.sub(r'[\\/:*?"<>|]', " ", nom).strip() or numero
            z.writestr(f"{dossier}/{numero}.xlsx",
                       generer_excel_devis(entreprise, infos, lignes, totaux, afficher_ttc=ttc))
            docx = generer_docx_devis(entreprise, infos, lignes, totaux, afficher_ttc=ttc)
            if docx:
                z.writestr(f"{dossier}/{numero}.docx", docx)
    return buf.getvalue()


# ----------------------------------------------------------------------------
# CALCUL
# ----------------------------------------------------------------------------
def prix_mo(temps_mo, nb_poseurs, taux):
    return (temps_mo or 0) * (nb_poseurs or 1) * taux


def prix_unitaire(ligne, taux_global):
    taux = ligne.get("taux_horaire") or taux_global
    return (ligne.get("prix_fourniture") or 0) + prix_mo(ligne.get("temps_mo"), ligne.get("nb_poseurs"), taux)


def _vide(x) -> bool:
    if x is None or (isinstance(x, str) and not x.strip()):
        return True
    try:
        return bool(pd.isna(x))
    except (TypeError, ValueError):
        return False


def _num(x, defaut=0.0) -> float:
    """Nombre propre : None / NaN / texte invalide -> défaut."""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return defaut
    return defaut if v != v else v


def _texte(x) -> str:
    return "" if _vide(x) else str(x).strip()


def montant_ligne(ligne) -> float:
    """Total HT d'une ligne, toujours recalculé (qté × PU). Repli sur montant_ht
    uniquement pour d'anciennes lignes sans PU."""
    if _vide(ligne.get("prix_unitaire")):
        return _num(ligne.get("montant_ht"))
    return _num(ligne.get("quantite")) * _num(ligne.get("prix_unitaire"))


def _est_option(lg) -> bool:
    """Une ligne « option » : chiffrée mais NON comprise dans le total (le client
    la coche s'il la retient)."""
    return bool(lg.get("option"))


def calculer_totaux(lignes, marge_pct=0, tva_pct=0, remise_type="%", remise_valeur=0,
                    forfait=None) -> dict:
    """Sous-total -> marge -> remise globale (% ou €) -> total HT -> TVA -> TTC.
    Clés compatibles avec generer_pdf_devis. Si `forfait` > 0, le total HT brut est
    ce montant saisi directement (prix global), sans somme des lignes ni marge.
    Les lignes « option » sont exclues du total et chiffrées à part
    (options_ht, total_*_avec_options)."""
    marge, tva, rv = _num(marge_pct), _num(tva_pct), max(_num(remise_valeur), 0.0)
    remise_type = "€" if remise_type == "€" else "%"
    lignes = list(lignes or [])
    base = [l for l in lignes if not _est_option(l)]      # dans le total
    options = [l for l in lignes if _est_option(l)]       # en supplément, hors total
    forf = _num(forfait, 0.0)
    if forf > 0:
        marge, sous, brut = 0.0, forf, forf   # prix forfaitaire : pas de détail ni de marge
    else:
        sous = sum(montant_ligne(l) for l in base)
        brut = sous * (1 + marge / 100)
    remise = min(rv, brut) if remise_type == "€" else brut * min(rv, 100.0) / 100
    total_ht = brut - remise
    montant_tva = total_ht * tva / 100
    options_ht = sum(montant_ligne(l) for l in options)
    options_tva = options_ht * tva / 100
    return {"sous_total_ht": sous, "marge_pct": marge, "total_ht_brut": brut,
            "remise_type": remise_type, "remise_valeur": rv, "remise_montant": remise,
            "total_ht": total_ht, "tva_pct": tva, "montant_tva": montant_tva,
            "total_ttc": total_ht + montant_tva,
            "options_ht": options_ht, "options_tva": options_tva,
            "total_ht_avec_options": total_ht + options_ht,
            "montant_tva_avec_options": montant_tva + options_tva,
            "total_ttc_avec_options": total_ht + montant_tva + options_ht + options_tva}


def total_devis_ttc(rec) -> float:
    try:
        lignes = json.loads(rec["lignes_json"]) if rec.get("lignes_json") else []
    except Exception:
        lignes = []
    return calculer_totaux(lignes, rec.get("marge_pct"), rec.get("tva_pct"),
                           rec.get("remise_type"), rec.get("remise_valeur"),
                           forfait=rec.get("montant_forfait"))["total_ttc"]


# ----------------------------------------------------------------------------
# PDF
# ----------------------------------------------------------------------------
# --- Mise en forme du devis PDF ----------------------------------------------
# Paramètres choisis par l'utilisateur. Ils vivent à deux niveaux :
#   - entreprise.json["mise_en_forme"]        : préférences par défaut ;
#   - devis_complements.mise_en_forme (JSON)  : surcharge d'UN devis (ou NULL).
# Effectif = MISE_EN_FORME_DEFAUT < préférences entreprise < surcharge devis.
COULEUR_ACCENT_DEFAUT = "#1F3864"
MENTION_DEVIS_DEFAUT = "Devis gratuit, établi avant tout commencement des travaux."
MENTION_ACCORD = "« Devis reçu avant l'exécution des travaux, bon pour accord »"

MODELES = {
    "tableau": "Tableau bleu", "tableau_filets": "Tableau filets",
    "classique": "Classique épuré", "classique_zebre": "Classique zébré",
    "elegant": "Élégant", "entete_colore": "En-tête coloré",
    "moderne": "Moderne coloré", "moderne_doux": "Moderne sobre",
    "compact": "Compact", "compact_couleur": "Compact coloré",
}
DESCRIPTION_MODELES = {
    "tableau": "En-tête société / DEVIS, encadré DESTINATAIRE, grand tableau pleine largeur "
               "aux en-têtes sur fond de couleur (style classeur).",
    "tableau_filets": "Même disposition que « Tableau bleu », mais en-têtes et total en filets "
                      "de couleur plutôt qu'en aplat : plus léger.",
    "classique": "Sobre, noir et gris, sans aplat de couleur : l'accent ne sert qu'aux filets.",
    "classique_zebre": "Classique, avec lignes légèrement zébrées et total TTC encadré de couleur.",
    "elegant": "Aéré, titres de section et total TTC en couleur, bloc client encadré : rendu soigné.",
    "entete_colore": "En-têtes de colonnes et total TTC sur fond de couleur, bloc client encadré, "
                     "sans bandeau.",
    "moderne": "Bandeau en haut, cartouche, titres de colonnes et total TTC sur fond d'accent, "
               "lignes zébrées.",
    "moderne_doux": "Comme « Moderne coloré » mais sans le bandeau du haut.",
    "compact": "Police et interlignes réduits, logo plus petit : idéal pour les devis à nombreuses lignes.",
    "compact_couleur": "Compact, avec en-têtes de colonnes et total TTC en couleur.",
}
PALETTE_ACCENT = {"Bleu marine": "#1F3864", "Bleu": "#2E75B6", "Vert": "#2E7D32",
                  "Rouge brique": "#B03A2E", "Orange": "#C4501E", "Anthracite": "#3C3C3C"}
POSITIONS_LOGO = {"gauche": "Gauche", "centre": "Centre", "droite": "Droite"}
DEVISES = ["EUR", "CHF"]   # en toutes lettres : la police PDF intégrée n'a pas le signe €
SECTIONS_DEVIS = {
    "section_validite": "Durée de validité (cartouche)",
    "section_accord": "Zone « Bon pour accord » et signature",
    "section_options": "Options / variantes non chiffrées",
    "section_paiement": "Conditions de paiement et acompte",
    "section_mentions": "Mentions légales BTP détaillées",
}
MISE_EN_FORME_DEFAUT = {
    "modele": "tableau", "couleur_accent": COULEUR_ACCENT_DEFAUT,
    "logo_afficher": True, "logo_position": "gauche",
    "section_validite": True, "section_accord": True, "section_options": False,
    "section_paiement": True, "section_mentions": True,
    "afficher_ttc": True,
    "tva_defaut": 10.0, "devise": "EUR",
}

# Un seul moteur : un modèle n'est qu'un jeu de réglages lu par les fonctions de rendu.
# layout : "standard" (société / cartouche + client à droite) ou "tableau" (grand tableau).
_STYLE_BASE = {"layout": "standard", "bandeau": False, "fond_cartouche": False,
               "fond_entete": False, "fond_section": False, "fond_ttc": False,
               "cadre_client_accent": False, "zebre": None, "echelle": 1.0,
               "interligne": 4.4, "marge_ligne": 3.0, "logo": (55.0, 24.0)}
_ZEBRE = (245, 246, 248)
STYLES = {
    "tableau": dict(_STYLE_BASE, layout="tableau", fond_entete=True, fond_ttc=True, zebre=_ZEBRE),
    "tableau_filets": dict(_STYLE_BASE, layout="tableau"),
    "classique": dict(_STYLE_BASE),
    "classique_zebre": dict(_STYLE_BASE, fond_ttc=True, zebre=_ZEBRE),
    "elegant": dict(_STYLE_BASE, fond_ttc=True, fond_section=True, cadre_client_accent=True,
                    interligne=4.8),
    "entete_colore": dict(_STYLE_BASE, fond_entete=True, fond_ttc=True, cadre_client_accent=True),
    "moderne": dict(_STYLE_BASE, bandeau=True, fond_cartouche=True, fond_entete=True,
                    fond_section=True, fond_ttc=True, cadre_client_accent=True, zebre=_ZEBRE),
    "moderne_doux": dict(_STYLE_BASE, fond_cartouche=True, fond_entete=True, fond_section=True,
                         fond_ttc=True, cadre_client_accent=True, zebre=_ZEBRE),
    "compact": dict(_STYLE_BASE, zebre=(247, 247, 247), echelle=0.88, interligne=3.6,
                    marge_ligne=1.6, logo=(40.0, 16.0)),
    "compact_couleur": dict(_STYLE_BASE, fond_entete=True, fond_cartouche=True, fond_ttc=True,
                            zebre=(247, 247, 247), echelle=0.88, interligne=3.6,
                            marge_ligne=1.6, logo=(40.0, 16.0)),
}

GRIS_TEXTE = (95, 95, 95)
GRIS_FILET = (200, 200, 200)
GRIS_LEGER = (228, 228, 228)
LARGEUR_UTILE = 180.0                     # A4 avec marges de 15 mm
COL_GAUCHE, COL_DROITE = 95.0, 80.0       # en-tête : entreprise | cartouche + client
COLONNES_PDF = (("Désignation", 88, "L"), ("Unité", 14, "C"), ("Qté", 18, "R"),
            ("P.U. HT", 28, "R"), ("Montant HT", 32, "R"))
H_ACCORD, H_LIGNE_TOTAL = 34.0, 5.5       # cadre signature, ligne du bloc totaux


def _hexa(valeur, defaut=COULEUR_ACCENT_DEFAUT) -> str:
    """Couleur « #RRGGBB » valide (sinon la couleur par défaut)."""
    h = _texte(valeur).lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    try:
        int(h, 16)
    except ValueError:
        return defaut
    return f"#{h.upper()}" if len(h) == 6 else defaut


def _rgb(valeur):
    h = _hexa(valeur).lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def _teinte(rgb, force):
    """Éclaircit une couleur vers le blanc (force 0 = couleur, 1 = blanc)."""
    return tuple(round(c + (255 - c) * force) for c in rgb)


def normaliser_mise_en_forme(*couches) -> dict:
    """Fusionne les couches (dict ou JSON, None ignoré) sur les défauts et
    valide chaque valeur : un fichier ancien ou abîmé ne fait jamais planter."""
    mef = dict(MISE_EN_FORME_DEFAUT)
    for couche in couches:
        if isinstance(couche, str):
            try:
                couche = json.loads(couche)
            except ValueError:
                couche = None
        if isinstance(couche, dict):
            mef.update({k: v for k, v in couche.items()
                        if k in MISE_EN_FORME_DEFAUT and not _vide(v)})
    d = MISE_EN_FORME_DEFAUT
    if mef["modele"] not in MODELES:
        mef["modele"] = d["modele"]
    if mef["logo_position"] not in POSITIONS_LOGO:
        mef["logo_position"] = d["logo_position"]
    if mef["devise"] not in DEVISES:
        mef["devise"] = d["devise"]
    mef["couleur_accent"] = _hexa(mef["couleur_accent"])
    tva = _num(mef["tva_defaut"], d["tva_defaut"])
    mef["tva_defaut"] = tva if tva in TVA_AUTORISEES else d["tva_defaut"]
    for k in ["logo_afficher", "afficher_ttc", *SECTIONS_DEVIS]:
        v = mef[k]
        mef[k] = v.strip().lower() in ("1", "true", "oui") if isinstance(v, str) else bool(v)
    return mef


def mise_en_forme_entreprise(ent) -> dict:
    """Préférences de l'entreprise (reprend l'ancienne clé « couleur_accent » à plat)."""
    ancienne = {"couleur_accent": ent.get("couleur_accent")} if ent.get("couleur_accent") else None
    return normaliser_mise_en_forme(ancienne, ent.get("mise_en_forme"))


def _qte(x) -> str:
    return f"{_num(x):g}".replace(".", ",")


def _joindre(*morceaux, sep="  ·  ") -> str:
    return sep.join(m for m in morceaux if m)


# Passe à True dès qu'un PDF a chargé la police Unicode (DejaVu) : on garde alors
# les symboles (€, →, ✓, …) tels quels. Sinon, repli latin-1 (ancien comportement).
_PDF_UNICODE = False


def _txt(s):
    s = str(s)
    if _PDF_UNICODE:
        return s
    for a, b in {"€": "EUR", "œ": "oe", "Œ": "OE", "’": "'", "–": "-",
                 "—": "-", "•": "-", "…": "..."}.items():
        s = s.replace(a, b)
    return s.encode("latin-1", "replace").decode("latin-1")


def _tronquer(pdf, texte, largeur) -> str:
    if pdf.get_string_width(texte) <= largeur:
        return texte
    while texte and pdf.get_string_width(texte + "...") > largeur:
        texte = texte[:-1]
    return texte + "..."


def _validite(infos, ent) -> str:
    jours = infos.get("validite_jours") or ent.get("validite_jours") or ""
    jours = f"{jours} jours" if jours.isdigit() else jours
    jusqu = infos.get("validite") or ""
    if jours and jusqu:
        return f"{jours} (jusqu'au {jusqu})"
    return jours or (f"jusqu'au {jusqu}" if jusqu else "")


def _taille_logo(l_max, h_max):
    """(largeur, hauteur) du logo ramené dans sa boîte, ratio conservé ; None si absent."""
    if not logo_actuel().exists():
        return None
    try:
        from PIL import Image
        with Image.open(logo_actuel()) as im:
            lw, lh = im.size
        k = min(l_max / lw, h_max / lh)
        return lw * k, lh * k
    except Exception:
        return None  # logo illisible : en-tête sans logo plutôt qu'un crash


class _PDFDevis(FPDF):
    """FPDF + réglages de mise en forme ; en-tête allégé (pages 2 et suivantes),
    bandeau éventuel et pied répétés automatiquement à chaque saut de page."""

    def __init__(self, ent, infos, mef, document="devis"):
        super().__init__(format="A4")
        global _PDF_UNICODE
        self.police_nom = "Helvetica"
        try:
            _pol = Path(__file__).resolve().parent / "fonts"
            self.add_font("DejaVu", "", str(_pol / "DejaVuSans.ttf"))
            self.add_font("DejaVu", "B", str(_pol / "DejaVuSans-Bold.ttf"))
            self.add_font("DejaVu", "I", str(_pol / "DejaVuSans-Oblique.ttf"))
            self.add_font("DejaVu", "BI", str(_pol / "DejaVuSans-BoldOblique.ttf"))
            self.police_nom = "DejaVu"
        except Exception:
            self.police_nom = "Helvetica"
        _PDF_UNICODE = (self.police_nom == "DejaVu")
        self.ent, self.infos, self.mef = ent, infos, mef
        self.document = document            # "devis" ou "facture"
        self.forfait = bool(infos.get("forfait"))   # prix global : cases prix/ligne vides
        self.titre = "FACTURE" if document == "facture" else "DEVIS"
        self.style = STYLES[mef["modele"]]
        self.accent = _rgb(mef["couleur_accent"])
        self.set_margins(15, 12, 15)
        self.set_auto_page_break(True, margin=22)

    def police(self, style, taille):
        self.set_font(self.police_nom, style, taille * self.style["echelle"])

    def euro(self, x) -> str:
        dev = self.mef.get("devise", "EUR")
        if dev == "EUR":
            aff = "€" if self.police_nom == "DejaVu" else "EUR"
        else:
            aff = dev
        return f"{_num(x):,.2f}".replace(",", " ").replace(".", ",") + f" {aff}"

    def filet(self, y, couleur=GRIS_FILET, epaisseur=0.3, x=None, largeur=LARGEUR_UTILE):
        x = self.l_margin if x is None else x
        self.set_draw_color(*couleur)
        self.set_line_width(epaisseur)
        self.line(x, y, x + largeur, y)
        self.set_draw_color(0, 0, 0)
        self.set_line_width(0.2)

    def header(self):
        if self.style["bandeau"]:
            self.set_fill_color(*self.accent)
            self.rect(0, 0, self.w, 3, "F")
        if self.page_no() == 1:
            self.set_y(12)
            return
        # en-tête allégé : raison sociale | rappel du cartouche
        self.set_xy(self.l_margin, 8)
        self.police("B", 10)
        self.set_text_color(0, 0, 0)
        raison = _txt(self.ent.get("raison_sociale") or "Mon entreprise")
        self.cell(105, 6, _tronquer(self, raison, 103))
        self.police("B", 9)
        self.set_text_color(*self.accent)
        rappel = _joindre(f"{self.titre} n° {self.infos.get('numero')}", self.infos.get("date"), sep=" du ")
        self.cell(75, 6, _tronquer(self, _txt(rappel), 74), align="R")
        self.set_text_color(0, 0, 0)
        self.filet(15.5)
        self.set_y(19)

    def footer(self):
        e = self.ent
        self.filet(self.h - 15)
        self.set_xy(self.l_margin, self.h - 13.5)
        self.set_font(self.police_nom, "", 6.5)
        self.set_text_color(*GRIS_TEXTE)
        ident = _joindre(e.get("raison_sociale"),
                         f"SIRET {e['siret']}" if e.get("siret") else "",
                         f"TVA intra. {e['tva_intra']}" if e.get("tva_intra") else "",
                         f"Tél. {e['telephone']}" if e.get("telephone") else "",
                         e.get("email"))
        self.cell(160, 4, _tronquer(self, _txt(ident), 158))
        self.cell(20, 4, f"Page {self.page_no()}/{{nb}}", align="R")
        self.set_text_color(0, 0, 0)


def _bloc_texte(pdf, x, largeur, texte, taille, style="", couleur=(0, 0, 0), interligne=None):
    """Paragraphe à gauche, ignoré s'il est vide (jamais de trou ni de libellé seul)."""
    if not texte:
        return
    pdf.police(style, taille)
    pdf.set_text_color(*couleur)
    pdf.set_x(x)
    pdf.multi_cell(largeur, (interligne or taille * 0.45) * pdf.style["echelle"], _txt(texte),
                   align="L", new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(0, 0, 0)


_QSIZE = {"ql-size-small": "7", "ql-size-large": "13", "ql-size-huge": "18"}
_QALIGN = {"ql-align-center": "center", "ql-align-right": "right", "ql-align-justify": "justify"}


def _rgbhex(style):
    m = re.search(r'color:\s*rgb\((\d+),\s*(\d+),\s*(\d+)\)', style or "")
    if m:
        return "#%02x%02x%02x" % (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.search(r'color:\s*(#[0-9a-fA-F]{6})', style or "")
    return m.group(1) if m else None


class _QuillVersPdf(HTMLParser):
    """HTML de l'éditeur riche (Quill) -> HTML compris par fpdf2 write_html
    (couleur <font color>, taille <font size>, listes <ul>/<ol>, alignement <p align>)."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.spans, self.list_type = [], [], []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "span":
            if "ql-ui" in (a.get("class", "") or ""):
                self.spans.append(False)
                return
            color = _rgbhex(a.get("style", ""))
            size = next((_QSIZE[c] for c in (a.get("class", "") or "").split() if c in _QSIZE), None)
            if color or size:
                p = (' color="%s"' % color if color else "") + (' size="%s"' % size if size else "")
                self.out.append("<font%s>" % p)
                self.spans.append(True)
            else:
                self.spans.append(False)
        elif tag in ("ol", "ul"):
            self.list_type.append(tag)
            self.out.append("<%s>" % tag)
        elif tag == "li":
            dl = a.get("data-list")
            want = "ul" if dl == "bullet" else ("ol" if dl == "ordered"
                                                else (self.list_type[-1] if self.list_type else "ul"))
            if self.list_type and self.out and self.out[-1] in ("<ol>", "<ul>") \
                    and self.out[-1] != "<%s>" % want:
                self.out[-1] = "<%s>" % want
                self.list_type[-1] = want
            self.out.append("<li>")
        elif tag == "p":
            al = next((_QALIGN[c] for c in (a.get("class", "") or "").split() if c in _QALIGN), None)
            self.out.append('<p align="%s">' % al if al else "<p>")
        elif tag in ("strong", "b", "em", "i", "u", "br"):
            self.out.append("<%s>" % tag)

    def handle_endtag(self, tag):
        if tag == "span":
            if self.spans and self.spans.pop():
                self.out.append("</font>")
        elif tag in ("ol", "ul"):
            t = self.list_type.pop() if self.list_type else tag
            self.out.append("</%s>" % t)
        elif tag in ("li", "p", "strong", "b", "em", "i", "u"):
            self.out.append("</%s>" % tag)

    def handle_data(self, data):
        import html as _h
        self.out.append(_h.escape(data))


def _quill_to_pdf_html(html_str) -> str:
    p = _QuillVersPdf()
    p.feed(html_str or "")
    return "".join(p.out)


def _est_html(s) -> bool:
    return bool(s) and ("<" in str(s) and ">" in str(s))


def _sans_html(s) -> str:
    return re.sub(r"<[^>]+>", "", str(s or "")).strip()


def _bloc_html(pdf, x, largeur, contenu, taille, couleur=(0, 0, 0)):
    """Rend un bloc de texte riche (HTML de l'éditeur) via write_html, contraint à la
    colonne [x, x+largeur]. Accepte aussi du texte simple (ancien format)."""
    if not contenu:
        return
    pdf.police("", taille)
    pdf.set_text_color(*couleur)
    lm, rm, y = pdf.l_margin, pdf.r_margin, pdf.get_y()
    pdf.set_left_margin(x)
    pdf.set_right_margin(pdf.w - (x + largeur))
    pdf.set_xy(x, y)
    try:
        if _est_html(contenu):
            pdf.write_html(_quill_to_pdf_html(contenu))
        else:
            pdf.multi_cell(largeur, taille * 0.5, _txt(contenu), align="L",
                           new_x="LMARGIN", new_y="NEXT")
    except Exception:
        pdf.set_xy(x, y)
        pdf.multi_cell(largeur, taille * 0.5, _txt(_sans_html(contenu)), align="L",
                       new_x="LMARGIN", new_y="NEXT")
    pdf.set_left_margin(lm)
    pdf.set_right_margin(rm)
    pdf.set_text_color(0, 0, 0)


def _nb_lignes(pdf, texte, largeur, taille, style="") -> int:
    if not texte:
        return 0
    pdf.police(style, taille)
    return len(pdf.multi_cell(largeur, 4, _txt(texte), dry_run=True, output="LINES"))


def _entete_entreprise(pdf, e, x, largeur) -> float:
    """Colonne identité : raison sociale > statut > coordonnées > identifiants
    légaux (le logo est placé par l'appelant). Retourne le bas du bloc."""
    _bloc_texte(pdf, x, largeur, e.get("raison_sociale") or "Mon entreprise", 14, "B", interligne=6.3)
    fj, capital = e.get("forme_juridique"), e.get("capital")
    statut = (f"{fj} au capital de {capital}" if fj and capital
              else fj or (f"Capital social : {capital}" if capital else ""))
    _bloc_texte(pdf, x, largeur, statut, 8.5, "I", GRIS_TEXTE)
    pdf.ln(0.8)
    _bloc_texte(pdf, x, largeur, e.get("adresse"), 9, interligne=4.3)
    _bloc_texte(pdf, x, largeur, _joindre(f"Tél. {e['telephone']}" if e.get("telephone") else "",
                                          e.get("email")), 9, interligne=4.3)
    _bloc_texte(pdf, x, largeur, e.get("site_web"), 9, interligne=4.3)
    legal = _joindre(f"SIRET {e['siret']}" if e.get("siret") else "",
                     f"TVA intra. {e['tva_intra']}" if e.get("tva_intra") else "",
                     f"APE {e['code_ape']}" if e.get("code_ape") else "")
    if legal:
        pdf.ln(1.2)
        _bloc_texte(pdf, x, largeur, legal, 7.5, couleur=GRIS_TEXTE, interligne=3.5)
    return pdf.get_y()


def _cartouche(pdf, infos, ent, x, largeur) -> float:
    """Cartouche devis : titre « DEVIS » + n°, date d'émission, validité (si activée)."""
    st_, haut = pdf.style, pdf.get_y()
    h_titre = 10 * st_["echelle"]
    pdf.set_xy(x + 1, haut)
    pdf.police("B", 15)
    if st_["fond_cartouche"]:
        pdf.set_fill_color(*pdf.accent)
        pdf.rect(x, haut, largeur, h_titre, "F")
        pdf.set_text_color(255, 255, 255)
    else:
        pdf.set_text_color(0, 0, 0)
    pdf.cell(largeur - 2, h_titre, pdf.titre)
    if not st_["fond_cartouche"]:
        pdf.filet(haut + h_titre, pdf.accent, 0.5, x=x, largeur=largeur)
    if pdf.document == "facture":
        lignes = [("N°", infos.get("numero")), ("Date", infos.get("date")),
                  ("Réf. devis", infos.get("reference")), ("Échéance", infos.get("echeance"))]
    else:
        lignes = [("N°", infos.get("numero")), ("Date d'émission", infos.get("date"))]
        if pdf.mef["section_validite"]:
            lignes.append(("Validité", _validite(infos, ent)))
    y = haut + h_titre + 2
    for libelle, valeur in lignes:
        if not valeur:
            continue
        pdf.set_xy(x + 1, y)
        pdf.police("", 8.5)
        pdf.set_text_color(*GRIS_TEXTE)
        pdf.cell(29, 5, _txt(libelle))
        pdf.police("B", 9)
        pdf.set_text_color(0, 0, 0)
        pdf.multi_cell(largeur - 31, 5 * st_["echelle"], _txt(valeur), align="L")
        y = pdf.get_y() + 0.5
    bas = y + 1.5
    pdf.set_draw_color(*(_teinte(pdf.accent, 0.5) if st_["fond_cartouche"] else GRIS_FILET))
    pdf.rect(x, haut, largeur, bas - haut, "D")
    pdf.set_draw_color(0, 0, 0)
    return bas


def _bloc_client(pdf, infos, x, largeur) -> float:
    """Bloc client encadré (omis entièrement s'il n'y a aucune info client)."""
    haut = pdf.get_y()
    nom, adresse, tel = infos.get("client"), infos.get("client_adresse"), infos.get("client_tel")
    if not (nom or adresse or tel):
        return haut
    accent = pdf.style["cadre_client_accent"]
    pdf.set_xy(x + 1, haut + 2)
    pdf.police("B", 7.5)
    pdf.set_text_color(*(pdf.accent if accent else GRIS_TEXTE))
    pdf.cell(largeur - 2, 4, "CLIENT")
    pdf.set_y(haut + 7 * pdf.style["echelle"])
    _bloc_texte(pdf, x + 1, largeur - 2, nom, 10, "B", interligne=5)
    _bloc_texte(pdf, x + 1, largeur - 2, adresse, 9, interligne=4.4)
    _bloc_texte(pdf, x + 1, largeur - 2, f"Tél. {tel}" if tel else "", 9, interligne=4.4)
    bas = pdf.get_y() + 2.5
    pdf.set_draw_color(*(pdf.accent if accent else GRIS_FILET))
    pdf.set_line_width(0.35 if accent else 0.3)
    pdf.rect(x, haut, largeur, bas - haut, "D")
    pdf.set_draw_color(0, 0, 0)
    pdf.set_line_width(0.2)
    return bas


def _entete_page1(pdf, ent, infos):
    """Logo (gauche / centre / droite ou masqué), colonne entreprise à gauche,
    cartouche + client à droite. La suite démarre sous le plus bas des blocs."""
    x, haut = pdf.l_margin, pdf.get_y()
    x_droite = x + LARGEUR_UTILE - COL_DROITE
    y_gauche = y_droite = haut
    taille = _taille_logo(*pdf.style["logo"]) if pdf.mef["logo_afficher"] else None
    if taille:
        w, h = taille
        position = pdf.mef["logo_position"]
        if position == "centre":
            x_logo = x + (LARGEUR_UTILE - w) / 2
            y_gauche = y_droite = haut + h + 4
        elif position == "droite":
            x_logo = x + LARGEUR_UTILE - w
            y_droite = haut + h + 3
        else:
            x_logo = x + pdf.c_margin
            y_gauche = haut + h + 3
        try:
            pdf.image(str(logo_actuel()), x=x_logo, y=haut, w=w, h=h)
        except Exception:
            y_gauche = y_droite = haut
    pdf.set_y(y_gauche)
    bas_gauche = _entete_entreprise(pdf, ent, x, COL_GAUCHE)
    pdf.set_y(y_droite)
    bas_cartouche = _cartouche(pdf, infos, ent, x_droite, COL_DROITE)
    pdf.set_y(bas_cartouche + 4)
    bas_droite = _bloc_client(pdf, infos, x_droite, COL_DROITE)
    pdf.set_y(max(bas_gauche, bas_droite) + 6 * pdf.style["echelle"])


def _objet_chantier(pdf, infos):
    """Lignes « Objet » et « Chantier » sous l'en-tête (chacune omise si vide)."""
    chantier = _joindre(f"début des travaux : {infos['date_debut']}" if infos.get("date_debut") else "",
                        f"durée estimée : {infos['duree']}" if infos.get("duree") else "")
    h = 5 * pdf.style["echelle"]
    for libelle, valeur in (("Objet", infos.get("objet")), ("Chantier", chantier)):
        if not valeur:
            continue
        pdf.set_x(pdf.l_margin + pdf.c_margin)
        pdf.police("B", 9.5)
        pdf.write(h, _txt(f"{libelle} : "))
        pdf.police("", 9.5)
        pdf.write(h, _txt(valeur))
        pdf.ln(h + 0.5)


def _entete_tableau(pdf):
    st_ = pdf.style
    h = 7.5 * st_["echelle"]
    pdf.set_x(pdf.l_margin)
    pdf.police("B", 8.5)
    if st_["fond_entete"]:
        pdf.set_fill_color(*pdf.accent)
        pdf.set_text_color(255, 255, 255)
    y = pdf.get_y()
    for titre, largeur, align in COLONNES_PDF:
        pdf.cell(largeur, h, _txt(titre), fill=st_["fond_entete"], align=align)
    pdf.ln(h)
    if not st_["fond_entete"]:
        pdf.filet(y + h, pdf.accent, 0.5)
    pdf.set_text_color(0, 0, 0)


def _saut_de_page_tableau(pdf):
    pdf.add_page()
    _entete_tableau(pdf)


def _ligne_tableau(pdf, lg, zebre):
    """Une ligne : désignation sur plusieurs lignes si besoin, montants à droite ;
    zébrage ou filet fin selon le modèle ; ne se coupe jamais entre deux pages."""
    st_ = pdf.style
    inter = st_["interligne"]
    l_desig = COLONNES_PDF[0][1]
    pdf.police("", 9)
    designation = _txt(_texte(lg.get("designation")))
    n = max(1, len(pdf.multi_cell(l_desig, inter, designation, dry_run=True, output="LINES",
                                  markdown=True)))
    h = n * inter + st_["marge_ligne"]
    if pdf.will_page_break(h):
        _saut_de_page_tableau(pdf)
        pdf.police("", 9)  # l'en-tête de page laisse une police grasse
    x, y = pdf.l_margin, pdf.get_y()
    if zebre and st_["zebre"]:
        pdf.set_fill_color(*st_["zebre"])
        pdf.rect(x, y, LARGEUR_UTILE, h, "F")
    pdf.set_xy(x, y + st_["marge_ligne"] / 2)
    pdf.multi_cell(l_desig, inter, designation, align="L", markdown=True)
    pdf.set_xy(x + l_desig, y + st_["marge_ligne"] / 2)
    valeurs = (_txt(_texte(lg.get("unite"))), _qte(lg.get("quantite")),
               "" if pdf.forfait else pdf.euro(lg.get("prix_unitaire")),
               "" if pdf.forfait else pdf.euro(montant_ligne(lg)))
    for (_, largeur, align), valeur in zip(COLONNES_PDF[1:], valeurs):
        pdf.cell(largeur, inter, valeur, align=align)
    if not st_["zebre"]:
        pdf.filet(y + h, GRIS_LEGER, 0.1)
    pdf.set_xy(x, y + h)


def _tableau_lignes(pdf, lignes):
    st_ = pdf.style
    _entete_tableau(pdf)
    if not lignes:
        pdf.police("I", 9)
        pdf.set_text_color(*GRIS_TEXTE)
        pdf.cell(LARGEUR_UTILE, 9, "Aucune prestation chiffrée sur ce devis.", align="C",
                 new_x="LMARGIN", new_y="NEXT")
        pdf.set_text_color(0, 0, 0)
    groupes = OrderedDict()
    for lg in lignes:
        groupes.setdefault(_texte(lg.get("groupe")), []).append(lg)
    h_section, h_sous_total = 7 * st_["echelle"], 6.5 * st_["echelle"]
    rang = 0
    for nom_groupe, items in groupes.items():
        if nom_groupe:
            if pdf.will_page_break(h_section + 10):   # pas de titre de section seul en bas de page
                _saut_de_page_tableau(pdf)
            pdf.set_x(pdf.l_margin)
            pdf.police("B", 9)
            y = pdf.get_y()
            if st_["fond_section"]:
                pdf.set_fill_color(*_teinte(pdf.accent, 0.85))
                pdf.set_text_color(*pdf.accent)
            pdf.cell(LARGEUR_UTILE, h_section, _txt(nom_groupe), fill=st_["fond_section"],
                     new_x="LMARGIN", new_y="NEXT")
            if not st_["fond_section"]:
                pdf.filet(y + h_section, GRIS_FILET, 0.2)
            pdf.set_text_color(0, 0, 0)
        for lg in items:
            _ligne_tableau(pdf, lg, zebre=rang % 2 == 1)
            rang += 1
        if nom_groupe and not pdf.forfait:   # pas de sous-total chiffré en mode forfait
            if pdf.will_page_break(h_sous_total):
                _saut_de_page_tableau(pdf)
            pdf.set_x(pdf.l_margin)
            pdf.police("I", 8.5)
            pdf.set_text_color(*GRIS_TEXTE)
            pdf.cell(LARGEUR_UTILE - 32, h_sous_total, _txt(f"Sous-total {nom_groupe}"), align="R")
            pdf.police("B", 9)
            pdf.set_text_color(0, 0, 0)
            pdf.cell(32, h_sous_total, pdf.euro(sum(montant_ligne(lg) for lg in items)), align="R",
                     new_x="LMARGIN", new_y="NEXT")
    pdf.filet(pdf.get_y(), pdf.accent, 0.4)


def _options_variantes(pdf, infos):
    """Section « Options / variantes » non chiffrées (une option par ligne)."""
    options = [o.strip(" -•\t") for o in (infos.get("options") or "").splitlines()]
    options = [o for o in options if o]
    if not (pdf.mef["section_options"] and options):
        return
    hauteur = 6 + 4.2 * sum(_nb_lignes(pdf, o, LARGEUR_UTILE - 6, 8.5) for o in options)
    if pdf.will_page_break(min(hauteur, 40)):
        pdf.add_page()
    pdf.ln(4)
    _bloc_texte(pdf, pdf.l_margin, LARGEUR_UTILE, "Options / variantes (non comprises dans le total)",
                9, "B", couleur=pdf.accent, interligne=5)
    for option in options:
        _bloc_texte(pdf, pdf.l_margin + 3, LARGEUR_UTILE - 3, f"- {option}", 8.5, interligne=4.2)


def _case_a_cocher(pdf, x, y, cote=3.4):
    """Petit carré vide imprimé : le client le coche à la main s'il retient l'option."""
    pdf.set_draw_color(*GRIS_TEXTE)
    pdf.set_line_width(0.3)
    pdf.rect(x, y, cote, cote, "D")
    pdf.set_draw_color(0, 0, 0)
    pdf.set_line_width(0.2)


def _table_options(pdf, options):
    """Lignes « option » chiffrées, présentées à part : case ☐ à cocher + désignation
    + prix, sous un bandeau. Non comprises dans le total du devis."""
    if not options:
        return
    pdf.ln(3)
    if pdf.will_page_break(16):
        pdf.add_page()
    pdf.set_x(pdf.l_margin)
    pdf.police("B", 9.5)
    y = pdf.get_y()
    if pdf.style["fond_section"]:
        pdf.set_fill_color(*_teinte(pdf.accent, 0.85))
    pdf.set_text_color(*pdf.accent)
    pdf.cell(LARGEUR_UTILE, 7, _txt("OPTIONS EN SUPPLÉMENT — à cocher si retenues "
             "(non comprises dans le total)"), fill=pdf.style["fond_section"],
             new_x="LMARGIN", new_y="NEXT")
    if not pdf.style["fond_section"]:
        pdf.filet(y + 7, pdf.accent, 0.3)
    pdf.set_text_color(0, 0, 0)
    pdf.ln(1)
    l_case, l_prix = 8.0, 34.0
    l_desig = LARGEUR_UTILE - l_case - l_prix
    inter = 4.6
    for lg in options:
        pdf.police("", 9)
        desig = _txt(_texte(lg.get("designation")))
        n = max(1, len(pdf.multi_cell(l_desig, inter, desig, dry_run=True, output="LINES",
                                      markdown=True)))
        h = n * inter + 2
        if pdf.will_page_break(h):
            pdf.add_page()
            pdf.police("", 9)
        x, y = pdf.l_margin, pdf.get_y()
        _case_a_cocher(pdf, x + 1.5, y + 1.2)
        pdf.set_xy(x + l_case, y)
        pdf.multi_cell(l_desig, inter, desig, align="L", markdown=True)
        pdf.set_xy(x + l_case + l_desig, y)
        pdf.police("B", 9)
        pdf.cell(l_prix, inter, pdf.euro(montant_ligne(lg)), align="R")
        pdf.set_xy(x, y + h)
    pdf.filet(pdf.get_y(), GRIS_FILET, 0.2)


def _assurances_qualifs(e) -> list:
    """Lignes assurance décennale / RC pro / qualifications (vides omises)."""
    decennale = ""
    if e.get("assurance_nom") or e.get("assurance_police"):
        decennale = _joindre(e.get("assurance_nom"),
                             f"police n° {e['assurance_police']}" if e.get("assurance_police") else "",
                             f"couverture : {e['assurance_couverture']}" if e.get("assurance_couverture") else "")
    rc_pro = _joindre(e.get("rc_pro_nom"),
                      f"police n° {e['rc_pro_police']}" if e.get("rc_pro_police") else "")
    return [m for m in (
        f"Assurance décennale : {decennale}" if decennale else "",
        f"Responsabilité civile professionnelle : {rc_pro}" if rc_pro else "",
        f"Qualifications : {e['qualifications']}" if e.get("qualifications") else "",
    ) if m]


def _mentions_facture(pdf) -> list:
    """Pied de la facture : règlement, coordonnées bancaires, pénalités, assurances."""
    e = pdf.ent
    banque = _joindre(f"IBAN {e['iban']}" if e.get("iban") else "",
                      f"BIC {e['bic']}" if e.get("bic") else "")
    return [m for m in (
        f"Conditions de règlement : {e['conditions_reglement']}" if e.get("conditions_reglement") else "",
        f"Règlement par virement — {banque}" if banque else "",
        f"Pénalités de retard : {e['penalites_retard']}" if e.get("penalites_retard") else "",
        *_assurances_qualifs(e),
        e.get("mention_facture") or "",
    ) if m]


def _mentions_legales(pdf) -> list:
    """Pied du devis selon les sections activées ; champs vides omis."""
    if pdf.document == "facture":
        return _mentions_facture(pdf)
    e, mef = pdf.ent, pdf.mef
    mentions = []
    if mef["section_paiement"] and e.get("conditions_reglement"):
        mentions.append(f"Conditions de règlement : {e['conditions_reglement']}")
    if mef["section_mentions"]:
        mentions += _assurances_qualifs(e)
        mentions.append(e.get("mention_devis") or MENTION_DEVIS_DEFAUT)
    return mentions


def _bon_pour_accord(pdf, x_cadre, y, l_cadre=88.0) -> float:
    """Cadre signature client : consigne + mention manuscrite, date, signature."""
    h = H_ACCORD
    fond = pdf.style["fond_section"]
    if fond:
        pdf.set_fill_color(*_teinte(pdf.accent, 0.85))
        pdf.rect(x_cadre, y, l_cadre, 7, "F")
    pdf.set_xy(x_cadre + 1, y)
    pdf.police("B", 8.5)
    pdf.set_text_color(*pdf.accent)
    pdf.cell(l_cadre - 2, 7, "BON POUR ACCORD")
    if not fond:
        pdf.filet(y + 7, GRIS_FILET, 0.2, x=x_cadre, largeur=l_cadre)
    pdf.set_xy(x_cadre + 1, y + 8.5)
    pdf.police("I", 7.5)
    pdf.set_text_color(*GRIS_TEXTE)
    pdf.multi_cell(l_cadre - 2, 3.6, _txt(f"Daté, signé et précédé de la mention manuscrite : "
                                          f"{MENTION_ACCORD}"), align="L")
    yy = pdf.get_y() + 2
    pdf.set_text_color(0, 0, 0)
    pdf.police("", 8.5)
    pdf.set_xy(x_cadre + 1, yy)
    pdf.cell(l_cadre - 2, 4.5, "Date :")
    pdf.set_xy(x_cadre + 1, yy + 6.5)
    pdf.cell(l_cadre - 2, 4.5, "Signature du client :")
    pdf.set_draw_color(*(_teinte(pdf.accent, 0.4) if fond else GRIS_FILET))
    pdf.rect(x_cadre, y, l_cadre, h, "D")
    pdf.set_draw_color(0, 0, 0)
    return y + h


def _bloc_final(pdf, infos, totaux):
    """À gauche : remarques puis « Bon pour accord » (si activé) ; à droite :
    totaux. Dessous : conditions / mentions légales. Le tout reste groupé
    sur la dernière page."""
    mef, ent = pdf.mef, pdf.ent
    x, x_tot, l_tot, l_val = pdf.l_margin, pdf.l_margin + 95, 85.0, 34.0
    t = totaux
    # Devis « HT seul » : l'utilisateur a décoché l'affichage du TTC (jamais sur facture).
    devis_ht = pdf.document != "facture" and not mef.get("afficher_ttc", True)
    marge, remise = _num(t.get("marge_pct")), _num(t.get("remise_montant"))
    lignes_tot = []
    if marge or remise:
        lignes_tot.append(("Sous-total HT", t["sous_total_ht"], ""))
    if marge:
        lignes_tot.append((f"Marge ({marge:g} %)",
                           t.get("total_ht_brut", t["total_ht"]) - t["sous_total_ht"], ""))
    if remise:
        lib = ("Remise" if t.get("remise_type") == "€"
               else f"Remise ({_num(t.get('remise_valeur')):g} %)")
        lignes_tot.append((lib, -remise, ""))
    if not devis_ht:
        lignes_tot.append(("Total HT", t["total_ht"], "B"))
        lignes_tot.append((f"TVA {_num(t.get('tva_pct')):g} %", t["montant_tva"], ""))

    if pdf.document == "facture":
        lignes_tot.append(("Total TTC", t["total_ttc"], "B"))
        type_f = infos.get("type_facture") or "totale"
        verse = _num(infos.get("acompte_verse"))
        if type_f == "solde" and verse:
            lignes_tot.append(("Acompte déjà facturé", -verse, ""))
        boite_label = (f"ACOMPTE À PAYER ({_num(infos.get('acompte_pct')):g} %)"
                       if type_f == "acompte" else "NET À PAYER")
        boite_montant = _num(infos.get("net_a_payer"), t["total_ttc"])
        note, acompte = infos.get("echeance") and f"À régler avant le {infos['echeance']}", 0.0
        section_accord = False
    else:
        boite_label = "TOTAL HT" if devis_ht else "TOTAL TTC"
        boite_montant, note = (t["total_ht"] if devis_ht else t["total_ttc"]), ""
        pct = _num(ent.get("acompte_pct")) if mef["section_paiement"] else 0.0
        acompte = boite_montant * pct / 100 if 0 < pct <= 100 else 0.0
        section_accord = mef["section_accord"]
    remarques = infos.get("mentions")
    legales = _mentions_legales(pdf)
    # Options chiffrées (devis) : 2 totaux « avec options » sous le TTC.
    opt_ht = _num(t.get("options_ht")) if pdf.document != "facture" else 0.0

    n_opt = (1 if devis_ht else 2) if opt_ht else 0
    # tout le bloc doit tenir sur la page, sinon on passe à la suivante
    h_tot = H_LIGNE_TOTAL * len(lignes_tot) + 10.5 + (6.5 if (acompte or note) else 0) \
        + (n_opt * H_LIGNE_TOTAL + 2 if opt_ht else 0)
    h_rem = 5 + 4 * _nb_lignes(pdf, remarques, 88, 8.5) if remarques else 0
    h_gauche = (h_rem + 3 if remarques else 0) + (H_ACCORD if section_accord else 0)
    h_leg = 5 + 3.4 * sum(_nb_lignes(pdf, m, LARGEUR_UTILE, 7) for m in legales) if legales else 0
    if pdf.will_page_break(4 + max(h_tot, h_gauche) + 5 + h_leg):
        pdf.add_page()

    haut = pdf.get_y() + 4
    y = haut
    for libelle, valeur, style in lignes_tot:
        pdf.set_xy(x_tot, y)
        pdf.police(style, 9.5)
        pdf.cell(l_tot - l_val, H_LIGNE_TOTAL, _txt(libelle), align="R")
        montant = ("- " + pdf.euro(-valeur)) if valeur < 0 else pdf.euro(valeur)
        pdf.cell(l_val, H_LIGNE_TOTAL, montant, align="R")
        y += H_LIGNE_TOTAL
    y += 1.5
    pdf.set_xy(x_tot, y)
    pdf.police("B", 11)
    if pdf.style["fond_ttc"]:
        pdf.set_fill_color(*pdf.accent)
        pdf.rect(x_tot, y, l_tot, 9, "F")
        pdf.set_text_color(255, 255, 255)
    else:
        pdf.filet(y, pdf.accent, 0.5, x=x_tot, largeur=l_tot)
        pdf.filet(y + 9, pdf.accent, 0.5, x=x_tot, largeur=l_tot)
    pdf.cell(l_tot - l_val, 9, boite_label, align="R")
    pdf.cell(l_val, 9, pdf.euro(boite_montant), align="R")
    pdf.set_text_color(0, 0, 0)
    y += 9
    if opt_ht:
        y += 2
        paires = [("Total HT avec options", t.get("total_ht_avec_options"))]
        if not devis_ht:
            paires.append(("Total TTC avec options", t.get("total_ttc_avec_options")))
        for lib, val in paires:
            pdf.set_xy(x_tot, y)
            pdf.police("B", 9.5)
            pdf.cell(l_tot - l_val, H_LIGNE_TOTAL, _txt(lib), align="R")
            pdf.cell(l_val, H_LIGNE_TOTAL, pdf.euro(val), align="R")
            y += H_LIGNE_TOTAL
    if acompte:
        pdf.set_xy(x_tot, y + 1)
        pdf.police("I", 9)
        pdf.cell(l_tot - l_val, 5.5, _txt(f"Acompte à la commande ({pct:g} %)"), align="R")
        pdf.police("B", 9)
        pdf.cell(l_val, 5.5, pdf.euro(acompte), align="R")
        y += 6.5
    elif note:
        pdf.set_xy(x_tot, y + 1)
        pdf.police("I", 8.5)
        pdf.set_text_color(*GRIS_TEXTE)
        pdf.cell(l_tot, 5.5, _txt(note), align="R")
        pdf.set_text_color(0, 0, 0)
        y += 6.5
    bas_droite, y_gauche = y, haut
    if remarques:
        pdf.set_xy(x, haut)
        pdf.police("B", 9)
        pdf.cell(88, 5, "Remarques", new_x="LMARGIN", new_y="NEXT")
        _bloc_html(pdf, x, 88, remarques, 8.5)
        y_gauche = pdf.get_y() + 3
    bas_gauche = _bon_pour_accord(pdf, x, y_gauche) if section_accord else y_gauche

    if legales:
        pdf.set_y(max(bas_droite, bas_gauche) + 5)
        pdf.set_x(x)
        pdf.police("B", 7.5)
        pdf.set_text_color(*GRIS_TEXTE)
        if pdf.document == "facture":
            titre = "Informations de facturation"
        else:
            titre = "Informations légales" if mef["section_mentions"] else "Conditions de paiement"
        pdf.cell(LARGEUR_UTILE, 4.5, titre, new_x="LMARGIN", new_y="NEXT")
        for mention in legales:
            _bloc_texte(pdf, x, LARGEUR_UTILE, mention, 7, couleur=GRIS_TEXTE, interligne=3.4)


def generer_pdf_devis(entreprise, infos, lignes, totaux, mise_en_forme=None, document="devis"):
    """Devis OU facture (`document` = "devis" | "facture"), même moteur. Le modèle,
    la couleur, le logo et les sections viennent de `mise_en_forme` (complété par
    les préférences de l'entreprise puis les défauts). Les montants viennent de
    `totaux` (calculer_totaux). Les coordonnées bancaires ne figurent que sur la
    facture, jamais sur le devis. `infos["options"]` : options non chiffrées (devis).
    Pour une facture, `infos` porte : reference, echeance, type_facture, acompte_pct,
    acompte_verse, net_a_payer."""
    ent = {k: _texte(v) for k, v in (entreprise or {}).items() if not isinstance(v, dict)}
    mef = normaliser_mise_en_forme(mise_en_forme_entreprise(entreprise or {}), mise_en_forme)
    infos = {k: _texte(v) for k, v in (infos or {}).items()}
    pdf = _PDFDevis(ent, infos, mef, document=document)
    pdf.add_page()
    toutes = lignes or []
    # Les options ne sont séparées que sur un devis ; sur une facture tout est facturé.
    if document == "devis":
        base = [l for l in toutes if not _est_option(l)]        # dans le total
        options_chiffrees = [l for l in toutes if _est_option(l)]  # en supplément, hors total
    else:
        base, options_chiffrees = toutes, []
    if pdf.style["layout"] == "tableau":
        _entete_tableau_bleu(pdf, ent, infos)
        _objet_chantier(pdf, infos)
        pdf.ln(1)
        _table_tableur(pdf, base)
        _table_options(pdf, options_chiffrees)
        if document == "devis":
            _options_variantes(pdf, infos)
        _bloc_final(pdf, infos, totaux)
        return bytes(pdf.output())
    _entete_page1(pdf, ent, infos)
    _objet_chantier(pdf, infos)
    pdf.ln(2)
    _tableau_lignes(pdf, base)
    _table_options(pdf, options_chiffrees)
    if document == "devis":
        _options_variantes(pdf, infos)
    _bloc_final(pdf, infos, totaux)
    return bytes(pdf.output())


# --- Modèle « Tableau bleu » (en-tête société/DEVIS, encadré DESTINATAIRE, grand tableau) ----
COLS_TABLEUR = (("Désignation", 86, "L"), ("Qté", 18, "R"), ("Unité", 16, "C"),
                ("P.U. HT (€)", 30, "R"), ("Total HT (€)", 30, "R"))


def _entete_tableau_bleu(pdf, ent, infos):
    """Société à gauche (avec logo), « DEVIS » + n°/dates à droite, puis encadré
    DESTINATAIRE pleine largeur."""
    x, haut = pdf.l_margin, pdf.get_y()
    # logo en haut à gauche, société juste en dessous
    taille = _taille_logo(*pdf.style["logo"]) if pdf.mef["logo_afficher"] else None
    if taille:
        w, h = taille
        try:
            pdf.image(str(logo_actuel()), x=x + pdf.c_margin, y=haut, w=w, h=h)
            pdf.set_y(haut + h + 2)
        except Exception:
            pass
    bas_gauche = _entete_entreprise(pdf, ent, x, 108)
    # bloc DEVIS à droite
    xd, ld = x + LARGEUR_UTILE - 70, 70.0
    pdf.set_xy(xd, haut)
    pdf.police("B", 22)
    pdf.set_text_color(*pdf.accent)
    pdf.cell(ld, 12, pdf.titre, align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(70, 70, 70)
    pdf.police("", 9)
    droite = [f"N° {infos.get('numero', '')}", f"Date d'émission : {infos.get('date', '')}"]
    if pdf.document == "facture":
        droite += [f"Réf. devis {infos['reference']}" if infos.get("reference") else "",
                   f"Échéance : {infos['echeance']}" if infos.get("echeance") else ""]
    elif pdf.mef["section_validite"] and _validite(infos, ent):
        droite.append(f"Valable : {_validite(infos, ent)}")
    for ligne in [d for d in droite if d]:
        pdf.set_x(xd)
        pdf.cell(ld, 5, _txt(ligne), align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(0, 0, 0)
    pdf.set_y(max(bas_gauche, pdf.get_y()) + 4)

    # encadré DESTINATAIRE (pleine largeur, fond clair)
    nom, adr, tel = infos.get("client"), infos.get("client_adresse"), infos.get("client_tel")
    if nom or adr or tel:
        haut_box = pdf.get_y()
        h = 7 + 5 * max(1, _nb_lignes(pdf, nom, LARGEUR_UTILE - 4, 10, "B")) \
            + 4.4 * _nb_lignes(pdf, adr, LARGEUR_UTILE - 4, 9) + (4.4 if tel else 0) + 3
        pdf.set_fill_color(*_teinte(pdf.accent, 0.88))
        pdf.set_draw_color(*_teinte(pdf.accent, 0.4))
        pdf.rect(pdf.l_margin, haut_box, LARGEUR_UTILE, h, "DF")
        pdf.set_draw_color(0, 0, 0)
        pdf.set_xy(pdf.l_margin + 2, haut_box + 2)
        pdf.police("BI", 9)
        pdf.set_text_color(*pdf.accent)
        pdf.cell(LARGEUR_UTILE - 4, 5, "DESTINATAIRE", new_x="LMARGIN", new_y="NEXT")
        pdf.set_text_color(0, 0, 0)
        _bloc_texte(pdf, pdf.l_margin + 2, LARGEUR_UTILE - 4, nom, 10, "B", interligne=5)
        _bloc_texte(pdf, pdf.l_margin + 2, LARGEUR_UTILE - 4, adr, 9, interligne=4.4)
        _bloc_texte(pdf, pdf.l_margin + 2, LARGEUR_UTILE - 4, f"Tél. {tel}" if tel else "", 9, interligne=4.4)
        pdf.set_y(haut_box + h + 3)


def _entete_table_tableur(pdf):
    pdf.set_x(pdf.l_margin)
    pdf.police("B", 9)
    y = pdf.get_y()
    if pdf.style["fond_entete"]:   # en-têtes en aplat de couleur
        pdf.set_fill_color(*pdf.accent)
        pdf.set_text_color(255, 255, 255)
        for titre, w, _ in COLS_TABLEUR:
            pdf.cell(w, 8, _txt(titre), border=1, fill=True, align="C")
        pdf.ln(8)
    else:                          # en-têtes en filets de couleur
        pdf.set_text_color(*pdf.accent)
        for titre, w, _ in COLS_TABLEUR:
            pdf.cell(w, 8, _txt(titre), align="C")
        pdf.ln(8)
        pdf.filet(y, pdf.accent, 0.4)
        pdf.filet(y + 8, pdf.accent, 0.4)
    pdf.set_text_color(0, 0, 0)


def _table_tableur(pdf, lignes):
    _entete_table_tableur(pdf)
    if not lignes:
        pdf.police("I", 9)
        pdf.set_text_color(*GRIS_TEXTE)
        pdf.cell(LARGEUR_UTILE, 9, "Aucune prestation chiffrée sur ce devis.", border=1,
                 align="C", new_x="LMARGIN", new_y="NEXT")
        pdf.set_text_color(0, 0, 0)
        return
    wdes = COLS_TABLEUR[0][1]
    zebre = pdf.style["zebre"]
    for rang, lg in enumerate(lignes):
        pdf.police("", 9)
        desig = _txt(_texte(lg.get("designation")))
        n = max(1, len(pdf.multi_cell(wdes - 2, 4.4, desig, dry_run=True, output="LINES",
                                      markdown=True)))
        h = n * 4.4 + 3
        if pdf.will_page_break(h):
            pdf.add_page()
            _entete_table_tableur(pdf)
            pdf.police("", 9)
        x0, y0 = pdf.l_margin, pdf.get_y()
        if zebre and rang % 2:
            pdf.set_fill_color(*zebre)
            pdf.rect(x0, y0, LARGEUR_UTILE, h, "F")
        pdf.set_draw_color(*GRIS_FILET)
        pdf.rect(x0, y0, LARGEUR_UTILE, h)
        xx = x0
        for _, w, _a in COLS_TABLEUR[:-1]:
            xx += w
            pdf.line(xx, y0, xx, y0 + h)
        pdf.set_draw_color(0, 0, 0)
        pdf.set_xy(x0 + 1, y0 + 1.5)
        pdf.multi_cell(wdes - 2, 4.4, desig, align="L", markdown=True)
        valeurs = (_qte(lg.get("quantite")), _texte(lg.get("unite")),
                   "" if pdf.forfait else pdf.euro(lg.get("prix_unitaire")),
                   "" if pdf.forfait else pdf.euro(montant_ligne(lg)))
        xx = x0 + wdes
        for (_, w, al), v in zip(COLS_TABLEUR[1:], valeurs):
            pdf.set_xy(xx, y0)
            pdf.cell(w, h, _txt(v), align=al)
            xx += w
        pdf.set_xy(x0, y0 + h)
    pdf.ln(1)


def _date_fr(valeur) -> str:
    try:
        return date.fromisoformat(_texte(valeur)).strftime("%d/%m/%Y")
    except ValueError:
        return _texte(valeur)


def generer_pdf_facture(entreprise, rec, delai_paiement=30):
    """PDF d'une facture à partir de sa ligne en base (snapshot figé).
    Réutilise generer_pdf_devis en mode « facture »."""
    t = montants_facture(rec)
    try:
        echeance = (date.fromisoformat(_texte(rec.get("date_facture")))
                    + timedelta(days=delai_paiement)).strftime("%d/%m/%Y")
    except ValueError:
        echeance = ""
    infos = {"numero": rec.get("numero"), "date": _date_fr(rec.get("date_facture")),
             "reference": _texte(rec.get("numero_devis")), "echeance": echeance,
             "client": rec.get("client_nom"), "client_adresse": rec.get("client_adresse"),
             "client_tel": "", "mentions": _texte(rec.get("mentions")),
             "type_facture": t["type_facture"], "acompte_pct": t["acompte_pct"],
             "acompte_verse": t["acompte_verse"], "net_a_payer": t["net_a_payer"]}
    return generer_pdf_devis(entreprise or charger_entreprise(), infos, t["lignes"], t,
                             mise_en_forme=surcharge_mise_en_forme(rec.get("mise_en_forme")),
                             document="facture")


# -----------------------------------------------------------------------------
# FACTURE ÉLECTRONIQUE — Factur-X (PDF/A-3 + XML CII intégré), profil BASIC
# -----------------------------------------------------------------------------
# Unités métier -> codes UN/ECE Rec 20 (unitCode exigé par le XML CII).
_UNITES_CII = {"u": "C62", "ens": "C62", "forfait": "C62", "": "C62", "pce": "C62",
               "m": "MTR", "ml": "MTR", "m²": "MTK", "m2": "MTK", "m³": "MTQ",
               "m3": "MTQ", "h": "HUR", "kg": "KGM", "l": "LTR", "j": "DAY"}


def _facturx_pret(entreprise) -> bool:
    """Factur-X exige au minimum l'identité légale du vendeur (SIRET ou TVA intra)."""
    e = entreprise or {}
    return bool(_FACTURX_OK and (_texte(e.get("siret")) or _texte(e.get("tva_intra"))))


def generer_xml_cii_facture(entreprise, rec) -> bytes:
    """Construit le XML CII (profil Factur-X BASIC) d'une facture : lignes, TVA,
    remise éventuelle, vendeur/acheteur, totaux. Validé contre le XSD par la lib
    facturx au moment de l'intégration dans le PDF."""
    from xml.sax.saxutils import escape as _esc

    e = entreprise or {}
    t = montants_facture(rec)
    lignes = t.get("lignes", [])
    tva_pct = _num(rec.get("tva_pct"), 20.0)
    cat = "E" if tva_pct == 0 else "S"      # E = exonéré (franchise), S = taux normal
    rate = f"{tva_pct:.2f}"

    def _m(x):
        return f"{float(x or 0):.2f}"

    def _partie(nom, adresse, siret, tva):
        legal = (f'<ram:SpecifiedLegalOrganization><ram:ID schemeID="0002">{_esc(siret)}</ram:ID>'
                 f'</ram:SpecifiedLegalOrganization>') if _texte(siret) else ""
        vat = (f'<ram:SpecifiedTaxRegistration><ram:ID schemeID="VA">{_esc(tva)}</ram:ID>'
               f'</ram:SpecifiedTaxRegistration>') if _texte(tva) else ""
        ligne_adr = _esc((_texte(adresse) or "-").replace("\n", " ").replace("\r", " ")[:200])
        return (f'<ram:Name>{_esc(_texte(nom) or "-")}</ram:Name>{legal}'
                f'<ram:PostalTradeAddress><ram:LineOne>{ligne_adr}</ram:LineOne>'
                f'<ram:CountryID>FR</ram:CountryID></ram:PostalTradeAddress>{vat}')

    corps_lignes, total_lignes = [], 0.0
    for i, l in enumerate(lignes, 1):
        q = _num(l.get("quantite")); pu = _num(l.get("prix_unitaire"))
        total_lignes += q * pu
        uc = _UNITES_CII.get((_texte(l.get("unite")) or "").strip().lower(), "C62")
        nom = _texte(l.get("designation")) or f"Ligne {i}"
        # On retire le balisage de mise en forme (**gras**/--souligné--) pour le XML.
        nom = "".join(seg for seg, *_ in _runs_mise_en_forme(nom)) or f"Ligne {i}"
        corps_lignes.append(
            f'<ram:IncludedSupplyChainTradeLineItem>'
            f'<ram:AssociatedDocumentLineDocument><ram:LineID>{i}</ram:LineID></ram:AssociatedDocumentLineDocument>'
            f'<ram:SpecifiedTradeProduct><ram:Name>{_esc(nom)}</ram:Name></ram:SpecifiedTradeProduct>'
            f'<ram:SpecifiedLineTradeAgreement><ram:NetPriceProductTradePrice>'
            f'<ram:ChargeAmount>{_m(pu)}</ram:ChargeAmount></ram:NetPriceProductTradePrice></ram:SpecifiedLineTradeAgreement>'
            f'<ram:SpecifiedLineTradeDelivery><ram:BilledQuantity unitCode="{uc}">{q:.2f}</ram:BilledQuantity>'
            f'</ram:SpecifiedLineTradeDelivery>'
            f'<ram:SpecifiedLineTradeSettlement>'
            f'<ram:ApplicableTradeTax><ram:TypeCode>VAT</ram:TypeCode><ram:CategoryCode>{cat}</ram:CategoryCode>'
            f'<ram:RateApplicablePercent>{rate}</ram:RateApplicablePercent></ram:ApplicableTradeTax>'
            f'<ram:SpecifiedTradeSettlementLineMonetarySummation><ram:LineTotalAmount>{_m(q * pu)}</ram:LineTotalAmount>'
            f'</ram:SpecifiedTradeSettlementLineMonetarySummation></ram:SpecifiedLineTradeSettlement>'
            f'</ram:IncludedSupplyChainTradeLineItem>')

    total_ht = _num(t.get("total_ht"))
    remise = round(total_lignes - total_ht, 2)
    bloc_remise = ""
    if remise > 0.009:
        bloc_remise = (
            f'<ram:SpecifiedTradeAllowanceCharge><ram:ChargeIndicator><udt:Indicator>false</udt:Indicator>'
            f'</ram:ChargeIndicator><ram:ActualAmount>{_m(remise)}</ram:ActualAmount>'
            f'<ram:CategoryTradeTax><ram:TypeCode>VAT</ram:TypeCode><ram:CategoryCode>{cat}</ram:CategoryCode>'
            f'<ram:RateApplicablePercent>{rate}</ram:RateApplicablePercent></ram:CategoryTradeTax>'
            f'</ram:SpecifiedTradeAllowanceCharge>')

    try:
        d0 = date.fromisoformat(_texte(rec.get("date_facture")))
    except ValueError:
        d0 = date.today()
    issue = d0.strftime("%Y%m%d")
    echeance = (d0 + timedelta(days=30)).strftime("%Y%m%d")

    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rsm:CrossIndustryInvoice xmlns:rsm="urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100" '
        'xmlns:ram="urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100" '
        'xmlns:udt="urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100">'
        '<rsm:ExchangedDocumentContext><ram:GuidelineSpecifiedDocumentContextParameter>'
        '<ram:ID>urn:cen.eu:en16931:2017#compliant#urn:factur-x.eu:1p0:basic</ram:ID>'
        '</ram:GuidelineSpecifiedDocumentContextParameter></rsm:ExchangedDocumentContext>'
        f'<rsm:ExchangedDocument><ram:ID>{_esc(_texte(rec.get("numero")))}</ram:ID><ram:TypeCode>380</ram:TypeCode>'
        f'<ram:IssueDateTime><udt:DateTimeString format="102">{issue}</udt:DateTimeString></ram:IssueDateTime>'
        '</rsm:ExchangedDocument>'
        '<rsm:SupplyChainTradeTransaction>'
        f'{"".join(corps_lignes)}'
        '<ram:ApplicableHeaderTradeAgreement>'
        f'<ram:SellerTradeParty>{_partie(e.get("raison_sociale") or e.get("nom"), e.get("adresse"), e.get("siret"), e.get("tva_intra"))}</ram:SellerTradeParty>'
        f'<ram:BuyerTradeParty>{_partie(rec.get("client_nom"), rec.get("client_adresse"), None, None)}</ram:BuyerTradeParty>'
        '</ram:ApplicableHeaderTradeAgreement>'
        '<ram:ApplicableHeaderTradeDelivery/>'
        '<ram:ApplicableHeaderTradeSettlement>'
        '<ram:InvoiceCurrencyCode>EUR</ram:InvoiceCurrencyCode>'
        f'<ram:ApplicableTradeTax><ram:CalculatedAmount>{_m(t.get("montant_tva"))}</ram:CalculatedAmount>'
        f'<ram:TypeCode>VAT</ram:TypeCode><ram:BasisAmount>{_m(total_ht)}</ram:BasisAmount>'
        f'<ram:CategoryCode>{cat}</ram:CategoryCode><ram:RateApplicablePercent>{rate}</ram:RateApplicablePercent>'
        '</ram:ApplicableTradeTax>'
        f'{bloc_remise}'
        '<ram:SpecifiedTradePaymentTerms><ram:DueDateDateTime>'
        f'<udt:DateTimeString format="102">{echeance}</udt:DateTimeString></ram:DueDateDateTime></ram:SpecifiedTradePaymentTerms>'
        '<ram:SpecifiedTradeSettlementHeaderMonetarySummation>'
        f'<ram:LineTotalAmount>{_m(total_lignes)}</ram:LineTotalAmount>'
        f'<ram:AllowanceTotalAmount>{_m(remise if remise > 0.009 else 0)}</ram:AllowanceTotalAmount>'
        f'<ram:TaxBasisTotalAmount>{_m(total_ht)}</ram:TaxBasisTotalAmount>'
        f'<ram:TaxTotalAmount currencyID="EUR">{_m(t.get("montant_tva"))}</ram:TaxTotalAmount>'
        f'<ram:GrandTotalAmount>{_m(t.get("total_ttc"))}</ram:GrandTotalAmount>'
        f'<ram:DuePayableAmount>{_m(t.get("total_ttc"))}</ram:DuePayableAmount>'
        '</ram:SpecifiedTradeSettlementHeaderMonetarySummation>'
        '</ram:ApplicableHeaderTradeSettlement></rsm:SupplyChainTradeTransaction></rsm:CrossIndustryInvoice>')
    return xml.encode("utf-8")


def generer_facturx_facture(entreprise, rec) -> bytes:
    """Facture au format Factur-X : PDF lisible (generer_pdf_facture) + XML CII
    intégré en PDF/A-3. La lib valide le XML contre le XSD ; en cas d'échec on
    laisse l'exception remonter (l'appelant affiche un message)."""
    entreprise = entreprise or charger_entreprise()
    pdf_bytes = bytes(generer_pdf_facture(entreprise, rec))
    xml_bytes = generer_xml_cii_facture(entreprise, rec)
    return _facturx_generate(pdf_bytes, xml_bytes, flavor="factur-x", level="basic")


# -----------------------------------------------------------------------------
# AUTH — hachage des mots de passe (PBKDF2)
# -----------------------------------------------------------------------------
_ITERATIONS = 200_000


def hacher_mdp(mot_de_passe: str) -> str:
    sel = pysecrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", mot_de_passe.encode(), sel.encode(), _ITERATIONS)
    return f"{sel}${h.hex()}"


def verifier_mdp(mot_de_passe: str, empreinte: str) -> bool:
    try:
        sel, attendu = empreinte.split("$", 1)
    except (ValueError, AttributeError):
        return False
    h = hashlib.pbkdf2_hmac("sha256", mot_de_passe.encode(), sel.encode(), _ITERATIONS)
    return pysecrets.compare_digest(h.hex(), attendu)


def generer_mdp(longueur: int = 12) -> str:
    alphabet = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(pysecrets.choice(alphabet) for _ in range(longueur))


# -----------------------------------------------------------------------------
# AUTH — gestion des comptes en base
# -----------------------------------------------------------------------------
def init_utilisateurs():
    eng = get_engine()
    with eng.begin() as con:
        con.execute(text("""CREATE TABLE IF NOT EXISTS utilisateurs (
            identifiant TEXT PRIMARY KEY,
            mdp_hash TEXT NOT NULL,
            actif BOOLEAN DEFAULT TRUE,
            date_creation TEXT)"""))


def lister_utilisateurs():
    eng = get_engine()
    try:
        with eng.begin() as con:
            rows = con.execute(text(
                "SELECT identifiant, actif, date_creation FROM utilisateurs ORDER BY identifiant"
            )).fetchall()
        return [{"identifiant": r[0], "actif": r[1], "date_creation": r[2]} for r in rows]
    except Exception:
        return []


def creer_utilisateur(identifiant: str, mot_de_passe: str) -> bool:
    identifiant = (identifiant or "").strip().lower()
    if not identifiant or not mot_de_passe:
        return False
    eng = get_engine()
    with eng.begin() as con:
        existe = con.execute(
            text("SELECT 1 FROM utilisateurs WHERE identifiant = :i"),
            {"i": identifiant}).fetchone()
        if existe:
            return False
        con.execute(text("""INSERT INTO utilisateurs
            (identifiant, mdp_hash, actif, date_creation)
            VALUES (:i, :h, TRUE, :d)"""),
            {"i": identifiant, "h": hacher_mdp(mot_de_passe),
             "d": datetime.now().strftime("%Y-%m-%d %H:%M")})
    return True


def reinitialiser_mdp(identifiant: str):
    identifiant = (identifiant or "").strip().lower()
    nouveau = generer_mdp()
    eng = get_engine()
    with eng.begin() as con:
        res = con.execute(text("UPDATE utilisateurs SET mdp_hash = :h WHERE identifiant = :i"),
                          {"h": hacher_mdp(nouveau), "i": identifiant})
        if res.rowcount == 0:
            return None
    return nouveau


def changer_mdp(identifiant: str, ancien: str, nouveau: str) -> bool:
    identifiant = (identifiant or "").strip().lower()
    eng = get_engine()
    with eng.begin() as con:
        row = con.execute(text("SELECT mdp_hash FROM utilisateurs WHERE identifiant = :i"),
                          {"i": identifiant}).fetchone()
        if not row or not verifier_mdp(ancien, row[0]):
            return False
        con.execute(text("UPDATE utilisateurs SET mdp_hash = :h WHERE identifiant = :i"),
                    {"h": hacher_mdp(nouveau), "i": identifiant})
    return True


def desactiver_utilisateur(identifiant: str, actif: bool):
    eng = get_engine()
    with eng.begin() as con:
        con.execute(text("UPDATE utilisateurs SET actif = :a WHERE identifiant = :i"),
                    {"a": actif, "i": (identifiant or "").strip().lower()})


def supprimer_utilisateur(identifiant: str) -> bool:
    """Supprime le compte (ligne utilisateurs). Ne supprime PAS les données
    rattachées à cet owner (devis, clients, bibliothèque) : elles restent en
    base mais deviennent inaccessibles sans compte. Suppression de compte
    uniquement, volontairement non destructive pour les données."""
    identifiant = (identifiant or "").strip().lower()
    if not identifiant:
        return False
    try:
        eng = get_engine()
        with eng.begin() as con:
            con.execute(text("DELETE FROM utilisateurs WHERE identifiant = :i"),
                        {"i": identifiant})
        return True
    except Exception:
        return False


def authentifier(identifiant: str, mot_de_passe: str) -> bool:
    identifiant = (identifiant or "").strip().lower()
    eng = get_engine()
    try:
        with eng.begin() as con:
            row = con.execute(
                text("SELECT mdp_hash, actif FROM utilisateurs WHERE identifiant = :i"),
                {"i": identifiant}).fetchone()
    except Exception:
        return False
    if not row or not row[1]:
        return False
    if not verifier_mdp(mot_de_passe, row[0]):
        return False
    # Abonnement : date d'expiration dépassée => accès bloqué
    try:
        exp = _reglage_lire(identifiant, "expiration")
        if exp and exp[0]:
            if date.fromisoformat(str(exp[0])[:10]) < date.today():
                return False
    except Exception:
        pass
    return True


def check_password():
    def credentials_entered():
        u = st.session_state.get("login_user", "")
        p = st.session_state.get("login_pass", "")
        if u == st.secrets["APP_USER"] and p == st.secrets["APP_PASSWORD"]:
            st.session_state["auth_ok"] = True
            st.session_state["is_admin"] = True
            st.session_state["user"] = u
            st.session_state.pop("login_pass", None)
            return
        if authentifier(u, p):
            st.session_state["auth_ok"] = True
            st.session_state["is_admin"] = False
            st.session_state["user"] = u.strip().lower()
            st.session_state.pop("login_pass", None)
            return
        st.session_state["auth_ok"] = False

    if st.session_state.get("auth_ok"):
        return True

    st.subheader("Connexion")
    st.text_input("Identifiant", key="login_user")
    st.text_input("Mot de passe", type="password", key="login_pass")
    st.button("Se connecter", on_click=credentials_entered)
    if st.session_state.get("auth_ok") is False:
        st.error("Identifiant ou mot de passe incorrect.")
    st.caption("Mot de passe oublié ? Contacte l'administrateur pour le réinitialiser.")
    return False


def panneau_comptes(zone=None):
    zone = zone or st.sidebar
    if not st.session_state.get("is_admin"):
        with zone.expander("🔑 Changer mon mot de passe", expanded=zone is st):
            a = st.text_input("Mot de passe actuel", type="password", key="chg_old")
            n1 = st.text_input("Nouveau mot de passe", type="password", key="chg_n1")
            n2 = st.text_input("Confirmer", type="password", key="chg_n2")
            if st.button("Valider le changement"):
                if len(n1) < 8:
                    st.error("8 caractères minimum.")
                elif n1 != n2:
                    st.error("Les deux saisies ne correspondent pas.")
                elif changer_mdp(st.session_state.get("user"), a, n1):
                    st.success("Mot de passe modifié.")
                else:
                    st.error("Mot de passe actuel incorrect.")
        with zone.expander("❓ Poser une question à l'administrateur", expanded=zone is st):
            st.caption("Ton message est envoyé par mail à l'administrateur. "
                       "Il ne voit aucune de tes données, seulement ta question.")
            q = st.text_area("Ta question", key="q_admin", height=100,
                             placeholder="Ex. Comment ajouter un ouvrage à mon devis ?")
            if st.button("📨 Envoyer la question"):
                if not q.strip():
                    st.error("Écris ta question d'abord.")
                elif envoyer_question_admin(st.session_state.get("user", ""), q.strip()):
                    st.success("Question envoyée à l'administrateur.")
                    st.session_state["q_admin"] = ""
                else:
                    st.warning("Envoi impossible pour l'instant (l'administrateur n'a pas encore "
                               "activé la réception des mails). Réessaie plus tard.")
        return

    with zone.expander("👤 Gestion des comptes (admin)", expanded=zone is st):
        st.caption("Crée un compte par client. Le mot de passe n'est affiché qu'une fois.")
        st.markdown("**Créer un compte**")
        new_id = st.text_input("Identifiant du client", key="adm_id")
        if st.button("Créer le compte"):
            if not new_id.strip():
                st.error("Donne un identifiant.")
            else:
                mdp = generer_mdp()
                if creer_utilisateur(new_id, mdp):
                    st.success(f"Compte « {new_id.strip().lower()} » créé.")
                    st.code(mdp, language=None)
                    st.warning("Note ce mot de passe MAINTENANT et transmets-le au client "
                               "par un canal sûr. Il ne sera plus affiché.")
                else:
                    st.error("Cet identifiant existe déjà.")

        st.divider()
        st.markdown("**Réinitialiser un mot de passe**")
        comptes = [u["identifiant"] for u in lister_utilisateurs()]
        if not comptes:
            st.caption("Aucun compte client pour l'instant.")
        else:
            cible = st.selectbox("Compte", comptes, key="adm_reset")
            if st.button("Générer un nouveau mot de passe"):
                nouveau = reinitialiser_mdp(cible)
                if nouveau:
                    st.success(f"Nouveau mot de passe pour « {cible} » :")
                    st.code(nouveau, language=None)
                    st.warning("Transmets-le au client. Il ne sera plus affiché.")
                else:
                    st.error("Compte introuvable.")

            st.divider()
            st.markdown("**🛟 Accéder à un compte (mode support)**")
            st.caption("Entre dans le compte d'un client pour consulter et corriger ses données "
                       "en cas de problème. Un bandeau te le rappelle en haut, et tu reviens à ton "
                       "compte en un clic.")
            cible_sup = st.selectbox("Compte à dépanner", comptes, key="adm_support")
            if st.button(f"🛟 Entrer dans le compte « {cible_sup} »"):
                st.session_state["support_owner"] = cible_sup
                _reinitialiser_devis()   # repart d'un devis vierge, numéro du compte consulté
                st.session_state["flash"] = f"Mode support activé : compte « {cible_sup} »."
                st.rerun()

            st.divider()
            st.markdown("**⚙️ Gérer un compte**")
            st.caption("Cycle de vie du compte, assistant IA dédié et abonnement. "
                       "« Suspendre » ou une date d'expiration dépassée bloquent la connexion ; "
                       "le plan est un simple statut indicatif.")
            infos = {u["identifiant"]: u for u in lister_utilisateurs()}
            cible_g = st.selectbox("Compte à gérer", comptes, key="adm_gerer")
            if cible_g:
                u = infos.get(cible_g, {})
                col_a, col_b = st.columns(2)
                with col_a:
                    actif = st.checkbox("Compte actif (décocher = suspendre)",
                                        value=bool(u.get("actif", True)),
                                        key=f"adm_actif_{cible_g}")
                with col_b:
                    plan_row = _reglage_lire(cible_g, "plan")
                    plan_actuel = plan_row[0] if (plan_row and plan_row[0]) else "essai"
                    plans = ["essai", "payant", "suspendu"]
                    idx_p = plans.index(plan_actuel) if plan_actuel in plans else 0
                    plan = st.selectbox("Plan / abonnement", plans, index=idx_p,
                                        key=f"adm_plan_{cible_g}")

                st.markdown("_Infos & contact du client_")

                def _lire_info(cle):
                    r = _reglage_lire(cible_g, cle)
                    return r[0] if (r and r[0]) else ""

                col_c, col_d = st.columns(2)
                with col_c:
                    soc = st.text_input("Raison sociale", value=_lire_info("compte_societe"),
                                        key=f"adm_soc_{cible_g}")
                    email_c = st.text_input("Email", value=_lire_info("compte_email"),
                                            key=f"adm_email_{cible_g}",
                                            placeholder="client@exemple.fr")
                with col_d:
                    contact = st.text_input("Personne à contacter",
                                            value=_lire_info("compte_contact"),
                                            key=f"adm_contact_{cible_g}")
                    tel_c = st.text_input("Téléphone", value=_lire_info("compte_tel"),
                                          key=f"adm_tel_{cible_g}")
                notes_c = st.text_area("Notes internes (non visibles par le client)",
                                       value=_lire_info("compte_notes"),
                                       key=f"adm_notes_{cible_g}", height=80)

                st.markdown("_Assistant IA de ce compte_")
                assist_perso = _assistant_actif_client(cible_g)
                opts = ["Réglage global", "Activé", "Désactivé"]
                idx_a = 1 if assist_perso is True else (2 if assist_perso is False else 0)
                choix_assist = st.radio("Assistant IA", opts, index=idx_a, horizontal=True,
                                        key=f"adm_assist_{cible_g}",
                                        label_visibility="collapsed")
                bud_row = _reglage_lire(cible_g, "assistant_budget")
                try:
                    bud_val = float(bud_row[0]) if (bud_row and bud_row[0]) else ASSISTANT_BUDGET_MOIS_EUR
                except Exception:
                    bud_val = ASSISTANT_BUDGET_MOIS_EUR
                budget = st.number_input("Budget mensuel assistant (€)", min_value=0.0,
                                         value=float(bud_val), step=1.0,
                                         key=f"adm_budget_{cible_g}")

                exp_row = _reglage_lire(cible_g, "expiration")
                a_exp = bool(exp_row and exp_row[0])
                avec_exp = st.checkbox("Définir une date d'expiration", value=a_exp,
                                       key=f"adm_hasexp_{cible_g}")
                exp_date = None
                if avec_exp:
                    try:
                        defaut = (date.fromisoformat(str(exp_row[0])[:10]) if a_exp
                                  else date.today() + timedelta(days=365))
                    except Exception:
                        defaut = date.today() + timedelta(days=365)
                    exp_date = st.date_input("Expire le", value=defaut, key=f"adm_exp_{cible_g}")

                if st.button("💾 Enregistrer les réglages", key=f"adm_save_{cible_g}"):
                    desactiver_utilisateur(cible_g, actif)
                    _reglage_ecrire(cible_g, "plan", valeur=plan)
                    if choix_assist == "Activé":
                        _reglage_ecrire(cible_g, "assistant_actif", valeur="1")
                    elif choix_assist == "Désactivé":
                        _reglage_ecrire(cible_g, "assistant_actif", valeur="0")
                    else:
                        _reglage_ecrire(cible_g, "assistant_actif", valeur="")
                    _reglage_ecrire(cible_g, "assistant_budget", valeur=str(budget))
                    _reglage_ecrire(cible_g, "expiration",
                                    valeur=(exp_date.isoformat() if (avec_exp and exp_date) else ""))
                    _reglage_ecrire(cible_g, "compte_societe", valeur=soc.strip())
                    _reglage_ecrire(cible_g, "compte_contact", valeur=contact.strip())
                    _reglage_ecrire(cible_g, "compte_email", valeur=email_c.strip())
                    _reglage_ecrire(cible_g, "compte_tel", valeur=tel_c.strip())
                    _reglage_ecrire(cible_g, "compte_notes", valeur=notes_c.strip())
                    st.success(f"Réglages du compte « {cible_g} » enregistrés.")

                st.markdown("_Zone sensible_")
                conf = st.checkbox(f"Je confirme vouloir supprimer le compte « {cible_g} »",
                                   key=f"adm_delconf_{cible_g}")
                if st.button("🗑️ Supprimer définitivement ce compte",
                             key=f"adm_del_{cible_g}", disabled=not conf):
                    if supprimer_utilisateur(cible_g):
                        st.success(f"Compte « {cible_g} » supprimé. Ses données restent en "
                                   "base mais ne sont plus accessibles sans compte.")
                        st.rerun()
                    else:
                        st.error("Suppression impossible.")

            st.divider()
            st.markdown("**Comptes existants**")
            st.dataframe(pd.DataFrame(lister_utilisateurs()), width="stretch",
                         hide_index=True)

    with zone.expander("🔔 Notifications par mail (admin)", expanded=False):
        st.caption("Reçois un mail à chaque enregistrement important (devis, facture, client, prix) "
                   "dans n'importe quel compte, et les questions des comptes clients. Les alertes "
                   "automatiques ne contiennent aucune donnée confidentielle (juste le compte, "
                   "l'action et l'heure).")
        notif = charger_notif()
        email = st.text_input("Adresse mail où recevoir les alertes", value=notif["email"],
                              key="notif_email", placeholder="toi@exemple.fr")
        actif = st.checkbox("Activer les alertes automatiques", value=notif["actif"],
                            key="notif_actif")
        c_n1, c_n2 = st.columns(2)
        if c_n1.button("💾 Enregistrer", key="notif_save"):
            enregistrer_notif(email, actif)
            st.success("Réglage des notifications enregistré.")
        if c_n2.button("✉️ Envoyer un mail de test", key="notif_test"):
            if not _texte(email):
                st.error("Indique d'abord une adresse mail.")
            elif not smtp_pret():
                st.warning("L'envoi de mails n'est pas encore configuré (SMTP). Je peux te guider "
                           "pour l'activer avec ton adresse mail.")
            else:
                ok, err = envoyer_mail_detail(
                    email, "[Chiffrage CVC] Test",
                    "Ceci est un mail de test depuis ton logiciel de chiffrage. "
                    "Si tu le reçois, les notifications fonctionnent.")
                if ok:
                    st.success("Mail de test envoyé. Vérifie ta boîte (et les spams).")
                else:
                    st.error(f"Échec de l'envoi — détail : {err}")
                    st.caption("Astuce : « Authentication » = mot de passe d'application à revérifier ; "
                               "« Connection/timeout » = le réseau bloque le port 587 (pare-feu/antivirus/box).")
        if not smtp_pret():
            st.info("ℹ️ L'envoi de mails n'est pas encore branché. Donne-moi le feu vert et je "
                    "t'explique comment le configurer (mot de passe d'application Gmail, par ex.).")


# ----------------------------------------------------------------------------
# MISE EN FORME DU DEVIS (panneau de choix + aperçu)
# ----------------------------------------------------------------------------
_EXEMPLE_APERCU = {
    "infos": {"numero": "DEV-EXEMPLE", "date": date.today().strftime("%d/%m/%Y"),
              "client": "M. et Mme Exemple", "client_adresse": "1 rue de l'Exemple\n69000 Lyon",
              "objet": "Remplacement chaudière par pompe à chaleur", "duree": "3 jours",
              "options": "Robinets thermostatiques connectés\nDésembouage du réseau"},
    "lignes": [
        {"groupe": "Dépose", "designation": "Dépose chaudière existante", "unite": "forfait",
         "quantite": 1, "prix_unitaire": 450.0},
        {"groupe": "Installation", "designation": "Pompe à chaleur air/eau 11 kW", "unite": "u",
         "quantite": 1, "prix_unitaire": 7900.0},
        {"groupe": "Installation", "designation": "Tube cuivre 22 mm", "unite": "ml",
         "quantite": 18, "prix_unitaire": 24.0},
        {"groupe": "Installation", "designation": "Mise en service", "unite": "h",
         "quantite": 3, "prix_unitaire": 65.0},
    ],
}


@st.cache_data(show_spinner=False, max_entries=64)
def _apercu_png(ent_json, mef_json, devis_json, signature_logo):
    """Page 1 du PDF en image (None si pypdfium2 n'est pas installé)."""
    try:
        import pypdfium2 as pdfium
    except ImportError:
        return None
    d = json.loads(devis_json)
    pdf = generer_pdf_devis(json.loads(ent_json), d["infos"], d["lignes"], d["totaux"],
                            mise_en_forme=json.loads(mef_json))
    image = pdfium.PdfDocument(pdf)[0].render(scale=3.0).to_pil()
    buf = BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


@st.cache_data(show_spinner=False, max_entries=256)
def _vignette_modele(ent_json, modele, couleur, logo_sig):
    """Petite image d'un modèle (devis d'exemple) pour la galerie de choix."""
    try:
        import pypdfium2 as pdfium
    except ImportError:
        return None
    ex = _EXEMPLE_APERCU
    tot = calculer_totaux(ex["lignes"], 0, 10)
    pdf = generer_pdf_devis(json.loads(ent_json), ex["infos"], ex["lignes"], tot,
                            mise_en_forme={"modele": modele, "couleur_accent": couleur})
    image = pdfium.PdfDocument(pdf)[0].render(scale=0.7).to_pil()
    buf = BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def galerie_modeles(base, couleur, cle) -> str:
    """Affiche une vignette par modèle ; un clic choisit. Retourne le modèle choisi."""
    modeles = list(MODELES)
    etat = f"{cle}_modele_sel"
    if st.session_state.get(etat) not in modeles:
        st.session_state[etat] = base["modele"] if base["modele"] in modeles else modeles[0]
    st.markdown("**Modèle de devis** — clique sur une vignette pour le choisir")
    ent_json = json.dumps(charger_entreprise(), ensure_ascii=False, sort_keys=True, default=str)
    sig = logo_actuel().stat().st_mtime if logo_actuel().exists() else 0
    cols = st.columns(2)
    for i, k in enumerate(modeles):
        with cols[i % 2]:
            png = _vignette_modele(ent_json, k, couleur, sig)
            if png:
                _image_inline(png)
            choisi = st.session_state[etat] == k
            if st.button(("✅ " if choisi else "") + MODELES[k], key=f"{cle}_pick_{k}",
                         width="stretch", type="primary" if choisi else "secondary"):
                st.session_state[etat] = k
                st.rerun()
    st.caption(DESCRIPTION_MODELES.get(st.session_state[etat], ""))
    return st.session_state[etat]


def _image_inline(png_bytes, caption=None):
    """Affiche une image PNG en data-URI base64 (inline), sans passer par le endpoint
    /media/ de Streamlit — celui-ci « perd » parfois les octets issus d'une fonction
    @st.cache_data sur Streamlit Cloud, ce qui donnait « Image source error » (aperçu cassé)."""
    import base64
    b64 = base64.b64encode(png_bytes).decode()
    st.markdown(
        f'<img src="data:image/png;base64,{b64}" '
        f'style="width:100%;height:auto;border-radius:4px;" alt="{caption or ""}"/>',
        unsafe_allow_html=True)
    if caption:
        st.caption(caption)


def afficher_apercu(ent, mef, infos=None, lignes=None, totaux=None):
    """Aperçu de la page 1 avec les choix courants (devis réel ou exemple)."""
    if not lignes:
        infos, lignes = _EXEMPLE_APERCU["infos"], _EXEMPLE_APERCU["lignes"]
        totaux = calculer_totaux(lignes, 0, mef["tva_defaut"])
    signature_logo = logo_actuel().stat().st_mtime if logo_actuel().exists() else 0
    png = _apercu_png(json.dumps(ent, ensure_ascii=False, sort_keys=True, default=str),
                      json.dumps(mef, sort_keys=True),
                      json.dumps({"infos": infos, "lignes": lignes, "totaux": totaux},
                                 ensure_ascii=False, sort_keys=True, default=str),
                      signature_logo)
    if png:
        _image_inline(png, caption="Aperçu — page 1")
    else:
        st.info("Aperçu indisponible : installe le module pypdfium2 (requirements.txt).")


def _boutons_export(ent, infos, lignes, totaux, mef, numero, prefixe):
    """Boutons de téléchargement du devis (Excel / Word / CSV / image) de l'expander « Autres exports »."""
    ttc = mef.get("afficher_ttc", True)
    c1, c2 = st.columns(2)
    c1.download_button("📊 Excel (.xlsx)",
                       generer_excel_devis(ent, infos, lignes, totaux, afficher_ttc=ttc),
                       f"{numero}.xlsx",
                       "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                       width="stretch", key=f"{prefixe}_excel")
    docx = generer_docx_devis(ent, infos, lignes, totaux, afficher_ttc=ttc)
    c2.download_button("📝 Word (.docx)", docx or b"", f"{numero}.docx",
                       "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                       width="stretch", disabled=not docx, key=f"{prefixe}_word")
    c3, c4 = st.columns(2)
    c3.download_button("🧾 Données (CSV)",
                       generer_csv_devis(ent, infos, lignes, totaux, afficher_ttc=ttc),
                       f"{numero}.csv", "text/csv",
                       width="stretch", key=f"{prefixe}_csv")
    png = generer_png_devis(ent, infos, lignes, totaux, mise_en_forme=mef)
    c4.download_button("🖼️ Image (.png)", png or b"", f"{numero}.png", "image/png",
                       width="stretch", disabled=not png, key=f"{prefixe}_png")
    if not docx:
        st.caption("Export Word indisponible ici : ajoute « python-docx » à requirements.txt.")
    if not png:
        st.caption("Export image indisponible ici : installe « pypdfium2 ».")


def panneau_mise_en_forme(base: dict, cle: str) -> dict:
    """Choix de mise en forme, préremplis avec `base`. Retourne le dict normalisé.
    `cle` distingue les instances (entreprise, nouveau devis, devis en édition)."""
    # Couleur d'abord : les vignettes des modèles s'affichent dans cette couleur.
    noms = list(PALETTE_ACCENT) + ["Personnalisée"]
    actuel = next((n for n, h in PALETTE_ACCENT.items() if h == base["couleur_accent"]), "Personnalisée")
    c1, c2 = st.columns([2, 1])
    choix = c1.selectbox("Couleur d'accent", noms, index=noms.index(actuel), key=f"{cle}_palette")
    if choix == "Personnalisée":
        couleur = c2.color_picker("Code couleur", base["couleur_accent"], key=f"{cle}_hex")
    else:
        couleur = PALETTE_ACCENT[choix]
        c2.color_picker("Code couleur", couleur, disabled=True, key=f"{cle}_hex_{choix}")

    modele = galerie_modeles(base, couleur, cle)

    c3, c4 = st.columns([1, 2])
    logo = c3.toggle("Afficher le logo", base["logo_afficher"], key=f"{cle}_logo")
    positions = list(POSITIONS_LOGO)
    position = c4.radio("Position du logo", positions, index=positions.index(base["logo_position"]),
                        format_func=POSITIONS_LOGO.get, horizontal=True, disabled=not logo,
                        key=f"{cle}_logo_pos")

    st.markdown("**Sections incluses**")
    sections = {k: st.checkbox(lib, base[k], key=f"{cle}_{k}") for k, lib in SECTIONS_DEVIS.items()}
    afficher_ttc = st.toggle(
        "Afficher le Total TTC sur le devis", base["afficher_ttc"], key=f"{cle}_ttc",
        help="Décoché : le devis s'affiche en HT (sans TVA ni TTC) et le total mis en avant "
             "devient le Total HT. N'affecte pas les factures.")

    c5, c6 = st.columns(2)
    tva = c5.selectbox("Taux de TVA par défaut", TVA_AUTORISEES,
                       index=TVA_AUTORISEES.index(base["tva_defaut"]),
                       format_func=lambda v: f"{v:g} %", key=f"{cle}_tva")
    devise = c6.selectbox("Devise d'affichage", DEVISES, index=DEVISES.index(base["devise"]),
                          key=f"{cle}_devise")
    return normaliser_mise_en_forme({"modele": modele, "couleur_accent": couleur,
                                     "logo_afficher": logo, "logo_position": position,
                                     "afficher_ttc": afficher_ttc,
                                     "tva_defaut": tva, "devise": devise, **sections})


def choix_mise_en_forme_devis(mef_entreprise, surcharge, cle, options_init=""):
    """Bloc « Mise en forme de ce devis » : suit l'entreprise ou personnalise.
    Retourne (mise en forme effective, surcharge à stocker ou None, options)."""
    perso = st.checkbox("Personnaliser la mise en forme pour ce devis",
                        value=surcharge is not None, key=f"{cle}_perso",
                        help="Décoché : le devis suit les préférences de l'entreprise "
                             "(Mon entreprise > Présentation des devis).")
    if perso:
        surcharge = panneau_mise_en_forme(normaliser_mise_en_forme(mef_entreprise, surcharge), cle)
    else:
        surcharge = None
        st.caption(f"Préférences de l'entreprise : modèle {MODELES[mef_entreprise['modele']]}.")
    effective = normaliser_mise_en_forme(mef_entreprise, surcharge)
    options = ""
    if effective["section_options"]:
        options = st.text_area("Options / variantes non chiffrées (une par ligne)",
                               value=options_init, key=f"{cle}_options", height=80)
    return effective, surcharge, options


# ----------------------------------------------------------------------------
# ÉDITION D'UN DEVIS EXISTANT
# ----------------------------------------------------------------------------
def _nouvel_id() -> str:
    """Fabrique UNIQUE d'identifiant de ligne de devis. Tout le code passe par ici
    (jamais token_hex en direct pour une ligne) : aucune ligne ne peut se retrouver
    sans id, et le format se règle à un seul endroit. 8 octets = collision négligeable."""
    return pysecrets.token_hex(8)


def _assurer_ids_uniques(lignes):
    """Garantit un _id non vide ET unique pour chaque ligne (liste de dicts).
    Réassigne les ids manquants ou déjà vus. Modifie et renvoie la liste.
    Point de passage à appeler à chaque matérialisation des lignes."""
    vus = set()
    for lg in lignes:
        i = lg.get("_id")
        if not (isinstance(i, str) and i) or i in vus:
            i = _nouvel_id()
            lg["_id"] = i
        vus.add(i)
    return lignes


def _assurer_ids_uniques_df(df):
    """Même garantie pour un DataFrame de lignes (colonne _id). Renvoie le df."""
    if "_id" not in df.columns:
        df["_id"] = [_nouvel_id() for _ in range(len(df))]
        return df
    vus, ids = set(), []
    for v in df["_id"].tolist():
        if not (isinstance(v, str) and v) or v in vus:
            v = _nouvel_id()
        vus.add(v)
        ids.append(v)
    df["_id"] = ids
    return df


def _df_edition(lignes) -> pd.DataFrame:
    """Lignes JSON -> DataFrame pour l'éditeur (colonne « ordre » pour réordonner)."""
    df = pd.DataFrame(lignes)
    for c in COLS_EDITION:
        if c not in df.columns:
            df[c] = None
    df = df[COLS_EDITION].reset_index(drop=True)
    # Identifiant stable ET unique par ligne : sert d'ancre à la mise en forme et à
    # toute opération par _id (suppression, modif), même après réordonnancement/ajout.
    df = _assurer_ids_uniques_df(df)
    # Types forcés : sur un devis sans ligne, pandas typerait les colonnes texte
    # en float et st.data_editor refuserait de les éditer.
    df["ordre"] = pd.Series([float(i) for i in range(1, len(df) + 1)], index=df.index, dtype=float)
    for c in ("quantite", "prix_unitaire", "prix_fourniture", "mo_unit"):
        df[c] = pd.to_numeric(df[c], errors="coerce").astype(float)
    # anciennes lignes sans PU : PU = fourniture + MO
    sans_pu = df["prix_unitaire"].isna()
    df.loc[sans_pu, "prix_unitaire"] = (df.loc[sans_pu, "prix_fourniture"].fillna(0)
                                        + df.loc[sans_pu, "mo_unit"].fillna(0))
    df["mo_active"] = pd.Series([True if _vide(v) else bool(v) for v in df["mo_active"]],
                                index=df.index, dtype=bool)
    df["option"] = pd.Series([False if _vide(v) else bool(v) for v in df["option"]],
                             index=df.index, dtype=bool)
    for c in ("groupe", "designation", "unite"):
        df[c] = pd.Series([_texte(v) for v in df[c]], index=df.index, dtype="string")
    return df


def _ligne_blanche(r) -> bool:
    return all(_vide(r.get(c)) for c in ("designation", "unite", "quantite", "prix_unitaire"))


def _ventiler_pu(pu, fourn, mo, mo_active):
    """Garde fourniture / MO cohérents avec le PU saisi : le flux « Dupliquer »
    recalcule PU = fourniture + MO, il doit retrouver le même prix."""
    mo_app = mo if mo_active else 0.0
    if abs(fourn + mo_app - pu) < 0.005:
        return fourn, mo, mo_active
    if pu >= mo_app:
        return pu - mo_app, mo, mo_active
    return pu, mo, False


def lignes_depuis_editeur(df):
    """Nettoie, valide et trie les lignes saisies. Retourne (lignes, erreurs)."""
    enregs = list(enumerate(df.to_dict("records"), start=1))
    enregs.sort(key=lambda p: (_vide(p[1].get("ordre")), _num(p[1].get("ordre")), p[0]))
    lignes, erreurs = [], []
    for n, r in enregs:
        desig, unite = _texte(r.get("designation")), _texte(r.get("unite"))
        q, pu = r.get("quantite"), r.get("prix_unitaire")
        if _ligne_blanche(r):
            continue  # ligne vide ajoutée puis laissée telle quelle : ignorée
        err = []
        if not desig:
            err.append(f"Ligne {n} : désignation obligatoire.")
        if _num(q) < 0:
            err.append(f"Ligne {n} : quantité négative.")
        if _num(pu) < 0:
            err.append(f"Ligne {n} : prix unitaire négatif.")
        if err:
            erreurs.extend(err)
            continue
        q, pu = _num(q), _num(pu)
        mo_active = True if _vide(r.get("mo_active")) else bool(r.get("mo_active"))
        fourn, mo, mo_active = _ventiler_pu(pu, _num(r.get("prix_fourniture")),
                                            _num(r.get("mo_unit")), mo_active)
        lignes.append({"groupe": _texte(r.get("groupe")), "designation": desig, "unite": unite,
                       "quantite": q, "prix_fourniture": fourn, "mo_unit": mo,
                       "mo_active": bool(mo_active), "prix_unitaire": pu, "montant_ht": q * pu,
                       "option": False if _vide(r.get("option")) else bool(r.get("option"))})
    return lignes, erreurs


def _num_fr(x) -> float:
    """Nombre tolérant au format français copié depuis Excel : « 1 200,00 », « 24,5 »,
    « 1.200,00 € », espaces insécables et symbole € acceptés."""
    s = str(x or "")
    s = re.sub(r"[^\d,.\-]", "", s.replace("\xa0", "").replace(" ", "").replace(" ", ""))
    if not s:
        return 0.0
    if "," in s and "." in s:          # le dernier séparateur rencontré = la décimale
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")   # 1.200,00 -> 1200.00
        else:
            s = s.replace(",", "")                      # 1,200.00 -> 1200.00
    elif "," in s:
        s = s.replace(",", ".")                         # 24,5 -> 24.5
    try:
        return float(s)
    except ValueError:
        return 0.0


def lignes_depuis_colle(texte) -> list:
    """Bloc copié depuis Excel -> lignes de devis. Une ligne par poste ; colonnes
    séparées par une tabulation (copie directe d'Excel) ou un « ; ». Ordre des
    colonnes : Désignation [, Quantité, Unité, PU HT]. La désignation seule suffit."""
    lignes = []
    for brute in (texte or "").replace("\r", "").split("\n"):
        if not brute.strip():
            continue
        sep = "\t" if "\t" in brute else (";" if ";" in brute else None)
        cols = [c.strip() for c in (brute.split(sep) if sep else [brute])]
        desig = cols[0] if cols else ""
        if not desig:
            continue
        qte = _num_fr(cols[1]) if len(cols) > 1 and cols[1] else 1.0
        unite = (cols[2] if len(cols) > 2 and cols[2] else "u")
        pu = _num_fr(cols[3]) if len(cols) > 3 and cols[3] else 0.0
        lignes.append({"_id": _nouvel_id(), "groupe": "", "designation": desig,
                       "unite": unite, "quantite": qte, "prix_unitaire": pu,
                       "prix_fourniture": pu, "mo_unit": 0.0, "mo_active": False,
                       "montant_ht": qte * pu, "option": False})
    return lignes


def _figer_edition(etat, df):
    """Remplace la source de l'éditeur et change sa clé (sinon Streamlit
    ré-appliquerait les anciennes modifications sur la nouvelle source)."""
    garder = [not _ligne_blanche(r) for r in df.to_dict("records")]
    etat["df"] = df[garder].reset_index(drop=True)
    etat["version"] += 1


def _fermer_edition(message=None):
    st.session_state.pop("ed_etat", None)
    if message:
        st.session_state["flash"] = message
    st.rerun()  # rerun complet = fermeture du dialog


def _cb_sans_mo_edition():
    """Modifier : bascule « fourniture seule » — recalcule le prix unitaire des lignes
    venues de la bibliothèque (celles qui portent une main-d'œuvre)."""
    etat = st.session_state.get("ed_etat")
    if not etat:
        return
    sans_mo = st.session_state.get("ed_sans_mo", False)
    df = etat["df"].copy()
    fourn = pd.to_numeric(df["prix_fourniture"], errors="coerce").fillna(0.0)
    mo = pd.to_numeric(df["mo_unit"], errors="coerce").fillna(0.0)
    masque = mo != 0
    df.loc[masque, "prix_unitaire"] = fourn[masque] + (0.0 if sans_mo else mo[masque])
    _figer_edition(etat, df)


@st.dialog("✏️ Modifier le devis", width="large")
def dialog_modifier_devis(numero, taux_horaire):
    etat = st.session_state.get("ed_etat")
    if not etat or etat.get("numero") != numero:
        tous = charger_devis()
        sel = tous[tous["numero"] == numero]
        if sel.empty:
            st.error(f"Devis {numero} introuvable.")
            return
        rec = sel.iloc[0].to_dict()
        illisible = False
        try:
            lignes_init = json.loads(rec["lignes_json"]) if not _vide(rec.get("lignes_json")) else []
        except Exception:
            lignes_init, illisible = [], True
        comp = complement_devis(numero)
        tva = _num(rec.get("tva_pct"), 20.0)
        try:
            d = date.fromisoformat(_texte(rec.get("date_devis")))
        except ValueError:
            d = date.today()
        etat = {"numero": numero, "rec": rec, "date_modif": comp["date_modif"],
                "mef": comp["mise_en_forme"], "options": comp["options_variantes"],
                "jeton": pysecrets.token_hex(4), "version": 0, "df": _df_edition(lignes_init),
                "tva_hors_liste": tva not in TVA_AUTORISEES, "lignes_illisibles": illisible}
        st.session_state["ed_etat"] = etat
        st.session_state.update({
            "ed_client_nom": _texte(rec.get("client_nom")),
            "ed_client_adresse": _texte(rec.get("client_adresse")),
            "ed_date": d, "ed_tva": tva if tva in TVA_AUTORISEES else 20.0,
            "ed_date_debut": _texte(rec.get("date_debut")), "ed_duree": _texte(rec.get("duree")),
            "ed_marge": _num(rec.get("marge_pct")), "ed_remise_type": comp["remise_type"],
            "ed_remise_valeur": comp["remise_valeur"], "ed_mentions": comp["mentions"],
            "ed_forfait": _num(rec.get("montant_forfait")) > 0,
            "ed_forfait_montant": _num(rec.get("montant_forfait"))})

    rec = etat["rec"]
    st.caption(f"Devis **{numero}** — statut : {_texte(rec.get('statut')) or 'En attente'}"
               + (f" — dernière modif : {etat['date_modif']}" if etat["date_modif"] else ""))
    if etat["lignes_illisibles"]:
        st.error("Les lignes enregistrées sont illisibles : enregistrement bloqué pour ne pas les écraser.")
    if etat["tva_hors_liste"]:
        st.warning(f"TVA enregistrée ({_num(rec.get('tva_pct')):g} %) hors liste autorisée : "
                   "remplacée par 20 %, vérifie avant d'enregistrer.")

    # ---- Assistant IA (fenêtre dans le devis en édition) — admin, ou clients si activé ----
    if _assistant_visible():
        with st.expander("🤖 Assistant IA (bêta) — demande-lui de modifier ce devis"):
            _panneau_assistant(input_key="ed_assistant_input")

    # ---- En-tête ----
    c1, c2 = st.columns([2, 1])
    client_nom = c1.text_input("Client", key="ed_client_nom")
    date_devis = c2.date_input("Date", key="ed_date", format="DD/MM/YYYY")
    client_adresse = st.text_area("Adresse du client", key="ed_client_adresse", height=68)
    c4, c5 = st.columns(2)
    date_debut = c4.text_input("Début des travaux", key="ed_date_debut")
    duree = c5.text_input("Durée estimée", key="ed_duree")

    # ---- Lignes ----
    st.markdown("**Lignes du devis**")
    st.caption("« + » sous le tableau = ligne vide · cocher une ligne puis 🗑️ = suppression · "
               "pour réordonner, change « Ordre » puis « Appliquer l'ordre ».")
    st.caption("📋 Comme dans Excel : sélectionne des cases (ou une ligne) puis **Ctrl+C** / **Ctrl+V** "
               "pour copier-coller et dupliquer.")
    st.caption("✏️ Dans une désignation : **…** pour le gras, --…-- pour le souligné (rendu sur le PDF).")
    st.caption("☑️ Coche « Option » pour une ligne en supplément : son prix s'affiche mais ne compte "
               "pas dans le total ; le client coche la case ☐ sur le PDF s'il la retient.")
    edite = st.data_editor(
        etat["df"], num_rows="dynamic", width="stretch",
        column_order=["ordre", "option", "groupe", "designation", "unite", "quantite", "prix_unitaire"],
        column_config={
            "ordre": st.column_config.NumberColumn("Ordre", step=1, format="%d", width="small"),
            "option": st.column_config.CheckboxColumn("Option", width="small",
                help="Ligne en supplément, non comprise dans le total (le client la coche s'il la retient)."),
            "groupe": st.column_config.TextColumn("Ensemble"),
            "designation": st.column_config.TextColumn("Désignation", width="large"),
            "unite": st.column_config.TextColumn("Unité", width="small"),
            "quantite": st.column_config.NumberColumn("Qté", min_value=0.0, format="%.2f"),
            "prix_unitaire": st.column_config.NumberColumn("PU HT (€)", min_value=0.0, format="%.2f")},
        key=f"ed_lignes_{etat['jeton']}_{etat['version']}")

    # Les lignes ajoutees dans la grille ou depuis la bibliotheque arrivent sans _id :
    # on leur en donne un (stable) avant toute mise en forme pour viser la bonne ligne.
    _ids = edite["_id"].tolist() if "_id" in edite.columns else []
    vus = set()
    doublon = False
    for v in _ids:
        if not (isinstance(v, str) and v) or v in vus:
            doublon = True
            break
        vus.add(v)
    if doublon:
        edite = _assurer_ids_uniques_df(edite)
        _figer_edition(etat, edite)
        st.rerun(scope="fragment")

    if st.button("↕️ Appliquer l'ordre", key="ed_ordre"):
        df = edite.copy()
        df["_pos"] = range(len(df))
        df = df.sort_values(["ordre", "_pos"], na_position="last").drop(columns="_pos")
        df["ordre"] = [float(i) for i in range(1, len(df) + 1)]
        _figer_edition(etat, df)
        st.rerun(scope="fragment")

    with st.expander("📚 Ajouter une ligne depuis la bibliothèque"):
        biblio = charger_bibliotheque()
        rech = st.text_input("🔍 Filtrer", key="ed_rech")
        options = [i for i in biblio.index
                   if not rech or rech.lower() in str(biblio.loc[i, "designation"]).lower()
                   or rech.lower() in str(biblio.loc[i, "code"]).lower()]
        if not options:
            st.caption("Aucun ouvrage." if biblio.empty else "Aucun ouvrage ne correspond.")
        else:
            b1, b2, b3 = st.columns([3, 1, 1])
            choix = b1.selectbox("Ouvrage", options, key="ed_biblio_choix",
                                 format_func=lambda i: f"{biblio.loc[i, 'designation']} ({biblio.loc[i, 'unite']})")
            qte = b2.number_input("Quantité", min_value=0.0, value=1.0, step=1.0, key="ed_biblio_qte")
            if b3.button("➕ Ajouter", key="ed_biblio_ajout", width="stretch"):
                o = biblio.loc[choix].to_dict()
                fourn = _num(o.get("prix_fourniture"))
                mo = prix_mo(_num(o.get("temps_mo")), _num(o.get("nb_poseurs")),
                             _num(o.get("taux_horaire")) or taux_horaire)
                sans_mo = st.session_state.get("ed_sans_mo", False)
                nouvelle = {"_id": _nouvel_id(),
                            "ordre": _num(edite["ordre"].max()) + 1, "groupe": "",
                            "designation": _texte(o.get("designation")), "unite": _texte(o.get("unite")),
                            "quantite": qte, "prix_unitaire": fourn + (0 if sans_mo else mo),
                            "prix_fourniture": fourn, "mo_unit": mo, "mo_active": True}
                _figer_edition(etat, pd.concat([edite, pd.DataFrame([nouvelle])], ignore_index=True))
                st.rerun(scope="fragment")

    maj = editeur_mise_en_forme_ligne(
        list(zip(edite["_id"].tolist(), edite["designation"].tolist())), "ed")
    if maj:
        pos, _cid, desig = maj
        if 0 <= pos < len(edite):            # application par POSITION (ligne exacte)
            edite.iloc[pos, edite.columns.get_loc("designation")] = desig
            _figer_edition(etat, edite)
            st.rerun(scope="fragment")

    # ---- Remarques (apparaissent sous le tableau sur le PDF) ----
    st.markdown("##### 📝 Remarques sur le devis")
    st.caption("Texte libre imprimé sous le tableau, en bas du devis (couleur, taille, listes, alignement).")
    mentions = _editeur_bloc("Remarques — apparaissent sous le tableau sur le PDF",
                             st.session_state.get("ed_mentions", ""), "ed_mentions_rich")

    # ---- Options (TVA, marge, remise, main-d'œuvre, présentation) ----
    ent = charger_entreprise()
    with st.expander("⚙️ Options : TVA, marge, remise, main-d'œuvre, présentation"):
        o1, o2, o3, o4 = st.columns(4)
        tva_pct = o1.selectbox("TVA", TVA_AUTORISEES, format_func=lambda v: f"{v:g} %", key="ed_tva")
        marge_pct = o2.number_input("Marge (%)", min_value=0.0, step=1.0, key="ed_marge")
        remise_type = o3.radio("Remise en", ["%", "€"], horizontal=True, key="ed_remise_type")
        remise_valeur = o4.number_input(f"Remise ({remise_type})", min_value=0.0, step=1.0,
                                        key="ed_remise_valeur")
        st.checkbox("Fourniture seule (sans main-d'œuvre)", key="ed_sans_mo",
                    on_change=_cb_sans_mo_edition,
                    help="Recalcule le prix des lignes venues de la bibliothèque, avec ou sans pose.")
        st.checkbox("Montant forfaitaire global (un seul prix, sans prix par ligne)", key="ed_forfait",
                    help="Les lignes décrivent les prestations sans prix unitaire ; le montant total HT "
                         "saisi devient le total du devis (P.U. et totaux par ligne masqués sur le PDF).")
        if st.session_state.get("ed_forfait"):
            st.number_input("Montant total HT du devis (€)", min_value=0.0, step=10.0,
                            key="ed_forfait_montant")
        st.markdown("**Présentation du devis**")
        mef_devis, surcharge_devis, options_devis = choix_mise_en_forme_devis(
            mise_en_forme_entreprise(ent), etat["mef"], f"ed_mef_{etat['jeton']}", etat["options"])

    # ---- Validation + recalcul en direct ----
    lignes, erreurs = lignes_depuis_editeur(edite)
    forfait_actif = bool(st.session_state.get("ed_forfait"))
    forfait_montant = _num(st.session_state.get("ed_forfait_montant")) if forfait_actif else 0.0
    totaux = calculer_totaux(lignes, marge_pct, tva_pct, remise_type, remise_valeur,
                             forfait=forfait_montant if forfait_actif else None)
    if remise_type == "%" and remise_valeur > 100:
        erreurs.append("Remise : 100 % maximum.")
    if remise_type == "€" and remise_valeur > totaux["total_ht_brut"] + 1e-9:
        erreurs.append("Remise supérieure au total HT.")
    for e in erreurs:
        st.warning(e)

    if lignes:
        with st.expander("Total HT par ligne (recalculé)", expanded=True):
            st.dataframe(pd.DataFrame([{"Désignation": l["designation"], "Qté": l["quantite"],
                                        "Unité": l["unite"], "PU HT (€)": l["prix_unitaire"],
                                        "Total HT (€)": l["montant_ht"]} for l in lignes]),
                         hide_index=True, width="stretch",
                         column_config={"PU HT (€)": st.column_config.NumberColumn(format="%.2f"),
                                        "Total HT (€)": st.column_config.NumberColumn(format="%.2f")})
    else:
        st.info("Aucune ligne : le devis (et son PDF) sera à 0 €.")

    def eur(x):
        return f"{x:,.2f} €".replace(",", " ")

    m = st.columns(3) + st.columns(3)  # 2 rangées : lisible même en fenêtre étroite
    m[0].metric("Sous-total HT", eur(totaux["sous_total_ht"]))
    m[1].metric(f"Marge {totaux['marge_pct']:g} %",
                eur(totaux["total_ht_brut"] - totaux["sous_total_ht"]))
    m[2].metric("Remise", eur(-totaux["remise_montant"]) if totaux["remise_montant"] else "—")
    m[3].metric("Total HT", eur(totaux["total_ht"]))
    m[4].metric(f"TVA {tva_pct:g} %", eur(totaux["montant_tva"]))
    m[5].metric("Total TTC", eur(totaux["total_ttc"]))
    if totaux.get("options_ht"):
        st.caption(f"Options (en supplément, hors total) : + {eur(totaux['options_ht'])} HT · "
                   f"Total HT avec toutes les options : {eur(totaux['total_ht_avec_options'])} · "
                   f"Total TTC avec options : {eur(totaux['total_ttc_avec_options'])}")


    # ---- Actions ----
    bloque = bool(erreurs) or etat["lignes_illisibles"]
    vj = str(ent.get("validite_jours") or "").strip()
    infos = {"numero": numero, "client": client_nom, "client_adresse": client_adresse,
             "client_tel": "", "date": date_devis.strftime("%d/%m/%Y"),
             "validite": (date_devis + timedelta(days=int(vj))).strftime("%d/%m/%Y") if vj.isdigit() else None,
             "validite_jours": ent.get("validite_jours"), "date_debut": date_debut,
             "duree": duree, "mentions": mentions.strip(), "options": options_devis,
             "forfait": "oui" if forfait_actif else ""}
    champs = {"date_devis": str(date_devis), "client_nom": client_nom.strip(),
              "client_adresse": client_adresse, "date_debut": date_debut, "duree": duree,
              "marge_pct": float(marge_pct), "tva_pct": float(tva_pct),
              "montant_forfait": float(forfait_montant) if forfait_actif else None,
              "lignes_json": json.dumps(lignes, ensure_ascii=False)}

    a1, a2, a3, a4 = st.columns(4)
    if a1.button("💾 Enregistrer", type="primary", disabled=bloque, width="stretch"):
        if mettre_a_jour_devis(numero, champs):
            enregistrer_complement(numero, remise_type, remise_valeur, mentions.strip())
            enregistrer_mise_en_forme(numero, surcharge_devis, options_devis)
            _fermer_edition(f"Devis {numero} mis à jour.")
        else:
            st.error("Ce devis n'existe plus en base.")
    if a2.button("🆕 Enregistrer comme nouveau", disabled=bloque, width="stretch"):
        nouveau = prochain_numero()
        if sauvegarder_devis({"numero": nouveau, **champs, "statut": "En attente"}):
            enregistrer_complement(nouveau, remise_type, remise_valeur, mentions.strip())
            enregistrer_mise_en_forme(nouveau, surcharge_devis, options_devis)
            if not st.session_state.get("nd_enregistre"):  # évite un doublon côté « Nouveau devis »
                st.session_state.numero_courant = prochain_numero()
            _fermer_edition(f"Nouveau devis {nouveau} créé à partir de {numero}.")
        else:
            st.error("Numéro déjà pris, réessaie.")
    pdf_bytes = b""
    if not bloque:
        try:
            pdf_bytes = generer_pdf_devis(ent, infos, lignes, totaux, mise_en_forme=mef_devis)
        except Exception as exc:
            st.error(f"Génération PDF impossible : {exc}")
    a3.download_button("📄 Régénérer le PDF", pdf_bytes, f"{numero}.pdf", "application/pdf",
                       disabled=bloque or not pdf_bytes, width="stretch", key="ed_pdf")
    if a4.button("✖️ Annuler", width="stretch"):
        _fermer_edition()

    voir = st.toggle("👁️ Voir l'aperçu", key="ed_apercu", disabled=bloque)
    if bloque:
        st.caption("Corrige les lignes signalées pour débloquer l'aperçu et les exports.")
    if voir and not bloque:
        afficher_apercu(ent, mef_devis, infos, lignes, totaux)
    if not bloque:
        with st.expander("Autres exports"):
            _boutons_export(ent, infos, lignes, totaux, mef_devis, numero, "ed")


# ----------------------------------------------------------------------------
# NOUVEAU DEVIS (parcours simplifié : un écran, 4 étapes)
# ----------------------------------------------------------------------------
NOUVEAU_CLIENT = "➕ Nouveau client"
NB_POSTES_FREQUENTS = 8


def _eur(x) -> str:
    return f"{_num(x):,.2f} €".replace(",", " ").replace(".", ",")


def _prix_ouvrage(o, taux_horaire):
    """(fourniture, main-d'œuvre) d'une unité d'un ouvrage de la bibliothèque."""
    fourn = _num(o.get("prix_fourniture"))
    mo = prix_mo(_num(o.get("temps_mo")), _num(o.get("nb_poseurs")),
                 _num(o.get("taux_horaire")) or taux_horaire)
    return fourn, mo


def _nouvelle_ligne(designation="", unite="u", quantite=1.0, fourn=0.0, mo=0.0, groupe="",
                    pu=None, mo_active=True) -> dict:
    """Ligne de devis en cours de saisie (« _id » sert de clé aux champs à l'écran)."""
    return {"_id": _nouvel_id(), "groupe": groupe, "designation": designation,
            "unite": unite or "u", "quantite": float(quantite), "prix_fourniture": fourn,
            "mo_unit": mo, "mo_active": mo_active,
            "prix_unitaire": fourn + mo if pu is None else pu}


def _ajouter_ouvrage(o, taux_horaire, quantite=1.0, groupe=""):
    fourn, mo = _prix_ouvrage(o, taux_horaire)
    sans_mo = st.session_state.get("nd_sans_mo", False)
    st.session_state.devis_lignes.append(_nouvelle_ligne(
        _texte(o.get("designation")), _texte(o.get("unite")), quantite, fourn, mo, groupe,
        pu=fourn + (0 if sans_mo else mo)))


def lignes_propres(lignes) -> list:
    """Lignes prêtes à enregistrer : sans « _id », fourniture / MO cohérents avec
    le prix unitaire saisi, montant recalculé."""
    propres = []
    for lg in lignes:
        q, pu = _num(lg.get("quantite")), _num(lg.get("prix_unitaire"))
        fourn, mo, mo_active = _ventiler_pu(pu, _num(lg.get("prix_fourniture")), _num(lg.get("mo_unit")),
                                            True if _vide(lg.get("mo_active")) else bool(lg.get("mo_active")))
        propres.append({"groupe": _texte(lg.get("groupe")), "designation": _texte(lg.get("designation")),
                        "unite": _texte(lg.get("unite")), "quantite": q, "prix_fourniture": fourn,
                        "mo_unit": mo, "mo_active": bool(mo_active), "prix_unitaire": pu,
                        "montant_ht": q * pu, "option": bool(lg.get("option"))})
    return propres


def postes_frequents(biblio, devis, favoris, n=NB_POSTES_FREQUENTS) -> list:
    """Index de la bibliothèque à proposer en accès rapide : les favoris choisis,
    complétés par les ouvrages les plus utilisés dans les devis enregistrés."""
    compte = {}
    for brut in devis.get("lignes_json", []):
        try:
            for lg in json.loads(brut) if not _vide(brut) else []:
                d = _texte(lg.get("designation"))
                compte[d] = compte.get(d, 0) + 1
        except (ValueError, AttributeError):
            continue
    par_designation = {}
    for i in biblio.index:
        par_designation.setdefault(_texte(biblio.loc[i, "designation"]), i)
    # Favoris cochés dans la biblio (colonne favori), puis favoris choisis dans
    # le devis, puis les ouvrages les plus utilisés.
    coches = [_texte(biblio.loc[i, "designation"]) for i in biblio.index
              if "favori" in biblio.columns and bool(biblio.loc[i, "favori"])]
    ordre = coches + list(favoris) + sorted(compte, key=compte.get, reverse=True)
    index = []
    for d in ordre:
        i = par_designation.get(d)
        if i is not None and i not in index:
            index.append(i)
    return index[:n]


TAUX_HORAIRE_DEFAUT = 45.0
_CLES_NON_CONSERVEES = ("nd_fav_", "nd_x_", "nd_pdf", "nd_excel", "nd_csv", "nd_png",
                        "nd_word", "nd_recherche",
                        "nd_favoris_sel", "nd_grille_", "nd_fmt_", "nd_colle")


def _conserver_saisie():
    """Streamlit oublie les champs d'un écran dès qu'on en affiche un autre :
    on reconduit la saisie du devis en cours pour pouvoir naviguer sans rien perdre."""
    for cle in list(st.session_state):
        c = str(cle)
        # Les boutons (galerie de modeles : cles `*_pick_*`) n'acceptent pas qu'on
        # reecrive leur valeur via session_state -> StreamlitValueAssignmentNotAllowedError.
        if "_pick_" in c or "_rich" in c or "_quill" in c:
            continue
        if c.startswith(("nd_", "f_")) and not c.startswith(_CLES_NON_CONSERVEES):
            try:
                st.session_state[cle] = st.session_state[cle]
            except Exception:
                # Boutons / composants qui refusent la réécriture : rien à reconduire.
                pass


def _reinitialiser_devis(message=None):
    """Repart d'un devis vierge : efface la saisie en cours et prend le numéro suivant."""
    for cle in [c for c in st.session_state if str(c).startswith(("nd_", "f_"))]:
        del st.session_state[cle]
    # Les champs de l'en-tête restent affichés à chaque run : leur widget garde
    # l'ancienne valeur si on se contente de supprimer la clé. On les vide donc
    # explicitement (un callback peut écrire une clé de widget avant son rendu).
    for cle in ("f_client_nom", "f_client_adresse", "f_date_debut", "f_duree",
                "f_objet", "nd_remarques"):
        st.session_state[cle] = ""
    st.session_state["nd_client_sel"] = NOUVEAU_CLIENT
    st.session_state.devis_lignes = []
    st.session_state.numero_courant = prochain_numero()
    _bump_grille()
    if message:
        st.session_state["flash"] = message


def _cb_client(clients):
    nom = st.session_state.get("nd_client_sel")
    if nom and nom != NOUVEAU_CLIENT:
        fiche = clients[clients["nom"] == nom].iloc[0]
        st.session_state["f_client_nom"] = nom
        st.session_state["f_client_adresse"] = _texte(fiche.get("adresse"))
    else:
        st.session_state["f_client_nom"] = ""
        st.session_state["f_client_adresse"] = ""


def _cb_dupliquer(devis):
    numero = st.session_state.get("nd_dup_sel")
    sel = devis[devis["numero"] == numero]
    if sel.empty:
        return
    rec = sel.iloc[0]
    try:
        anciennes = json.loads(rec["lignes_json"]) if not _vide(rec.get("lignes_json")) else []
    except ValueError:
        anciennes = []
    _reinitialiser_devis(f"Devis {numero} repris comme base : vérifie le client et les quantités.")
    st.session_state.devis_lignes = [
        _nouvelle_ligne(_texte(lg.get("designation")), _texte(lg.get("unite")), _num(lg.get("quantite")),
                        _num(lg.get("prix_fourniture")), _num(lg.get("mo_unit")), _texte(lg.get("groupe")),
                        pu=_num(lg.get("prix_unitaire")) if not _vide(lg.get("prix_unitaire")) else None,
                        mo_active=True if _vide(lg.get("mo_active")) else bool(lg.get("mo_active")))
        for lg in anciennes]
    st.session_state["f_client_nom"] = _texte(rec.get("client_nom"))
    st.session_state["f_client_adresse"] = _texte(rec.get("client_adresse"))
    st.session_state["f_date_debut"] = _texte(rec.get("date_debut"))
    st.session_state["f_duree"] = _texte(rec.get("duree"))
    st.session_state["nd_marge"] = _num(rec.get("marge_pct"))
    if _num(rec.get("tva_pct"), -1) in TVA_AUTORISEES:
        st.session_state["nd_tva"] = _num(rec.get("tva_pct"))
    forf = _num(rec.get("montant_forfait"))
    st.session_state["nd_forfait"] = forf > 0
    st.session_state["nd_forfait_montant"] = forf
    _bump_grille()


def _cb_recherche(biblio, ensembles, taux_horaire):
    """Choisir dans la barre de recherche = ajouter tout de suite (quantité 1)."""
    choix = st.session_state.get("nd_recherche")
    if not choix:
        return
    genre, cle = choix
    if genre == "e":
        nb = 0
        for _, comp in ensembles[ensembles["nom"] == cle].iterrows():
            trouve = biblio[biblio["designation"] == comp["designation"]]
            if not trouve.empty:
                _ajouter_ouvrage(trouve.iloc[0].to_dict(), taux_horaire, _num(comp.get("quantite"), 1.0), cle)
                nb += 1
        st.session_state["flash"] = f"Ensemble « {cle} » ajouté ({nb} ligne(s))."
    else:
        o = biblio.loc[cle].to_dict()
        _ajouter_ouvrage(o, taux_horaire)
        st.session_state["flash"] = f"« {_texte(o.get('designation'))} » ajouté : indique la quantité."
    st.session_state["nd_recherche"] = None
    _bump_grille()


def _cb_favori(o, taux_horaire):
    _ajouter_ouvrage(o, taux_horaire)
    st.session_state["flash"] = f"« {_texte(o.get('designation'))} » ajouté : indique la quantité."
    _bump_grille()


def _cb_ligne_libre():
    st.session_state.devis_lignes.append(_nouvelle_ligne())
    _bump_grille()


def _cb_supprimer(identifiant):
    st.session_state.devis_lignes = [lg for lg in st.session_state.devis_lignes
                                     if lg.get("_id") != identifiant]


def _cb_sans_mo():
    """Bascule « fourniture seule » : recalcule le prix unitaire des lignes
    venues de la bibliothèque (fourniture, avec ou sans main-d'œuvre)."""
    sans_mo = st.session_state.get("nd_sans_mo", False)
    for lg in st.session_state.devis_lignes:
        if _num(lg.get("mo_unit")):
            lg["prix_unitaire"] = _num(lg.get("prix_fourniture")) + (0 if sans_mo else _num(lg.get("mo_unit")))
    _bump_grille()


def _bump_grille():
    """Force la grille à repartir des lignes courantes (après un ajout / une bascule)."""
    st.session_state["nd_gid"] = pysecrets.token_hex(4)


def grille_lignes_devis(lignes) -> list:
    """Éditeur « tableur » façon Excel : une case par cellule, ajout/suppression
    de lignes, total par ligne auto. Retourne les lignes reconstruites.
    Les lignes venues de la bibliothèque gardent leur découpage fourniture / MO
    (pour la bascule « fourniture seule »), tant que leur PU n'est pas modifié."""
    st.session_state.setdefault("nd_gid", "0")
    gid = st.session_state["nd_gid"]
    colonnes = {"_id": "object", "Option": "bool", "Section": "string", "Désignation": "string",
                "Unité": "string", "Quantité": "float", "PU HT (€)": "float", "Total HT (€)": "float"}
    # La grille « source » n'est construite qu'UNE fois par génération (nd_gid) et
    # mémorisée. Si on la reconstruisait à chaque frappe, st.data_editor recalerait
    # ses modifications sur une base qui a changé : la cellule tout juste saisie
    # « s'effaçait » et il fallait la retaper. Elle reste donc stable tant qu'aucune
    # action volontaire (ajout / suppression / bascule) ne régénère la grille.
    if st.session_state.get("nd_grille_src_gid") != gid:
        if lignes:
            df = pd.DataFrame([{"_id": lg.get("_id"), "Option": bool(lg.get("option")),
                                "Section": _texte(lg.get("groupe")),
                                "Désignation": _texte(lg.get("designation")),
                                "Unité": _texte(lg.get("unite")) or "u",
                                "Quantité": _num(lg.get("quantite")),
                                "PU HT (€)": _num(lg.get("prix_unitaire")),
                                "Total HT (€)": _num(lg.get("quantite")) * _num(lg.get("prix_unitaire"))}
                               for lg in lignes])
        else:
            df = pd.DataFrame({c: pd.Series(dtype=t) for c, t in colonnes.items()})
        # Colonnes texte en type « string » pandas : une cellule ajoutée et laissée
        # vide s'affiche vide (et non « None ») tant que la grille reste figée.
        df = df.astype({"Option": "bool", "Section": "string", "Désignation": "string", "Unité": "string"})
        st.session_state["nd_grille_src"] = df
        st.session_state["nd_grille_src_gid"] = gid
    df = st.session_state["nd_grille_src"]
    edited = st.data_editor(
        df, num_rows="dynamic", width="stretch",
        key=f"nd_grille_{gid}",
        column_order=["Option", "Section", "Désignation", "Unité", "Quantité", "PU HT (€)", "Total HT (€)"],
        column_config={
            "Option": st.column_config.CheckboxColumn("Option", width="small",
                help="Ligne en supplément, non comprise dans le total (le client la coche s'il la retient)."),
            "Section": st.column_config.TextColumn("Section", help="Regroupe des lignes (facultatif)"),
            "Désignation": st.column_config.TextColumn("Désignation", width="large"),
            "Unité": st.column_config.TextColumn("Unité", width="small"),
            "Quantité": st.column_config.NumberColumn("Qté", min_value=0.0, format="%.2f"),
            "PU HT (€)": st.column_config.NumberColumn("PU HT", min_value=0.0, format="%.2f"),
            "Total HT (€)": st.column_config.NumberColumn("Total HT", format="%.2f", disabled=True)})
    par_id = {lg.get("_id"): lg for lg in lignes}
    nouvelles = []
    for r in edited.to_dict("records"):
        desig, unite = _texte(r.get("Désignation")), _texte(r.get("Unité"))
        q, pu = _num(r.get("Quantité")), _num(r.get("PU HT (€)"))
        if not desig and not unite and _vide(r.get("Quantité")) and _vide(r.get("PU HT (€)")):
            continue   # ligne entièrement vide : ignorée
        orig = par_id.get(r.get("_id"))
        if orig is not None:
            fourn, mo, mo_active = _ventiler_pu(
                pu, _num(orig.get("prix_fourniture")), _num(orig.get("mo_unit")),
                True if _vide(orig.get("mo_active")) else bool(orig.get("mo_active")))
            ident = orig.get("_id")
        else:
            fourn, mo, mo_active, ident = pu, 0.0, False, _nouvel_id()
        nouvelles.append({"_id": ident, "groupe": _texte(r.get("Section")), "designation": desig,
                          "unite": unite or "u", "quantite": q, "prix_fourniture": fourn,
                          "mo_unit": mo, "mo_active": bool(mo_active), "prix_unitaire": pu,
                          "montant_ht": q * pu,
                          "option": False if _vide(r.get("Option")) else bool(r.get("Option"))})
    # Deux lignes du tableau peuvent pointer le même _id d'origine (copier-coller) :
    # on garantit l'unicité avant de rendre les lignes.
    return _assurer_ids_uniques(nouvelles)


def _carte_format(texte):
    """Texte balisé -> (texte brut sans marqueurs, liste (gras, italique, souligné) par caractère)."""
    plain, carte = [], []
    for seg, g, it, u in _runs_mise_en_forme(texte):
        for ch in seg:
            plain.append(ch)
            carte.append((g, it, u))
    return "".join(plain), carte


def _mots_vers_balise(plain, mots, gras_idx, ital_idx, soul_idx):
    """Reconstruit le texte balisé : chaque mot choisi est entouré de ** / __ / -- ,
    les espaces d'origine sont conservés."""
    res, pos = [], 0
    for i, m in enumerate(mots):
        res.append(plain[pos:m.start()])
        g, it, u = i in gras_idx, i in ital_idx, i in soul_idx
        ouv = ("**" if g else "") + ("__" if it else "") + ("--" if u else "")
        fer = ("--" if u else "") + ("__" if it else "") + ("**" if g else "")
        res.append(ouv + m.group() + fer)
        pos = m.end()
    res.append(plain[pos:])
    return "".join(res)


def _editeur_clic_ligne(cid, courant, prefixe):
    """Éditeur fiable (sans composant externe) : on tape / modifie le texte dans une vraie
    zone de saisie, puis on coche les mots à mettre en gras / italique / souligné. Rendu
    identique sur le PDF et l'Excel. Retourne (cid, nouveau_texte) si changement, sinon None."""
    plain, carte = _carte_format(courant)
    emp = hashlib.md5(f"{cid}|{courant}".encode("utf-8")).hexdigest()[:8]
    st.caption("Écris ou modifie le texte dans la fenêtre, puis coche les mots à mettre en "
               "**gras**, italique et/ou à souligner. La ligne se met à jour toute seule, "
               "et le rendu part sur le PDF et l'export Excel.")
    cle_txt = f"{prefixe}_fmt_txt_{emp}"
    if cle_txt not in st.session_state:
        st.session_state[cle_txt] = plain
    txt = st.text_area("Texte de la ligne", key=cle_txt, height=90)
    st.caption("Symboles — clique l'icône de copie, puis colle dans le texte :")
    st.code("Ø   ²   ³   °   ±   ×   ½   ¾   ¼   µ   ·", language=None)
    mots = list(re.finditer(r"\S+", txt or ""))
    if not mots:
        st.caption("Écris au moins un mot pour pouvoir le mettre en forme.")
        return (cid, txt) if (txt or "") != plain else None
    opts = list(range(len(mots)))

    def _lib_mot(i):
        return mots[i].group()

    # Valeurs par défaut (gras / italique / souligné) reprises du texte d'origine, tant qu'inchangé.
    gras_def, ital_def, soul_def = [], [], []
    if (txt or "") == plain:
        for i, m in enumerate(mots):
            d = m.start()
            if d < len(carte):
                if carte[d][0]:
                    gras_def.append(i)
                if carte[d][1]:
                    ital_def.append(i)
                if carte[d][2]:
                    soul_def.append(i)
    choix = st.pills if hasattr(st, "pills") else None
    if choix is not None:
        gras = choix("Mots en gras", opts, selection_mode="multi", default=gras_def,
                     format_func=_lib_mot, key=f"{prefixe}_fmt_g_{emp}")
        ital = choix("Mots en italique", opts, selection_mode="multi", default=ital_def,
                     format_func=_lib_mot, key=f"{prefixe}_fmt_i_{emp}")
        soul = choix("Mots soulignés", opts, selection_mode="multi", default=soul_def,
                     format_func=_lib_mot, key=f"{prefixe}_fmt_u_{emp}")
    else:
        gras = st.multiselect("Mots en gras", opts, default=gras_def,
                              format_func=_lib_mot, key=f"{prefixe}_fmt_g_{emp}")
        ital = st.multiselect("Mots en italique", opts, default=ital_def,
                              format_func=_lib_mot, key=f"{prefixe}_fmt_i_{emp}")
        soul = st.multiselect("Mots soulignés", opts, default=soul_def,
                              format_func=_lib_mot, key=f"{prefixe}_fmt_u_{emp}")
    nouveau = _mots_vers_balise(txt, mots, set(gras or []), set(ital or []), set(soul or []))
    st.markdown("Aperçu : " + (_markers_to_html(nouveau) or "—"), unsafe_allow_html=True)
    return (cid, nouveau) if nouveau != courant else None


def _editeur_quill_ligne(cid, courant, prefixe):
    """Barre d'outils façon Word (gras / italique / souligné) via Quill. Le contenu tapé est
    conservé en session (correctif du défaut qui réinitialisait l'éditeur à chaque frappe),
    et converti en marqueurs **/__/-- au clic sur « Appliquer » pour un rendu identique sur le
    PDF et l'Excel. Retourne (cid, texte) au clic, sinon None."""
    emp = hashlib.md5(f"{cid}|{courant}".encode("utf-8")).hexdigest()[:8]
    kh = f"{prefixe}_qhtml_{emp}"
    if kh not in st.session_state:
        st.session_state[kh] = _markers_to_html(courant)
    st.caption("Sélectionne du texte et clique Gras / Italique / Souligné (barre ci-dessous), "
               "puis « Appliquer à la ligne ».")
    out = st_quill(value=st.session_state[kh], html=True,
                   toolbar=[["bold", "italic", "underline"]],
                   key=f"{prefixe}_quill_{emp}")
    if out is not None:
        st.session_state[kh] = out          # garde la frappe entre deux reruns
    # --- Symboles : 1 clic (courants) + sélection multiple (le reste) ---
    import html as _hesc

    def _ajouter_symbole(sym):
        cur = st.session_state.get(kh, "") or ""
        frag = _hesc.escape(sym)
        st.session_state[kh] = (cur[:-4] + frag + "</p>") if cur.endswith("</p>") else (cur + frag)

    st.caption("Symboles — 1 clic pour l'ajouter (à la fin du texte) :")
    courants = ["Ø", "m²", "m³", "°", "°C", "€", "±", "×", "‰", "→"]
    cols = st.columns(len(courants))
    for _k, _sym in enumerate(courants):
        if cols[_k].button(_sym, key=f"{prefixe}_symc_{emp}_{_k}", width="stretch"):
            _ajouter_symbole(_sym)
            st.rerun()
    with st.expander("➕ Plus de symboles"):
        tous = ["½", "¾", "¼", "⅓", "⅔", "⅛", "¹", "²", "³", "µ", "Ω", "π", "Δ", "∅", "≈", "≤",
                "≥", "≠", "√", "∞", "•", "·", "…", "–", "—", "«", "»", "“", "”", "‘", "’", "$",
                "£", "¥", "©", "®", "™", "✓", "✗", "★", "☆", "↑", "↓", "←", "→", "⇒", "№",
                "°", "±", "×", "÷", "‰", "∑"]
        sel = st.multiselect("Choisis un ou plusieurs symboles", tous, key=f"{prefixe}_symsel_{emp}")
        if st.button("➕ Insérer la sélection", key=f"{prefixe}_symins_{emp}") and sel:
            for _s in sel:
                _ajouter_symbole(_s)
            st.rerun()
    nouveau = _html_to_markers(st.session_state[kh])
    st.markdown("Aperçu : " + (_markers_to_html(nouveau) or "—"), unsafe_allow_html=True)
    if st.button("✅ Appliquer à la ligne", key=f"{prefixe}_quill_apply_{emp}",
                 width="stretch"):
        st.session_state.pop(kh, None)       # repart propre au prochain passage
        return (cid, nouveau) if nouveau != courant else None
    return None


def _editeur_wysiwyg_ligne(cid, courant, prefixe):
    """Éditeur « maison » façon Word : barre gras / italique / souligné + symboles insérés
    à l'endroit du curseur (composant Streamlit). Converti en marqueurs **/__/-- au clic
    sur « Appliquer ». Retourne (cid, texte) ou None."""
    emp = hashlib.md5(f"{cid}|{courant}".encode("utf-8")).hexdigest()[:8]
    st.caption("Sélectionne du texte puis Gras / Italique / Souligné. Place ton curseur et "
               "clique un symbole : il s'insère là. Puis « Appliquer à la ligne ».")
    base = _markers_to_html(courant)
    html = _rich_component(value=base, key=f"{prefixe}_rich_{emp}", default=base)
    nouveau = _html_to_markers(html) if html else courant
    st.markdown("Aperçu : " + (_markers_to_html(nouveau) or "—"), unsafe_allow_html=True)
    if st.button("✅ Appliquer à la ligne", key=f"{prefixe}_rich_apply_{emp}",
                 width="stretch"):
        return (cid, nouveau) if nouveau != courant else None
    return None


def _editeur_bloc(legende, courant_html, cle):
    """Champ de texte libre avec l'éditeur riche complet (gras/italique/souligné, couleur,
    taille, listes, alignement, symboles). Retourne le HTML saisi. Repli sur une zone de
    texte simple si le composant n'est pas disponible."""
    st.caption(legende)
    if _rich_component is not None:
        val = _rich_component(value=courant_html or "", full=True, key=cle,
                              default=courant_html or "")
        return val if val is not None else (courant_html or "")
    return st.text_area(legende, value=_sans_html(courant_html), key=cle + "_ta", height=80)


def _candidats_format(designations):
    """(position, identifiant, texte) pour chaque ligne non vide. La position est
    l'indice RÉEL dans `designations` : elle reste distincte même si deux lignes
    partagent le même identifiant (vide ou identique)."""
    return [(pos, cle, t) for pos, (cle, t) in enumerate(designations) if _texte(t)]


def editeur_mise_en_forme_ligne(designations, prefixe):
    """Mise en forme d'UNE désignation. Barre d'outils façon Word (Quill) si le module est
    disponible, sinon repli sur l'éditeur par sélection de mots (toujours fonctionnel). Rendu
    identique sur le PDF et l'Excel. `designations` : liste de (identifiant, texte_balisé),
    DANS L'ORDRE des lignes de l'appelant.

    Renvoie (position, identifiant, nouveau_texte) au changement, sinon None.
    La POSITION (indice dans `designations`) est l'info qui fait foi : l'appelant applique
    la mise en forme sur CETTE ligne précise. On ne se repose plus sur l'unicité de
    l'`_id` (deux lignes pouvant partager un id vide/identique faisaient appliquer la
    mise en forme sur la mauvaise ligne)."""
    with st.expander("✍️ Mettre en forme une désignation (gras / italique / souligné)"):
        candidates = _candidats_format(designations)
        if not candidates:
            st.caption("Ajoute d'abord une ligne avec une désignation.")
            return None
        libelles = {pos: (_carte_format(t)[0][:60] or "(vide)") for pos, _, t in candidates}
        opts = [pos for pos, _, _ in candidates]
        k_sel = f"{prefixe}_fmt_sel"
        # Préselection sûre : si la valeur mémorisée ne fait plus partie des options
        # (ligne supprimée / réordonnée), on retombe sur la première — sans planter.
        if st.session_state.get(k_sel) not in opts:
            st.session_state[k_sel] = opts[0]
        pos = st.selectbox("Quelle ligne mettre en forme ?", opts,
                           format_func=lambda p: libelles.get(p, str(p)), key=k_sel)
        cle, courant = next(((c, _texte(t)) for p, c, t in candidates if p == pos),
                            (None, ""))
        # Identité unique par POSITION pour l'éditeur (évite toute collision d'état si
        # deux lignes ont le même id/texte).
        ident_editeur = f"{pos}:{cle}"
        if _rich_component is not None:
            res = _editeur_wysiwyg_ligne(ident_editeur, courant, prefixe)
        elif _QUILL_OK:
            res = _editeur_quill_ligne(ident_editeur, courant, prefixe)
        else:
            res = _editeur_clic_ligne(ident_editeur, courant, prefixe)
        if res is None:
            return None
        _, desig = res
        return (pos, cle, desig)


def onglet_nouveau_devis(ent, mef_entreprise, taux_horaire):
    lignes = st.session_state.devis_lignes
    _assurer_ids_uniques(lignes)
    biblio, clients, devis = charger_bibliotheque(), charger_clients(), charger_devis()
    ensembles = charger_ensembles()
    numero = st.session_state.numero_courant
    deja_enregistre = st.session_state.get("nd_enregistre", False)
    st.session_state.setdefault("nd_tva", mef_entreprise["tva_defaut"])
    st.session_state.setdefault("nd_marge", 0.0)
    st.session_state.setdefault("nd_date", date.today())

    # ---- En-tête : numéro + points de départ ----
    h1, h2, h3 = st.columns([3, 2, 2], vertical_alignment="center")
    h1.subheader(f"Devis n° {numero}")
    with h2.popover("📋 Partir d'un ancien devis", width="stretch", disabled=devis.empty):
        if not devis.empty:
            libelles = {r["numero"]: f"{r['numero']} — {_texte(r['client_nom'])} — {r['date_devis']}"
                        for _, r in devis.iterrows()}
            st.selectbox("Devis à reprendre", devis["numero"].tolist()[::-1],
                         format_func=lambda n: libelles.get(n, n), key="nd_dup_sel")
            if lignes:
                st.caption("⚠️ Remplace le devis en cours de saisie.")
            st.button("Utiliser ce devis comme base", type="primary", width="stretch",
                      on_click=_cb_dupliquer, args=(devis,))
    with h3.popover("🆕 Nouveau devis vierge", width="stretch"):
        st.write("La saisie en cours sera effacée." if lignes and not deja_enregistre
                 else "Repartir d'un devis vide.")
        st.button("Oui, repartir de zéro", type="primary", width="stretch",
                  on_click=_reinitialiser_devis, args=("Nouveau devis vierge prêt.",))
    if deja_enregistre:
        st.success(f"Devis {numero} enregistré. Si tu le modifies, clique de nouveau sur "
                   "« Enregistrer » pour le mettre à jour. Sinon : « 🆕 Nouveau devis vierge ».")

    # ---- Assistant IA (fenêtre dans le devis) — admin, ou clients si activé ----
    # NB : la clé du chat NE DOIT PAS commencer par nd_/f_ — sinon _conserver_saisie
    # tenterait de réécrire la valeur d'un st.chat_input (interdit) -> crash.
    if _assistant_visible():
        with st.expander("🤖 Assistant IA (bêta) — demande-lui de remplir le devis"):
            _panneau_assistant(input_key="assistant_input_devis")

    # ---- ① Client ----
    st.markdown("#### ① Client")
    noms = sorted({_texte(n) for n in clients["nom"]} - {""})
    if noms:
        st.selectbox("Client déjà enregistré", [NOUVEAU_CLIENT] + noms, key="nd_client_sel",
                     on_change=_cb_client, args=(clients,),
                     help="Tape quelques lettres pour le retrouver : nom et adresse se remplissent.")
    c1, c2 = st.columns(2)
    client_nom = c1.text_input("Nom du client", key="f_client_nom")
    client_adresse = c2.text_area("Adresse", key="f_client_adresse", height=80)
    client_inconnu = bool(client_nom.strip()) and client_nom.strip() not in noms
    st.session_state.setdefault("nd_memoriser", True)
    memoriser = (st.checkbox("Mémoriser ce client pour les prochains devis", key="nd_memoriser")
                 if client_inconnu else False)
    with st.expander("Plus d'infos : date, objet, chantier"):
        d1, d2, d3 = st.columns(3)
        date_devis = d1.date_input("Date du devis", format="DD/MM/YYYY", key="nd_date")
        date_debut = d2.text_input("Début des travaux", key="f_date_debut")
        duree = d3.text_input("Durée estimée", key="f_duree")
        objet = st.text_input("Objet du devis", key="f_objet",
                              placeholder="Ex. Remplacement chaudière par pompe à chaleur")

    # ---- ② Ajouter des postes ----
    st.markdown("#### ② Ajouter des postes")
    if biblio.empty:
        st.info("Ta bibliothèque de prix est vide : remplis-la dans « Mes prix » (menu de gauche), "
                "ou ajoute des lignes libres ci-dessous.")
    else:
        choix = [("o", i) for i in biblio.index if _texte(biblio.loc[i, "designation"])]
        choix += [("e", nom) for nom in sorted({_texte(n) for n in ensembles["nom"]} - {""})]

        def libelle(c):
            if c[0] == "e":
                return f"🧩 {c[1]} (ensemble)"
            o = biblio.loc[c[1]]
            code = f"  [{_texte(o.get('code'))}]" if _texte(o.get("code")) else ""
            return f"{_texte(o['designation'])} — {_eur(sum(_prix_ouvrage(o, taux_horaire)))} / {_texte(o.get('unite')) or 'u'}{code}"

        st.selectbox("🔍 Chercher dans ma bibliothèque", choix, index=None, format_func=libelle,
                     placeholder="Tape quelques lettres (ex. radiateur, cuivre…) puis choisis : c'est ajouté",
                     key="nd_recherche", on_change=_cb_recherche, args=(biblio, ensembles, taux_horaire))
        favoris = charger_favoris()
        frequents = postes_frequents(biblio, devis, favoris)
        if frequents:
            st.caption("⭐ Postes fréquents — un clic pour ajouter")
            colonnes = st.columns(4)
            for k, i in enumerate(frequents):
                o = biblio.loc[i].to_dict()
                colonnes[k % 4].button(_texte(o.get("designation"))[:45], key=f"nd_fav_{i}",
                                       width="stretch", on_click=_cb_favori,
                                       args=(o, taux_horaire))
    b1, b2 = st.columns(2)
    b1.button("➕ Ligne libre (hors bibliothèque)", width="stretch", on_click=_cb_ligne_libre)
    with b2.popover("⭐ Choisir mes postes fréquents", width="stretch", disabled=biblio.empty):
        if not biblio.empty:
            designations = sorted({_texte(d) for d in biblio["designation"]} - {""})
            choisis = st.multiselect("Ouvrages à garder sous la main", designations,
                                     default=[f for f in favoris if f in designations],
                                     key="nd_favoris_sel")
            st.caption("Sans choix de ta part, l'outil propose les ouvrages que tu utilises le plus.")
            if st.button("Enregistrer mes postes fréquents", width="stretch"):
                enregistrer_favoris(choisis)
                st.session_state["flash"] = "Postes fréquents enregistrés."
                st.rerun()

    # ---- ③ Lignes du devis (grille façon Excel) ----
    st.markdown("#### ③ Lignes du devis")
    st.caption("Édite directement dans le tableau, comme dans Excel : clique une case et modifie-la, "
               "ajoute une ligne avec le + en bas, supprime en cochant une ligne puis « 🗑 ». "
               "Le total de chaque ligne et les totaux se recalculent tout seuls.")
    st.caption("📋 Comme dans Excel : sélectionne des cases (ou une ligne entière) puis **Ctrl+C** pour "
               "copier et **Ctrl+V** pour coller — pratique pour dupliquer une ligne.")
    st.caption("✏️ Mise en forme d'une désignation sur le PDF : entoure le texte de **…** pour le "
               "**gras**, de --…-- pour le souligné. Ex. : `Pose **comprise** --option--`.")
    st.caption("☑️ Coche « Option » sur une ligne pour la proposer en supplément : son prix s'affiche "
               "mais ne compte pas dans le total ; le client coche la case ☐ sur le PDF s'il la retient.")
    if not lignes:
        st.info("Aucune ligne : cherche un ouvrage, clique un poste fréquent, ou ajoute directement "
                "une ligne dans le tableau ci-dessous.")
    lignes = grille_lignes_devis(lignes)
    st.session_state.devis_lignes = lignes
    erreurs = [f"Ligne {n} : indique une désignation, ou supprime la ligne."
               for n, lg in enumerate(lignes, start=1) if not _texte(lg.get("designation"))]
    for e in erreurs:
        st.warning(e)

    maj = editeur_mise_en_forme_ligne([(lg.get("_id"), lg.get("designation")) for lg in lignes], "nd")
    if maj:
        pos, _cid, desig = maj
        if 0 <= pos < len(lignes):           # application par POSITION (ligne exacte)
            lignes[pos]["designation"] = desig
        st.session_state.devis_lignes = lignes
        _bump_grille()
        st.rerun()

    # ---- Remarques (apparaissent sous le tableau sur le PDF) ----
    st.markdown("##### 📝 Remarques sur le devis")
    st.caption("Texte libre imprimé **sous le tableau**, en bas du devis (couleur, taille, listes, alignement).")
    remarques = _editeur_bloc("Remarques — apparaissent sous le tableau sur le PDF",
                              st.session_state.get("nd_remarques_init", ""), "nd_remarques_rich")

    with st.expander("⚙️ Options : TVA, marge, remise, main-d'œuvre, présentation"):
        o1, o2, o3, o4 = st.columns(4)
        tva_pct = o1.selectbox("TVA", TVA_AUTORISEES, format_func=lambda v: f"{v:g} %", key="nd_tva")
        marge_pct = o2.number_input("Marge (%)", min_value=0.0, step=1.0, key="nd_marge")
        remise_type = o3.radio("Remise en", ["%", "€"], horizontal=True, key="nd_remise_type")
        remise_valeur = o4.number_input(f"Remise ({remise_type})", min_value=0.0, step=1.0,
                                        key="nd_remise_valeur")
        st.checkbox("Fourniture seule (sans main-d'œuvre)", key="nd_sans_mo", on_change=_cb_sans_mo,
                    help="Recalcule le prix des lignes venues de la bibliothèque, avec ou sans pose.")
        st.checkbox("Montant forfaitaire global (un seul prix, sans prix par ligne)", key="nd_forfait",
                    help="Les lignes décrivent les prestations sans prix unitaire ; tu saisis un "
                         "montant total HT qui devient le total du devis (P.U. et totaux par ligne "
                         "n'apparaissent pas sur le PDF).")
        if st.session_state.get("nd_forfait"):
            st.number_input("Montant total HT du devis (€)", min_value=0.0, step=10.0,
                            key="nd_forfait_montant")
        st.markdown("**Présentation du devis**")
        mef_devis, surcharge_devis, options_devis = choix_mise_en_forme_devis(
            mef_entreprise, None, "nd_mef")

    forfait_actif = bool(st.session_state.get("nd_forfait"))
    forfait_montant = _num(st.session_state.get("nd_forfait_montant")) if forfait_actif else 0.0
    propres = lignes_propres(lignes)
    totaux = calculer_totaux(propres, marge_pct, tva_pct, remise_type, remise_valeur,
                             forfait=forfait_montant if forfait_actif else None)
    if remise_type == "%" and remise_valeur > 100:
        erreurs.append("Remise : 100 % maximum.")
    if remise_type == "€" and remise_valeur > totaux["total_ht_brut"] + 1e-9:
        erreurs.append("La remise dépasse le total HT.")
    m1, m2, m3 = st.columns(3)
    m1.metric("Total HT", _eur(totaux["total_ht"]))
    m2.metric(f"TVA {tva_pct:g} %", _eur(totaux["montant_tva"]))
    m3.metric("Total TTC", _eur(totaux["total_ttc"]))
    if totaux.get("options_ht"):
        st.caption(f"Options (en supplément, hors total) : + {_eur(totaux['options_ht'])} HT · "
                   f"Total HT avec toutes les options : {_eur(totaux['total_ht_avec_options'])} · "
                   f"Total TTC avec options : {_eur(totaux['total_ttc_avec_options'])}")
    if forfait_actif:
        st.caption(f"Montant forfaitaire : total HT saisi directement ({_eur(totaux['total_ht'])}).")
    else:
        details = [f"marge {marge_pct:g} % : + {_eur(totaux['total_ht_brut'] - totaux['sous_total_ht'])}"
                   if marge_pct else "",
                   f"remise : - {_eur(totaux['remise_montant'])}" if totaux["remise_montant"] else ""]
        if any(details):
            st.caption("Total HT calculé avec " + " et ".join(d for d in details if d) + ".")

    # ---- ④ Terminer ----
    st.markdown("#### ④ Terminer")
    vj = str(ent.get("validite_jours") or "").strip()
    infos = {"numero": numero, "client": client_nom, "client_adresse": client_adresse, "client_tel": "",
             "date": date_devis.strftime("%d/%m/%Y"),
             "validite": (date_devis + timedelta(days=int(vj))).strftime("%d/%m/%Y") if vj.isdigit() else None,
             "validite_jours": ent.get("validite_jours"), "objet": objet, "date_debut": date_debut,
             "duree": duree, "mentions": remarques.strip(), "options": options_devis,
             "forfait": "oui" if forfait_actif else ""}
    pret = bool(lignes) and not erreurs

    a1, a2, a3 = st.columns(3)
    if a1.button("💾 Enregistrer le devis", type="primary", width="stretch"):
        bloquants = (["Indique le nom du client (étape ①)."] if not client_nom.strip() else []) \
            + (["Ajoute au moins une ligne (étape ②)."] if not lignes else []) + erreurs
        if bloquants:
            for b in bloquants:
                st.error(b)
        else:
            champs = {"date_devis": str(date_devis), "client_nom": client_nom.strip(),
                      "client_adresse": client_adresse, "date_debut": date_debut, "duree": duree,
                      "marge_pct": float(marge_pct), "tva_pct": float(tva_pct),
                      "montant_forfait": float(forfait_montant) if forfait_actif else None,
                      "lignes_json": json.dumps(propres, ensure_ascii=False)}
            if deja_enregistre:
                ok = mettre_a_jour_devis(numero, champs)
            else:
                ok = sauvegarder_devis({"numero": numero, **champs, "statut": "En attente"})
                if not ok:  # numéro pris entre-temps (autre poste) : on prend le suivant
                    numero = prochain_numero()
                    st.session_state.numero_courant = numero
                    ok = sauvegarder_devis({"numero": numero, **champs, "statut": "En attente"})
            if not ok:
                st.error("Enregistrement impossible, réessaie.")
            else:
                if deja_enregistre or remise_valeur or remarques.strip():
                    enregistrer_complement(numero, remise_type, remise_valeur, remarques.strip())
                if deja_enregistre or surcharge_devis or options_devis.strip():
                    enregistrer_mise_en_forme(numero, surcharge_devis, options_devis)
                if memoriser:
                    enregistrer_clients(pd.concat(
                        [clients, pd.DataFrame([{"nom": client_nom.strip(), "adresse": client_adresse}])],
                        ignore_index=True))
                st.session_state["nd_enregistre"] = True
                notifier_admin("Devis mis à jour" if deja_enregistre else "Devis enregistré")
                st.session_state["flash"] = (f"Devis {numero} mis à jour." if deja_enregistre
                                             else f"Devis {numero} enregistré.")
                st.rerun()
    voir = a2.toggle("👁️ Voir l'aperçu", key="nd_apercu", disabled=not pret)
    pdf_bytes = b""
    if pret:
        try:
            pdf_bytes = generer_pdf_devis(ent, infos, propres, totaux, mise_en_forme=mef_devis)
        except Exception as exc:
            st.error(f"PDF impossible à générer : {exc}")
    a3.download_button("📄 Télécharger le PDF", pdf_bytes, f"{numero}.pdf", "application/pdf",
                       disabled=not pdf_bytes, width="stretch", key="nd_pdf")
    if not pret and lignes:
        st.caption("Corrige les lignes signalées pour débloquer l'aperçu et le PDF.")
    if voir and pret:
        afficher_apercu(ent, mef_devis, infos, propres, totaux)
    if pret:
        with st.expander("Autres exports"):
            _boutons_export(ent, infos, propres, totaux, mef_devis, numero, "nd")


# ----------------------------------------------------------------------------
# ASSISTANT IA (copilote devis) — chat + outils branchés sur les fonctions métier
# ----------------------------------------------------------------------------
MODELE_ASSISTANT = "claude-haiku-5-5"
# Lire un plan/document demande un modèle plus costaud (vision + raisonnement).
MODELE_ASSISTANT_DOC = "claude-sonnet-5-5"

SYSTEME_ASSISTANT = (
    "Tu es l'assistant d'un logiciel de devis CVC / plomberie. Aide à construire le devis "
    "EN COURS via les outils fournis. Parle français, sois concis et concret. Ne modifie "
    "jamais un prix existant et ne supprime rien sans que l'utilisateur le demande "
    "explicitement. Quand tu ajoutes une ligne, confirme-la en une phrase. Si un document ou "
    "un plan est fourni, lis-le et propose les lignes de devis correspondantes (désignation, "
    "unité, quantité, et prix si tu le connais via la bibliothèque) ; signale ce qui reste "
    "incertain plutôt que d'inventer des quantités ou des prix. Pour supprimer ou modifier "
    "une ligne existante, appelle d'abord recapituler_devis pour obtenir son id, puis "
    "supprimer_ligne / modifier_ligne : ces actions sont de simples PROPOSITIONS que "
    "l'utilisateur doit valider par un bouton — dis-lui clairement qu'il doit valider. "
    "Pour établir un devis COMPLET — que ce soit depuis un document/CCTP OU depuis une "
    "simple description de l'utilisateur (ex. « fais un devis pour l'installation d'une PAC "
    "air/eau avec 4 radiateurs ») — déduis TOUTES les lignes nécessaires et appelle "
    "proposer_lignes UNE seule fois avec la liste complète (ne les ajoute pas une par une). "
    "Les prix connus sont repris automatiquement de la bibliothèque ; laisse 0 pour les prix "
    "inconnus et dis à l'utilisateur lesquels compléter. Reste réaliste sur les quantités : "
    "ne les invente pas quand elles ne sont pas déductibles, mets 1 et signale-le."
)

# Prix API (USD par million de tokens, entrée/sortie) ; on compte ~1 $ ≈ 1 € (marge de sécu).
PRIX_MODELE = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.0, 10.0),
}
ASSISTANT_BUDGET_MOIS_EUR = 5.0   # plafond mensuel de l'assistant (modifiable)
# Garde-fous coût PAR message : plafond de tokens en sortie, nombre de tours d'outils,
# et longueur de l'historique conservé (sinon chaque message renvoie — et paie — tout
# le passé, qui gonfle sans limite).
ASSISTANT_MAX_TOKENS = 1500
ASSISTANT_TOURS_MAX = 6
ASSISTANT_HIST_MAX = 16


def _assistant_cap_hist(hist, n=ASSISTANT_HIST_MAX):
    """Borne l'historique de chat aux n derniers tours (texte), en commençant par un
    message « user » pour rester valide côté API."""
    h = [m for m in hist if m.get("role") in ("user", "assistant")][-n:]
    while h and h[0].get("role") != "user":
        h.pop(0)
    return h


def _assistant_cout_appel(modele, usage) -> float:
    """Coût (€) d'un appel API à partir des tokens consommés."""
    pin, pout = PRIX_MODELE.get(modele, (2.0, 10.0))
    nin = getattr(usage, "input_tokens", 0) or 0
    nout = getattr(usage, "output_tokens", 0) or 0
    return (nin / 1_000_000) * pin + (nout / 1_000_000) * pout


def _assistant_mois() -> str:
    return datetime.now().strftime("%Y-%m")


def _assistant_cout_mois() -> float:
    """Coût cumulé de l'assistant pour le mois en cours (compte admin)."""
    row = _reglage_lire(_owner(), f"assistant_cout_{_assistant_mois()}")
    try:
        return float(row[0]) if row and row[0] is not None else 0.0
    except Exception:
        return 0.0


def _assistant_ajouter_cout(cout: float) -> float:
    total = _assistant_cout_mois() + float(cout or 0.0)
    _reglage_ecrire(_owner(), f"assistant_cout_{_assistant_mois()}", valeur=f"{total:.6f}")
    return total


def _assistant_budget() -> float:
    """Budget mensuel de l'assistant pour le compte courant (réglable, défaut = constante).
    Chaque compte (admin ou client) est plafonné séparément via son propre réglage."""
    row = _reglage_lire(_owner(), "assistant_budget")
    try:
        v = float(row[0]) if row and row[0] is not None else None
        return v if v and v > 0 else ASSISTANT_BUDGET_MOIS_EUR
    except Exception:
        return ASSISTANT_BUDGET_MOIS_EUR


def _assistant_clients_actif() -> bool:
    """Vrai si l'admin a activé l'assistant pour les comptes clients (réglage global)."""
    try:
        row = _reglage_lire(_admin_owner(), "assistant_clients_actif")
        return bool(row and row[0] == "1")
    except Exception:
        return False


def _assistant_actif_client(owner: str):
    """Réglage par client « assistant_actif » : True/False si défini pour ce
    compte, None si non défini (on retombe alors sur le réglage global)."""
    try:
        row = _reglage_lire(owner, "assistant_actif")
        if row and row[0] in ("0", "1"):
            return row[0] == "1"
    except Exception:
        pass
    return None


def _assistant_visible() -> bool:
    """Qui voit l'assistant : l'admin toujours ; un client selon son réglage
    propre s'il est défini, sinon selon le réglage global admin."""
    if st.session_state.get("is_admin"):
        return True
    perso = _assistant_actif_client(_owner())
    if perso is not None:
        return perso
    return _assistant_clients_actif()

OUTILS_ASSISTANT = [
    {"name": "rechercher_bibliotheque",
     "description": "Cherche des ouvrages dans la bibliothèque de prix de l'utilisateur.",
     "input_schema": {"type": "object",
                      "properties": {"terme": {"type": "string",
                                               "description": "mot-clé à chercher dans les désignations"}},
                      "required": ["terme"]}},
    {"name": "ajouter_ligne",
     "description": "Ajoute une ligne au devis en cours de saisie.",
     "input_schema": {"type": "object",
                      "properties": {"designation": {"type": "string"},
                                     "unite": {"type": "string"},
                                     "quantite": {"type": "number"},
                                     "prix_unitaire": {"type": "number"}},
                      "required": ["designation", "quantite"]}},
    {"name": "recapituler_devis",
     "description": "Donne les lignes et le total HT du devis en cours.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "definir_client",
     "description": "Renseigne le client du devis en cours (nom, et adresse si fournie).",
     "input_schema": {"type": "object",
                      "properties": {"nom": {"type": "string"}, "adresse": {"type": "string"}},
                      "required": ["nom"]}},
    {"name": "definir_options",
     "description": "Règle les options du devis en cours : TVA (%), marge (%), remise. "
                    "Ne renseigne que les champs demandés.",
     "input_schema": {"type": "object",
                      "properties": {"tva": {"type": "number"},
                                     "marge": {"type": "number"},
                                     "remise_type": {"type": "string", "enum": ["%", "€"]},
                                     "remise_valeur": {"type": "number"}}}},
    {"name": "supprimer_ligne",
     "description": "PROPOSE la suppression d'une ligne (id obtenu via recapituler_devis). "
                    "N'est PAS appliqué tout de suite : l'utilisateur doit valider.",
     "input_schema": {"type": "object",
                      "properties": {"id": {"type": "string"}}, "required": ["id"]}},
    {"name": "modifier_ligne",
     "description": "PROPOSE de modifier la quantité et/ou le prix unitaire d'une ligne "
                    "(id via recapituler_devis). N'est PAS appliqué tout de suite : "
                    "l'utilisateur doit valider.",
     "input_schema": {"type": "object",
                      "properties": {"id": {"type": "string"},
                                     "quantite": {"type": "number"},
                                     "prix_unitaire": {"type": "number"}},
                      "required": ["id"]}},
    {"name": "proposer_lignes",
     "description": "PROPOSE un LOT de lignes d'un coup (ex. tout un lot CVC extrait d'un "
                    "CCTP/document). À utiliser pour établir un devis complet depuis un "
                    "document : extrais TOUTES les lignes et appelle cet outil UNE seule fois. "
                    "Non appliqué : l'utilisateur valide tout le lot.",
     "input_schema": {"type": "object",
                      "properties": {"lignes": {"type": "array", "items": {
                          "type": "object",
                          "properties": {"designation": {"type": "string"},
                                         "unite": {"type": "string"},
                                         "quantite": {"type": "number"},
                                         "prix_unitaire": {"type": "number"}},
                          "required": ["designation"]}}},
                      "required": ["lignes"]}},
]


def _prix_biblio(biblio, designation) -> float:
    """Prix fourniture d'un article de la bibliothèque correspondant à `designation`
    (correspondance insensible à la casse : exacte prioritaire, sinon inclusion).
    Renvoie 0.0 si rien de fiable."""
    d = (_texte(designation) or "").strip().lower()
    if not d or biblio is None or not len(biblio):
        return 0.0
    exact, partiel = None, None
    for i in biblio.index:
        nom = str(biblio.loc[i, "designation"]).strip().lower()
        if not nom:
            continue
        if nom == d:
            exact = _num(biblio.loc[i, "prix_fourniture"]); break
        if partiel is None and (d in nom or nom in d):
            partiel = _num(biblio.loc[i, "prix_fourniture"])
    val = exact if exact is not None else partiel
    return float(val) if val and val > 0 else 0.0


def _assistant_desc_ligne(lid, en_edition, etat):
    """Désignation de la ligne d'id `lid`, ou None si introuvable."""
    if en_edition and etat is not None:
        df = etat["df"]
        m = df[df["_id"] == lid]
        return _texte(m.iloc[0]["designation"]) if len(m) else None
    for l in st.session_state.get("devis_lignes", []):
        if l.get("_id") == lid:
            return _texte(l.get("designation"))
    return None


def _assistant_ligne_neuve(l):
    return {"_id": _nouvel_id(), "groupe": "",
            "designation": _texte(l.get("designation")), "unite": _texte(l.get("unite")) or "u",
            "quantite": _num(l.get("quantite"), 1), "prix_unitaire": _num(l.get("prix_unitaire"), 0.0),
            "option": False, "mo_active": True}


def _assistant_appliquer_pending(item) -> bool:
    """Applique une proposition validée : suppression / modification / ajout d'un lot.
    Conscient du contexte (nouveau devis vs édition)."""
    edition = item.get("contexte") == "edition"
    etat = st.session_state.get("ed_etat") if edition else None
    if edition and etat is None:
        return False  # le devis n'est plus en édition

    if item["type"] == "ajout_lot":
        lignes = item.get("lignes", [])
        if edition:
            df = etat["df"]
            base_ordre = (_num(df["ordre"].max()) + 1) if len(df) else 1
            nouv = []
            for k, l in enumerate(lignes):
                d = _assistant_ligne_neuve(l)
                d["ordre"] = base_ordre + k
                nouv.append(d)
            _figer_edition(etat, pd.concat([df, pd.DataFrame(nouv)], ignore_index=True))
        else:
            base = st.session_state.get("devis_lignes", [])
            base.extend(_assistant_ligne_neuve(l) for l in lignes)
            st.session_state.devis_lignes = base
        return True

    lid = item["id"]
    if edition:
        df = etat["df"]
        if item["type"] == "suppression":
            _figer_edition(etat, df[df["_id"] != lid])
        else:
            for col, val in item.get("champs", {}).items():
                df.loc[df["_id"] == lid, col] = val
            _figer_edition(etat, df)
        return True
    lignes = st.session_state.get("devis_lignes", [])
    if item["type"] == "suppression":
        st.session_state.devis_lignes = [l for l in lignes if l.get("_id") != lid]
    else:
        for l in lignes:
            if l.get("_id") == lid:
                l.update(item.get("champs", {}))
        st.session_state.devis_lignes = lignes
    return True


def _assistant_executer(nom, args):
    """Aiguille un appel d'outil vers les fonctions métier, SELON LE CONTEXTE :
    devis en ÉDITION (ed_etat présent) ou NOUVEAU devis. Actions additives /
    lecture seule (copilote) : pas de modif de prix existant ni de suppression."""
    args = args or {}
    etat = st.session_state.get("ed_etat")           # None = nouveau devis ; dict = édition
    en_edition = etat is not None
    pref = "ed_" if en_edition else "nd_"
    cle_client = "ed_client_nom" if en_edition else "f_client_nom"
    cle_adresse = "ed_client_adresse" if en_edition else "f_client_adresse"

    if nom == "rechercher_bibliotheque":
        biblio = charger_bibliotheque()
        t = (args.get("terme") or "").lower()
        res = [{"designation": _texte(biblio.loc[i, "designation"]),
                "unite": _texte(biblio.loc[i, "unite"]),
                "prix_fourniture": _num(biblio.loc[i, "prix_fourniture"])}
               for i in biblio.index
               if t in str(biblio.loc[i, "designation"]).lower()][:10]
        return {"resultats": res}

    if nom == "ajouter_ligne":
        designation = _texte(args.get("designation"))
        unite = _texte(args.get("unite")) or "u"
        quantite = _num(args.get("quantite"), 1)
        prix = _num(args.get("prix_unitaire"), 0.0)
        if en_edition:
            df = etat["df"]
            ordre = (_num(df["ordre"].max()) + 1) if len(df) else 1
            nouvelle = {"_id": _nouvel_id(), "ordre": ordre, "groupe": "",
                        "designation": designation, "unite": unite,
                        "quantite": quantite, "prix_unitaire": prix,
                        "option": False, "mo_active": True}
            _figer_edition(etat, pd.concat([df, pd.DataFrame([nouvelle])], ignore_index=True))
            return {"ok": True, "ligne_ajoutee": designation, "contexte": "edition"}
        ligne = {"_id": _nouvel_id(), "groupe": "", "designation": designation,
                 "unite": unite, "quantite": quantite, "prix_unitaire": prix,
                 "option": False, "mo_active": True}
        st.session_state.devis_lignes = st.session_state.get("devis_lignes", []) + [ligne]
        return {"ok": True, "ligne_ajoutee": designation, "contexte": "nouveau"}

    if nom == "recapituler_devis":
        if en_edition:
            df = etat["df"]
            vue = [{"id": _texte(df.iloc[i]["_id"]), "designation": _texte(df.iloc[i]["designation"]),
                    "quantite": _num(df.iloc[i]["quantite"]),
                    "prix_unitaire": _num(df.iloc[i]["prix_unitaire"])} for i in range(len(df))]
            lignes_calc, _err = lignes_depuis_editeur(df)
        else:
            devis = st.session_state.get("devis_lignes", [])
            vue = [{"id": l.get("_id"), "designation": l.get("designation"),
                    "quantite": l.get("quantite"), "prix_unitaire": l.get("prix_unitaire")}
                   for l in devis]
            lignes_calc = devis
        tva = _num(st.session_state.get(pref + "tva"))
        marge = _num(st.session_state.get(pref + "marge"))
        rtype = st.session_state.get(pref + "remise_type", "%")
        rval = _num(st.session_state.get(pref + "remise_valeur"))
        tot = calculer_totaux(lignes_calc, marge, tva, rtype, rval)
        return {"contexte": "edition" if en_edition else "nouveau",
                "nb_lignes": len(vue), "lignes": vue,
                "total_ht": round(_num(tot.get("total_ht")), 2),
                "montant_tva": round(_num(tot.get("montant_tva")), 2),
                "total_ttc": round(_num(tot.get("total_ttc")), 2)}

    if nom == "definir_client":
        st.session_state[cle_client] = _texte(args.get("nom"))
        if args.get("adresse") is not None:
            st.session_state[cle_adresse] = _texte(args.get("adresse"))
        return {"ok": True, "client": _texte(args.get("nom"))}

    if nom == "definir_options":
        applique = {}
        if args.get("tva") is not None:
            tva = _num(args.get("tva"))
            if tva not in TVA_AUTORISEES:
                return {"erreur": f"TVA {tva:g} non autorisée. Valeurs possibles : "
                                  f"{[float(v) for v in TVA_AUTORISEES]}"}
            st.session_state[pref + "tva"] = tva
            applique["tva"] = tva
        if args.get("marge") is not None:
            st.session_state[pref + "marge"] = _num(args.get("marge"))
            applique["marge"] = _num(args.get("marge"))
        if args.get("remise_type") is not None:
            rt = "€" if args.get("remise_type") == "€" else "%"
            st.session_state[pref + "remise_type"] = rt
            applique["remise_type"] = rt
        if args.get("remise_valeur") is not None:
            st.session_state[pref + "remise_valeur"] = _num(args.get("remise_valeur"))
            applique["remise_valeur"] = _num(args.get("remise_valeur"))
        return {"ok": True, "applique": applique}

    if nom == "proposer_lignes":
        brut = args.get("lignes") or []
        lignes = [{"designation": _texte(l.get("designation")),
                   "unite": _texte(l.get("unite")) or "u",
                   "quantite": _num(l.get("quantite"), 1),
                   "prix_unitaire": _num(l.get("prix_unitaire"), 0.0)}
                  for l in brut[:100] if _texte(l.get("designation"))]
        if not lignes:
            return {"erreur": "aucune ligne exploitable fournie."}
        # Auto-remplissage des prix connus : pour chaque ligne à 0, on cherche une
        # correspondance dans la bibliothèque (devis complet « prêt à chiffrer »).
        auto = 0
        try:
            biblio = charger_bibliotheque()
            for lg in lignes:
                if lg["prix_unitaire"] <= 0:
                    p = _prix_biblio(biblio, lg["designation"])
                    if p > 0:
                        lg["prix_unitaire"] = p
                        auto += 1
        except Exception:
            pass
        st.session_state.setdefault("assistant_pending", []).append(
            {"type": "ajout_lot", "lignes": lignes,
             "contexte": "edition" if en_edition else "nouveau"})
        manquants = sum(1 for lg in lignes if lg["prix_unitaire"] <= 0)
        return {"en_attente": True, "nb": len(lignes), "prix_auto": auto,
                "prix_a_completer": manquants,
                "message": f"{len(lignes)} ligne(s) proposée(s), {auto} prix repris de ta "
                           f"bibliothèque, {manquants} à compléter. En attente de validation "
                           "(bouton « Valider le lot »)."}

    if nom in ("supprimer_ligne", "modifier_ligne"):
        lid = args.get("id")
        desc = _assistant_desc_ligne(lid, en_edition, etat)
        if desc is None:
            return {"erreur": f"ligne {lid} introuvable — appelle d'abord recapituler_devis."}
        prop = {"type": "suppression" if nom == "supprimer_ligne" else "modification",
                "id": lid, "desc": desc, "contexte": "edition" if en_edition else "nouveau"}
        if nom == "modifier_ligne":
            champs = {}
            if args.get("quantite") is not None:
                champs["quantite"] = _num(args.get("quantite"))
            if args.get("prix_unitaire") is not None:
                champs["prix_unitaire"] = _num(args.get("prix_unitaire"))
            if not champs:
                return {"erreur": "précise au moins quantite ou prix_unitaire."}
            prop["champs"] = champs
        st.session_state.setdefault("assistant_pending", []).append(prop)
        return {"en_attente": True,
                "message": f"Proposition enregistrée pour « {desc} ». "
                           "En attente de validation de l'utilisateur (bouton Valider)."}

    return {"erreur": f"outil inconnu : {nom}"}


def _assistant_cle_api():
    try:
        return st.secrets["ANTHROPIC_API_KEY"]
    except Exception:
        return os.environ.get("ANTHROPIC_API_KEY")


def _assistant_tester_cle():
    """Vérifie que la clé API est présente ET acceptée par l'API (petit appel à
    1 token). Renvoie (ok, message). Ne révèle jamais la clé."""
    cle = _assistant_cle_api()
    if not cle:
        return False, "Aucune clé ANTHROPIC_API_KEY dans les secrets."
    try:
        import anthropic
        anthropic.Anthropic(api_key=cle).messages.create(
            model=MODELE_ASSISTANT, max_tokens=1,
            messages=[{"role": "user", "content": "ok"}])
        return True, "Clé valide — l'assistant peut répondre."
    except Exception as e:
        return False, f"Clé refusée ou erreur API : {e}"


def _assistant_texte(contenu):
    """Extrait le texte d'un message (str ou liste de blocs SDK/dict)."""
    if isinstance(contenu, str):
        return contenu
    morceaux = []
    for b in contenu or []:
        t = getattr(b, "text", None)
        if t is None and isinstance(b, dict) and b.get("type") == "text":
            t = b.get("text")
        if t:
            morceaux.append(t)
    return "\n".join(morceaux)


def _bloc_document(fichier):
    """Fichier uploadé (PDF ou image) -> bloc de contenu pour l'API Claude."""
    try:
        data = fichier.getvalue()
    except Exception:
        return None
    b64 = base64.b64encode(data).decode("ascii")
    nom = (getattr(fichier, "name", "") or "").lower()
    type_mime = getattr(fichier, "type", "") or ""
    if nom.endswith(".pdf") or type_mime == "application/pdf":
        return {"type": "document",
                "source": {"type": "base64", "media_type": "application/pdf", "data": b64}}
    if type_mime in ("image/png", "image/jpeg", "image/gif", "image/webp"):
        media = type_mime
    elif nom.endswith((".jpg", ".jpeg")):
        media = "image/jpeg"
    else:
        media = "image/png"
    return {"type": "image", "source": {"type": "base64", "media_type": media, "data": b64}}


def _assistant_boucle(messages, cle, modele, on_delta=None):
    """Exécute la boucle d'outils sur `messages` (modifiée en place) et renvoie le texte
    concaténé des réponses de l'assistant. `on_delta(txt)` reçoit le texte au fil de l'eau
    (streaming) s'il est fourni. Garde-fous : tokens de sortie et nombre de tours plafonnés."""
    import anthropic
    client = anthropic.Anthropic(api_key=cle)
    textes = []
    for _ in range(ASSISTANT_TOURS_MAX):
        with client.messages.stream(
                model=modele, max_tokens=ASSISTANT_MAX_TOKENS, system=SYSTEME_ASSISTANT,
                tools=OUTILS_ASSISTANT, messages=messages) as flux:
            if on_delta:
                for fragment in flux.text_stream:
                    on_delta(fragment)
            rep = flux.get_final_message()
        try:
            _assistant_ajouter_cout(_assistant_cout_appel(modele, rep.usage))
        except Exception:
            pass
        messages.append({"role": "assistant", "content": rep.content})
        for b in rep.content:
            if getattr(b, "type", None) == "text" and getattr(b, "text", ""):
                textes.append(b.text)
        appels = [b for b in rep.content if getattr(b, "type", None) == "tool_use"]
        if not appels:
            break
        messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": a.id,
             "content": json.dumps(_assistant_executer(a.name, a.input), ensure_ascii=False)}
            for a in appels]})
    return "\n".join(textes)


def _panneau_assistant(input_key="assistant_input"):
    """Panneau de chat réutilisable (page dédiée ET fenêtre dans le devis).
    Conversation partagée via la clé de session « assistant_chat »."""
    cle = _assistant_cle_api()
    if not cle:
        st.info("Ajoute ta clé API Anthropic dans les secrets (ANTHROPIC_API_KEY) "
                "pour activer l'assistant.")
        return
    try:
        import anthropic
    except Exception:
        st.error("Le module `anthropic` n'est pas installé (ajoute-le à requirements.txt).")
        return

    st.caption("🧪 **Bêta** — en test sur le compte admin uniquement. Je peux chercher dans ta "
               "bibliothèque, **ajouter des lignes**, renseigner le client, régler les options, et "
               "**lire un document ou un plan** pour en tirer le devis. Vérifie toujours les prix.")

    # Barre d'utilisation (coût estimé du mois / budget).
    cout = _assistant_cout_mois()
    budget = _assistant_budget()
    frac = min(cout / budget, 1.0) if budget else 0.0
    st.progress(frac, text=f"Utilisation ce mois : {round(frac * 100)} %")

    st.session_state.setdefault("assistant_chat", [])

    for m in st.session_state.assistant_chat:
        txt = _assistant_texte(m.get("content"))
        if txt and m["role"] in ("user", "assistant"):
            st.chat_message(m["role"]).write(txt)

    # Propositions de l'assistant en attente de validation (suppression / modification).
    for i, item in enumerate(list(st.session_state.get("assistant_pending", []))):
        if item["type"] == "ajout_lot":
            st.warning(f"✋ À valider : **ajouter {len(item['lignes'])} ligne(s)** "
                       "(proposées depuis le document)")
            st.dataframe(pd.DataFrame(item["lignes"]), width="stretch", hide_index=True)
            cc1, cc2 = st.columns(2)
            if cc1.button("Valider le lot", key=f"assistant_val_{input_key}_{i}", type="primary"):
                _assistant_appliquer_pending(item)
                st.session_state.assistant_pending.remove(item)
            if cc2.button("Annuler", key=f"assistant_ann_{input_key}_{i}"):
                st.session_state.assistant_pending.remove(item)
            continue
        if item["type"] == "suppression":
            libelle = f"Supprimer « {item['desc']} »"
        else:
            libelle = f"Modifier « {item['desc']} » → {item.get('champs', {})}"
        c1, c2, c3 = st.columns([5, 1, 1])
        c1.warning(f"✋ À valider : **{libelle}**")
        if c2.button("Valider", key=f"assistant_val_{input_key}_{i}", type="primary"):
            _assistant_appliquer_pending(item)
            st.session_state.assistant_pending.remove(item)
        if c3.button("Annuler", key=f"assistant_ann_{input_key}_{i}"):
            st.session_state.assistant_pending.remove(item)

    fichier = st.file_uploader("📎 Document ou plan (PDF / image) — optionnel",
                               type=["pdf", "png", "jpg", "jpeg"], key=input_key + "_file")
    saisie = st.chat_input("Ex. : « ajoute un radiateur 1000W ×3 » ou « fais le devis depuis ce plan »",
                           key=input_key)
    if saisie:
        if cout >= budget:   # plafond mensuel atteint : on bloque les appels
            st.warning(f"Budget mensuel de l'assistant atteint ({budget:.0f} €). "
                       "Augmente ASSISTANT_BUDGET_MOIS_EUR si besoin.")
            return
        # Pas de st.rerun() (fermerait le dialog d'édition) : on affiche en direct, et le
        # reste de l'écran (lignes/totaux) se met à jour dans ce run (panneau rendu avant).
        note = saisie + (f"\n\n📎 *{fichier.name}*" if fichier is not None else "")
        st.chat_message("user").write(note)
        reponse = ""
        # Placeholder pour l'affichage en streaming de la réponse.
        zone = st.chat_message("assistant").empty()
        buffer = []

        def _flux(fragment):
            buffer.append(fragment)
            zone.markdown("".join(buffer))

        try:
            if fichier is not None:
                # Le document n'est envoyé QUE pour ce tour (hors historique persistant)
                # pour ne pas le renvoyer — et le payer — à chaque message suivant.
                bloc = _bloc_document(fichier)
                contenu = [{"type": "text", "text": saisie}] + ([bloc] if bloc else [])
                reponse = _assistant_boucle([{"role": "user", "content": contenu}],
                                            cle, MODELE_ASSISTANT_DOC, on_delta=_flux)
            else:
                # Copie de travail : la boucle y ajoute les blocs d'outils, qui ne polluent
                # donc pas l'historique persistant (gardé en texte propre et borné).
                hist = _assistant_cap_hist(st.session_state.assistant_chat)
                msgs = [dict(m) for m in hist] + [{"role": "user", "content": saisie}]
                reponse = _assistant_boucle(msgs, cle, MODELE_ASSISTANT, on_delta=_flux)
        except Exception as exc:
            st.error(f"Erreur de l'assistant : {exc}")
        st.session_state.assistant_chat.append({"role": "user", "content": note})
        # Toujours un contenu non vide côté assistant (sinon l'API refuse au tour suivant).
        st.session_state.assistant_chat.append(
            {"role": "assistant", "content": reponse or "(action effectuée)"})
        st.session_state.assistant_chat = _assistant_cap_hist(st.session_state.assistant_chat)
        if reponse:
            zone.markdown(reponse)


def page_assistant():
    st.markdown("#### 🤖 Assistant devis · bêta")
    _panneau_assistant(input_key="assistant_input")


def page_analyse():
    """Tableau de bord admin : utilisation de l'app par compte (tous les owners)."""
    st.markdown("#### 📊 Analyse — utilisation (tous les comptes)")
    st.caption("Réglages de l'assistant (budget, accès clients) : onglet Réglages avancés → Assistant IA.")
    eng = get_engine()

    def grouper(requete):
        try:
            with eng.begin() as con:
                return {r[0]: r[1] for r in con.execute(text(requete)) if r[0] is not None}
        except Exception:
            return {}

    devis = grouper("SELECT owner, COUNT(*) FROM devis GROUP BY owner")
    fact = grouper("SELECT owner, COUNT(*) FROM factures GROUP BY owner")
    clients = grouper("SELECT owner, COUNT(*) FROM clients GROUP BY owner")
    ouvrages = grouper("SELECT owner, COUNT(*) FROM ouvrages GROUP BY owner")
    last_d = grouper("SELECT owner, MAX(date_devis) FROM devis GROUP BY owner")
    last_f = grouper("SELECT owner, MAX(date_facture) FROM factures GROUP BY owner")
    cout = {}
    try:
        with eng.begin() as con:
            for r in con.execute(text("SELECT owner, valeur FROM reglages WHERE cle=:c"),
                                 {"c": f"assistant_cout_{_assistant_mois()}"}):
                if r[0] and r[1]:
                    cout[r[0]] = float(r[1])
    except Exception:
        pass

    # CA facturé (HT) par compte : on parse les factures.
    ca = {}
    try:
        with eng.begin() as con:
            for r in con.execute(text("SELECT owner, lignes_json, marge_pct, tva_pct, "
                                      "remise_type, remise_valeur FROM factures")):
                try:
                    lg = json.loads(r[1]) if r[1] else []
                except Exception:
                    lg = []
                tot = calculer_totaux(lg, _num(r[2]), _num(r[3]), r[4] or "%", _num(r[5]))
                ca[r[0]] = ca.get(r[0], 0.0) + _num(tot.get("total_ht"))
    except Exception:
        pass

    # Devis par mois (tous comptes) pour la courbe d'activité.
    par_mois = grouper("SELECT substr(date_devis,1,7) AS mois, COUNT(*) FROM devis "
                       "WHERE date_devis IS NOT NULL AND date_devis <> '' "
                       "GROUP BY substr(date_devis,1,7)")

    owners = set(devis) | set(fact) | set(clients) | set(ouvrages) | set(cout) | set(last_d) | set(last_f)
    try:
        with eng.begin() as con:
            for r in con.execute(text("SELECT identifiant FROM utilisateurs")):
                owners.add(r[0])
    except Exception:
        pass
    try:
        owners.add(st.secrets["APP_USER"])
    except Exception:
        pass

    def derniere(o):
        ds = [x for x in (last_d.get(o), last_f.get(o)) if x]
        return max(ds) if ds else "—"

    lignes = [{"Compte": o, "Devis": int(devis.get(o, 0)), "Factures": int(fact.get(o, 0)),
               "CA facturé (€)": round(ca.get(o, 0.0), 2),
               "Clients": int(clients.get(o, 0)), "Biblio": int(ouvrages.get(o, 0)),
               "Dernière activité": derniere(o), "Assistant € (mois)": round(cout.get(o, 0.0), 2)}
              for o in sorted(owners)]
    tableau = pd.DataFrame(lignes)

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Comptes", len(owners))
    c2.metric("Devis (total)", int(tableau["Devis"].sum()) if len(tableau) else 0)
    c3.metric("Factures (total)", int(tableau["Factures"].sum()) if len(tableau) else 0)
    c4.metric("CA facturé (total)", f"{tableau['CA facturé (€)'].sum():,.0f} €" if len(tableau) else "0 €")

    if not len(tableau):
        st.info("Aucune donnée pour l'instant.")
        return

    st.dataframe(tableau, width="stretch", hide_index=True)

    g1, g2 = st.columns(2)
    with g1:
        st.markdown("###### Devis & factures par compte")
        st.bar_chart(tableau.set_index("Compte")[["Devis", "Factures"]])
    with g2:
        st.markdown("###### Clients & biblio par compte")
        st.bar_chart(tableau.set_index("Compte")[["Clients", "Biblio"]])

    if tableau["Assistant € (mois)"].sum() > 0:
        st.markdown("###### Coût assistant ce mois par compte (€)")
        st.bar_chart(tableau.set_index("Compte")[["Assistant € (mois)"]])

    if par_mois:
        serie = pd.DataFrame(sorted(par_mois.items()), columns=["Mois", "Devis"]).set_index("Mois")
        st.markdown("###### Devis créés par mois (tous comptes)")
        st.line_chart(serie)


# ----------------------------------------------------------------------------
# INTERFACE
# ----------------------------------------------------------------------------
def main():
    st.set_page_config(page_title="Chiffrage CVC", layout="wide")
    if not check_password():
        st.stop()
    init_db()
    if "devis_lignes" not in st.session_state:
        st.session_state.devis_lignes = []
    if "numero_courant" not in st.session_state:
        st.session_state.numero_courant = prochain_numero()

    flash = st.session_state.pop("flash", None)
    if flash:
        st.toast(flash, icon="✅")
    _conserver_saisie()

    ent = charger_entreprise()
    est_admin = bool(st.session_state.get("is_admin"))
    taux_actif = bool(ent.get("taux_horaire_actif", True))
    taux_horaire = ((_num(ent.get("taux_horaire"), TAUX_HORAIRE_DEFAUT) or TAUX_HORAIRE_DEFAUT)
                    if taux_actif else 0.0)
    mef_entreprise = mise_en_forme_entreprise(ent)

    # Chaque écran est une fonction ; le menu (en bas de main) les regroupe par usage.
    # ---- BIBLIOTHÈQUE ----
    def ecran_ouvrages():
        with st.expander("📥 Importer / exporter"):
            modele = pd.DataFrame(
                [["Chauffage", "P001", "Radiateur acier 1000W", "u", 120.0, 1.5, 1, None, False]],
                columns=COLONNES)
            st.download_button("Télécharger le modèle CSV", modele.to_csv(index=False).encode("utf-8"),
                               "modele_bibliotheque_prix.csv", "text/csv")
            st.download_button("⬇️ Exporter la biblio (Excel)", to_excel_bytes(charger_bibliotheque()),
                               "bibliotheque.xlsx",
                               "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            fichier = st.file_uploader("Importer (.csv ou .xlsx)", type=["csv", "xlsx"])
            remplacer = st.checkbox("Remplacer la bibliothèque existante", value=False)
            if fichier and st.button("Importer"):
                df_import = pd.read_csv(fichier) if fichier.name.endswith(".csv") else pd.read_excel(fichier)
                essentielles = ["code", "designation", "unite", "prix_fourniture", "temps_mo"]
                manquantes = [c for c in essentielles if c not in df_import.columns]
                if manquantes:
                    st.error(f"Colonnes manquantes : {manquantes}")
                else:
                    if "nb_poseurs" not in df_import.columns:
                        df_import["nb_poseurs"] = 1
                    if "taux_horaire" not in df_import.columns:
                        df_import["taux_horaire"] = None
                    if "famille" not in df_import.columns:
                        df_import["famille"] = ""
                    if "favori" not in df_import.columns:
                        df_import["favori"] = False
                    base = pd.DataFrame(columns=COLONNES) if remplacer else charger_bibliotheque()
                    enregistrer_bibliotheque(pd.concat([base, df_import[COLONNES]], ignore_index=True))
                    st.success(f"{len(df_import)} ouvrage(s) importé(s).")
                    st.rerun()

        biblio_full = charger_bibliotheque()

        # --- Recherche / filtres (aperçu en lecture seule, l'édition reste sur le tableau) ---
        fc1, fc2, fc3 = st.columns([2, 1, 1])
        recherche = fc1.text_input("🔍 Rechercher (désignation ou code)")
        familles_dispo = sorted([f for f in biblio_full["famille"].dropna().unique() if f])
        fam_filtre = fc2.selectbox("Famille", ["Toutes"] + familles_dispo)
        favoris_only = fc3.checkbox("⭐ Favoris seulement")
        if recherche or fam_filtre != "Toutes" or favoris_only:
            f = biblio_full.copy()
            if recherche:
                f = f[f["designation"].str.contains(recherche, case=False, na=False)
                      | f["code"].str.contains(recherche, case=False, na=False)]
            if fam_filtre != "Toutes":
                f = f[f["famille"] == fam_filtre]
            if favoris_only:
                f = f[f["favori"]]
            st.caption(f"{len(f)} résultat(s) — aperçu (l'édition se fait sur le tableau complet ci-dessous) :")
            st.dataframe(f, width="stretch", hide_index=True)

        edite = st.data_editor(
            biblio_full, num_rows="dynamic", width="stretch",
            column_config={
                "famille": st.column_config.SelectboxColumn("Famille", options=FAMILLES),
                "code": "Code", "designation": "Désignation",
                "unite": st.column_config.SelectboxColumn("Unité", options=UNITES),
                "prix_fourniture": st.column_config.NumberColumn("Prix fourniture (€)", format="%.2f"),
                "temps_mo": st.column_config.NumberColumn("Temps pose (h)", format="%.2f"),
                "nb_poseurs": st.column_config.NumberColumn("Nb poseurs", format="%d", default=1),
                "taux_horaire": st.column_config.NumberColumn("Taux horaire (€/h)", format="%.2f",
                                                              help="Vide = taux par défaut"),
                "favori": st.column_config.CheckboxColumn("⭐", help="Favori — remonté en haut dans le devis")},
            key="editeur_biblio")
        if st.button("💾 Enregistrer la bibliothèque"):
            enregistrer_bibliotheque(edite)
            notifier_admin("Prix (bibliothèque) mis à jour")
            st.toast("Bibliothèque enregistrée.", icon="✅")

        # --- Dupliquer un ouvrage existant (base d'un nouveau) ---
        if not biblio_full.empty:
            with st.expander("📑 Dupliquer un ouvrage"):
                idx = list(biblio_full.index)
                src = st.selectbox(
                    "Ouvrage à dupliquer", idx,
                    format_func=lambda i: f"{biblio_full.loc[i, 'designation']} "
                                          f"({biblio_full.loc[i, 'code'] or '—'})",
                    key="dup_src")
                if st.button("Créer une copie"):
                    copie = biblio_full.loc[src].to_dict()
                    copie["code"] = f"{copie.get('code') or 'OUV'}-copie"
                    copie["designation"] = f"{copie.get('designation') or ''} (copie)"
                    copie["favori"] = False
                    enregistrer_bibliotheque(
                        pd.concat([biblio_full, pd.DataFrame([copie])], ignore_index=True))
                    st.success("Copie créée. Modifie-la dans le tableau ci-dessus.")
                    st.rerun()

    # ---- OUVRAGES COMPOSÉS ----
    def ecran_ensembles():
        st.caption("Un ensemble regroupe plusieurs ouvrages à ajouter d'un coup dans un devis.")
        biblio = charger_bibliotheque()
        if biblio.empty:
            st.warning("Ajoute d'abord des ouvrages dans l'onglet Ouvrages.")
        else:
            designations = biblio["designation"].dropna().tolist()
            ens_all = charger_ensembles()
            noms = sorted(ens_all["nom"].unique().tolist())
            choix = st.selectbox("Ensemble", ["+ Nouvel ensemble"] + noms)
            nom = st.text_input("Nom de l'ensemble", value="" if choix == "+ Nouvel ensemble" else choix)
            comps = (pd.DataFrame(columns=["designation", "quantite"]) if choix == "+ Nouvel ensemble"
                     else ens_all[ens_all["nom"] == choix][["designation", "quantite"]].reset_index(drop=True))
            comps_edit = st.data_editor(
                comps, num_rows="dynamic", width="stretch",
                column_config={
                    "designation": st.column_config.SelectboxColumn("Ouvrage", options=designations),
                    "quantite": st.column_config.NumberColumn("Quantité", format="%.2f", default=1.0)},
                key="editeur_ensemble")
            if st.button("💾 Enregistrer l'ensemble"):
                if not nom.strip():
                    st.error("Donne un nom à l'ensemble.")
                else:
                    enregistrer_ensemble(nom.strip(), comps_edit)
                    st.success(f"Ensemble « {nom} » enregistré.")
                    st.rerun()

    # ---- CLIENTS ----
    def page_clients():
        st.header("👥 Mes clients")
        edite_c = st.data_editor(
            charger_clients(), num_rows="dynamic", width="stretch",
            column_config={
                "nom": "Nom / Raison sociale", "adresse": "Adresse",
                "telephone": "Téléphone", "email": "Email", "siret": "SIRET (si pro)"},
            key="editeur_clients")
        if st.button("💾 Enregistrer les clients"):
            enregistrer_clients(edite_c)
            notifier_admin("Clients mis à jour")
            st.toast("Clients enregistrés.", icon="✅")

    # ---- MISE EN FORME (préférences entreprise) ----
    def ecran_presentation():
        st.caption("Préférences par défaut de l'entreprise, appliquées à tous les devis. "
                   "Un devis peut les personnaliser (écran Nouveau devis ou bouton ✏️ Modifier).")
        c_choix, c_apercu = st.columns([1, 1], gap="large")
        with c_choix:
            mef_choisie = panneau_mise_en_forme(mef_entreprise, "mef_ent")
            if st.button("💾 Enregistrer comme préférences de l'entreprise", type="primary"):
                fichier = charger_entreprise()   # ne pas enregistrer les saisies de la barre latérale
                fichier["mise_en_forme"] = mef_choisie
                fichier.pop("couleur_accent", None)   # ancienne clé à plat
                enregistrer_entreprise(fichier)
                st.session_state["flash"] = "Préférences de mise en forme enregistrées."
                st.rerun()
        with c_apercu:
            afficher_apercu(ent, mef_choisie)

    # ---- SUIVI ----
    def page_mes_devis():
        st.header("📋 Mes devis")
        saved = charger_devis()
        if saved.empty:
            st.info("Aucun devis enregistré pour l'instant.")
        else:
            saved = saved.merge(charger_complements(), on="numero", how="left")
            vue = pd.DataFrame({
                "numero": saved["numero"],
                "date_devis": saved["date_devis"],
                "client_nom": saved["client_nom"],
                "total_ttc": saved.apply(total_devis_ttc, axis=1).round(2),
                "statut": saved["statut"],
                "date_modif": [_texte(v) for v in saved["date_modif"]],
            })
            edited_s = st.data_editor(
                vue, width="stretch", hide_index=True,
                column_config={
                    "numero": st.column_config.TextColumn("N°", disabled=True),
                    "date_devis": st.column_config.TextColumn("Date", disabled=True),
                    "client_nom": st.column_config.TextColumn("Client", disabled=True),
                    "total_ttc": st.column_config.NumberColumn("Total TTC (€)", format="%.2f", disabled=True),
                    "statut": st.column_config.SelectboxColumn("Statut", options=STATUTS),
                    "date_modif": st.column_config.TextColumn("Modifié le", disabled=True)},
                key="editeur_suivi")
            c1, c2, c3 = st.columns(3)
            if c1.button("💾 Enregistrer les statuts"):
                maj_statuts(dict(zip(edited_s["numero"], edited_s["statut"])))
                st.success("Statuts mis à jour.")
                st.rerun()
            c2.download_button("⬇️ Exporter le suivi (Excel)", generer_excel_suivi(ent, vue),
                               "suivi_devis.xlsx",
                               "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            if c3.button("🗂️ Tout exporter (Excel + Word)", width="stretch",
                         help="Archive ZIP : le tableau de suivi + un dossier par devis "
                              "contenant son Excel et son Word."):
                with st.spinner("Génération de l'archive…"):
                    st.session_state["zip_tous_devis"] = generer_zip_tous_devis(ent, saved, vue)
            if st.session_state.get("zip_tous_devis"):
                st.download_button("⬇️ Télécharger l'archive de tous les devis (.zip)",
                                   st.session_state["zip_tous_devis"],
                                   f"devis_{date.today().isoformat()}.zip", "application/zip",
                                   key="zip_tous_devis_dl")

            st.divider()
            st.markdown("**Modifier ou re-télécharger un devis**")
            libelles_s = {r["numero"]: f"{r['numero']} — {r['client_nom'] or ''} — {r['date_devis']}"
                          for _, r in saved.iterrows()}
            sel_pdf = st.selectbox("Devis", saved["numero"].tolist(),
                                   format_func=lambda n: libelles_s.get(n, n), key="suivi_pdf_sel")
            rec = saved[saved["numero"] == sel_pdf].iloc[0]
            try:
                lignes_rec = json.loads(rec["lignes_json"]) if rec["lignes_json"] else []
            except Exception:
                lignes_rec = []
            forfait_rec = _num(rec.get("montant_forfait"))
            totaux_rec = calculer_totaux(lignes_rec, rec.get("marge_pct"), rec.get("tva_pct"),
                                         rec.get("remise_type"), rec.get("remise_valeur"),
                                         forfait=forfait_rec if forfait_rec > 0 else None)
            infos_rec = {"numero": rec["numero"], "client": rec["client_nom"],
                         "client_adresse": rec["client_adresse"], "date": rec["date_devis"],
                         "validite_jours": charger_entreprise().get("validite_jours"),
                         "date_debut": rec["date_debut"], "duree": rec["duree"],
                         "mentions": _texte(rec.get("mentions")),
                         "options": _texte(rec.get("options_variantes")),
                         "forfait": "oui" if forfait_rec > 0 else ""}
            pdf_rec = generer_pdf_devis(charger_entreprise(), infos_rec, lignes_rec, totaux_rec,
                                        mise_en_forme=surcharge_mise_en_forme(rec.get("mise_en_forme")))
            cP, cM = st.columns(2)
            cP.download_button("📄 Télécharger ce devis (PDF)", pdf_rec, f"{sel_pdf}.pdf",
                               "application/pdf", key="suivi_pdf_dl")
            if cM.button("✏️ Modifier ce devis", key="suivi_modifier"):
                st.session_state.pop("ed_etat", None)  # repart toujours de la version en base
                dialog_modifier_devis(sel_pdf, taux_horaire)

            st.divider()
            st.markdown("**Facturer ce devis**")
            fac_existantes = factures_du_devis(sel_pdf)
            if _texte(rec.get("statut")) != "Accepté":
                st.caption("Passe le devis au statut « Accepté » (ci-dessus) pour pouvoir le facturer.")
            else:
                a_acompte = not fac_existantes.empty and \
                    (fac_existantes["type_facture"] == "acompte").any()
                types = {"totale": "Facture totale", "acompte": "Facture d'acompte"}
                if a_acompte:
                    types["solde"] = "Facture de solde (déduit l'acompte)"
                fc = st.columns([2, 1, 1], vertical_alignment="bottom")
                type_f = fc[0].selectbox("Type de facture", list(types), format_func=types.get,
                                         key="fac_type")
                pct = fc[1].number_input("Acompte (%)", min_value=0.0, max_value=100.0, step=5.0,
                                         value=_num(ent.get("acompte_pct")) or 30.0,
                                         key="fac_pct", disabled=type_f != "acompte")
                if fc[2].button("🧾 Créer la facture", type="primary", width="stretch"):
                    ok, num = creer_facture(rec, type_f, pct)
                    if ok:
                        notifier_admin("Facture créée")
                        st.session_state["flash"] = f"Facture {num} créée (voir « Mes factures »)."
                        st.rerun()
                    else:
                        st.error("Création impossible, réessaie.")
            if not fac_existantes.empty:
                st.caption("Factures déjà émises pour ce devis : "
                           + ", ".join(fac_existantes["numero"].tolist()))

            st.caption(
                f"En attente : {(saved['statut']=='En attente').sum()}  |  "
                f"Acceptés : {(saved['statut']=='Accepté').sum()}  |  "
                f"Refusés : {(saved['statut']=='Refusé').sum()}")


    # ---- MES FACTURES ----
    def page_mes_factures():
        st.header("🧾 Mes factures")
        fac = charger_factures()
        if fac.empty:
            st.info("Aucune facture pour l'instant. Crée-la depuis un devis accepté "
                    "(📋 Mes devis → Facturer ce devis).")
            return
        fac = fac.sort_values("numero").reset_index(drop=True)
        nets = {r["numero"]: montants_facture(r)["net_a_payer"] for _, r in fac.iterrows()}
        vue = pd.DataFrame({
            "numero": fac["numero"],
            "numero_devis": [_texte(v) for v in fac["numero_devis"]],
            "date_facture": [_date_fr(v) for v in fac["date_facture"]],
            "client_nom": [_texte(v) for v in fac["client_nom"]],
            "type": [TYPES_FACTURE.get(_texte(t) or "totale", t) for t in fac["type_facture"]],
            "net": [round(nets[n], 2) for n in fac["numero"]],
            "statut_paiement": [(_texte(v) or "À payer") for v in fac["statut_paiement"]],
        })
        edited = st.data_editor(
            vue, hide_index=True, width="stretch", key="editeur_factures",
            column_config={
                "numero": st.column_config.TextColumn("N° facture", disabled=True),
                "numero_devis": st.column_config.TextColumn("Devis", disabled=True),
                "date_facture": st.column_config.TextColumn("Date", disabled=True),
                "client_nom": st.column_config.TextColumn("Client", disabled=True),
                "type": st.column_config.TextColumn("Type", disabled=True),
                "net": st.column_config.NumberColumn("Net à payer (€)", format="%.2f", disabled=True),
                "statut_paiement": st.column_config.SelectboxColumn("Paiement", options=STATUTS_PAIEMENT)})
        if st.button("💾 Enregistrer les paiements"):
            actuel = dict(zip(fac["numero"], [(_texte(v) or "À payer") for v in fac["statut_paiement"]]))
            for _, row in edited.iterrows():
                if row["statut_paiement"] != actuel.get(row["numero"]):
                    mettre_a_jour_facture(row["numero"], {
                        "statut_paiement": row["statut_paiement"],
                        "date_paiement": str(date.today()) if row["statut_paiement"] == "Payée" else "",
                        "date_modif": datetime.now().strftime("%Y-%m-%d %H:%M")})
            st.session_state["flash"] = "Paiements mis à jour."
            st.rerun()
        impaye = sum(nets[r["numero"]] for _, r in fac.iterrows()
                     if (_texte(r.get("statut_paiement")) or "À payer") == "À payer")
        st.caption(f"Reste à encaisser : **{_eur(impaye)}**")

        st.divider()
        st.markdown("**Télécharger ou modifier une facture**")
        libelles = {r["numero"]: f"{r['numero']} — {_texte(r['client_nom'])} — {_date_fr(r['date_facture'])}"
                    for _, r in fac.iterrows()}
        sel = st.selectbox("Facture", fac["numero"].tolist()[::-1],
                           format_func=lambda n: libelles.get(n, n), key="fac_sel")
        rec = fac[fac["numero"] == sel].iloc[0]
        cpdf, cfx = st.columns(2)
        cpdf.download_button("📄 Facture PDF", generer_pdf_facture(ent, rec),
                             f"{sel}.pdf", "application/pdf", key="fac_dl", width="stretch")
        if _facturx_pret(ent):
            try:
                fx = generer_facturx_facture(ent, rec)
                cfx.download_button("🧾 Facture électronique (Factur-X)", fx,
                                    f"{sel}-facturx.pdf", "application/pdf",
                                    key="fac_dl_fx", width="stretch")
            except Exception as err:
                cfx.button("🧾 Factur-X indisponible", disabled=True, width="stretch")
                st.caption(f"Factur-X : génération impossible pour cette facture ({err}).")
        elif _FACTURX_OK:
            cfx.button("🧾 Factur-X (identité requise)", disabled=True, width="stretch")
            st.caption("Pour la facture électronique, renseigne le SIRET ou le n° de TVA "
                       "intracommunautaire dans Réglages → Mon entreprise.")
        st.caption("Factur-X = PDF lisible + données XML intégrées (profil BASIC, norme EN 16931). "
                   "Obligatoire à l'émission pour les TPE au 1er septembre 2027 ; l'envoi passera "
                   "par une plateforme agréée (PDP).")
        with st.expander("✏️ Modifier cette facture (date, remarques, paiement)"):
            st.caption("Les lignes et montants d'une facture émise ne se modifient pas : "
                       "pour corriger un chiffrage, repars du devis.")
            cc = st.columns(2)
            try:
                d0 = date.fromisoformat(_texte(rec.get("date_facture")))
            except ValueError:
                d0 = date.today()
            new_date = cc[0].date_input("Date de la facture", value=d0, format="DD/MM/YYYY", key="fac_date")
            statut_p = cc[1].selectbox(
                "Paiement", STATUTS_PAIEMENT,
                index=STATUTS_PAIEMENT.index(_texte(rec.get("statut_paiement")) or "À payer"),
                key="fac_statut")
            new_ment = st.text_area("Remarques imprimées sur la facture",
                                    value=_texte(rec.get("mentions")), key="fac_ment")
            if st.button("💾 Enregistrer la facture", key="fac_save"):
                deja = _texte(rec.get("date_paiement"))
                mettre_a_jour_facture(sel, {
                    "date_facture": str(new_date), "mentions": new_ment.strip(),
                    "statut_paiement": statut_p,
                    "date_paiement": (str(date.today()) if statut_p == "Payée" and not deja
                                      else (deja if statut_p == "Payée" else "")),
                    "date_modif": datetime.now().strftime("%Y-%m-%d %H:%M")})
                st.session_state["flash"] = f"Facture {sel} mise à jour."
                st.rerun()

    # ---- NOUVEAU DEVIS ----
    def page_nouveau_devis():
        st.header("🧾 Nouveau devis")
        onglet_nouveau_devis(ent, mef_entreprise, taux_horaire)

    # ---- MES PRIX (ouvrages + ensembles) ----
    def page_mes_prix():
        st.header("📚 Mes prix")
        st.caption("Les ouvrages et leurs prix, réutilisés dans tous tes devis.")
        t_ouvrages, t_ensembles = st.tabs(["Ouvrages", "Ensembles (lots tout prêts)"])
        with t_ouvrages:
            ecran_ouvrages()
        with t_ensembles:
            ecran_ensembles()

    # ---- MON ENTREPRISE (identité, présentation des devis, tarif horaire) ----
    def ecran_identite(simple=False):
        st.caption("Ces informations apparaissent en tête et en pied de chaque devis. "
                   "Un champ laissé vide n'est simplement pas imprimé.")
        g, d = st.columns(2, gap="large")
        with g:
            st.markdown("**Identité**")
            if logo_actuel().exists():
                st.image(str(logo_actuel()), width=160, caption="Logo actuel")
            logo_file = st.file_uploader("Logo (PNG / JPG)", type=["png", "jpg", "jpeg"], key="logo_up")
            ent["raison_sociale"] = st.text_input("Raison sociale", ent["raison_sociale"])
            ent["forme_juridique"] = st.text_input("Forme juridique", ent["forme_juridique"])
            ent["capital"] = st.text_input("Capital social", ent["capital"], placeholder="Ex. 10 000 €")
            ent["adresse"] = st.text_area("Adresse", ent["adresse"])
            ent["telephone"] = st.text_input("Téléphone", ent["telephone"])
            ent["email"] = st.text_input("Email", ent["email"])
            ent["site_web"] = st.text_input("Site web", ent["site_web"])
            ent["siret"] = st.text_input("SIRET", ent["siret"])
            ent["tva_intra"] = st.text_input("N° TVA intracommunautaire", ent["tva_intra"])
            ent["code_ape"] = st.text_input("Code APE / NAF", ent["code_ape"], placeholder="Ex. 4322B")
        with d:
            st.markdown("**Assurances et qualifications**")
            ent["assurance_nom"] = st.text_input("Assureur décennale", ent["assurance_nom"])
            ent["assurance_police"] = st.text_input("N° police décennale", ent["assurance_police"])
            ent["assurance_couverture"] = st.text_input("Couverture géographique", ent["assurance_couverture"])
            ent["rc_pro_nom"] = st.text_input("Assureur RC pro", ent["rc_pro_nom"])
            ent["rc_pro_police"] = st.text_input("N° police RC pro", ent["rc_pro_police"])
            ent["qualifications"] = st.text_input("Qualifications", ent["qualifications"],
                                                  placeholder="Ex. RGE QualiPAC, Qualibat 5211")
            if not simple:
                st.markdown("**Conditions du devis**")
                ent["conditions_reglement"] = st.text_area("Conditions de règlement",
                                                           ent["conditions_reglement"])
                ent["validite_jours"] = st.text_input("Validité du devis (jours)",
                                                      ent["validite_jours"] or "30")
                ent["acompte_pct"] = st.text_input("Acompte demandé à la commande (%)",
                                                   ent["acompte_pct"], placeholder="Vide = pas d'acompte")
                ent["mention_devis"] = st.text_input("Mention en pied de devis",
                                                     ent["mention_devis"] or MENTION_DEVIS_DEFAUT)
            st.markdown("**Facturation**")
            st.caption("Coordonnées bancaires : imprimées sur la facture, jamais sur le devis.")
            ent["iban"] = st.text_input("IBAN", ent["iban"], placeholder="FR76 ...")
            ent["bic"] = st.text_input("BIC", ent["bic"])
            if not simple:
                ent["penalites_retard"] = st.text_area(
                    "Pénalités de retard", ent["penalites_retard"],
                    placeholder="Ex. 3 fois le taux d'intérêt légal, indemnité forfaitaire de 40 € "
                                "pour frais de recouvrement.")
                ent["mention_facture"] = st.text_input("Mention en pied de facture", ent["mention_facture"])
        if st.button("💾 Enregistrer mon entreprise", type="primary"):
            enregistrer_entreprise(ent)
            if logo_file is not None:
                enregistrer_logo(logo_file.getvalue())
            st.session_state["flash"] = "Fiche entreprise enregistrée."
            st.rerun()

    def ecran_tarif_horaire():
        st.caption("Sert à calculer la main-d'œuvre : temps de pose × nombre de poseurs × tarif horaire. "
                   "Un ouvrage peut avoir son propre tarif dans « Mes prix ».")
        actif = st.checkbox("Appliquer un tarif horaire général", value=taux_actif,
                            key="ent_taux_actif",
                            help="Décoché : le tarif général ne s'applique pas. Les ouvrages sans "
                                 "tarif propre n'ont alors aucune main-d'œuvre ; ceux qui ont leur "
                                 "propre tarif la gardent.")
        valeur_defaut = _num(ent.get("taux_horaire"), TAUX_HORAIRE_DEFAUT) or TAUX_HORAIRE_DEFAUT
        nouveau = st.number_input("Tarif horaire par défaut (€/h)", min_value=0.0,
                                  value=valeur_defaut, step=1.0, key="ent_taux_horaire",
                                  disabled=not actif)
        if not actif:
            st.info("Tarif horaire général désactivé : aucune main-d'œuvre ne sera ajoutée "
                    "automatiquement (sauf ouvrages ayant leur propre tarif).")
        if st.button("💾 Enregistrer le tarif horaire", type="primary"):
            fichier = charger_entreprise()
            fichier["taux_horaire"] = nouveau
            fichier["taux_horaire_actif"] = actif
            enregistrer_entreprise(fichier)
            st.session_state["flash"] = "Tarif horaire enregistré."
            st.rerun()

    def page_entreprise():
        st.header("🏢 Mon entreprise")
        t_identite, t_presentation, t_tarif = st.tabs(
            ["Identité et mentions", "Présentation des devis", "Tarif horaire"])
        with t_identite:
            ecran_identite()
        with t_presentation:
            ecran_presentation()
        with t_tarif:
            ecran_tarif_horaire()

    # ---- COMPTES ----
    def page_comptes():
        st.header("🔑 Comptes utilisateurs" if est_admin else "🔑 Mon mot de passe")
        panneau_comptes(st)

    # ---- RÉGLAGES (menu unique, adaptatif au rôle) ----
    def _reglages_assistant_admin():
        st.caption("Réglages de l'assistant IA (admin).")
        if _assistant_cle_api():
            st.success("Clé API détectée dans les secrets.")
        else:
            st.warning("Aucune clé API (ANTHROPIC_API_KEY) dans les secrets : l'assistant "
                       "reste inactif. Ajoute-la dans Streamlit → Settings → Secrets.")
        if st.button("🔌 Tester la connexion à l'API", key="admin_test_cle"):
            ok, msg = _assistant_tester_cle()
            (st.success if ok else st.error)(msg)
        st.divider()
        actuel = _assistant_budget()
        nv = st.number_input("Budget mensuel de l'assistant (€)", min_value=0.0, step=1.0,
                             value=float(actuel), key="admin_budget_assistant")
        if abs(nv - actuel) > 1e-9:
            _reglage_ecrire(_owner(), "assistant_budget", valeur=f"{nv:.2f}")
            st.success(f"Budget mis à jour : {nv:.0f} € / mois")
        actif = _assistant_clients_actif()
        nv_actif = st.checkbox("Activer l'assistant pour les comptes clients", value=actif,
                               key="admin_assistant_clients")
        st.caption("⚠️ Les usages des clients consomment TA clé API. Chaque client est "
                   f"plafonné séparément (défaut {ASSISTANT_BUDGET_MOIS_EUR:.0f} €/mois).")
        if nv_actif != actif:
            _reglage_ecrire(_admin_owner(), "assistant_clients_actif", valeur="1" if nv_actif else "0")
            st.success("Assistant clients " + ("activé" if nv_actif else "désactivé"))

    def page_reglages():
        if est_admin:
            st.header("⚙️ Réglages avancés")
            o = st.tabs(["Mon entreprise", "Présentation", "Tarif horaire",
                         "Assistant IA", "Comptes clients"])
            with o[0]:
                ecran_identite()
            with o[1]:
                ecran_presentation()
            with o[2]:
                ecran_tarif_horaire()
            with o[3]:
                _reglages_assistant_admin()
            with o[4]:
                panneau_comptes(st)
        else:
            st.header("⚙️ Mes réglages")
            o = st.tabs(["Mon entreprise", "Présentation", "Tarif horaire", "Mot de passe"])
            with o[0]:
                ecran_identite(simple=True)
            with o[1]:
                ecran_presentation()
            with o[2]:
                ecran_tarif_horaire()
            with o[3]:
                panneau_comptes(st)

    # ---- ACCUEIL ----
    def page_accueil():
        st.header(f"🏠 {_texte(ent.get('raison_sociale')) or 'Bienvenue'}")
        if not _texte(ent.get("raison_sociale")):
            st.info("Première utilisation ? Commence par ta fiche entreprise : "
                    "elle apparaît en tête de chaque devis.")
            if st.button("🏢 Remplir Mon entreprise"):
                st.switch_page(p_reglages)

        en_cours = len(st.session_state.devis_lignes) if not st.session_state.get("nd_enregistre") else 0
        r1, r2, r3 = st.columns(3)
        libelle = f"🧾 Continuer mon devis ({en_cours} ligne(s))" if en_cours else "🧾 Nouveau devis"
        if r1.button(libelle, type="primary", width="stretch"):
            st.session_state["devis_mode"] = "creer"
            st.switch_page(p_devis_hub)
        if r2.button("📋 Reprendre un devis", width="stretch"):
            st.session_state["devis_mode"] = "liste"
            st.switch_page(p_devis_hub)
        if r3.button("📚 Mes prix", width="stretch"):
            st.switch_page(p_prix)

        devis = charger_devis()
        if devis.empty:
            st.caption("Aucun devis pour l'instant : clique sur « Nouveau devis » pour faire le premier.")
            return
        devis = devis.merge(charger_complements(), on="numero", how="left")
        devis["total_ttc"] = devis.apply(total_devis_ttc, axis=1)
        attente = devis[devis["statut"] == "En attente"]
        fac = charger_factures()
        impaye = sum(montants_facture(r)["net_a_payer"] for _, r in fac.iterrows()
                     if (_texte(r.get("statut_paiement")) or "À payer") == "À payer") \
            if not fac.empty else 0.0
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Devis en attente", len(attente))
        m2.metric("Montant en attente (TTC)", _eur(attente["total_ttc"].sum()))
        m3.metric("Devis acceptés", int((devis["statut"] == "Accepté").sum()))
        m4.metric("Factures à encaisser", _eur(impaye))

        st.subheader("Mes derniers devis")
        for _, r in devis.iloc[::-1].head(5).iterrows():
            c = st.columns([2, 3, 2, 2, 2, 1.5], vertical_alignment="center")
            c[0].markdown(f"**{r['numero']}**")
            c[1].write(_texte(r["client_nom"]) or "—")
            c[2].write(_texte(r["date_devis"]))
            c[3].write(_eur(r["total_ttc"]))
            c[4].write(_texte(r["statut"]))
            if c[5].button("Ouvrir", key=f"acc_ouvrir_{r['numero']}", width="stretch"):
                st.session_state["suivi_pdf_sel"] = r["numero"]
                st.session_state["devis_mode"] = "liste"
                st.switch_page(p_devis_hub)

    # ---- DEVIS (page unique : liste + création plein écran) ----
    def page_devis():
        if st.session_state.get("devis_mode") == "creer":
            if st.button("⟵ Retour à la liste des devis"):
                st.session_state["devis_mode"] = "liste"
                st.rerun()
            page_nouveau_devis()
            return
        if st.button("➕ Nouveau devis", type="primary"):
            st.session_state["devis_mode"] = "creer"
            st.rerun()
        page_mes_devis()

    # ---- MENU ----
    p_accueil = st.Page(page_accueil, title="Accueil", icon="🏠", url_path="accueil", default=True)
    p_devis_hub = st.Page(page_devis, title="Devis", icon="📋", url_path="devis")
    p_factures = st.Page(page_mes_factures, title="Mes factures", icon="🧾", url_path="mes-factures")
    p_clients = st.Page(page_clients, title="Mes clients", icon="👥", url_path="mes-clients")
    p_prix = st.Page(page_mes_prix, title="Mes prix", icon="📚", url_path="mes-prix")
    p_reglages = st.Page(page_reglages, icon="⚙️", url_path="reglages",
                         title="Réglages avancés" if est_admin else "Réglages")
    p_assistant = st.Page(page_assistant, title="Assistant (bêta)", icon="🤖", url_path="assistant")
    p_analyse = st.Page(page_analyse, title="Analyse", icon="📊", url_path="analyse")
    # Assistant : admin toujours ; clients seulement si l'admin l'a activé (consomme la clé API).
    devis_factures = ([p_devis_hub, p_assistant, p_factures] if _assistant_visible()
                      else [p_devis_hub, p_factures])
    menu = {"": [p_accueil],
            "Devis & factures": devis_factures,
            "Carnet": [p_clients, p_prix],
            "Réglages": [p_reglages]}
    if est_admin:
        menu["Admin"] = [p_analyse]
    page = st.navigation(menu)
    support = _texte(st.session_state.get("support_owner")) if est_admin else ""
    with st.sidebar:
        st.caption(f"Connecté : {st.session_state.get('user', '')}")
        if support:
            st.warning(f"🛟 Mode support\nCompte « {support} »")
            if st.button("⟵ Revenir à mon compte (admin)", width="stretch", type="primary"):
                st.session_state.pop("support_owner", None)
                _reinitialiser_devis()   # repart d'un devis vierge, numéro de ton compte
                st.session_state["flash"] = "Retour à ton compte admin."
                st.rerun()
        if est_admin:
            with st.expander("🗄️ Sauvegarde de la base"):
                st.caption("Télécharge tout (ouvrages, clients, devis, factures…) "
                           "dans un seul fichier Excel." + (" (du compte consulté)" if support else ""))
                st.download_button(
                    "💾 Télécharger la sauvegarde", sauvegarde_base_excel(),
                    f"sauvegarde_chiffrage_{_slug(_owner())}_{date.today().isoformat()}.xlsx",
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    width="stretch")
        if st.button("Se déconnecter", width="stretch"):
            st.session_state.clear()
            st.rerun()
    if support:
        st.warning(f"🛟 **Mode support** — tu consultes et modifies le compte « **{support}** ». "
                   "Tout ce que tu fais ici agit sur SON compte. Reviens à ton compte via la barre de gauche.")
    page.run()


if __name__ == "__main__":
    main()
