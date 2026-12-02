#!/bin/bash
# Remove the autoresearch skill and MCP server registration. Session data in your repos (.auto/,
# autoresearch/* branches) is left alone.
set -euo pipefail
home="${ANTE_HOME:-$HOME/.ante}"
ante mcp remove autoresearch >/dev/null 2>&1 || true
rm -rf "$home/skills/autoresearch"
echo "Removed autoresearch from $home"
