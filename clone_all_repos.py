#!/usr/bin/env python3
"""Clone all GitHub/GitLab/Bitbucket/Azure DevOps/CodeCommit repos locally, then offline analysis can run without API calls."""

from __future__ import annotations

import argparse
import codecommit_api
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from count_merged_prs import validate_azure_devops_host
from extract_org_raw_data import (
    AZURE_DEVOPS_API_VERSION,
    DEFAULT_AZURE_DEVOPS_HOST,
    DEFAULT_AZURE_DEVOPS_TOKEN_NAME,
    azure_devops_clone_url,
    azure_devops_remote_url,
    list_azure_devops_repo_objects,
    DEFAULT_BITBUCKET_EMAIL_NAME,
    DEFAULT_BITBUCKET_TOKEN_NAME,
    bitbucket_clone_url,
    clone_repo,
    github_clone_url,
    gitlab_clone_url,
    list_bitbucket_repo_objects,
    list_codecommit_repo_objects,
    list_github_orgs_for_token,
    list_github_repo_objects,
    list_gitlab_groups_for_token,
    list_gitlab_project_objects,
    parse_tokens_file,
    redact_secrets,
    register_azure_devops_pat,
    register_secrets,
    safe_name,
    validate_azure_devops_api_version,
)

CODING = Path(__file__).resolve().parent
DEFAULT_REPOS_ROOT = CODING / "repos"


def log(msg: str) -> None:
    print(redact_secrets(msg), flush=True)


def ensure_inside(dest: Path, root: Path) -> Path:
    """``dest`` resolved must sit strictly inside ``root``: clone_repo deletes ``dest`` before it clones."""
    resolved, base = dest.resolve(), root.resolve()
    if resolved == base or base not in resolved.parents:
        raise ValueError(f"refusing clone destination outside {base}: {dest}")
    return resolved


def is_cloned(dest: Path) -> bool:
    return (dest / ".git").is_dir()


def list_repos_with_retry(fn, *args, retries: int = 6, **kwargs):
    delay = 30
    for attempt in range(1, retries + 1):
        try:
            return fn(*args, **kwargs)
        except RuntimeError as exc:
            if "RATE_LIMIT" not in str(exc).upper() and "rate limit" not in str(exc).lower():
                raise
            if attempt == retries:
                raise
            log(f"  rate limited; retry {attempt}/{retries - 1} in {delay}s")
            time.sleep(delay)
            delay = min(delay * 2, 900)


def clone_github_org(
    token: str,
    org: str,
    dest_root: Path,
    *,
    host: str = "github.com",
    skip_existing: bool = True,
) -> dict[str, int]:
    org_dir = dest_root / "github" / safe_name(org)
    org_dir.mkdir(parents=True, exist_ok=True)
    stats = {"listed": 0, "cloned": 0, "skipped": 0, "failed": 0}

    try:
        repos = list_repos_with_retry(list_github_repo_objects, token, org, host)
    except RuntimeError as exc:
        if "No GitHub repos found" in str(exc):
            log(f"[github] {org}: 0 repos (skipping)")
            return stats
        raise
    stats["listed"] = len(repos)
    log(f"[github] {org}: {len(repos)} repos")

    for meta in repos:
        full_name = str(meta["full_name"])
        repo_name = full_name.split("/", 1)[-1]
        dest = org_dir / safe_name(repo_name)
        if skip_existing and is_cloned(dest):
            stats["skipped"] += 1
            continue
        url = github_clone_url(full_name, token, host)
        try:
            log(f"  cloning {full_name}")
            clone_repo(url, dest)
            stats["cloned"] += 1
        except Exception as exc:
            stats["failed"] += 1
            log(f"  FAIL {full_name}: {exc}")
        time.sleep(2)
    return stats


