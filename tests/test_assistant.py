"""Tests des outils de l'assistant IA (copilote devis).

On teste l'EXÉCUTION des outils (ce que l'IA déclenche), pas l'appel à l'API :
ajout de ligne, récap, recherche. Le dialogue réel avec Claude se teste à part,
avec une vraie clé.
"""


class _SS(dict):
    """Faux st.session_state : accès attribut ET clé (comme Streamlit)."""

    def __getattr__(self, k):
        try:
            return self[k]
        except KeyError:
            raise AttributeError(k)

    def __setattr__(self, k, v):
        self[k] = v


def test_outils_bien_formes(mod):
    noms = [o["name"] for o in mod.OUTILS_ASSISTANT]
    assert noms == list(dict.fromkeys(noms)), "noms d'outils en double"
    for o in mod.OUTILS_ASSISTANT:
        assert "name" in o and "description" in o and "input_schema" in o


def test_ajouter_ligne_et_recap(mod, monkeypatch):
    monkeypatch.setattr(mod.st, "session_state", _SS())
    vide = mod._assistant_executer("recapituler_devis", {})
    assert vide["nb_lignes"] == 0
    assert vide["total_ht"] == 0.0

    r = mod._assistant_executer("ajouter_ligne", {
        "designation": "Radiateur acier 1000W", "unite": "u",
        "quantite": 3, "prix_unitaire": 120.0})
    assert r["ok"] is True

    lignes = mod.st.session_state["devis_lignes"]
    assert len(lignes) == 1
    assert lignes[0]["designation"] == "Radiateur acier 1000W"
    assert lignes[0]["quantite"] == 3
    assert isinstance(lignes[0]["_id"], str) and lignes[0]["_id"]

    recap = mod._assistant_executer("recapituler_devis", {})
    assert recap["nb_lignes"] == 1
    assert recap["total_ht"] == 360.0  # 3 x 120


def test_recherche_bibliotheque_ne_plante_pas(mod, monkeypatch):
    monkeypatch.setattr(mod.st, "session_state", _SS())
    res = mod._assistant_executer("rechercher_bibliotheque", {"terme": "radiateur"})
    assert "resultats" in res and isinstance(res["resultats"], list)


def test_outil_inconnu_renvoie_une_erreur(mod, monkeypatch):
    monkeypatch.setattr(mod.st, "session_state", _SS())
    assert "erreur" in mod._assistant_executer("nimporte_quoi", {})


def test_definir_client(mod, monkeypatch):
    monkeypatch.setattr(mod.st, "session_state", _SS())
    r = mod._assistant_executer("definir_client",
                                {"nom": "SCI Dupont", "adresse": "12 rue des Lilas, Aix"})
    assert r["ok"] is True
    assert mod.st.session_state["f_client_nom"] == "SCI Dupont"
    assert mod.st.session_state["f_client_adresse"] == "12 rue des Lilas, Aix"


def test_definir_options_tva_valide(mod, monkeypatch):
    monkeypatch.setattr(mod.st, "session_state", _SS())
    r = mod._assistant_executer("definir_options",
                                {"tva": 10.0, "marge": 15, "remise_type": "€", "remise_valeur": 50})
    assert r["ok"] is True
    assert mod.st.session_state["nd_tva"] == 10.0
    assert mod.st.session_state["nd_marge"] == 15
    assert mod.st.session_state["nd_remise_type"] == "€"
    assert mod.st.session_state["nd_remise_valeur"] == 50


def test_definir_options_tva_invalide(mod, monkeypatch):
    monkeypatch.setattr(mod.st, "session_state", _SS())
    r = mod._assistant_executer("definir_options", {"tva": 7.0})
    assert "erreur" in r
    assert "nd_tva" not in mod.st.session_state  # rien appliqué


