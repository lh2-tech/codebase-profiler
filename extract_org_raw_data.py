#!/usr/bin/env python3
"""
Extract org/repo raw inputs (API + full git clone) and write a summary overview.

No LLM / no scoring stages. Raw payloads are JSON/JSONL only; overview is summary.csv.
Clones are deleted before the final zip.

Usage:
  # List orgs/users that installed the GitHub App
  python extract_org_raw_data.py --list-installations

  # Extract via GitHub App (recommended for customer installs)
  python extract_org_raw_data.py --github-app --github-org CustomerOrg --workers 10

  # Or pass installation id explicitly
  python extract_org_raw_data.py --github-app --installation-id 123456 \\
      --github-org CustomerOrg --workers 10

  # Legacy PAT mode
  python extract_org_raw_data.py --github-org CustomerOrg --tokens-file tokens \\
      --github-token-name github-data-token --workers 10
  python extract_org_raw_data.py --gitlab-group my-group --tokens-file tokens --workers 8

  # Resume an interrupted run (skips repos already in summary.csv)
  python extract_org_raw_data.py --resume outputs/raw-extracts/raw-extract-ORG-STAMP

  # Retry only failed/retryable repos from a previous run
  python extract_org_raw_data.py --resume outputs/raw-extracts/raw-extract-ORG-STAMP --retry-failed
"""

from __future__ import annotations

import argparse
import atexit
import base64
import csv
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import hg_metrics
import p4_metrics
import plastic_metrics
import svn_metrics
import vcs_extra
from code_metrics import PR_FIELDS, STRUCTURE_FIELDS, pr_tier_metrics, structure_metrics
import codecommit_api
import commit_dedup
import highlight
import integrity
import pr_signals
import repo_id
import summary_xlsx
from count_merged_prs import (
    GITHUB_RATE_LIMIT_WAIT_SECONDS,
    github_api,
    github_graphql,
    github_headers,
    gitlab_api,
    http_get_json,
    http_post_json,
    paginate_github,
    paginate_gitlab,
    validate_azure_devops_host,
    validate_host,
)
from github_app_auth import (
    DEFAULT_GITHUB_APP_ID,
    DEFAULT_GITHUB_APP_PEM,
    InstallationTokenProvider,
    find_installation_id,
    list_installations,
)

CODING = Path(__file__).resolve().parent
DEFAULT_GITHUB_TOKEN_NAME = "github-data-token"
DEFAULT_GITLAB_TOKEN_NAME = "gitlab_token"
DEFAULT_BITBUCKET_TOKEN_NAME = "bitbucket_token"
DEFAULT_BITBUCKET_EMAIL_NAME = "bitbucket_email"
DEFAULT_AWS_ACCESS_KEY_ID_NAME = codecommit_api.DEFAULT_ACCESS_KEY_ID_NAME
DEFAULT_AWS_SECRET_ACCESS_KEY_NAME = codecommit_api.DEFAULT_SECRET_ACCESS_KEY_NAME
DEFAULT_AWS_SESSION_TOKEN_NAME = codecommit_api.DEFAULT_SESSION_TOKEN_NAME
DEFAULT_AWS_REGION_NAME = codecommit_api.DEFAULT_REGION_NAME
BITBUCKET_API = "https://api.bitbucket.org/2.0"
DEFAULT_AZURE_DEVOPS_TOKEN_NAME = "azure_devops_token"
DEFAULT_AZURE_DEVOPS_HOST = "dev.azure.com"
# 7.1 needs Azure DevOps Services or Azure DevOps Server 2022.1+; older servers need --azure-devops-api-version
# (Server 2020 and 2019: 6.0 and 5.0).
DEFAULT_AZURE_DEVOPS_API_VERSION = "7.1"
AZURE_DEVOPS_API_VERSION = DEFAULT_AZURE_DEVOPS_API_VERSION
AZURE_DEVOPS_API_VERSION_RE = re.compile(r"^\d{1,2}\.\d{1,2}(-preview(\.\d{1,2})?)?$")
AZURE_DEVOPS_MAX_REPO_PAGES = 500
AZURE_DEVOPS_MAX_PR_PAGES = 1000
AZURE_DEVOPS_PR_PAGE_SIZE = 100
# Any non-empty user name works with an Azure DevOps PAT; a fixed one keeps the clone URL redactable.
AZURE_DEVOPS_CLONE_USER = "azure-devops"
GITHUB_APP_TOKEN_KEY = "__github_app_installation_token__"
DEFAULT_CLONE_TIMEOUT_SECONDS = 300
DEFAULT_CLONE_RETRIES = 2
# One last, longer clone try once every normal attempt has timed out or hit a network error; 0 turns it off.
DEFAULT_CLONE_EXTENDED_TIMEOUT_SECONDS = 1200
# Hard ceiling on one clone attempt, however steadily it progresses (the timeouts above are stall limits).
DEFAULT_CLONE_MAX_SECONDS = 4 * 3600
# Extra whole-pipeline passes at the end of a run over repos that failed with a retryable error.
DEFAULT_END_RETRY_PASSES = 1
# Extra whole-pipeline passes at the end of a run over repos that failed with a retryable error.
DEFAULT_END_RETRY_PASSES = 1

# ── large-repo cost controls ────────────────────────────────────────────────
# The per-commit file-churn export (commits.jsonl) is the single most expensive
# git step: it diffs every commit, which explodes on huge, binary-heavy histories
# (e.g. a 14k-commit Android repo read over a slow Docker bind mount). For repos
# past COMMIT_DETAIL_LIMIT commits we export per-file detail for only the most
# recent N and skip rename detection. total_commits, authors, dates and the
# merged-PR markers are unaffected — they come from cheaper full-history calls.
# All three are override-able via env for tuning without a code change.
#   EXTRACT_COMMIT_DETAIL_LIMIT  (0 = never cap; default 5000)
#   EXTRACT_GIT_LOG_TIMEOUT      seconds for git-log steps (default 900)
#   EXTRACT_SCC_TIMEOUT          seconds for scc (default 600)
def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


COMMIT_DETAIL_LIMIT = _env_int("EXTRACT_COMMIT_DETAIL_LIMIT", 0)
GIT_LOG_TIMEOUT_SECONDS = _env_int("EXTRACT_GIT_LOG_TIMEOUT", 900)
SCC_TIMEOUT_SECONDS = _env_int("EXTRACT_SCC_TIMEOUT", 600)
# Cloned repos are measured on the branch with the most recent commit, not the
# platform default (which is often a stale README-only stub while the work
# lives on develop/staging). EXTRACT_USE_DEFAULT_BRANCH=1 restores the old behaviour.
USE_DEFAULT_BRANCH = os.environ.get("EXTRACT_USE_DEFAULT_BRANCH", "").strip().lower() in {
    "1",
    "true",
    "yes",
}
# --local-repos-dir runs measure whatever is checked out. Moving HEAD of someone's own working copy would be intrusive, so the
# same newest-branch rule applies to local repos only when asked (Squirrel measures its own throwaway clones and sets this).
LOCAL_LATEST_BRANCH = os.environ.get("EXTRACT_LOCAL_LATEST_BRANCH", "").strip().lower() in {
    "1",
    "true",
    "yes",
}
RETRYABLE_ERROR_CLASSES = frozenset({"timeout", "rate_limit", "network", "filesystem"})
# Wording git and Python use when a write to the local disk fails (as opposed to the server refusing us).
LOCAL_WRITE_MARKERS = (
    "could not write",
    "unable to write",
    "could not create",
    "unable to create",
    "cannot create",
    "could not open",
    "unable to open",
    "could not lock",
    "unable to unlink",
    "could not set 'core.",
    "errno 13",
    "[errno 1]",
)

BOT_NAME_PATTERNS = [
    re.compile(r, re.I)
    for r in [
        r"\bdependabot\b",
        r"\brenovate\b",
        r"\bsnyk-bot\b",
        r"\bgithub-actions\b",
        r"\bmergify\b",
        r"\bpre-commit-ci\b",
        r"\bwhitesource\b",
        r"\bgreenkeeper\b",
        r"\bimgbot\b",
        r"\b\[bot\]\b",
    ]
]

CLONE_CREDENTIAL_RE = re.compile(r"(https?://)(?:x-access-token|oauth2|x-token-auth|azure-devops):[^@/\s]+@", re.I)
# Anything that can end up in a log line, a traceback or a support bundle goes through redact_secrets().
URL_CREDENTIAL_RE = re.compile(r"(https?://)[^/\s:@'\"]+:[^@/\s'\"]+@", re.I)
TOKEN_SHAPES_RE = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,255}|github_pat_[A-Za-z0-9_]{20,255}|gl[a-z]{2,4}-[A-Za-z0-9_.\-]{20,}"
    r"|ATBB[A-Za-z0-9_\-]{20,}|ATATT[A-Za-z0-9_\-=]{20,}|sk-ant-[A-Za-z0-9_\-]{20,})"
)
AUTH_HEADER_RE = re.compile(r"((?:Authorization|PRIVATE-TOKEN)\s*[:=]\s*(?:(?:Bearer|Basic|token)\s+)?)\S+", re.I)
# AWS: access key ids and ARNs (they carry the account id) can reach a log through a git or boto error.
AWS_KEY_ID_RE = re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{12,}\b")
AWS_ARN_RE = re.compile(r"arn:aws[a-z\-]*:[a-z0-9\-]*:[a-z0-9\-]*:\d*:[^\s'\"]+", re.I)
# Secrets that have no recognisable shape (an Azure DevOps PAT, base64 of ":PAT", an AWS secret key, a session
# token) are registered at run start and masked by value wherever they would appear.
_KNOWN_SECRETS: set[str] = set()


def register_secrets(*values: str) -> None:
    for value in values:
        if value and len(value) >= 8:
            # also the URL-quoted form: git can echo a signed https URL that carries the secret percent-encoded
            _KNOWN_SECRETS.update({value, urllib.parse.quote(value, safe=""), urllib.parse.quote(value)})


def register_azure_devops_pat(token: str) -> None:
    """The PAT, and the base64 forms that travel in the Basic header (``:PAT``; ``user:PAT`` for the clone URL)."""
    token = (token or "").strip()
    if not token:
        return
    register_secrets(
        token,
        *(base64.b64encode(f"{user}:{token}".encode("utf-8")).decode("ascii") for user in ("", AZURE_DEVOPS_CLONE_USER)),
    )


def redact_secrets(text: str) -> str:
    """Mask credentials in free text: user:secret@ in URLs, token-shaped strings, and auth headers."""
    if not text:
        return text
    for secret in tuple(_KNOWN_SECRETS):  # UI handler threads may register while another thread logs
        text = text.replace(secret, "***")
    text = URL_CREDENTIAL_RE.sub(r"\1***:***@", text)
    text = TOKEN_SHAPES_RE.sub("***", text)
    text = AWS_KEY_ID_RE.sub("***", text)
    text = AWS_ARN_RE.sub("arn:***", text)
    return AUTH_HEADER_RE.sub(r"\1***", text)


class RedactingFormatter(logging.Formatter):
    """Formats as usual, then redacts the whole line, traceback included."""

    def format(self, record: logging.LogRecord) -> str:
        return redact_secrets(super().format(record))
GITHUB_MERGE_RE = re.compile(r"^Merge pull request #(\d+) from (\S+)")
GITHUB_SQUASH_RE = re.compile(r"\(#(\d+)\)$")
GITLAB_MR_RE = re.compile(r"See merge request (?:\S+)?!(\d+)")
BITBUCKET_MERGE_RE = re.compile(r"^Merged in (.+) \(pull request #(\d+)\)$")
# Azure DevOps completes a PR with "Merged PR <id>: <title>" (merge commit, squash and semi-linear merge alike);
# TFS/VSTS wrote "Merge pull request <id> from <source> into <target>" (no "#": GitHub's always has one).
AZURE_DEVOPS_MERGE_RE = re.compile(r"^Merged PR (\d+): ?(.*)$")
AZURE_DEVOPS_LEGACY_MERGE_RE = re.compile(r"^Merge pull request (\d+) from (\S+) into (\S+)")


def match_pr_marker(subject: str, body: str, is_merge: bool) -> dict[str, str] | None:
    """The PR/MR a commit message says it merged: number, method, source branch, title and platform; None if no
    numbered marker. One place for every platform's wording, used for git and Mercurial history alike."""
    if match := GITHUB_MERGE_RE.match(subject):
        number, branch = match.groups()
        title = body.strip().splitlines()[0] if body.strip() else subject
        return {"number": number, "method": "merge-commit", "source_branch": branch, "title": title,
                "platform": "github"}
    if match := BITBUCKET_MERGE_RE.match(subject):
        branch, number = match.groups()
        return {"number": number, "method": "merge-commit", "source_branch": branch, "title": subject,
                "platform": "bitbucket"}
    if match := AZURE_DEVOPS_MERGE_RE.match(subject):
        number, title = match.groups()
        return {"number": number, "method": "merge-commit" if is_merge else "squash", "source_branch": "",
                "title": title.strip() or subject, "platform": "azure-devops"}
    if match := AZURE_DEVOPS_LEGACY_MERGE_RE.match(subject):
        number, branch, _target = match.groups()
        return {"number": number, "method": "merge-commit" if is_merge else "squash", "source_branch": branch,
                "title": subject, "platform": "azure-devops"}
    if match := GITLAB_MR_RE.search(body):
        return {"number": match.group(1), "method": "merge-commit", "source_branch": "", "title": subject,
                "platform": "gitlab"}
    if match := GITHUB_SQUASH_RE.search(subject):
        return {"number": match.group(1), "method": "squash", "source_branch": "",
                "title": GITHUB_SQUASH_RE.sub("", subject).strip(), "platform": "github"}
    return None

GITHUB_MERGED_PRS_QUERY = """
query MergedPRs($owner: String!, $name: String!, $cursor: String, $pageSize: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequests(
      states: MERGED,
      first: $pageSize,
      after: $cursor,
      orderBy: {field: UPDATED_AT, direction: DESC}
    ) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number
        title
        bodyText
        url
        createdAt
        mergedAt
        changedFiles
        additions
        deletions
        totalCommentsCount
        author { login __typename }
        labels(first: 20) { nodes { name } }
        commits { totalCount }
        files(first: 60) {
          pageInfo { hasNextPage }
          nodes { path }
        }
        closingIssuesReferences(first: 10) {
          nodes { number title url }
        }
        comments(first: 25) {
          pageInfo { hasNextPage }
          nodes { bodyText createdAt author { login __typename } }
        }
        reviews(first: 25) {
          pageInfo { hasNextPage }
          nodes {
            state
            bodyText
            createdAt
            author { login __typename }
          }
        }
        reviewThreads(first: 30) {
          pageInfo { hasNextPage }
          nodes {
            isResolved
            comments(first: 20) {
              pageInfo { hasNextPage }
              nodes { bodyText path createdAt author { login __typename } }
            }
          }
        }
      }
    }
  }
}
"""

SUMMARY_FIELDS = [
    "org",
    # GitLab: the path between the group and the repo ("a/b"). Bitbucket: the project name. Blank on GitHub.
    "subgroup",
    "project_name",
    "repo",
    # merged_prs: the hosting platform's count of merged PRs/MRs (blank when the platform was not asked: an offline/local run).
    # local_merges: merge and squash commits found in the history; filled only for runs with no hosting platform (an
    # offline/local run, Mercurial, Perforce, SVN, Plastic). Never filled for GitHub/GitLab/Bitbucket/CodeCommit: a merge commit is not a PR.
    "merged_prs",
    "local_merges",
    "languages_breakdown",
    "repo_created_at",
    "last_commit_date",
    "loc",
    "primary_language",
    "size_kb",
    "default_branch",
    "measured_branch",
    "total_commits",
    "first_commit",
    "span_days",
    "recency_days",
    "contributor_count",
    "human_authors",
    "bot_authors",
    "bot_commit_ratio",
    "total_files",
    "has_tests",
    "has_test_runner",
    "has_ci_cd",
    "test_source_loc_pct",
    "has_library_code",
    "open_source_loc_pct",
    "library_modules_loc_pct",
    *PR_FIELDS,
    *STRUCTURE_FIELDS,
    "company_period",
    "codebase_description",
    "industry_domain",
    "vibe_code_signals",
    "repo_type",
    "llm_analysis_error",
    "error",
    "error_class",
    # Filled once at the end of the run (see run_commit_dedup); blank while it is in progress.
    *commit_dedup.DEDUP_FIELDS,
    # Only for a repo above the duplicate threshold (DUPLICATE_THRESHOLD_PCT); blank otherwise.
    *commit_dedup.DETAIL_FIELDS,
    # Repo identity (repo_id.py, spec v1). platform/host come from the run's own settings; blank for local/offline and non-git runs.
    "platform",
    "host",
    *repo_id.FIELDS,
]

TEST_DIR_HINTS = ("test", "tests", "spec", "specs", "__tests__", "androidtest")
# .NET-style test project folders: Foo.Tests, Foo.UnitTests, Foo.IntegrationTests, Foo.Specs.
TEST_DIR_SUFFIXES = (".test", ".tests", ".unittests", ".integrationtests", ".specs")
# Third-party code checked into the repo: its own test folders are not the client's tests.
VENDORED_DIR_NAMES = frozenset({
    "node_modules", "vendor", "bower_components", "pods", "third_party", "thirdparty", "third-party",
})
# CamelCase test classes (FooTest.java, FooTests.cs, FooSpec.scala, FooIT.java, TestFoo.java) are matched
# case-sensitively on these extensions so that Contest.java or Latest.cs are not taken for tests.
CAMEL_TEST_EXTENSIONS = frozenset({
    ".java", ".kt", ".kts", ".scala", ".groovy", ".cs", ".vb", ".fs", ".swift", ".m", ".mm", ".php",
})
CAMEL_TEST_STEM_RE = re.compile(r"^(?:.+[a-z0-9_](?:Tests?|Spec|IT)|Tests?[A-Z_].*)$")
SKIP_WALK_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    "vendor",
    "dist",
    "build",
    ".venv",
    "venv",
    "bower_components",
    "__pycache__",
    ".tox",
    "Pods",
    "Carthage",
    ".gradle",
    "target",
    "bin",
    "obj",
    "packages",
}
LOCAL_PLATFORM_ROOTS = frozenset({"github", "gitlab", "bitbucket", "azure-devops", "codecommit", "local"})
LLM_SEMAPHORE = threading.BoundedSemaphore(3)
LLM_SOURCE_EXTENSIONS = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".java", ".go", ".rs", ".rb", ".php",
    ".cs", ".swift", ".kt", ".scala", ".vue", ".svelte",
}
CODE_LOC_EXTENSIONS = LLM_SOURCE_EXTENSIONS | {
    ".c", ".cc", ".cpp", ".h", ".hpp", ".m", ".mm", ".cshtml", ".aspx",
    ".jsp", ".vue", ".svelte", ".dart", ".groovy", ".kts", ".fs", ".fsx",
}
CI_FILE_NAMES = frozenset(
    {
        ".gitlab-ci.yml",
        ".travis.yml",
        ".drone.yml",
        ".woodpecker.yml",
        "jenkinsfile",
        "azure-pipelines.yml",
        "azure-pipelines.yaml",
        "bitbucket-pipelines.yml",
        "cloudbuild.yaml",
        "cloudbuild.yml",
        "buildkite.yml",
        "codebuild.yml",
    }
)
CI_DIR_HINTS = (
    (".github", "workflows"),
    (".circleci",),
    (".buildkite",),
    (".woodpecker",),
)
TEST_RUNNER_FILE_NAMES = frozenset(
    {
        "jest.config.js",
        "jest.config.cjs",
        "jest.config.mjs",
        "jest.config.ts",
        "vitest.config.js",
        "vitest.config.ts",
        "vitest.config.mjs",
        "karma.conf.js",
        "karma.conf.ts",
        "mocha.opts",
        ".mocharc.js",
        ".mocharc.cjs",
        ".mocharc.json",
        ".mocharc.yml",
        "ava.config.js",
        "ava.config.cjs",
        "pytest.ini",
        "phpunit.xml",
        "phpunit.xml.dist",
        "tox.ini",
        ".rspec",
        "nose2.cfg",
        "conftest.py",
    }
)
TEST_RUNNER_PACKAGE_PATTERNS = [
    re.compile(p, re.I)
    for p in [
        r"\bjest\b",
        r"\bvitest\b",
        r"\bmocha\b",
        r"\bava\b",
        r"\bpytest\b",
        r"\bphpunit\b",
        r"\bnunit\b",
        r"\bxunit\b",
        r"\bmstest\b",
        r"Microsoft\.NET\.Test\.Sdk",
        r"Microsoft\.VisualStudio\.Test",
        r"go test",
    ]
]
LIBRARY_DIR_NAMES = frozenset({"lib", "libs", "library", "libraries"})
# Library/framework/module path segments for LOC % (compiled sheets).
LIBRARY_MODULE_DIR_NAMES = frozenset(
    {
        "node_modules",
        "bower_components",
        ".venv",
        "venv",
        "site-packages",
        "lib",
        "libs",
        "library",
        "libraries",
        "modules",
        "framework",
        "frameworks",
        "packages",
    }
)
# Strong open-source signals (not bare folder-name heuristics).
LICENSE_FILE_NAMES = frozenset(
    {
        "license",
        "license.md",
        "license.txt",
        "license.rst",
        "copying",
        "copying.md",
        "copying.txt",
        "licence",
        "licence.md",
        "licence.txt",
    }
)
OSS_LICENSE_MARKERS = (
    re.compile(r"\bMIT\b"),
    re.compile(r"\bApache(?:\s+License)?(?:\s*,?\s*version\s*)?2(\.0)?\b", re.I),
    re.compile(r"\bBSD[- ][23][- ]Clause\b", re.I),
    re.compile(r"\bBSD\b"),
    re.compile(r"\bISC\b"),
    re.compile(r"\bMPL(?:-|\s+)2(\.0)?\b", re.I),
    re.compile(r"\bGNU\s+(Lesser\s+|Affero\s+)?General\s+Public\s+License\b", re.I),
    re.compile(r"\b(?:LGPL|AGPL|GPL)-?[23](?:\.0)?\b", re.I),
    re.compile(r"\bUnlicense\b", re.I),
    re.compile(r"\bCC0\b", re.I),
    re.compile(r"\bBoost\s+Software\s+License\b", re.I),
    re.compile(r"\bArtistic\s+License\b", re.I),
    re.compile(r"\bZlib\b", re.I),
    re.compile(r"\bEclipse\s+Public\s+License\b", re.I),
    re.compile(r"\bMozilla\s+Public\s+License\b", re.I),
)
PROPRIETARY_LICENSE_MARKERS = (
    re.compile(r"\ball\s+rights\s+reserved\b", re.I),
    re.compile(r"\bproprietary\b", re.I),
    re.compile(r"\bconfidential\b", re.I),
    re.compile(r"\bnot\s+licensed\s+for\b", re.I),
)
SPDX_LINE_RE = re.compile(
    r"SPDX-License-Identifier\s*:\s*([^\n*;]+)",
    re.I,
)
OSS_SPDX_IDS = frozenset(
    {
        "mit",
        "apache-2.0",
        "bsd-2-clause",
        "bsd-3-clause",
        "isc",
        "mpl-2.0",
        "gpl-2.0",
        "gpl-3.0",
        "gpl-2.0-only",
        "gpl-2.0-or-later",
        "gpl-3.0-only",
        "gpl-3.0-or-later",
        "lgpl-2.1",
        "lgpl-3.0",
        "agpl-3.0",
        "unlicense",
        "cc0-1.0",
        "bsl-1.0",
        "zlib",
        "epl-2.0",
        "0bsd",
        "openssl",
    }
)
# (dependency dir name, required sibling/root marker files) — marker proves PM install.
LOCKFILE_BACKED_DEP_DIRS: tuple[tuple[str, frozenset[str]], ...] = (
    ("vendor", frozenset({"composer.lock", "composer.json", "go.mod", "go.sum"})),
    (
        "node_modules",
        frozenset(
            {
                "package-lock.json",
                "yarn.lock",
                "pnpm-lock.yaml",
                "npm-shrinkwrap.json",
                "package.json",
            }
        ),
    ),
    ("pods", frozenset({"podfile.lock", "podfile"})),
    ("bower_components", frozenset({"bower.json"})),
)
CARTHAGE_MARKERS = frozenset({"cartfile.resolved", "cartfile"})


@dataclass(frozen=True)
class LLMConfig:
    api_key: str
    model: str


@dataclass
class RepoTarget:
    platform: str  # github | gitlab | bitbucket | azure-devops | codecommit | local
    org: str
    full_name: str
    meta: dict[str, Any]
    local_path: Path | None = None
    vcs: str = "git"  # git | hg | p4 | plastic | svn (local targets only; p4/plastic/svn read a server, see meta["p4"] / meta["plastic"] / meta["svn"])


def parse_tokens_file(path: Path) -> dict[str, str]:
    if path.is_dir():
        raise ValueError(
            f"Tokens path is a directory, expected a file: {path}. "
            "If Docker created this after a missing bind mount, remove the "
            "directory on the host and copy tokens.example to tokens."
        )
    if not path.is_file():
        raise ValueError(f"Tokens file not found: {path}")
    # The checks above can pass and the read below still fail: a Docker
    # single-file bind mount keeps serving cached stat() attributes after the
    # host file is replaced, so open() raises ENOENT for a path that "exists".
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(
            f"Tokens file could not be read: {path} ({exc.strerror}). "
            "If this is the Docker container, the bind mount for the tokens "
            "file has gone stale — run 'docker compose down && docker compose "
            "up -d' on the host and try again."
        ) from exc
    tokens: dict[str, str] = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        tokens[key.strip()] = value.strip()
    return tokens


def safe_name(name: str) -> str:
    return re.sub(r"[^\w.\-]+", "_", name)


def setup_logger(log_path: Path) -> logging.Logger:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("raw_extract")
    level_name = os.environ.get("EXTRACT_LOG_LEVEL", "INFO").strip().upper()
    level = getattr(logging, level_name, logging.INFO)
    logger.setLevel(level)
    logger.handlers.clear()
    fmt = RedactingFormatter("%(asctime)s %(levelname)s %(message)s")
    fh = logging.FileHandler(log_path, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(fh)
    logger.addHandler(sh)
    return logger


def _tool_version(command: list[str]) -> str:
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=10,
        )
        text = (proc.stdout or proc.stderr or "").strip().splitlines()
        return text[0] if text else f"exit={proc.returncode}"
    except Exception as exc:
        return f"unavailable ({exc})"


