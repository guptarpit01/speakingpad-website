#!/usr/bin/env bash
# Usage: commit_and_push.sh "<commit message>" <path>...
# Commits the given paths if they changed and pushes, rebasing and retrying
# if the remote moved in the meantime. A no-op when nothing changed.
set -euo pipefail

message="$1"
shift

git config user.name "SpeakingPad Blog Bot"
git config user.email "blog-bot@speakingpad.in"

existing=()
for path in "$@"; do
  [ -e "$path" ] && existing+=("$path")
done
if [ ${#existing[@]} -eq 0 ]; then
  echo "Nothing to commit (${*} not present)."
  exit 0
fi

git add -- "${existing[@]}"
if git diff --cached --quiet; then
  echo "No changes to commit."
  exit 0
fi
git commit -m "$message"

for attempt in 1 2 3 4 5; do
  if git push; then
    echo "Pushed: $message"
    exit 0
  fi
  echo "Push rejected (attempt ${attempt}/5); rebasing on the latest remote and retrying..."
  sleep $((attempt * 5))
  git pull --rebase
done

echo "Could not push after 5 attempts." >&2
exit 1
