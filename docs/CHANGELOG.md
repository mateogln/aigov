# Changelog AIGOV

Toutes les évolutions notables d'AIGOV sont documentées dans ce fichier.
Le format suit Keep a Changelog et le versionnage PEP 440 / SemVer.

---

## [1.0.0b1] (`1.0.0-beta.1`) — Enterprise Beta (GitLab-ready)

### Added
- **Chantier 1 — Expérience agent & `context brief`** :
  - Nouvelle commande `aigov context brief [--task ID] [--query Q] [--max-bytes N] [--format json|markdown]` regroupant en 1 appel borné : préférences L3 complètes (dont overrides niveau 5), `custom.md` personnel filtré anti-secrets, tâche active + progression du workflow, drift Git, checkpoint (`next_steps`, `blockers`), missions actives, décisions récentes et top résultats M2/M3/M5.
  - Refonte complète du skill global `@aigov-workspace` en véritable protocole opérationnel (triage P1–P5, `context brief`, `task step`, reprise sur `revision_conflict`, M2/M3/M5, M4 `mission brief`, `verify --working-tree` / `--ref INDEX`), métadonnées YAML frontmatter (`managed_by: aigov`, `aigov_version`), zéro commentaire HTML `<!--`.
  - Support multi-emplacements du skill global (`--skill-dir auto|agents|opencode`) et désinstallation symétrique des commandes slash (`--uninstall-commands`).
  - Overrides niveau 5 par tâche : `aigov task config set <key> <value> --task <ID> --expected-revision <N>`, propagés dans `context show/brief` et `local.launch(task_id=...)`.
- **Chantier 2 — Skills projet riches (Markdown natif)** :
  - Support complet des skills natifs `kind: "markdown"` dans `.agents/skills/<id>/SKILL.md` avec ressources compagnons (`references/`, `templates/`, `examples/`) et métadonnées `when_to_use` / `when_not_to_use`, rétrocompatible 100 % avec les skills JSON inline.
  - Verrouillage des skills Markdown et ressources dans la section `sources` de `governance.lock.json` v2 (jamais supprimés par `write_plan`, protégés en CI par `--approve-governance`).
  - Blocage fail-closed des extensions exécutables dans les dossiers de skills tant que `allow_executable_plugins` n'est pas `true` en L1.
  - Nouvelle sous-commande `aigov skill list|show|validate|new`.
- **Chantier 3 — Vérification instantanée working-tree & `default_team_policy`** :
  - Nouvelle option `aigov verify --working-tree` (basée sur `WorkingTreeSnapshot` en lecture seule non destructive) pour vérifier les fichiers modifiés/non suivis avant `git add` (strictement interdite en `--ci`, marquée `authoritative: false`).
  - Support de `default_team_policy` dans `~/.config/aigov/user.json` pour les commandes locales uniquement, avec contrôle automatique du `team_digest` contre `.agents/governance.lock.json` (jamais utilisé en `--ci`).
  - Option `--ast-grep-mode auto|unit|batch` activant automatiquement le mode batch lorsque `ast-grep >= 0.51.4` est qualifié.
- **Chantier 4 — Orchestration complète & cycle de vie strict** :
  - `aigov task step <node-id> --done|--skip --task <ID> --expected-revision <N>` (validation du nœud, avancée automatique de `current_node`, journalisation et mise à jour des projections).
  - `aigov task depend <TASK-ID> --on <DEP-ID>` et vérification des dépendances avant `completed` (contournable explicitement avec `--force-deps`).
  - Machine à états stricte des tâches à 7 états (`_TASK_ALLOWED`, interdiction `pending -> completed`).
  - Vérification des dépendances de missions (`mission_dependencies`) avant `assign` et `start`.
  - `aigov task mission brief <MSN-ID> --task <ID> [--format json|markdown]` générant un prompt autonome complet pour sous-agent natif OpenCode.
  - `aigov context workflow --format markdown` affichant la progression visuelle (`[x]`, `[>]`, `[ ]`, `[!]`).
  - `aigov knowledge proposal edit <KP-ID> --expected-revision <N> ...` invalidant automatiquement les digests d'approbation existants.
