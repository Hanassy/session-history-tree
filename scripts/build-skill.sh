#!/usr/bin/env sh
# Builds dist/session-history-tree.skill (a zip) for uploading in Claude.ai: Settings > Skills.
set -e
cd "$(dirname "$0")/.."
mkdir -p dist
rm -f dist/session-history-tree.skill
cd plugins/session-history-tree/skills
zip -qr ../../../dist/session-history-tree.skill session-history-tree -x "*/__pycache__/*"
echo "built dist/session-history-tree.skill"
