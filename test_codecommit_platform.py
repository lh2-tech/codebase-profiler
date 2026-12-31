#!/usr/bin/env python3
"""AWS CodeCommit hosted platform: API reads (botocore Stubber, no network), identity, clone command and env, and
that no AWS secret, ARN or account id reaches a log, an error, the summary or the archive."""

from __future__ import annotations

import json
import logging
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from botocore.stub import Stubber

import codecommit_api as cc
import extract_org_raw_data as ex

# Obviously fake; the shapes are AWS's documented examples.
KEY_ID = "AKIAIOSFODNN7EXAMPLE"
SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
SESSION = "FwoGZXIvYXdzEXAMPLEsessionTOKEN0123456789abcdefghij"
ACCT = "123456789012"
REGION = "us-east-1"
ARN = f"arn:aws:iam::{ACCT}:user/profiler"
SECRETS = (KEY_ID, SECRET, SESSION)
WHEN = datetime(2024, 5, 1, 12, 0, tzinfo=timezone.utc)

AWS_ENV_KEYS = (
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_PROFILE", "AWS_DEFAULT_PROFILE",
    "AWS_REGION", "AWS_DEFAULT_REGION", "EXTRACT_AWS_ACCESS_KEY_ID", "EXTRACT_AWS_SECRET_ACCESS_KEY",
    "EXTRACT_AWS_SESSION_TOKEN", "EXTRACT_AWS_REGION",
)


def _creds(**over) -> cc.CodeCommitCreds:
    base = dict(region=REGION, access_key_id=KEY_ID, secret_access_key=SECRET, session_token=SESSION)
    base.update(over)
    return cc.CodeCommitCreds(**base)


def _repo(name: str, branch: str | None = "main") -> dict:
    meta = {
        "accountId": ACCT, "repositoryId": f"id-{name}", "repositoryName": name, "creationDate": WHEN,
        "lastModifiedDate": WHEN, "cloneUrlHttp": f"https://git-codecommit.{REGION}.amazonaws.com/v1/repos/{name}",
        "Arn": f"arn:aws:codecommit:{REGION}:{ACCT}:{name}",
    }
    if branch:
        meta["defaultBranch"] = branch
    return meta


def _pr(pr_id: str, merged: bool | list[bool], author: str = f"arn:aws:sts::{ACCT}:assumed-role/Dev/alice") -> dict:
    flags = merged if isinstance(merged, list) else [merged]
    return {
        "pullRequestId": pr_id, "title": f"PR {pr_id}", "authorArn": author, "creationDate": WHEN,
        "lastActivityDate": WHEN, "pullRequestStatus": "CLOSED",
        "pullRequestTargets": [
            {
                "repositoryName": "widgets", "sourceReference": "refs/heads/feat", "destinationReference": "refs/heads/main",
                "mergeMetadata": {"isMerged": flag, **({"mergeCommitId": "abc123", "mergeOption": "FAST_FORWARD_MERGE"} if flag else {})},
            }
            for flag in flags
        ],
    }


def _client(service: str = "codecommit"):
    return cc.make_client(_creds(), service)


