"""Builds the reproducible fixture repos for the golden vectors (fixed identity, dates, content)."""
import os, subprocess

ENV = {"GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid", "GIT_COMMITTER_NAME": "Fixture",
       "GIT_COMMITTER_EMAIL": "fixture@example.invalid", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
       "PATH": os.environ.get("PATH", "")}


def git(d, *a, date="2020-01-01T00:00:00+0000"):
    env = dict(ENV, GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
    subprocess.run(["git", "-C", d, *a], check=True, capture_output=True, env=env)


def commit(d, name, text, date):
    open(os.path.join(d, name), "w").write(text)
    git(d, "add", name)
    git(d, "commit", "-q", "-m", f"add {name}", date=date)


def init(d, branch="main"):
    os.makedirs(d, exist_ok=True)
    git(d, "init", "-q", "-b", branch)


def build(root):
    """Returns {case: path}."""
    p = {}
    a = os.path.join(root, "one_root"); init(a)
    commit(a, "a.txt", "a\n", "2020-01-01T00:00:00+0000"); commit(a, "b.txt", "b\n", "2020-01-02T00:00:00+0000")
    p["one_root"] = a
    # same content cloned under another org: a clone has identical SHAs
    c = os.path.join(root, "same_clone"); subprocess.run(["git", "clone", "-q", a, c], check=True, capture_output=True, env=ENV)
    p["same_clone"] = c
    t = os.path.join(root, "two_roots"); init(t)
    commit(t, "a.txt", "a\n", "2020-01-01T00:00:00+0000")
    git(t, "checkout", "-q", "--orphan", "other"); git(t, "rm", "-rqf", ".")
    commit(t, "o.txt", "o\n", "2020-01-03T00:00:00+0000")
    git(t, "checkout", "-q", "main")
    git(t, "merge", "-q", "--allow-unrelated-histories", "-m", "merge other", "other", date="2020-01-04T00:00:00+0000")
    p["two_roots"] = t
    # orphan branch must NOT change the uid of the default branch
    g = os.path.join(root, "orphan_extra"); subprocess.run(["git", "clone", "-q", a, g], check=True, capture_output=True, env=ENV)
    git(g, "checkout", "-q", "--orphan", "gh-pages"); git(g, "rm", "-rqf", ".")
    commit(g, "index.html", "x\n", "2020-02-01T00:00:00+0000"); git(g, "checkout", "-q", "main")
    p["orphan_extra"] = g
    e = os.path.join(root, "empty"); init(e)
    p["empty"] = e
    s = os.path.join(root, "shallow"); subprocess.run(["git", "clone", "-q", "--depth", "1", "file://" + a, s], check=True, capture_output=True, env=ENV)
    p["shallow"] = s
    # bare clone: only the default branch locally
    b = os.path.join(root, "bare.git"); subprocess.run(["git", "clone", "-q", "--bare", a, b], check=True, capture_output=True, env=ENV)
    p["bare"] = b
    return p
