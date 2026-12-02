#!/usr/bin/env bash
set -euo pipefail
umask 077

usage() {
  echo 'Usage: release.sh deploy API_SHA WEB_SHA [ENV_FILE]' >&2
  exit 2
}

[[ ${1:-} == deploy && $# -ge 3 && $# -le 4 ]] || usage
api_sha=$2
web_sha=$3
[[ $api_sha =~ ^[a-f0-9]{40}$ && $web_sha =~ ^[a-f0-9]{40}$ ]] || usage
environment=${4:-/etc/zoj/problems.env}
root=${ZOJ_DEPLOY_ROOT:-/opt/zoj}
backend=$root/problems_backend_v1
frontend=$root/problems_frontend_v1
state=$root/.deploy
releases=$root/releases/problems
record=$state/problems.last-good.json

for executable in docker git tar python3 flock; do
  command -v "$executable" >/dev/null || { echo "Missing deployment command: $executable" >&2; exit 1; }
done
[[ -f $environment && -r $environment ]] || { echo 'Problems environment file is unavailable.' >&2; exit 1; }
docker compose version >/dev/null
mkdir -p "$state" "$releases"
exec 9>"$state/problems.lock"
flock -n 9 || { echo 'Another Problems deployment is active.' >&2; exit 1; }

known_clean_source() {
  local repository=$1 revision=$2
  git -C "$repository" cat-file -e "$revision^{commit}"
  git -C "$repository" diff --quiet
  git -C "$repository" diff --cached --quiet
  [[ -z $(git -C "$repository" ls-files --others --exclude-standard) ]] || {
    echo 'The deployment source checkout contains untracked files.' >&2; return 1;
  }
  [[ -n $(git -C "$repository" for-each-ref --contains "$revision" --format='%(refname)' refs/remotes/origin/main refs/heads/main) ]] || {
    echo 'The requested revision is not on a verified main ref.' >&2; return 1;
  }
}
known_clean_source "$backend" "$api_sha"
known_clean_source "$frontend" "$web_sha"

release=$releases/${api_sha:0:12}-${web_sha:0:12}-$(date -u +%Y%m%dT%H%M%SZ)-$$
mkdir -p "$release/api" "$release/web"
git -C "$backend" archive "$api_sha" | tar -x --no-same-owner --same-permissions -C "$release/api"
git -C "$frontend" archive "$web_sha" | tar -x --no-same-owner --same-permissions -C "$release/web"
cp -- "$environment" "$release/environment"
chmod 600 "$release/environment"

compose=()
select_release() {
  local directory=$1 api_revision=$2 web_revision=$3
  export PROBLEMS_API_IMAGE=zoj-problems-api:$api_revision
  export PROBLEMS_WEB_IMAGE=zoj-problems-web:$web_revision
  export PROBLEMS_BACKEND_REVISION=$api_revision
  export PROBLEMS_FRONTEND_REVISION=$web_revision
  export PROBLEMS_WEB_CONTEXT=$directory/web
  compose=(docker compose --project-name zoj-problems --env-file "$directory/environment"
    -f "$directory/api/compose.yaml" -f "$directory/web/deploy/compose.web.yml")
}
select_release "$release" "$api_sha" "$web_sha"
"${compose[@]}" config --quiet
"${compose[@]}" build --pull api web

changed=0
rollback() {
  local failed=$?
  trap - ERR
  if [[ $changed == 1 ]]; then
    echo 'Problems deployment failed; restoring the last healthy images.' >&2
    if [[ -f $record ]]; then
      local previous_dir previous_api previous_web
      readarray -t previous < <(python3 - "$record" "$releases" <<'PY'
import json, pathlib, re, sys
record = json.loads(pathlib.Path(sys.argv[1]).read_text())
directory = pathlib.Path(record['directory']).resolve()
root = pathlib.Path(sys.argv[2]).resolve()
assert directory.parent == root and directory.is_dir()
assert all(re.fullmatch('[a-f0-9]{40}', record[key]) for key in ('api', 'web'))
print(directory)
print(record['api'])
print(record['web'])
PY
)
      if [[ ${#previous[@]} == 3 ]]; then
        previous_dir=${previous[0]}
        previous_api=${previous[1]}
        previous_web=${previous[2]}
        select_release "$previous_dir" "$previous_api" "$previous_web"
        "${compose[@]}" up -d --no-build --wait --wait-timeout 180 api web || true
      else
        echo 'The previous deployment record could not be read; retaining containers for inspection.' >&2
      fi
    else
      # Never remove the named data volume, including after an initial failure.
      "${compose[@]}" stop api web || true
    fi
  fi
  exit "$failed"
}
trap rollback ERR
changed=1
"${compose[@]}" up -d --no-build --wait --wait-timeout 180 api web
"${compose[@]}" exec -T api python -c \
  'import json,sys,urllib.request; data=json.load(urllib.request.urlopen("http://127.0.0.1:8073/api/health", timeout=5)); assert data["status"] == "ok" and data["release"] == sys.argv[1]' "$api_sha"
actual_web=$("${compose[@]}" exec -T web cat /usr/share/nginx/html/release.txt)
[[ $actual_web == "$web_sha" ]]

python3 - "$record" "$release" "$api_sha" "$web_sha" <<'PY'
import json, os, pathlib, sys, tempfile
target = pathlib.Path(sys.argv[1])
data = dict(directory=sys.argv[2], api=sys.argv[3], web=sys.argv[4])
with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=target.parent, prefix='problems.pending.', delete=False) as file:
    json.dump(data, file)
    file.write('\n')
    file.flush()
    os.fsync(file.fileno())
    staged = file.name
os.replace(staged, target)
PY
trap - ERR
echo "Problems deployed: API $api_sha / web $web_sha"
