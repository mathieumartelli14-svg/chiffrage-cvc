#!/usr/bin/env python3
"""Contrat de l'agent de test : rapport structuré, découplé, orchestrateur-ready.

Deux niveaux :
  - unitaire / logique + smoke  (rapide, pas de navigateur)      -> lancer_tests()
  - E2E navigateur (Playwright, parcourt la vraie UI)            -> lancer_e2e()

Usage CLI :
    python tests/run_tests.py            # unitaires (défaut)
    python tests/run_tests.py --e2e      # E2E navigateur
    python tests/run_tests.py --tout     # les deux

En Python :
    from tests.run_tests import lancer_tests, lancer_e2e
    rapport = lancer_tests()   # -> dict structuré
"""
import json
import subprocess
import sys
import datetime
import pathlib
import xml.etree.ElementTree as ET

RACINE = pathlib.Path(__file__).resolve().parent.parent


def _run(perimetre, marqueur, nom):
    xml = RACINE / f"{nom}.xml"
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", str(RACINE / perimetre),
         "-q", "-m", marqueur, f"--junitxml={xml}", "-o", "addopts="],
        cwd=str(RACINE), capture_output=True, text=True,
    )
    rapport = _parser(xml, proc, nom)
    (RACINE / f"{nom}.md").write_text(rapport["markdown"], encoding="utf-8")
    (RACINE / f"{nom}.json").write_text(
        json.dumps({k: v for k, v in rapport.items() if k != "markdown"},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    return rapport


def lancer_tests(perimetre: str = "tests", marqueur: str = "not e2e") -> dict:
    """Suite unitaire + logique + smoke (sans navigateur)."""
    return _run(perimetre, marqueur, "rapport_tests")


def lancer_e2e(perimetre: str = "tests/e2e", marqueur: str = "e2e") -> dict:
    """Suite E2E navigateur (nécessite Playwright + chromium installés)."""
    return _run(perimetre, marqueur, "rapport_e2e")


def _parser(xml, proc, nom) -> dict:
    total = echecs = erreurs = ignores = 0
    details = []
    if xml.exists():
        root = ET.parse(xml).getroot()
        for s in (root.findall(".//testsuite") or [root]):
            total += int(s.get("tests", 0) or 0)
            echecs += int(s.get("failures", 0) or 0)
            erreurs += int(s.get("errors", 0) or 0)
            ignores += int(s.get("skipped", 0) or 0)
            for tc in s.findall("testcase"):
                for tag in ("failure", "error"):
                    el = tc.find(tag)
                    if el is not None:
                        details.append({
                            "test": f'{tc.get("classname", "")}::{tc.get("name")}',
                            "type": tag,
                            "message": (el.get("message") or "").strip()[:400],
                        })
    reussis = total - echecs - erreurs - ignores
    ok = proc.returncode == 0
    horo = datetime.datetime.now().isoformat(timespec="seconds")
    return {
        "suite": nom, "ok": ok, "total": total, "reussis": reussis,
        "echecs": echecs, "erreurs": erreurs, "ignores": ignores,
        "details": details, "horodatage": horo,
        "markdown": _markdown(nom, ok, total, reussis, echecs, erreurs, ignores, details, horo),
    }


def _markdown(nom, ok, total, reussis, echecs, erreurs, ignores, details, horo) -> str:
    etat = "✅ TOUT PASSE" if ok else "❌ DES TESTS ÉCHOUENT"
    lignes = [f"# Rapport de test — chiffrage-cvc ({nom})", f"_{horo}_", "",
              f"**{etat}**", "",
              f"- Total : {total}", f"- Réussis : {reussis}", f"- Échecs : {echecs}",
              f"- Erreurs : {erreurs}", f"- Ignorés : {ignores}"]
    if details:
        lignes += ["", "## À corriger (le plus grave d'abord)", ""]
        for d in sorted(details, key=lambda x: 0 if x["type"] == "error" else 1):
            etiq = "💥 ERREUR" if d["type"] == "error" else "🔴 ÉCHEC"
            lignes.append(f"- {etiq} — `{d['test']}`")
            if d["message"]:
                lignes.append(f"  - {d['message']}")
    else:
        lignes += ["", "Aucun problème détecté. 🎉"]
    return "\n".join(lignes) + "\n"


if __name__ == "__main__":
    args = sys.argv[1:]
    rapports = []
    if "--e2e" in args:
        rapports = [lancer_e2e()]
    elif "--tout" in args:
        rapports = [lancer_tests(), lancer_e2e()]
    else:
        rapports = [lancer_tests()]
    for r in rapports:
        print(r["markdown"])
    sys.exit(0 if all(r["ok"] for r in rapports) else 1)