def clone_gitlab_group(
    token: str,
    group: str,
    dest_root: Path,
    *,
    host: str = "gitlab.com",
    skip_existing: bool = True,
) -> dict[str, int]:
    group_dir = dest_root / "gitlab" / safe_name(group.replace("/", "__"))
    group_dir.mkdir(parents=True, exist_ok=True)
    stats = {"listed": 0, "cloned": 0, "skipped": 0, "failed": 0}

    try:
        projects = list_repos_with_retry(list_gitlab_project_objects, token, group, host)
    except RuntimeError as exc:
        if "No GitLab projects found" in str(exc):
            log(f"[gitlab] {group}: 0 projects (skipping)")
            return stats
        raise
    stats["listed"] = len(projects)
    log(f"[gitlab] {group}: {len(projects)} projects")

    for meta in projects:
        full_name = str(meta["path_with_namespace"])
        relative = full_name
        if full_name.startswith(group + "/"):
            relative = full_name[len(group) + 1 :]
        elif full_name == group:
            relative = str(meta.get("path") or full_name.split("/")[-1])
        dest = group_dir / Path(relative)
        if skip_existing and is_cloned(dest):
            stats["skipped"] += 1
            continue
        url = gitlab_clone_url(full_name, token, host)
        try:
            log(f"  cloning {full_name}")
            clone_repo(url, dest)
            stats["cloned"] += 1
        except Exception as exc:
            stats["failed"] += 1
            log(f"  FAIL {full_name}: {exc}")
        time.sleep(2)
    return stats


def clone_bitbucket_workspace(
    token: str,
    workspace: str,
    dest_root: Path,
    *,
    email: str = "",
    skip_existing: bool = True,
) -> dict[str, int]:
    ws_dir = dest_root / "bitbucket" / safe_name(workspace)
    ws_dir.mkdir(parents=True, exist_ok=True)
    stats = {"listed": 0, "cloned": 0, "skipped": 0, "failed": 0}

    try:
        repos = list_repos_with_retry(list_bitbucket_repo_objects, token, workspace, email)
    except RuntimeError as exc:
        if "No Bitbucket repositories found" in str(exc):
            log(f"[bitbucket] {workspace}: 0 repos (skipping)")
            return stats
        raise
    stats["listed"] = len(repos)
    log(f"[bitbucket] {workspace}: {len(repos)} repos")

    for meta in repos:
        full_name = str(meta["full_name"])
        dest = ws_dir / safe_name(full_name.split("/", 1)[-1])
        if skip_existing and is_cloned(dest):
            stats["skipped"] += 1
            continue
        try:
            log(f"  cloning {full_name}")
            clone_repo(bitbucket_clone_url(full_name, token), dest)
            # Keep the token out of .git/config of the retained clone.
            subprocess.run(
                [
                    "git", "-C", str(dest), "remote", "set-url", "origin",
                    f"https://bitbucket.org/{full_name}.git",
                ],
                capture_output=True,
                check=False,
            )
            stats["cloned"] += 1
        except Exception as exc:
            stats["failed"] += 1
            log(f"  FAIL {full_name}: {exc}")
        time.sleep(2)
    return stats


def clone_azure_devops_org(
    token: str,
    org: str,
    dest_root: Path,
    *,
    host: str = DEFAULT_AZURE_DEVOPS_HOST,
    skip_existing: bool = True,
    api_version: str = AZURE_DEVOPS_API_VERSION,
) -> dict[str, int]:
    host = validate_azure_devops_host(host)
    register_azure_devops_pat(token)
    org_dir = dest_root / "azure-devops" / safe_name(org)
    org_dir.mkdir(parents=True, exist_ok=True)
    stats = {"listed": 0, "cloned": 0, "skipped": 0, "failed": 0}

    try:
        repos = list_repos_with_retry(list_azure_devops_repo_objects, token, org, host, api_version=api_version)
    except RuntimeError as exc:
        if "No Azure DevOps repositories found" in str(exc):
            log(f"[azure-devops] {org}: 0 repos (skipping)")
            return stats
        raise
    stats["listed"] = len(repos)
    log(f"[azure-devops] {org}: {len(repos)} repos")

    for meta in repos:
        full_name = str(meta["full_name"])
        dest = org_dir / safe_name(full_name.split("/", 1)[-1].replace("/", "__"))
        try:
            ensure_inside(dest, org_dir)
            if skip_existing and is_cloned(dest):
                stats["skipped"] += 1
                continue
            log(f"  cloning {full_name}")
            clone_repo(azure_devops_clone_url(full_name, token, host), dest)
            # Keep the PAT out of .git/config of the retained clone; a clone that still holds it is deleted.
            scrub = subprocess.run(
                [
                    "git", "-C", str(dest), "remote", "set-url", "origin",
                    azure_devops_remote_url(full_name, host),
                ],
                capture_output=True,
                check=False,
            )
            if scrub.returncode != 0:
                log(f"  WARNING {full_name}: could not remove the PAT from .git/config; deleting the clone")
                shutil.rmtree(dest, ignore_errors=True)
                raise RuntimeError("could not scrub the PAT from the clone's remote URL")
            stats["cloned"] += 1
        except Exception as exc:
            stats["failed"] += 1
            log(f"  FAIL {full_name}: {exc}")
        time.sleep(2)
    return stats


