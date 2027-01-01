#!/usr/bin/env python3
"""
Count merged pull/merge requests across GitHub and GitLab.

Examples:
  export GITHUB_TOKEN=ghp_...
  export GITLAB_TOKEN=glpat-...

  python count_merged_prs.py --github-org my-org --gitlab-group my-group
  python count_merged_prs.py --github-repo owner/repo --gitlab-project group/project
  python count_merged_prs.py --github-org my-org --since 2025-01-01 --json
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any

log = logging.getLogger(__name__)

# Transient API failures worth retrying (rate limits + gateway blips).
_RETRYABLE_HTTP = frozenset({429, 502, 503, 504})
_DEFAULT_HTTP_RETRIES = 6
GITHUB_RATE_LIMIT_WAIT_SECONDS = 30 * 60
# Fallback wait for a 429 that carries no Retry-After/RateLimit-Reset header: GitLab's per-minute window
# resets within a minute, so a short wait is enough. The long wait is kept for repeated hits and for other hosts.
_SHORT_RATE_LIMIT_WAIT_SECONDS = 60
_SHORT_WAIT_ATTEMPTS = 3

_GITHUB_RATE_LIMIT_LOCK = threading.Lock()
_GITHUB_RATE_LIMIT_RESUME_AT = 0.0

# Shared, cross-thread request spacing per host. gitlab.com free tier allows 100 requests/minute and
# 5,000/hour (~83/min sustained); 0.75 s between requests (~80/min) stays under both however many workers run.
# Override with GITLAB_MIN_REQUEST_INTERVAL_SECONDS (0 disables); self-hosted GitLab is not throttled by default.
_GITLAB_COM_MIN_INTERVAL_SECONDS = 0.75
_THROTTLE_LOCK = threading.Lock()
_THROTTLE_NEXT_SLOT: dict[str, float] = {}


_AUTH_HEADERS = ("authorization", "private-token")


class _DropAuthOnCrossHostRedirect(urllib.request.HTTPRedirectHandler):
    """urllib re-sends every header to the redirect target; a token must not follow a redirect to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.parse.urlsplit(newurl).netloc != urllib.parse.urlsplit(req.full_url).netloc:
            for name in _AUTH_HEADERS:
                for store in (new.headers, new.unredirected_hdrs):
                    for key in [k for k in store if k.lower() == name]:
                        del store[key]
        return new


urllib.request.install_opener(urllib.request.build_opener(_DropAuthOnCrossHostRedirect))


def validate_host(host: str, *, name: str = "host", allow_scheme: bool = False) -> str:
    """Hosts are spliced into API/GraphQL/git URLs that receive the token: refuse anything that is not a bare
    host[:port] (a stray `/`, `@` or space would send the token to a different server)."""
    value = (host or "").strip()
    bare = value
    if allow_scheme:
        for scheme in ("https://", "http://"):
            if bare.lower().startswith(scheme):
                bare = bare[len(scheme):]
                break
    bare = bare.rstrip("/")
    if not bare or re.search(r"[\s/@\\?#]", bare) or not re.fullmatch(r"[A-Za-z0-9.\-]+(:\d{1,5})?", bare):
        raise ValueError(f"invalid {name} {host!r}: expected a bare host such as github.example.com[:port]")
    if value.lower().startswith("http://"):
        log.warning("%s uses http://: the token is sent unencrypted", name)
    return value.rstrip("/")


_AZURE_DEVOPS_PATH_SEGMENT = re.compile(r"[A-Za-z0-9._~\-]+")


def validate_azure_devops_host(host: str, *, name: str = "--azure-devops-host") -> str:
    """Like validate_host(allow_scheme=True) but also accepts a collection path for Azure DevOps Server
    (``server.corp/tfs/DefaultCollection``). Each path segment is limited to ``[A-Za-z0-9._~-]`` (no ``@``,
    query, fragment, backslash, ``%`` or dot-segments), so the PAT can only go to the named host. Used for this
    one flag: every other host still goes through validate_host and stays path-free."""
    value = (host or "").strip()
    rest = value
    scheme = ""
    for prefix in ("https://", "http://"):
        if rest.lower().startswith(prefix):
            scheme, rest = rest[: len(prefix)], rest[len(prefix):]
            break
    authority, _, path = rest.partition("/")
    segments = [seg for seg in path.split("/") if seg != ""]
    if any(seg in (".", "..") or not _AZURE_DEVOPS_PATH_SEGMENT.fullmatch(seg) for seg in segments) or re.search(
        r"[\s@\\?#%]", value
    ):
        raise ValueError(
            f"invalid {name} {host!r}: expected host[:port][/collection], e.g. server.corp/tfs/DefaultCollection"
        )
    # authority goes through the bare-host check (letters, digits, dots, hyphens, optional :port)
    validate_host(scheme + authority, name=name, allow_scheme=True)
    return scheme + "/".join([authority, *segments])


