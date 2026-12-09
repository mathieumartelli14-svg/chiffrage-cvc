"""Socle E2E : lance l'app Streamlit en local sur une base SQLite isolée,
et fournit une page Playwright déjà connectée.

Isolation totale : base jetable (CHIFFRAGE_DB_URL), identifiants de test dans un
secrets.toml temporaire. Jamais la prod.
"""
import os
import sys
import time
import socket
import tempfile
import subprocess
import pathlib
import shutil

import pytest

RACINE = pathlib.Path(__file__).resolve().parents[2]
CHEMIN_APP = str(RACINE / "app" / "module_chiffrage.py")

IDENT = "test"
MDP = "test"


def _port_libre() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _attendre_serveur(url: str, timeout: float = 60.0):
    import urllib.request
    fin = time.time() + timeout
    while time.time() < fin:
        try:
            urllib.request.urlopen(url, timeout=2)
            return True
        except Exception:
            time.sleep(0.5)
    return False


@pytest.fixture(scope="session")
def app_lancee():
    """Démarre l'app Streamlit (base SQLite jetable) et renvoie son URL."""
    travail = pathlib.Path(tempfile.mkdtemp(prefix="cvc_e2e_"))
    db = travail / "e2e.db"

    env = dict(os.environ)
    env["CHIFFRAGE_DB_URL"] = f"sqlite:///{db}"

    # secrets.toml de test (login) dans le cwd du serveur
    (travail / ".streamlit").mkdir(parents=True, exist_ok=True)
    (travail / ".streamlit" / "secrets.toml").write_text(
        f'APP_USER = "{IDENT}"\nAPP_PASSWORD = "{MDP}"\n', encoding="utf-8")

    # Pré-crée le schéma + quelques ouvrages de test (sous-processus isolé).
    seed = (
        "import module_chiffrage as m\n"
        "from sqlalchemy import text\n"
        "m.init_db()\n"
        "e = m.get_engine()\n"
        "rows = [\n"
        "  ('test','Chauffage','P001','Radiateur acier 1000W','u',120.0,1.5,1,45.0,False),\n"
        "  ('test','Plomberie','P002','Te souche galvanise 355/250','u',88.71,0.5,1,45.0,False),\n"
        "  ('test','Ventilation','P003','Bouche extraction autoreglable','u',22.0,0.4,1,45.0,False),\n"
        "]\n"
        "with e.begin() as c:\n"
        "  for r in rows:\n"
        "    c.execute(text('INSERT INTO ouvrages (owner,famille,code,designation,unite,"
        "prix_fourniture,temps_mo,nb_poseurs,taux_horaire,favori) VALUES "
        "(:a,:b,:cc,:d,:e,:f,:g,:h,:i,:j)'),"
        "{'a':r[0],'b':r[1],'cc':r[2],'d':r[3],'e':r[4],'f':r[5],'g':r[6],'h':r[7],'i':r[8],'j':r[9]})\n"
        "print('seed ok')\n"
    )
    senv = dict(env)
    senv["PYTHONPATH"] = str(RACINE / "app")
    r = subprocess.run([sys.executable, "-c", seed], cwd=str(travail),
                       env=senv, capture_output=True, text=True)
    assert "seed ok" in r.stdout, f"seed échoué : {r.stderr[-800:]}"

    port = _port_libre()
    proc = subprocess.Popen(
        [sys.executable, "-m", "streamlit", "run", CHEMIN_APP,
         "--server.port", str(port), "--server.headless", "true",
         "--server.address", "127.0.0.1", "--browser.gatherUsageStats", "false"],
        cwd=str(travail), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}"
    try:
        if not _attendre_serveur(url):
            raise RuntimeError("Le serveur Streamlit n'a pas démarré à temps.")
        yield url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        shutil.rmtree(travail, ignore_errors=True)


def attendre_rerun(page, pause: float = 0.3):
    """Attend la fin d'un rerun Streamlit, sans jamais bloquer longtemps.

    On n'attend la disparition de l'indicateur « running » QUE s'il est apparu
    (sinon on ne bloque pas 8 s pour rien à chaque étape).
    """
    page.wait_for_timeout(int(pause * 1000))
    try:
        page.wait_for_selector('[data-testid="stStatusWidget"]', state="visible", timeout=400)
        page.wait_for_selector('[data-testid="stStatusWidget"]', state="hidden", timeout=5000)
    except Exception:
        pass
    page.wait_for_timeout(120)


def sans_erreur(page) -> list:
    """Renvoie la liste des vraies exceptions Streamlit visibles (vide = OK).

    Strict : on ne flague QUE les plantages (stException / « encountered an error »),
    pas les messages de validation normaux de l'app (st.warning / st.error métier).
    """
    msgs = []
    for el in page.query_selector_all('[data-testid="stException"]'):
        txt = (el.text_content() or "").strip()
        if txt:
            msgs.append(txt[:300])
    # Bandeau générique Streamlit de crash (erreur masquée en prod).
    for el in page.query_selector_all('[data-testid="stAlert"]'):
        txt = (el.text_content() or "")
        if "encountered an error" in txt or "StreamlitValueAssignmentNotAllowedError" in txt \
                or "Traceback" in txt:
            msgs.append(txt.strip()[:300])
    return msgs


@pytest.fixture
def page_connectee(app_lancee, page):
    """Page Playwright authentifiée (login admin via l'UI)."""
    page.goto(app_lancee)
    page.get_by_label("Identifiant").fill(IDENT)
    page.get_by_label("Mot de passe").fill(MDP)
    page.get_by_role("button", name="Se connecter").click()
    attendre_rerun(page, 1.0)
    return page
