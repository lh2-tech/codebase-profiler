"""Shared repo id (spec v1). Stdlib only. Same rules and output in every LH2 tool.

repo_uid    r1-<32 hex>  sha256 of the sorted root-commit SHAs of the default branch (content id)
source_key  s1-<32 hex>  sha256 of the normalised host/path (location id)
Both are None when they cannot be computed safely (see `uid_basis`). Never guesses.
"""
from __future__ import annotations

import hashlib
import re
import subprocess
from typing import Dict, List, Optional, Tuple

ID_VERSION = "1"
FIELDS = ("repo_uid", "source_key", "id_version", "uid_basis", "uid_branch", "root_count")

_SCP = re.compile(r"^(?:[^@/\s]+@)?([^:/\s]+):(?!//)(.+)$")      # git@host:a/b.git
_SCHEME = re.compile(r"^[a-z][a-z0-9+.\-]*://", re.I)
# provider path depth: github owner/repo and bitbucket workspace/slug are 2 segments; GitLab keeps the full namespace
_TWO_SEGMENT_HOSTS = ("github.com", "bitbucket.org")


def _h(tag: str, body: str) -> str:
    return hashlib.sha256(f"{tag}\n{ID_VERSION}\n{body}".encode("utf-8")).hexdigest()[:32]


def normalize_source(remote: Optional[str], host: Optional[str] = None) -> Optional[Tuple[str, str]]:
    """(host, path) lowercase, or None. `remote` is a URL, scp-style address or 'host/path'; with `host` given,
    `remote` may be a bare 'owner/repo' path. Local paths and empty input give None."""
    if not remote or not remote.strip():
        return None
    r = remote.strip()
    h: Optional[str] = (host or "").strip().lower() or None
    if _SCHEME.match(r):
        if r.lower().startswith("file://"):
            return None
        r = _SCHEME.sub("", r, count=1)
        r = r.split("@", 1)[1] if "@" in r.split("/", 1)[0] else r          # user@ (and user:pass@)
        hostpart, _, path = r.partition("/")
        h = hostpart.split(":", 1)[0].lower()                                # port
    else:
        m = _SCP.match(r)
        if m and "/" not in m.group(1) and not r.startswith(("/", ".", "~")):
            h, path = m.group(1).lower(), m.group(2)
        elif h:
            path = r                                                          # bare path, host supplied
        else:
            return None                                                       # local folder / unknown host: never guess
    path = re.sub(r"/{2,}", "/", path.strip().lstrip("/")).rstrip("/")
    path = path[:-4] if path.lower().endswith(".git") else path
    path = path.lower()
    if h in _TWO_SEGMENT_HOSTS:
        path = "/".join(path.split("/")[:2])
    if not h or not path or "/" not in path:
        return None
    return h, path


def source_key(remote: Optional[str], host: Optional[str] = None) -> Optional[str]:
    n = normalize_source(remote, host)
    return None if n is None else "s1-" + _h("source-key", f"{n[0]}/{n[1]}")


def repo_uid(roots: List[str]) -> Optional[str]:
    rs = sorted({r.strip().lower() for r in roots if r and r.strip()})
    if not rs:
        return None
    return "r1-" + _h("repo-uid", "\n".join(rs) + "\n")


def _git(repo: str, *args: str) -> Tuple[int, str]:
    # --no-replace-objects is a global git option: replace refs must never change the roots
    p = subprocess.run(["git", "--no-replace-objects", "-C", repo, *args], capture_output=True, text=True)
    return p.returncode, p.stdout.strip()


def _branch_ref(repo: str, default_branch: Optional[str]) -> Optional[Tuple[str, str]]:
    """(short name, full ref) of the declared default branch, else the branch HEAD points to. Never measured_branch."""
    if default_branch:
        for ref in (f"refs/heads/{default_branch}", f"refs/remotes/origin/{default_branch}"):
            if _git(repo, "rev-parse", "--verify", "--quiet", ref + "^{commit}")[0] == 0:
                return default_branch, ref
    rc, sym = _git(repo, "symbolic-ref", "--quiet", "HEAD")
    if rc == 0 and _git(repo, "rev-parse", "--verify", "--quiet", sym + "^{commit}")[0] == 0:
        return sym.replace("refs/heads/", "", 1), sym
    return None


def compute(repo_path: Optional[str], remote: Optional[str] = None, host: Optional[str] = None,
            default_branch: Optional[str] = None, vcs: str = "git") -> Dict[str, object]:
    """All six id fields for one repo. `repo_path` None or vcs != git -> uid null (basis non-git)."""
    out: Dict[str, object] = {"repo_uid": None, "source_key": source_key(remote, host), "id_version": ID_VERSION,
                              "uid_basis": "non-git", "uid_branch": None, "root_count": 0}
    if vcs != "git" or not repo_path:
        return out
    if _git(repo_path, "rev-parse", "--is-shallow-repository")[1] == "true":
        out["uid_basis"] = "shallow"
        return out
    b = _branch_ref(repo_path, default_branch)
    if b is None:
        out["uid_basis"] = "empty"
        return out
    rc, txt = _git(repo_path, "rev-list", "--max-parents=0", b[1])
    roots = txt.split() if rc == 0 else []
    out.update(uid_branch=b[0], root_count=len(roots), uid_basis="roots" if roots else "empty",
               repo_uid=repo_uid(roots))
    return out
