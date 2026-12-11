#!/usr/bin/env bash
# bootstrap.sh — clone code + docs repos, fetch discourse, index one product.
#
# Lives at the tools root:
#
#   tools-root/
#     bootstrap.sh          <- this file
#     mcp/
#     repos/
#     chroma/
#     venv/
#
# Usage:
#   cd <tools-root> && ./bootstrap.sh <product>
#
# Covers code + docs materialization and indexing. Issue/PR sync is handled
# separately by mcp/refresh_all.py (it's slow on first run).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PRODUCT="${1:?usage: bootstrap.sh <product>}"

TOOLS_ROOT="$SCRIPT_DIR"
MCP_DIR="$TOOLS_ROOT/mcp"

# --- resolve everything via Python (single source of truth) ---
eval "$("$TOOLS_ROOT/venv/bin/python" "$MCP_DIR/lib/bootstrap_resolve.py" "$PRODUCT")"

echo "=== $PRODUCT ==="
echo "  has_code:    $HAS_CODE"
echo "  has_docs:    $HAS_DOCS"
echo "  has_issues:  $HAS_ISSUES"

# --- clone code repo (if this product has one) ---
if [ "$HAS_CODE" = "y" ] && [ -n "$CODE_GIT_URL" ]; then
  DEST="$TOOLS_ROOT/repos/$PRODUCT"
  if [ -d "$DEST/.git" ]; then
    echo "[code-clone] already present at $DEST"
  else
    URL="$CODE_GIT_URL"
    if [ "$CODE_PRIVATE" = "true" ] && [[ "$URL" = "https://github.com/"* ]]; then
      URL="${URL/https:\/\/github.com\//git@github.com:}"
    fi
    echo "[code-clone] $URL"
    mkdir -p "$TOOLS_ROOT/repos"
    git clone "$URL" "$DEST" --tags
  fi
else
  echo "[code-clone] no code repo for this product"
fi

# --- clone separate docs repos (docs: list entries that are git repos) ---
if [ -n "$DOCS_GIT_URLS" ]; then
  IFS=',' read -r -a DOCS_URLS <<< "$DOCS_GIT_URLS"
  IFS=',' read -r -a DOCS_SLUGS <<< "$DOCS_REPO_SLUGS"
  IFS=',' read -r -a DOCS_PRIVATES <<< "$DOCS_PRIVATES"
  for i in "${!DOCS_URLS[@]}"; do
    DEST="$TOOLS_ROOT/repos/$PRODUCT/_docs/${DOCS_SLUGS[$i]}"
    URL="${DOCS_URLS[$i]}"
    echo $URL
    echo ${DOCS_PRIVATES[$i]}
    if [ "${DOCS_PRIVATES[$i]}" = "true" ] && [[ "$URL" = "https://github.com/"* ]]; then
      URL="${URL/https:\/\/github.com\//git@github.com:}"
    fi
    if [ -d "$DEST/.git" ]; then
      echo "[docs-clone] already present at $DEST"
    else
      echo "[docs-clone] $URL"
      mkdir -p "$(dirname "$DEST")"
      git clone "$URL" "$DEST" --tags
    fi
  done
else
  echo "[docs-clone] no separate docs repos for this product"
fi

# --- custom code source ---
if [ "$HAS_CUSTOM_CODE" = "y" ] && [ -n "$CUSTOM_CODE_SCRIPT" ]; then
  echo "[custom:code] $CUSTOM_CODE_SCRIPT $CUSTOM_CODE_ARGS"
  AI_PRODUCT="$PRODUCT" AI_KIND="code" \
  AI_OUT_DIR="$TOOLS_ROOT/repos/$PRODUCT/_custom_code" \
  AI_REPOS_DIR="$TOOLS_ROOT/repos" \
  AI_MCP_DIR="$TOOLS_ROOT/mcp" \
  AI_CHROMA_DIR="$TOOLS_ROOT/chroma" \
  AI_ISSUES_DIR="$TOOLS_ROOT/mcp/issues" \
    "$CUSTOM_CODE_SCRIPT" $CUSTOM_CODE_ARGS
fi

# --- custom docs sources ---
if [ "$HAS_CUSTOM_DOCS" = "y" ]; then
  IFS=',' read -r -a DOCS_SCRIPTS <<< "$CUSTOM_DOCS_SCRIPTS"
  IFS=',' read -r -a DOCS_ARGS <<< "$CUSTOM_DOCS_ARGS"
  for i in "${!DOCS_SCRIPTS[@]}"; do
    echo "[custom:docs] ${DOCS_SCRIPTS[$i]} ${DOCS_ARGS[$i]}"
    AI_PRODUCT="$PRODUCT" AI_KIND="docs" \
    AI_OUT_DIR="$TOOLS_ROOT/repos/$PRODUCT/_custom_docs" \
    AI_REPOS_DIR="$TOOLS_ROOT/repos" \
    AI_MCP_DIR="$TOOLS_ROOT/mcp" \
    AI_CHROMA_DIR="$TOOLS_ROOT/chroma" \
    AI_ISSUES_DIR="$TOOLS_ROOT/mcp/issues" \
      "${DOCS_SCRIPTS[$i]}" ${DOCS_ARGS[$i]}
  done
fi

# --- materialize discourse docs (if this product has a discourse source) ---
echo "[discourse] fetching discourse docs (if configured)"
"$TOOLS_ROOT/venv/bin/python" "$MCP_DIR/discourse_fetch.py" "$PRODUCT"

# --- index docs (incremental; covers code.docs_dirs + docs: sources) ---
echo "[index] indexing docs"
"$TOOLS_ROOT/venv/bin/python" "$MCP_DIR/index_all.py"

# --- next steps ---
cat <<EOF

Done. Next steps:
  sudo systemctl enable --now ai-hat@${PRODUCT}
  MCP URL:  http://127.0.0.1:${PORT:-<port>}/mcp

  # first issue/PR sync (slow; daily via cron after):
  "$TOOLS_ROOT/venv/bin/python" "$MCP_DIR/refresh_all.py"
EOF