def log_runtime_diagnostics(log: logging.Logger, args: argparse.Namespace) -> None:
    """Write environment details useful for support (never includes secrets)."""
    log.info("=== Runtime diagnostics ===")
    log.info("python=%s", sys.version.replace("\n", " "))
    log.info("platform=%s", sys.platform)
    log.info("cwd=%s", Path.cwd())
    log.info("extractor=%s", Path(__file__).resolve())
    log.info("git=%s", _tool_version(["git", "--version"]))
    log.info("scc=%s", _tool_version(["scc", "--version"]))
    log.info("workers=%s", args.workers)
    log.info("clone_timeout=%s", getattr(args, "clone_timeout", DEFAULT_CLONE_TIMEOUT_SECONDS))
    log.info("clone_retries=%s", getattr(args, "clone_retries", DEFAULT_CLONE_RETRIES))
    log.info(
        "clone_extended_timeout=%s", getattr(args, "clone_extended_timeout", DEFAULT_CLONE_EXTENDED_TIMEOUT_SECONDS)
    )
    log.info("end_retry_passes=%s", getattr(args, "end_retry_passes", DEFAULT_END_RETRY_PASSES))
    log.info("github_rate_limit_wait_seconds=%s", GITHUB_RATE_LIMIT_WAIT_SECONDS)
    log.info("resume=%s", getattr(args, "resume", None))
    log.info("offline=%s", bool(args.offline))
    log.info("llm=%s", bool(args.llm))
    if getattr(args, "p4_port", ""):
        log.info("p4_port=%s p4_user=%s p4_paths=%s", args.p4_port, args.p4_user, args.p4_path)
    elif args.offline:
        log.info("local_repos_dir=%s", args.local_repos_dir)
    else:
        log.info("github_host=%s", args.github_host)
        log.info("gitlab_host=%s", args.gitlab_host)
        log.info("github_token_name=%s", args.github_token_name)
        log.info("gitlab_token_name=%s", args.gitlab_token_name)
        log.info("github_org=%s", args.github_org or [])
        log.info("github_accessible=%s", bool(args.github_accessible))
        log.info("gitlab_group=%s", args.gitlab_group or [])
        log.info("gitlab_accessible=%s", bool(args.gitlab_accessible))
        log.info("bitbucket_token_name=%s", args.bitbucket_token_name)
        log.info("bitbucket_workspace=%s", args.bitbucket_workspace or [])
        log.info("bitbucket_repo_count=%s", len(args.bitbucket_repo or []))
        log.info("azure_devops_host=%s", args.azure_devops_host)
        log.info("azure_devops_token_name=%s", args.azure_devops_token_name)
        log.info("azure_devops_org=%s", args.azure_devops_org or [])
        log.info("azure_devops_project=%s", args.azure_devops_project or [])
        log.info("azure_devops_repo_count=%s", len(args.azure_devops_repo or []))
        # Region and repo names only: never a key, secret or session token.
        log.info(
            "codecommit_region=%s codecommit_all=%s codecommit_repo_count=%s",
            getattr(args, "codecommit_region", ""),
            bool(getattr(args, "codecommit_all", False)),
            len(getattr(args, "codecommit_repo", None) or []),
        )
        log.info(
            "github_repo_count=%s gitlab_repo_count=%s",
            len(args.github_repo or []),
            len(args.gitlab_repo or []),
        )
    log.info("output_dir=%s", args.output_dir)
    log.info("=== End diagnostics ===")


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def classify_error(exc: BaseException) -> str:
    """Map an exception to a stable error class for skip/retry decisions."""
    if isinstance(exc, subprocess.TimeoutExpired):
        return "timeout"
    text = str(exc).lower()
    if "timed out" in text or "timeout" in text:
        return "timeout"
    if "429" in text or "rate limit" in text or "secondary rate" in text:
        return "rate_limit"
    # "Permission denied" from our own disk (git could not write the clone it is making) is not a credentials
    # problem: on a Docker Desktop bind mount it is often transient, so it must not end the repo like auth does.
    if ("permission denied" in text or "operation not permitted" in text or "errno 13" in text) and any(
        marker in text for marker in LOCAL_WRITE_MARKERS
    ):
        return "filesystem"
    if any(
        token in text
        for token in (
            "401",
            "403",
            "authentication",
            "permission denied",
            "access denied",
            "bad credentials",
            "invalid token",
        )
    ):
        return "auth"
    if "404" in text or "not found" in text or "does not exist" in text:
        return "not_found"
    if any(
        token in text
        for token in (
            "no space left",
            "disk quota",
            "not enough space",
            "errno 28",
        )
    ):
        return "disk_full"
    if any(
        token in text
        for token in (
            "network",
            "connection",
            "could not resolve",
            "temporary failure",
            "tls",
            "ssl",
            "broken pipe",
            "connection reset",
            "unavailable",
        )
    ):
        return "network"
    return "unknown"


def is_retryable_error_class(error_class: str) -> bool:
    return error_class in RETRYABLE_ERROR_CLASSES


def repo_row_key(org: str, repo: str, subgroup: str = "") -> str:
    """Identity of a summary row. The subgroup is part of it: two GitLab subgroups can hold a repo of the same name."""
    return "/".join(part for part in (org, subgroup, repo) if part).strip("/")


def target_subgroup(target: "RepoTarget") -> str:
    if target.platform == "gitlab" or target.vcs == "p4":
        # p4: full_name is "<depot>/<dir>/…/<name>"; the middle keeps two projects that end in the same name apart.
        return "/".join(target.full_name.strip("/").split("/")[1:-1])
    if target.platform in ("bitbucket", "azure-devops"):
        project = (target.meta or {}).get("project")
        if isinstance(project, dict):
            return str(project.get("name") or project.get("key") or "")
    return ""


def target_row_key(target: "RepoTarget") -> str:
    return repo_row_key(target.org, target.full_name.split("/")[-1], target_subgroup(target))


def row_key(row: dict[str, Any]) -> str:
    return repo_row_key(str(row.get("org") or ""), str(row.get("repo") or ""), str(row.get("subgroup") or ""))


def _row_sort_key(row: dict[str, Any]) -> tuple[str, str, str]:
    return (str(row.get("org")), str(row.get("subgroup") or ""), str(row.get("repo")))


