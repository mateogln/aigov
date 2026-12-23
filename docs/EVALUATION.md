# Protocole d'évaluation et métriques opt-in (v0.6.0)

`examples/benchmark.csv` est un gabarit vide (aucun résultat inventé). Les mesures sont **agrégées par configuration, jamais par personne**.

## Colonnes obligatoires (v0.1.0) et opt-in (v0.6.0)

- Obligatoires : `config,ticket,resolved,violations,seconds,tokens,human_edits`
- Optionnelles (opt-in) : `resume_seconds,context_bytes_injected,checkpoint_drift_accurate,coordination_overhead_seconds,friction_score` (`friction_score` dans `[1, 5]`)

## Méthode recommandée

1. Épingler la version d'OpenCode, le modèle exact (`provider/model`), les limites de contexte/sortie et la version d'`aigov`.
2. Choisir 10 à 20 tickets représentatifs avec le même SHA de base, tests d'acceptation indépendants et mêmes exigences de sécurité L1/L2/CI.
3. Comparer les configurations (ex. P1 vs P2 vs P3 vs P4 vs P5) en répétitions randomisées (minimum 3 par paire).
4. Exécuter : `aigov benchmark examples/benchmark.csv`.
5. Examiner taux de résolution, médianes de violations, temps, tokens, retouches humaines, temps de reprise, octets injectés, précision de drift, surcoût de coordination et friction.
