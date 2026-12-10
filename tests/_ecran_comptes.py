"""Script de rendu isolé pour AppTest : affiche le panneau de gestion des
comptes (admin) avec un compte client existant, afin d'exercer le bloc
« Gérer un compte » (selectbox, radio, dates, boutons) hors navigation.
"""
import sys
import pathlib

APP = pathlib.Path(__file__).resolve().parent.parent / "app"
sys.path.insert(0, str(APP))

import streamlit as st
import module_chiffrage as m

m.init_db()
m.creer_utilisateur("cli_demo", "motdepasse1")

st.session_state["auth_ok"] = True
st.session_state["is_admin"] = True
st.session_state["user"] = "test"

m.panneau_comptes(st)