class ListingTests(unittest.TestCase):
    def test_list_repositories_follows_next_token(self):
        client = _client()
        with Stubber(client) as st:
            st.add_response("list_repositories", {"repositories": [{"repositoryName": "a"}], "nextToken": "t1"}, {})
            st.add_response("list_repositories", {"repositories": [{"repositoryName": "b"}]}, {"nextToken": "t1"})
            self.assertEqual(cc.list_repository_names(client), ["a", "b"])
            st.assert_no_pending_responses()

    def test_batch_get_is_chunked_to_25(self):
        names = [f"repo{i:02d}" for i in range(60)]
        client = _client()
        with Stubber(client) as st:
            for lo, hi in ((0, 25), (25, 50), (50, 60)):
                st.add_response(
                    "batch_get_repositories",
                    {"repositories": [_repo(n) for n in names[lo:hi]]},
                    {"repositoryNames": names[lo:hi]},
                )
            repos = cc.batch_get_repositories(client, names, ACCT, REGION)
            st.assert_no_pending_responses()
        self.assertEqual([r["name"] for r in repos], names)
        self.assertEqual(repos[0]["full_name"], f"{ACCT}/repo00")
        self.assertEqual(repos[0]["default_branch"], "main")
        json.dumps(repos)  # dates are ISO strings: the metadata is written to repo.json

    def test_list_repos_end_to_end(self):
        client = _client()
        with Stubber(client) as st:
            st.add_response("list_repositories", {"repositories": [{"repositoryName": "widgets"}]}, {})
            st.add_response("batch_get_repositories", {"repositories": [_repo("widgets")]}, {"repositoryNames": ["widgets"]})
            repos = cc.list_repos(client, ACCT, REGION)
        self.assertEqual(repos[0]["created_at"], WHEN.isoformat())
        self.assertEqual(repos[0]["region"], REGION)

    def test_empty_repository_has_no_default_branch(self):
        client = _client()
        with Stubber(client) as st:
            st.add_response("get_repository", {"repositoryMetadata": _repo("empty", branch=None)}, {"repositoryName": "empty"})
            meta = cc.fetch_repo(client, "empty", ACCT, REGION)
        self.assertEqual(meta["default_branch"], "")
        self.assertEqual(meta["full_name"], f"{ACCT}/empty")

    def test_no_repositories_is_a_clear_error(self):
        client = _client()
        with Stubber(client) as st:
            st.add_response("list_repositories", {"repositories": []}, {})
            with self.assertRaisesRegex(cc.CodeCommitError, "No CodeCommit repositories found"):
                cc.list_repos(client, ACCT, REGION)


class PullRequestTests(unittest.TestCase):
    def test_only_merged_closed_prs_are_kept(self):
        client = _client()
        with Stubber(client) as st:
            st.add_response("list_pull_requests", {"pullRequestIds": ["1", "2"], "nextToken": "n"},
                            {"repositoryName": "widgets", "pullRequestStatus": "CLOSED"})
            st.add_response("list_pull_requests", {"pullRequestIds": ["3"]},
                            {"repositoryName": "widgets", "pullRequestStatus": "CLOSED", "nextToken": "n"})
            st.add_response("get_pull_request", {"pullRequest": _pr("1", True)}, {"pullRequestId": "1"})
            st.add_response("get_pull_request", {"pullRequest": _pr("2", False)}, {"pullRequestId": "2"})
            st.add_response("get_pull_request", {"pullRequest": _pr("3", [False, True])}, {"pullRequestId": "3"})
            prs = cc.fetch_merged_prs(client, "widgets")
            st.assert_no_pending_responses()
        self.assertEqual([p["number"] for p in prs], [1, 3])
        first = prs[0]
        self.assertEqual(first["state"], "MERGED")
        self.assertEqual(first["author"]["nickname"], "alice")
        self.assertEqual((first["source_branch"], first["destination_branch"]), ("feat", "main"))
        text = json.dumps(prs)
        self.assertNotIn(ACCT, text)  # merged_prs.json ships in the archive: no ARN, no account id
        self.assertNotIn("arn:", text)

    def test_wrapper_flags_bots_and_tiers_stay_blank(self):
        client = _client()
        with Stubber(client) as st:
            st.add_response("list_pull_requests", {"pullRequestIds": ["7"]}, {"repositoryName": "widgets", "pullRequestStatus": "CLOSED"})
            st.add_response("get_pull_request", {"pullRequest": _pr("7", True, author=f"arn:aws:iam::{ACCT}:user/renovate-bot")},
                            {"pullRequestId": "7"})
            prs = ex.fetch_codecommit_merged_prs(client, "widgets")
        self.assertTrue(prs[0]["author_is_bot"])
        fields, tiers = ex.pr_tier_metrics("codecommit", prs)
        self.assertEqual(fields["pr_tiers_classified"], "")
        self.assertEqual(tiers[0]["number"], 7)


