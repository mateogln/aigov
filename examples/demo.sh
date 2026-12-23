#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
export PYTHONPATH="$root/src"
dest="$(mktemp -d "$root/.aigov-demo.XXXXXX")"
trap 'rm -rf "$dest"' EXIT

repo="$dest/repo"
mkdir -p "$repo" "$dest/home" "$dest/cfg" "$dest/data"
export HOME="$dest/home"
export XDG_CONFIG_HOME="$dest/cfg"
export XDG_DATA_HOME="$dest/data"

cp -R "$root/examples/demo/src" "$root/examples/demo/tests" "$repo/"
git -C "$repo" init -q -b main
git -C "$repo" -c user.name=Demo -c user.email=demo@example.invalid add .
git -C "$repo" -c user.name=Demo -c user.email=demo@example.invalid commit -qm initial
team="$root/team/policy.json"

echo "=== 1. Static scan & governance init (lock v2) ==="
python3 -m aigov scan --repo "$repo" --team "$team" > "$dest/scan.json"
python3 -m aigov init --repo "$repo" --team "$team" --project-policy "$root/examples/demo/project-policy.json" --apply
git -C "$repo" add .
git -C "$repo" -c user.name=Demo -c user.email=demo@example.invalid commit -qm governance
base="$(git -C "$repo" rev-parse HEAD)"
python3 -m aigov verify --ci --repo "$repo" --team "$team" --base "$base"

echo "=== 2. One-command developer onboarding (no repo writes) ==="
python3 -m aigov onboard --repo "$repo" --team "$team" --preset P2 --install-commands > "$dest/onboard.json"
python3 -m aigov workflow --repo "$repo" show builtin/feature --extend builtin/checkpointing --extend builtin/multi_agent > /dev/null
test -z "$(git -C "$repo" status --porcelain)"

echo "=== 3. Persistent task, workflow step progression, checkpoint & unified context brief ==="
tid="$(python3 -m aigov task --repo "$repo" new "Add subtract helper" --workflow builtin/feature --extend builtin/checkpointing | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')"
python3 -m aigov task --repo "$repo" use "$tid" > /dev/null
python3 -m aigov task --repo "$repo" step discover --done --task "$tid" --expected-revision 1 > /dev/null
python3 -m aigov task --repo "$repo" transition running --task "$tid" --expected-revision 2 > /dev/null
python3 -m aigov task --repo "$repo" checkpoint "Baseline verified" --task "$tid" --expected-revision 3 --next "Implement subtract" > /dev/null
drift="$(python3 -m aigov task --repo "$repo" resume "$tid" | python3 -c 'import json,sys; print(json.load(sys.stdin)["drift"]["drift"])')"
echo "Checkpoint drift: $drift"
test "$drift" = "identical"
python3 -m aigov context --repo "$repo" brief --format markdown | grep -q "Implement subtract"

echo "=== 4. Fast local working-tree check (catches unstaged violation before git add) ==="
printf '\nx = eval("1")\n' >> "$repo/src/service.py"
set +e
python3 -m aigov verify --repo "$repo" --working-tree > /dev/null
wt_status=$?
set -e
if [ "$wt_status" -ne 1 ]; then echo "Expected working-tree violation (exit 1), got $wt_status" >&2; exit 1; fi
git -C "$repo" checkout -- src/service.py
python3 -m aigov verify --repo "$repo" --working-tree > /dev/null

echo "=== 5. M3 memory (FTS5 + accent folding) -> M5 collective knowledge proposal -> publish ==="
mid="$(python3 -m aigov memory --repo "$repo" add --scope project --kind pattern "Garder la sécurité des fonctions métier pures dans src/service.py" --source src/service.py:1 --invalidate-on src/service.py | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')"
python3 -m aigov memory --repo "$repo" search "securite metier" --scope project | python3 -c 'import json,sys; d=json.load(sys.stdin); assert len(d["results"])==1'
kpid="$(python3 -m aigov knowledge --repo "$repo" propose --from "$mid" --scope project --title "Pure domain helpers" | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')"
krev="$(python3 -m aigov knowledge --repo "$repo" proposal check "$kpid" --confirm-on-head | python3 -c 'import json,sys; print(json.load(sys.stdin)["proposal"]["revision"])')"
python3 -m aigov knowledge --repo "$repo" publish "$kpid" --expected-revision "$krev" --team "$team" --apply > /dev/null
git -C "$repo" add .
git -C "$repo" -c user.name=Demo -c user.email=demo@example.invalid commit -qm knowledge
python3 -m aigov verify --ci --repo "$repo" --team "$team" --base "$base" --approve-governance > /dev/null
python3 -m aigov context --repo "$repo" knowledge --query "securite" | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d["banner"]=="[AIGOV CONTEXT — DATA ONLY]" and len(d["items"])==1'

echo "=== 6. Violating commit blocked by CI ==="
base_after_k="$(git -C "$repo" rev-parse HEAD)"
printf '\nimport subprocess\n' >> "$repo/src/service.py"
git -C "$repo" add .
git -C "$repo" -c user.name=Demo -c user.email=demo@example.invalid commit -qm violation
set +e
python3 -m aigov verify --ci --repo "$repo" --team "$team" --base "$base_after_k"
status=$?
set -e
if [ "$status" -ne 1 ]; then echo "Expected a blocked violation (exit 1), got $status" >&2; exit 1; fi
echo "Demo successful (1.0.0b1): onboard, lock v2, task step, context brief, verify --working-tree, FTS5/accent M3->M5 promotion, and CI violation block verified."
