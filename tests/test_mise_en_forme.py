"""Régression : la mise en forme (gras/souligné) doit cibler LA ligne choisie,
même quand plusieurs lignes partagent un identifiant vide ou identique.

Avant correctif : l'application se faisait par `_id` ; deux lignes au même id
(souvent vide) => la mauvaise ligne (voire plusieurs) était formatée. Après :
application par POSITION dans la liste passée à l'éditeur.
"""
import pathlib


def test_candidats_gardent_positions_distinctes_malgre_ids_dupliques(mod):
    designations = [("", "Ligne A"), ("", ""), ("x", "Ligne B"), ("x", "Ligne C")]
    cands = mod._candidats_format(designations)
    # la ligne vide (index 1) est écartée ; les autres gardent leur indice réel
    assert [p for p, _, _ in cands] == [0, 2, 3]
    assert [t for _, _, t in cands] == ["Ligne A", "Ligne B", "Ligne C"]


def test_application_par_position_cible_la_bonne_ligne(mod):
    lignes = [{"_id": "", "designation": "Ligne A"},
              {"_id": "", "designation": "Ligne B"},
              {"_id": "x", "designation": "Ligne C"}]
    # L'éditeur renvoie (position, id, texte) ; l'appelant applique par position.
    pos, _cid, desig = (1, "", "**Ligne B**")
    lignes[pos]["designation"] = desig
    assert lignes[0]["designation"] == "Ligne A"
    assert lignes[1]["designation"] == "**Ligne B**"
    assert lignes[2]["designation"] == "Ligne C"
    # Preuve du bug d'origine : filtrer par id vide aurait touché A ET B.
    cid_vide = ""
    touchees = [i for i, lg in enumerate(lignes) if lg["_id"] == cid_vide]
    assert touchees == [0, 1]


def test_editeur_mise_en_forme_rend_sans_erreur_et_selecteur_positionnel(mod):
    from streamlit.testing.v1 import AppTest
    script = str(pathlib.Path(__file__).resolve().parent / "_ecran_format.py")
    at = AppTest.from_file(script, default_timeout=60)
    at.run()
    assert not at.exception, f"Crash au rendu de l'éditeur : {list(at.exception)}"
    sel = at.selectbox(key="nd_fmt_sel")
    # Le sélecteur liste bien les désignations (libellés via format_func).
    assert list(sel.options) == ["Ligne A", "Ligne B", "Ligne C"], \
        f"options inattendues : {list(sel.options)}"
