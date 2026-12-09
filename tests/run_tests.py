#!/usr/bin/env python3
"""Contrat de l'agent de test : lancer_tests() -> rapport structuré.

Point d'entrée unique, découplé : utilisable en CLI, en CI, ou plus tard appelé
par l'orchestrateur (« lance les tests sur le chiffrage et dis-moi ce qui casse »).
Il n'importe PAS l'app : il lance pytest en sous-processus et renvoie un rapport.

Usage :
    python tests/run_tests.py            # lance tout, écrit les rapports
    from tests.run_tests import lancer_tests
    rapport = lancer_tests()             # -> dict structuré
"""
import json
import subprocess
import sys
import datetime
import pathlib
import xml.etree.ElementTree as ET

RACINE = pathlib.Path(__file__).resolve().parent.parent


def lancer_tests(perimetre: str = "tests") -> dict:
    """Lance la suite et renvoie un rapport structuré.

    Retour : {ok, total, reussis, echecs, erreurs, ignores, details:[...],
              markdown, horodatage}.
    Écrit aussi rapport_tests.md et rapport_tests.json à la racine du repo.
    """
    xml = RACINE / "rapport_tests.xml"
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", str(RACINE / perimetre),
         "-q", f"--junitxml={xml}"],
        cwd=str(RACINE), capture_output=True, text=True,
    )
    rapport = _parser(xml, proc)

    (RACINE / "rapport_tests.md").write_text(rapport["markdown"], encoding="utf-8")
    (RACINE / "rapport_tests.json").write_text(
        json.dumps({k: v for k, v in rapport.items() if k != "markdown"},
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return rapport


def _parser(xml: pathlib.Path, proc) -> dict:
    total = echecs = erreurs = ignores = 0
    details = []
    if xml.exists():
        root = ET.parse(xml).getroot()
        suites = root.findall(".//testsuite") or [root]
        for s in suites:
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
    horodatage = datetime.datetime.now().isoformat(timespec="seconds")

    return {
        "ok": ok,
        "total": total,
        "reussis": reussis,
        "echecs": echecs,
        "erreurs": erreurs,
        "ignores": ignores,
        "details": details,
        "horodatage": horodatage,
        "markdown": _markdown(ok, total, reussis, echecs, erreurs, ignores, details, horodatage),
    }


def _markdown(ok, total, reussis, echecs, erreurs, ignores, details, horodatage) -> str:
    etat = "✅ TOUT PASSE" if ok else "❌ DES TESTS ÉCHOUENT"
    lignes = [
        f"# Rapport de test — chiffrage-cvc",
        f"_{horodatage}_",
        "",
        f"**{etat}**",
        "",
        f"- Total : {total}",
        f"- Réussis : {reussis}",
        f"- Échecs : {echecs}",
        f"- Erreurs : {erreurs}",
        f"- Ignorés : {ignores}",
    ]
    if details:
        lignes += ["", "## À corriger (le plus grave d'abord)", ""]
        # erreurs (crash) avant échecs (assertion)
        for d in sorted(details, key=lambda x: 0 if x["type"] == "error" else 1):
            etiq = "💥 ERREUR" if d["type"] == "error" else "🔴 ÉCHEC"
            lignes.append(f"- {etiq} — `{d['test']}`")
            if d["message"]:
                lignes.append(f"  - {d['message']}")
    else:
        lignes += ["", "Aucun problème détecté. 🎉"]
    return "\n".join(lignes) + "\n"


if __name__ == "__main__":
    r = lancer_tests()
    print(r["markdown"])
    sys.exit(0 if r["ok"] else 1)
