"""Explorateur « monkey » : pilote l'app au hasard (pondéré) pour débusquer des
plantages, sans aucun coût de tokens. Seed fixe = reproductible.

Sert de fuzzer de non-régression : si une séquence d'actions fait planter l'app,
ce test tourne au rouge avec le parcours exact qui mène au bug.
"""
import pytest

from explorer import explorer, cerveau_monkey


@pytest.mark.e2e
def test_exploration_monkey_sans_crash(page_connectee):
    page = page_connectee
    rapport = explorer(page, cerveau_monkey(seed=1), max_etapes=15)
    assert rapport["nb_bugs"] == 0, (
        f"{rapport['nb_bugs']} plantage(s) trouvé(s) par l'exploration :\n"
        + "\n".join(f"- {b['messages']} | parcours: {b['parcours']}" for b in rapport["bugs"])
    )
