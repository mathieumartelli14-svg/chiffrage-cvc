"""Tests du cycle de vie des comptes clients et de l'assistant par compte.

Couvre : suppression de compte, blocage à l'expiration dans authentifier,
et l'override assistant par client (_assistant_actif_client / _assistant_visible).
"""
import pathlib

from datetime import date, timedelta


class _SS(dict):
    def __getattr__(self, k):
        try:
            return self[k]
        except KeyError:
            raise AttributeError(k)

    def __setattr__(self, k, v):
        self[k] = v


def _prep(mod):
    mod.init_db()
    return mod


def test_supprimer_utilisateur(mod):
    _prep(mod)
    mod.creer_utilisateur("sup_a", "motdepasse1")
    assert "sup_a" in [u["identifiant"] for u in mod.lister_utilisateurs()]
    assert mod.supprimer_utilisateur("sup_a") is True
    assert "sup_a" not in [u["identifiant"] for u in mod.lister_utilisateurs()]
    # idempotent / identifiant vide
    assert mod.supprimer_utilisateur("") is False


def test_authentifier_bloque_apres_expiration(mod):
    _prep(mod)
    mod.creer_utilisateur("exp_user", "motdepasse1")
    # Sans expiration : connexion OK
    assert mod.authentifier("exp_user", "motdepasse1") is True
    # Expiration dans le passé : bloqué
    hier = (date.today() - timedelta(days=1)).isoformat()
    mod._reglage_ecrire("exp_user", "expiration", valeur=hier)
    assert mod.authentifier("exp_user", "motdepasse1") is False
    # Expiration dans le futur : à nouveau OK
    demain = (date.today() + timedelta(days=1)).isoformat()
    mod._reglage_ecrire("exp_user", "expiration", valeur=demain)
    assert mod.authentifier("exp_user", "motdepasse1") is True
    # Expiration vide : ignorée
    mod._reglage_ecrire("exp_user", "expiration", valeur="")
    assert mod.authentifier("exp_user", "motdepasse1") is True


def test_authentifier_bloque_si_suspendu(mod):
    _prep(mod)
    mod.creer_utilisateur("susp_user", "motdepasse1")
    mod.desactiver_utilisateur("susp_user", False)
    assert mod.authentifier("susp_user", "motdepasse1") is False
    mod.desactiver_utilisateur("susp_user", True)
    assert mod.authentifier("susp_user", "motdepasse1") is True


def test_assistant_actif_client_override(mod, monkeypatch):
    _prep(mod)
    mod.creer_utilisateur("assist_cli", "motdepasse1")
    # Non défini => None
    assert mod._assistant_actif_client("assist_cli") is None
    mod._reglage_ecrire("assist_cli", "assistant_actif", valeur="1")
    assert mod._assistant_actif_client("assist_cli") is True
    mod._reglage_ecrire("assist_cli", "assistant_actif", valeur="0")
    assert mod._assistant_actif_client("assist_cli") is False
    # Valeur vide => retombe sur global (None)
    mod._reglage_ecrire("assist_cli", "assistant_actif", valeur="")
    assert mod._assistant_actif_client("assist_cli") is None


def test_panneau_gerer_compte_rend_sans_erreur(mod):
    """Le bloc « Gérer un compte » (admin) se rend sans crash avec un client."""
    from streamlit.testing.v1 import AppTest
    script = str(pathlib.Path(__file__).resolve().parent / "_ecran_comptes.py")
    at = AppTest.from_file(script, default_timeout=60)
    at.run()
    assert not at.exception, f"Crash au rendu de la gestion des comptes : {list(at.exception)}"
    # Le selectbox de gestion doit exister (preuve que le bloc s'est exécuté).
    cles = [sb.key for sb in at.selectbox]
    assert "adm_gerer" in cles, f"selectbox 'adm_gerer' absent ; présents : {cles}"


def test_assistant_visible_respecte_override(mod, monkeypatch):
    _prep(mod)
    ss = _SS()
    ss["is_admin"] = False
    ss["user"] = "vis_cli"
    monkeypatch.setattr(mod.st, "session_state", ss)
    monkeypatch.setattr(mod, "_owner", lambda: "vis_cli")
    # Global désactivé par défaut + pas d'override => invisible
    monkeypatch.setattr(mod, "_assistant_clients_actif", lambda: False)
    mod._reglage_ecrire("vis_cli", "assistant_actif", valeur="")
    assert mod._assistant_visible() is False
    # Override activé pour ce client => visible même si global off
    mod._reglage_ecrire("vis_cli", "assistant_actif", valeur="1")
    assert mod._assistant_visible() is True
    # Override désactivé => invisible même si global on
    monkeypatch.setattr(mod, "_assistant_clients_actif", lambda: True)
    mod._reglage_ecrire("vis_cli", "assistant_actif", valeur="0")
    assert mod._assistant_visible() is False
