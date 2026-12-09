"""Smoke test : l'application démarre et rend sa page d'accueil sans planter.

C'est le filet le plus large : la cliente a déjà subi des pages qui plantaient
au rendu (StreamlitValueAssignmentNotAllowedError). Ce test attrape cette
classe d'erreur au démarrage, côté admin ET côté client.

NB : la navigation entre écrans (st.navigation par fonctions) n'est pas
pilotable par AppTest. La couverture écran par écran sera le rôle de la
couche IA/navigateur (phase 2).
"""


def test_demarrage_admin(app):
    at = app(admin=True)
    at.run()
    # at.exception est une liste d'exceptions : vide = aucun crash.
    assert not at.exception, f"Crash au démarrage (admin) : {list(at.exception)}"


def test_demarrage_client(app):
    at = app(admin=False)
    at.run()
    assert not at.exception, f"Crash au démarrage (client) : {list(at.exception)}"
