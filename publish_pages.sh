#!/usr/bin/env bash
# Publishes the status pages (web/*.html, *.js, *.css + web/status.json) to the gh-pages branch of
# your repo for GitHub Pages. One commit, amended every time, so the repository stays small.
# Needs a deploy key with write access. Settings (env or edit here):
#   WT_DIR  folder holding web/            (default: the folder of this script)
#   WT_KEY  deploy key                     (default: /root/.ssh/watchtower_deploy)
#   WT_REPO ssh address of your repository (default below)
set -eu
cd "${WT_DIR:-$(cd "$(dirname "$0")" && pwd)}"
R="${WT_REPO:-git@github.com:VickyPulsican/api-watchtower.git}"
D=pages
export GIT_SSH_COMMAND="ssh -i ${WT_KEY:-/root/.ssh/watchtower_deploy} -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
if [ ! -d "$D/.git" ]; then
  rm -rf "$D"
  git clone -q --depth 1 -b gh-pages "$R" "$D" 2>/dev/null || { mkdir -p "$D"; git -C "$D" init -q -b gh-pages; git -C "$D" remote add origin "$R"; }
fi
cp web/*.html web/*.js web/*.css web/status.json "$D/"
touch "$D/.nojekyll"
cd "$D"
git config user.name "api-watchtower"
git config user.email "noreply@users.noreply.github.com"
git add -A
if git rev-parse -q --verify HEAD >/dev/null; then
  git diff --cached --quiet && exit 0
  git commit -q --amend -m "update status"
else
  git commit -q -m "update status"
fi
git push -q --force origin gh-pages
