# Validation, traçabilité et limites résiduelles — AIGOV v0.6.0

## 1. Distinction des niveaux de preuve

| Catégorie | État réel dans cette livraison |
|---|---|
| **Capacités réellement implémentées** | Intégralité de v0.2 → v0.6 en Python 3.11+ stdlib uniquement (`dependencies = []`), DAG acyclique strict (niveaux 0→5), zéro placeholder/squelette. |
| **Comportements vérifiés par tests automatisés** | **47/47 tests unitaires et d'intégration hors-ligne verts** (`PYTHONPATH=src python3 -m unittest discover -s tests -v`), démo complète `examples/demo.sh` verte, test AST vérifiant l'absence de cycle d'import. |
| **Intégrations externes expérimentalement qualifiées** | **G0-01** (`opencode v2.6.7` CLI flags & service status), **G0-02 partiel** (`opencode debug config --standalone` hors-ligne), **G0-07** (SQLite `3.45.1` sur `ext4`, 4 processus concurrents 60/60), **G0-11** (`ast-grep 0.51.4` équivalence exacte unitaire vs batch). |
| **Capacités restant à qualifier en environnement cible** | **G0-02** (service partagé & session live), **G0-03**, **G0-04**, **G0-05** (tests négatifs multi-outils LLM), **G0-06** (2 sessions OpenCode sur même worktree), **G0-08**, **G0-09**, **G0-10**. |

## 2. Résultats réels des tests

