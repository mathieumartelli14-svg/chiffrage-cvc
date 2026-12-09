"""Moteur d'exploration autonome de l'app, à cerveau branchable.

Le moteur lit l'état de la page (éléments actionnables + présence d'un plantage),
demande une action au « cerveau », l'exécute, et recommence. Dès qu'une exception
Streamlit apparaît, il enregistre un bug AVEC le parcours qui y a mené (repro).

Deux cerveaux :
  - cerveau_monkey : heuristique, gratuit (zéro token), reproductible (seed).
  - cerveau_ia     : Claude pilote (voir cerveau_ia.py), opt-in, plafonné.

Découplé : explorer(...) renvoie un rapport structuré, appelable par la CI,
en CLI, ou plus tard par l'orchestrateur.
"""
import random

from conftest import attendre_rerun, sans_erreur

ECRANS = ["Accueil", "Devis", "Mes factures", "Mes clients", "Mes prix", "Mon entreprise"]


# ---------------------------------------------------------------- lecture d'état
def lire_etat(page) -> dict:
    """État compact de la page : éléments actionnables + erreurs éventuelles."""
    elements = []

    def ajoute(action, role, loc, limite=30):
        try:
            items = loc.all()[:limite]
        except Exception:
            return
        for el in items:
            try:
                nom = (el.get_attribute("aria-label") or el.inner_text() or "").strip()
            except Exception:
                nom = ""
            nom = " ".join(nom.split())[:60]
            if nom and "déconnect" not in nom.lower() and "deconnect" not in nom.lower():
                elements.append({"action": action, "role": role, "label": nom})

    ajoute("naviguer", "link", page.get_by_role("link"))
    ajoute("cliquer", "button", page.get_by_role("button"))
    ajoute("onglet", "tab", page.get_by_role("tab"))
    ajoute("remplir", "textbox", page.get_by_role("textbox"))
    ajoute("nombre", "spinbutton", page.get_by_role("spinbutton"))
    try:
        for el in page.locator('[data-testid="stCheckbox"]').all()[:20]:
            nom = " ".join((el.inner_text() or "").split())[:60]
            if nom:
                elements.append({"action": "cocher", "role": "checkbox", "label": nom})
    except Exception:
        pass

    vus, uniq = set(), []
    for e in elements:
        cle = (e["action"], e["label"])
        if cle not in vus:
            vus.add(cle)
            e = dict(e)
            e["i"] = len(uniq)
            uniq.append(e)
    return {"url": page.url, "erreurs": sans_erreur(page), "elements": uniq}


# ------------------------------------------------------------- exécution d'action
def executer(page, element, valeur=None):
    """Exécute une action sur la page. Lève si l'élément est introuvable."""
    a, nom = element["action"], element["label"]
    if a == "naviguer":
        page.get_by_role("link", name=nom).first.click()
    elif a == "cliquer":
        page.get_by_role("button", name=nom).first.click()
    elif a == "onglet":
        page.get_by_role("tab", name=nom).first.click()
    elif a == "remplir":
        page.get_by_label(nom).first.fill(str(valeur if valeur is not None else "Test exploration"))
    elif a == "nombre":
        page.get_by_label(nom).first.fill(str(valeur if valeur is not None else 5))
    elif a == "cocher":
        (page.locator('[data-testid="stCheckbox"]').filter(has_text=nom)
         .locator("label").first.click(force=True))
    attendre_rerun(page)


# ------------------------------------------------------------------- cerveau monkey
def cerveau_monkey(seed: int = 0):
    """Cerveau heuristique : privilégie les éléments peu explorés, au hasard pondéré."""
    rng = random.Random(seed)
    vus = {}

    def choisir(etat, historique):
        els = etat["elements"]
        if not els:
            return None
        poids = [1.0 / (1 + vus.get((e["action"], e["label"]), 0)) for e in els]
        e = rng.choices(els, weights=poids)[0]
        vus[(e["action"], e["label"])] = vus.get((e["action"], e["label"]), 0) + 1
        val = None
        if e["action"] == "remplir":
            val = rng.choice(["Client Test", "Devis exploration", "Ligne ABC 123", ""])
        elif e["action"] == "nombre":
            val = rng.choice([0, 1, 5, 20, 100])
        return (e, val)

    return choisir


# ----------------------------------------------------------------------- moteur
def explorer(page, cerveau, max_etapes: int = 40, timeout_action_ms: int = 4000) -> dict:
    """Pilote l'app via `cerveau` pendant max_etapes, et renvoie les bugs trouvés.

    timeout_action_ms : une action qui vise un élément non-actionnable échoue vite
    (sinon Playwright attendrait 30 s par défaut et l'exploration traînerait).
    """
    page.set_default_timeout(timeout_action_ms)
    bugs, parcours = [], []

    def noter_si_erreur(etape, etat):
        if etat["erreurs"]:
            bugs.append({"etape": etape, "messages": etat["erreurs"],
                         "parcours": list(parcours)})
            return True
        return False

    for etape in range(max_etapes):
        etat = lire_etat(page)
        if noter_si_erreur(etape, etat):
            parcours.clear()
            try:
                page.get_by_role("link", name="Accueil").first.click()
                attendre_rerun(page)
            except Exception:
                pass
            continue

        choix = cerveau(etat, parcours)
        if not choix:
            break
        element, valeur = choix
        parcours.append({"action": element["action"], "label": element["label"], "valeur": valeur})
        del parcours[:-10]
        try:
            executer(page, element, valeur)
        except Exception as ex:
            parcours[-1]["action_impossible"] = str(ex)[:120]

    etat = lire_etat(page)
    noter_si_erreur(max_etapes, etat)

    # dédoublonne les bugs par message
    uniques, vus = [], set()
    for b in bugs:
        cle = tuple(b["messages"])
        if cle not in vus:
            vus.add(cle)
            uniques.append(b)
    return {"etapes": max_etapes, "bugs": uniques, "nb_bugs": len(uniques)}
