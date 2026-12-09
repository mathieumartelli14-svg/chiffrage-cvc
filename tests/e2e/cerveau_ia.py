"""Cerveau IA : Claude pilote l'exploration (opt-in, plafonné).

Branché sur le même moteur que le monkey (explorer.py). À chaque étape, on envoie
à Claude un état COMPACT (éléments numérotés + dernières actions) et il choisit UNE
action via un outil. Appel court et sans transcript cumulatif -> coût borné par étape.

Garde-fous :
  - modèle par défaut = Haiku 5.5 (le moins cher) ;
  - le nombre d'étapes (max_etapes du moteur) borne le nombre d'appels modèle ;
  - max_tokens de sortie plafonné ;
  - skip automatique si ANTHROPIC_API_KEY est absente.
"""
import os
import json

MODELE_DEFAUT = "claude-haiku-5-5"

SYSTEME = (
    "Tu testes une application web de devis CVC en la pilotant comme un utilisateur. "
    "À chaque étape on te donne l'état de la page (éléments actionnables numérotés) et "
    "tes dernières actions. Choisis UNE action pour explorer intelligemment : privilégie "
    "des parcours cohérents et NOUVEAUX (créer un devis, remplir le client, ajouter une "
    "ligne, personnaliser la mise en forme, réordonner, changer d'écran) plutôt que de "
    "répéter la même action. Le but est de déclencher d'éventuels plantages. Réponds "
    "uniquement via l'outil `agir`."
)

OUTIL = {
    "name": "agir",
    "description": "Exécuter une action dans l'app.",
    "input_schema": {
        "type": "object",
        "properties": {
            "index": {"type": "integer", "description": "index de l'élément à actionner"},
            "valeur": {"type": "string", "description": "texte ou nombre pour un champ (optionnel)"},
            "raison": {"type": "string", "description": "en une phrase, pourquoi cette action"},
        },
        "required": ["index"],
    },
}


def cerveau_ia(model: str = None, api_key: str = None, max_tokens: int = 300):
    """Renvoie une fonction choisir(etat, historique) -> (element, valeur) pilotée par Claude."""
    import anthropic  # import tardif : pas requis tant qu'on n'utilise pas ce cerveau
    client = anthropic.Anthropic(api_key=api_key or os.environ.get("ANTHROPIC_API_KEY"))
    modele = model or os.environ.get("EXPLORER_MODELE", MODELE_DEFAUT)

    def choisir(etat, historique):
        els = etat["elements"]
        if not els:
            return None
        apercu = [{"index": e["i"], "action": e["action"], "label": e["label"]} for e in els]
        hist = [{"action": h["action"], "label": h["label"]} for h in historique[-6:]]
        contenu = (
            f"ÉCRAN : {etat['url']}\n"
            f"ÉLÉMENTS ACTIONNABLES :\n{json.dumps(apercu, ensure_ascii=False)}\n"
            f"DERNIÈRES ACTIONS :\n{json.dumps(hist, ensure_ascii=False)}"
        )
        rep = client.messages.create(
            model=modele, max_tokens=max_tokens, system=SYSTEME,
            tools=[OUTIL], tool_choice={"type": "tool", "name": "agir"},
            messages=[{"role": "user", "content": contenu}],
        )
        bloc = next((b for b in rep.content if getattr(b, "type", None) == "tool_use"), None)
        if not bloc:
            return None
        idx = bloc.input.get("index", 0)
        if not isinstance(idx, int) or idx < 0 or idx >= len(els):
            idx = 0
        return (els[idx], bloc.input.get("valeur"))

    return choisir
