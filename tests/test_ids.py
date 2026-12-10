"""Garde-fou des identifiants de ligne (_id) : fabrique unique + garantie
d'unicité (liste et DataFrame), à chaque matérialisation des lignes.

Invariant vérifié : après passage par les helpers, aucun _id vide, aucun doublon.
"""
import pandas as pd


def _tous_uniques_non_vides(ids):
    return all(isinstance(i, str) and i for i in ids) and len(set(ids)) == len(ids)


def test_nouvel_id_unique_et_non_vide(mod):
    ids = {mod._nouvel_id() for _ in range(2000)}
    assert len(ids) == 2000           # pas de collision sur 2000 tirages
    assert all(isinstance(i, str) and len(i) >= 12 for i in ids)


def test_assurer_ids_uniques_liste(mod):
    lignes = [{"_id": "", "designation": "A"},
              {"_id": None, "designation": "B"},
              {"_id": "x", "designation": "C"},
              {"_id": "x", "designation": "D"},        # doublon
              {"designation": "E"}]                     # clé absente
    mod._assurer_ids_uniques(lignes)
    ids = [lg["_id"] for lg in lignes]
    assert _tous_uniques_non_vides(ids)
    # un _id déjà unique et non vu n'est pas changé inutilement
    assert lignes[2]["_id"] == "x"


def test_assurer_ids_uniques_df(mod):
    df = pd.DataFrame([{"_id": "", "designation": "A"},
                       {"_id": "y", "designation": "B"},
                       {"_id": "y", "designation": "C"}])   # doublon
    df = mod._assurer_ids_uniques_df(df)
    assert _tous_uniques_non_vides(df["_id"].tolist())
    # colonne _id absente : tout est généré
    df2 = mod._assurer_ids_uniques_df(pd.DataFrame([{"designation": "Z"}]))
    assert _tous_uniques_non_vides(df2["_id"].tolist())


def test_df_edition_garantit_ids_uniques(mod):
    # Lignes rechargées d'un ancien devis : pas d'_id (ou vides/dupliqués)
    lignes = [{"designation": "Ligne A", "quantite": 1, "prix_unitaire": 10},
              {"_id": "", "designation": "Ligne B", "quantite": 1, "prix_unitaire": 20},
              {"_id": "dup", "designation": "Ligne C", "quantite": 1, "prix_unitaire": 30},
              {"_id": "dup", "designation": "Ligne D", "quantite": 1, "prix_unitaire": 40}]
    df = mod._df_edition(lignes)
    assert _tous_uniques_non_vides(df["_id"].tolist())
    assert len(df) == 4
