# Harnais de test — chiffrage-cvc

Agent de test **standalone** : il vérifie que l'app marche, attrape les
régressions, et rend un rapport. Il tourne contre une **base SQLite jetable**
(jamais tes vrais devis / Postgres de prod).

## Lancer sur ton PC (Windows)

Dans le dossier du projet :

```bat
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt -r requirements-dev.txt

:: lancer tous les tests
pytest -q

:: ou : lancer + générer le rapport (rapport_tests.md / .json)
python tests\run_tests.py
```

Pas besoin de configurer de base : les tests posent eux-mêmes une base SQLite
temporaire via la variable `CHIFFRAGE_DB_URL`. En prod, l'app continue d'utiliser
Postgres (via `st.secrets`) — rien ne change.

## Ce qui est couvert (V1)

- **Smoke** : l'app démarre sans planter, côté admin **et** côté client.
- **Non-régression** des 2 bugs déjà corrigés :
  - `_pick_` / `_conserver_saisie` (plantage au render) ;
  - mise en forme d'une ligne qui partait sur la mauvaise ligne (édition).
- **Logique métier** : calcul des totaux, options hors total, mise en forme du
  texte (gras/souligné), validation des lignes.

## Phase 2 — E2E navigateur (livré)

Un vrai navigateur (Playwright) lance l'app en local sur base de test et la
pilote comme un utilisateur. C'est ce que l'outil natif ne pouvait pas faire :
parcours multi-écrans et enchaînements d'actions réels.

Couvert :
- **Crawler** : login + parcours de tous les écrans, aucune bannière d'erreur
  Streamlit ne doit apparaître (la classe de bug qu'a subie la cliente).
- **Parcours bug `_pick_`** reproduit en vrai : nouveau devis → options →
  « Personnaliser la mise en forme » → rerun, sans crash.

Installer et lancer les E2E sur ton PC :

```bat
pip install -r requirements-dev.txt
python -m playwright install chromium
python tests\run_tests.py --e2e      :: ou : pytest tests/e2e -m e2e
```

Les E2E sont **désélectionnés par défaut** (`pytest` seul ne lance que l'unitaire,
rapide). Il faut `--e2e` / `-m e2e` pour les déclencher.

## Le contrat (orchestrateur-ready)

`tests/run_tests.py` expose `lancer_tests() -> dict` (unitaire) et
`lancer_e2e() -> dict` (navigateur), tous deux renvoyant le même rapport
structuré. C'est le point d'entrée que l'orchestrateur appellera tel quel
(« lance les tests et dis-moi ce qui casse »), sans rien savoir du reste.

## Reste à faire (incrément suivant)

**Agent IA exploratoire** : un agent (Claude) qui pilote le navigateur de façon
autonome, enchaîne des actions imprévues et *juge* le résultat pour trouver des
bugs *nouveaux*. Il réutilisera les mêmes primitives de pilotage que les E2E
ci-dessus. C'est la seule brique de la phase 2 pas encore construite.

## CI

`.github/workflows/tests.yml` : deux jobs (unitaire + E2E) à chaque push/PR, à la
demande (onglet Actions) et chaque nuit. Les rapports sont publiés en artefacts ;
en cas d'échec la nuit, une issue est ouverte automatiquement.