@dataclass
class JobCheckpoint:
    """Persist per-repo progress so interrupted runs can resume."""

    run_dir: Path
    total: int = 0
    created_at: str = ""
    updated_at: str = ""
    status_by_key: dict[str, dict[str, Any]] = field(default_factory=dict)
    rows_by_key: dict[str, dict[str, Any]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def job_path(self) -> Path:
        return self.run_dir / "job.json"

    @property
    def summary_path(self) -> Path:
        return self.run_dir / "summary.csv"

    @classmethod
    def load_or_create(cls, run_dir: Path, total: int) -> "JobCheckpoint":
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        job = cls(run_dir=run_dir, total=total, created_at=stamp, updated_at=stamp)
        if job.job_path.is_file():
            try:
                data = json.loads(job.job_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                data = {}
            if isinstance(data, dict):
                job.created_at = str(data.get("created_at") or stamp)
                job.total = int(data.get("total") or total)
                statuses = data.get("repos") or {}
                if isinstance(statuses, dict):
                    job.status_by_key = {
                        str(key): value
                        for key, value in statuses.items()
                        if isinstance(value, dict)
                    }
        if job.summary_path.is_file():
            with job.summary_path.open(newline="", encoding="utf-8") as handle:
                for row in csv.DictReader(handle):
                    org = str(row.get("org") or "")
                    repo = str(row.get("repo") or "")
                    if not org or not repo:
                        continue
                    key = row_key(row)
                    job.rows_by_key[key] = dict(row)
                    # The percentages describe the whole run, which is about to change: never show the old ones.
                    commit_dedup.blank_rows([job.rows_by_key[key]])
                    if key not in job.status_by_key:
                        error = str(row.get("error") or "").strip()
                        error_class = str(row.get("error_class") or "").strip()
                        if not error_class and error:
                            error_class = "unknown"
                        job.status_by_key[key] = {
                            "status": "failed" if error else "ok",
                            "error_class": error_class,
                            "updated_at": stamp,
                        }
        job.persist()
        return job

    def completed_ok_keys(self) -> set[str]:
        return {
            key
            for key, meta in self.status_by_key.items()
            if meta.get("status") == "ok"
        }

    def failed_keys(self, *, retryable_only: bool = False) -> set[str]:
        failed: set[str] = set()
        for key, meta in self.status_by_key.items():
            if meta.get("status") != "failed":
                continue
            error_class = str(meta.get("error_class") or "unknown")
            if retryable_only and not is_retryable_error_class(error_class):
                continue
            failed.add(key)
        return failed

    def record(self, row: dict[str, Any]) -> None:
        key = row_key(row)
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        error = str(row.get("error") or "").strip()
        error_class = str(row.get("error_class") or "").strip()
        status = "failed" if error else "ok"
        with self._lock:
            self.rows_by_key[key] = dict(row)
            self.status_by_key[key] = {
                "status": status,
                "error_class": error_class,
                "updated_at": stamp,
            }
            self.updated_at = stamp
            self._write_summary_unlocked()
            self._persist_unlocked()

    def rows(self) -> list[dict[str, Any]]:
        with self._lock:
            values = list(self.rows_by_key.values())
        values.sort(key=_row_sort_key)
        return values

    def persist(self) -> None:
        with self._lock:
            self._persist_unlocked()

    def write_summary(self) -> None:
        with self._lock:
            self._write_summary_unlocked()

    def replace_rows(self, rows: list[dict[str, Any]]) -> None:
        with self._lock:
            self.rows_by_key = {}
            for row in rows:
                key = row_key(row)
                if key:
                    self.rows_by_key[key] = dict(row)
            self.updated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            self._write_summary_unlocked()
            self._persist_unlocked()

    def progress_snapshot(self) -> dict[str, Any]:
        with self._lock:
            ok = sum(1 for m in self.status_by_key.values() if m.get("status") == "ok")
            failed = sum(
                1 for m in self.status_by_key.values() if m.get("status") == "failed"
            )
            by_class: dict[str, int] = {}
            for meta in self.status_by_key.values():
                if meta.get("status") != "failed":
                    continue
                error_class = str(meta.get("error_class") or "unknown")
                by_class[error_class] = by_class.get(error_class, 0) + 1
            return {
                "total": self.total,
                "ok": ok,
                "failed": failed,
                "done": ok + failed,
                "error_classes": by_class,
            }

    def _persist_unlocked(self) -> None:
        payload = {
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "total": self.total,
            "progress": {
                "ok": sum(
                    1 for m in self.status_by_key.values() if m.get("status") == "ok"
                ),
                "failed": sum(
                    1
                    for m in self.status_by_key.values()
                    if m.get("status") == "failed"
                ),
                "done": len(self.status_by_key),
            },
            "repos": self.status_by_key,
        }
        write_json(self.job_path, payload)

    def _write_summary_unlocked(self) -> None:
        rows = list(self.rows_by_key.values())
        rows.sort(key=_row_sort_key)
        # local_merges only exists for runs with no hosting platform (Mercurial, Perforce, SVN, Plastic, --offline git):
        # on GitHub/GitLab/Bitbucket/CodeCommit it is always blank, so the column is left out.
        fields = SUMMARY_FIELDS
        if not any(str(r.get("local_merges", "")) != "" for r in rows):
            fields = [f for f in SUMMARY_FIELDS if f != "local_merges"]
        with self.summary_path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)


def is_bot_author(name: str, email: str = "") -> bool:
    return any(p.search(f"{name} {email}") for p in BOT_NAME_PATTERNS)


def is_bot_login(login: str | None, typename: str | None = None) -> bool:
    if typename == "Bot":
        return True
    if not login:
        return False
    low = login.lower()
    return low.endswith("[bot]") or "bot" in low or is_bot_author(login)


def languages_breakdown_str(langs: dict[str, Any]) -> str:
    if not langs:
        return ""
    values = {k: float(v) for k, v in langs.items() if v is not None}
    total = sum(values.values())
    if total <= 0:
        return ""
    parts = []
    for name, val in sorted(values.items(), key=lambda kv: kv[1], reverse=True):
        pct = 100.0 * val / total
        parts.append(f"{name}:{pct:.1f}%")
    return "; ".join(parts)


# ── discovery ───────────────────────────────────────────────────────────────


def list_github_repo_objects(token: str, org: str, host: str) -> list[dict[str, Any]]:
    api = github_api(token, host)
    repos: list[dict[str, Any]] = []
    for kind in (f"orgs/{org}/repos", f"users/{org}/repos"):
        try:
            batch = paginate_github(f"{api}/{kind}?per_page=100&type=all", token)
        except RuntimeError as exc:
            if "HTTP 404" not in str(exc):
                raise
            continue
        if batch:
            repos = batch
            break
    if not repos:
        raise RuntimeError(f"No GitHub repos found for {org!r}")
    return repos


def fetch_github_repo(token: str, full_name: str, host: str) -> dict[str, Any]:
    api = github_api(token, host)
    data, _ = http_get_json(f"{api}/repos/{full_name}", github_headers(token))
    if not isinstance(data, dict):
        raise RuntimeError(f"GitHub repo not found: {full_name}")
    return data


def list_gitlab_project_objects(token: str, group: str, host: str) -> list[dict[str, Any]]:
    api = gitlab_api(host)
    encoded = urllib.parse.quote(group, safe="")
    projects = paginate_gitlab(
        api,
        f"/groups/{encoded}/projects",
        token,
        {"include_subgroups": "true"},
    )
    if not projects:
        raise RuntimeError(f"No GitLab projects found for group {group!r}")
    return projects


def list_gitlab_accessible_project_objects(
    token: str, host: str = "gitlab.com"
) -> list[dict[str, Any]]:
    """Projects the token can access via membership (any group or personal namespace)."""
    api = gitlab_api(host)
    projects = paginate_gitlab(
        api,
        "/projects",
        token,
        {
            "membership": "true",
            "order_by": "path",
            "sort": "asc",
        },
    )
    results = [
        project
        for project in projects
        if isinstance(project, dict) and project.get("path_with_namespace")
    ]
    if not results:
        raise RuntimeError(
            "No GitLab projects found for this token (membership access)."
        )
    return results


def fetch_gitlab_project(token: str, path_with_namespace: str, host: str) -> dict[str, Any]:
    api = gitlab_api(host)
    encoded = urllib.parse.quote(path_with_namespace.strip("/"), safe="")
    data, _ = http_get_json(
        f"{api}/projects/{encoded}",
        {"PRIVATE-TOKEN": token, "User-Agent": "extract-org-raw-data"},
    )
    if not isinstance(data, dict) or not data.get("path_with_namespace"):
        raise RuntimeError(f"GitLab project not found: {path_with_namespace}")
    return data


# ── API raw extracts ────────────────────────────────────────────────────────


def fetch_github_languages(token: str, full_name: str, host: str) -> dict[str, int]:
    api = github_api(token, host)
    data, _ = http_get_json(f"{api}/repos/{full_name}/languages", github_headers(token))
    return data if isinstance(data, dict) else {}


def fetch_github_contributors(token: str, full_name: str, host: str) -> list[dict[str, Any]]:
    api = github_api(token, host)
    return paginate_github(
        f"{api}/repos/{full_name}/contributors?per_page=100&anon=1",
        token,
    )


def fetch_github_merged_prs(token: str, full_name: str, host: str) -> list[dict[str, Any]]:
    owner, name = full_name.split("/", 1)
    nodes: list[dict[str, Any]] = []
    cursor = None
    while True:
        payload = {
            "query": GITHUB_MERGED_PRS_QUERY,
            "variables": {
                "owner": owner,
                "name": name,
                "cursor": cursor,
                "pageSize": 25,
            },
        }
        data = http_post_json(github_graphql(token, host), github_headers(token), payload)
        if data.get("errors"):
            raise RuntimeError(str(data["errors"])[:500])
        repo = (data.get("data") or {}).get("repository")
        if not repo:
            raise RuntimeError(f"Repository not found: {full_name}")
        conn = repo["pullRequests"]
        for node in conn.get("nodes") or []:
            author = node.get("author") or {}
            node["author_is_bot"] = is_bot_login(author.get("login"), author.get("__typename"))
            nodes.append(node)
        page = conn.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            break
        cursor = page.get("endCursor")
    return nodes


def fetch_gitlab_languages(token: str, project_id: int | str, host: str) -> dict[str, float]:
    api = gitlab_api(host)
    data, _ = http_get_json(
        f"{api}/projects/{project_id}/languages",
        {"PRIVATE-TOKEN": token, "User-Agent": "extract-org-raw-data"},
    )
    return data if isinstance(data, dict) else {}


def fetch_gitlab_members(token: str, project_id: int | str, host: str) -> list[dict[str, Any]]:
    api = gitlab_api(host)
    return paginate_gitlab(
        api, f"/projects/{project_id}/members/all", token, {"per_page": "100"}
    )


def fetch_gitlab_merged_mrs(
    token: str, project_id: int | str, host: str
) -> list[dict[str, Any]]:
    api = gitlab_api(host)
    mrs = paginate_gitlab(
        api,
        f"/projects/{project_id}/merge_requests",
        token,
        {"state": "merged", "per_page": "100"},
    )
    headers = {"PRIVATE-TOKEN": token, "User-Agent": "extract-org-raw-data"}
    enriched: list[dict[str, Any]] = []
    for mr in mrs:
        iid = mr.get("iid")
        detail = mr
        try:
            d, _ = http_get_json(
                f"{api}/projects/{project_id}/merge_requests/{iid}",
                headers,
            )
            if isinstance(d, dict):
                detail = d
        except Exception:
            pass
        author = (detail.get("author") or {}).get("username") or ""
        detail["author_is_bot"] = is_bot_login(author)
        try:
            detail["notes"] = paginate_gitlab(
                api,
                f"/projects/{project_id}/merge_requests/{iid}/notes",
                token,
                {"per_page": "100"},
            )
        except Exception:
            detail["notes"] = []
        # Linked issues feed the "rich" PR tier. Keep only identifiers: issue
        # titles and bodies are not needed and do not belong in the archive.
        try:
            closes = paginate_gitlab(
                api,
                f"/projects/{project_id}/merge_requests/{iid}/closes_issues",
                token,
                {"per_page": "100"},
            )
            detail["closes_issues"] = [
                {"iid": i.get("iid"), "web_url": i.get("web_url")} for i in closes
            ]
        except Exception:
            detail["closes_issues"] = []
        # Deliberately NOT fetching /merge_requests/:iid/changes. Each entry in
        # that response carries a `diff` field holding the actual source, which
        # landed in merged_prs.json and shipped inside the deliverable zip --
        # breaking the metadata-only guarantee this tool is built on. The size
        # signal it was providing is already in `changes_count` on the detail
        # above, at no extra request.
        enriched.append(detail)
    return enriched


# ── Bitbucket Cloud ─────────────────────────────────────────────────────────
#
# Bitbucket Cloud has no account-wide discovery (``/workspaces`` is gone and
# ``/repositories`` without a workspace is 410), so a workspace slug is always
# required. REST and git authenticate differently: REST takes ``email:token``
# Basic auth (or a Bearer token when no email is configured, as for workspace
# and repository access tokens); git over HTTPS needs the literal username
# ``x-token-auth``.


def bitbucket_headers(token: str, email: str = "") -> dict[str, str]:
    if email:
        raw = base64.b64encode(f"{email}:{token}".encode("utf-8")).decode("ascii")
        auth = f"Basic {raw}"
    else:
        auth = f"Bearer {token}"
    return {
        "Authorization": auth,
        "Accept": "application/json",
        "User-Agent": "extract-org-raw-data",
    }


def paginate_bitbucket(
    url: str, token: str, email: str = "", *, max_pages: int = 500
) -> list[Any]:
    """Follow Bitbucket's ``next`` links and return every ``values`` item."""
    items: list[Any] = []
    headers = bitbucket_headers(token, email)
    next_url: str | None = url
    for _ in range(max_pages):
        if not next_url:
            break
        data, _hdrs = http_get_json(next_url, headers)
        if not isinstance(data, dict):
            break
        items.extend(data.get("values") or [])
        next_url = data.get("next")
    return items


def list_bitbucket_repo_objects(
    token: str, workspace: str, email: str = ""
) -> list[dict[str, Any]]:
    ws = urllib.parse.quote(workspace.strip("/"), safe="")
    repos = paginate_bitbucket(
        f"{BITBUCKET_API}/repositories/{ws}?pagelen=100&sort=slug", token, email
    )
    repos = [r for r in repos if isinstance(r, dict) and r.get("full_name")]
    if not repos:
        raise RuntimeError(
            f"No Bitbucket repositories found for workspace {workspace!r} "
            "(check the slug and that the token has repository:read)"
        )
    return repos


def fetch_bitbucket_repo(token: str, full_name: str, email: str = "") -> dict[str, Any]:
    data, _ = http_get_json(
        f"{BITBUCKET_API}/repositories/{full_name.strip('/')}",
        bitbucket_headers(token, email),
    )
    if not isinstance(data, dict) or not data.get("full_name"):
        raise RuntimeError(f"Bitbucket repository not found: {full_name}")
    return data


def fetch_bitbucket_merged_prs(
    token: str, full_name: str, email: str = ""
) -> list[dict[str, Any]]:
    prs = paginate_bitbucket(
        f"{BITBUCKET_API}/repositories/{full_name}/pullrequests"
        "?state=MERGED&pagelen=50",
        token,
        email,
    )
    for pr in prs:
        author = pr.get("author") or {}
        login = author.get("nickname") or author.get("display_name") or ""
        pr["author_is_bot"] = is_bot_login(login)
    return prs


# ── Azure DevOps (Services and Server) ─────────────────────────────────────
#
# A PAT goes over HTTP Basic with an empty user name (``base64(":" + PAT)``). The collection URL is
# ``https://{host}/{org}``; an org-level repository listing spans every project. Azure DevOps Server (on-prem)
# keeps its collection in the host path (``server.corp/tfs/DefaultCollection``): then the URLs are
# ``{scheme}://{host}/{collection}/{project}/...`` and the "org" is only a label in full_name. There is no language
# or contributor API (SCC and git authors come from the clone, as on Bitbucket) and the PR list carries no file or
# review data, so PR tiers stay blank. full_name is ``org/project/repo``. Throttling (429/503 with Retry-After)
# is handled by count_merged_prs.http_get_json, shared with GitHub and GitLab.


def validate_azure_devops_api_version(value: str, *, name: str = "--azure-devops-api-version") -> str:
    value = (value or "").strip()
    if not AZURE_DEVOPS_API_VERSION_RE.match(value):
        raise ValueError(f"invalid {name} {value!r}: expected e.g. 7.1 or 6.0")
    return value


def azure_devops_headers(token: str) -> dict[str, str]:
    raw = base64.b64encode(f":{token}".encode("utf-8")).decode("ascii")
    return {
        "Authorization": f"Basic {raw}",
        "Accept": "application/json",
        "User-Agent": "extract-org-raw-data",
        # Azure DevOps Server answers a bad PAT with a 203/302 to a sign-in page unless told to send a 401.
        "X-TFS-FedAuthRedirect": "Suppress",
    }


def azure_devops_split_host(host: str) -> tuple[str, str, str]:
    """(scheme, host[:port], collection path without a leading or trailing slash) of an --azure-devops-host value."""
    host = (host or DEFAULT_AZURE_DEVOPS_HOST).strip().rstrip("/")
    scheme = "http" if host.lower().startswith("http://") else "https"
    bare = re.sub(r"^https?://", "", host, flags=re.I)
    authority, _, path = bare.partition("/")
    return scheme, authority, path.strip("/")


def azure_devops_collection_label(host: str) -> str:
    """The collection name when the host carries one (the last path segment), else blank."""
    path = azure_devops_split_host(host)[2]
    return path.rsplit("/", 1)[-1]


def _azure_devops_path(host: str, org: str, *more: str) -> str:
    """``[collection/]``-prefixed URL path. With a collection in the host the org is only a label."""
    _scheme, _authority, collection = azure_devops_split_host(host)
    parts = [collection] if collection else [urllib.parse.quote(org.strip("/"), safe="")]
    parts += [urllib.parse.quote(p.strip("/"), safe="") for p in more if p]
    return "/".join(p for p in parts if p)


def azure_devops_base(host: str, org: str, project: str = "") -> str:
    """Collection (or project) URL. ``host`` may carry http:// and a collection path for Azure DevOps Server."""
    scheme, authority, _collection = azure_devops_split_host(host)
    return f"{scheme}://{authority}/{_azure_devops_path(host, org, project)}"


def _azure_devops_header(hdrs: dict[str, str], name: str) -> str:
    lowered = name.lower()
    for key, value in (hdrs or {}).items():
        if key.lower() == lowered:
            return str(value)
    return ""


def azure_devops_get_json(url: str, token: str) -> tuple[Any, dict[str, str]]:
    """GET with the PAT. An HTML sign-in page (a bad, expired or under-scoped PAT answers 203/302 to one) is a clear
    authentication error, not a JSON parse failure."""
    try:
        return http_get_json(url, azure_devops_headers(token))
    except ValueError as exc:  # json.JSONDecodeError and UnicodeDecodeError
        raise RuntimeError(
            "Azure DevOps authentication failed (401): Azure DevOps returned a sign-in page, not JSON: "
            "PAT invalid, expired or lacking Code (Read)"
        ) from exc


def azure_devops_repo_full_name(org: str, repo: dict[str, Any]) -> str:
    project = (repo.get("project") or {}).get("name") or ""
    return f"{org}/{project}/{repo.get('name') or ''}"


def list_azure_devops_repo_objects(
    token: str,
    org: str,
    host: str = DEFAULT_AZURE_DEVOPS_HOST,
    project: str = "",
    *,
    max_pages: int = AZURE_DEVOPS_MAX_REPO_PAGES,
    api_version: str = AZURE_DEVOPS_API_VERSION,
) -> list[dict[str, Any]]:
    """Every enabled repository of the org (or one project), following ``x-ms-continuationtoken``."""
    url = f"{azure_devops_base(host, org, project)}/_apis/git/repositories"
    repos: list[dict[str, Any]] = []
    continuation = ""
    complete = False
    for _ in range(max_pages):
        page_url = f"{url}?api-version={api_version}"
        if continuation:
            page_url += f"&continuationToken={urllib.parse.quote(continuation, safe='')}"
        data, hdrs = azure_devops_get_json(page_url, token)
        if isinstance(data, dict):
            repos.extend(r for r in (data.get("value") or []) if isinstance(r, dict))
        continuation = _azure_devops_header(hdrs, "x-ms-continuationtoken")
        if not continuation:
            complete = True
            break
    if not complete:
        # A silently short repository list would make the delivery look complete: stop instead.
        raise RuntimeError(
            f"Azure DevOps repository listing for {org!r} still had more pages after {max_pages}; "
            "refusing to continue with a truncated list"
        )
    repos = [r for r in repos if r.get("name") and not r.get("isDisabled")]
    if not repos:
        scope = f"{org}/{project}" if project else org
        raise RuntimeError(
            f"No Azure DevOps repositories found for {scope!r} "
            "(check the organisation, project and that the PAT has Code (Read))"
        )
    for repo in repos:
        repo["full_name"] = azure_devops_repo_full_name(org, repo)
    return repos


def fetch_azure_devops_repo(
    token: str,
    org: str,
    project: str,
    repo: str,
    host: str = DEFAULT_AZURE_DEVOPS_HOST,
    *,
    api_version: str = AZURE_DEVOPS_API_VERSION,
) -> dict[str, Any]:
    url = (
        f"{azure_devops_base(host, org, project)}/_apis/git/repositories/"
        f"{urllib.parse.quote(repo, safe='')}?api-version={api_version}"
    )
    data, _ = azure_devops_get_json(url, token)
    if not isinstance(data, dict) or not data.get("name"):
        raise RuntimeError(f"Azure DevOps repository not found: {org}/{project}/{repo}")
    if data.get("isDisabled"):
        raise RuntimeError(f"Azure DevOps repository is disabled: {org}/{project}/{repo}")
    data["full_name"] = azure_devops_repo_full_name(org, data)
    return data


def azure_devops_default_branch(meta: dict[str, Any]) -> str:
    """``refs/heads/main`` -> ``main``; blank for an empty repository (it has no defaultBranch yet)."""
    ref = str(meta.get("defaultBranch") or "")
    return ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref


def fetch_azure_devops_merged_prs(
    token: str,
    org: str,
    project: str,
    repo_id: str,
    host: str = DEFAULT_AZURE_DEVOPS_HOST,
    *,
    max_pages: int = AZURE_DEVOPS_MAX_PR_PAGES,
    api_version: str = AZURE_DEVOPS_API_VERSION,
) -> list[dict[str, Any]]:
    """Completed (merged) PRs only: abandoned and active ones are excluded. Paged with $top/$skip, deduplicated by
    pullRequestId (a PR completed while paging shifts the window and would repeat). Hitting ``max_pages`` raises:
    the count is never truncated silently."""
    url = (
        f"{azure_devops_base(host, org, project)}/_apis/git/repositories/"
        f"{urllib.parse.quote(repo_id, safe='')}/pullrequests"
    )
    by_id: dict[Any, dict[str, Any]] = {}
    skip = 0
    complete = False
    for _ in range(max_pages):
        data, _hdrs = azure_devops_get_json(
            f"{url}?searchCriteria.status=completed&$top={AZURE_DEVOPS_PR_PAGE_SIZE}&$skip={skip}"
            f"&api-version={api_version}",
            token,
        )
        page = [p for p in ((data or {}).get("value") or []) if isinstance(p, dict)] if isinstance(data, dict) else []
        for item in page:
            by_id.setdefault(item.get("pullRequestId", item.get("id", id(item))), item)
        if len(page) < AZURE_DEVOPS_PR_PAGE_SIZE:
            complete = True
            break
        skip += AZURE_DEVOPS_PR_PAGE_SIZE
    if not complete:
        raise RuntimeError(
            f"Azure DevOps merged-PR listing for {org}/{project}/{repo_id} still had more pages after "
            f"{max_pages}; refusing to report a truncated PR count"
        )
    prs = [p for p in by_id.values() if str(p.get("status") or "completed").lower() == "completed"]
    for pr in prs:
        pr.setdefault("id", pr.get("pullRequestId"))
        author = pr.get("createdBy") or {}
        login = author.get("uniqueName") or author.get("displayName") or ""
        pr["author_is_bot"] = is_bot_login(login)
    return prs


# ── AWS CodeCommit ──────────────────────────────────────────────────────────
#
# API reads go through boto3 (codecommit_api.py); there is no language or contributor API, so both come from the clone
# (scc / git authors) as on Bitbucket. Clone approach: git runs the ``git-remote-codecommit`` remote helper on a
# ``codecommit::<region>://<repo>`` URL and the helper signs the request with AWS_* variables. Our own URL and argv
# carry no credential and the variables are set in the clone subprocess env only. The helper itself starts
# ``git remote-http`` with a signed URL: the access key id, the session token and a time-limited SigV4 signature are in
# that child's argv (visible in ps while the clone runs); the secret access key never is. The run's git hardening does not
# restrict protocols (no GIT_ALLOW_PROTOCOL / protocol.allow), so the helper is reachable; clone_repo still passes
# ``-c protocol.codecommit.allow=always`` for this one clone so it keeps working if a stricter default is added.
# The cloneUrlHttp + credential-helper alternative was not needed.


def fetch_codecommit_merged_prs(cc: Any, repo_name: str, secrets: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    prs = codecommit_api.fetch_merged_prs(cc, repo_name, secrets)
    for pr in prs:
        pr["author_is_bot"] = is_bot_login((pr.get("author") or {}).get("nickname") or "")
    return prs


def build_codecommit_client(creds: codecommit_api.CodeCommitCreds) -> Any:
    """One codecommit client from one boto3 Session. Registers the secrets for log redaction."""
    register_secrets(*creds.secrets)
    return codecommit_api.make_client(creds, "codecommit", codecommit_api.make_session(creds))


def build_codecommit_context(creds: codecommit_api.CodeCommitCreds) -> codecommit_api.CodeCommitContext:
    """The run's one shared client and the account id (one sts call). Boto3 clients are thread-safe, so every worker
    uses this client: one adaptive rate limiter and one credential resolution for the whole run. The account id is
    registered for redaction by value and is used for the repo identity only."""
    register_secrets(*creds.secrets)
    session = codecommit_api.make_session(creds)
    client = codecommit_api.make_client(creds, "codecommit", session)
    account = codecommit_api.account_id(codecommit_api.make_client(creds, "sts", session), creds.secrets)
    register_secrets(account)
    return codecommit_api.CodeCommitContext(creds=creds, client=client, account_id=account)


# ── git / scc ───────────────────────────────────────────────────────────────


# A client repo (local archive or fresh clone) is untrusted input: a shipped
# .git/hooks/post-checkout or core.fsmonitor in its config would run code on our host.
GIT_HARDEN_ARGS = (
    "-c", "core.hooksPath=/dev/null",
    "-c", "core.fsmonitor=",
    "-c", "core.pager=cat",
    "-c", "core.askPass=",
    "-c", "safe.directory=*",
)


def git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    return {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_PAGER": "cat",
        "GIT_ASKPASS": "",
        **(extra or {}),
    }


def run_git(
    repo: Path,
    *args: str,
    timeout: int = 300,
    log: logging.Logger | None = None,
) -> str:
    """Run a git command in ``repo``.

    Always sets ``safe.directory=*`` so host-mounted clones remain readable inside
    Docker when UID/GID ownership does not match the container user.
    """
    proc = subprocess.run(
        ["git", *GIT_HARDEN_ARGS, "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=git_env(),
    )
    if proc.returncode != 0:
        if log is not None:
            detail = (proc.stderr or proc.stdout or "git failed").strip()
            log.warning("git %s failed in %s: %s", " ".join(args), repo, detail)
        return ""
    return proc.stdout


def probe_local_git(repo: Path, log: logging.Logger) -> bool:
    """Return True when git history is readable; log a clear warning otherwise."""
    proc = subprocess.run(
        ["git", *GIT_HARDEN_ARGS, "-C", str(repo), "rev-list", "--count", "HEAD"],
        capture_output=True,
        text=True,
        timeout=60,
        env=git_env(),
    )
    if proc.returncode == 0 and proc.stdout.strip().isdigit():
        return True
    detail = (proc.stderr or proc.stdout or "git failed").strip()
    log.warning(
        "Local git history unreadable at %s (%s). "
        "If you see 'dubious ownership', the container cannot trust this mount; "
        "this build marks safe.directory=* automatically — rebuild/restart the image, "
        "or run: git config --global --add safe.directory '*'",
        repo,
        detail or "unknown error",
    )
    return False


GIT_PROGRESS_LINE_RE = re.compile(
    r"^(?:remote:\s*)?(?:Enumerating|Counting|Compressing|Receiving|Resolving|Updating files|Checking out"
    r"|Filtering content|Total \d)",
    re.I,
)


def _strip_git_progress(text: str) -> str:
    """Drop git's progress meter lines (they are \\r-separated) so the real error is what remains."""
    lines = re.split(r"[\r\n]+", text)
    return "\n".join(line for line in lines if line.strip() and not GIT_PROGRESS_LINE_RE.match(line.strip()))


def _run_clone_process(
    cmd: list[str],
    *,
    timeout: int,
    env: dict[str, str],
    max_seconds: int = DEFAULT_CLONE_MAX_SECONDS,
) -> subprocess.CompletedProcess[str]:
    """Run ``git clone --progress`` and kill it only when it stops making progress.

    ``timeout`` is a stall limit: the number of seconds git may go without printing anything (its progress meter
    ticks several times a second while data arrives). A slow link or a big repo therefore no longer fails just for
    taking long; one that is truly stuck still fails. ``max_seconds`` is a hard ceiling per attempt.
    The TimeoutExpired raised carries no URL, so no credential can reach a traceback."""
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env)
    assert proc.stderr is not None
    tail = bytearray()
    last_activity = [time.monotonic()]

    def pump() -> None:
        fd = proc.stderr.fileno()
        while True:
            chunk = os.read(fd, 8192)
            if not chunk:
                return
            last_activity[0] = time.monotonic()
            tail.extend(chunk)
            if len(tail) > 65536:
                del tail[:-32768]

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    started = time.monotonic()
    reason = ""
    while True:
        try:
            proc.wait(timeout=1)
            break
        except subprocess.TimeoutExpired:
            pass
        now = time.monotonic()
        if timeout > 0 and now - last_activity[0] > timeout:
            reason = "stall"
        elif max_seconds > 0 and now - started > max_seconds:
            reason = "max"
        if reason:
            proc.kill()
            proc.wait()
            break
    reader.join(timeout=5)
    proc.stderr.close()
    if reason:
        exc = subprocess.TimeoutExpired(cmd="git clone", timeout=timeout if reason == "stall" else max_seconds)
        exc.stalled = reason == "stall"  # type: ignore[attr-defined]
        raise exc
    return subprocess.CompletedProcess(cmd, proc.returncode, "", _strip_git_progress(tail.decode("utf-8", "replace")))


def clone_repo(
    url: str,
    dest: Path,
    timeout: int = DEFAULT_CLONE_TIMEOUT_SECONDS,
    retries: int = DEFAULT_CLONE_RETRIES,
    log: logging.Logger | None = None,
    extended_timeout: int = DEFAULT_CLONE_EXTENDED_TIMEOUT_SECONDS,
    extra_env: dict[str, str] | None = None,
    drop_env: tuple[str, ...] = (),
    allow_protocol: str = "",
) -> None:
    """Clone with a few retries. ``timeout`` is a no-progress limit, not a wall clock (see _run_clone_process), so
    many big clones sharing one link slow down instead of all being killed and restarted from zero together.
    When the last try fails on a timeout or network error, one more runs with ``extended_timeout`` as the stall
    limit; if that fails too the error is raised and the run moves on.

    ``extra_env`` / ``drop_env`` are applied to the clone subprocess only (AWS credentials for CodeCommit: never in our
    URL or argv). ``allow_protocol`` names one remote-helper protocol to allow for this clone (``protocol.<name>.allow``)."""
    attempts = max(1, retries + 1)
    attempt = 0
    attempt_timeout = timeout
    extended_used = False
    while True:
        attempt += 1
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        dest.parent.mkdir(parents=True, exist_ok=True)
        env = git_env({"GIT_LFS_SKIP_SMUDGE": "1"})
        for name in drop_env:
            env.pop(name, None)
        env.update(extra_env or {})
        protocol_args = ("-c", f"protocol.{allow_protocol}.allow=always") if allow_protocol else ()
        timed_out: subprocess.TimeoutExpired | None = None
        try:
            proc = _run_clone_process(
                ["git", *GIT_HARDEN_ARGS, *protocol_args, "clone", "--progress", "--recurse-submodules=0", url, str(dest)],
                timeout=attempt_timeout,
                env=env,
            )
        except subprocess.TimeoutExpired as exc:
            timed_out = exc
        if timed_out is None and proc.returncode == 0:
            return
        if timed_out is not None:
            shutil.rmtree(dest, ignore_errors=True)
            what = (
                f"no progress for {timed_out.timeout}s"
                if getattr(timed_out, "stalled", True)
                else f"still running after {timed_out.timeout}s"
            )
            last_error = RuntimeError(
                f"clone timed out: {what} (attempt {attempt}/{attempts + int(extended_used)})"
            )
        else:
            detail = proc.stderr or proc.stdout or "clone failed"
            detail = redact_secrets(CLONE_CREDENTIAL_RE.sub(r"\1***:***@", detail))
            try:
                shutil.rmtree(dest)
            except FileNotFoundError:
                pass  # git already removed the half-made directory
            except OSError as exc:
                # Not fatal here: process_repo() reports a leftover clone dir if the disk really is full.
                if log is not None:
                    log.warning("Cleanup failed after clone error (disk may be full): %s", exc)
            last_error = RuntimeError(detail[-800:])
        error_class = classify_error(last_error)
        # Auth / not-found will not improve with retries. ``from None``: the TimeoutExpired / git command must never
        # be chained into the traceback, because the command line carries the token-bearing clone URL.
        if error_class in {"auth", "not_found", "disk_full"}:
            raise last_error from None
        if attempt >= attempts:
            if (
                extended_used
                or extended_timeout <= 0
                or not is_retryable_error_class(error_class)
                or error_class == "filesystem"  # a longer stall limit cannot help a local write error
            ):
                raise last_error from None
            extended_used = True
            attempt_timeout = extended_timeout
            if log is not None:
                log.warning(
                    "clone failed %s times (%s); one last try with a %ss no-progress limit: %s",
                    attempts,
                    error_class,
                    extended_timeout,
                    str(last_error)[:200],
                )
        elif log is not None:
            log.warning(
                "clone failed (%s) attempt %s/%s; retrying: %s",
                error_class,
                attempt,
                attempts,
                str(last_error)[:200],
            )
        time.sleep(min(2**attempt, 20))


def github_clone_url(full_name: str, token: str, host: str) -> str:
    if host == "github.com":
        return f"https://x-access-token:{token}@github.com/{full_name}.git"
    return f"https://x-access-token:{token}@{host}/{full_name}.git"


def gitlab_clone_url(full_name: str, token: str, host: str) -> str:
    host = host.rstrip("/")
    scheme = "http://" if host.startswith("http://") else "https://"
    bare = host.replace("https://", "").replace("http://", "")
    return f"{scheme}oauth2:{token}@{bare}/{full_name}.git"


def bitbucket_clone_url(full_name: str, token: str) -> str:
    return f"https://x-token-auth:{token}@bitbucket.org/{full_name}.git"


def azure_devops_remote_url(full_name: str, host: str = DEFAULT_AZURE_DEVOPS_HOST, auth: str = "") -> str:
    """https://[auth@]{host}/[{collection}/]{org}/{project}/_git/{repo}; names are URL-encoded (project/repo may hold
    spaces). With a collection in the host (Azure DevOps Server) the org segment is left out."""
    org, project, repo = (urllib.parse.quote(p, safe="") for p in full_name.strip("/").split("/", 2))
    scheme, authority, collection = azure_devops_split_host(host)
    lead = collection or org
    return f"{scheme}://{auth}{authority}/{lead}/{project}/_git/{repo}"


def azure_devops_clone_url(full_name: str, token: str, host: str = DEFAULT_AZURE_DEVOPS_HOST) -> str:
    """Clone URL with the PAT as the password."""
    auth = f"{AZURE_DEVOPS_CLONE_USER}:{urllib.parse.quote(token, safe='')}@"
    return azure_devops_remote_url(full_name, host, auth)


def client_branch_for(repo: Path) -> str:
    """The branch the client's summary names for this local repo: EXTRACT_LOCAL_BRANCH_MAP is a JSON file {repo dir name: branch}
    (names case-insensitive). Unreadable or malformed files are ignored."""
    path = os.environ.get("EXTRACT_LOCAL_BRANCH_MAP", "").strip()
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    want = {str(k).lower(): v for k, v in data.items() if isinstance(v, str)}.get(repo.name.lower(), "")
    return want.strip()


def checkout_client_branch(repo: Path, branch: str, log: logging.Logger | None = None) -> str:
    """Check out the client's branch if this repo has it (own branch, else origin's); return its name, "" if it cannot."""
    for ref, args in (
        (f"refs/heads/{branch}", [branch]),
        (f"refs/remotes/origin/{branch}", ["-B", branch, f"origin/{branch}"]),
    ):
        try:
            run_git(repo, "show-ref", "--verify", "--quiet", ref)
        except Exception:  # noqa: BLE001 - that ref does not exist here
            continue
        proc = subprocess.run(
            ["git", *GIT_HARDEN_ARGS, "-C", str(repo), "checkout", "-q", *args],
            capture_output=True,
            text=True,
            timeout=GIT_LOG_TIMEOUT_SECONDS,
            env=git_env({"GIT_LFS_SKIP_SMUDGE": "1"}),
        )
        if proc.returncode == 0:
            if log is not None:
                log.info("measuring the client's branch %s", branch)
            return branch
        if log is not None:
            log.warning("could not check out the client's branch %s: %s", branch, (proc.stderr or "")[-200:])
        return ""
    return ""


def select_latest_branch(
    repo: Path, default_branch: str = "", log: logging.Logger | None = None, local: bool = False
) -> str:
    """Check out the remote branch with the newest commit; return its name.

    The clone checks out only the platform default, which can be a stale stub
    while the real history sits on other branches. LOC, language, commit and
    author stats are all read from HEAD, so moving HEAD fixes them together.
    Ties go to the default branch. Returns "" if nothing could be selected, in
    which case HEAD is left untouched.

    `local`: a --local-repos-dir repo. A clone of an export has refs/remotes/origin/* and is handled as above; a repo with no
    remote-tracking refs falls back to its own branches (refs/heads/*).
    """
    prefix = "refs/remotes/origin/"
    try:
        out = run_git(
            repo,
            "for-each-ref",
            "--sort=-committerdate",
            "--format=%(refname)\t%(committerdate:unix)",
            prefix,
        )
        if local and not out.strip():
            prefix = "refs/heads/"
            out = run_git(
                repo,
                "for-each-ref",
                "--sort=-committerdate",
                "--format=%(refname)\t%(committerdate:unix)",
                prefix,
            )
    except Exception as exc:  # noqa: BLE001 - never fail a repo over branch choice
        if log is not None:
            log.warning("branch selection skipped (for-each-ref failed): %s", exc)
        return ""
    candidates: list[tuple[int, str]] = []
    for line in out.splitlines():
        ref, _, ts = line.partition("\t")
        name = ref[len(prefix):] if ref.startswith(prefix) else ""
        if not name or name == "HEAD" or not ts.strip().isdigit():
            continue
        candidates.append((int(ts), name))
    if not candidates:
        return ""
    newest = max(ts for ts, _ in candidates)
    tied = [name for ts, name in candidates if ts == newest]
    chosen = default_branch if default_branch in tied else tied[0]
    try:
        current = run_git(repo, "symbolic-ref", "--short", "HEAD").strip()
    except Exception:  # noqa: BLE001 - detached HEAD
        current = ""
    if chosen != current:
        try:
            proc = subprocess.run(
                ["git", *GIT_HARDEN_ARGS, "-C", str(repo), "checkout", "-q",
                 *(["-B", chosen, f"origin/{chosen}"] if prefix.startswith("refs/remotes/") else [chosen])],
                capture_output=True,
                text=True,
                timeout=GIT_LOG_TIMEOUT_SECONDS,
                env=git_env({"GIT_LFS_SKIP_SMUDGE": "1"}),
            )
            if proc.returncode != 0:
                raise RuntimeError((proc.stderr or proc.stdout or "checkout failed")[-300:])
        except Exception as exc:  # noqa: BLE001
            if log is not None:
                log.warning("could not check out %s, staying on %s: %s", chosen, current, exc)
            return current
        if log is not None:
            log.info("measuring branch %s (default %s)", chosen, default_branch or current)
    return chosen


def aggregate_git_stats(repo: Path) -> dict[str, Any]:
    total_s = run_git(repo, "rev-list", "--count", "HEAD").strip()
    total_commits = int(total_s) if total_s.isdigit() else 0

    root_sha = run_git(repo, "rev-list", "--max-parents=0", "HEAD").strip().splitlines()
    first = ""
    if root_sha:
        first = run_git(repo, "log", "-1", "--pretty=format:%aI", root_sha[0]).strip()
    last = run_git(repo, "log", "-1", "--pretty=format:%aI").strip()

    authors: list[dict[str, Any]] = []
    for line in run_git(repo, "shortlog", "-sne", "HEAD").splitlines():
        line = line.strip()
        m = re.match(r"^\s*(\d+)\s+(.*?)\s+<(.+)>\s*$", line)
        if not m:
            continue
        count, name, email = m.groups()
        authors.append(
            {
                "name": name,
                "email": email,
                "commits": int(count),
                "is_bot": is_bot_author(name, email),
            }
        )
    human = [a for a in authors if not a["is_bot"]]
    bots = [a for a in authors if a["is_bot"]]
    bot_commit_count = sum(a["commits"] for a in bots)
    bot_ratio = bot_commit_count / total_commits if total_commits else 0.0

    recency_days = None
    span_days = None
    if last:
        try:
            last_dt = datetime.fromisoformat(last)
            recency_days = (
                datetime.now(timezone.utc) - last_dt.astimezone(timezone.utc)
            ).days
        except ValueError:
            pass
    if first and last:
        try:
            span_days = (
                datetime.fromisoformat(last) - datetime.fromisoformat(first)
            ).days
        except ValueError:
            pass

    return {
        "total_commits": total_commits,
        "first_commit": first or None,
        "last_commit": last or None,
        "span_days": span_days,
        "recency_days": recency_days,
        "human_authors": len(human),
        "bot_authors": len(bots),
        "bot_commit_count": bot_commit_count,
        "bot_commit_ratio": round(bot_ratio, 4),
        "authors": authors[:50],
    }


def export_commits_jsonl(
    repo: Path,
    out_path: Path,
    *,
    total_commits: int | None = None,
    max_commits: int = COMMIT_DETAIL_LIMIT,
    timeout: int = GIT_LOG_TIMEOUT_SECONDS,
    log: logging.Logger | None = None,
) -> int:
    """Write per-commit file churn as JSONL.

    For very large histories, cap the *detailed* export to the most recent
    ``max_commits`` commits and skip rename detection — the two changes that make
    a huge, binary-heavy repo finish cheaply. Full totals/authors/dates come from
    ``aggregate_git_stats`` and are unaffected; a sibling ``commits_detail_meta``
    records the cap so nothing is silently truncated.
    """
    pretty = "--pretty=format:COMMIT\t%H\t%aN\t%aE\t%aI\t%s"
    capped = False
    if max_commits and max_commits > 0:
        if total_commits is None:
            counted = run_git(repo, "rev-list", "--count", "HEAD", log=log).strip()
            total_commits = int(counted) if counted.isdigit() else 0
        if total_commits and total_commits > max_commits:
            capped = True
    if capped:
        log_args = ["log", f"-n{max_commits}", "--no-renames", pretty, "--numstat"]
    else:
        log_args = ["log", pretty, "--numstat"]
    text = run_git(repo, *log_args, timeout=timeout, log=log)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    current: dict[str, Any] | None = None
    with out_path.open("w", encoding="utf-8") as fh:
        for line in text.splitlines():
            if line.startswith("COMMIT\t"):
                if current is not None:
                    fh.write(json.dumps(current, ensure_ascii=False) + "\n")
                    count += 1
                _, sha, name, email, date, subject = line.split("\t", 5)
                current = {
                    "sha": sha,
                    "author_name": name,
                    "author_email": email,
                    "author_date": date,
                    "subject": subject,
                    "is_bot": is_bot_author(name, email),
                    "files": [],
                    "additions": 0,
                    "deletions": 0,
                }
                continue
            if not line.strip() or current is None:
                continue
            parts = line.split("\t")
            if len(parts) != 3:
                continue
            add_s, del_s, path = parts
            add_n = int(add_s) if add_s.isdigit() else 0
            del_n = int(del_s) if del_s.isdigit() else 0
            current["files"].append(
                {"path": path, "additions": add_n, "deletions": del_n}
            )
            current["additions"] += add_n
            current["deletions"] += del_n
        if current is not None:
            fh.write(json.dumps(current, ensure_ascii=False) + "\n")
            count += 1
    if capped:
        if log is not None:
            log.warning(
                "commits.jsonl: exported per-file detail for the most recent %s of "
                "%s commits (large history, cost cap); totals/authors/dates are complete.",
                max_commits,
                total_commits,
            )
        write_json(
            out_path.parent / "commits_detail_meta.json",
            {
                "capped": True,
                "total_commits": total_commits,
                "detail_commits_exported": count,
                "detail_limit": max_commits,
                "rename_detection": False,
                "note": (
                    "Per-commit file churn was limited to the most recent commits to "
                    "keep cost bounded on a large history. total_commits, authors, "
                    "dates and merged-PR markers reflect the FULL history."
                ),
            },
        )
    return count


def run_scc(repo: Path) -> dict[str, Any]:
    if not shutil.which("scc"):
        raise RuntimeError("scc not found on PATH")
    proc = subprocess.run(
        ["scc", "--by-file", "--format", "json", str(repo)],
        capture_output=True,
        text=True,
        timeout=SCC_TIMEOUT_SECONDS,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "scc failed")[-500:])
    data = json.loads(proc.stdout or "[]")
    if not isinstance(data, list):
        return {"loc": 0, "by_language": {}, "raw": data}
    by_lang: dict[str, int] = {}
    loc = 0
    files: list[tuple[str, int]] = []
    for row in data:
        name = row.get("Name") or row.get("name") or "Unknown"
        code = int(row.get("Code") or row.get("code") or 0)
        by_lang[name] = by_lang.get(name, 0) + code
        loc += code
        # Per-file rows feed test_source_loc_pct only; they are dropped so scc.json holds no file names.
        for entry in row.pop("Files", None) or []:
            location = entry.get("Location") or entry.get("Filename") or ""
            try:
                relative = Path(location).resolve().relative_to(repo.resolve()).as_posix()
            except (OSError, ValueError):
                relative = location.replace("\\", "/")
            files.append((relative, int(entry.get("Code") or 0)))
    return {"loc": loc, "by_language": by_lang, "raw": data, "files": files}


def scc_languages_breakdown(scc: dict[str, Any]) -> tuple[str, str]:
    """Return (primary_language, percentage breakdown) from SCC code LOC."""
    by_language = {
        str(name): int(code)
        for name, code in (scc.get("by_language") or {}).items()
        if int(code) > 0
    }
    total = sum(by_language.values())
    if not total:
        return "", ""
    ordered = sorted(by_language.items(), key=lambda item: (-item[1], item[0]))
    return (
        ordered[0][0],
        "; ".join(
            f"{name}:{100 * code / total:.1f}%" for name, code in ordered
        ),
    )


def working_tree_size_kb(repo: Path) -> int:
    """Size of checked-out files only; excludes git metadata and common build output."""
    total_bytes = 0
    for root, dirs, files in os.walk(repo):
        dirs[:] = [directory for directory in dirs if directory not in SKIP_WALK_DIRS]
        for filename in files:
            try:
                total_bytes += (Path(root) / filename).stat().st_size
            except OSError:
                continue
    return round(total_bytes / 1024)


def detect_merged_prs_from_git(repo: Path) -> list[dict[str, str]]:
    """Recover merge/squash PR/MR markers from Git history without API access."""
    text = run_git(
        repo,
        "log",
        "--pretty=format:%H%x1f%aI%x1f%an%x1f%ae%x1f%P%x1f%s%x1f%b%x1e",
        timeout=GIT_LOG_TIMEOUT_SECONDS,
    )
    records: dict[str, dict[str, str]] = {}
    for raw_record in text.split("\x1e"):
        fields = raw_record.strip("\n").split("\x1f")
        if len(fields) < 6:
            continue
        sha, date, author_name, author_email, parents, subject = fields[:6]
        body = fields[6] if len(fields) > 6 else ""
        marker = match_pr_marker(subject, body, is_merge=len(parents.split()) > 1)
        if not marker:
            continue
        number = marker["number"]
        if number in records and records[number]["method"] == "merge-commit":
            continue
        records[number] = {
            "pr_number": number,
            "method": marker["method"],
            "source_branch": marker["source_branch"],
            "title": marker["title"],
            "merged_at": date,
            "merged_by_name": author_name,
            "merged_by_email": author_email,
            "merge_commit": sha,
            "platform": marker["platform"],
        }
    # Numbered markers alone undercount: merge commits without a PR/MR number in
    # the message (plain ``git merge``, Bitbucket UI merges with edited subjects)
    # are still merged work, so add every merge commit not already counted.
    counted = {record["merge_commit"] for record in records.values()}
    extra = [
        merge
        for merge in unnumbered_merge_commits(repo)
        if merge["merge_commit"] not in counted
    ]
    return sorted(
        [*records.values(), *extra], key=lambda record: record["merged_at"]
    )


def detect_merged_prs_from_hg(repo: Path) -> list[dict[str, str]]:
    """Mercurial twin of ``detect_merged_prs_from_git``.

    Same numbered-marker patterns (Bitbucket "pull request #N" is the common one
    in hg history, GitHub/GitLab text survives ``hg convert``), then every merge
    changeset not already counted.
    """
    records: dict[str, dict[str, str]] = {}
    merges: list[dict[str, str]] = []
    for c in hg_metrics.iter_commits(repo, with_body=True, timeout=GIT_LOG_TIMEOUT_SECONDS):
        subject, body = c["subject"], c["body"]
        marker = match_pr_marker(subject, body, is_merge=bool(c["is_merge"])) or {}
        number = marker.get("number", "")
        record = {
            "pr_number": number,
            "method": marker.get("method") or "merge-commit-unnumbered",
            "source_branch": marker.get("source_branch", ""),
            "title": marker.get("title", subject),
            "merged_at": c["date"],
            "merged_by_name": c["name"],
            "merged_by_email": c["email"],
            "merge_commit": c["sha"],
            "platform": marker.get("platform", ""),
        }
        if number:
            if number in records and records[number]["method"] == "merge-commit":
                continue
            records[number] = record
        elif c["is_merge"]:
            merges.append(record)
    counted = {r["merge_commit"] for r in records.values()}
    extra = [m for m in merges if m["merge_commit"] not in counted]
    return sorted([*records.values(), *extra], key=lambda r: r["merged_at"])


def unnumbered_merge_commits(repo: Path) -> list[dict[str, str]]:
    """Merge commits without PR/MR numbers in their message.

    Legacy GitLab repositories often merge branches directly, so the only
    evidence of a review cycle is the merge commit itself.
    """
    text = run_git(
        repo,
        "log",
        "--merges",
        "--pretty=format:%H%x1f%aI%x1f%an%x1f%ae%x1f%s%x1e",
        timeout=600,
    )
    records: list[dict[str, str]] = []
    for raw_record in text.split("\x1e"):
        fields = raw_record.strip("\n").split("\x1f")
        if len(fields) < 5:
            continue
        sha, date, author_name, author_email, subject = fields[:5]
        records.append(
            {
                "pr_number": "",
                "method": "merge-commit-unnumbered",
                "source_branch": "",
                "title": subject,
                "merged_at": date,
                "merged_by_name": author_name,
                "merged_by_email": author_email,
                "merge_commit": sha,
                "platform": "",
            }
        )
    return sorted(records, key=lambda record: record["merged_at"])




def detect_tests(repo: Path) -> bool:
    for root, dirs, files in os.walk(repo):
        dirs[:] = [d for d in dirs if d not in SKIP_WALK_DIRS]
        base = Path(root).name.lower()
        if any(hint in base for hint in TEST_DIR_HINTS):
            return True
        for f in files:
            fl = f.lower()
            if (
                fl.startswith("test_")
                or fl.endswith("_test.py")
                or fl.endswith(".spec.ts")
                or fl.endswith(".spec.js")
                or fl.endswith("_test.go")
                or fl.endswith("test.java")
            ):
                return True
    return False


def _path_is_test(relative: str) -> bool:
    """True for a test file, judged from its path alone (folder names and file-name conventions)."""
    original_parts = relative.replace("\\", "/").split("/")
    parts = [part.lower() for part in original_parts]
    folders = parts[:-1]
    if any(part in VENDORED_DIR_NAMES for part in folders):
        return False
    if any(part in TEST_DIR_HINTS or part.endswith(TEST_DIR_SUFFIXES) for part in folders):
        return True
    original_name = original_parts[-1] if original_parts else relative
    name = original_name.lower()
    stem, ext = os.path.splitext(name)
    if name == "conftest.py" or stem.startswith("test_"):
        return True
    if stem.endswith(("_test", "_tests", "_spec")):
        return True
    if stem.endswith((".test", ".spec")):
        return True
    if ext in CAMEL_TEST_EXTENSIONS and CAMEL_TEST_STEM_RE.match(os.path.splitext(original_name)[0]):
        return True
    return False

def count_total_files(repo: Path) -> int:
    """Count files excluding .git and common dependency/build module directories."""
    total = 0
    for root, dirs, files in os.walk(repo):
        dirs[:] = [directory for directory in dirs if directory not in SKIP_WALK_DIRS]
        total += len(files)
    return total


def detect_ci_cd(repo: Path) -> bool:
    """True when common CI/CD config files or workflow directories are present."""
    for dir_parts in CI_DIR_HINTS:
        if (repo.joinpath(*dir_parts)).is_dir():
            return True
    for root, dirs, files in os.walk(repo):
        dirs[:] = [directory for directory in dirs if directory not in SKIP_WALK_DIRS]
        for filename in files:
            if filename.lower() in CI_FILE_NAMES:
                return True
            if filename.lower().startswith("jenkinsfile"):
                return True
    return False


def _text_has_test_runner_marker(text: str) -> bool:
    return any(pattern.search(text) for pattern in TEST_RUNNER_PACKAGE_PATTERNS)


def detect_test_runner(repo: Path) -> bool:
    """True when test-runner config or project SDK references are present."""
    for root, dirs, files in os.walk(repo):
        dirs[:] = [directory for directory in dirs if directory not in SKIP_WALK_DIRS]
        for filename in files:
            path = Path(root) / filename
            name = filename.lower()
            if name in TEST_RUNNER_FILE_NAMES:
                return True
            if name.endswith(".csproj"):
                if _text_has_test_runner_marker(_read_text_sample(path, 20_000)):
                    return True
            if name in {
                "package.json",
                "composer.json",
                "pyproject.toml",
                "pom.xml",
                "setup.cfg",
            }:
                if _text_has_test_runner_marker(_read_text_sample(path, 40_000)):
                    return True
            if name in {"build.gradle", "build.gradle.kts"}:
                sample = _read_text_sample(path, 40_000).lower()
                if "junit" in sample or "testimplementation" in sample or "usebjunit" in sample:
                    return True
    return False


def _count_file_lines(path: Path) -> int:
    try:
        with path.open("rb") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return 0


def test_source_loc_pct(files: list[tuple[str, int]]) -> float | str:
    """Test share of code LOC as a percentage (0-100): test lines / (test + source lines).

    `files` are (repo-relative path, scc code lines) pairs from run_scc, the same lines that make up
    `loc`, so test LOC = loc * pct / 100 and source LOC = loc - test LOC. Static, not executed coverage.
    """
    test_loc = 0
    total_loc = 0
    for relative, code in files:
        total_loc += code
        if _path_is_test(relative):
            test_loc += code
    if total_loc <= 0:
        return ""
    return round(100.0 * test_loc / total_loc, 1)

def _read_text_head(path: Path, limit: int = 12_000) -> str:
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as fh:
            return fh.read(limit)
    except OSError:
        return ""


def _license_text_is_oss(text: str) -> bool:
    if not text.strip():
        return False
    has_oss = any(marker.search(text) for marker in OSS_LICENSE_MARKERS)
    if not has_oss:
        return False
    # Reject proprietary wrappers that only mention OSS in passing.
    proprietary_hits = sum(1 for marker in PROPRIETARY_LICENSE_MARKERS if marker.search(text))
    if proprietary_hits and not re.search(
        r"\b(?:licensed\s+under|released\s+under|permission\s+is\s+hereby\s+granted)\b",
        text,
        re.I,
    ):
        return False
    return True


def _spdx_ids_are_oss(spdx_value: str) -> bool:
    # Support simple expressions: "MIT", "Apache-2.0 OR MIT"
    tokens = re.split(r"[\s()]+", spdx_value.strip().lower())
    ids = [t for t in tokens if t and t not in {"or", "and", "with"}]
    if not ids:
        return False
    return all(token in OSS_SPDX_IDS for token in ids)


def _file_has_oss_spdx(path: Path) -> bool:
    head = _read_text_head(path, 4_096)
    match = SPDX_LINE_RE.search(head)
    if not match:
        return False
    return _spdx_ids_are_oss(match.group(1))


def _collect_lockfile_backed_dep_roots(repo: Path) -> list[str]:
    """Return repo-relative directory prefixes proven by package-manager lock/manifests."""
    roots: list[str] = []
    repo_files_lower = {p.name.lower() for p in repo.iterdir() if p.is_file()} if repo.is_dir() else set()

    for dep_dir, markers in LOCKFILE_BACKED_DEP_DIRS:
        target = repo / dep_dir
        # Case variants: Pods vs pods, Vendor vs vendor
        if not target.is_dir():
            matches = [p for p in repo.iterdir() if p.is_dir() and p.name.lower() == dep_dir]
            target = matches[0] if matches else target
        if not target.is_dir():
            continue
        if repo_files_lower & {m.lower() for m in markers}:
            roots.append(target.relative_to(repo).as_posix().rstrip("/") + "/")

    # Nested package roots (monorepos): package.json + node_modules, composer + vendor
    for root, dirs, files in os.walk(repo):
        dirs[:] = [
            d
            for d in dirs
            if d not in (".git", ".hg", ".svn") and d.lower() not in {"node_modules", "vendor", "pods", ".venv", "venv"}
        ]
        files_lower = {name.lower() for name in files}
        rel = Path(root).relative_to(repo)
        for dep_dir, markers in LOCKFILE_BACKED_DEP_DIRS:
            if not (files_lower & {m.lower() for m in markers}):
                continue
            dep_path = Path(root) / dep_dir
            if not dep_path.is_dir():
                continue
            prefix = (
                (rel / dep_dir).as_posix().rstrip("/") + "/"
                if rel.as_posix() != "."
                else dep_dir.rstrip("/") + "/"
            )
            roots.append(prefix)

    carthage = repo / "Carthage" / "Checkouts"
    if carthage.is_dir() and (repo_files_lower & CARTHAGE_MARKERS):
        roots.append("Carthage/Checkouts/")
    # Deduplicate longest-first for prefix checks
    uniq = sorted({r.replace("\\", "/") for r in roots}, key=len, reverse=True)
    return uniq


def _collect_oss_license_roots(repo: Path) -> list[str]:
    """Directories whose LICENSE/COPYING text matches a recognized OSS license."""
    roots: list[str] = []
    skip_dir_names = {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".venv",
        "venv",
        "site-packages",
        "dist",
        "build",
        "__pycache__",
    }
    for root, dirs, files in os.walk(repo):
        dirs[:] = [d for d in dirs if d not in skip_dir_names and not d.startswith(".")]
        for filename in files:
            if filename.lower() not in LICENSE_FILE_NAMES:
                continue
            path = Path(root) / filename
            if not _license_text_is_oss(_read_text_head(path)):
                continue
            rel = Path(root).relative_to(repo).as_posix()
            roots.append("" if rel == "." else rel.rstrip("/") + "/")
    uniq = sorted({r.replace("\\", "/") for r in roots}, key=len, reverse=True)
    return uniq


def _dir_under_roots(rel_dir: str, roots: list[str]) -> bool:
    """True if rel_dir ('' for repo root) is inside any root prefix.

    Root '' means a repo-root OSS LICENSE covers the entire tree.
    """
    if not roots:
        return False
    if "" in roots:
        return True
    if not rel_dir or rel_dir == ".":
        return False
    prefix = rel_dir.replace("\\", "/").rstrip("/") + "/"
    for root in roots:
        if not root:
            continue
        r = root.replace("\\", "/")
        if not r.endswith("/"):
            r += "/"
        if prefix.startswith(r) or prefix.rstrip("/") == r.rstrip("/"):
            return True
    return False


def path_bucket_loc_pcts(repo: Path) -> dict[str, float | str]:
    """LOC share for open-source (strong signals) vs library/framework/module paths.

    Open Source LOC uses strong evidence only:
      1) lockfile/manifest-backed dependency install trees (composer/npm/go/Pods/…)
      2) subtrees with a recognized OSS LICENSE/COPYING file
      3) files with SPDX-License-Identifier using a known OSS license id

    Library/modules LOC still uses path segments (node_modules, lib, modules, …).

    Denominator is all code-extension LOC under the checkout. Returns 0.0 when
    measured with no matches; blank only if no code LOC is present.
    """
    dep_roots = _collect_lockfile_backed_dep_roots(repo)
    license_roots = _collect_oss_license_roots(repo)

    total = 0
    open_source = 0
    library_modules = 0
    for root, dirs, files in os.walk(repo):
        dirs[:] = [directory for directory in dirs if directory not in (".git", ".hg", ".svn")]
        rel_root = Path(root).relative_to(repo).as_posix().replace("\\", "/")
        if rel_root == ".":
            rel_root = ""
        parts = {p for p in rel_root.lower().split("/") if p}
        in_lib = bool(parts & LIBRARY_MODULE_DIR_NAMES)
        under_dep = _dir_under_roots(rel_root, dep_roots)
        under_license = _dir_under_roots(rel_root, license_roots)

        for filename in files:
            path = Path(root) / filename
            if path.suffix.lower() not in CODE_LOC_EXTENSIONS:
                continue
            lines = _count_file_lines(path)
            if lines <= 0:
                continue
            total += lines
            if in_lib:
                library_modules += lines
            # SPDX check only when not already covered (avoids scanning every vendored file).
            if under_dep or under_license or _file_has_oss_spdx(path):
                open_source += lines

    if total <= 0:
        return {"open_source_loc_pct": "", "library_modules_loc_pct": ""}
    return {
        "open_source_loc_pct": round(100.0 * open_source / total, 1),
        "library_modules_loc_pct": round(100.0 * library_modules / total, 1),
    }


def detect_library_code(repo: Path) -> bool:
    """True when the tree contains library-style directories or publishable package manifests."""
    for root, dirs, files in os.walk(repo):
        dirs[:] = [directory for directory in dirs if directory not in SKIP_WALK_DIRS]
        if Path(root).name.lower() in LIBRARY_DIR_NAMES:
            return True
        for filename in files:
            path = Path(root) / filename
            name = filename.lower()
            if name.endswith(".csproj"):
                sample = _read_text_sample(path, 20_000)
                lowered = sample.lower()
                if "<outputtype>library</outputtype>" in lowered:
                    return True
                if (
                    "microsoft.net.sdk" in lowered
                    and "<outputtype>exe</outputtype>" not in lowered
                    and "<outputtype>winexe</outputtype>" not in lowered
                ):
                    return True
            if name == "package.json":
                sample = _read_text_sample(path, 40_000)
                try:
                    data = json.loads(sample)
                except json.JSONDecodeError:
                    data = {}
                if isinstance(data, dict) and (
                    data.get("main") or data.get("exports") or data.get("module")
                ):
                    return True
            if name == "setup.py":
                sample = _read_text_sample(path, 40_000).lower()
                if "setup(" in sample and (
                    "find_packages" in sample or "packages=" in sample or "py_modules" in sample
                ):
                    return True
            if name == "pyproject.toml":
                sample = _read_text_sample(path, 40_000).lower()
                if "[project]" in sample or "[tool.poetry]" in sample or "packages =" in sample:
                    return True
            if name.endswith(".gemspec"):
                return True
    return False


def _commit_year(value: Any) -> int | None:
    text = str(value or "").strip()
    if len(text) < 4 or not text[:4].isdigit():
        return None
    year = int(text[:4])
    if 1970 <= year <= 2100:
        return year
    return None


def format_company_period(first_year: int | None, last_year: int | None) -> str:
    if first_year is None and last_year is None:
        return ""
    if first_year is None:
        return str(last_year)
    if last_year is None or first_year == last_year:
        return str(first_year)
    return f"{first_year}–{last_year}"


def apply_company_periods(rows: list[dict[str, Any]]) -> None:
    """Set company_period from earliest/latest commit years across repos in the same org."""
    bounds: dict[str, list[int | None]] = {}
    for row in rows:
        org = str(row.get("org") or "")
        first_year = _commit_year(row.get("first_commit"))
        last_year = _commit_year(row.get("last_commit_date"))
        current = bounds.setdefault(org, [None, None])
        if first_year is not None and (current[0] is None or first_year < current[0]):
            current[0] = first_year
        if last_year is not None and (current[1] is None or last_year > current[1]):
            current[1] = last_year
    for row in rows:
        org = str(row.get("org") or "")
        first_year, last_year = bounds.get(org, [None, None])
        row["company_period"] = format_company_period(first_year, last_year)


def local_org_and_full_name(root: Path, repo_path: Path) -> tuple[str, str]:
    """Derive org/group and full_name from local clone layout when possible."""
    relative = repo_path.relative_to(root)
    parts = relative.parts
    if not parts or parts == (".",):
        return root.name, root.name
    if len(parts) >= 3 and parts[0] in LOCAL_PLATFORM_ROOTS:
        org = parts[1]
        return org, "/".join(parts[1:])
    if len(parts) >= 2:
        return parts[0], str(relative).replace("\\", "/")
    return root.name, parts[0]


def _read_text_sample(path: Path, limit: int) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[:limit]
    except OSError:
        return ""


def build_llm_evidence(repo: Path, row: dict[str, Any]) -> dict[str, Any]:
    """Create a bounded, transient repository sample for the opt-in LLM call."""
    paths: list[str] = []
    source_samples: list[dict[str, str]] = []
    readme = ""

    for root, dirs, files in os.walk(repo):
        dirs[:] = [directory for directory in dirs if directory not in SKIP_WALK_DIRS]
        for filename in sorted(files):
            path = Path(root) / filename
            relative = path.relative_to(repo).as_posix()
            if len(paths) < 250:
                paths.append(relative)
            if filename.lower().startswith("readme") and not readme:
                readme = _read_text_sample(path, 4_000)
            if (
                len(source_samples) < 4
                and path.suffix.lower() in LLM_SOURCE_EXTENSIONS
                and "test" not in relative.lower()
                and path.stat().st_size <= 250_000
            ):
                content = _read_text_sample(path, 1_500)
                if content:
                    source_samples.append({"path": relative, "content": content})

    return {
        "repository": {
            "name": row.get("repo"),
            "org": row.get("org"),
            "primary_language": row.get("primary_language"),
            "languages_breakdown": row.get("languages_breakdown"),
            "loc": row.get("loc"),
            "total_commits": row.get("total_commits"),
            "has_tests": row.get("has_tests"),
        },
        "readme_excerpt": readme,
        "file_paths": paths,
        "source_excerpts": source_samples,
    }


def run_llm_analysis(
    repo: Path,
    row: dict[str, Any],
    config: LLMConfig,
) -> dict[str, str]:
    """Return a bounded JSON analysis without persisting raw code samples."""
    try:
        from openai import OpenAI
    except ImportError as exc:
        raise RuntimeError("openai package is required for --llm mode") from exc

    evidence = build_llm_evidence(repo, row)
    system_prompt = """You classify a software repository from limited evidence.
Return JSON only, with exactly these keys:
- codebase_description: concise one or two sentence description.
- industry_domain: concise industry/domain, or "unknown".
- vibe_code_signals: JSON array of short, evidence-based signals only. Do not claim
  AI generation as fact; use phrases such as "possible generated scaffolding".
- repo_type: exactly one of backend, frontend, fullstack, mobile, data_ml,
  library_sdk, infra_devops, other.
Do not invent facts. Do not reproduce source code, secrets, or long text."""
    with LLM_SEMAPHORE:
        client = OpenAI(api_key=config.api_key)
        completion = client.chat.completions.create(
            model=config.model,
            temperature=0,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": json.dumps(evidence, ensure_ascii=False),
                },
            ],
        )
    content = completion.choices[0].message.content or "{}"
    data = json.loads(content)
    if not isinstance(data, dict):
        raise RuntimeError("LLM response was not a JSON object")
    signals = data.get("vibe_code_signals", [])
    if not isinstance(signals, list):
        signals = [str(signals)]
    allowed_types = {
        "backend", "frontend", "fullstack", "mobile", "data_ml",
        "library_sdk", "infra_devops", "other",
    }
    repo_type = str(data.get("repo_type", "other")).strip().lower()
    return {
        "codebase_description": str(data.get("codebase_description", "")).strip(),
        "industry_domain": str(data.get("industry_domain", "unknown")).strip() or "unknown",
        "vibe_code_signals": json.dumps(
            [str(signal).strip() for signal in signals if str(signal).strip()],
            ensure_ascii=False,
        ),
        "repo_type": repo_type if repo_type in allowed_types else "other",
    }