- Baseline v0.1.0 avant modification : `18/18 OK` (1.590s) + `examples/demo.sh` OK.
- Suite complète v0.6.0 : `47/47 OK` (7.476s en dev ; 7.342s depuis l'archive extraite installée en venv sans `PYTHONPATH`) sur Python `3.12.3`, SQLite `3.45.1`, Git `2.43.0`, Linux `x86_64`.
- Validation d'archive propre : extraite dans `/tmp/aigov-clean-verify`, installée via `pip install --no-build-isolation --no-deps .` dans un venv dédié (`aigov-cli 0.6.0`, aucune dépendance runtime requise), `aigov --version` → `0.6.0`, `47/47 OK` sans `PYTHONPATH`, `bash examples/demo.sh` OK, parcours CLI complet depuis le binaire `aigov` installé (`workspace setup`, `workflow suggest`, `task new`/`checkpoint`/`resume`, `memory add`/`check`, `context show`, `workspace doctor`) OK. (Les paquets `rclpy`/`ament`/`ros*` éventuellement listés par `pip list` proviennent uniquement de l'environnement ROS préexistant de l'hôte.)

### Adaptation explicite de 3 tests historiques v0.1.0 (invariants v0.2–v0.6)

1. `test_hash_and_forged_manifest` : adapté au manifeste `governance.lock.json` `schema: 2` (`generated` remplace `files`). La lecture rétrocompatible `schema: 1` est vérifiée par `test_write_plan_never_deletes_sources_and_lock_v1_compat`.
2. `test_local_private` : adapté à l'invariant de non-intrusion OpenCode (plus d'injection de `compaction`, `share` ou `providers.*.limit`).
3. `test_opencode_ndjson_adapter` : adapté au contrat fail-closed C02 (vérifie le refus par défaut d'une version non qualifiée, puis le protocole V2 `--standalone` + `permissions` sur version explicitement qualifiée).

Les 15 autres tests historiques v0.1.0 passent sans modification.

## 3. Couverture des exigences de la spécification

| Référence | Implémentation | Preuve automatisée |
|---|---|---|
| **Correctifs v0.1** (`Snapshot` `with`, imports relatifs, `--partial-local`, `ast-grep` batch) | `repository.py`, `analyzer.py`, `policy.py`, `cli.py` | `test_v02_*` + G0-11 réel (`ast-grep 0.51.4`) |
| **C01** `approved_agent_surfaces` + plugins fail-closed | `repository.py`, `policy.py`, `compiler.py`, `cli.py` | `test_c01_approved_agent_surfaces_and_plugins_fail_closed` |
| **C02** Analyseur IA fail-closed V1/V2 | `analyzer.py` | `test_c02_opencode_fail_closed_matrix` + `test_opencode_ndjson_adapter` |
| **C03** `SQLiteManager` local qualifié, refus NFS/SMB, `0o600`, `backup` | `storage.py` | `test_c03_*` + G0-07 réel |
| **C04** Isolation sessions + révisions optimistes + projections `flock` | `tasks.py`, `storage.py`, `common.py` | `test_c04_session_isolation_and_revision_conflicts` |
| **C05** Composition déterministe (10 capacités, 8 rôles, 8 conditions, matrice 9×4) | `workflows.py` | `test_c05_workflow_matrix_9x4_and_cycles` |
| **C06** Promotion M5 `KP-*` + invalidation + `governance.lock.json` v2 + protection `sources` | `knowledge.py`, `compiler.py`, `cli.py` | `test_c06_*`, `test_write_plan_never_deletes_sources_and_lock_v1_compat` |
| **C07** Fraîcheur 4 états (`valid`/`stale`/`unknown`/`not_applicable`) + `observed_sha`/`verified_sha` | `knowledge.py`, `memory.py` | `test_c07_freshness_four_states_and_revalidate_preserves_observed_sha` |
| **C08** Checkpoints + couverture + drift 6 états | `repository.py`, `tasks.py` | `test_c08_workflow_recompose_and_all_6_drift_states` |
| **C09** Context Provider borné en octets UTF-8 + pagination + `DATA ONLY` | `context.py` | `test_c09_context_provider_bounded_utf8_pagination` |
| **C10** Missions 8 états + concurrence `assign` + `conflicts` + board M4 + worktrees sécurisés | `tasks.py` | `test_v05_missions_board_worktrees.py` |
| **Migration v0.1.0** conservatrice + préservation `custom.md` + archivage `compaction` | `workspace.py` | `test_migration_v01_custom_md_and_p3_conservative` |
| **DAG sans cycle** (niveaux 0→5) | Tous les modules `src/aigov/*.py` | `test_acyclic_module_dependency_dag` |
| **E2E #15** équivalence stricte L1/L2/CI de P1 à P5 | `workspace.py`, `cli.py` | `test_e2e_l1_l2_ci_equivalence_p1_through_p5` |
| **Benchmark opt-in v0.6** | `cli.py`, `examples/benchmark.csv` | `test_benchmark_v06_opt_in_metrics` |

## 4. Arbitrages techniques et écarts motivés

1. **`ast_grep_batch=False` par défaut malgré G0-11 PASS sur `0.51.4`** : par prudence inter-versions, le mode batch est activable explicitement (`--ast-grep-batch`) lorsque la version d'`ast-grep` est épinglée (`0.51.4` qualifiée).
2. **`QUALIFIED_OPENCODE_VERSIONS` vide** : bien que `opencode v2.6.7` ait passé G0-01 et G0-02 hors-ligne, G0-05 (tests négatifs multi-outils sous session LLM réelle) n'a pas pu être exécuté sans fournisseur authentifié. L'analyseur IA reste donc strictement fail-closed.
3. **Noms uniques lors d'ancrages multiples d'une même extension (`ext::<short>::<node>__2`)** : garantit au plus une transition `default` sortante par nœud sur toute la matrice 9×4 tout en préservant le préfixe exact `ext::<ext_short_id>::<node_id>`.
4. **Séparation `global.db` / `clones/<clone_id>/state.db` / `projects/<project_id>/state.db`** : assure l'isolation stricte par défaut (partage M3 inter-clones uniquement si `share_m3_across_clones: true`).
5. **Contrôle de révision prioritaire sur le contrôle de statut dans les mutations `Mission`** : garantit qu'une course concurrente sur `mission assign` retourne systématiquement `ConflictError` (code 1) au perdant plutôt qu'une erreur métier (code 2).
6. **Drift `descendant` évalué avant la comparaison de digest d'index quand checkpoint et working tree sont propres** : évite de classer faussement `dirty` un simple avancement propre de `HEAD` (`ahead > 0, behind == 0`).
7. **Couverture d'un fichier > 2 Mo lors d'un checkpoint** : classée `partial` ; `resume_task` renvoie `partial_match` (jamais `identical`) lorsque le fichier reste inchangé et exclu du hachage.

## 5. Défauts trouvés et corrigés pendant la revue/tests

- Import manquant `within` dans `repository.py` (`working_tree_state`).
- Course concurrente `assign_mission` retournant `Error` (code 2) au lieu de `ConflictError` (code 1) — contrôle de révision rendu prioritaire sur le contrôle de statut dans toutes les mutations `Mission`.
- Ordre de priorité `dirty` vs `descendant` dans `classify_drift` (un commit propre avançant `HEAD` depuis un checkpoint propre ou sale est désormais classé `descendant` lorsque `behind == 0, ahead > 0` et le working tree est propre).
- Réservation exacte des champs `bytes_used` et `max_bytes` dans `context.build_bounded_response` pour garantir strictement `len(serialized) <= max_bytes`.
- Utilisation de `canonical_workflow_id` dans `tasks.recompose_task_workflow` afin de supporter les extensions `team/` et `user/` par nom court.
- Ancrage parasite de `ext::multi_agent::delegate` sur `ext::long_running::scope_check` : passage à `attach_after_capabilities_priority` filtré sur `skip_prefix="ext::"` dans `workflows.py` (un seul `delegate` après `plan`, branche `resume -> scope_check -> discover` propre).
- Application réelle de `session_overrides` dans `local.launch()` via un fichier temporaire `workspace.md` (`0o600`) sans modifier le `workspace.md` persistant.
- Extraction de provenance (`source_path`, `source_line`, `invalidate_on`) et calcul de `observed_sha` (dirty → `None`) dans `knowledge propose --from TASK-XXX:B-YYY` (plus option `--invalidate-on`).
- Protection anti-symlink via `within()` dans les checks `command` de `policy.py`.

## 6. Limitations résiduelles et conditions de déploiement

- Exécuter `scripts/run_gate0.py` puis qualifier manuellement G0-02 (live/service), G0-03..G0-06, G0-08..G0-10 dans l'environnement OpenCode cible.
- En production, mettre à niveau SQLite vers `>= 3.44.6` (branche 3.44), `>= 3.50.7` (branche 3.50) ou `>= 3.51.3` pour éliminer le bug WAL inter-processus signalé sur `3.45.1`.
- Compléter la détection heuristique des secrets par un scanner DLP d'entreprise.
- Isoler le runner CI et tout profil exécutant `aigov scan --model` (puisque `~/.config/opencode/` reste chargé même avec `OPENCODE_DISABLE_PROJECT_CONFIG=true`).
