"""AWS CodeCommit hosted-platform support: credentials, API reads, clone command.

Stdlib + boto3 (imported lazily). No import of extract_org_raw_data, so there is no cycle.

Credentials are never put in a URL, a log line or an error message:
  * the API is read through a boto3 Session built from explicit values or the standard AWS chain;
  * git clones ``codecommit::<region>://<repo>`` through the ``git-remote-codecommit`` helper, which signs with
    AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY / AWS_SESSION_TOKEN taken from the clone subprocess env only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

PLATFORM = "codecommit"
DEFAULT_ACCESS_KEY_ID_NAME = "aws_access_key_id"
DEFAULT_SECRET_ACCESS_KEY_NAME = "aws_secret_access_key"
DEFAULT_SESSION_TOKEN_NAME = "aws_session_token"
DEFAULT_REGION_NAME = "aws_region"
# batch_get_repositories accepts at most 25 names per call.
BATCH_GET_LIMIT = 25
REGION_RE = re.compile(r"^[a-z]{2}(?:-[a-z]+)+-\d+$")
# Retries are botocore's own (adaptive = client-side rate limiting + exponential backoff on throttling errors).
RETRY_CONFIG = {"mode": "adaptive", "max_attempts": 10}

_ARN_RE = re.compile(r"arn:aws[a-z\-]*:[a-z0-9\-]*:[a-z0-9\-]*:\d*:[^\s'\"]+", re.I)
_ACCOUNT_RE = re.compile(r"(?<!\d)\d{12}(?!\d)")
_ACCESS_KEY_RE = re.compile(r"\b(?:AKIA|ASIA|AIDA|AROA)[A-Z0-9]{12,}\b")


class CodeCommitError(RuntimeError):
    """An AWS failure with ARNs, account ids and keys already removed from the message."""


def sanitize(text: object, secrets: tuple[str, ...] = ()) -> str:
    """Mask ARNs, 12-digit account ids, access key ids and any known secret in free text."""
    out = str(text)
    for secret in secrets:
        if secret and len(secret) >= 8:
            out = out.replace(secret, "***")
    out = _ARN_RE.sub("arn:***", out)
    out = _ACCESS_KEY_RE.sub("***", out)
    return _ACCOUNT_RE.sub("************", out)


@dataclass(frozen=True)
class CodeCommitCreds:
    """Region plus optional explicit keys. Without keys the standard AWS chain (env, profile, role) is used.
    The secret fields stay out of repr()."""

    region: str
    access_key_id: str = field(default="", repr=False)
    secret_access_key: str = field(default="", repr=False)
    session_token: str = field(default="", repr=False)

    @property
    def explicit(self) -> bool:
        return bool(self.access_key_id and self.secret_access_key)

    @property
    def secrets(self) -> tuple[str, ...]:
        return tuple(s for s in (self.access_key_id, self.secret_access_key, self.session_token) if s)

    @property
    def host(self) -> str:
        return codecommit_host(self.region)


def validate_region(region: str) -> str:
    region = (region or "").strip().lower()
    if not region:
        raise ValueError(
            "CodeCommit needs an AWS region: pass --codecommit-region, set EXTRACT_AWS_REGION / AWS_REGION, "
            f"or add {DEFAULT_REGION_NAME} to the tokens file"
        )
    if not REGION_RE.match(region):
        raise ValueError(f"Not a valid AWS region name: {region!r}")
    return region


def codecommit_host(region: str) -> str:
    region = validate_region(region)
    suffix = "amazonaws.com.cn" if region.startswith("cn-") else "amazonaws.com"
    return f"git-codecommit.{region}.{suffix}"


def resolve_creds(
    region: str,
    tokens: dict[str, str],
    environ: dict[str, str],
    *,
    key_id_name: str = DEFAULT_ACCESS_KEY_ID_NAME,
    secret_name: str = DEFAULT_SECRET_ACCESS_KEY_NAME,
    token_name: str = DEFAULT_SESSION_TOKEN_NAME,
    region_name: str = DEFAULT_REGION_NAME,
) -> CodeCommitCreds:
    """UI env (EXTRACT_AWS_*) beats the tokens file, as a whole triple; the region may also come from AWS_REGION /
    AWS_DEFAULT_REGION. Keys from the UI env or tokens file are used as given; with neither, the standard AWS chain
    applies."""

    # One source for the whole triple: a pasted key must never be paired with a secret or session token left in the
    # tokens file (the Bitbucket path guards the same case for its email).
    env_key = (environ.get("EXTRACT_AWS_ACCESS_KEY_ID") or "").strip()
    env_secret = (environ.get("EXTRACT_AWS_SECRET_ACCESS_KEY") or "").strip()
    if env_key or env_secret:
        key_id, secret = env_key, env_secret
        session = (environ.get("EXTRACT_AWS_SESSION_TOKEN") or "").strip()
    else:
        key_id = tokens.get(key_id_name, "").strip()
        secret = tokens.get(secret_name, "").strip()
        session = tokens.get(token_name, "").strip()
    if bool(key_id) != bool(secret):
        raise ValueError(
            "CodeCommit credentials need both an access key id and a secret access key "
            f"({key_id_name} and {secret_name}); give both or neither to use the standard AWS credential chain"
        )
    chosen = (
        (region or "").strip()
        or environ.get("EXTRACT_AWS_REGION", "").strip()
        or tokens.get(region_name, "").strip()
        or environ.get("AWS_REGION", "").strip()
        or environ.get("AWS_DEFAULT_REGION", "").strip()
    )
    return CodeCommitCreds(validate_region(chosen), key_id, secret, session if key_id else "")


def make_session(creds: CodeCommitCreds) -> Any:
    try:
        import boto3
    except ImportError as exc:  # pragma: no cover
        raise CodeCommitError("CodeCommit support needs boto3 (pip install -r requirements.txt)") from exc
    if creds.explicit:
        return boto3.session.Session(
            aws_access_key_id=creds.access_key_id,
            aws_secret_access_key=creds.secret_access_key,
            aws_session_token=creds.session_token or None,
            region_name=creds.region,
        )
    return boto3.session.Session(region_name=creds.region)


def make_client(creds: CodeCommitCreds, service: str, session: Any = None) -> Any:
    from botocore.config import Config

    session = session or make_session(creds)
    return session.client(
        service,
        region_name=creds.region,
        config=Config(retries=dict(RETRY_CONFIG), user_agent_extra="extract-org-raw-data"),
    )


def _to_error(exc: BaseException, op: str, secrets: tuple[str, ...]) -> CodeCommitError:
    """A ClientError message holds ARNs and account ids: rebuild it from the code only, with wording the run's error
    classifier understands (auth / not_found / rate_limit / network)."""
    response = getattr(exc, "response", None) or {}
    code = str((response.get("Error") or {}).get("Code") or type(exc).__name__)
    low = code.lower()
    if "throttl" in low or "toomanyrequests" in low or "limitexceeded" in low:
        hint = "rate limit exceeded"
    elif "doesnotexist" in low or "notfound" in low:
        hint = "not found"
    elif any(k in low for k in ("accessdenied", "unauthorized", "invalidclienttoken", "signature", "expired", "unrecognizedclient", "invalidaccesskey")):
        hint = "access denied (check the AWS credentials and the IAM policy)"
    elif "endpoint" in low or "connect" in low or "timeout" in low:
        hint = "network error: connection failed"
    else:
        hint = "request failed"
    return CodeCommitError(sanitize(f"CodeCommit {op}: {hint} ({code})", secrets))


def _call(client: Any, op: str, secrets: tuple[str, ...] = (), **kwargs: Any) -> dict[str, Any]:
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        return getattr(client, op)(**kwargs)
    except (ClientError, BotoCoreError) as exc:
        raise _to_error(exc, op, secrets) from None


def _jsonable(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items() if k != "ResponseMetadata"}
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    return value


def account_id(sts_client: Any, secrets: tuple[str, ...] = ()) -> str:
    """Identity only (sts:GetCallerIdentity needs no IAM permission)."""
    acct = str(_call(sts_client, "get_caller_identity", secrets).get("Account") or "")
    if not acct:
        raise CodeCommitError("CodeCommit get_caller_identity: no account id returned")
    return acct


def list_repository_names(cc: Any, secrets: tuple[str, ...] = ()) -> list[str]:
    names: list[str] = []
    token: str | None = None
    while True:
        resp = _call(cc, "list_repositories", secrets, **({"nextToken": token} if token else {}))
        names.extend(str(r["repositoryName"]) for r in resp.get("repositories") or [])
        token = resp.get("nextToken")
        if not token:
            return names


def _meta(raw: dict[str, Any], acct: str, region: str) -> dict[str, Any]:
    meta = _jsonable(raw)
    meta.pop("Arn", None)  # holds the account id; full_name / account_id already carry it by design, the ARN adds nothing
    name = str(meta["repositoryName"])
    meta.update(
        {
            "full_name": f"{acct}/{name}",
            "name": name,
            "account_id": acct,
            "region": region,
            # An empty repository has no defaultBranch: blank, exactly as an empty clone yields no branch.
            "default_branch": str(meta.get("defaultBranch") or ""),
            "created_at": str(meta.get("creationDate") or ""),
            "last_modified": str(meta.get("lastModifiedDate") or ""),
        }
    )
    return meta


def batch_get_repositories(
    cc: Any, names: list[str], acct: str, region: str, secrets: tuple[str, ...] = ()
) -> list[dict[str, Any]]:
    """Metadata for ``names`` in chunks of 25. Order follows ``names``; unknown names are skipped."""
    found: dict[str, dict[str, Any]] = {}
    for i in range(0, len(names), BATCH_GET_LIMIT):
        resp = _call(cc, "batch_get_repositories", secrets, repositoryNames=names[i : i + BATCH_GET_LIMIT])
        for raw in resp.get("repositories") or []:
            found[str(raw["repositoryName"])] = _meta(raw, acct, region)
    return [found[n] for n in names if n in found]


def list_repos(cc: Any, acct: str, region: str, secrets: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    repos = batch_get_repositories(cc, list_repository_names(cc, secrets), acct, region, secrets)
    if not repos:
        raise CodeCommitError(
            f"No CodeCommit repositories found in region {region} "
            "(check the region and that the credentials allow codecommit:ListRepositories)"
        )
    return repos


def fetch_repo(cc: Any, name: str, acct: str, region: str, secrets: tuple[str, ...] = ()) -> dict[str, Any]:
    resp = _call(cc, "get_repository", secrets, repositoryName=name)
    meta = resp.get("repositoryMetadata")
    if not meta:
        raise CodeCommitError(f"CodeCommit repository not found: {name}")
    return _meta(meta, acct, region)


def _principal(arn: str) -> str:
    """Name part of an IAM ARN (user/alice, assumed-role/Role/session): never the account id."""
    return arn.rsplit("/", 1)[-1] if arn else ""


def _branch(ref: str) -> str:
    return ref[len("refs/heads/") :] if ref.startswith("refs/heads/") else ref


def fetch_merged_prs(cc: Any, repo_name: str, secrets: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    """Merged PRs: every CLOSED PR is read and kept when any target says isMerged. Records follow the Bitbucket shape
    (id, title, state, author, created_on, updated_on) plus branches; no description, no ARN, no account id."""
    ids: list[str] = []
    token: str | None = None
    while True:
        kwargs: dict[str, Any] = {"repositoryName": repo_name, "pullRequestStatus": "CLOSED"}
        if token:
            kwargs["nextToken"] = token
        resp = _call(cc, "list_pull_requests", secrets, **kwargs)
        ids.extend(str(i) for i in resp.get("pullRequestIds") or [])
        token = resp.get("nextToken")
        if not token:
            break
    merged: list[dict[str, Any]] = []
    for pr_id in ids:
        pr = _call(cc, "get_pull_request", secrets, pullRequestId=pr_id).get("pullRequest") or {}
        targets = pr.get("pullRequestTargets") or []
        hit = next((t for t in targets if (t.get("mergeMetadata") or {}).get("isMerged")), None)
        if hit is None:
            continue
        author = _principal(str(pr.get("authorArn") or ""))
        merge_meta = hit.get("mergeMetadata") or {}
        merged.append(
            {
                "id": int(pr_id) if pr_id.isdigit() else pr_id,
                "number": int(pr_id) if pr_id.isdigit() else pr_id,
                "title": pr.get("title") or "",
                "state": "MERGED",
                "author": {"nickname": author, "display_name": author},
                "created_on": str(_jsonable(pr.get("creationDate")) or ""),
                "updated_on": str(_jsonable(pr.get("lastActivityDate")) or ""),
                "source_branch": _branch(str((hit.get("sourceReference") or ""))),
                "destination_branch": _branch(str((hit.get("destinationReference") or ""))),
                "merge_commit": merge_meta.get("mergeCommitId") or "",
                "merge_option": merge_meta.get("mergeOption") or "",
            }
        )
    return merged


# ── clone ───────────────────────────────────────────────────────────────────


def clone_url(region: str, repo_name: str) -> str:
    """``codecommit::<region>://<repo>``: git runs git-remote-codecommit, which signs the request itself.
    The URL carries no credential."""
    return f"codecommit::{validate_region(region)}://{repo_name}"


def clone_env(creds: CodeCommitCreds) -> dict[str, str]:
    """AWS_* variables for the clone subprocess only (empty when the standard AWS chain should apply)."""
    if not creds.explicit:
        return {}
    env = {
        "AWS_ACCESS_KEY_ID": creds.access_key_id,
        "AWS_SECRET_ACCESS_KEY": creds.secret_access_key,
    }
    if creds.session_token:
        env["AWS_SESSION_TOKEN"] = creds.session_token
    return env


# Variables dropped from the clone env when explicit keys are supplied, so a stray profile cannot override them.
CLONE_ENV_DROP = ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN")