def _is_rate_limit_text(text: str) -> bool:
    lowered = text.lower()
    return (
        "rate limit" in lowered
        or "rate_limit" in lowered
        or "graphql_rate_limit" in lowered
        or "secondary rate" in lowered
    )


def graphql_errors_are_rate_limit(errors: Any) -> bool:
    """True when a GraphQL response body indicates GitHub rate limiting."""
    if not isinstance(errors, list):
        return _is_rate_limit_text(str(errors))
    for err in errors:
        if not isinstance(err, dict):
            if _is_rate_limit_text(str(err)):
                return True
            continue
        err_type = str(err.get("type") or "").upper()
        err_code = str(err.get("code") or "").lower()
        message = str(err.get("message") or "")
        if err_type in {"RATE_LIMIT", "RATE_LIMITED"}:
            return True
        if "rate_limit" in err_code or _is_rate_limit_text(message):
            return True
    return False


def _min_interval_seconds(host: str) -> float:
    raw = os.environ.get("GITLAB_MIN_REQUEST_INTERVAL_SECONDS", "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            log.warning("ignoring invalid GITLAB_MIN_REQUEST_INTERVAL_SECONDS=%r", raw)
    return _GITLAB_COM_MIN_INTERVAL_SECONDS if host.lower() == "gitlab.com" else 0.0


def _throttle(url: str) -> None:
    """Space requests to a rate-limited host so concurrent workers share one request budget."""
    host = urllib.parse.urlsplit(url).netloc.split(":")[0]
    interval = _min_interval_seconds(host)
    if interval <= 0:
        return
    with _THROTTLE_LOCK:
        now = time.monotonic()
        slot = max(now, _THROTTLE_NEXT_SLOT.get(host, 0.0))
        _THROTTLE_NEXT_SLOT[host] = slot + interval
    delay = slot - now
    if delay > 0:
        time.sleep(delay)


def _rate_limit_wait_seconds(exc: urllib.error.HTTPError, url: str, attempt: int) -> float:
    """Seconds to pause after a rate-limit response: server-provided reset when present, else a short wait
    for GitLab (first few hits) or the long default."""
    headers = exc.headers
    if headers:
        raw = headers.get("Retry-After")
        if raw:
            try:
                return min(max(1.0, float(raw)), GITHUB_RATE_LIMIT_WAIT_SECONDS)
            except ValueError:
                pass
        for name in ("RateLimit-Reset", "X-RateLimit-Reset"):
            raw = headers.get(name)
            if raw:
                try:
                    wait = float(raw) - time.time() + 1.0
                except ValueError:
                    continue
                if 0 < wait <= GITHUB_RATE_LIMIT_WAIT_SECONDS:
                    return wait
    host = urllib.parse.urlsplit(url).netloc.split(":")[0].lower()
    if "gitlab" in host and attempt < _SHORT_WAIT_ATTEMPTS:
        return float(_SHORT_RATE_LIMIT_WAIT_SECONDS)
    return float(GITHUB_RATE_LIMIT_WAIT_SECONDS)


def _wait_for_github_rate_limit_cooldown(context: str = "") -> None:
    """Block until any in-flight cross-thread rate-limit cooldown completes."""
    with _GITHUB_RATE_LIMIT_LOCK:
        delay = _GITHUB_RATE_LIMIT_RESUME_AT - time.time()
    if delay <= 0:
        return
    log.warning(
        "API rate limit cooldown active%s; waiting %.1f minutes",
        f" ({context})" if context else "",
        delay / 60,
    )
    time.sleep(delay)


def _schedule_github_rate_limit_cooldown(
    context: str = "", wait_seconds: float = GITHUB_RATE_LIMIT_WAIT_SECONDS
) -> None:
    """Pause all workers for the rate-limit recovery window."""
    global _GITHUB_RATE_LIMIT_RESUME_AT
    with _GITHUB_RATE_LIMIT_LOCK:
        _GITHUB_RATE_LIMIT_RESUME_AT = max(
            _GITHUB_RATE_LIMIT_RESUME_AT,
            time.time() + wait_seconds,
        )
    log.warning(
        "API rate limit reached%s; waiting %.1f minutes before retry",
        f" ({context})" if context else "",
        wait_seconds / 60,
    )
    time.sleep(wait_seconds)


def _retry_after_seconds(exc: urllib.error.HTTPError, attempt: int) -> float:
    """Prefer Retry-After for gateway blips; otherwise exponential backoff."""
    raw = exc.headers.get("Retry-After") if exc.headers else None
    if raw:
        try:
            return max(1.0, float(raw))
        except ValueError:
            pass
    return float(min(2**attempt, 60))


def http_get_json(
    url: str,
    headers: dict[str, str],
    *,
    retries: int = _DEFAULT_HTTP_RETRIES,
) -> tuple[Any, dict[str, str]]:
    last_error: Exception | None = None
    for attempt in range(retries):
        _wait_for_github_rate_limit_cooldown(url)
        _throttle(url)
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                body = resp.read().decode("utf-8")
                hdrs = {k: v for k, v in resp.headers.items()}
                return (json.loads(body) if body else None), hdrs
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            last_error = RuntimeError(f"HTTP {exc.code} for {url}: {detail}")

            # Detect rate limits: both HTTP 429 and HTTP 403 with rate-limit message
            # (GitHub returns 403 for secondary/abuse rate limits)
            is_rate_limit_429 = exc.code == 429
            is_rate_limit_403 = exc.code == 403 and _is_rate_limit_text(detail)
            is_rate_limit = is_rate_limit_429 or is_rate_limit_403

            # If it's a rate limit, trigger cooldown and retry
            if is_rate_limit:
                if attempt >= retries - 1:
                    raise last_error from exc
                _schedule_github_rate_limit_cooldown(url, _rate_limit_wait_seconds(exc, url, attempt))
                continue

            # For other retryable errors (502, 503, 504), use exponential backoff
            if exc.code in _RETRYABLE_HTTP:
                if attempt >= retries - 1:
                    raise last_error from exc
                time.sleep(_retry_after_seconds(exc, attempt))
                continue

            # Non-retryable errors (403 without rate limit, 401, etc.) fail immediately
            raise last_error from exc
        except (TimeoutError, urllib.error.URLError) as exc:
            last_error = RuntimeError(f"Network error for {url}: {exc}")
            if attempt >= retries - 1:
                raise last_error from exc
            time.sleep(float(min(2**attempt, 30)))
    assert last_error is not None
    raise last_error


def paginate_github(url: str, token: str) -> list[Any]:
    items: list[Any] = []
    page = 1
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "count-merged-prs",
    }
    while True:
        sep = "&" if "?" in url else "?"
        page_url = f"{url}{sep}page={page}"
        data, resp_headers = http_get_json(page_url, headers)
        if not isinstance(data, list):
            break
        items.extend(data)
        if 'rel="next"' not in resp_headers.get("Link", ""):
            break
        page += 1
    return items


