#!/usr/bin/env bash
# Launch the codebase-profiler web UI (http://127.0.0.1:8766) on macOS / Linux.
# First run creates .venv, installs requirements and downloads scc (if not on PATH).
# Needs Python 3.10+ and git. Optional: hg / p4 / svn on PATH for those tabs.
set -euo pipefail
cd "$(dirname "$0")"

command -v git >/dev/null || { echo "git not found. Install it first."; exit 1; }

if [[ ! -x .venv/bin/python ]]; then
  echo "creating .venv..."
  "${PYTHON:-python3}" -m venv .venv
  .venv/bin/python -m pip install -q --upgrade pip
  .venv/bin/python -m pip install -q -r requirements.txt || { rm -rf .venv; echo "pip install failed."; exit 1; }
fi

if ! command -v scc >/dev/null; then
  if [[ ! -x .tools/scc ]]; then
    echo "downloading scc..."
    os=$(uname -s); arch=$(uname -m)
    [[ $arch == aarch64 ]] && arch=arm64
    mkdir -p .tools
    curl -fsSL "https://github.com/boyter/scc/releases/download/v3.7.0/scc_${os}_${arch}.tar.gz" | tar -xz -C .tools scc \
      || { echo "scc download failed. Install it: brew install scc"; exit 1; }
  fi
  export PATH="$PWD/.tools:$PATH"
fi

[[ -f tokens || -f secrets/tokens ]] || echo "note: no tokens file - copy tokens.example to tokens, or paste a token in the UI."

echo "starting UI on http://127.0.0.1:8766  (Ctrl+C to stop)"
PYTHONUNBUFFERED=1 exec .venv/bin/python extract_org_raw_data.py --ui "$@"
