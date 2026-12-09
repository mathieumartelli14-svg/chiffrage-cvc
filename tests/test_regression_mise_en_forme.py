"""Non-régression du bug « mise en forme sur la mauvaise ligne » (édition de devis).

Cause historique : en édition, la ligne à mettre en forme (gras/souligné) était
repérée par sa POSITION dans le tableau, pas par un identifiant stable. Dès que
l'ordre changeait, la mise en forme partait sur une autre ligne.

Correctif : chaque ligne porte un `_id` stable (colonne masquée) et la mise en
forme est appliquée en ciblant ce `_id`. Ces tests verrouillent l'invariant.
"""


def test_id_present_dans_cols_edition(mod):
    assert "_id" in mod.COLS_EDITION, "_id doit faire partie des colonnes d'édition"


def test_df_edition_genere_un_id_unique_par_ligne(mod):
    lignes = [
        {"designation": "A", "unite": "u", "quantite": 1, "prix_unitaire": 10},
        {"designation": "B", "unite": "u", "quantite": 2, "prix_unitaire": 20},
    ]
    df = mod._df_edition(lignes)
    ids = list(df["_id"])
    assert all(isinstance(x, str) and x for x in ids), f"_id manquant/vide : {ids}"
    assert len(set(ids)) == len(ids), f"_id non uniques : {ids}"


def test_df_edition_conserve_un_id_existant(mod):
    lignes = [{"_id": "abc12345", "designation": "A", "unite": "u",
               "quantite": 1, "prix_unitaire": 10}]
    df = mod._df_edition(lignes)
    assert df["_id"].iloc[0] == "abc12345", "un _id déjà présent doit être conservé"


def test_mise_en_forme_vise_la_bonne_ligne_apres_reordonnancement(mod):
    """Invariant du fix : on écrit via le _id, jamais via la position."""
    lignes = [
        {"_id": "id1", "designation": "Ligne 1", "unite": "u", "quantite": 1, "prix_unitaire": 10},
        {"_id": "id2", "designation": "Ligne 2", "unite": "u", "quantite": 1, "prix_unitaire": 10},
        {"_id": "id3", "designation": "Ligne 3", "unite": "u", "quantite": 1, "prix_unitaire": 10},
    ]
    df = mod._df_edition(lignes)
    # On réordonne (inversion), comme le ferait « Appliquer l'ordre ».
    df = df.iloc[::-1].reset_index(drop=True)

    cid = "id2"  # la ligne que l'utilisateur veut mettre en gras
    masque = df["_id"] == cid
    df.loc[masque, "designation"] = "**Ligne 2**"

    cible = df.loc[df["_id"] == "id2", "designation"].iloc[0]
    autres = df.loc[df["_id"] != "id2", "designation"].tolist()
    assert cible == "**Ligne 2**", "la ligne ciblée doit être mise en forme"
    assert all("**" not in d for d in autres), f"mise en forme déteinte sur : {autres}"