class RetryAndRegionTests(unittest.TestCase):
    def test_throttling_retry_is_configured(self):
        retries = _client().meta.config.retries
        self.assertEqual(retries["mode"], "adaptive")
        self.assertEqual(retries["total_max_attempts"], 11)  # botocore: max_attempts=10 retries + the first try
        self.assertEqual(cc.RETRY_CONFIG, {"mode": "adaptive", "max_attempts": 10})

    def test_missing_region_is_a_clear_error(self):
        with self.assertRaisesRegex(ValueError, "AWS region"):
            cc.resolve_creds("", {}, {})

    def test_bad_region_is_rejected(self):
        with self.assertRaises(ValueError):
            cc.resolve_creds("us-east-1.evil.com/x", {}, {})
        with self.assertRaises(ValueError):
            cc.codecommit_host("not a region")

    def test_region_and_key_precedence(self):
        tokens = {"aws_region": "eu-west-2", "aws_access_key_id": "TOKFILEKEY", "aws_secret_access_key": "tokfilesecret1"}
        env = {"EXTRACT_AWS_REGION": "ap-south-1", "AWS_REGION": "us-west-2", "EXTRACT_AWS_ACCESS_KEY_ID": KEY_ID,
               "EXTRACT_AWS_SECRET_ACCESS_KEY": SECRET}
        got = cc.resolve_creds("", tokens, env)
        self.assertEqual((got.region, got.access_key_id), ("ap-south-1", KEY_ID))
        self.assertEqual(cc.resolve_creds("", tokens, {}).region, "eu-west-2")
        self.assertEqual(cc.resolve_creds("", tokens, {}).access_key_id, "TOKFILEKEY")
        self.assertEqual(cc.resolve_creds("sa-east-1", tokens, env).region, "sa-east-1")
        self.assertEqual(cc.resolve_creds("", {}, {"AWS_DEFAULT_REGION": "us-west-1"}).region, "us-west-1")

    def test_credentials_come_from_one_source_not_a_mix(self):
        tokens = {"aws_access_key_id": "FILEKEYID1", "aws_secret_access_key": "filesecret123", "aws_session_token": "filesession1"}
        pasted = {"EXTRACT_AWS_ACCESS_KEY_ID": KEY_ID, "EXTRACT_AWS_SECRET_ACCESS_KEY": SECRET}
        got = cc.resolve_creds(REGION, tokens, pasted)
        self.assertEqual((got.access_key_id, got.secret_access_key, got.session_token), (KEY_ID, SECRET, ""))
        with self.assertRaisesRegex(ValueError, "both"):  # a pasted id is never paired with the file's secret
            cc.resolve_creds(REGION, tokens, {"EXTRACT_AWS_ACCESS_KEY_ID": KEY_ID})
        got = cc.resolve_creds(REGION, tokens, {})
        self.assertEqual((got.access_key_id, got.session_token), ("FILEKEYID1", "filesession1"))

    def test_half_a_key_pair_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "both"):
            cc.resolve_creds(REGION, {}, {"EXTRACT_AWS_ACCESS_KEY_ID": KEY_ID})

    def test_no_keys_uses_the_standard_chain(self):
        creds = cc.resolve_creds(REGION, {}, {})
        self.assertFalse(creds.explicit)
        self.assertEqual(cc.clone_env(creds), {})

    def test_cli_without_region_exits_with_a_message(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {}, clear=False) as env:
            for key in AWS_ENV_KEYS:
                env.pop(key, None)
            argv = ["x", "--codecommit-all", "--output-dir", d, "--tokens-file", str(Path(d) / "nope")]
            with mock.patch.object(sys, "argv", argv), self.assertRaises(SystemExit) as ctx:
                ex.main()
        self.assertIn("AWS region", str(ctx.exception))