_VCS_MARKER = {"git": ".git", "hg": ".hg"}


def find_local_repositories(root: Path, vcs: str = "git") -> list[RepoTarget]:
    """Discover working trees beneath ``root`` without reading any remote service.

    ``vcs`` selects the marker directory: ``.git`` or ``.hg``.
    """
    if not root.is_dir():
        raise SystemExit(f"Local repositories directory not found: {root}")

    repos: list[RepoTarget] = []
    for current, dirs, _ in os.walk(root):
        current_path = Path(current)
        if (current_path / _VCS_MARKER[vcs]).exists():
            org, full_name = local_org_and_full_name(root, current_path)
            repos.append(
                RepoTarget(
                    platform="local",
                    org=org,
                    full_name=full_name,
                    meta={},
                    local_path=current_path,
                    vcs=vcs,
                )
            )
            dirs[:] = []
            continue
        dirs[:] = [
            directory
            for directory in dirs
            if directory not in SKIP_WALK_DIRS and not directory.startswith(".")
        ]
    if not repos:
        label = "Mercurial" if vcs == "hg" else "Git"
        raise SystemExit(f"No {label} repositories found beneath: {root}")
    return sorted(repos, key=lambda repo: repo.full_name.lower())


_P4_CONNS: dict[tuple[str, str], p4_metrics.P4Conn] = {}


def p4_connection(target: RepoTarget, log: logging.Logger | None = None) -> p4_metrics.P4Conn:
    """One logged-in connection per (server, user), shared by every Perforce target of the run.

    The secret comes from the environment only (``P4_TICKET`` or ``P4_PASSWORD``): it is never a CLI
    argument and never written to repos.json, so a resumed run needs the variable set again.
    """
    info = target.meta.get("p4") or {}
    key = (str(info.get("port") or ""), str(info.get("user") or ""))
    conn = _P4_CONNS.get(key)
    if conn is None:
        conn = p4_metrics.P4Conn(
            port=key[0],
            user=key[1],
            password=os.environ.get("P4_TICKET") or os.environ.get("P4_PASSWORD") or "",
        )
        p4_metrics.connect(conn, log, fingerprint=os.environ.get("P4_FINGERPRINT", ""))
        _P4_CONNS[key] = conn
    return conn


def build_p4_targets(
    port: str,
    user: str,
    depot_paths: list[str],
    local_root: str = "",
    local_dirs: list[str] | None = None,
) -> list[RepoTarget]:
    """One target per depot path: ``//depot/project`` -> org ``depot``, full_name ``depot/project``."""
    targets: list[RepoTarget] = []
    seen: set[str] = set()
    overrides: dict[str, str] = {}
    for item in local_dirs or []:
        key, sep, folder = item.partition("=")
        if not sep or not key.strip() or not folder.strip():
            raise SystemExit(f"--p4-local-dir expects DEPOTPATH=DIR, got {item!r}")
        overrides[p4_metrics.normalize_depot_path(key)] = folder.strip()
    for raw in depot_paths:
        scope = p4_metrics.normalize_depot_path(raw)
        if scope in seen:
            continue
        seen.add(scope)
        name = p4_metrics.slug_for(scope)
        if "/" not in name:
            name = f"{name}/{name}"  # a whole depot: depot/depot, so org and repo are both its name
        targets.append(
            RepoTarget(
                platform="local",
                org=name.split("/")[0],
                full_name=name,
                meta={"p4": {
                    "port": port, "user": user, "depot_path": scope,
                    **({"local_root": local_root} if local_root else {}),
                    **({"local_dirs": {scope: overrides[scope]}} if scope in overrides else {}),
                }},
                local_path=None,
                vcs="p4",
            )
        )
    if not targets:
        raise SystemExit("--p4-port needs at least one --p4-path (e.g. //depot/project)")
    return sorted(targets, key=lambda t: t.full_name.lower())


_PLASTIC_CONNS: dict[tuple[str, str], plastic_metrics.PlasticConn] = {}


def plastic_connection(target: RepoTarget, log: logging.Logger | None = None) -> plastic_metrics.PlasticConn:
    """One connection per (server, user), shared by every Plastic target of the run.

    The password comes from ``PLASTIC_PASSWORD`` only (never a CLI argument, never repos.json), so a
    resumed run needs the variable set again. Empty means: use the user's own configured ``cm`` client.
    """
    info = target.meta.get("plastic") or {}
    key = (str(info.get("server") or ""), str(info.get("user") or ""))
    conn = _PLASTIC_CONNS.get(key)
    if conn is None:
        conn = plastic_metrics.PlasticConn(
            server=key[0], user=key[1], password=os.environ.get("PLASTIC_PASSWORD", ""),
            workingmode=os.environ.get("PLASTIC_WORKINGMODE", "UPWorkingMode"),
        )
        plastic_metrics.connect(conn, log)
        _PLASTIC_CONNS[key] = conn
        atexit.register(close_plastic_connections)  # removes the private cm client config
    return conn


