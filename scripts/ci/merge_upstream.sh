#!/usr/bin/env bash
# Merge an upstream release tag into the current branch.
#
# main holds English versions of upstream's Korean lines, so when upstream
# edits one of those lines the merge conflicts. Those hunks take upstream's
# side; the translation pass that follows turns them back into English.
# Hunks that don't conflict keep this fork's changes.
set -euo pipefail
TAG="${1:?usage: merge_upstream.sh <tag>}"
UPSTREAM_REPO="${UPSTREAM_REPO:-iunius612/StS2-Launcher_Mod_Manager}"
SUMMARY="${GITHUB_STEP_SUMMARY:-/dev/stdout}"
export GIT_AUTHOR_NAME="translation-bot" GIT_COMMITTER_NAME="translation-bot"
export GIT_AUTHOR_EMAIL="translation-bot@users.noreply.github.com"
export GIT_COMMITTER_EMAIL="$GIT_AUTHOR_EMAIL"

REF="refs/upstream/$TAG"
git fetch --no-tags "https://github.com/$UPSTREAM_REPO.git" "+refs/tags/$TAG:$REF"

if git merge-base --is-ancestor "$REF" HEAD; then
    echo "$TAG is already in this branch."
elif git merge --no-ff -m "Merge upstream $TAG" "$REF"; then
    echo "Merged $TAG cleanly."
else
    CONFLICTS="$(git diff --name-only --diff-filter=U)"
    git merge --abort
    git merge --no-ff -X theirs -m "Merge upstream $TAG" "$REF" || {
        echo "::error::$TAG needs a manual merge (file deleted or renamed on one side)."
        git merge --abort
        exit 1
    }
    { echo "Took upstream's side of conflicting hunks in:"; echo '```'; echo "$CONFLICTS"; echo '```'; } >> "$SUMMARY"
fi

VERSION="$(sed -n 's/^export_version_name=//p' android/gradle.properties | tr -d '[:space:]')"
if [ "v$VERSION" != "$TAG" ]; then
    echo "::error::Source says version $VERSION after merging, expected $TAG."
    exit 1
fi
