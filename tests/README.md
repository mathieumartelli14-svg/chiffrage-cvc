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

## Le contrat (pour plus tard)

`tests/run_tests.py` expose `lancer_tests() -> dict` (rapport structuré). C'est le
point d'entrée que l'orchestrateur pourra appeler tel quel, sans rien savoir du
reste (« lance les tests et dis-moi ce qui casse »).

## Limite connue / phase 2

La navigation écran par écran (`st.navigation` par fonctions) n'est pas pilotable
par l'outil de test natif de Streamlit. La couverture UI complète (parcours
multi-écrans, enchaînements d'actions) sera le rôle de la **couche IA/navigateur**
(Playwright + agent), qui pilote la vraie interface.

## CI

`.github/workflows/tests.yml` : tests à chaque push/PR, à la demande (onglet
Actions), et chaque nuit. Le rapport est publié en artefact ; en cas d'échec la
nuit, une issue est ouverte automatiquement.
