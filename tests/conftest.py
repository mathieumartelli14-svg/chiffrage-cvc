"""Socle du harnais de test de chiffrage-cvc.

Isolation totale : les tests tournent contre une base SQLite jetable
(variable d'environnement CHIFFRAGE_DB_URL). JAMAIS la base de prod
(Postgres via st.secrets). Le login est simulé en session (auth_ok=True),
donc aucun vrai identifiant n'est nécessaire.
"""
import os
import sys
import tempfile
import pathlib

import pytest

RACINE = pathlib.Path(__file__).resolve().parent.parent
APP = RACINE / "app"
sys.path.insert(0, str(APP))

# --- Base de test jetable : posée AVANT tout import du module applicatif ---
_DOSSIER_DB = pathlib.Path(tempfile.mkdtemp(prefix="cvc_test_"))
os.environ["CHIFFRAGE_DB_URL"] = f"sqlite:///{_DOSSIER_DB / 'test.db'}"

CHEMIN_APP = str(APP / "module_chiffrage.py")


@pytest.fixture(scope="session")
def mod():
    """Le module applicatif, importé comme librairie (main() n'est pas appelé)."""
    import module_chiffrage as m
    return m


class EtatEnregistreur(dict):
    """Faux st.session_state qui note chaque écriture (tests unitaires)."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.ecritures = []

    def __setitem__(self, cle, val):
        self.ecritures.append(cle)
        super().__setitem__(cle, val)


@pytest.fixture
def etat_enregistreur():
    return EtatEnregistreur


def _app_authentifie(admin=True):
    """Construit un AppTest déjà « connecté » (login contourné)."""
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file(CHEMIN_APP, default_timeout=90)
    at.secrets["APP_USER"] = "test"
    at.secrets["APP_PASSWORD"] = "x"
    at.session_state["auth_ok"] = True
    at.session_state["is_admin"] = admin
    at.session_state["user"] = "test" if admin else "client_test"
    return at


@pytest.fixture
def app():
    """Fabrique d'AppTest authentifié : app(admin=True|False)."""
    return _app_authentifie