def paginate_gitlab(
    base: str,
    path: str,
    token: str,
    params: dict[str, str] | None = None,
) -> list[Any]:
    items: list[Any] = []
    query = dict(params or {})
    query.setdefault("per_page", "100")
    page = 1
    headers = {"PRIVATE-TOKEN": token, "User-Agent": "count-merged-prs"}

    while True:
        query["page"] = str(page)
        url = f"{base}{path}?{urllib.parse.urlencode(query)}"
        data, resp_headers = http_get_json(url, headers)
        if not isinstance(data, list):
            return data if data is not None else items
        items.extend(data)
        per_page = int(query.get("per_page", "100"))
        next_page = resp_headers.get("X-Next-Page")
        if next_page:
            page = int(next_page)
            continue
        if len(data) < per_page:
            break
        page += 1
    return items


def parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S"):
        try:
            dt = datetime.strptime(value, fmt)
            return dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    raise ValueError(f"Invalid date: {value!r}. Use YYYY-MM-DD or ISO8601.")


def in_range(dt_str: str | None, since: datetime | None, until: datetime | None) -> bool:
    if not dt_str:
        return False
    dt = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
    if since and dt < since:
        return False
    if until and dt > until:
        return False
    return True


def github_api(token: str, host: str = "github.com") -> str:
    return "https://api.github.com" if host == "github.com" else f"https://{host}/api/v3"


