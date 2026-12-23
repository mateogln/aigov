# Architecture AIGOV v0.6.0

## DAG modulaire strictement acyclique (vérifié par test AST)

```text
Niveau 0 : common.py       (Error/ConflictError, JSON strict, digest, matches, safe_rel, within, write_atomic, xdg_*, deep_merge, SECRET, SENSITIVE, text_clean, assert_no_secret_recursive)
Niveau 1 : repository.py   (Snapshot __enter__/__exit__, RepoIdentity, normalize_origin, classify_agent_surface, working_tree_state, helpers Git/worktree)
           storage.py      (SQLiteManager local qualifié, détection FS réseau, BEGIN IMMEDIATE + retries, migrations user_version, backup, projections flock, SafeJSONStore écriture+lecture)
Niveau 2 : policy.py       (validate_policy + approved_agent_surfaces + L1 flags, merge fail-closed plugins, enforce_previous, check_all + ast-grep unitaire/batch, baseline)
           workflows.py    (10 capacités, 8 rôles, 8 conditions, 9 workflows métier, 4 extensions, compose_workflow déterministe, catalog, suggest_workflow)
           knowledge.py    (schéma M5, render_knowledge_md, verify_freshness 4 états, CRUD propositions KP-*, invalidation d'approbation)
Niveau 3 : analyzer.py     (inventory, dependency_map + imports relatifs, MAP/REDUCE, OpenCode.ask fail-closed V1/V2)
           compiler.py     (render AGENTS.md + KNOWLEDGE.md + lock v2, shadow_check étendu, read_manifest_info v1/v2, write_plan protégeant sources, verify_artifacts)
           workspace.py    (presets P1–P5, résolution 6 niveaux + plafond L1/L2, migration v0.1.0 conservatrice, render_workspace_md, skill/commandes opt-in)
           tasks.py        (tâches 7 états, révisions optimistes, checkpoints + couverture + drift 6 états, missions 8 états, board M4, worktrees sécurisés)
           memory.py       (M2/M3 CRUD, révisions optimistes, recherche, fraîcheur 4 états, observed_sha/verified_sha)
Niveau 4 : local.py        (façade rétrocompatibilité v0.1.0, runtime_config minimal sans compaction/share, build_merged_env additif, doctor étendu)
           context.py      (Context Provider borné en octets UTF-8, troncature propre, pagination cursor, bandeau DATA ONLY)
Niveau 5 : cli.py          (dispatch argparse, coordination knowledge publish -> compiler.render + write_plan, Snapshot en with, codes 0/1/2)
```

Aucun cycle d'import : `knowledge.py` (niveau 2) ne dépend pas de `compiler.py` (niveau 3).

```mermaid
flowchart TD
  L1["Politique centrale L1 (externe)"] --> C["compiler.py (lock v2)"]
  G["Snapshot Git (with)"] --> C
  K["knowledge.json (M5)"] --> C
  W["team/*.json (workflows)"] --> C
  C --> A["AGENTS.md + KNOWLEDGE.md + checks + skills"]
  A --> O["OpenCode (natif, non modifié)"]
  L3["workspace.md / custom.md (privé)"] --> O
  DB["state.db / global.db (SQLite local qualifié)"] --> CX["context.py (borné, DATA ONLY)"]
  CX --> O
  O --> CI["aigov verify --ci (L1/L2/surfaces/M5)"]
```

## Stockage et identités

- **Identités** : `clone_id = sha256(realpath(git_common_dir))[:20]` (identique v0.1.0), `workspace_id = sha256(realpath(git_toplevel))[:16]`, `project_id = sha256(normalize_origin(origin))[:20]` (préserve la casse du chemin et les ports non standards ; `local-<clone_id>` si aucun remote).
- **Config privée** : `$XDG_CONFIG_HOME/aigov/user.json` (`schema: 1`), `registry.json`, `workflows/*.json`, `clones/<clone_id>/workspace.json` (`schema: 2`), `workspace.md` (≤ 1 500 octets), `custom.md`.
- **Données SQLite** : `$AIGOV_LOCAL_DATA_DIR` > `user.json:local_data_dir` > `$XDG_DATA_HOME/aigov/` (`clones/<clone_id>/state.db`, `global/global.db`, et `projects/<project_id>/state.db` uniquement si `share_m3_across_clones: true`). Dossiers `0o700`, fichiers `0o600`. Refus des systèmes de fichiers réseau détectés.
- **Manifeste `governance.lock.json` v2** : sépare explicitement `sources`, `approved_agent_surfaces` et `generated`. Lecture rétrocompatible de `schema: 1`. `write_plan()` ne supprime jamais une entrée de `sources` ou `approved_agent_surfaces`.

## Références

- OpenCode docs : https://opencode.ai/docs/config/ · https://opencode.ai/docs/cli/commands/ · https://opencode.ai/docs/permissions/ · https://opencode.ai/docs/skills/
- SQLite : https://www.sqlite.org/wal.html · https://www.sqlite.org/lockingv3.html
- ast-grep : https://ast-grep.github.io/reference/cli/scan
