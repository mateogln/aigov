# AIGOV v1.0.0-beta.1 — Playbook d'exploitation Équipe (GitLab)

Ce guide décrit le déploiement concret d'AIGOV `1.0.0b1` (`1.0.0-beta.1`) dans une équipe de développement utilisant **GitLab** et **OpenCode**, depuis la mise en place de la politique centrale L1 jusqu'à l'usage quotidien par chaque développeur.

---

## 1. Architecture de déploiement GitLab (30 min — Tech Lead / Plateforme)

### 1.1 Créer le dépôt central de politique L1 (séparé des dépôts applicatifs)
Ne placez **jamais** la politique L1 dans le dépôt applicatif audité.

1. Créez un dépôt GitLab protégé (ex. `platform/aigov-l1-policy`), branche `main` protégée (Maintainers uniquement).
2. Commitez `team-policy.json` (partez de `team/policy.json`) contenant :
   - `guides` : règles d'équipe stables (3 à 8 maximum).
   - `checks` : au minimum `secret-scan` (`"value": true`), règles AST (`python-no-call`, `python-no-import`, `ast-grep`) et `forbidden-path`.
   - `require_share_disabled: true` si la politique sécurité interdit le partage de session OpenCode.
   - `allow_executable_plugins: false` (défaut fail-closed).
3. Taguez chaque révision (ex. `v2026.10`) afin que la CI épingle une version immuable.
4. Créez un **Project Access Token** en lecture seule (`read_repository`) sur ce dépôt L1 et enregistrez-le en variable CI masquée au niveau groupe GitLab : `AIGOV_L1_READ_TOKEN`.

### 1.2 Configurer GitLab CI et CODEOWNERS sur le dépôt applicatif
1. Copiez [examples/ci/gitlab-ci.yml](../examples/ci/gitlab-ci.yml) (ou incluez-le via `include: project:` depuis votre dépôt plateforme).
2. Configurez les variables CI :
   - `AIGOV_TEAM_POLICY_REPO` : chemin HTTPS sans schéma (ex. `gitlab.corp.local/platform/aigov-l1-policy.git`)
   - `AIGOV_TEAM_POLICY_REF` : tag ou SHA épinglé (ex. `v2026.10`)
   - `AIGOV_TEAM_POLICY_PATH` : `team-policy.json`
3. Ajoutez `.gitlab/CODEOWNERS` dans le dépôt applicatif :
   ```text
   AGENTS.md @tech-leads
   .agents/** @tech-leads
   ```
4. Créez un **Protected Environment** GitLab nommé `aigov-governance-review` accessible uniquement aux **Maintainers / Tech Leads** pour contrôler le job manuel `aigov:verify-governance-approved`.
5. Activez la règle de merge : pipeline vert requis (`aigov:verify` passe automatiquement sur les MR applicatives ; `aigov:verify-governance-approved` est requis pour valider toute MR modifiant volontairement `.agents/**` ou `AGENTS.md`).

### 1.3 Initialiser le dépôt applicatif (une seule fois)
```bash
export AIGOV_TEAM="/chemin/local/aigov-l1-policy/team-policy.json"
aigov scan --repo . --output /tmp/scan.json
aigov init --repo . --apply [--allow-baseline]
git add AGENTS.md .agents/
git commit -m "chore(aigov): initialize L2 governance and lock v2"
```
Pour le tout premier merge d'adoption sur `main`, lancez la vérification CI avec `--bootstrap`.

---

## 2. Onboarding d'un développeur (2 minutes)

Chaque développeur exécute une seule commande non destructive :

```bash
# 1. Installer AIGOV (stdlib Python 3.11+, aucune dépendance tierce)
pipx install aigov==1.0.0b1   # ou pip install dans le venv de votre choix

# 2. Onboarding en une commande (configure L3, default_team_policy, skill @aigov-workspace et lance doctor)
aigov onboard --repo . --team /chemin/local/aigov-l1-policy/team-policy.json --preset P2 --install-commands
```

Ce que fait `aigov onboard` (strictement local, **0 écriture dans le dépôt Git**) :
- Enregistre `default_team_policy` dans `~/.config/aigov/user.json` pour les commandes locales (jamais utilisé en `--ci`).
- Initialise le workspace L3 du clone (`preset P2` par défaut, librement personnalisable).
- Installe le skill global `@aigov-workspace` dans `~/.agents/skills/aigov-workspace/SKILL.md` (ou `~/.config/opencode/skills/` via `--skill-dir opencode`).
- Installe les commandes slash opt-in (`/aigov-status`, `/aigov-verify`, `/aigov-workflows`) si `--install-commands` est passé.
- Exécute `aigov workspace doctor` : vérifie SQLite (`PRAGMA quick_check`, FTS5, FS local non réseau), cohérence du digest L1, version du skill et présence/config OpenCode (`share='disabled'`).

### Hook pre-commit (recommandé)
Copiez [examples/ci/pre-commit-config.yaml](../examples/ci/pre-commit-config.yaml) en `.pre-commit-config.yaml` puis :
```bash
pre-commit install
```
Chaque commit vérifiera instantanément l'index stagé (`aigov verify --ref INDEX --partial-local`).

---

## 3. Fonctionnement quotidien (P1 à P5)

