#!/bin/bash
# Install the autoresearch skill and register its MCP server with Ante.
#   ./install.sh            install into $ANTE_HOME (default ~/.ante)
#   ./install.sh --force    replace an existing install
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
home="${ANTE_HOME:-$HOME/.ante}"
dest="$home/skills/autoresearch"
force=0
[ "${1:-}" = "--force" ] && force=1

command -v ante >/dev/null || { echo "ante is not on PATH: https://docs.antigma.ai" >&2; exit 1; }
command -v git >/dev/null || { echo "git is required" >&2; exit 1; }
py="$(command -v python3 || true)"
[ -n "$py" ] || { echo "python3 (3.9 or newer) is required" >&2; exit 1; }
"$py" -c 'import sys; sys.exit(sys.version_info < (3, 9))' || { echo "python3 is older than 3.9" >&2; exit 1; }

if [ -e "$dest" ] && [ "$force" -ne 1 ]; then
  echo "$dest already exists; rerun with --force to replace it" >&2
  exit 1
fi
mkdir -p "$home/skills"
rm -rf "$dest"
cp -R "$here/skill/autoresearch" "$dest"
chmod +x "$dest/scripts/autoresearch_mcp.py"

# Replace any earlier registration, then add the server (stdio, started in the session's folder).
ante mcp remove autoresearch >/dev/null 2>&1 || true
ante mcp add autoresearch "$py" "$dest/scripts/autoresearch_mcp.py" serve

echo "Installed autoresearch $("$py" "$dest/scripts/autoresearch_mcp.py" version) to $dest"
echo "Try it:  python3 $dest/scripts/autoresearch_mcp.py demo /tmp/ar-demo && cd /tmp/ar-demo && ante"
echo "         then type: /autoresearch make top_words faster"
