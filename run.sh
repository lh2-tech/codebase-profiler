#!/usr/bin/env bash
# Launch the codebase-profiler web UI (http://127.0.0.1:8766) on macOS / Linux.
# First run creates .venv, installs requirements and downloads scc (if not on PATH).
# Needs git. Python 3.10+ is used if found, else a pinned standalone Python is downloaded into .tools/python (no admin). Optional: hg / p4 / svn on PATH for those tabs.
set -euo pipefail
cd "$(dirname "$0")"

command -v git >/dev/null || { echo "git not found. Install it first."; exit 1; }

PY_TAG=20261201; PY_VER=3.12.16
pyok() { "$1" -c 'import sys,venv; sys.exit(sys.version_info<(3,10))' >/dev/null 2>&1; }

find_python() {
  local c
  [[ -x .tools/python/bin/python3 ]] && pyok .tools/python/bin/python3 && { echo "$PWD/.tools/python/bin/python3"; return; }
  for c in "${PYTHON:-}" python3.13 python3.12 python3.11 python3.10 python3; do
    [[ -n $c ]] && command -v "$c" >/dev/null || continue
    c=$(command -v "$c")
    # macOS /usr/bin/python3 is a stub that pops up an Xcode installer when the tools are missing
    [[ $c == /usr/bin/python3 && $(uname -s) == Darwin ]] && ! xcode-select -p >/dev/null 2>&1 && continue
    pyok "$c" && { echo "$c"; return; }
  done
}

fetch_python() {
  local os arch triple file sum
  os=$(uname -s); arch=$(uname -m)
  [[ $arch == arm64 ]] && arch=aarch64
  case "$os-$arch" in
    Darwin-aarch64) triple=aarch64-apple-darwin; sum=36a3944fac60849b70a557f7b3ae6bbe71ffd8776a903b836e9517067de83f65;;
    Darwin-x86_64)  triple=x86_64-apple-darwin; sum=67787e702e1deee0e5b718668371b122ae3df669298890c47a5a1b03874b1607;;
    Linux-aarch64)  triple=aarch64-unknown-linux-gnu; sum=75e8448caee1ad84d8ed3b923e7f48046da746b5f944acc9ff0834b5d27d4f67;;
    Linux-x86_64)   triple=x86_64-unknown-linux-gnu; sum=9c494efad4224aa6f6ed2e0083ff26abd2a743c6698451fd99758974b453a617;;
    *) echo "No bundled Python for $os-$arch. Install Python 3.10+ and re-run."; exit 1;;
  esac
  file="cpython-${PY_VER}+${PY_TAG}-${triple}-install_only_stripped.tar.gz"
  echo "Python 3.10+ not found - downloading standalone Python ${PY_VER} (one time, ~20 MB)..."
  mkdir -p .tools
  curl -fsSL "https://github.com/astral-sh/python-build-standalone/releases/download/${PY_TAG}/${file}" -o ".tools/python.tgz" \
    || { echo "Python download failed. Install Python 3.10+ and re-run."; exit 1; }
  local got; got=$(shasum -a 256 .tools/python.tgz | cut -d' ' -f1)
  [[ $got == "$sum" ]] || { rm -f .tools/python.tgz; echo "Python download checksum mismatch."; exit 1; }
  rm -rf .tools/python && tar -xzf .tools/python.tgz -C .tools && rm -f .tools/python.tgz
}

if [[ ! -x .venv/bin/python ]]; then
  PYBIN=$(find_python || true)
  if [[ -z $PYBIN ]]; then fetch_python; PYBIN=$PWD/.tools/python/bin/python3; fi
  echo "creating .venv with $PYBIN ..."
  "$PYBIN" -m venv .venv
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