def close_plastic_connections() -> None:
    for conn in _PLASTIC_CONNS.values():
        plastic_metrics.close(conn)
    _PLASTIC_CONNS.clear()


def build_plastic_targets(
    server: str,
    user: str,
    repos: list[str],
    local_root: str = "",
    local_dirs: list[str] | None = None,
) -> list[RepoTarget]:
    """One target per repository: org is the server host, full_name ``<host>/<repo>``."""
    overrides: dict[str, str] = {}
    for item in local_dirs or []:
        name, sep, folder = item.partition("=")
        if not sep or not name.strip() or not folder.strip():
            raise SystemExit(f"--plastic-local-dir expects REPO=DIR, got {item!r}")
        overrides[name.strip()] = folder.strip()
    org = plastic_metrics.slug_for(server.split("@")[-1].split(":")[0])
    targets: list[RepoTarget] = []
    seen: set[str] = set()
    for raw in repos:
        repo = raw.strip().split("@")[0]
        if not repo or repo in seen:
            continue
        seen.add(repo)
        targets.append(
            RepoTarget(
                platform="local",
                org=org,
                full_name=f"{org}/{plastic_metrics.slug_for(repo)}",
                meta={"plastic": {
                    "server": server, "user": user, "repo": repo,
                    **({"local_root": local_root} if local_root else {}),
                    **({"local_dirs": {repo: overrides[repo]}} if repo in overrides else {}),
                }},
                local_path=None,
                vcs="plastic",
            )
        )
    if not targets:
        raise SystemExit("--plastic-server needs at least one --plastic-repo")
    return sorted(targets, key=lambda t: t.full_name.lower())


def svn_connection(target: RepoTarget) -> svn_metrics.SvnConn:
    """Credentials for one Subversion target. The password comes from ``SVN_PASSWORD`` only (never argv or
    repos.json), so a resumed run needs it set again. Empty means anonymous / the user's own svn config."""
    info = target.meta.get("svn") or {}
    return svn_metrics.SvnConn(
        user=str(info.get("user") or ""),
        password=os.environ.get("SVN_PASSWORD", ""),
        trust_cert=os.environ.get("SVN_TRUST_SERVER_CERT", "") == "1",
    )


def build_svn_targets(
    urls: list[str],
    user: str,
    local_root: str = "",
    local_dirs: list[str] | None = None,
) -> list[RepoTarget]:
    """One target per repository URL: org is the host, full_name ``<host>/<path slug>``."""
    overrides: dict[str, str] = {}
    for item in local_dirs or []:
        key, sep, folder = item.rpartition("=")
        if not sep or not key.strip() or not folder.strip():
            raise SystemExit(f"--svn-local-dir expects URL=DIR, got {item!r}")
        try:
            overrides[svn_metrics.normalize_url(key)] = folder.strip()
        except ValueError as exc:
            raise SystemExit(str(exc))
    targets: list[RepoTarget] = []
    seen: set[str] = set()
    for raw in urls:
        try:
            url = svn_metrics.normalize_url(raw)
        except ValueError as exc:
            raise SystemExit(str(exc))
        if url in seen:
            continue
        seen.add(url)
        org = re.sub(r"[^A-Za-z0-9._-]+", "-", svn_metrics.host_of(url)) or "svn"
        targets.append(
            RepoTarget(
                platform="local",
                org=org,
                full_name=f"{org}/{svn_metrics.slug_for(url)}",
                meta={"svn": {
                    "url": url, "user": user,
                    **({"local_root": local_root} if local_root else {}),
                    **({"local_dirs": {url: overrides[url]}} if url in overrides else {}),
                }},
                local_path=None,
                vcs="svn",
            )
        )
    if not targets:
        raise SystemExit("--svn-url needs at least one repository URL")
    return sorted(targets, key=lambda t: t.full_name.lower())


def discover_local_repositories(root: Path, vcs: str = "git") -> list[RepoTarget]:
    """Like ``find_local_repositories`` but returns an empty list when nothing is found."""
    if not root.is_dir():
        return []
    repos: list[RepoTarget] = []
    for current, dirs, _ in os.walk(root):
        current_path = Path(current)
        if (current_path / _VCS_MARKER[vcs]).exists():
            org, full_name = local_org_and_full_name(root, current_path)
            repos.append(
                RepoTarget(
                    platform="local",
                    org=org,
                    full_name=full_name,
                    meta={},
                    local_path=current_path,
                    vcs=vcs,
                )
            )
            dirs[:] = []
            continue
        dirs[:] = [
            directory
            for directory in dirs
            if directory not in SKIP_WALK_DIRS and not directory.startswith(".")
        ]
    return sorted(repos, key=lambda repo: repo.full_name.lower())


def list_github_orgs_for_token(token: str, host: str = "github.com") -> list[dict[str, str]]:
    api = github_api(token, host)
    orgs: list[dict[str, str]] = []
    user_data, _ = http_get_json(f"{api}/user", github_headers(token))
    if isinstance(user_data, dict) and user_data.get("login"):
        login = str(user_data["login"])
        orgs.append(
            {
                "id": login,
                "name": f"{login} (personal account)",
                "type": "user",
            }
        )
    for org in paginate_github(f"{api}/user/orgs?per_page=100", token):
        login = str(org.get("login") or "")
        if login:
            orgs.append({"id": login, "name": login, "type": "org"})
    return orgs


def list_github_repos_for_org(token: str, org: str, host: str = "github.com") -> list[dict[str, str]]:
    return [
        {
            "id": str(repo["full_name"]),
            "name": str(repo["full_name"]),
            "archived": bool(repo.get("archived")),
        }
        for repo in list_github_repo_objects(token, org, host)
    ]


def list_github_accessible_repo_objects(
    token: str,
    host: str = "github.com",
    *,
    affiliation: str = "owner,collaborator,organization_member",
) -> list[dict[str, Any]]:
    """Repos the token can access, including direct collaborator grants."""
    api = github_api(token, host)
    encoded = urllib.parse.quote(affiliation, safe=",")
    url = (
        f"{api}/user/repos?per_page=100&affiliation={encoded}"
        "&visibility=all&sort=full_name"
    )
    repos = paginate_github(url, token)
    if not repos:
        raise RuntimeError(
            "No GitHub repositories found for this token "
            "(owner, collaborator, or organization member)."
        )
    return [repo for repo in repos if isinstance(repo, dict) and repo.get("full_name")]


def list_github_accessible_repos(
    token: str, host: str = "github.com"
) -> list[dict[str, str]]:
    return [
        {
            "id": str(repo["full_name"]),
            "name": str(repo["full_name"]),
            "archived": bool(repo.get("archived")),
        }
        for repo in list_github_accessible_repo_objects(token, host)
    ]


def list_gitlab_groups_for_token(token: str, host: str = "gitlab.com") -> list[dict[str, str]]:
    api = gitlab_api(host)
    groups = paginate_gitlab(
        api,
        "/groups",
        token,
        {"membership": "true", "min_access_level": "10"},
    )
    results: list[dict[str, str]] = []
    for group in groups:
        group_id = str(group.get("full_path") or group.get("path") or "")
        if group_id:
            results.append({"id": group_id, "name": group_id, "type": "group"})
    return sorted(results, key=lambda item: item["name"].lower())


def list_gitlab_projects_for_group(
    token: str, group: str, host: str = "gitlab.com"
) -> list[dict[str, str]]:
    return [
        {
            "id": str(project["path_with_namespace"]),
            "name": str(project["path_with_namespace"]),
            "archived": bool(project.get("archived")),
        }
        for project in list_gitlab_project_objects(token, group, host)
    ]


def list_gitlab_accessible_projects(
    token: str, host: str = "gitlab.com"
) -> list[dict[str, str]]:
    return [
        {
            "id": str(project["path_with_namespace"]),
            "name": str(project["path_with_namespace"]),
            "archived": bool(project.get("archived")),
        }
        for project in list_gitlab_accessible_project_objects(token, host)
    ]


def list_bitbucket_repos_for_workspace(
    token: str, workspace: str, email: str = ""
) -> list[dict[str, str]]:
    return [
        {"id": str(repo["full_name"]), "name": str(repo["full_name"]), "archived": False}
        for repo in list_bitbucket_repo_objects(token, workspace, email)
    ]


def list_azure_devops_repos_for_org(
    token: str,
    org: str,
    host: str = DEFAULT_AZURE_DEVOPS_HOST,
    project: str = "",
    *,
    api_version: str = AZURE_DEVOPS_API_VERSION,
) -> list[dict[str, str]]:
    return [
        {"id": str(repo["full_name"]), "name": str(repo["full_name"]), "archived": False}
        for repo in list_azure_devops_repo_objects(token, org, host, project, api_version=api_version)
    ]


def list_codecommit_repo_objects(creds: "codecommit_api.CodeCommitCreds") -> list[dict[str, Any]]:
    """Every repository in the credentials' account and region (the CodeCommit counterpart of a workspace)."""
    return codecommit_api.list_repos(build_codecommit_client(creds), creds.region, creds.secrets)


def list_codecommit_repos_for_region(creds: "codecommit_api.CodeCommitCreds") -> list[dict[str, str]]:
    return [
        {"id": str(repo["full_name"]), "name": str(repo["full_name"]), "archived": False}
        for repo in list_codecommit_repo_objects(creds)
    ]


def filter_local_targets(
    targets: list[RepoTarget], selectors: list[str]
) -> list[RepoTarget]:
    """Keep only local repos matching any selector (full path or folder name)."""
    wanted = [item.strip().lower() for item in selectors if item.strip()]
    if not wanted:
        return targets

    def matches(target: RepoTarget) -> bool:
        full_name = target.full_name.lower()
        repo_name = full_name.split("/")[-1]
        for selector in wanted:
            if full_name == selector:
                return True
            if repo_name == selector:
                return True
            if full_name.endswith(f"/{selector}"):
                return True
        return False

    filtered = [target for target in targets if matches(target)]
    if not filtered:
        raise SystemExit(
            "No local repositories matched the requested selection. "
            f"Available: {', '.join(target.full_name for target in targets)}"
        )
    return filtered


# ── per-repo orchestration ──────────────────────────────────────────────────


def empty_summary_row(org: str, repo: str, subgroup: str = "") -> dict[str, Any]:
    row: dict[str, Any] = {k: "" for k in SUMMARY_FIELDS}
    row.update(
        {
            "org": org,
            "subgroup": subgroup,
            "project_name": org,
            "repo": repo,
            "merged_prs": 0,
            "loc": 0,
            "total_files": 0,
            "has_tests": False,
            "has_test_runner": False,
            "has_ci_cd": False,
            "has_library_code": False,
            "open_source_loc_pct": "",
            "library_modules_loc_pct": "",
            "error": "",
            "error_class": "",
        }
    )
    return row


def _id_platform_host(
    target: "RepoTarget", github_host: str, gitlab_host: str, azure_devops_host: str = DEFAULT_AZURE_DEVOPS_HOST
) -> tuple[str, str]:
    """(platform, bare host) from the run's own settings; blank for local/offline and non-git targets. Never guessed."""
    if target.vcs != "git" or target.platform not in ("github", "gitlab", "bitbucket", "azure-devops", "codecommit"):
        return "", ""
    if target.platform == "codecommit":
        # git-codecommit.<region>.amazonaws.com; full_name is the repository name
        host = codecommit_api.codecommit_host(str((target.meta or {}).get("region") or ""))
    else:
        host = {
            "github": github_host,
            "gitlab": gitlab_host,
            "bitbucket": "bitbucket.org",
            "azure-devops": azure_devops_host,
        }[target.platform]
    host = re.sub(r"^https?://", "", (host or "").strip()).rstrip("/").lower()
    if target.platform == "azure-devops":
        host = host.split("/", 1)[0]  # the collection path is part of the source path, not of the host
    return target.platform, host


def collect_commit_hashes_hg(repo: Path, dest: Path, log: logging.Logger) -> int | None:
    """Mercurial twin of ``collect_commit_hashes``: every changeset node (40-hex), hashes only.

    Node ids are comparable between hg repos (forks, clones) but never match Git SHAs, so a
    Mercurial run only finds duplicates among its own repositories.
    """
    dest.unlink(missing_ok=True)
    try:
        return commit_dedup.write_hash_file(dest, hg_metrics.all_nodes(repo, GIT_LOG_TIMEOUT_SECONDS))
    except (subprocess.TimeoutExpired, OSError, RuntimeError, ValueError) as exc:
        log.warning("Commit hashes not collected for %s (duplicate columns stay blank): %s", repo.name, exc)
        dest.unlink(missing_ok=True)
        return None


def collect_commit_hashes(clone_path: Path, dest: Path, log: logging.Logger) -> int | None:
    """Write every commit hash reachable from any ref of the repo to ``dest`` (sorted, gzip). Hashes only.

    Returns the number of commits, or None when they could not be listed. A failure never fails the repo: it is
    logged and the repo simply has no hash file, so its duplicate columns stay blank (unknown, not 0).
    Uses its own subprocess call rather than run_git(), which returns "" on failure and so cannot tell an empty
    repo from a broken one.
    """
    dest.unlink(missing_ok=True)  # a stale list from an earlier attempt must not outlive a failure here
    try:
        proc = subprocess.run(
            ["git", *GIT_HARDEN_ARGS, "-C", str(clone_path), "rev-list", "--all"],
            capture_output=True,
            text=True,
            timeout=GIT_LOG_TIMEOUT_SECONDS,
            env=git_env(),
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "git failed").strip()[:300]
            raise RuntimeError(f"git rev-list --all failed: {detail}")
        return commit_dedup.write_hash_file(dest, proc.stdout.split())
    except (subprocess.TimeoutExpired, OSError, RuntimeError, ValueError) as exc:
        # ValueError: a hash that is not 40-hex (a SHA-256 repository); never compared rather than compared wrongly.
        log.warning("Commit hashes not collected for %s (duplicate columns stay blank): %s", clone_path.name, exc)
        dest.unlink(missing_ok=True)
        return None


def collect_commit_loc(clone_path: Path, dest: Path, log: logging.Logger) -> int | None:
    """Write ``<hash> <added code lines>`` for every commit of the repo to ``dest`` (gzip). Numbers only.

    Feeds the ``duplicate_loc`` column. A failure is logged and leaves no file, so the column stays blank."""
    dest.unlink(missing_ok=True)
    try:
        proc = subprocess.run(
            ["git", *GIT_HARDEN_ARGS, "-C", str(clone_path), "log", "--all", "--no-merges", "--no-renames",
             "--numstat", "--format=%x1e%H"],
            capture_output=True,
            text=True,
            timeout=GIT_LOG_TIMEOUT_SECONDS,
            env=git_env(),
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "git failed").strip()[:300]
            raise RuntimeError(f"git log --numstat failed: {detail}")
        added: dict[str, int] = {}
        for chunk in proc.stdout.split("\x1e"):
            lines = chunk.splitlines()
            if not lines:
                continue
            total = 0
            for line in lines[1:]:
                parts = line.split("\t", 2)
                if len(parts) == 3 and parts[0].isdigit() and Path(parts[2]).suffix.lower() in CODE_LOC_EXTENSIONS:
                    total += int(parts[0])
            added[lines[0].strip()] = total
        return commit_dedup.write_loc_file(dest, added)
    except (subprocess.TimeoutExpired, OSError, RuntimeError, ValueError) as exc:
        log.warning("Commit LOC not collected for %s (duplicate_loc stays blank): %s", clone_path.name, exc)
        dest.unlink(missing_ok=True)
        return None


def collect_pr_signals(clone_path: Path, dest: Path, log: logging.Logger) -> list[pr_signals.PrSignal] | None:
    """Per-PR open-source and AI-signature line counts (see pr_signals.py), saved to ``dest``. None when they could
    not be worked out; the two summary fields then keep their repo-level value without PR counts."""
    dest.unlink(missing_ok=True)
    try:
        records = detect_merged_prs_from_git(clone_path)
        dep_roots = _collect_lockfile_backed_dep_roots(clone_path)
        license_roots = _collect_oss_license_roots(clone_path)

        def is_code(rel: str) -> bool:
            return Path(rel).suffix.lower() in CODE_LOC_EXTENSIONS

        def is_oss_path(rel: str) -> bool:
            directory = Path(rel).parent.as_posix()
            directory = "" if directory == "." else directory
            return (
                _dir_under_roots(directory, dep_roots)
                or _dir_under_roots(directory, license_roots)
                or _file_has_oss_spdx(clone_path / rel)
            )

        def git(*args: str) -> str:
            return run_git(clone_path, *args, timeout=GIT_LOG_TIMEOUT_SECONDS)

        signals = pr_signals.analyse(records, git, is_oss_path=is_oss_path, is_code=is_code)
        if signals is None:
            log.warning("PR signals for %s skipped: time budget exceeded (PR counts stay blank)", clone_path.name)
            return None
        write_json(dest, [sig.as_json() for sig in signals])
        return signals
    except (subprocess.TimeoutExpired, OSError, RuntimeError, ValueError) as exc:
        log.warning("PR signals not collected for %s (PR counts stay blank): %s", clone_path.name, exc)
        dest.unlink(missing_ok=True)
        return None


def run_commit_dedup(
    run_dir: Path,
    rows: list[dict[str, Any]],
    targets: list[RepoTarget],
    log: logging.Logger,
) -> dict[str, Any]:
    """Compare commit hashes over every repo of the run that has a hash file, fill the three summary columns in
    ``rows`` and write duplicates.csv. Reading the files (not the clones) is what makes a resumed run complete.
    Never raises: on failure the columns stay blank and the problem is logged."""
    commit_dedup.blank_rows(rows)
    names_by_slug: dict[str, str] = {}
    name_by_row: dict[str, str] = {}
    failed_rows = {row_key(r) for r in rows if r.get("error")}
    for target in targets:
        row_id = target_row_key(target)
        if row_id in failed_rows:
            continue  # a failed repo is unknown, even if an earlier attempt left a hash file
        names_by_slug[safe_name(target.full_name.replace("/", "__"))] = target.full_name
        name_by_row[row_id] = target.full_name
    try:
        result = commit_dedup.compute(
            commit_dedup.hash_sources(run_dir, names_by_slug),
            loc_sources=commit_dedup.loc_sources(run_dir, names_by_slug),
            pr_sources=pr_signals.pr_commit_sources(run_dir, names_by_slug),
        )
        commit_dedup.apply_to_rows(
            rows, result, lambda row: name_by_row.get(row_key(row)), threshold=commit_dedup.threshold_pct()
        )
        commit_dedup.write_duplicates_csv(run_dir / commit_dedup.DUPLICATES_FILE_NAME, result.pairs)
    except Exception:  # noqa: BLE001 - the comparison is an extra; it must not cost the run its other results
        log.exception("Duplicate commits: comparison failed, the duplicate columns are blank")
        commit_dedup.blank_rows(rows)
        (run_dir / commit_dedup.DUPLICATES_FILE_NAME).unlink(missing_ok=True)
        return {"enabled": False, "error": True}
    if result.repos_compared < 2:
        log.info("Duplicate commits: not compared (fewer than 2 repos with commit hashes)")
    elif result.repos_sharing:
        log.info(
            "Duplicate commits: %s of %s repos share commits with another repo (%s)",
            result.repos_sharing,
            result.repos_compared,
            commit_dedup.DUPLICATES_FILE_NAME,
        )
    else:
        log.info("Duplicate commits: none found")
    return {
        "enabled": True,
        "repos_compared": result.repos_compared,
        "repos_sharing_commits": result.repos_sharing,
    }


