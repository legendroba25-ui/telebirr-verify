#!/usr/bin/env bash
# Every minute: install a new version of the API when the repository has one.
set -euo pipefail
BASE=/srv/verify
BRANCH=$(cat "$BASE/branch" 2>/dev/null || echo main)
export GIT_SSH_COMMAND="ssh -i /root/.ssh/verify_deploy -o StrictHostKeyChecking=accept-new -o BatchMode=yes"
cd "$BASE/code"
git fetch -q origin "$BRANCH"
[ "$(git rev-parse HEAD)" = "$(git rev-parse FETCH_HEAD)" ] && exit 0
git reset -q --hard FETCH_HEAD
echo "New version: $(git log -1 --format='%h %s')"
bash "$BASE/code/deploy/run.sh"