def test_recap_donne_tva_et_ttc(mod, monkeypatch):
    ss = _SS()
    monkeypatch.setattr(mod.st, "session_state", ss)
    mod._assistant_executer("ajouter_ligne", {"designation": "X", "quantite": 1, "prix_unitaire": 100})
    ss["nd_tva"] = 20.0
    r = mod._assistant_executer("recapituler_devis", {})
    assert r["total_ht"] == 100.0
    assert r["montant_tva"] == 20.0
    assert r["total_ttc"] == 120.0


# ---- Contexte ÉDITION : les outils doivent viser le devis en cours d'édition ----

def _etat_edition(mod, lignes):
    df = mod._df_edition(lignes)
    return {"df": df, "version": 0, "jeton": "x", "rec": {}, "date_modif": "",
            "lignes_illisibles": False, "tva_hors_liste": False}


def test_ajouter_ligne_vise_le_devis_en_edition(mod, monkeypatch):
    ss = _SS()
    ss["ed_etat"] = _etat_edition(mod, [{"designation": "A", "unite": "u",
                                         "quantite": 1, "prix_unitaire": 10}])
    monkeypatch.setattr(mod.st, "session_state", ss)
    r = mod._assistant_executer("ajouter_ligne",
                                {"designation": "Ligne IA", "quantite": 2, "prix_unitaire": 50})
    assert r["contexte"] == "edition"
    assert "Ligne IA" in list(ss["ed_etat"]["df"]["designation"])
    # le NOUVEAU devis ne doit surtout pas avoir été touché
    assert not ss.get("devis_lignes")


def test_definir_options_en_edition_vise_les_cles_ed(mod, monkeypatch):
    ss = _SS()
    ss["ed_etat"] = _etat_edition(mod, [{"designation": "A", "unite": "u",
                                         "quantite": 1, "prix_unitaire": 10}])
    monkeypatch.setattr(mod.st, "session_state", ss)
    mod._assistant_executer("definir_options", {"tva": 10.0, "marge": 5})
    assert ss["ed_tva"] == 10.0 and ss["ed_marge"] == 5
    assert "nd_tva" not in ss  # pas le nouveau devis


def test_definir_client_en_edition_vise_ed_client_nom(mod, monkeypatch):
    ss = _SS()
    ss["ed_etat"] = _etat_edition(mod, [{"designation": "A", "unite": "u",
                                         "quantite": 1, "prix_unitaire": 10}])
    monkeypatch.setattr(mod.st, "session_state", ss)
    mod._assistant_executer("definir_client", {"nom": "Client Edit"})
    assert ss["ed_client_nom"] == "Client Edit"
    assert "f_client_nom" not in ss


# ---- Lecture de document / plan : transformation en bloc API ----

class _Fichier:
    def __init__(self, data, name, type_mime):
        self._data, self.name, self.type = data, name, type_mime

    def getvalue(self):
        return self._data


def test_bloc_document_pdf(mod):
    b = mod._bloc_document(_Fichier(b"%PDF-1.4 ...", "plan.pdf", "application/pdf"))
    assert b["type"] == "document"
    assert b["source"]["media_type"] == "application/pdf"
    assert b["source"]["type"] == "base64" and b["source"]["data"]


def test_bloc_document_image_png(mod):
    b = mod._bloc_document(_Fichier(b"\x89PNG\r\n", "plan.png", "image/png"))
    assert b["type"] == "image"
    assert b["source"]["media_type"] == "image/png"


def test_bloc_document_jpg_par_extension(mod):
    b = mod._bloc_document(_Fichier(b"\xff\xd8\xff", "photo.jpg", ""))
    assert b["type"] == "image"
    assert b["source"]["media_type"] == "image/jpeg"


# ---- Barre d'utilisation : calcul du coût ----

class _Usage:
    def __init__(self, i, o):
        self.input_tokens, self.output_tokens = i, o


def test_cout_appel_haiku(mod):
    c = mod._assistant_cout_appel("claude-haiku-5-5", _Usage(1_000_000, 1_000_000))
    assert round(c, 4) == 0.60  # 0.10 + 0.50