def github_headers(token: str) -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "count-merged-prs",
    }


def list_github_repos(token: str, org: str, host: str) -> list[str]:
    api = github_api(token, host)
    repos: list[str] = []
    for kind in (f"orgs/{org}/repos", f"users/{org}/repos"):
        try:
            batch = paginate_github(f"{api}/{kind}?per_page=100&type=all", token)
        except RuntimeError as exc:
            # If org endpoint returns 404, try the user endpoint instead
            if "HTTP 404" not in str(exc):
                raise
            continue
        if batch:
            repos = [r["full_name"] for r in batch if not r.get("archived")]
            break
    if not repos:
        raise RuntimeError(f"No GitHub repos found for {org!r}")
    return repos


_GITHUB_MERGED_COUNT_QUERY = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: MERGED) {
      totalCount
    }
  }
}
"""


def github_graphql(token: str, host: str = "github.com") -> str:
    return "https://api.github.com/graphql" if host == "github.com" else f"https://{host}/api/graphql"


def http_post_json(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    *,
    retries: int = _DEFAULT_HTTP_RETRIES,
) -> Any:
    body = json.dumps(payload).encode("utf-8")
    last_error: Exception | None = None
    for attempt in range(retries):
        _wait_for_github_rate_limit_cooldown(url)
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            last_error = RuntimeError(f"HTTP {exc.code} for {url}: {detail}")
            if exc.code not in _RETRYABLE_HTTP or attempt >= retries - 1:
                raise last_error from exc
            if exc.code == 429:
                _schedule_github_rate_limit_cooldown(url)
                continue
            time.sleep(_retry_after_seconds(exc, attempt))
            continue
        except (TimeoutError, urllib.error.URLError) as exc:
            last_error = RuntimeError(f"Network error for {url}: {exc}")
            if attempt >= retries - 1:
                raise last_error from exc
            time.sleep(float(min(2**attempt, 30)))
            continue

        if isinstance(data, dict) and data.get("errors"):
            if graphql_errors_are_rate_limit(data["errors"]):
                last_error = RuntimeError(str(data["errors"])[:500])
                if attempt >= retries - 1:
                    raise last_error
                _schedule_github_rate_limit_cooldown(url)
                continue
        return data
    assert last_error is not None
    raise last_error


def count_github_merged(
    token: str,
    repo: str,
    host: str,
    since: datetime | None,
    until: datetime | None,
) -> int:
    owner, name = repo.split("/", 1)

    if since is None and until is None:
        data = http_post_json(
            github_graphql(token, host),
            github_headers(token),
            {
                "query": _GITHUB_MERGED_COUNT_QUERY,
                "variables": {"owner": owner, "name": name},
            },
        )
        if data.get("errors"):
            raise RuntimeError(str(data["errors"])[:500])
        repository = (data.get("data") or {}).get("repository")
        if not repository:
            raise RuntimeError(f"Repository not found: {repo}")
        return int(repository["pullRequests"]["totalCount"])

    api = github_api(token, host)
    pulls = paginate_github(
        f"{api}/repos/{owner}/{name}/pulls?state=closed&sort=updated&direction=desc&per_page=100",
        token,
    )
    return sum(
        1 for pr in pulls if pr.get("merged_at") and in_range(pr["merged_at"], since, until)
    )


def github_merged_counts(
    token: str,
    repos: list[str],
    host: str,
    since: datetime | None,
    until: datetime | None,
) -> dict[str, int]:
    return {
        repo: count_github_merged(token, repo, host, since, until)
        for repo in repos
    }


def gitlab_api(host: str = "gitlab.com") -> str:
    host = host.rstrip("/")
    if host.startswith("http://") or host.startswith("https://"):
        base = host
    else:
        base = f"https://{host}"
    return f"{base}/api/v4"


def list_gitlab_projects(token: str, group: str, host: str) -> list[str]:
    api = gitlab_api(host)
    encoded = urllib.parse.quote(group, safe="")
    projects = paginate_gitlab(
        api,
        f"/groups/{encoded}/projects",
        token,
        {"include_subgroups": "true", "archived": "false"},
    )
    if not projects:
        raise RuntimeError(f"No GitLab projects found for group {group!r}")
    return [p["path_with_namespace"] for p in projects]


def count_gitlab_merged(
    token: str,
    project: str,
    host: str,
    since: datetime | None,
    until: datetime | None,
) -> int:
    api = gitlab_api(host)
    encoded = urllib.parse.quote(project, safe="")
    params: dict[str, str] = {"state": "merged", "per_page": "100"}

    if since:
        params["merged_after"] = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    if until:
        params["merged_before"] = until.strftime("%Y-%m-%dT%H:%M:%SZ")

    probe_params = {**params, "per_page": "1"}
    url = f"{api}/projects/{encoded}/merge_requests?{urllib.parse.urlencode(probe_params)}"
    _, headers = http_get_json(url, {"PRIVATE-TOKEN": token, "User-Agent": "count-merged-prs"})
    total = headers.get("X-Total")
    if total is not None:
        return int(total)

    mrs = paginate_gitlab(api, f"/projects/{encoded}/merge_requests", token, params)
    return len(mrs)


def gitlab_merged_counts(
    token: str,
    projects: list[str],
    host: str,
    since: datetime | None,
    until: datetime | None,
) -> dict[str, int]:
    return {
        project: count_gitlab_merged(token, project, host, since, until)
        for project in projects
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Count merged PRs/MRs on GitHub and GitLab",
    )
    parser.add_argument(
        "--github-token",
        default=os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"),
    )
    parser.add_argument(
        "--gitlab-token",
        default=os.environ.get("GITLAB_TOKEN") or os.environ.get("GLAB_TOKEN"),
    )
    parser.add_argument("--github-host", default=os.environ.get("GITHUB_HOST", "github.com"))
    parser.add_argument("--gitlab-host", default=os.environ.get("GITLAB_HOST", "gitlab.com"))

    parser.add_argument("--github-repo", action="append", default=[], help="owner/repo")
    parser.add_argument("--github-org", action="append", default=[], help="GitHub org or user")
    parser.add_argument("--gitlab-project", action="append", default=[], help="group/project")
    parser.add_argument("--gitlab-group", action="append", default=[], help="GitLab group")

    parser.add_argument("--since", help="Only count merges on/after YYYY-MM-DD")
    parser.add_argument("--until", help="Only count merges on/before YYYY-MM-DD")
    parser.add_argument("--json", action="store_true", help="Print JSON output")
    args = parser.parse_args()

    since = parse_date(args.since)
    until = parse_date(args.until)

    github_repos = list(args.github_repo)
    gitlab_projects = list(args.gitlab_project)

    if args.github_token:
        for org in args.github_org:
            github_repos.extend(list_github_repos(args.github_token, org, args.github_host))
    elif args.github_repo or args.github_org:
        print("Error: GITHUB_TOKEN (or --github-token) required for GitHub.", file=sys.stderr)
        return 1

    if args.gitlab_token:
        for group in args.gitlab_group:
            gitlab_projects.extend(list_gitlab_projects(args.gitlab_token, group, args.gitlab_host))
    elif args.gitlab_project or args.gitlab_group:
        print("Error: GITLAB_TOKEN (or --gitlab-token) required for GitLab.", file=sys.stderr)
        return 1

    if not github_repos and not gitlab_projects:
        parser.error(
            "Provide at least one of --github-repo, --github-org, --gitlab-project, --gitlab-group"
        )

    github_repos = sorted(set(github_repos))
    gitlab_projects = sorted(set(gitlab_projects))

    github_counts = (
        github_merged_counts(args.github_token, github_repos, args.github_host, since, until)
        if github_repos
        else {}
    )
    gitlab_counts = (
        gitlab_merged_counts(args.gitlab_token, gitlab_projects, args.gitlab_host, since, until)
        if gitlab_projects
        else {}
    )

    github_total = sum(github_counts.values())
    gitlab_total = sum(gitlab_counts.values())
    grand_total = github_total + gitlab_total

    result = {
        "github": {"repos": github_counts, "total": github_total},
        "gitlab": {"projects": gitlab_counts, "total": gitlab_total},
        "grand_total": grand_total,
        "since": args.since,
        "until": args.until,
    }

    if args.json:
        print(json.dumps(result, indent=2))
        return 0

    print("\nMerged PR/MR counts\n" + "=" * 40)
    if github_counts:
        print("\nGitHub:")
        for repo, count in github_counts.items():
            print(f"  {repo}: {count}")
        print(f"  GitHub subtotal: {github_total}")

    if gitlab_counts:
        print("\nGitLab:")
        for project, count in gitlab_counts.items():
            print(f"  {project}: {count}")
        print(f"  GitLab subtotal: {gitlab_total}")

    print(f"\nGrand total: {grand_total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
