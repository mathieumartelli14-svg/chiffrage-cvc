"""E2E du parcours « nouveau devis » — reproduit, dans un vrai navigateur, le
chemin qui déclenchait le bug `_pick_` (galerie de modèles + rerun).

C'est la régression que l'outil natif ne pouvait pas couvrir : elle exerce
l'enchaînement réel d'actions à travers l'UI.
"""
import pytest

from conftest import attendre_rerun, sans_erreur


@pytest.mark.e2e
def test_nouveau_devis_personnaliser_mise_en_forme_sans_crash(page_connectee):
    page = page_connectee

    page.get_by_role("link", name="Devis").click()
    attendre_rerun(page)
    page.get_by_role("button", name="Nouveau devis").first.click()
    attendre_rerun(page)

    page.get_by_label("Nom du client").fill("Client Test E2E")
    attendre_rerun(page)

    # La présentation (galerie) est dans l'expander « ⚙️ Options » (replié) : on l'ouvre.
    page.get_by_text("Options : TVA, marge, remise, main-d'œuvre, présentation").first.click()
    attendre_rerun(page)

    # Coche « Personnaliser la mise en forme » -> la galerie de modèles
    # (boutons *_pick_*) s'affiche : c'est elle qui créait les clés piégées.
    lbl = page.locator('[data-testid="stCheckbox"]').filter(
        has_text="Personnaliser la mise en forme pour ce devis").locator("label")
    lbl.scroll_into_view_if_needed()
    lbl.click(force=True)
    attendre_rerun(page)
    assert sans_erreur(page) == [], f"erreur à l'affichage de la galerie : {sans_erreur(page)}"

    # Force un nouveau rerun : AVANT le fix, _conserver_saisie réécrivait les clés
    # des boutons de la galerie -> StreamlitValueAssignmentNotAllowedError ici.
    page.get_by_label("Nom du client").fill("Client Test E2E 2")
    attendre_rerun(page)
    assert sans_erreur(page) == [], f"bug _pick_ reproduit (crash au rerun) : {sans_erreur(page)}"