def process_repo(
    target: RepoTarget,
    *,
    tokens: dict[str, str],
    github_token_name: str,
    gitlab_token_name: str,
    github_token_fn: Callable[[], str] | None,
    bitbucket_token_name: str = DEFAULT_BITBUCKET_TOKEN_NAME,
    bitbucket_email_name: str = DEFAULT_BITBUCKET_EMAIL_NAME,
    azure_devops_token_name: str = DEFAULT_AZURE_DEVOPS_TOKEN_NAME,
    azure_devops_host: str = DEFAULT_AZURE_DEVOPS_HOST,
    azure_devops_api_version: str = AZURE_DEVOPS_API_VERSION,
    codecommit_ctx: "codecommit_api.CodeCommitContext | None" = None,
    llm_config: LLMConfig | None,
    run_dir: Path,
    clones_dir: Path,
    github_host: str,
    gitlab_host: str,
    log: logging.Logger,
    clone_timeout: int = DEFAULT_CLONE_TIMEOUT_SECONDS,
    clone_retries: int = DEFAULT_CLONE_RETRIES,
    clone_extended_timeout: int = DEFAULT_CLONE_EXTENDED_TIMEOUT_SECONDS,
    commit_hashes_enabled: bool = True,
) -> dict[str, Any]:
    org = target.org
    repo = target.full_name.split("/")[-1]
    slug = safe_name(target.full_name.replace("/", "__"))
    if not slug.strip("."):  # "." / ".." would resolve to a parent folder that clone_repo empties
        slug = "_" + (slug or "repo")
    api_dir = run_dir / "api" / slug
    git_dir = run_dir / "git" / slug
    api_dir.mkdir(parents=True, exist_ok=True)
    git_dir.mkdir(parents=True, exist_ok=True)

    row = empty_summary_row(org, repo, target_subgroup(target))
    meta = target.meta
    if target.platform != "local":
        write_json(api_dir / "repo.json", meta)
    is_p4 = target.vcs == "p4"
    # A Perforce target has no local folder: its head revision is synced into a scratch tree.
    clone_path = clones_dir / f"{slug}-p4-sync" if is_p4 else target.local_path or clones_dir / slug
    is_plastic = target.vcs == "plastic"
    if is_plastic:
        clone_path = clones_dir / f"{slug}-plastic-sync"
    is_svn = target.vcs == "svn"
    if is_svn:
        clone_path = clones_dir / f"{slug}-svn-export"
    svn_conn: svn_metrics.SvnConn | None = None
    svn_url = ""
    svn_info: dict[str, str] = {}
    svn_changes: list[dict[str, Any]] = []
    svn_merges: list[dict[str, str]] = []
    is_hg = target.vcs == "hg"
    plastic_conn: plastic_metrics.PlasticConn | None = None
    plastic_repo = ""
    plastic_changes: list[dict[str, Any]] = []
    plastic_merges: list[dict[str, str]] = []
    p4_conn: p4_metrics.P4Conn | None = None
    p4_scope = ""
    p4_changes: list[dict[str, Any]] = []
    p4_integrations: list[dict[str, str]] = []
    hg_repo = clone_path  # the .hg repository; clone_path may move to a scratch tree
    scratch_tree: Path | None = None
    hashes_path = commit_dedup.hash_file_path(run_dir, slug)
    loc_path = commit_dedup.loc_file_path(run_dir, slug)
    pr_signals_path = pr_signals.file_path(run_dir, slug)
    pr_signals_path.unlink(missing_ok=True)
    if commit_hashes_enabled:
        # A re-run repo must not keep an old list: it is rewritten below or the repo stays unknown.
        hashes_path.unlink(missing_ok=True)
        loc_path.unlink(missing_ok=True)
    # PR-tier percentages exist only when the platform API supplied PR detail;
    # git-history and local runs leave them blank rather than guessing.
    pr_tiers: tuple[dict[str, Any], list[dict[str, Any]]] | None = None
    clone_kwargs: dict[str, Any] = {}
    try:
        if target.platform == "github":
            token = github_token_fn() if github_token_fn else tokens[github_token_name]
            row["repo_created_at"] = meta.get("created_at") or ""
            row["primary_language"] = meta.get("language") or ""
            row["size_kb"] = meta.get("size") or 0
            row["default_branch"] = meta.get("default_branch") or ""

            langs = fetch_github_languages(token, target.full_name, github_host)
            write_json(api_dir / "languages.json", langs)
            row["languages_breakdown"] = languages_breakdown_str(langs)

            contributors = fetch_github_contributors(token, target.full_name, github_host)
            write_json(api_dir / "contributors.json", contributors)
            row["contributor_count"] = len(contributors)

            prs = fetch_github_merged_prs(token, target.full_name, github_host)
            write_json(api_dir / "merged_prs.json", prs)
            row["merged_prs"] = len(prs)
            pr_tiers = pr_tier_metrics("github", prs)

            clone_url = github_clone_url(target.full_name, token, github_host)
        elif target.platform == "gitlab":
            token = tokens[gitlab_token_name]
            project_id = meta.get("id")
            row["repo_created_at"] = meta.get("created_at") or ""
            row["primary_language"] = ""
            stats = meta.get("statistics") or {}
            if stats.get("repository_size") is not None:
                row["size_kb"] = int(stats["repository_size"] / 1024)
            row["default_branch"] = meta.get("default_branch") or ""

            langs = fetch_gitlab_languages(token, project_id, gitlab_host)
            write_json(api_dir / "languages.json", langs)
            row["languages_breakdown"] = languages_breakdown_str(langs)

            members = fetch_gitlab_members(token, project_id, gitlab_host)
            write_json(api_dir / "contributors.json", members)
            row["contributor_count"] = len(members)

            mrs = fetch_gitlab_merged_mrs(token, project_id, gitlab_host)
            write_json(api_dir / "merged_prs.json", mrs)
            row["merged_prs"] = len(mrs)
            pr_tiers = pr_tier_metrics("gitlab", mrs)

            clone_url = gitlab_clone_url(target.full_name, token, gitlab_host)
        elif target.platform == "bitbucket":
            token = tokens[bitbucket_token_name]
            email = tokens.get(bitbucket_email_name, "")
            row["repo_created_at"] = meta.get("created_on") or ""
            row["primary_language"] = meta.get("language") or ""
            if meta.get("size") is not None:
                row["size_kb"] = int(meta["size"] / 1024)

            # Bitbucket exposes neither a language breakdown nor a contributor
            # list; both are derived from the clone (SCC / git authors) below.
            prs = fetch_bitbucket_merged_prs(token, target.full_name, email)
            write_json(api_dir / "merged_prs.json", prs)
            row["merged_prs"] = len(prs)
            pr_tiers = pr_tier_metrics("bitbucket", prs)

            clone_url = bitbucket_clone_url(target.full_name, token)
        elif target.platform == "azure-devops":
            token = tokens[azure_devops_token_name]
            az_org, az_project, az_repo = target.full_name.split("/", 2)
            # The repository API has no creation date, language or contributor data: languages come from SCC and
            # authors from git below. The PR list carries no file or review data, so PR tiers stay blank.
            row["repo_created_at"] = ""
            row["primary_language"] = ""
            if meta.get("size") is not None:
                row["size_kb"] = int(meta["size"] / 1024)
            row["default_branch"] = azure_devops_default_branch(meta)

            prs = fetch_azure_devops_merged_prs(
                token, az_org, az_project, str(meta.get("id") or az_repo), azure_devops_host,
                api_version=azure_devops_api_version,
            )
            write_json(api_dir / "merged_prs.json", prs)
            row["merged_prs"] = len(prs)
            pr_tiers = pr_tier_metrics("azure-devops", prs)

            clone_url = azure_devops_clone_url(target.full_name, token, azure_devops_host)
        elif target.platform == "codecommit":
            if codecommit_ctx is None:
                raise RuntimeError("CodeCommit credentials missing")
            codecommit_creds = codecommit_ctx.creds
            secrets = codecommit_creds.secrets
            cc_client = codecommit_ctx.client  # shared by every worker: no per-repo session or client
            cc_repo = codecommit_api.validate_repo_name(target.full_name)
            row["repo_created_at"] = meta.get("created_at") or ""
            row["primary_language"] = ""
            row["default_branch"] = meta.get("default_branch") or ""  # blank for an empty repository

            # No language or contributor API: both come from the clone (scc / git authors) below.
            prs = fetch_codecommit_merged_prs(cc_client, cc_repo, secrets)
            write_json(api_dir / "merged_prs.json", prs)
            row["merged_prs"] = len(prs)
            pr_tiers = pr_tier_metrics("codecommit", prs)  # no file/review data in the list: tiers stay blank

            clone_url = codecommit_api.clone_url(codecommit_creds.region, cc_repo)
            clone_kwargs = dict(
                extra_env=codecommit_api.clone_env(codecommit_creds),
                drop_env=codecommit_api.CLONE_ENV_DROP if codecommit_creds.explicit else (),
                allow_protocol="codecommit",
            )
        else:
            if is_p4:
                p4_scope = str((target.meta.get("p4") or {}).get("depot_path") or "")
                p4_conn = p4_connection(target, log)
            elif is_plastic:
                plastic_repo = str((target.meta.get("plastic") or {}).get("repo") or "")
                plastic_conn = plastic_connection(target, log)
            elif is_svn:
                svn_url = str((target.meta.get("svn") or {}).get("url") or "")
                svn_conn = svn_connection(target)
                svn_info = svn_metrics.connect(svn_conn, svn_url)
            elif target.local_path is None:
                raise RuntimeError("Local repository path is missing")
            if is_p4 or is_plastic or is_svn:
                pass  # connected above; history is read from the server
            elif is_hg:
                if not hg_metrics.probe_local_hg(clone_path, log):
                    raise RuntimeError(
                        "Mercurial history unreadable (is `hg` installed and is "
                        f"{clone_path} a complete repository?)"
                    )
            else:
                probe_local_git(clone_path, log)
            row["repo_created_at"] = ""
            row["primary_language"] = ""
            row["size_kb"] = ""
            row["default_branch"] = (
                p4_scope if is_p4 else
                (plastic_metrics.main_branch(plastic_conn, plastic_repo) if is_plastic else
                (svn_info["relative"] if is_svn else
                (hg_metrics.current_branch(clone_path) if is_hg else
                 run_git(clone_path, "symbolic-ref", "--short", "HEAD").strip())))
                or "not_collected_offline"
            )
            row["merged_prs"] = ""  # the platform is not asked offline: its PR count is unknown, never a merge-commit count
            row["contributor_count"] = 0

        if target.platform != "local":
            clone_repo(
                clone_url,
                clone_path,
                timeout=clone_timeout,
                retries=clone_retries,
                log=log,
                extended_timeout=clone_extended_timeout,
                **clone_kwargs,
            )

        # Repo identity: from the untouched clone, before any checkout/branch selection and before redaction.
        # The remote is built from host + full_name, never from the tokenised clone URL.
        id_platform, id_host = _id_platform_host(target, github_host, gitlab_host, azure_devops_host)
        id_collection = azure_devops_split_host(azure_devops_host)[2] if id_platform == "azure-devops" else ""
        if target.platform == "codecommit":
            # "<account id>/<repo>" with the host given, the canonical form in repo_id_vectors.json: this keeps the
            # source_key account-unique. The account id goes into the hash only, never into an output. Without it
            # (no shared context) the key stays blank rather than guessed.
            id_remote = (
                f"{codecommit_ctx.account_id}/{target.full_name}" if codecommit_ctx and codecommit_ctx.account_id else None
            )
        elif id_platform == "azure-devops":
            id_remote = f"https://{id_host}/{id_collection + '/' if id_collection else ''}{target.full_name}"
        else:
            id_remote = f"{id_host}/{target.full_name}"
        ids = repo_id.compute(
            str(clone_path) if target.vcs == "git" else None,
            remote=id_remote if id_host else None,
            host=id_host or None,
            default_branch=row["default_branch"] if row["default_branch"] != "not_collected_offline" else None,
            vcs=target.vcs,
        )
        row["platform"], row["host"] = id_platform, id_host
        for key in repo_id.FIELDS:
            row[key] = "" if ids[key] is None else ids[key]
        id_fields = {"platform": id_platform, "host": id_host, **{k: row[k] for k in repo_id.FIELDS}}

        if target.platform != "local":
            row["measured_branch"] = (
                row["default_branch"]
                if USE_DEFAULT_BRANCH
                else select_latest_branch(clone_path, row["default_branch"], log)
                or row["default_branch"]
            )
        elif is_p4:
            row["measured_branch"] = p4_scope  # a depot path has one head; there is no branch to pick
        elif is_plastic or is_svn:
            row["measured_branch"] = row["default_branch"]  # the main branch head / the URL's path
        else:
            wanted = client_branch_for(clone_path)
            client_pick = checkout_client_branch(clone_path, wanted, log) if wanted else ""
            row["measured_branch"] = client_pick or (
                select_latest_branch(clone_path, row["default_branch"], log, local=True) or row["default_branch"]
                if LOCAL_LATEST_BRANCH and not USE_DEFAULT_BRANCH
                else row["default_branch"]
            )

        if is_p4:
            assert p4_conn is not None
            log.info("p4 %s: reading changelist history", p4_scope)
            p4_changes = list(p4_metrics.iter_changes(p4_conn, p4_scope, timeout=GIT_LOG_TIMEOUT_SECONDS, log=log))
            log.info("p4 %s: %s changelists; reading authors and server inventory", p4_scope, f"{len(p4_changes):,}")
            git_stats = p4_metrics.aggregate_p4_stats(p4_conn, p4_scope, is_bot_author, log, changes=p4_changes)
            p4_info = target.meta.get("p4") or {}
            if p4_info.get("local_root") or p4_info.get("local_dirs"):
                # the files are already on this machine: measure them in place, download nothing, delete nothing
                clone_path = p4_metrics.resolve_local_tree(p4_scope, p4_info.get("local_root"), p4_info.get("local_dirs"))
                check = p4_metrics.workspace_check(p4_conn, p4_scope, clone_path)
                git_stats["tree_source"] = "local workspace"
                git_stats["workspace_check"] = check
                log.info("p4 %s: measuring the local workspace %s (%s files)", p4_scope, clone_path, f"{check['files_local']:,}")
                if check.get("checked") and not check["within_tolerance"]:
                    log.warning(
                        "p4 %s: the local folder differs from the depot head (files %s vs %s, bytes %s vs %s): it may be "
                        "behind head or hold untracked files, which skews LOC, language and test metrics",
                        p4_scope, f"{check['files_local']:,}", f"{check['files_server']:,}",
                        p4_metrics.human_bytes(check["bytes_local"]), p4_metrics.human_bytes(check["bytes_server"]),
                    )
            else:
                git_stats["tree_source"] = "downloaded head revision"
                scratch_tree = clone_path
                p4_metrics.sync_working_tree(p4_conn, p4_scope, clone_path, log)
            write_json(git_dir / "p4_stats.json", git_stats)
        elif is_plastic:
            assert plastic_conn is not None
            log.info("plastic %s: reading changesets", plastic_repo)
            plastic_changes = list(plastic_metrics.iter_changesets(plastic_conn, plastic_repo, timeout=GIT_LOG_TIMEOUT_SECONDS))
            log.info("plastic %s: %s changesets; reading authors and merges", plastic_repo, f"{len(plastic_changes):,}")
            git_stats = plastic_metrics.aggregate_plastic_stats(
                plastic_conn, plastic_repo, is_bot_author, log, changes=plastic_changes
            )
            pl_info = target.meta.get("plastic") or {}
            if pl_info.get("local_root") or pl_info.get("local_dirs"):
                # the files are already on this machine: measure them in place, download nothing, delete nothing
                clone_path = plastic_metrics.resolve_local_tree(plastic_repo, pl_info.get("local_root"), pl_info.get("local_dirs"))
                files_local, bytes_local = plastic_metrics.tree_stats(clone_path)
                git_stats["tree_source"] = "local workspace"
                git_stats["workspace_check"] = {"tree": str(clone_path), "files_local": files_local, "bytes_local": bytes_local, "checked": False,
                                                "note": "not compared with the server; update the workspace to the latest changeset first"}
                log.info("plastic %s: measuring the local workspace %s (%s files); it is not compared with the server head",
                         plastic_repo, clone_path, f"{files_local:,}")
            else:
                git_stats["tree_source"] = "downloaded main branch head"
                scratch_tree = clone_path
                plastic_metrics.sync_working_tree(plastic_conn, plastic_repo, clone_path, log)
            write_json(git_dir / "plastic_stats.json", git_stats)
        elif is_svn:
            assert svn_conn is not None
            log.info("svn %s: reading revision history", svn_url)
            svn_changes = list(svn_metrics.iter_revisions(svn_conn, svn_url, svn_info, timeout=GIT_LOG_TIMEOUT_SECONDS))
            log.info("svn %s: %s revisions; reading authors", svn_url, f"{len(svn_changes):,}")
            git_stats = svn_metrics.aggregate_svn_stats(svn_conn, svn_url, svn_info, is_bot_author, log, changes=svn_changes)
            sv_info = target.meta.get("svn") or {}
            if sv_info.get("local_root") or sv_info.get("local_dirs"):
                # the files are already on this machine: measure them in place, download nothing, delete nothing
                clone_path = svn_metrics.resolve_local_tree(svn_url, sv_info.get("local_root"), sv_info.get("local_dirs"))
                check = svn_metrics.workspace_check(svn_conn, svn_url, clone_path)
                git_stats["tree_source"] = "local working copy"
                git_stats["workspace_check"] = check
                log.info("svn %s: measuring the local working copy %s (%s files)", svn_url, clone_path, f"{check['files_local']:,}")
                if not check.get("checked"):
                    log.warning("svn %s: the local folder could not be compared with the repository (%s)", svn_url, check.get("note"))
                elif not check["within_tolerance"]:
                    log.warning(
                        "svn %s: the local working copy is at revision %s but the URL is at %s, with %s modified items: "
                        "it is behind or edited, which skews LOC, language and test metrics",
                        svn_url, check["working_copy_revision"], check["head_revision"], check["modified_items"],
                    )
            else:
                git_stats["tree_source"] = "exported head revision"
                scratch_tree = clone_path
                svn_metrics.export_head(svn_conn, svn_url, clone_path, log)
            write_json(git_dir / "svn_stats.json", git_stats)
        elif is_hg:
            git_stats = hg_metrics.aggregate_hg_stats(hg_repo, is_bot_author, log)
            clone_path, tree_branch, is_scratch = hg_metrics.prepare_working_tree(
                hg_repo, clones_dir / f"{slug}-hg-archive", log
            )
            if is_scratch:
                scratch_tree = clone_path
                row["measured_branch"] = tree_branch
                row["default_branch"] = tree_branch
            write_json(git_dir / "hg_stats.json", git_stats)
        else:
            git_stats = aggregate_git_stats(clone_path)
        git_stats.update(id_fields)
        write_json(git_dir / "git_stats.json", git_stats)
        row["total_commits"] = git_stats["total_commits"]
        row["first_commit"] = git_stats["first_commit"] or ""
        row["last_commit_date"] = git_stats["last_commit"] or ""
        row["span_days"] = (
            git_stats["span_days"] if git_stats["span_days"] is not None else ""
        )
        row["recency_days"] = (
            git_stats["recency_days"] if git_stats["recency_days"] is not None else ""
        )
        row["human_authors"] = git_stats["human_authors"]
        row["bot_authors"] = git_stats["bot_authors"]
        row["bot_commit_ratio"] = git_stats["bot_commit_ratio"]

        if is_p4:
            _, p4_integrations = p4_metrics.export_commits_jsonl(
                p4_conn,
                p4_scope,
                git_dir / "commits.jsonl",
                changes=p4_changes,
                is_bot=is_bot_author,
                max_commits=COMMIT_DETAIL_LIMIT,
                timeout=GIT_LOG_TIMEOUT_SECONDS,
                log=log,
                write_json=write_json,
            )
        elif is_plastic:
            _, plastic_merges = plastic_metrics.export_commits_jsonl(
                plastic_conn,
                plastic_repo,
                git_dir / "commits.jsonl",
                changes=plastic_changes,
                merges=plastic_metrics.merge_destinations(plastic_conn, plastic_repo),
                is_bot=is_bot_author,
                max_commits=COMMIT_DETAIL_LIMIT,
                timeout=GIT_LOG_TIMEOUT_SECONDS,
                log=log,
                write_json=write_json,
            )
        elif is_svn:
            _, svn_merges = svn_metrics.export_commits_jsonl(
                svn_conn,
                svn_url,
                git_dir / "commits.jsonl",
                changes=svn_changes,
                is_bot=is_bot_author,
                max_commits=COMMIT_DETAIL_LIMIT,
                timeout=GIT_LOG_TIMEOUT_SECONDS,
                log=log,
                write_json=write_json,
            )
        elif is_hg:
            hg_metrics.export_commits_jsonl(
                hg_repo,
                git_dir / "commits.jsonl",
                is_bot=is_bot_author,
                total_commits=git_stats.get("total_commits"),
                max_commits=COMMIT_DETAIL_LIMIT,
                timeout=GIT_LOG_TIMEOUT_SECONDS,
                log=log,
                write_json=write_json,
            )
        else:
            export_commits_jsonl(
                clone_path,
                git_dir / "commits.jsonl",
                total_commits=git_stats.get("total_commits"),
                log=log,
            )

        if commit_hashes_enabled:
            # Complete (not capped like commits.jsonl) and taken while the clone still exists.
            if is_plastic or is_svn:
                pass  # changeset / revision ids are repository-local, so no hash file; duplicate_pct stays blank
            elif is_p4:
                # Changelist numbers are server-local, so they are never comparable between depots:
                # no hash file, and duplicate_pct stays blank (unknown) for Perforce targets.
                pass
            elif is_hg:
                # No duplicate_loc for Mercurial: commit_loc.txt.gz comes from a numstat log of a Git clone,
                # so the column stays blank (unknown) for hg repos.
                collect_commit_hashes_hg(hg_repo, hashes_path, log)
            else:
                collect_commit_hashes(clone_path, hashes_path, log)
                collect_commit_loc(clone_path, loc_path, log)

        if not (is_p4 or is_hg or is_plastic or is_svn):
            # Tamper evidence read from the repository while it still exists: see integrity.py.
            integrity.write_repo_integrity(clone_path, git_dir, row.get("measured_branch", ""), log)

        scc = run_scc(clone_path)
        scc_files = scc.pop("files", [])
        write_json(git_dir / "scc.json", scc)
        row["loc"] = scc["loc"]

        if target.platform == "local":
            primary_language, language_breakdown = scc_languages_breakdown(scc)
            detected_prs = (
                p4_integrations
                if is_p4
                else plastic_merges
                if is_plastic
                else svn_merges
                if is_svn
                else detect_merged_prs_from_hg(hg_repo)
                if is_hg
                else detect_merged_prs_from_git(clone_path)
            )
            write_json(git_dir / "merged_prs_detected_from_git.json", detected_prs)
            row["repo_created_at"] = git_stats["first_commit"] or ""
            row["primary_language"] = primary_language
            row["languages_breakdown"] = language_breakdown
            row["size_kb"] = working_tree_size_kb(clone_path)
            row["local_merges"] = len(detected_prs)
            row["contributor_count"] = (
                git_stats["human_authors"] + git_stats["bot_authors"]
            )

        if target.platform in ("bitbucket", "azure-devops", "codecommit"):
            row["contributor_count"] = (
                git_stats["human_authors"] + git_stats["bot_authors"]
            )
        if target.platform in ("azure-devops", "codecommit"):
            # No language API: derive both language columns from SCC code LOC (the local-target path does the same).
            row["primary_language"], row["languages_breakdown"] = scc_languages_breakdown(scc)

        row["project_name"] = org
        row["total_files"] = count_total_files(clone_path)
        if is_hg or is_p4 or is_plastic or is_svn:
            # Metrics the Git-shaped summary hides (change size, binary share, activity, authorship, branch copies).
            extra: dict[str, Any] = {}
            if is_p4:
                assert p4_conn is not None
                git_stats["integration_changelists"] = len(p4_integrations)
                write_json(git_dir / "p4_stats.json", git_stats)
                extra.update(p4_metrics.branch_origin(p4_conn, p4_scope, row["total_files"], log))
            elif is_plastic:
                git_stats["merge_changesets"] = len(plastic_merges)
                write_json(git_dir / "plastic_stats.json", git_stats)
            elif is_svn:
                git_stats["merge_revisions"] = len(svn_merges)
                write_json(git_dir / "svn_stats.json", git_stats)
            else:
                extra["has_largefiles"] = (clone_path / ".hglf").is_dir()
                extra["has_subrepos"] = bool(git_stats.get("has_subrepos"))
            write_json(
                git_dir / "vcs_extra.json",
                vcs_extra.collect(
                    repo=target.full_name,
                    vcs=target.vcs,
                    tree=clone_path,
                    commits_jsonl=git_dir / "commits.jsonl",
                    stats=git_stats,
                    extra=extra,
                ),
            )
        row["has_tests"] = detect_tests(clone_path)
        row["has_test_runner"] = detect_test_runner(clone_path)
        row["has_ci_cd"] = detect_ci_cd(clone_path)
        row["test_source_loc_pct"] = test_source_loc_pct(scc_files)
        row["has_library_code"] = detect_library_code(clone_path)
        path_pcts = path_bucket_loc_pcts(clone_path)
        row["open_source_loc_pct"] = path_pcts["open_source_loc_pct"]
        row["library_modules_loc_pct"] = path_pcts["library_modules_loc_pct"]
        write_json(git_dir / "loc_path_pcts.json", path_pcts)
        row.update(
            structure_metrics(
                clone_path,
                is_test=_path_is_test,
                skip_dirs=SKIP_WALK_DIRS,
            )
        )
        if pr_tiers is not None:
            row.update(pr_tiers[0])
            write_json(api_dir / "pr_tiers.json", pr_tiers[1])
        if llm_config is not None:
            try:
                row.update(run_llm_analysis(clone_path, row, llm_config))
            except Exception as exc:
                row["llm_analysis_error"] = str(exc)[:500]

        # Open source / vibe-coded: append "<PRs affected>[,>50%:<PRs mostly affected>]" to the repo-level value.
        # Git history only: a Mercurial repo keeps the repo-level value without PR counts.
        pr_counts = None if is_hg or is_p4 or is_plastic or is_svn else collect_pr_signals(clone_path, pr_signals_path, log)
        if pr_counts is not None:
            row["open_source_loc_pct"] = pr_signals.with_pr_counts(
                row["open_source_loc_pct"], pr_signals.tally(pr_counts, "oss")
            )
            row["vibe_code_signals"] = pr_signals.with_pr_counts(
                row["vibe_code_signals"], pr_signals.tally(pr_counts, "ai")
            )

        if target.platform != "local":
            try:
                shutil.rmtree(clone_path)
            except OSError as exc:
                log.warning(
                    "Failed to delete clone %s: %s (disk space may accumulate)",
                    target.full_name,
                    exc,
                )
            except Exception as exc:
                log.warning(
                    "Unexpected error deleting clone %s: %s",
                    target.full_name,
                    exc,
                )
        if scratch_tree is not None:
            shutil.rmtree(scratch_tree, ignore_errors=True)
        log.info(
            "OK %s: merged_prs=%s local_merges=%s loc=%s span_days=%s",
            target.full_name,
            row["merged_prs"],
            row["local_merges"],
            row["loc"],
            row["span_days"],
        )
    except Exception as exc:
        row["error"] = redact_secrets(str(exc))[:500]
        row["error_class"] = classify_error(exc)
        hashes_path.unlink(missing_ok=True)  # a failed repo is unknown, not a repo with a partial history
        log.exception(
            "FAIL %s [%s]: %s",
            target.full_name,
            row["error_class"],
            row["error"],
        )
        if scratch_tree is not None:
            shutil.rmtree(scratch_tree, ignore_errors=True)
        if target.platform != "local":
            try:
                shutil.rmtree(clone_path)
            except OSError as exc:
                # If the original error was disk_full, escalate cleanup failure to CRITICAL
                if row["error_class"] == "disk_full":
                    log.critical(
                        "CRITICAL: Cannot delete clone directory %s. Disk space may accumulate. "
                        "Manual cleanup required: rm -rf %s\nCleanup error: %s",
                        target.full_name,
                        clone_path,
                        exc,
                    )
                else:
                    log.warning(
                        "Failed to delete clone %s: %s",
                        target.full_name,
                        exc,
                    )
            except Exception as exc:
                log.warning(
                    "Unexpected error deleting clone %s: %s",
                    target.full_name,
                    exc,
                )

    return row


def zip_run_dir(run_dir: Path) -> Path:
    zip_path = run_dir.with_suffix(".zip")
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in run_dir.rglob("*"):
            if path.is_file():
                # Keep the live clone cache out of the deliverable archive.
                if "clones/" in path.relative_to(run_dir).as_posix():
                    continue
                zf.write(path, path.relative_to(run_dir.parent).as_posix())
    return zip_path


def serialize_targets(targets: list[RepoTarget]) -> list[dict[str, Any]]:
    return [
        {
            "platform": target.platform,
            "org": target.org,
            "full_name": target.full_name,
            "meta": target.meta,
            "local_path": str(target.local_path) if target.local_path else None,
            "vcs": target.vcs,
        }
        for target in targets
    ]


def load_targets_from_repos_json(path: Path) -> list[RepoTarget] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, list) or not data:
        return None
    targets: list[RepoTarget] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        full_name = str(item.get("full_name") or "").strip()
        org = str(item.get("org") or "").strip()
        platform = str(item.get("platform") or "").strip()
        if not full_name or not org or not platform:
            continue
        local_raw = item.get("local_path")
        local_path = Path(local_raw) if local_raw else None
        meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}
        targets.append(
            RepoTarget(
                platform=platform,
                org=org,
                full_name=full_name,
                meta=meta,
                local_path=local_path,
                vcs=str(item.get("vcs") or "git"),
            )
        )
    return targets or None


def restore_azure_devops_settings(
    args: argparse.Namespace, targets: list[RepoTarget], *, host_given: bool, api_given: bool
) -> None:
    """A resumed Azure DevOps run talks to the host (and api-version) it started with, which repos.json holds in each
    target's meta. A flag given on the command line still wins. The saved values are validated again: repos.json is
    a file on disk, and the PAT goes to whatever host it names."""
    saved = next((t.meta for t in targets if t.platform == "azure-devops" and t.meta.get("azure_devops_host")), None)
    if not saved:
        return
    if not host_given:
        args.azure_devops_host = validate_azure_devops_host(
            str(saved["azure_devops_host"]), name="saved azure_devops_host"
        )
    if not api_given and saved.get("azure_devops_api_version"):
        args.azure_devops_api_version = validate_azure_devops_api_version(
            str(saved["azure_devops_api_version"]), name="saved azure_devops_api_version"
        )


def filter_targets_for_resume(
    targets: list[RepoTarget],
    checkpoint: JobCheckpoint,
    *,
    retry_failed: bool,
    retry_all_failed: bool,
) -> tuple[list[RepoTarget], int, int]:
    """Return (to_process, skipped_ok, skipped_failed)."""
    ok_keys = checkpoint.completed_ok_keys()
    failed_keys = checkpoint.failed_keys(retryable_only=not retry_all_failed)
    all_failed_keys = checkpoint.failed_keys(retryable_only=False)
    to_process: list[RepoTarget] = []
    skipped_ok = 0
    skipped_failed = 0
    for target in targets:
        key = target_row_key(target)
        if key in ok_keys:
            skipped_ok += 1
            continue
        if key in all_failed_keys:
            if retry_failed and key in failed_keys:
                to_process.append(target)
            else:
                skipped_failed += 1
            continue
        to_process.append(target)
    return to_process, skipped_ok, skipped_failed


def retryable_failed_targets(targets: list[RepoTarget], checkpoint: JobCheckpoint) -> list[RepoTarget]:
    """Targets whose latest result failed on a timeout / network / rate-limit error. Not-found, auth and the like
    would fail the same way again, so they stay failed."""
    failed = checkpoint.failed_keys(retryable_only=True)
    return [target for target in targets if target_row_key(target) in failed]


def run_pass(
    targets: list[RepoTarget],
    checkpoint: JobCheckpoint,
    *,
    workers: int,
    log: logging.Logger,
    process_kwargs: dict[str, Any],
    label: str = "",
) -> None:
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(process_repo, target, **process_kwargs): target for target in targets}
        for fut in as_completed(futures):
            target = futures[fut]
            try:
                row = fut.result()
            except Exception as exc:
                log.exception("Worker crashed while collecting a repository result")
                row = empty_summary_row(target.org, target.full_name.split("/")[-1], target_subgroup(target))
                row["error"] = redact_secrets(f"worker crash: {exc}")[:500]
                row["error_class"] = classify_error(exc)
            checkpoint.record(row)
            progress = checkpoint.progress_snapshot()
            log.info(
                "%sProgress %s/%s ok=%s failed=%s",
                label,
                progress["done"],
                progress["total"],
                progress["ok"],
                progress["failed"],
            )


def run_passes(
    targets: list[RepoTarget],
    checkpoint: JobCheckpoint,
    *,
    workers: int,
    retry_passes: int,
    log: logging.Logger,
    process_kwargs: dict[str, Any],
    retry_pool: list[RepoTarget] | None = None,
) -> None:
    """Process ``targets``, then re-process the repos that failed on a retryable error, up to ``retry_passes`` times.
    The run is only finished once those retries are in. ``retry_pool`` is every target of the run (default: ``targets``),
    so failures kept from an earlier, resumed pass of the same run are retried as well."""
    if targets:
        run_pass(targets, checkpoint, workers=workers, log=log, process_kwargs=process_kwargs)
    pool = targets if retry_pool is None else retry_pool
    for number in range(1, max(0, retry_passes) + 1):
        again = retryable_failed_targets(pool, checkpoint)
        if not again:
            return
        # One repo at a time: these failed on timeouts / network / disk trouble, which running them all at once
        # again (as the first pass did) tends to reproduce.
        log.info(
            "Retry pass %s/%s: %s repos failed on a timeout, network or disk error; retrying one at a time",
            number,
            retry_passes,
            len(again),
        )
        run_pass(
            again,
            checkpoint,
            workers=1,
            log=log,
            process_kwargs=process_kwargs,
            label=f"Retry {number}/{retry_passes} ",
        )