### Choisir son niveau d'assistance (L3 privé)
| Preset | Usage typique | Cérémonie AIGOV |
|---|---|---|
| **P1** (`free`) | Hotfix, édition ponctuelle, débutants | **Zéro** (hors `AGENTS.md` + `verify --working-tree`) |
| **P2** (`manual`, défaut) | Travail quotidien collaboratif | Légère (`context brief`, validation humaine par jalon) |
| **P3** (`task` + checkpoints) | Feature sur plusieurs sessions | Tâches SQLite, checkpoints, détection de drift Git |
| **P4** (`multi_task` + mémoire M2/M3) | Travail parallèle sur plusieurs sujets | Recherche FTS5/accents, fraîcheur automatique |
| **P5** (`native_subagents`) | Chantiers complexes multi-agents | Missions M4, `mission brief`, board et worktrees isolés |

Changer de preset à tout moment : `aigov workspace preset P3`.
Surcharger une seule tâche (niveau 5) : `aigov task config set autonomy delegated --task TASK-001 --expected-revision 1`.
Ajouter des préférences rédactionnelles personnelles : éditez `~/.config/aigov/workspaces/<clone>/custom.md` (injecté automatiquement dans `context show` et `context brief`, filtré anti-secrets).

### Boucle d'itération rapide (agent & développeur)
1. **Démarrer une session structurée** en 1 seul appel :
   ```bash
   aigov context brief --format markdown --query "<sujet>"
   ```
2. **Avancer dans un workflow composable** :
   ```bash
   aigov context workflow --task TASK-001 --format markdown
   aigov task step discover --done --task TASK-001 --expected-revision 1
   ```
3. **Vérifier le working tree avant même `git add`** (feedback instantané non autoritaire) :
   ```bash
   aigov verify --working-tree
   ```
4. **Avant commit** :
   ```bash
   git add -p
   aigov verify --ref INDEX --partial-local
   ```

---

## 4. Créer et gouverner un Skill projet riche (Markdown natif)

Les skills projet vivent dans `.agents/skills/<skill-id>/` avec des ressources compagnons (`references/`, `templates/`, `examples/`).

```bash
# 1. Créer le squelette (dry-run par défaut, --apply pour écrire)
aigov skill new api-review \
  --description "Revue des contrats REST et pagination" \
  --when-to-use "Modification d'une route HTTP ou d'un schéma OpenAPI" \
  --when-not-to-use "Refactoring purement interne sans impact API" \
  --apply

# 2. Enrichir .agents/skills/api-review/SKILL.md et references/checklist.md
# 3. Valider localement (frontmatter, absence de secrets et d'exécutables)
aigov skill validate api-review

# 4. Ajouter le snippet `policy_entry` dans .agents/project-policy.json puis rafraîchir le lock v2
aigov refresh --apply --approve-governance
git add .agents/ AGENTS.md
git commit -m "chore(aigov): add api-review skill"
```
Dans GitLab, cette MR nécessitera l'approbation CODEOWNERS et le déclenchement du job protégé `aigov:verify-governance-approved`.

---

## 5. Promotion de connaissances collectives (M3 → M5)

1. Un développeur capture un apprentissage vérifié :
   `aigov memory add --scope project --kind pattern "Toujours utiliser des transactions explicites pour ..." --source src/db.py:42 --invalidate-on "src/db.py"`
2. Proposition en M5 :
   `aigov knowledge propose --from MEM-001 --scope project --title "Transactions DB explicites"`
3. Contrôle de fraîcheur et confirmation sur `HEAD` :
   `aigov knowledge proposal check KP-001 --confirm-on-head`
   *(Si le texte est édité via `aigov knowledge proposal edit KP-001 --expected-revision 2 ...`, l'approbation est automatiquement invalidée et un nouveau `check` est requis.)*
4. Publication sur branche MR et revue par l'équipe :
   `aigov knowledge publish KP-001 --expected-revision 2 --apply`

---

## 6. Qualification Gate 0 live sur l'environnement cible (avant pilote)

Avant d'activer `aigov scan --model` ou le déploiement large, le Tech Lead exécute sur un poste pilote authentifié (sur dépôt synthétique temporaire uniquement, **aucune donnée d'entreprise**) :

```bash
python3 scripts/run_gate0.py \
  --live-provider \
  --model <provider/model-interne> \
  --json-out gate0_enterprise_results.json
```

Vérifiez dans `gate0_enterprise_results.json` :
- `G0-01` (`PASS`) : version OpenCode détectée.
- `G0-03` (`PASS`) : découverte native de `.agents/skills/*/SKILL.md`.
- `G0-05` (`PASS`) : refus strict d'écriture/bash sous `deny-all` + confirmation visuelle de zéro URL de partage (`share="disabled"`).
- `G0-07` (`PASS`) : SQLite local non-réseau, schema v2, FTS5 actif, `quick_check=ok`.
- `G0-11` (`PASS`) : `ast-grep >= 0.51.4` mode batch équivalent au mode unitaire (`--ast-grep-mode auto`).

---

## 7. Sauvegarde, diagnostic et dépannage

- **Diagnostic complet** : `aigov workspace doctor`
- **Sauvegarde à chaud SQLite** : `aigov workspace backup --output ~/backups/aigov-$(date +%F).db`
- **Système de fichiers réseau (NFS/SMB)** : AIGOV refuse fail-closed d'ouvrir SQLite sur un montage réseau. Configurez un répertoire local :
  `aigov workspace config set local_data_dir /var/tmp/$USER/aigov --global`
- **Conflit de révision optimiste (exit code 1)** : deux agents/terminaux ont modifié la même tâche en parallèle. Relisez `aigov context brief --task <ID>` et réessayez avec la nouvelle `--expected-revision`.
