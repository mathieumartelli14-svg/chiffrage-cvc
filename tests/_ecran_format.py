"""Rendu isolé de l'éditeur de mise en forme avec des lignes aux identifiants
dupliqués/vides, pour vérifier que le sélecteur est positionnel et ne plante pas.
"""
import sys
import pathlib

APP = pathlib.Path(__file__).resolve().parent.parent / "app"
sys.path.insert(0, str(APP))

import streamlit as st  # noqa: F401
import module_chiffrage as m

lignes = [("", "Ligne A"), ("", "Ligne B"), ("x", "Ligne C")]
m.editeur_mise_en_forme_ligne(lignes, "nd")
