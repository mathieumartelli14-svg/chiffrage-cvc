"""Crawler E2E : parcourt chaque écran dans un vrai navigateur et vérifie
qu'aucune bannière d'erreur Streamlit n'apparaît.

C'est LE test que l'outil natif ne pouvait pas faire : il couvre tous les
écrans via la vraie navigation, et attrape la classe de bug qu'a subie la
cliente (une page qui plante au rendu).
"""
import pytest

from conftest import attendre_rerun, sans_erreur

ECRANS = ["Accueil", "Devis", "Assistant", "Analyse", "Mes factures", "Mes clients", "Mes prix", "Réglages avancés"]


@pytest.mark.e2e
def test_login_reussi(page_connectee):
    page = page_connectee
    # Après login, l'identifiant ne doit plus être demandé.
    assert page.get_by_role("button", name="Se connecter").count() == 0, \
        "le login a échoué (bouton de connexion encore présent)"
    assert sans_erreur(page) == [], f"erreur après login : {sans_erreur(page)}"


@pytest.mark.e2e
def test_crawl_tous_les_ecrans_sans_erreur(page_connectee):
    page = page_connectee
    problemes = {}
    for nom in ECRANS:
        lien = page.get_by_role("link", name=nom)
        if lien.count() == 0:
            continue  # écran non présent pour ce rôle
        lien.first.click()
        attendre_rerun(page)
        erreurs = sans_erreur(page)
        if erreurs:
            problemes[nom] = erreurs
    assert not problemes, f"Écrans en erreur : {problemes}"