def test_cout_appel_sonnet(mod):
    c = mod._assistant_cout_appel("claude-sonnet-5-5", _Usage(500_000, 100_000))
    assert round(c, 4) == 2.0   # 0.5M*2 + 0.1M*10


# ---- Suppression / modification de ligne : proposition + validation ----

def test_recap_inclut_les_id(mod, monkeypatch):
    ss = _SS()
    monkeypatch.setattr(mod.st, "session_state", ss)
    mod._assistant_executer("ajouter_ligne", {"designation": "X", "quantite": 1, "prix_unitaire": 10})
    r = mod._assistant_executer("recapituler_devis", {})
    assert r["lignes"][0]["id"]


def test_supprimer_ligne_propose_sans_appliquer(mod, monkeypatch):
    ss = _SS()
    monkeypatch.setattr(mod.st, "session_state", ss)
    mod._assistant_executer("ajouter_ligne", {"designation": "X", "quantite": 1, "prix_unitaire": 10})
    lid = ss["devis_lignes"][0]["_id"]
    r = mod._assistant_executer("supprimer_ligne", {"id": lid})
    assert r.get("en_attente") is True
    assert len(ss["devis_lignes"]) == 1          # PAS encore supprimé
    assert len(ss["assistant_pending"]) == 1


def test_valider_suppression_applique(mod, monkeypatch):
    ss = _SS()
    monkeypatch.setattr(mod.st, "session_state", ss)
    mod._assistant_executer("ajouter_ligne", {"designation": "X", "quantite": 1, "prix_unitaire": 10})
    lid = ss["devis_lignes"][0]["_id"]
    mod._assistant_executer("supprimer_ligne", {"id": lid})
    assert mod._assistant_appliquer_pending(ss["assistant_pending"][0]) is True
    assert ss["devis_lignes"] == []


def test_modifier_ligne_propose_puis_applique(mod, monkeypatch):
    ss = _SS()
    monkeypatch.setattr(mod.st, "session_state", ss)
    mod._assistant_executer("ajouter_ligne", {"designation": "X", "quantite": 1, "prix_unitaire": 10})
    lid = ss["devis_lignes"][0]["_id"]
    r = mod._assistant_executer("modifier_ligne", {"id": lid, "quantite": 5})
    assert r.get("en_attente") is True
    assert ss["devis_lignes"][0]["quantite"] == 1   # pas encore appliqué
    mod._assistant_appliquer_pending(ss["assistant_pending"][0])
    assert ss["devis_lignes"][0]["quantite"] == 5


def test_supprimer_ligne_id_inconnu(mod, monkeypatch):
    ss = _SS()
    monkeypatch.setattr(mod.st, "session_state", ss)
    assert "erreur" in mod._assistant_executer("supprimer_ligne", {"id": "zzz"})


def test_suppression_en_edition_applique_sur_le_df(mod, monkeypatch):
    ss = _SS()
    ss["ed_etat"] = _etat_edition(mod, [
        {"_id": "idA", "designation": "A", "unite": "u", "quantite": 1, "prix_unitaire": 10},
        {"_id": "idB", "designation": "B", "unite": "u", "quantite": 1, "prix_unitaire": 10}])
    monkeypatch.setattr(mod.st, "session_state", ss)
    mod._assistant_executer("supprimer_ligne", {"id": "idA"})
    assert len(ss["assistant_pending"]) == 1
    mod._assistant_appliquer_pending(ss["assistant_pending"][0])
    ids = list(ss["ed_etat"]["df"]["_id"])
    assert "idA" not in ids and "idB" in ids


# ---- Devis complet depuis un document : lot proposé + validation ----

def test_proposer_lignes_stocke_un_lot_sans_appliquer(mod, monkeypatch):
    ss = _SS()
    monkeypatch.setattr(mod.st, "session_state", ss)
    r = mod._assistant_executer("proposer_lignes", {"lignes": [
        {"designation": "Radiateur", "unite": "u", "quantite": 3, "prix_unitaire": 120},
        {"designation": "Mise en service", "quantite": 1}]})
    assert r.get("en_attente") is True and r["nb"] == 2
    assert not ss.get("devis_lignes")                      # rien appliqué
    assert ss["assistant_pending"][0]["type"] == "ajout_lot"