def clone_codecommit_region(
    creds: "codecommit_api.CodeCommitCreds",
    dest_root: Path,
    *,
    skip_existing: bool = True,
) -> dict[str, int]:
    """Every repository of the credentials' account in one region. The clone URL carries no secret (the
    git-remote-codecommit helper signs it from AWS_* in the clone subprocess env), so .git/config stays clean.
    (While a clone runs, the helper's own ``git remote-http`` child has the access key id, session token and a
    time-limited signature in its argv; the secret key is never there.)"""
    region_dir = dest_root / "codecommit" / safe_name(creds.region)
    region_dir.mkdir(parents=True, exist_ok=True)
    stats = {"listed": 0, "cloned": 0, "skipped": 0, "failed": 0}
    try:
        repos = list_repos_with_retry(list_codecommit_repo_objects, creds)
    except RuntimeError as exc:
        if "No CodeCommit repositories found" in str(exc):
            log(f"[codecommit] {creds.region}: 0 repos (skipping)")
            return stats
        raise
    stats["listed"] = len(repos)
    log(f"[codecommit] {creds.region}: {len(repos)} repos")
    for meta in repos:
        name = str(meta["name"])
        dest = region_dir / safe_name(name)
        try:
            # A name of only dots resolves to region_dir or its parent, and clone_repo deletes dest first.
            codecommit_api.validate_repo_name(name)
            ensure_inside(dest, region_dir)
            if skip_existing and is_cloned(dest):
                stats["skipped"] += 1
                continue
            log(f"  cloning {name}")
            clone_repo(
                codecommit_api.clone_url(creds.region, name),
                dest,
                extra_env=codecommit_api.clone_env(creds),
                drop_env=codecommit_api.CLONE_ENV_DROP if creds.explicit else (),
                allow_protocol="codecommit",
            )
            stats["cloned"] += 1
        except Exception as exc:
            stats["failed"] += 1
            log(f"  FAIL {name}: {exc}")
        time.sleep(2)
    return stats


def top_level_gitlab_groups(groups: list[dict[str, str]]) -> list[str]:
    ids = [g["id"] for g in groups]
    top = []
    for group_id in ids:
        if any(
            other != group_id and group_id.startswith(other + "/") for other in ids
        ):
            continue
        top.append(group_id)
    return sorted(top)


