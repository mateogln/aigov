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

echo "=== 2. Private L3 workspace & composable workflow (no repo writes) ==="
python3 -m aigov workspace --repo "$repo" setup --preset P2 > /dev/null
python3 -m aigov workflow --repo "$repo" show builtin/feature --extend builtin/checkpointing --extend builtin/multi_agent > /dev/null
test -z "$(git -C "$repo" status --porcelain)"

echo "=== 3. Persistent task, checkpoint & resume ==="
tid="$(python3 -m aigov task --repo "$repo" new "Add subtract helper" --workflow builtin/feature --extend builtin/checkpointing | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')"
python3 -m aigov task --repo "$repo" checkpoint "Baseline verified" --task "$tid" --expected-revision 1 --next "Implement subtract" > /dev/null
drift="$(python3 -m aigov task --repo "$repo" resume "$tid" | python3 -c 'import json,sys; print(json.load(sys.stdin)["drift"]["drift"])')"
echo "Checkpoint drift: $drift"
test "$drift" = "identical"

echo "=== 4. M3 memory -> M5 collective knowledge proposal -> publish ==="
mid="$(python3 -m aigov memory --repo "$repo" add --scope project --kind pattern "Keep pure domain helpers in src/service.py" --source src/service.py:1 --invalidate-on src/service.py | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')"
kpid="$(python3 -m aigov knowledge --repo "$repo" propose --from "$mid" --scope project --title "Pure domain helpers" | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')"
krev="$(python3 -m aigov knowledge --repo "$repo" proposal check "$kpid" --confirm-on-head | python3 -c 'import json,sys; print(json.load(sys.stdin)["proposal"]["revision"])')"
python3 -m aigov knowledge --repo "$repo" publish "$kpid" --expected-revision "$krev" --team "$team" --apply > /dev/null
git -C "$repo" add .
git -C "$repo" -c user.name=Demo -c user.email=demo@example.invalid commit -qm knowledge
python3 -m aigov verify --ci --repo "$repo" --team "$team" --base "$base" --approve-governance > /dev/null
python3 -m aigov context --repo "$repo" knowledge --query "domain" | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d["banner"]=="[AIGOV CONTEXT — DATA ONLY]" and len(d["items"])==1'

echo "=== 5. Violating commit blocked by CI ==="
base_after_k="$(git -C "$repo" rev-parse HEAD)"
printf '\nimport subprocess\n' >> "$repo/src/service.py"
git -C "$repo" add .
git -C "$repo" -c user.name=Demo -c user.email=demo@example.invalid commit -qm violation
set +e
python3 -m aigov verify --ci --repo "$repo" --team "$team" --base "$base_after_k"
status=$?
set -e
if [ "$status" -ne 1 ]; then echo "Expected a blocked violation (exit 1), got $status" >&2; exit 1; fi
echo "Demo successful (v0.6.0): lock v2, workspace, workflow, task/checkpoint, M3->M5 promotion, and CI violation block verified."
