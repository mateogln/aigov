# Rapport Gate 0 — Qualifications réelles AIGOV v0.6.0

> **Date d'exécution :** `2026-12-23T09:10:51Z`  
> **Environnement :** Python `3.12.3` · SQLite `3.45.1` · Git `2.43.0` · `Linux-6.8.0-51-generic-x86_64-with-glibc2.39`  
> **Outils installés temporairement hors projet (sans clé API) :** `@opencode/cli` `v2.6.7` · `ast-grep-cli` `0.51.4`  
> **Données brutes reproductibles :** [docs/gate0_results.json](gate0_results.json) · **Script :** `python3 scripts/run_gate0.py --opencode <bin> --ast-grep <bin>`

Aucune qualification externe nécessitant un fournisseur LLM authentifié n'est simulée. Les capacités non qualifiées conservent leurs protections fail-closed.

## Tableau de synthèse

| ID | Capacité | Statut réel | Résultat observé / action requise |
|---|---|---|---|
| **G0-01** | Version OpenCode & mode serveur | **PASS** | `opencode v2.6.7` (`variant=v2`, `--standalone=True`, `--format json=True`). `opencode service status` → `stopped`. |
| **G0-02** | Précédence config & `OPENCODE_CONFIG_CONTENT` | **PARTIAL** | Vérifié hors-ligne via `opencode debug config --standalone` : `model` utilisateur préservé (`True`), `instructions` env ajoutées (`True`), `OPENCODE_DISABLE_PROJECT_CONFIG=true` désactive `.opencode/` (`True`). **Point critique observé :** `~/.config/opencode/` reste chargé malgré `OPENCODE_DISABLE_PROJECT_CONFIG=true`. Le comportement du service partagé et le chargement réel par un prompt LLM restent **NOT_QUALIFIED**. |
| **G0-03** | Découverte skill sans wrapper | **NOT_QUALIFIED** | Requiert une session OpenCode authentifiée pour vérifier la découverte de `~/.agents/skills/aigov-workspace/SKILL.md`. |
| **G0-04** | Hot-reload `instructions` & `AGENTS.md`/`CLAUDE.md` imbriqués | **NOT_QUALIFIED** | Requiert une session OpenCode authentifiée multi-prompts. |
| **G0-05** | Sécurité analyseur IA (tests négatifs multi-outils) | **NOT_QUALIFIED** | Requiert un profil OpenCode isolé authentifié. Conséquence appliquée : **`QUALIFIED_OPENCODE_VERSIONS` reste vide** (fail-closed) ; `aigov scan --model` est refusé (code 2). L'analyse statique déterministe (`aigov scan` sans `--model`) reste opérationnelle. |
| **G0-06** | Propagation `AIGOV_TASK_ID` entre 2 sessions | **NOT_QUALIFIED** | Requiert 2 sessions OpenCode simultanées sur le même worktree. Conséquence appliquée : `env_task_id_qualified` vaut `false` par défaut ; **`--task <TASK-ID>` reste obligatoire** pour toutes les écritures agentiques. |
| **G0-07** | Qualification SQLite & stockage local concurrent | **PASS** | SQLite `3.45.1` sur `ext4` local ; test 4 processus concurrents : **60/60 écritures persistées (0 perte)**. **Avertissement réel :** SQLite `3.45.1` est antérieur à `3.44.6`/`3.50.7`/`3.51.3` (bug rare de concurrence WAL inter-processus) — upgrade recommandé en production. |
| **G0-08** | Commandes slash opt-in (`/aigov-*`) | **NOT_QUALIFIED** | Requiert une session OpenCode interactive (opt-in uniquement via `--install-commands`). |
| **G0-09** | Sous-agents natifs & contrats de mission | **NOT_QUALIFIED** | Requiert une session OpenCode authentifiée avec outil `subagent`. |
| **G0-10** | Sous-agents + worktrees (`worktree_create`, `session_move`) | **NOT_QUALIFIED** | Requiert une session OpenCode authentifiée. Repli conservé : worktrees `aigov task worktree add` + sessions distinctes ou écritures séquentielles par le parent. |
| **G0-11** | Équivalence `ast-grep` batch sur vrai binaire | **PASS** | `ast-grep 0.51.4` : équivalence exacte unitaire vs batch (`5` vs `5` violations sur `.hidden/h.py`, `app.js`, `ignored.py`, `src/a.py`, `types.ts`, 0 match sur `src/clean.py`) ; fichiers cachés et `.gitignore` suivis couverts (`--no-ignore hidden/dot/vcs/parent/exclude/global`) ; pattern invalide rejeté dans les deux modes. Le mode unitaire reste le défaut conservateur (`--ast-grep-batch` opt-in). |

## Observation complémentaire hors script (`opencode v2.6.7`)

Test manuel isolé exécuté sur `opencode v2.6.7` (`debug config --standalone`) :
- `OPENCODE_CONFIG_CONTENT='{"permissions":[{"action":"*","resource":"*","effect":"deny"}],"share":"disabled"}'` est accepté par le schéma V2.
- `OPENCODE_CONFIG_CONTENT='{"permission":{"*":"deny"},"share":"disabled"}'` (syntaxe V1) est normalisé en tableau V2 `permissions` par `opencode v2.6.7`.
- `OPENCODE_CONFIG_CONTENT='{"permissions":[{"action":"*","resource":"*","effect":"deny"}]}'` (sans `share`) est accepté sans erreur.

## Reproduire dans l'environnement cible

```bash
python3 scripts/run_gate0.py --opencode opencode --ast-grep ast-grep --json-out docs/gate0_results.json
```

Compléter ensuite manuellement G0-02 (service partagé + session live), G0-03, G0-04, G0-05 (tests négatifs multi-outils dans profil/conteneur isolé), G0-06, G0-08, G0-09 et G0-10 avec un compte/fournisseur LLM de test sans données sensibles.
