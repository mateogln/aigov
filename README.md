# aigov — Gouvernance collective et environnement de travail IA (v0.6.0)

**Version 0.6.0 — OpenCode-first, Python 3.11+, stdlib uniquement (`dependencies = []`).**

AIGOV gouverne la qualité collective (L1/L2, CI déterministe, surfaces agentiques contrôlées, manifeste `governance.lock.json` v2) tout en enrichissant l'environnement individuel (L3, workflows composables, tâches persistantes SQLite, checkpoints avec détection de drift Git, mémoire typée M2/M3 avec fraîcheur, Context Provider borné, missions multi-agents M4, promotion contrôlée de connaissances collectives M5) — **sans réimplémenter OpenCode**.

## Démarrage rapide

```bash
# Exécution directe sans dépendance tierce :
export PYTHONPATH="$PWD/src"
python3 -m aigov --version
python3 -m unittest discover -s tests -v
bash examples/demo.sh

# Ou installation dans un environnement virtuel isolé :
python3 -m venv .venv && . .venv/bin/activate
python3 -m pip install --no-build-isolation --no-deps .
aigov --help
```

## Principes directeurs

1. **Governance first** : aucune préférence L3, workflow, mémoire M2–M4 ni connaissance M5 ne peut affaiblir L1, L2 ou `aigov verify --ci`.
2. **OpenCode reste le moteur agentique** : aucune clé `compaction`, aucune surcharge implicite de `share` ou `model`, aucune écriture dans `opencode.json(c)`.
3. **Intégration native-first** : `workspace.md` (≤ 1 500 octets, sans état de tâche), pointeur neutre dans `AGENTS.md`, skill global `~/.agents/skills/aigov-workspace/SKILL.md` (`--install-skill` / `--uninstall-skill`) et commandes slash opt-in (`--install-commands`).
4. **Données ≠ Autorité** : le Context Provider renvoie `[AIGOV CONTEXT — DATA ONLY]` (contextualisation, pas immunité absolue aux injections de prompt).
5. **Défense en profondeur** : `SECRET` et `SENSITIVE` appliqués à l'écriture **et** à la lecture dans `storage.py` (compléter par un DLP d'entreprise).
6. **Séparation Privé / Collectif** : seules `init`, `refresh` et `knowledge publish --apply` écrivent dans le dépôt Git.

## Commandes principales

### Gouvernance collective (L1/L2 & CI)

```bash
export AIGOV_TEAM="$PWD/team/policy.json"   # pilote uniquement ; checkout protégé en production
aigov scan --repo "$REPO" --output scan.json
aigov init --repo "$REPO" --apply
aigov refresh --repo "$REPO" --apply
aigov verify --repo "$REPO" --ref INDEX --partial-local   # index stagé uniquement
aigov verify --repo "$REPO" --ci --ref "$HEAD_SHA" --base "$BASE_SHA"
```

L'analyse IA (`aigov scan --model provider/model --allow-model`) est **fail-closed** tant que Gate 0 G0-05 n'est pas validé sur la version OpenCode cible. L'analyse statique déterministe fonctionne toujours hors-ligne.

### Workspace L3, migration v0.1.0 & workflows composables

```bash
aigov workspace --repo "$REPO" setup --preset P2 [--install-skill] [--install-commands]
aigov workspace --repo "$REPO" config show --effective
aigov workspace --repo "$REPO" migrate [--apply]          # migration conservatrice v0.1.0
aigov workspace --repo "$REPO" doctor [--opencode opencode]
aigov workspace --repo "$REPO" backup --output backup.db
aigov workspace --repo "$REPO" start [--free | --workflow ID] [--extend EXT] [--standalone]

aigov workflow --repo "$REPO" catalog --format markdown
aigov workflow --repo "$REPO" show builtin/feature --extend builtin/checkpointing --extend builtin/multi_agent
aigov workflow --repo "$REPO" suggest "Corriger un bug critique"
aigov workflow --repo "$REPO" create my-flow --from my-flow.json
```

Les alias `aigov local setup|profile|doctor|run` restent disponibles pour la rétrocompatibilité v0.1.0.

### Tâches persistantes, checkpoints, missions M4 & worktrees