def main() -> int:
    parser = argparse.ArgumentParser(description="Clone all org/group repos locally")
    parser.add_argument("--tokens-file", type=Path, default=CODING / "tokens")
    parser.add_argument("--repos-root", type=Path, default=DEFAULT_REPOS_ROOT)
    parser.add_argument("--github-token-name", default="data-lh2-token-github")
    parser.add_argument("--gitlab-token-name", default="data-lh2-token-gitlab")
    parser.add_argument("--bitbucket-token-name", default=DEFAULT_BITBUCKET_TOKEN_NAME)
    parser.add_argument("--bitbucket-email-name", default=DEFAULT_BITBUCKET_EMAIL_NAME)
    parser.add_argument(
        "--bitbucket-workspace",
        action="append",
        default=[],
        help="Bitbucket Cloud workspace slug (repeatable; also read from targets file)",
    )
    parser.add_argument("--azure-devops-token-name", default=DEFAULT_AZURE_DEVOPS_TOKEN_NAME)
    parser.add_argument(
        "--azure-devops-host",
        default=DEFAULT_AZURE_DEVOPS_HOST,
        help="host[:port][/collection]; same rules as extract_org_raw_data.py --azure-devops-host",
    )
    parser.add_argument(
        "--azure-devops-api-version",
        default=AZURE_DEVOPS_API_VERSION,
        help="REST api-version (7.1 needs Azure DevOps Services or Server 2022.1+; older servers e.g. 6.0)",
    )
    parser.add_argument(
        "--azure-devops-org",
        action="append",
        default=[],
        help="Azure DevOps organisation (repeatable; also read from targets file)",
    )
    parser.add_argument(
        "--codecommit-region",
        action="append",
        default=[],
        help="AWS region to clone every CodeCommit repository from (repeatable; also read from targets file). "
        "Credentials: EXTRACT_AWS_* env, the tokens file (aws_access_key_id, ...) or the standard AWS chain",
    )
    parser.add_argument("--github-host", default="github.com")
    parser.add_argument("--gitlab-host", default="gitlab.com")
    parser.add_argument("--targets-file", type=Path, default=CODING / "discovered_targets.json")
    parser.add_argument("--no-skip-existing", action="store_true")
    args = parser.parse_args()
    try:
        args.azure_devops_host = validate_azure_devops_host(args.azure_devops_host)
        args.azure_devops_api_version = validate_azure_devops_api_version(args.azure_devops_api_version)
    except ValueError as exc:
        raise SystemExit(str(exc))

    tokens = parse_tokens_file(args.tokens_file)
    gh_token = tokens.get(args.github_token_name)
    gl_token = tokens.get(args.gitlab_token_name)
    if not gh_token:
        raise SystemExit(f"Missing {args.github_token_name!r} in tokens file")
    if not gl_token:
        raise SystemExit(f"Missing {args.gitlab_token_name!r} in tokens file")

    args.repos_root.mkdir(parents=True, exist_ok=True)
    skip_existing = not args.no_skip_existing
    summary: dict[str, dict[str, int]] = {}

    if args.targets_file.exists():
        targets = json.loads(args.targets_file.read_text(encoding="utf-8"))
        github_orgs = list(targets.get("github_orgs") or [])
        gitlab_groups = list(targets.get("gitlab_groups") or [])
        log(f"Loaded targets file: {len(github_orgs)} GitHub, {len(gitlab_groups)} GitLab")
    else:
        github_orgs = [o["id"] for o in list_github_orgs_for_token(gh_token, args.github_host)]
        gitlab_groups = top_level_gitlab_groups(
            list_gitlab_groups_for_token(gl_token, args.gitlab_host)
        )

    log(f"GitHub orgs/users: {len(github_orgs)}")
    for org in github_orgs:
        summary[f"github:{org}"] = clone_github_org(
            gh_token,
            org,
            args.repos_root,
            host=args.github_host,
            skip_existing=skip_existing,
        )

    log(f"GitLab top-level groups: {len(gitlab_groups)}")
    for group in gitlab_groups:
        summary[f"gitlab:{group}"] = clone_gitlab_group(
            gl_token,
            group,
            args.repos_root,
            host=args.gitlab_host,
            skip_existing=skip_existing,
        )

    bitbucket_workspaces = list(args.bitbucket_workspace)
    if args.targets_file.exists():
        bitbucket_workspaces += [
            w
            for w in (targets.get("bitbucket_workspaces") or [])
            if w not in bitbucket_workspaces
        ]
    if bitbucket_workspaces:
        bb_token = tokens.get(args.bitbucket_token_name)
        if not bb_token:
            raise SystemExit(f"Missing {args.bitbucket_token_name!r} in tokens file")
        bb_email = tokens.get(args.bitbucket_email_name, "")
        log(f"Bitbucket workspaces: {len(bitbucket_workspaces)}")
        for workspace in bitbucket_workspaces:
            summary[f"bitbucket:{workspace}"] = clone_bitbucket_workspace(
                bb_token,
                workspace,
                args.repos_root,
                email=bb_email,
                skip_existing=skip_existing,
            )

    azure_orgs = list(args.azure_devops_org)
    if args.targets_file.exists():
        azure_orgs += [
            o for o in (targets.get("azure_devops_orgs") or []) if o not in azure_orgs
        ]
    if azure_orgs:
        az_token = tokens.get(args.azure_devops_token_name)
        if not az_token:
            raise SystemExit(f"Missing {args.azure_devops_token_name!r} in tokens file")
        register_azure_devops_pat(az_token)
        log(f"Azure DevOps organisations: {len(azure_orgs)}")
        for org in azure_orgs:
            summary[f"azure-devops:{org}"] = clone_azure_devops_org(
                az_token,
                org,
                args.repos_root,
                host=args.azure_devops_host,
                skip_existing=skip_existing,
                api_version=args.azure_devops_api_version,
            )
    codecommit_regions = list(args.codecommit_region)
    if args.targets_file.exists():
        codecommit_regions += [
            r for r in (targets.get("codecommit_regions") or []) if r not in codecommit_regions
        ]
    for region in codecommit_regions:
        try:
            creds = codecommit_api.resolve_creds(region, tokens, os.environ)
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        register_secrets(*creds.secrets)  # masked by value in any log line
        summary[f"codecommit:{creds.region}"] = clone_codecommit_region(
            creds, args.repos_root, skip_existing=skip_existing
        )

    log(json.dumps({"summary": summary}, indent=2))
    failed = sum(v["failed"] for v in summary.values())
    return 0 if failed == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