class IdentityTests(unittest.TestCase):
    def test_account_id_from_sts(self):
        client = _client("sts")
        with Stubber(client) as st:
            st.add_response("get_caller_identity", {"Account": ACCT, "Arn": ARN, "UserId": "AIDAEXAMPLE"}, {})
            self.assertEqual(cc.account_id(client), ACCT)

    def test_id_platform_host(self):
        target = ex.RepoTarget("codecommit", ACCT, f"{ACCT}/widgets", {"region": "eu-west-2"})
        self.assertEqual(
            ex._id_platform_host(target, "github.com", "gitlab.com"),
            ("codecommit", "git-codecommit.eu-west-2.amazonaws.com"),
        )
        cn = ex.RepoTarget("codecommit", ACCT, f"{ACCT}/widgets", {"region": "cn-north-1"})
        self.assertEqual(ex._id_platform_host(cn, "x", "y")[1], "git-codecommit.cn-north-1.amazonaws.com.cn")
        gh = ex.RepoTarget("github", "acme", "acme/x", {})
        self.assertEqual(ex._id_platform_host(gh, "github.com", "gitlab.com"), ("github", "github.com"))
        self.assertIn("codecommit", ex.LOCAL_PLATFORM_ROOTS)

    def test_source_key_uses_account_and_repo(self):
        import repo_id

        host = cc.codecommit_host("us-east-1")
        self.assertEqual(repo_id.normalize_source(f"{ACCT}/Widgets", host), (host, f"{ACCT}/widgets"))
        self.assertNotEqual(
            repo_id.source_key(f"{ACCT}/widgets", host), repo_id.source_key(f"{ACCT}/widgets", cc.codecommit_host("eu-west-2"))
        )


class CloneTests(unittest.TestCase):
    def _clone(self, creds: cc.CodeCommitCreds, env_extra: dict[str, str]):
        seen: dict = {}

        def fake(cmd, *, timeout, env, max_seconds=0):
            seen["cmd"], seen["env"] = cmd, env
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, env_extra), mock.patch.object(
            ex, "_run_clone_process", fake
        ):
            ex.clone_repo(
                cc.clone_url(creds.region, "widgets"), Path(d) / "dest", retries=0,
                extra_env=cc.clone_env(creds),
                drop_env=cc.CLONE_ENV_DROP if creds.explicit else (),
                allow_protocol="codecommit",
            )
        return seen

    def test_protocol_allowed_and_credentials_only_in_env(self):
        seen = self._clone(_creds(), {"AWS_PROFILE": "someone-else", "AWS_SESSION_TOKEN": "stale"})
        cmd, env = seen["cmd"], seen["env"]
        self.assertEqual(cmd[0], "git")
        self.assertIn("protocol.codecommit.allow=always", cmd)
        self.assertIn(f"codecommit::{REGION}://widgets", cmd)
        for argv in cmd:
            for secret in SECRETS:
                self.assertNotIn(secret, argv)
        self.assertEqual(env["AWS_ACCESS_KEY_ID"], KEY_ID)
        self.assertEqual(env["AWS_SECRET_ACCESS_KEY"], SECRET)
        self.assertEqual(env["AWS_SESSION_TOKEN"], SESSION)
        self.assertNotIn("AWS_PROFILE", env)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", os.environ)  # the parent process env is untouched

    def test_stale_session_token_is_dropped_for_long_term_keys(self):
        seen = self._clone(_creds(session_token=""), {"AWS_SESSION_TOKEN": "stale"})
        self.assertNotIn("AWS_SESSION_TOKEN", seen["env"])

    def test_standard_chain_passes_nothing_extra(self):
        seen = self._clone(cc.CodeCommitCreds(REGION), {"AWS_PROFILE": "work"})
        self.assertEqual(seen["env"]["AWS_PROFILE"], "work")  # left to the helper's own credential chain

    def test_url_carries_no_credential(self):
        url = cc.clone_url(REGION, "widgets")
        self.assertEqual(url, "codecommit::us-east-1://widgets")
        self.assertNotIn("@", url)

    def test_real_git_starts_the_helper_with_the_env(self):
        """A stand-in git-remote-codecommit on PATH: real git, real hardening args, empty remote."""
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            marker = root / "marker.txt"
            helper = root / "bin" / "git-remote-codecommit"
            helper.parent.mkdir()
            helper.write_text(
                "#!/bin/sh\n"
                f'printf "%s|%s|%s|%s" "$AWS_ACCESS_KEY_ID" "$AWS_SECRET_ACCESS_KEY" "$AWS_SESSION_TOKEN" "$AWS_PROFILE" > {marker}\n'
                'while read line; do case "$line" in\n'
                "capabilities) printf 'fetch\\noption\\n\\n';;\n"
                "list*) printf '\\n';;\n"
                "option*) echo unsupported;;\n"
                "'') exit 0;;\nesac; done\n"
            )
            helper.chmod(helper.stat().st_mode | stat.S_IXUSR)
            path = f"{helper.parent}{os.pathsep}{os.environ['PATH']}"
            with mock.patch.dict(os.environ, {"PATH": path, "AWS_PROFILE": "stray"}):
                ex.clone_repo(
                    cc.clone_url(REGION, "widgets"), root / "dest", retries=0,
                    extra_env=cc.clone_env(_creds()), drop_env=cc.CLONE_ENV_DROP, allow_protocol="codecommit",
                )
            self.assertEqual(marker.read_text(), f"{KEY_ID}|{SECRET}|{SESSION}|")
            self.assertTrue((root / "dest" / ".git").is_dir())
            config = (root / "dest" / ".git" / "config").read_text()
            for secret in SECRETS:
                self.assertNotIn(secret, config)