def resolve_github_token(
    tokens: dict[str, str],
    github_token_name: str,
    github_token_fn: Callable[[], str] | None,
) -> str:
    if github_token_fn is not None:
        return github_token_fn()
    if github_token_name not in tokens:
        raise SystemExit(f"Missing {github_token_name!r} in tokens file")
    return tokens[github_token_name]


def build_targets(
    args: argparse.Namespace,
    tokens: dict[str, str],
    github_token_name: str,
    gitlab_token_name: str,
    github_token_fn: Callable[[], str] | None = None,
    codecommit_ctx: "codecommit_api.CodeCommitContext | None" = None,
) -> list[RepoTarget]:
    targets: list[RepoTarget] = []

    for org in args.github_org or []:
        gh_token = resolve_github_token(tokens, github_token_name, github_token_fn)
        for meta in list_github_repo_objects(gh_token, org, args.github_host):
            targets.append(
                RepoTarget(
                    platform="github",
                    org=org,
                    full_name=meta["full_name"],
                    meta=meta,
                )
            )

    if getattr(args, "github_accessible", False):
        gh_token = resolve_github_token(tokens, github_token_name, github_token_fn)
        for meta in list_github_accessible_repo_objects(gh_token, args.github_host):
            full_name = str(meta["full_name"])
            targets.append(
                RepoTarget(
                    platform="github",
                    org=full_name.split("/", 1)[0],
                    full_name=full_name,
                    meta=meta,
                )
            )

    for full_name in args.github_repo or []:
        gh_token = resolve_github_token(tokens, github_token_name, github_token_fn)
        meta = fetch_github_repo(gh_token, full_name.strip("/"), args.github_host)
        targets.append(
            RepoTarget(
                platform="github",
                org=meta["full_name"].split("/", 1)[0],
                full_name=meta["full_name"],
                meta=meta,
            )
        )

    for group in args.gitlab_group or []:
        if gitlab_token_name not in tokens:
            raise SystemExit(f"Missing {gitlab_token_name!r} in tokens file")
        group_targets: list[RepoTarget] = []
        for meta in list_gitlab_project_objects(
            tokens[gitlab_token_name], group, args.gitlab_host
        ):
            group_targets.append(
                RepoTarget(
                    platform="gitlab",
                    org=group,
                    full_name=meta["path_with_namespace"],
                    meta=meta,
                )
            )
        if args.gitlab_repo:
            group_targets = filter_local_targets(group_targets, args.gitlab_repo)
        targets.extend(group_targets)

    if getattr(args, "gitlab_accessible", False):
        if gitlab_token_name not in tokens:
            raise SystemExit(f"Missing {gitlab_token_name!r} in tokens file")
        for meta in list_gitlab_accessible_project_objects(
            tokens[gitlab_token_name], args.gitlab_host
        ):
            full_name = str(meta["path_with_namespace"])
            targets.append(
                RepoTarget(
                    platform="gitlab",
                    org=full_name.split("/", 1)[0],
                    full_name=full_name,
                    meta=meta,
                )
            )

    if args.gitlab_repo and not args.gitlab_group:
        if gitlab_token_name not in tokens:
            raise SystemExit(f"Missing {gitlab_token_name!r} in tokens file")
        for path_with_namespace in args.gitlab_repo:
            meta = fetch_gitlab_project(
                tokens[gitlab_token_name],
                path_with_namespace.strip("/"),
                args.gitlab_host,
            )
            full_name = str(meta["path_with_namespace"])
            targets.append(
                RepoTarget(
                    platform="gitlab",
                    org=full_name.split("/", 1)[0],
                    full_name=full_name,
                    meta=meta,
                )
            )

    bb_workspaces = getattr(args, "bitbucket_workspace", None) or []
    bb_repos = getattr(args, "bitbucket_repo", None) or []
    if bb_workspaces or bb_repos:
        bb_token_name = getattr(args, "bitbucket_token_name", DEFAULT_BITBUCKET_TOKEN_NAME)
        if bb_token_name not in tokens:
            raise SystemExit(f"Missing {bb_token_name!r} in tokens file")
        bb_token = tokens[bb_token_name]
        bb_email = tokens.get(
            getattr(args, "bitbucket_email_name", DEFAULT_BITBUCKET_EMAIL_NAME), ""
        )
        for workspace in bb_workspaces:
            ws_targets = [
                RepoTarget(
                    platform="bitbucket",
                    org=workspace,
                    full_name=str(meta["full_name"]),
                    meta=meta,
                )
                for meta in list_bitbucket_repo_objects(bb_token, workspace, bb_email)
            ]
            if bb_repos:
                ws_targets = filter_local_targets(ws_targets, bb_repos)
            targets.extend(ws_targets)
        if bb_repos and not bb_workspaces:
            for full_name in bb_repos:
                meta = fetch_bitbucket_repo(bb_token, full_name.strip("/"), bb_email)
                full = str(meta["full_name"])
                targets.append(
                    RepoTarget(
                        platform="bitbucket",
                        org=full.split("/", 1)[0],
                        full_name=full,
                        meta=meta,
                    )
                )

    az_orgs = getattr(args, "azure_devops_org", None) or []
    az_repos = getattr(args, "azure_devops_repo", None) or []
    az_projects = getattr(args, "azure_devops_project", None) or []
    if az_orgs or az_repos:
        az_token_name = getattr(args, "azure_devops_token_name", DEFAULT_AZURE_DEVOPS_TOKEN_NAME)
        if az_token_name not in tokens:
            raise SystemExit(f"Missing {az_token_name!r} in tokens file")
        az_token = tokens[az_token_name]
        az_host = getattr(args, "azure_devops_host", None) or DEFAULT_AZURE_DEVOPS_HOST
        az_api = getattr(args, "azure_devops_api_version", None) or AZURE_DEVOPS_API_VERSION
        # Host and api-version go into repos.json with the target, so --resume keeps talking to the same server.
        az_settings = {"azure_devops_host": az_host, "azure_devops_api_version": az_api}
        for org in az_orgs:
            org_targets = [
                RepoTarget(
                    platform="azure-devops", org=org, full_name=str(meta["full_name"]), meta={**meta, **az_settings}
                )
                for project in (az_projects or [""])
                for meta in list_azure_devops_repo_objects(az_token, org, az_host, project, api_version=az_api)
            ]
            if az_repos:
                org_targets = filter_local_targets(org_targets, az_repos)
            targets.extend(org_targets)
        if az_repos and not az_orgs:
            for full_name in az_repos:
                parts = [p for p in full_name.strip("/").split("/") if p]
                if len(parts) != 3:
                    raise SystemExit(
                        f"--azure-devops-repo expects org/project/repo, got {full_name!r}"
                    )
                meta = fetch_azure_devops_repo(
                    az_token, parts[0], parts[1], parts[2], az_host, api_version=az_api
                )
                targets.append(
                    RepoTarget(
                        platform="azure-devops",
                        org=parts[0],
                        full_name=str(meta["full_name"]),
                        meta={**meta, **az_settings},
                    )
                )
    # Names only: a pasted "<account>/<repo>" from an older picker still works.
    cc_repos = [r.strip().split("/")[-1] for r in (getattr(args, "codecommit_repo", None) or []) if r.strip()]
    if getattr(args, "codecommit_all", False) or cc_repos:
        if codecommit_ctx is None:
            raise SystemExit("CodeCommit needs credentials and a region (see --codecommit-region)")
        cc_org = codecommit_ctx.org  # codecommit-<region>: the account id never becomes an org, path or label
        try:
            if getattr(args, "codecommit_all", False):
                cc_targets = [
                    RepoTarget(platform="codecommit", org=cc_org, full_name=str(meta["full_name"]), meta=meta)
                    for meta in codecommit_api.list_repos(
                        codecommit_ctx.client, codecommit_ctx.region, codecommit_ctx.creds.secrets
                    )
                ]
                if cc_repos:
                    cc_targets = filter_local_targets(cc_targets, cc_repos)
                targets.extend(cc_targets)
            else:
                for name in cc_repos:
                    meta = codecommit_api.fetch_repo(
                        codecommit_ctx.client, name, codecommit_ctx.region, codecommit_ctx.creds.secrets
                    )
                    targets.append(
                        RepoTarget(platform="codecommit", org=cc_org, full_name=str(meta["full_name"]), meta=meta)
                    )
        except codecommit_api.CodeCommitError as exc:
            raise SystemExit(str(exc)) from exc

    if not targets:
        raise SystemExit(
            "Provide --github-org / --github-repo / --github-accessible / "
            "--gitlab-group / --gitlab-repo / --gitlab-accessible / "
            "--bitbucket-workspace / --bitbucket-repo / "
            "--azure-devops-org / --azure-devops-repo / "
            "--codecommit-all / --codecommit-repo"
        )
    # De-duplicate by platform + full_name while preserving order.
    seen: set[tuple[str, str]] = set()
    unique: list[RepoTarget] = []
    for target in targets:
        key = (target.platform, target.full_name)
        if key in seen:
            continue
        seen.add(key)
        unique.append(target)
    return unique


def resolve_app_settings(
    args: argparse.Namespace,
    tokens: dict[str, str],
) -> tuple[str, Path]:
    app_id = (
        args.github_app_id
        or tokens.get("github_app_id")
        or os.environ.get("GITHUB_APP_ID")
        or DEFAULT_GITHUB_APP_ID
    )
    pem_raw = (
        str(args.github_app_pem)
        if args.github_app_pem
        else tokens.get("github_app_pem")
        or os.environ.get("GITHUB_APP_PEM")
        or str(DEFAULT_GITHUB_APP_PEM)
    )
    pem_path = Path(pem_raw)
    if not pem_path.is_absolute():
        pem_path = (CODING / pem_path).resolve()
    return str(app_id), pem_path


def build_github_app_token_fn(
    args: argparse.Namespace,
    tokens: dict[str, str],
) -> tuple[Callable[[], str], int, str]:
    """Return (token_fn, installation_id, account_login_hint)."""
    app_id, pem_path = resolve_app_settings(args, tokens)
    installation_id = args.installation_id
    account_hint = ""

    if installation_id is None:
        # Prefer explicit org from CLI to resolve installation.
        candidates = list(args.github_org or [])
        for repo in args.github_repo or []:
            candidates.append(repo.strip("/").split("/", 1)[0])
        if not candidates:
            raise SystemExit(
                "--github-app requires --installation-id or --github-org/--github-repo "
                "to resolve the installation"
            )
        account_hint = candidates[0]
        installation_id = find_installation_id(
            app_id, pem_path, account_hint, host=args.github_host
        )
    else:
        # Best-effort label for logs
        for inst in list_installations(app_id, pem_path, host=args.github_host):
            if int(inst["installation_id"]) == int(installation_id):
                account_hint = inst.get("account_login") or ""
                break

    provider = InstallationTokenProvider(
        app_id,
        pem_path,
        installation_id,
        host=args.github_host,
    )
    return provider.get, int(installation_id), account_hint


