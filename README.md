# aigov — Gouvernance collective et environnement de travail IA (`1.0.0-beta.1`)

**Version `1.0.0b1` (`1.0.0-beta.1`) — OpenCode-first, GitLab-ready, Python 3.11+, stdlib uniquement (`dependencies = []`).**

AIGOV gouverne la qualité collective (L1/L2, CI déterministe GitLab, surfaces agentiques contrôlées, skills projet Markdown natifs verrouillés, manifeste `governance.lock.json` v2) tout en optimisant le poste individuel (onboarding en 1 commande, `context brief` unifié, `verify --working-tree`, workflows composables, tâches persistantes SQLite v2 + FTS5, checkpoints & drift Git, mémoire M2/M3 bilingue FR/EN, missions multi-agents M4 et promotion collective M5) — **sans réimplémenter OpenCode**.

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

# Onboarding d'un développeur en une commande (non destructif, 0 écriture Git) :
aigov onboard --repo "$REPO" --team /chemin/confiance/team-policy.json --preset P2 --install-commands
```

## Principes directeurs

1. **Governance first** : aucune préférence L3, surcharge de tâche L5, workflow, mémoire M2–M4 ni connaissance M5 ne peut affaiblir L1, L2 ou `aigov verify --ci`.
2. **OpenCode reste le moteur agentique** : aucune clé `compaction`, aucune surcharge implicite de `share` ou `model`, aucune écriture dans `opencode.json(c)`.
3. **Intégration native-first** : `workspace.md` (≤ 1 500 octets, sans état de tâche), `AGENTS.md` pointant vers `@aigov-workspace` et `aigov context brief`, skills projet Markdown natifs `.agents/skills/<id>/SKILL.md` + ressources (`references/`, `templates/`, `examples/`), skill global multi-chemins (`--skill-dir auto|agents|opencode`) et commandes slash opt-in (`--install-commands` / `--uninstall-commands`).
4. **Données ≠ Autorité** : le Context Provider renvoie `[AIGOV CONTEXT — DATA ONLY]` (contextualisation bornée, jamais autorité de contournement).
5. **Défense en profondeur** : `SECRET` et `SENSITIVE` appliqués à l'écriture **et** à la lecture dans `storage.py` et `custom.md` ; `default_team_policy` strictement interdit en `--ci` et vérifié par digest localement.
6. **Séparation Privé / Collectif** : seules `init`, `refresh`, `skill new --apply` et `knowledge publish --apply` écrivent dans le dépôt Git.

## Commandes principales

### Onboarding & diagnostic

```bash
aigov onboard --repo "$REPO" --team "$TRUSTED_L1" --preset P2 [--install-commands] [--skill-dir auto|agents|opencode]
aigov workspace --repo "$REPO" doctor [--opencode opencode] [--team "$TRUSTED_L1"]
aigov workspace --repo "$REPO" backup --output backup.db
```

### Gouvernance collective (L1/L2, Skills Markdown natifs & GitLab CI)

```bash
aigov scan --repo "$REPO" --team "$TRUSTED_L1" --output scan.json
aigov init --repo "$REPO" --team "$TRUSTED_L1" --apply
aigov refresh --repo "$REPO" --team "$TRUSTED_L1" --apply [--approve-governance]

# Boucle locale instantanée (non autoritaire) puis pré-commit :
aigov verify --repo "$REPO" --working-tree
aigov verify --repo "$REPO" --ref INDEX --partial-local

# Vérification CI autoritaire (GitLab MR pipeline — voir examples/ci/gitlab-ci.yml) :
aigov verify --repo "$REPO" --ci --team "$TRUSTED_L1" --ref "$HEAD_SHA" --base "$BASE_SHA" --ast-grep-mode auto

# Gestion des skills projet Markdown natifs (.agents/skills/<id>/) :
aigov skill --repo "$REPO" new api-review --description "Contrat REST" --when-to-use "Routes HTTP" --apply
aigov skill --repo "$REPO" validate [api-review]
aigov skill --repo "$REPO" list
aigov skill --repo "$REPO" show api-review
```

L'analyse IA (`aigov scan --model provider/model --allow-model`) reste **fail-closed** tant que Gate 0 G0-05 n'est pas validé sur la version OpenCode cible (`scripts/run_gate0.py --live-provider --model ...`).

### Workspace L3, workflows composables & tâches persistantes

```bash
aigov workspace --repo "$REPO" setup --preset P2 [--install-skill] [--install-commands] [--uninstall-skill] [--uninstall-commands]
aigov workspace --repo "$REPO" config show --effective
aigov workspace --repo "$REPO" config set default_team_policy /chemin/team-policy.json --global
aigov workspace --repo "$REPO" migrate [--apply]          # migration conservatrice v0.1.0
aigov workspace --repo "$REPO" start [--free | --workflow ID] [--extend EXT] [--task TASK-001] [--standalone]

aigov workflow --repo "$REPO" catalog --format markdown
aigov workflow --repo "$REPO" suggest "Corriger un bug critique de sécurité"