```bash
aigov task --repo "$REPO" new "Implémenter X" --workflow builtin/feature --extend builtin/checkpointing
aigov task --repo "$REPO" use TASK-001                    # raccourci de LECTURE uniquement
aigov task --repo "$REPO" transition running --task TASK-001 --expected-revision 1
aigov task --repo "$REPO" checkpoint "Tests initiaux verts" --task TASK-001 --expected-revision 2 --next "Ajouter cas limites"
aigov task --repo "$REPO" resume TASK-001 --format markdown

aigov task --repo "$REPO" mission create --task TASK-001 --role implementer --objective "Module A" --write-scope "src/a/**"
aigov task --repo "$REPO" mission assign MSN-001 --task TASK-001 --expected-revision 1 --assigned-to agent-a
aigov task --repo "$REPO" mission report MSN-001 --task TASK-001 --expected-revision 2 --summary "Fait" --evidence src/a/mod.py:12
aigov task --repo "$REPO" mission review MSN-001 --task TASK-001 --expected-revision 3 --accept
aigov task --repo "$REPO" mission integrate MSN-001 --task TASK-001 --expected-revision 4 --sha "$SHA"
aigov task --repo "$REPO" mission conflicts --task TASK-001

aigov task --repo "$REPO" board post --task TASK-001 --role architect --kind decision --topic storage "SQLite local"
aigov task --repo "$REPO" worktree add slot-a --task TASK-001 --mission MSN-001
aigov task --repo "$REPO" worktree clean slot-a --task TASK-001 --target-branch main
```

### Mémoire M2/M3, Context Provider borné & connaissances collectives M5

```bash
aigov memory --repo "$REPO" add --scope project --kind pattern "Garder la logique pure dans src/service.py" --source src/service.py:1 --invalidate-on src/service.py
aigov memory --repo "$REPO" check --scope project
aigov memory --repo "$REPO" revalidate MEM-001 --scope project --expected-revision 1

aigov context --repo "$REPO" show --task TASK-001 --max-bytes 16384 --format markdown
aigov context --repo "$REPO" memory --query "service" --max-bytes 4096
aigov context --repo "$REPO" knowledge --query "service" --max-bytes 4096

aigov knowledge --repo "$REPO" propose --from MEM-001 --scope project
aigov knowledge --repo "$REPO" proposal check KP-001 --confirm-on-head
aigov knowledge --repo "$REPO" publish KP-001 --expected-revision 2 --team "$AIGOV_TEAM" --apply
aigov knowledge --repo "$REPO" check
```

## Codes de retour CLI

- `0` : succès.
- `1` : violation de gouvernance, dérive de fraîcheur détectée par `knowledge check`, ou conflit de révision optimiste (`{"error":"revision_conflict",...}`).
- `2` : erreur d'argument, schéma, sécurité, ambiguïté de tâche ou environnement non qualifié.

## Documentation et traçabilité

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — DAG strict acyclique (niveaux 0→5), stockage SQLite local, workflows, manifeste v2.
- [docs/CI_SECURITE.md](docs/CI_SECURITE.md) — Modèle de confiance, surfaces agentiques C01, analyseur IA fail-closed C02, SQLite C03, limites.
- [docs/GATE0_REPORT.md](docs/GATE0_REPORT.md) — Résultats **réels** de Gate 0 (reproductibles via `scripts/run_gate0.py`).
- [docs/EVALUATION.md](docs/EVALUATION.md) — Protocole de benchmark opt-in (`examples/benchmark.csv`).
- [docs/VALIDATION.md](docs/VALIDATION.md) — Résultats des tests, couverture des exigences, arbitrages techniques, écarts motivés et limites résiduelles.

## Arborescence

```text
src/aigov/    Modules cœur acycliques (niveaux 0 à 5)
scripts/      Outil reproductible de qualification Gate 0 (run_gate0.py)
team/         Exemple de politique centrale L1
tests/        47 tests automatisés hors-ligne (v0.1.0 + v0.2→v0.6 + E2E)
examples/     Démonstration complète v0.6.0, CI portable, gabarit benchmark
docs/         Architecture, sécurité, Gate 0 réel, évaluation, validation
```