- **Chantier 5 — Performance, FTS5 & recherche bilingue FR/EN** :
  - Migration SQLite non destructive `PRAGMA user_version` `1 -> 2` ajoutant 7 index ciblés et les tables virtuelles FTS5 (`task_memory_fts`, `personal_memory_fts`) avec `tokenize='unicode61 remove_diacritics 2'`, backfill initial des données existantes et triggers automatiques (repli propre si FTS5 absent).
  - Normalisation des accents (`strip_accents`), tokenization et scoring par frontières de mots (`score_text_relevance`) partagés dans `common.py` pour M2/M3, M5 et `workflow suggest`.
  - Cache par exécution des lectures de fichiers et des arbres AST Python dans `policy.check_all()` (validé sur un dépôt synthétique de 2 000 fichiers).
- **Chantier 6 — Onboarding entreprise & GitLab CI** :
  - Commande tout-en-un `aigov onboard [--team PATH] [--preset P1..P5] [--skill-dir ...] [--install-commands]`.
  - Enrichissement de `aigov workspace doctor` : fraîcheur du skill global, cohérence `default_team_policy` vs `governance.lock.json`, santé SQLite (`PRAGMA quick_check`, `schema_version`, `fts5`), et sonde réelle `opencode debug config --standalone` pour `share="disabled"`.
  - Templates prêts à l'emploi : [examples/ci/gitlab-ci.yml](../examples/ci/gitlab-ci.yml), [examples/ci/pre-commit-config.yaml](../examples/ci/pre-commit-config.yaml), playbook [docs/TEAM_PLAYBOOK.md](TEAM_PLAYBOOK.md), et mode `--live-provider --model` dans [scripts/run_gate0.py](../scripts/run_gate0.py).

### Fixed
- Tri chronologique inversé dans `memory.search_memories()` et `context.filter_knowledge_entries()` : les entrées les plus récentes sont désormais classées en premier (`desc_sort_key`).
- `memory add --scope task --expected-revision N` valide désormais la révision de la tâche sans incrémenter indûment `tasks.revision`.
- `workflows.suggest_workflow()` utilise des frontières de mots strictes (`\b`) évitant les faux positifs par sous-chaîne (ex. `"prefix"` ne déclenche plus `builtin/debug`).
- `context show --format markdown` et `context missions --format markdown` affichent désormais l'ensemble des champs utiles (préférences complètes, drift, `next_steps`/`blockers`, `role`/`revision`/`write_scope`/`worktree_path`).

### Migration depuis v0.6.0
- **Automatique et non destructive** : à la première ouverture d'un fichier `state.db` ou `global.db` en `user_version = 1`, `SQLiteManager` applique la migration `v1 -> v2` en transaction `BEGIN EXCLUSIVE`, préserve 100 % des lignes existantes et peuple les index FTS5.
- Mettez à jour votre skill global et vos commandes slash : `aigov workspace setup --install-skill [--install-commands]`.
- Les dépôts initialisés en v0.6.0 restent 100 % valides ; lancez `aigov refresh --apply` pour bénéficier des instructions `AGENTS.md` mises à jour (`context brief` et `verify --working-tree`).

---

## [0.6.0] — Architecture complète v0.2 → v0.6
- Architecture acyclique stricte en 6 niveaux (0→5), stdlib uniquement.
- Workspaces L3 (6 niveaux de résolution), presets P1–P5, migration conservatrice v0.1.0.
- Workflows composables 9 domaines × 4 extensions.
- Tâches SQLite WAL, checkpoints avec 6 états de drift Git, mémoire M2/M3 avec fraîcheur 4 états, Context Provider borné UTF-8, missions multi-agents M4 + board + worktrees sécurisés, promotion contrôlée M5 et manifeste `governance.lock.json` v2.

## [0.1.0] — Socle initial de gouvernance
- Gouvernance L1/L2, `scan`, `draft`, `init`, `refresh`, `verify --ci`, `local setup|profile|doctor|run`, `benchmark`.
