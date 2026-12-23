# CI, sécurité et limites connues (v0.6.0)

## Modèle de confiance

1. Le package `aigov` exécuté en CI provient d'une release approuvée indépendante de la PR.
2. Le fichier L1 (`--team` / `AIGOV_TEAM`) provient d'une source centrale protégée hors du dépôt candidat.
3. `--base` et `--ref` sont fournis par la plateforme CI. `--approve-governance` et `--bootstrap` sont réservés aux pipelines protégés ; aucune PR ne doit pouvoir les activer.
4. En CI sans `--approve-governance`, toute modification de `guides`, `checks`, `skills`, `approved_agent_surfaces`, `.agents/knowledge.json`, `.agents/workflows/*.json` ou hausse de `baseline` est bloquée.

## Protections implémentées

- **C01 — Surfaces agentiques versionnées (`approved_agent_surfaces`)** : chemins exacts (aucun glob), empreintes SHA-256 vérifiées, suppression/ajout/modification non approuvés bloqués par `shadow_check()` et `verify_artifacts()`. Les entrées `kind: "plugin"` (ex. `.opencode/plugins/*`) sont refusées par défaut sauf `L1.allow_executable_plugins: true`.
- **C02 — Analyseur IA fail-closed (`analyzer.py`)** : `QUALIFIED_OPENCODE_VERSIONS` est vide par défaut. `OpenCode.ask()` refuse immédiatement (code 2) toute version non qualifiée, tout fournisseur absent de `L1.allowed_providers`, toute exigence `L1.require_share_disabled` non vérifiée, toute exécution OpenCode V2 sans `--standalone`, toute ligne NDJSON invalide et tout événement d'outil (**constat a posteriori**, jamais prévention).
- **C03 — Stockage SQLite local qualifié (`storage.py`)** : refus des écritures concurrentes sur NFS/CIFS/SMB/SSHFS/AFP/9p/etc., permissions `0o700`/`0o600`, `BEGIN IMMEDIATE` avec retries bornés, `backup()` atomique via API SQLite.
- **C04 — Isolation des écritures agentiques (`tasks.py`)** : `workspace_bindings` est strictement limité à la lecture ; les écritures exigent `--task` explicite (ou `AIGOV_TASK_ID` uniquement si `env_task_id_qualified: true` après G0-06) et `--expected-revision` (`ConflictError` code 1). Projections protégées par `fcntl.flock` et marqueur `<!-- aigov-revision: N -->`.
- **C06 — Promotion M5 et manifeste v2** : empreintes `content_digest`/`evidence_digest`/`approved_head_sha` invalidées au moindre changement ; `write_plan()` ne supprime jamais `sources` ni `approved_agent_surfaces` ; rollback complet en cas d'erreur d'écriture.
- **Secrets & Unicode cachés** : `SECRET`, `SENSITIVE`, `<!--` et caractères Unicode invisibles bloqués à l'écriture **et** à la lecture (`SafeJSONStore`, `SQLiteManager`, `validate_workflow`, `validate_knowledge`, `render`).
- **`verify --ref INDEX --partial-local`** : avertit explicitement que seul l'index Git stagé est vérifié (pas les fichiers non stagés) ; interdit avec `--ci`.

## Limites explicites des garanties

1. **Configurations hors Git** : `~/.config/opencode/` et `/etc/opencode/` échappent au contrôle Git/CI (audités à titre informatif par `aigov workspace doctor`). Le test Gate 0 G0-02 a confirmé sur `opencode v2.6.7` que `OPENCODE_DISABLE_PROJECT_CONFIG=true` désactive `.opencode/` mais **laisse `~/.config/opencode/` chargé** ; l'analyseur IA en production doit donc tourner dans un profil/conteneur isolé.
2. **Détection heuristique des secrets** : les regex `SECRET`/`SENSITIVE` ne remplacent pas un scanner DLP d'entreprise (Gitleaks, Secretlint, etc.).
3. **`write_scope` des missions** : contrat de coordination vérifié par `mission conflicts`, **pas** une sandbox OS.
4. **Détection filesystem réseau** : repose sur `/proc/mounts` sous Linux ; les montages réseau atypiques ou conteneurisés peuvent nécessiter une vérification manuelle et `user.json: local_data_dir` / `qualified_data_dirs`.
5. **Contextualisation `[AIGOV CONTEXT — DATA ONLY]`** : aide à distinguer données et instructions mais ne constitue pas une immunité absolue contre les injections de prompt.
6. **Checkpoints** : un checkpoint n'est pas une sauvegarde Git du code ; sur `worktree clean --force`, un SHA orphelin est sujet au *garbage collection* Git.
7. **Commandes `command` L1** : exécutées sans shell dans un répertoire temporaire ; ce n'est pas une sandbox OS (confiner le runner CI).
