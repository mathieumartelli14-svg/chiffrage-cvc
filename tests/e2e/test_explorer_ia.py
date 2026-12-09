"""Exploration pilotée par l'IA (Claude). Opt-in : skip sans ANTHROPIC_API_KEY,
donc jamais exécutée en CI (pas de coût de tokens involontaire).

Lancement manuel :
    set ANTHROPIC_API_KEY=sk-...        (Windows)
    set EXPLORER_ETAPES=20              (optionnel, défaut 20)
    pytest tests/e2e/test_explorer_ia.py -m e2e -s

Un plantage trouvé -> test rouge + parcours exact écrit dans rapport_exploration_ia.json.
"""
import os
import json
import pathlib

import pytest

from explorer import explorer
from cerveau_ia import cerveau_ia


@pytest.mark.e2e
@pytest.mark.skipif(not os.environ.get("ANTHROPIC_API_KEY"),
                    reason="ANTHROPIC_API_KEY absente : exploration IA désactivée")
def test_exploration_ia(page_connectee):
    etapes = int(os.environ.get("EXPLORER_ETAPES", "20"))
    rapport = explorer(page_connectee, cerveau_ia(), max_etapes=etapes)

    pathlib.Path("rapport_exploration_ia.json").write_text(
        json.dumps(rapport, ensure_ascii=False, indent=2), encoding="utf-8")

    assert rapport["nb_bugs"] == 0, (
        f"L'exploration IA a trouvé {rapport['nb_bugs']} plantage(s) :\n"
        + "\n".join(f"- {b['messages']} | parcours: {b['parcours']}" for b in rapport["bugs"])
    )
