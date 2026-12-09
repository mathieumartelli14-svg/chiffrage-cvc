"""Tests de la logique métier du devis (fonctions pures, sans base ni UI).

Élargit le filet : calcul des totaux, options hors total, mise en forme du texte
(gras/souligné) et validation des lignes saisies.
"""
import re

import pandas as pd


def test_calculer_totaux_simple(mod):
    lignes = [
        {"quantite": 2, "prix_unitaire": 100.0},
        {"quantite": 1, "prix_unitaire": 50.0},
    ]
    t = mod.calculer_totaux(lignes, marge_pct=0, tva_pct=20)
    assert round(t["sous_total_ht"], 2) == 250.0
    assert round(t["total_ht"], 2) == 250.0
    assert round(t["montant_tva"], 2) == 50.0
    assert round(t["total_ttc"], 2) == 300.0


def test_ligne_option_exclue_du_total(mod):
    lignes = [
        {"quantite": 1, "prix_unitaire": 100.0},
        {"quantite": 1, "prix_unitaire": 40.0, "option": True},
    ]
    t = mod.calculer_totaux(lignes, tva_pct=0)
    assert round(t["total_ht"], 2) == 100.0, "l'option ne doit pas compter dans le total"
    assert round(t["options_ht"], 2) == 40.0, "l'option doit être chiffrée à part"


def test_mise_en_forme_texte_roundtrip(mod):
    plain = "Pompe a chaleur"
    mots = list(re.finditer(r"\S+", plain))
    balise = mod._mots_vers_balise(plain, mots, {0}, set(), set())  # 1er mot en gras
    texte, carte = mod._carte_format(balise)
    assert texte == plain, "le texte brut doit être préservé"
    assert carte[0][0] is True, "le 1er caractère (mot en gras) doit être marqué gras"
    assert carte[-1][0] is False, "le dernier caractère ne doit pas être en gras"


def test_lignes_depuis_editeur_ignore_les_lignes_vides(mod):
    df = pd.DataFrame([
        {"ordre": 1, "groupe": "", "designation": "Radiateur", "unite": "u",
         "quantite": 1, "prix_unitaire": 100.0, "option": False},
        {"ordre": 2, "groupe": "", "designation": "", "unite": "",
         "quantite": None, "prix_unitaire": None, "option": False},  # vide -> ignorée
    ])
    lignes, erreurs = mod.lignes_depuis_editeur(df)
    assert erreurs == [], f"pas d'erreur attendue, obtenu : {erreurs}"
    assert len(lignes) == 1
    assert lignes[0]["designation"] == "Radiateur"


def test_lignes_depuis_editeur_detecte_quantite_negative(mod):
    df = pd.DataFrame([
        {"ordre": 1, "designation": "X", "unite": "u", "quantite": -1, "prix_unitaire": 10.0},
    ])
    lignes, erreurs = mod.lignes_depuis_editeur(df)
    assert erreurs, "une quantité négative doit produire une erreur"