class NoSecretLeakTests(unittest.TestCase):
    def setUp(self):
        ex._KNOWN_SECRETS.clear()
        self.addCleanup(ex._KNOWN_SECRETS.clear)

    def test_repr_and_str_of_creds_hide_secrets(self):
        creds = _creds()
        for text in (repr(creds), str(creds)):
            for secret in SECRETS:
                self.assertNotIn(secret, text)

    def test_client_error_is_rebuilt_without_arn_or_account(self):
        client = _client()
        message = f"User: {ARN} is not authorized to perform: codecommit:GetRepository on resource: arn:aws:codecommit:{REGION}:{ACCT}:x"
        with Stubber(client) as st:
            st.add_client_error("get_repository", "AccessDeniedException", message, 400)
            with self.assertRaises(cc.CodeCommitError) as ctx:
                cc.fetch_repo(client, "x", ACCT, REGION, secrets=SECRETS)
        text = str(ctx.exception)
        self.assertNotIn(ACCT, text)
        self.assertNotIn("arn:", text)
        self.assertEqual(ex.classify_error(ctx.exception), "auth")
        self.assertIsNone(ctx.exception.__cause__)  # the raw ClientError (with ARNs) is not chained into a traceback

    def test_error_classes(self):
        for code, expected in (
            ("ThrottlingException", "rate_limit"),
            ("RepositoryDoesNotExistException", "not_found"),
            ("InvalidClientTokenId", "auth"),
            ("ExpiredTokenException", "auth"),
        ):
            client = _client()
            with Stubber(client) as st:
                st.add_client_error("get_repository", code, "boom", 400)
                with self.assertRaises(cc.CodeCommitError) as ctx:
                    cc.fetch_repo(client, "x", ACCT, REGION)
            self.assertEqual(ex.classify_error(ctx.exception), expected, code)

    def test_sanitize_masks_known_secrets_and_shapes(self):
        raw = f"{ARN} {ACCT} {KEY_ID} {SECRET} {SESSION}"
        out = cc.sanitize(raw, SECRETS)
        for bad in (ARN, ACCT, KEY_ID, SECRET, SESSION):
            self.assertNotIn(bad, out)

    def test_redact_secrets_masks_aws_values(self):
        ex.register_secrets(SECRET, SESSION)
        out = ex.redact_secrets(f"fatal: {KEY_ID} {SECRET} {SESSION} {ARN} on arn:aws:codecommit:{REGION}:{ACCT}:widgets")
        for bad in (KEY_ID, SECRET, SESSION, ARN, ACCT):
            self.assertNotIn(bad, out)

    def test_clone_error_with_a_signed_url_is_masked(self):
        """git-remote-codecommit gives git an https URL with the key id, session token and signature in it."""
        token = "Fwo/GZX+Iv=Yxdz" * 3
        ex.register_secrets(*SECRETS, token)
        sig = "9f" * 32
        from urllib.parse import quote

        for url in (
            f"https://{KEY_ID}%{quote(token, safe='')}:{sig}@git-codecommit.{REGION}.amazonaws.com/v1/repos/widgets",
            f"https://{KEY_ID}%{token}:{sig}@git-codecommit.{REGION}.amazonaws.com/v1/repos/widgets",
        ):
            def fake(cmd, *, timeout, env, max_seconds=0, _u=url):
                return subprocess.CompletedProcess(cmd, 128, "", f"fatal: unable to access '{_u}': The requested URL returned error: 403")

            with tempfile.TemporaryDirectory() as d, mock.patch.object(ex, "_run_clone_process", fake):
                with self.assertRaises(RuntimeError) as ctx:
                    ex.clone_repo(cc.clone_url(REGION, "widgets"), Path(d) / "dest", retries=0)
            text = ex.redact_secrets(str(ctx.exception))
            for bad in (KEY_ID, token, quote(token, safe=""), sig):
                self.assertNotIn(bad, text)

    def test_logger_redacts_aws_secrets(self):
        ex.register_secrets(*SECRETS)
        with tempfile.TemporaryDirectory() as d:
            log = ex.setup_logger(Path(d) / "extract.log")
            log.info("boom %s %s", SECRET, KEY_ID)
            for handler in log.handlers:
                handler.flush()
            text = (Path(d) / "extract.log").read_text()
            log.handlers.clear()
        self.assertNotIn(SECRET, text)
        self.assertNotIn(KEY_ID, text)

    def test_failed_repo_row_summary_and_files_hold_no_secret(self):
        """process_repo for a CodeCommit target whose clone fails with secrets in the error text."""
        target = ex.RepoTarget(
            "codecommit", ACCT, f"{ACCT}/widgets",
            {"repositoryName": "widgets", "full_name": f"{ACCT}/widgets", "region": REGION, "default_branch": "main",
             "created_at": WHEN.isoformat(), "account_id": ACCT},
        )
        creds = _creds()
        boom = RuntimeError(f"fatal: {KEY_ID} {SECRET} {SESSION} {ARN}")
        with tempfile.TemporaryDirectory() as d:
            run_dir, clones = Path(d) / "run", Path(d) / "clones"
            run_dir.mkdir()
            clones.mkdir()
            log = ex.setup_logger(run_dir / "logs" / "extract.log")
            client = _client()
            with Stubber(client) as st, mock.patch.object(
                ex, "codecommit_clients", return_value=(client, None)
            ), mock.patch.object(ex, "clone_repo", side_effect=boom):
                st.add_response("list_pull_requests", {"pullRequestIds": []}, {"repositoryName": "widgets", "pullRequestStatus": "CLOSED"})
                ex.register_secrets(*creds.secrets)
                row = ex.process_repo(
                    target, tokens={}, github_token_name="g", gitlab_token_name="l", github_token_fn=None,
                    codecommit_creds=creds, llm_config=None, run_dir=run_dir, clones_dir=clones,
                    github_host="github.com", gitlab_host="gitlab.com", log=log, commit_hashes_enabled=False,
                )
            for handler in log.handlers:
                handler.flush()
            log.handlers.clear()
            self.assertEqual(row["merged_prs"], 0)
            blobs = [json.dumps(row)] + [p.read_text(errors="ignore") for p in run_dir.rglob("*") if p.is_file()]
            for blob in blobs:
                for bad in (KEY_ID, SECRET, SESSION, ARN):
                    self.assertNotIn(bad, blob)
            self.assertTrue(row["error"])


if __name__ == "__main__":
    unittest.main()