def cmd_list_installations(args: argparse.Namespace, tokens: dict[str, str]) -> int:
    app_id, pem_path = resolve_app_settings(args, tokens)
    installs = list_installations(app_id, pem_path, host=args.github_host)
    rows = [
        {
            "installation_id": i["installation_id"],
            "account_login": i["account_login"],
            "account_type": i["account_type"],
            "repository_selection": i["repository_selection"],
            "suspended_at": i["suspended_at"],
            "html_url": i["html_url"],
        }
        for i in installs
    ]
    print(json.dumps({"app_id": app_id, "count": len(rows), "installations": rows}, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Extract org raw API + git data; write summary.csv + zip"
    )
    parser.add_argument("--tokens-file", type=Path, default=CODING / "tokens")
    parser.add_argument(
        "--output-dir", type=Path, default=CODING / "outputs" / "raw-extracts"
    )
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument(
        "--clone-timeout",
        type=int,
        default=DEFAULT_CLONE_TIMEOUT_SECONDS,
        help=(
            "Seconds before a git clone is aborted (default: "
            f"{DEFAULT_CLONE_TIMEOUT_SECONDS}). Failed clones are skipped so the run continues."
        ),
    )
    parser.add_argument(
        "--clone-retries",
        type=int,
        default=DEFAULT_CLONE_RETRIES,
        help=(
            "Extra clone attempts after a timeout/network failure "
            f"(default: {DEFAULT_CLONE_RETRIES})."
        ),
    )
    parser.add_argument(
        "--clone-extended-timeout",
        type=int,
        default=DEFAULT_CLONE_EXTENDED_TIMEOUT_SECONDS,
        help=(
            "Seconds for one last clone try after the normal attempts timed out or hit a network error "
            f"(default: {DEFAULT_CLONE_EXTENDED_TIMEOUT_SECONDS}; 0 disables it)."
        ),
    )
    parser.add_argument(
        "--end-retry-passes",
        type=int,
        default=DEFAULT_END_RETRY_PASSES,
        help=(
            "Passes at the end of the run that re-process repos which failed on a timeout, network or rate-limit "
            f"error (default: {DEFAULT_END_RETRY_PASSES}; 0 disables). Not-found and permission failures are never retried."
        ),
    )
    parser.add_argument(
        "--resume",
        type=Path,
        default=None,
        help="Resume an interrupted run directory (skips repos already marked OK in summary.csv)",
    )
    parser.add_argument(
        "--retry-failed",
        action="store_true",
        help="With --resume, re-process failed repos (retryable errors by default; see --retry-all-failed)",
    )
    parser.add_argument(
        "--retry-all-failed",
        action="store_true",
        help="With --resume --retry-failed, retry every failed repo, not only timeout/network/rate-limit",
    )
    parser.add_argument("--github-host", default=os.environ.get("GITHUB_HOST", "github.com"))
    parser.add_argument("--gitlab-host", default=os.environ.get("GITLAB_HOST", "gitlab.com"))
    parser.add_argument(
        "--azure-devops-host",
        default=None,
        help=(
            f"Azure DevOps host (default: $AZURE_DEVOPS_HOST or {DEFAULT_AZURE_DEVOPS_HOST}); set it for Azure DevOps "
            "Server / on-prem: host[:port][/collection], e.g. server.corp/tfs/DefaultCollection. Without a path the "
            "collection URL is https://<host>/<org>; with one, the path is the collection and --azure-devops-org is "
            "only a label (use the collection name). A resumed run reuses the host saved in repos.json"
        ),
    )
    parser.add_argument(
        "--azure-devops-api-version",
        default=None,
        help=(
            f"Azure DevOps REST api-version (default: $AZURE_DEVOPS_API_VERSION or {DEFAULT_AZURE_DEVOPS_API_VERSION}). "
            "7.1 needs Azure DevOps Services or Azure DevOps Server 2022.1+; older servers need e.g. 6.0 "
            "(Server 2020) or 5.0 (Server 2019)"
        ),
    )
    parser.add_argument(
        "--github-token-name",
        default=DEFAULT_GITHUB_TOKEN_NAME,
        help=f"Key in tokens file for GitHub PAT mode (default: {DEFAULT_GITHUB_TOKEN_NAME})",
    )
    parser.add_argument(
        "--gitlab-token-name",
        default=DEFAULT_GITLAB_TOKEN_NAME,
        help=f"Key in tokens file for GitLab (default: {DEFAULT_GITLAB_TOKEN_NAME})",
    )
    parser.add_argument(
        "--bitbucket-token-name",
        default=DEFAULT_BITBUCKET_TOKEN_NAME,
        help=f"Key in tokens file for Bitbucket (default: {DEFAULT_BITBUCKET_TOKEN_NAME})",
    )
    parser.add_argument(
        "--bitbucket-email-name",
        default=DEFAULT_BITBUCKET_EMAIL_NAME,
        help=(
            "Key in tokens file holding the Atlassian email used for REST Basic auth "
            f"(default: {DEFAULT_BITBUCKET_EMAIL_NAME}); pass an empty string to send "
            "the token as a Bearer (workspace/repository access tokens)"
        ),
    )
    parser.add_argument(
        "--azure-devops-token-name",
        default=DEFAULT_AZURE_DEVOPS_TOKEN_NAME,
        help=f"Key in tokens file for the Azure DevOps PAT (default: {DEFAULT_AZURE_DEVOPS_TOKEN_NAME})",
    )
    parser.add_argument(
        "--aws-access-key-id-name",
        default=DEFAULT_AWS_ACCESS_KEY_ID_NAME,
        help=f"Key in tokens file for the AWS access key id (default: {DEFAULT_AWS_ACCESS_KEY_ID_NAME})",
    )
    parser.add_argument(
        "--aws-secret-access-key-name",
        default=DEFAULT_AWS_SECRET_ACCESS_KEY_NAME,
        help=f"Key in tokens file for the AWS secret access key (default: {DEFAULT_AWS_SECRET_ACCESS_KEY_NAME})",
    )
    parser.add_argument(
        "--aws-session-token-name",
        default=DEFAULT_AWS_SESSION_TOKEN_NAME,
        help=f"Key in tokens file for an optional AWS session token (default: {DEFAULT_AWS_SESSION_TOKEN_NAME})",
    )
    parser.add_argument(
        "--aws-region-name",
        default=DEFAULT_AWS_REGION_NAME,
        help=f"Key in tokens file for the AWS region (default: {DEFAULT_AWS_REGION_NAME})",
    )
    parser.add_argument(
        "--github-app",
        action="store_true",
        help="Authenticate via GitHub App installation token instead of a PAT",
    )
    parser.add_argument(
        "--github-app-id",
        default=None,
        help=f"GitHub App ID (default: {DEFAULT_GITHUB_APP_ID})",
    )
    parser.add_argument(
        "--github-app-pem",
        type=Path,
        default=None,
        help=f"Path to GitHub App private key PEM (default: {DEFAULT_GITHUB_APP_PEM.name})",
    )
    parser.add_argument(
        "--installation-id",
        type=int,
        default=None,
        help="GitHub App installation id (optional if --github-org can resolve it)",
    )
    parser.add_argument(
        "--list-installations",
        action="store_true",
        help="Print all GitHub App installations (id + account) and exit",
    )
    parser.add_argument(
        "--local-repos-dir",
        type=Path,
        help="Directory containing fully cloned Mercurial repositories; only valid with --hg (offline git analysis was removed)",
    )
    parser.add_argument(
        "--hg",
        action="store_true",
        help="Treat --local-repos-dir as Mercurial repositories (.hg); implies --offline",
    )
    parser.add_argument(
        "--p4-port",
        default="",
        help="Perforce server (P4PORT, e.g. ssl:perforce.example.com:1666). Profiles each --p4-path; "
        "implies --offline. The password/ticket is read from the P4_PASSWORD or P4_TICKET env var.",
    )
    parser.add_argument("--p4-user", default="", help="Perforce user name (default: $P4USER)")
    parser.add_argument(
        "--p4-local-root",
        default="",
        help="Folder holding already-synced Perforce workspaces: each --p4-path is measured in place "
        "(ROOT/<path under the depot>, or ROOT/<depot>/<path>) instead of being downloaded. A run never "
        "falls back to a download when the folder is missing.",
    )
    parser.add_argument(
        "--p4-local-dir",
        action="append",
        default=[],
        metavar="DEPOTPATH=DIR",
        help="Measure this depot path from an existing folder (repeatable; overrides --p4-local-root for that path)",
    )
    parser.add_argument(
        "--p4-path",
        action="append",
        default=[],
        help="Depot path to profile, e.g. //depot/project (repeatable). Each becomes one repo row.",
    )
    parser.add_argument(
        "--plastic-server",
        default="",
        help="Plastic SCM / Unity Version Control server (host:8087 or org@cloud). Profiles each --plastic-repo; "
        "implies --offline. The password is read from the PLASTIC_PASSWORD env var; without one the user's own "
        "configured `cm` client is used.",
    )
    parser.add_argument("--plastic-user", default="", help="Plastic user name (only with PLASTIC_PASSWORD)")
    parser.add_argument(
        "--plastic-repo",
        action="append",
        default=[],
        help="Plastic repository to profile (repeatable). Each becomes one repo row.",
    )
    parser.add_argument(
        "--plastic-local-root",
        default="",
        help="Folder holding already-updated Plastic workspaces named after the repositories: each repo is "
        "measured in place (ROOT/<repo>) instead of being downloaded. Never falls back to a download.",
    )
    parser.add_argument(
        "--plastic-local-dir",
        action="append",
        default=[],
        metavar="REPO=DIR",
        help="Measure this repository from an existing workspace folder (repeatable)",
    )
    parser.add_argument(
        "--svn-url",
        action="append",
        default=[],
        help="Subversion repository URL to profile, e.g. https://host/svn/repo/trunk (repeatable; http, https, svn, "
        "svn+ssh, file). Implies --offline. The password is read from SVN_PASSWORD (given to svn on stdin); "
        "SVN_TRUST_SERVER_CERT=1 accepts a server certificate you have verified.",
    )
    parser.add_argument("--svn-user", default="", help="Subversion user name (only with SVN_PASSWORD)")
    parser.add_argument(
        "--svn-local-root",
        default="",
        help="Folder holding already-updated working copies named after each URL's path (slug 'svn-repo-trunk'): "
        "measured in place instead of exported. Never falls back to an export.",
    )
    parser.add_argument(
        "--svn-local-dir",
        action="append",
        default=[],
        metavar="URL=DIR",
        help="Measure this URL from an existing working copy folder (repeatable)",
    )
    parser.add_argument(
        "--local-repo",
        action="append",
        default=[],
        help="Offline mode only: include matching local repo folder names (repeatable)",
    )
    parser.add_argument(
        "--no-for-check",
        action="store_true",
        help="Deprecated, ignored (kept so existing callers keep working; for-check output was removed)",
    )
    parser.add_argument(
        "--for-check-refs",
        default="hash",
        help="Deprecated, ignored (kept so existing callers keep working; for-check output was removed)",
    )
    parser.add_argument(
        "--integrity-challenge",
        default="",
        help="Text issued by the receiver and written into INTEGRITY.json, so a run cannot be passed off as an "
        "earlier one. Tamper evidence is always written; set PROFILER_INTEGRITY_KEY to also sign it, and check "
        "with `python integrity.py verify <run folder or zip>`",
    )
    parser.add_argument(
        "--no-dedup",
        action="store_true",
        help="Skip the commit-hash comparison between repos (duplicate_pct / duplicate_commits / duplicates_with "
        "in summary.csv, duplicates.csv, git/<repo>/commit_hashes.txt.gz). On by default when the run has 2+ repos",
    )
    # Offline git analysis was removed: `offline` is set internally for Mercurial, Perforce, SVN and Plastic runs only.
    parser.set_defaults(offline=False)
    parser.add_argument(
        "--llm",
        action="store_true",
        help="Run opt-in OpenAI repository classification using temporary code samples",
    )
    parser.add_argument(
        "--llm-model",
        default=os.environ.get("OPENAI_MODEL", "gpt-4o-mini"),
        help="OpenAI model for --llm mode (default: gpt-4o-mini)",
    )
    parser.add_argument(
        "--ui",
        action="store_true",
        help="Launch the local browser interface instead of an extraction",
    )
    parser.add_argument("--ui-host", default="127.0.0.1")
    parser.add_argument("--ui-port", type=int, default=8766)
    parser.add_argument("--github-org", action="append", default=[])
    parser.add_argument("--github-repo", action="append", default=[])
    parser.add_argument(
        "--github-accessible",
        action="store_true",
        help=(
            "Include every GitHub repository the token can access "
            "(owner, collaborator, and organization member affiliations)"
        ),
    )
    parser.add_argument("--gitlab-group", action="append", default=[])
    parser.add_argument(
        "--gitlab-repo",
        action="append",
        default=[],
        help=(
            "GitLab project path (group/project). Alone: analyse these projects. "
            "With --gitlab-group: include only matching names or paths (repeatable)"
        ),
    )
    parser.add_argument(
        "--gitlab-accessible",
        action="store_true",
        help=(
            "Include every GitLab project the token can access via membership "
            "(any group or personal namespace)"
        ),
    )
    parser.add_argument(
        "--bitbucket-workspace",
        action="append",
        default=[],
        help="Bitbucket Cloud workspace slug (repeatable). There is no account-wide discovery",
    )
    parser.add_argument(
        "--bitbucket-repo",
        action="append",
        default=[],
        help=(
            "Bitbucket repository (workspace/repo). Alone: analyse these repositories. "
            "With --bitbucket-workspace: include only matching names or paths"
        ),
    )
    parser.add_argument(
        "--azure-devops-org",
        action="append",
        default=[],
        help="Azure DevOps organisation (repeatable): every repository across all its projects",
    )
    parser.add_argument(
        "--azure-devops-project",
        action="append",
        default=[],
        help="With --azure-devops-org: restrict to this project (repeatable)",
    )
    parser.add_argument(
        "--azure-devops-repo",
        action="append",
        default=[],
        help=(
            "Azure DevOps repository (org/project/repo). Alone: analyse these repositories. "
            "With --azure-devops-org: include only matching names or paths"
        ),
    )
    parser.add_argument(
        "--codecommit-region",
        default="",
        help=(
            "AWS region of the CodeCommit repositories (required with --codecommit-all / --codecommit-repo; "
            "else EXTRACT_AWS_REGION, the tokens file's aws_region, or AWS_REGION)"
        ),
    )
    parser.add_argument(
        "--codecommit-all",
        action="store_true",
        help="Include every CodeCommit repository in the credentials' account and --codecommit-region",
    )
    parser.add_argument(
        "--codecommit-repo",
        action="append",
        default=[],
        help=(
            "CodeCommit repository name (repeatable). Alone: analyse these repositories. "
            "With --codecommit-all: include only matching names"
        ),
    )
    args = parser.parse_args()

    if args.ui:
        from extract_ui import serve

        serve(host=args.ui_host, port=args.ui_port)
        return 0

    try:
        args.github_host = validate_host(args.github_host, name="--github-host")
        args.gitlab_host = validate_host(args.gitlab_host, name="--gitlab-host", allow_scheme=True)
        az_host_given = args.azure_devops_host is not None
        az_api_given = args.azure_devops_api_version is not None
        args.azure_devops_host = validate_azure_devops_host(
            args.azure_devops_host or os.environ.get("AZURE_DEVOPS_HOST", "") or DEFAULT_AZURE_DEVOPS_HOST
        )
        args.azure_devops_api_version = validate_azure_devops_api_version(
            args.azure_devops_api_version or os.environ.get("AZURE_DEVOPS_API_VERSION", "") or AZURE_DEVOPS_API_VERSION
        )
    except ValueError as exc:
        raise SystemExit(str(exc))

    if args.retry_failed and not args.resume:
        raise SystemExit("--retry-failed requires --resume")
    if args.clone_timeout < 30:
        raise SystemExit("--clone-timeout must be at least 30 seconds")
    if args.clone_retries < 0:
        raise SystemExit("--clone-retries must be >= 0")
    if args.clone_extended_timeout < 0:
        raise SystemExit("--clone-extended-timeout must be >= 0")
    if args.end_retry_passes < 0:
        raise SystemExit("--end-retry-passes must be >= 0")

    resume_dir: Path | None = None
    resumed_targets: list[RepoTarget] | None = None
    if args.resume:
        resume_dir = args.resume.expanduser().resolve()
        if not resume_dir.is_dir():
            raise SystemExit(f"--resume directory not found: {resume_dir}")
        resumed_targets = load_targets_from_repos_json(resume_dir / "repos.json")
        try:
            restore_azure_devops_settings(args, resumed_targets or [], host_given=az_host_given, api_given=az_api_given)
        except ValueError as exc:
            raise SystemExit(f"--resume: {exc}")
        if resumed_targets and all(t.platform == "local" for t in resumed_targets):
            if any(t.vcs == "git" for t in resumed_targets):
                raise SystemExit("--resume: this run analysed local git clones, which is no longer supported")
            args.offline = True
            if all(t.vcs == "hg" for t in resumed_targets):
                args.hg = True
            if all(t.vcs == "p4" for t in resumed_targets):
                args.p4_port = "resume"  # real server is stored per target in repos.json
            if all(t.vcs == "plastic" for t in resumed_targets):
                args.plastic_server = "resume"
            if all(t.vcs == "svn" for t in resumed_targets):
                args.svn_url = ["resume"]
    if args.svn_url:
        args.offline = True
        if args.hg or args.p4_port or args.plastic_server:
            raise SystemExit("--svn-url, --plastic-server, --p4-port and --hg are different version-control systems; pick one")
        if not svn_metrics.svn_available():
            raise SystemExit("--svn-url needs the `svn` command on PATH (brew install subversion, or apt install subversion).")
    if args.plastic_server:
        args.offline = True
        if args.hg or args.p4_port:
            raise SystemExit("--plastic-server, --p4-port and --hg are different version-control systems; pick one")
        if not plastic_metrics.cm_available():
            raise SystemExit(
                "--plastic-server needs the `cm` command on PATH "
                "(https://docs.unity.com/en-us/unity-version-control/uvcs-cli/version-control-cli)."
            )
    if args.p4_port:
        args.offline = True
        if args.hg:
            raise SystemExit("--p4-port and --hg are different version-control systems; pick one")
        if not p4_metrics.p4_available():
            raise SystemExit(
                "--p4-port needs the `p4` command on PATH (https://www.perforce.com/downloads/helix-command-line-client-p4)."
            )
        if not args.p4_user:
            args.p4_user = os.environ.get("P4USER", "")
        if args.p4_port != "resume" and not args.p4_user:
            raise SystemExit("--p4-port needs --p4-user (or P4USER in the environment)")
    if args.hg:
        args.offline = True
        if not hg_metrics.hg_available():
            raise SystemExit(
                "--hg needs the `hg` command on PATH (apt install mercurial, "
                "brew install mercurial, or pip install mercurial)."
            )

    if args.local_repos_dir and not args.hg:
        raise SystemExit(
            "--local-repos-dir is only supported with --hg: analysing local git clones (offline mode) was removed. "
            "Use a GitHub, GitLab, Bitbucket, Azure DevOps or CodeCommit target."
        )
    if args.hg and not args.local_repos_dir and resumed_targets is None:
        raise SystemExit("--hg requires --local-repos-dir")
    if args.offline and (
        args.github_org
        or args.github_repo
        or args.github_accessible
        or args.gitlab_group
        or args.gitlab_repo
        or args.gitlab_accessible
        or args.bitbucket_workspace
        or args.bitbucket_repo
        or args.azure_devops_org
        or args.azure_devops_repo
        or args.codecommit_all
        or args.codecommit_repo
    ):
        raise SystemExit(
            "--offline cannot be combined with GitHub, GitLab, Bitbucket, Azure DevOps or CodeCommit targets"
        )
    if args.llm and not os.environ.get("OPENAI_API_KEY", "").strip():
        raise SystemExit(
            "--llm requires OPENAI_API_KEY in the environment. "
            "Do not pass API keys as command-line arguments."
        )

    tokens: dict[str, str] = {}
    # A token pasted into the local UI arrives through the environment (never on
    # the command line) so it stays out of argv, the logs, and the output zip —
    # the same channel already used for OPENAI_API_KEY.
    ui_github_token = os.environ.get("EXTRACT_GITHUB_TOKEN", "").strip()
    ui_gitlab_token = os.environ.get("EXTRACT_GITLAB_TOKEN", "").strip()
    ui_bitbucket_token = os.environ.get("EXTRACT_BITBUCKET_TOKEN", "").strip()
    ui_bitbucket_email = os.environ.get("EXTRACT_BITBUCKET_EMAIL", "").strip()
    ui_azure_devops_token = os.environ.get("EXTRACT_AZURE_DEVOPS_TOKEN", "").strip()
    # CodeCommit: EXTRACT_AWS_ACCESS_KEY_ID / _SECRET_ACCESS_KEY / _SESSION_TOKEN / _REGION (resolved below).
    codecommit_wanted = bool(args.codecommit_all or args.codecommit_repo) or any(
        t.platform == "codecommit" for t in (resumed_targets or [])
    )
    # Offline mode analyses local clones only and never uses API tokens.
    # Skip loading so a Docker bind-mount directory at the default path
    # (created when the host tokens file was missing) cannot abort the run.
    if not args.offline:
        if args.tokens_file.is_file():
            try:
                tokens = parse_tokens_file(args.tokens_file)
            except ValueError as exc:
                raise SystemExit(str(exc)) from exc
        elif args.tokens_file.is_dir():
            raise SystemExit(
                f"Tokens path is a directory, expected a file: {args.tokens_file}. "
                "If Docker created this after a missing bind mount, remove the "
                "directory on the host and copy tokens.example to tokens."
            )
        elif (
            not args.list_installations
            and not args.github_app
            and not (ui_github_token or ui_gitlab_token or ui_bitbucket_token or ui_azure_devops_token)
            and not codecommit_wanted  # CodeCommit may use the standard AWS credential chain: no tokens file needed
        ):
            raise SystemExit(f"Tokens file not found: {args.tokens_file}")
        # A UI-pasted token overrides / creates the matching key so the rest of
        # the pipeline (resolve_github_token, build_targets, process_repo) works
        # unchanged whether the value came from the file or the UI field.
        if ui_github_token:
            tokens[args.github_token_name] = ui_github_token
        if ui_gitlab_token:
            tokens[args.gitlab_token_name] = ui_gitlab_token
        if ui_bitbucket_token:
            tokens[args.bitbucket_token_name] = ui_bitbucket_token
            # A pasted token carries its own email (blank means Bearer); never
            # pair it with an email left over in the tokens file.
            if args.bitbucket_email_name:
                tokens[args.bitbucket_email_name] = ui_bitbucket_email
        if ui_azure_devops_token:
            tokens[args.azure_devops_token_name] = ui_azure_devops_token
        # By value: a bare PAT or its base64 form has no shape redact_secrets() could recognise.
        register_azure_devops_pat(tokens.get(args.azure_devops_token_name, ""))

    if args.list_installations:
        return cmd_list_installations(args, tokens)

    codecommit_creds: codecommit_api.CodeCommitCreds | None = None
    codecommit_ctx: codecommit_api.CodeCommitContext | None = None
    if codecommit_wanted and not args.offline:
        resumed_region = next(
            (str((t.meta or {}).get("region") or "") for t in (resumed_targets or []) if t.platform == "codecommit"), ""
        )
        try:
            codecommit_creds = codecommit_api.resolve_creds(
                args.codecommit_region or resumed_region,
                tokens,
                os.environ,
                key_id_name=args.aws_access_key_id_name,
                secret_name=args.aws_secret_access_key_name,
                token_name=args.aws_session_token_name,
                region_name=args.aws_region_name,
            )
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        register_secrets(*codecommit_creds.secrets)
        if not shutil.which("git-remote-codecommit"):
            raise SystemExit(
                "CodeCommit clones need the `git-remote-codecommit` helper on PATH (pip install git-remote-codecommit)."
            )
        # ONE client and ONE sts call for the whole run (listing, every worker, every retry pass).
        try:
            codecommit_ctx = build_codecommit_context(codecommit_creds)
        except codecommit_api.CodeCommitError as exc:
            raise SystemExit(str(exc)) from exc

    if not shutil.which("scc"):
        raise SystemExit("scc not found on PATH — install with: brew install scc")
    if not shutil.which("git"):
        raise SystemExit("git not found on PATH")

    github_token_fn: Callable[[], str] | None = None
    installation_id: int | None = None
    app_account = ""
    llm_config = (
        LLMConfig(
            api_key=os.environ["OPENAI_API_KEY"].strip(),
            model=args.llm_model,
        )
        if args.llm
        else None
    )
    if args.github_app or args.installation_id is not None:
        args.github_app = True
        github_token_fn, installation_id, app_account = build_github_app_token_fn(
            args, tokens
        )
        # Seed token for any code paths that still read the tokens map.
        tokens[GITHUB_APP_TOKEN_KEY] = github_token_fn()
        github_token_name = GITHUB_APP_TOKEN_KEY
    else:
        github_token_name = args.github_token_name

    all_targets: list[RepoTarget] | None = resumed_targets

    if all_targets is None:
        if args.svn_url:
            all_targets = build_svn_targets(args.svn_url, args.svn_user, args.svn_local_root, args.svn_local_dir)
        elif args.plastic_server:
            all_targets = build_plastic_targets(
                args.plastic_server, args.plastic_user, args.plastic_repo, args.plastic_local_root, args.plastic_local_dir
            )
        elif args.p4_port:
            all_targets = build_p4_targets(
                args.p4_port, args.p4_user, args.p4_path, args.p4_local_root, args.p4_local_dir
            )
        elif args.offline:
            all_targets = find_local_repositories(
                args.local_repos_dir.resolve(), "hg" if args.hg else "git"
            )
            if args.local_repo:
                all_targets = filter_local_targets(all_targets, args.local_repo)
        else:
            all_targets = build_targets(
                args,
                tokens,
                github_token_name,
                args.gitlab_token_name,
                github_token_fn=github_token_fn,
                codecommit_ctx=codecommit_ctx,
            )

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if resume_dir is not None:
        run_dir = resume_dir
        # Prefer the original stamp from the folder name when present.
        stamp = run_dir.name.rsplit("-", 1)[-1] if "-" in run_dir.name else stamp
    else:
        if args.svn_url:
            label = re.sub(r"[^A-Za-z0-9._-]+", "-", svn_metrics.host_of(args.svn_url[0])) or "svn"
        elif args.plastic_server:
            label = re.sub(r"[^A-Za-z0-9._-]+", "-", args.plastic_server.split("@")[-1].split(":")[0]) or "plastic"
        elif args.p4_port:
            label = re.sub(r"[^A-Za-z0-9._-]+", "-", args.p4_port.split(":")[-2] if args.p4_port.count(":") >= 1 else args.p4_port) or "perforce"
        elif args.offline:
            label = args.local_repos_dir.name
        elif args.github_org:
            label = args.github_org[0]
        elif args.gitlab_group:
            label = args.gitlab_group[0]
        elif args.bitbucket_workspace:
            label = args.bitbucket_workspace[0]
        elif args.azure_devops_org:
            label = args.azure_devops_org[0]
        elif args.codecommit_all:
            label = f"codecommit-{args.codecommit_region or 'all'}"
        elif args.github_accessible:
            label = "github-accessible"
        elif args.gitlab_accessible:
            label = "gitlab-accessible"
        elif args.github_repo:
            label = args.github_repo[0].replace("/", "_")
        elif args.gitlab_repo:
            label = args.gitlab_repo[0].replace("/", "_")
        elif args.bitbucket_repo:
            label = args.bitbucket_repo[0].replace("/", "_")
        elif args.azure_devops_repo:
            label = args.azure_devops_repo[0].replace("/", "_")
        elif args.codecommit_repo:
            label = args.codecommit_repo[0].replace("/", "_")
        else:
            label = "repos"
        run_dir = args.output_dir / f"raw-extract-{safe_name(label)}-{stamp}"

    clones_dir = run_dir / "clones"
    logs_dir = run_dir / "logs"
    run_dir.mkdir(parents=True, exist_ok=True)
    clones_dir.mkdir(parents=True, exist_ok=True)

    log = setup_logger(logs_dir / "extract.log")
    # Emit early so the UI can offer partial downloads while the run is active.
    print(f"JOB_DIR={run_dir}", flush=True)
    log.info("JOB_DIR=%s", run_dir)

    checkpoint = JobCheckpoint.load_or_create(run_dir, total=len(all_targets))
    targets, skipped_ok, skipped_failed = filter_targets_for_resume(
        all_targets,
        checkpoint,
        retry_failed=bool(args.retry_failed),
        retry_all_failed=bool(args.retry_all_failed),
    )
    if resume_dir is not None:
        log.info(
            "Resume mode: %s pending, skipped_ok=%s skipped_failed=%s retry_failed=%s",
            len(targets),
            skipped_ok,
            skipped_failed,
            bool(args.retry_failed),
        )

    # One repo has nothing to be compared with, so no hash files are written for it either.
    dedup_enabled = not args.no_dedup and len(all_targets) >= 2

    log.info("Extracting %s repos → %s", len(all_targets), run_dir)
    log.info(
        "This pass will process %s repos (clone_timeout=%ss clone_retries=%s extended=%ss workers=%s)",
        len(targets),
        args.clone_timeout,
        args.clone_retries,
        args.clone_extended_timeout,
        args.workers,
    )
    log_runtime_diagnostics(log, args)
    if args.offline:
        if getattr(args, "svn_url", None):
            log.info("Mode: Subversion (reads revision history from the repository; file contents are measured locally)")
        elif getattr(args, "plastic_server", ""):
            log.info("Mode: Plastic SCM server (reads changeset history from the server; file contents are measured locally)")
        elif getattr(args, "p4_port", ""):
            log.info("Mode: Perforce server (reads changelist history from the server; file contents are measured locally)")
        else:
            log.info("Mode: offline local-clone analysis; no network requests will be made")
    elif args.github_app:
        log.info(
            "GitHub auth: app installation_id=%s account=%s",
            installation_id,
            app_account or "(unknown)",
        )
    else:
        log.info(
            "GitHub auth: PAT key=%s",
            args.github_token_name,
        )
    if not args.offline:
        log.info("GitLab token key=%s workers=%s", args.gitlab_token_name, args.workers)
    else:
        log.info("Workers=%s", args.workers)
    log.info(
        "Support: if this run fails, send %s and %s",
        logs_dir / "extract.log",
        logs_dir / "failures.json",
    )

    write_json(run_dir / "repos.json", serialize_targets(all_targets))
    checkpoint.total = len(all_targets)
    checkpoint.persist()
    checkpoint.write_summary()

    if not targets:
        log.info("Nothing left to process; refreshing final artifacts from checkpoint")
    run_passes(
        targets,
        checkpoint,
        workers=args.workers,
        retry_passes=args.end_retry_passes,
        log=log,
        retry_pool=all_targets,
        process_kwargs=dict(
            tokens=tokens,
            github_token_name=github_token_name,
            gitlab_token_name=args.gitlab_token_name,
            bitbucket_token_name=args.bitbucket_token_name,
            bitbucket_email_name=args.bitbucket_email_name,
            azure_devops_token_name=args.azure_devops_token_name,
            azure_devops_host=args.azure_devops_host,
            azure_devops_api_version=args.azure_devops_api_version,
            codecommit_ctx=codecommit_ctx,
            github_token_fn=github_token_fn,
            llm_config=llm_config,
            run_dir=run_dir,
            clones_dir=clones_dir,
            github_host=args.github_host,
            gitlab_host=args.gitlab_host,
            log=log,
            clone_timeout=args.clone_timeout,
            clone_retries=args.clone_retries,
            clone_extended_timeout=args.clone_extended_timeout,
            commit_hashes_enabled=dedup_enabled,
        ),
    )

    rows = checkpoint.rows()
    apply_company_periods(rows)
    if dedup_enabled:
        dedup_manifest = run_commit_dedup(run_dir, rows, all_targets, log)
    else:
        # Values or a duplicates.csv left by an earlier run of this folder would describe a comparison that no longer applies.
        commit_dedup.blank_rows(rows)
        (run_dir / commit_dedup.DUPLICATES_FILE_NAME).unlink(missing_ok=True)
        dedup_manifest = {"enabled": False}
    checkpoint.replace_rows(rows)

    summary_path = checkpoint.summary_path
    if any(t.vcs in ("hg", "p4", "plastic", "svn") for t in all_targets):
        vcs_extra.write_run_csv(run_dir, vcs_extra.load_run_records(run_dir))
    try:
        summary_xlsx.write_workbook(summary_path)
        highlight.write_project_compiled(summary_path)
    except Exception:
        # The workbook is a convenience copy of summary.csv; it must not stop failures.json and the zip.
        log.exception("summary.xlsx could not be written; summary.csv is unaffected")
    failures = [
        {
            "org": row.get("org"),
            "subgroup": row.get("subgroup"),
            "repo": row.get("repo"),
            "error": row.get("error"),
            "error_class": row.get("error_class"),
        }
        for row in rows
        if row.get("error")
    ]
    write_json(logs_dir / "failures.json", failures)
    if failures:
        log.error("Repository failures: %s of %s", len(failures), len(rows))
        by_class: dict[str, int] = {}
        for failure in failures:
            error_class = str(failure.get("error_class") or "unknown")
            by_class[error_class] = by_class.get(error_class, 0) + 1
        log.error("Failure classes: %s", by_class)
        for failure in failures[:50]:
            log.error(
                "Failed repo %s [%s]: %s",
                row_key(failure),
                failure.get("error_class") or "unknown",
                failure.get("error"),
            )
        if len(failures) > 50:
            log.error("…and %s more failures (see failures.json)", len(failures) - 50)

    support_note = (
        "If you need help debugging this run, send these files to support:\n"
        f"- {logs_dir / 'extract.log'}\n"
        f"- {logs_dir / 'failures.json'}\n"
        f"- {run_dir / 'job.json'}\n"
        f"- {run_dir / 'manifest.json'}\n"
        "Do not send your tokens file or API keys.\n"
        "\n"
        "To continue an interrupted or partial run:\n"
        f"  python extract_org_raw_data.py --resume {run_dir}\n"
        "Timeout/network/rate-limit failures were already retried at the end of this run; "
        "a resume retries any that are still failed.\n"
    )
    (logs_dir / "SUPPORT.txt").write_text(support_note, encoding="utf-8")
    log.info("Wrote support note: %s", logs_dir / "SUPPORT.txt")

    shutil.rmtree(clones_dir, ignore_errors=True)

    progress = checkpoint.progress_snapshot()
    manifest = {
        "created_at": stamp,
        "repos": len(all_targets),
        "ok": progress["ok"],
        "failed": progress["failed"],
        "error_classes": progress.get("error_classes") or {},
        "summary_csv": str(summary_path),
        "job_json": str(checkpoint.job_path),
        "commit_dedup": dedup_manifest,
        "resumable": True,
        "clone_timeout_seconds": args.clone_timeout,
        "clone_retries": args.clone_retries,
        "clone_extended_timeout_seconds": args.clone_extended_timeout,
        "end_retry_passes": args.end_retry_passes,
        "support_logs": {
            "extract_log": str(logs_dir / "extract.log"),
            "failures_json": str(logs_dir / "failures.json"),
            "support_txt": str(logs_dir / "SUPPORT.txt"),
        },
        "github_auth": (
            {
                "mode": "github_app",
                "installation_id": installation_id,
                "account": app_account,
            }
            if args.github_app
            else (
                {"mode": "offline"}
                if args.offline
                else {"mode": "pat", "token_name": args.github_token_name}
            )
        ),
        "llm": (
            {
                "enabled": True,
                "model": args.llm_model,
                "evidence_policy": (
                    "Temporary bounded README/file-path/source excerpts sent to OpenAI; "
                    "excerpts and API key are not stored in this archive."
                ),
            }
            if args.llm
            else {"enabled": False}
        ),
    }
    if (run_dir / "vcs_extra_metrics.csv").is_file():
        manifest["vcs_extra_metrics_csv"] = str(run_dir / "vcs_extra_metrics.csv")
    if (run_dir / commit_dedup.DUPLICATES_FILE_NAME).is_file():
        manifest["duplicates_csv"] = str(run_dir / commit_dedup.DUPLICATES_FILE_NAME)
    if args.svn_url:
        manifest["vcs"] = "subversion"
        manifest["svn_notes"] = (
            "Read with the svn CLI; the password is given to svn on stdin and never stored. Each target is one "
            "repository URL: commits are the revisions touching it (paths outside it are ignored), local_merges counts "
            "revisions that copy a directory (branch/tag creation) or change svn:mergeinfo, which carry no file list "
            "like a Git merge. Line counts come from `svn diff -c N`. LOC/files/tests are measured on an export of the "
            "head revision, or on a local working copy when one was given (checked against the URL's revision). "
            "Revision numbers are repository-local, so duplicate_pct is blank. Authors are svn user names with no "
            "email. Details in git/<repo>/svn_stats.json."
        )
    elif args.plastic_server:
        manifest["vcs"] = "plastic"
        manifest["plastic_notes"] = (
            "Read from a Plastic SCM / Unity Version Control server with the cm CLI; the password is never "
            "stored. Each target is one repository: commits are all changesets on every branch, local_merges counts "
            "changesets that are the destination of a merge link (no file list, like a Git merge). Line counts come "
            "from `cm diffmetrics` (changed files) and `cm cat` (added/removed text files), bounded by "
            "PLASTIC_LINES_LIMIT; see commits_detail_meta.json. LOC/files/tests are measured on a scratch download of "
            "the main branch head, or on a local workspace when one was given. Changeset ids are repository-local, so "
            "duplicate_pct is blank. Dates are read as UTC. Not yet verified against a live server. Details in "
            "git/<repo>/plastic_stats.json."
        )
    elif args.p4_port:
        manifest["vcs"] = "perforce"
        manifest["p4_notes"] = (
            "Read from a Perforce server with the p4 CLI; the password/ticket is never stored. Each "
            "target is one depot path: commits are the submitted changelists touching it (files outside "
            "the path are ignored), merged_prs counts integration changelists (action integrate/branch), "
            "which carry no file list like a Git merge. Added/deleted file line counts come from `p4 print` "
            "for text files (describe has no counts for them), bounded by P4_PRINT_LIMIT; see "
            "commits_detail_meta.json. LOC/files/tests are measured on a scratch sync of the head revision. "
            "Changelist numbers are server-local, so duplicate_pct is blank for Perforce. Details in "
            "git/<repo>/p4_stats.json."
        )
    elif args.hg:
        manifest["vcs"] = "mercurial"
        manifest["hg_notes"] = (
            "History totals (commits, authors, dates, merged PRs) cover every visible "
            "changeset on all named branches; Git runs cover the checked-out branch only. "
            "LOC/files/tests are measured on the checked-out working tree, or on an "
            "archive of the newest open head when the repo has no working tree. "
            "Per-changeset churn is parsed from `hg log --git -p`; merge changesets "
            "carry no file list, as with `git log --numstat`. Subrepos (.hgsub) are not "
            "followed. Branch/head/tag counts are in git/<repo>/hg_stats.json."
        )
    if args.offline:
        manifest["offline_field_sources"] = {
            "merged_prs": "Blank: an offline run cannot ask the hosting platform for its pull requests.",
            "local_merges": (
                "Merge and squash commits detected from markers in Git commit messages (not pull requests: a local "
                "`git merge` counts too). Rebase merges and rewritten messages cannot be recovered."
            ),
            "contributor_count": "Unique Git author identities, including detected bots.",
            "repo_created_at": (
                "Timestamp of the root commit; not hosting-platform creation time."
            ),
            "primary_language": "Largest SCC language by code LOC.",
            "languages_breakdown": "SCC code LOC percentage by language.",
            "size_kb": (
                "Checked-out working-tree size excluding .git and common "
                "build/dependency directories."
            ),
            "project_name": "Same as org/group name.",
            "total_files": (
                "File count excluding .git and common dependency/build directories."
            ),
            "has_ci_cd": "Presence of common CI/CD config files or workflow directories.",
            "has_test_runner": (
                "Presence of test-runner config files or test SDK references."
            ),
            "test_source_loc_pct": (
                "Test files' share of code LOC (scc code lines, same as loc), 0-100; "
                "test LOC = loc x pct / 100. Static, not executed coverage."
            ),
            "has_library_code": (
                "Library folders or publishable package/class-library manifests."
            ),
            "open_source_loc_pct": (
                "Share of code LOC with strong OSS evidence: lockfile-backed "
                "dependency trees, recognized OSS LICENSE/COPYING text, or "
                "SPDX-License-Identifier with a known OSS license. After the first comma: "
                "PRs touching such code, then ',>50%:N' when N PRs have more than half of their changed LOC in it."
            ),
            "library_modules_loc_pct": (
                "Share of code LOC under library/framework/module path segments "
                "(node_modules, lib, modules, frameworks, …)."
            ),
            "function_count": "Named functions/methods found by tree-sitter in production source files.",
            "class_count": "Classes, interfaces, structs, enums and traits found by tree-sitter in production source files.",
            "docstring_coverage_pct": "Share of functions with a docstring (Python) or an adjacent doc comment (other languages).",
            "comment_docstring_ratio": "SCC comment lines / (comment + code lines) over production source files only (same file set as function_count); SCC counts docstrings as comments.",
            "untested_files": "Production source files not imported by any test (import resolution for Python, JS/TS, Java/Kotlin/Scala) and without a same-named test in a mirrored directory (static heuristic, not coverage).",
            "untested_files_pct": "untested_files as a share of production source files.",
            "structure_parse_gaps": "Languages whose tree-sitter grammar failed to load (language:files). Counts are blanked when 5% or more of parseable files were skipped.",
            "company_period": (
                "Earliest first_commit year through latest last_commit year "
                "across all repos in the same org/group."
            ),
        }
    write_json(run_dir / "manifest.json", manifest)

    try:
        integrity.write_run_integrity(run_dir, challenge=args.integrity_challenge, log=log)
    except Exception:  # noqa: BLE001 - tamper evidence must not stop the zip
        log.exception("INTEGRITY.json could not be written")

    zip_path = zip_run_dir(run_dir)
    log.info("Done. summary=%s", summary_path)
    log.info("Zip=%s", zip_path)
    if failures:
        log.info(
            "Completed with errors (timeout/network failures were already retried). Resume with: "
            "python extract_org_raw_data.py --resume %s",
            run_dir,
        )
    print(
        json.dumps(
            {"run_dir": str(run_dir), "zip": str(zip_path), **manifest},
            indent=2,
        )
    )
    return 0 if manifest["failed"] == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