aigov task --repo "$REPO" new "Implémenter X" --workflow builtin/feature --extend builtin/checkpointing
aigov task --repo "$REPO" use TASK-001                    # raccourci de LECTURE uniquement
aigov task --repo "$REPO" step discover --done --task TASK-001 --expected-revision 1
aigov task --repo "$REPO" transition running --task TASK-001 --expected-revision 2
aigov task --repo "$REPO" depend TASK-002 --on TASK-001
aigov task --repo "$REPO" config set autonomy delegated --task TASK-001 --expected-revision 3
aigov task --repo "$REPO" checkpoint "Tests initiaux verts" --task TASK-001 --expected-revision 4 --next "Ajouter cas limites"
aigov task --repo "$REPO" resume TASK-001 --format markdown
```

### Missions multi-agents M4, board & worktrees

```bash
aigov task --repo "$REPO" mission create --task TASK-001 --role implementer --objective "Module A" --write-scope "src/a/**" --acceptance "Tests verts"
aigov task --repo "$REPO" mission brief MSN-001 --task TASK-001 --format markdown
aigov task --repo "$REPO" mission assign MSN-001 --task TASK-001 --expected-revision 1 --assigned-to agent-a
aigov task --repo "$REPO" mission start MSN-001 --task TASK-001 --expected-revision 2
aigov task --repo "$REPO" mission report MSN-001 --task TASK-001 --expected-revision 3 --summary "Fait" --evidence src/a/mod.py:12
aigov task --repo "$REPO" mission review MSN-001 --task TASK-001 --expected-revision 4 --accept
aigov task --repo "$REPO" mission integrate MSN-001 --task TASK-001 --expected-revision 5 --sha "$SHA"
aigov task --repo "$REPO" mission conflicts --task TASK-001
aigov task --repo "$REPO" board post --task TASK-001 --role architect --kind decision --topic storage "SQLite local"
aigov task --repo "$REPO" worktree add slot-a --task TASK-001 --mission MSN-001
aigov task --repo "$REPO" worktree clean slot-a --task TASK-001 --target-branch main
```

### Context Provider borné, mémoire M2/M3 (FTS5) & connaissances collectives M5

```bash
# Brief complet en 1 appel borné (préférences L3, custom.md, tâche, drift, checkpoint, missions, M2/M3/M5) :
aigov context --repo "$REPO" brief --query "securite" --max-bytes 16384 --format markdown
aigov context --repo "$REPO" workflow --task TASK-001 --format markdown
aigov context --repo "$REPO" memory --query "securite" --max-bytes 4096
aigov context --repo "$REPO" knowledge --query "service" --max-bytes 4096

aigov memory --repo "$REPO" add --scope project --kind pattern "Garder la logique pure dans src/service.py" --source src/service.py:1 --invalidate-on src/service.py
aigov memory --repo "$REPO" search "securite" --scope all
aigov memory --repo "$REPO" check --scope project
aigov memory --repo "$REPO" revalidate MEM-001 --scope project --expected-revision 1

aigov knowledge --repo "$REPO" propose --from MEM-001 --scope project
aigov knowledge --repo "$REPO" proposal check KP-001 --confirm-on-head
aigov knowledge --repo "$REPO" proposal edit KP-001 --expected-revision 2 --content "Version affinée"
aigov knowledge --repo "$REPO" publish KP-001 --expected-revision 3 --apply
aigov knowledge --repo "$REPO" check
```

## Codes de retour CLI

- `0` : succès.
- `1` : violation de gouvernance (`verify`), dérive de fraîcheur (`knowledge check`), ou conflit de révision optimiste (`{"error":"revision_conflict",...}`).
- `2` : erreur d'argument, schéma, sécurité, dépendance non satisfaite, ambiguïté de tâche ou environnement non qualifié.

## Documentation et traçabilité

- [docs/TEAM_PLAYBOOK.md](docs/TEAM_PLAYBOOK.md) — Guide complet de déploiement et d'exploitation équipe sur **GitLab**.
- [docs/CHANGELOG.md](docs/CHANGELOG.md) — Nouveautés `1.0.0-beta.1` et guide de migration depuis v0.6.0 / v0.1.0.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — DAG strict acyclique (niveaux 0→5), stockage SQLite v2 + FTS5, workflows, manifeste v2.
- [docs/CI_SECURITE.md](docs/CI_SECURITE.md) — Modèle de confiance, surfaces agentiques C01, analyseur IA fail-closed C02, SQLite C03, limites.
- [docs/GATE0_REPORT.md](docs/GATE0_REPORT.md) — Résultats **réels** de Gate 0 (reproductibles via `scripts/run_gate0.py`).
- [docs/EVALUATION.md](docs/EVALUATION.md) — Protocole de benchmark opt-in (`examples/benchmark.csv`).
- [docs/VALIDATION.md](docs/VALIDATION.md) — Résultats des tests (68/68), couverture des exigences, arbitrages techniques et limites résiduelles.

## Arborescence

```text
src/aigov/        Modules cœur acycliques (niveaux 0 à 5, Python stdlib uniquement)
scripts/          Outil reproductible de qualification Gate 0 (offline + --live-provider)
team/             Exemple de politique centrale L1
tests/            68 tests automatisés (v0.1.0 + v0.2→v0.6 + v1.0.0b1 enterprise + benchmark 2000 fichiers)
examples/         Démonstration complète v1.0.0b1, template GitLab CI, pre-commit, benchmark
docs/             Playbook équipe GitLab, changelog, architecture, sécurité, Gate 0, validation
```