def test_valider_lot_ajoute_toutes_les_lignes(mod, monkeypatch):
    ss = _SS()
    monkeypatch.setattr(mod.st, "session_state", ss)
    mod._assistant_executer("proposer_lignes", {"lignes": [
        {"designation": "A", "quantite": 1, "prix_unitaire": 10},
        {"designation": "B", "quantite": 2, "prix_unitaire": 20}]})
    mod._assistant_appliquer_pending(ss["assistant_pending"][0])
    assert [l["designation"] for l in ss["devis_lignes"]] == ["A", "B"]
    assert ss["devis_lignes"][1]["quantite"] == 2


def test_valider_lot_en_edition(mod, monkeypatch):
    ss = _SS()
    ss["ed_etat"] = _etat_edition(mod, [
        {"_id": "id0", "designation": "Existant", "unite": "u", "quantite": 1, "prix_unitaire": 5}])
    monkeypatch.setattr(mod.st, "session_state", ss)
    mod._assistant_executer("proposer_lignes", {"lignes": [
        {"designation": "Nouvelle", "quantite": 4, "prix_unitaire": 30}]})
    mod._assistant_appliquer_pending(ss["assistant_pending"][0])
    desigs = list(ss["ed_etat"]["df"]["designation"])
    assert "Existant" in desigs and "Nouvelle" in desigs


def test_tester_cle_sans_cle(mod, monkeypatch):
    monkeypatch.setattr(mod, "_assistant_cle_api", lambda: None)
    ok, msg = mod._assistant_tester_cle()
    assert ok is False
    assert "Aucune clé" in msg


def test_prix_biblio_match(mod):
    import pandas as pd
    biblio = pd.DataFrame([
        {"designation": "Radiateur 1000W", "unite": "u", "prix_fourniture": 120.0},
        {"designation": "Pose PAC air/eau", "unite": "u", "prix_fourniture": 800.0},
    ])
    assert mod._prix_biblio(biblio, "Radiateur 1000W") == 120.0      # exact
    assert mod._prix_biblio(biblio, "pose pac air/eau en applique") == 800.0  # inclusion
    assert mod._prix_biblio(biblio, "chose inconnue") == 0.0
    assert mod._prix_biblio(biblio, "") == 0.0


def test_cap_hist_borne_et_commence_par_user(mod):
    hist = []
    for i in range(30):
        hist.append({"role": "user", "content": f"q{i}"})
        hist.append({"role": "assistant", "content": f"r{i}"})
    out = mod._assistant_cap_hist(hist, 6)
    assert len(out) <= 6
    assert out[0]["role"] == "user"
    # commence par user même si on coupe au milieu d'un tour
    out2 = mod._assistant_cap_hist(hist, 5)
    assert out2[0]["role"] == "user"


def test_proposer_lignes_auto_prix(mod, monkeypatch):
    import pandas as pd
    monkeypatch.setattr(mod.st, "session_state", _SS())
    biblio = pd.DataFrame([{"designation": "Radiateur 1000W", "unite": "u", "prix_fourniture": 120.0}])
    monkeypatch.setattr(mod, "charger_bibliotheque", lambda: biblio)
    r = mod._assistant_executer("proposer_lignes", {"lignes": [
        {"designation": "Radiateur 1000W", "quantite": 3},
        {"designation": "Article inconnu", "quantite": 1}]})
    assert r["en_attente"] is True and r["nb"] == 2
    assert r["prix_auto"] == 1 and r["prix_a_completer"] == 1
    lot = mod.st.session_state["assistant_pending"][0]["lignes"]
    prix = {l["designation"]: l["prix_unitaire"] for l in lot}
    assert prix["Radiateur 1000W"] == 120.0
    assert prix["Article inconnu"] == 0.0
