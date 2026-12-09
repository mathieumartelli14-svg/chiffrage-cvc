"""Non-régression du bug « _pick_ » (StreamlitValueAssignmentNotAllowedError).

Cause historique : _conserver_saisie() réécrivait TOUTES les clés nd_/f_ dans
session_state, y compris les clés de boutons de la galerie de modèles
(`*_pick_*`). Réécrire la valeur d'un bouton via session_state est interdit par
Streamlit -> crash au render suivant.

Ce test verrouille le correctif : aucune clé de bouton / composant ne doit être
réécrite, et les vrais champs de saisie, eux, doivent bien être reconduits.
"""


def test_conserver_saisie_ne_reecrit_pas_les_cles_de_boutons(mod, etat_enregistreur, monkeypatch):
    etat = etat_enregistreur({
        "nd_mef_pick_classique": False,   # bouton galerie -> interdit à la réécriture
        "nd_mef_pick_moderne": True,      # bouton galerie -> interdit
        "nd_mef_rich_ab12": "<p>x</p>",   # composant éditeur riche -> interdit
        "nd_client_sel": "Dupont",        # vrai champ -> à reconduire
        "f_client_nom": "Dupont",         # vrai champ -> à reconduire
        "nd_tva": 20.0,                   # vrai champ -> à reconduire
    })
    monkeypatch.setattr(mod.st, "session_state", etat)

    mod._conserver_saisie()

    interdites = [c for c in etat.ecritures
                  if "_pick_" in c or "_rich" in c or "_quill" in c]
    assert interdites == [], f"Clés de bouton/composant réécrites (bug _pick_) : {interdites}"

    # Les vrais champs de saisie doivent bien être reconduits (sinon on perd la saisie).
    assert "f_client_nom" in etat.ecritures
    assert "nd_tva" in etat.ecritures
    assert "nd_client_sel" in etat.ecritures
