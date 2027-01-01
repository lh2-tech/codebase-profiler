#!/usr/bin/env python3
"""CodeCommit hardening: no account id in any deliverable, one shared client, folder-safe names, bounded paging,
credential error classes, the UI precheck and the /start handler. No network: botocore Stubber and local git only."""

from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import botocore.exceptions as bex
from botocore.exceptions import ClientError
from botocore.stub import Stubber

import clone_all_repos as cl
import codecommit_api as cc
import extract_org_raw_data as ex
import extract_ui as ui
import repo_id
import summary_xlsx
from test_codecommit_platform import (
    ACCT, ARN, DESCRIPTION, KEY_ID, KMS_ARN, REGION, SECRET, SECRETS, SESSION, WHEN, _client, _creds, _pr, _repo,
)

AWS_ENV_KEYS = (
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN", "AWS_PROFILE",
    "AWS_DEFAULT_PROFILE", "AWS_REGION", "AWS_DEFAULT_REGION", "EXTRACT_AWS_ACCESS_KEY_ID",
    "EXTRACT_AWS_SECRET_ACCESS_KEY", "EXTRACT_AWS_SESSION_TOKEN", "EXTRACT_AWS_REGION",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "AWS_CONTAINER_CREDENTIALS_FULL_URI", "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AWS_ROLE_ARN", "AWS_SHARED_CREDENTIALS_FILE", "AWS_CONFIG_FILE",
)
GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}


def _ctx(client=None, account: str = ACCT) -> cc.CodeCommitContext:
    return cc.CodeCommitContext(creds=_creds(), client=client if client is not None else _client(), account_id=account)


def _clear_aws_env():
    patcher = mock.patch.dict(os.environ, {}, clear=False)
    env = patcher.start()
    for key in AWS_ENV_KEYS:
        env.pop(key, None)
    return patcher


class WhitelistTests(unittest.TestCase):
    def test_meta_is_exactly_the_whitelist(self):
        meta = cc._meta(_repo("widgets"), REGION)
        self.assertEqual(set(meta), set(cc.META_FIELDS))
        self.assertEqual(meta["full_name"], "widgets")
        text = json.dumps(meta)
        for bad in (ACCT, ARN, KMS_ARN, DESCRIPTION, "cloneUrl", "git-codecommit", "kmsKeyId", "id-widgets", "arn:"):
            self.assertNotIn(bad, text)

    def test_every_api_path_returns_only_whitelisted_fields(self):
        client = _client()
        with Stubber(client) as st:
            st.add_response("list_repositories", {"repositories": [{"repositoryName": "widgets"}]}, {})
            st.add_response("batch_get_repositories", {"repositories": [_repo("widgets")]}, {"repositoryNames": ["widgets"]})
            st.add_response("get_repository", {"repositoryMetadata": _repo("widgets")}, {"repositoryName": "widgets"})
            listed = cc.list_repos(client, REGION)
            fetched = cc.fetch_repo(client, "widgets", REGION)
        for meta in (*listed, fetched):
            self.assertEqual(set(meta), set(cc.META_FIELDS))

    def test_org_is_the_region_never_the_account(self):
        self.assertEqual(_ctx().org, f"codecommit-{REGION}")
        self.assertNotIn(ACCT, repr(_ctx()))  # the context repr hides the account id and the client


class RepoNameTests(unittest.TestCase):
    def test_dot_only_and_odd_names_are_refused(self):
        for bad in (".", "..", "...", "", "a/b", "a b", "../x", "x" * 101, "a\\b"):
            self.assertFalse(cc.is_safe_repo_name(bad), bad)
            with self.assertRaises(cc.CodeCommitError):
                cc.validate_repo_name(bad)
        for good in ("widgets", "a.b", ".hidden", "my-repo_2", "v1.0"):
            self.assertTrue(cc.is_safe_repo_name(good), good)

    def test_list_skips_them_with_a_warning_and_fetch_and_clone_url_refuse(self):
        client = _client()
        with Stubber(client) as st:
            st.add_response("list_repositories", {"repositories": [{"repositoryName": n} for n in (".", "..", "ok")]}, {})
            with self.assertLogs("raw_extract", "WARNING") as logs:
                self.assertEqual(cc.list_repository_names(client), ["ok"])
        self.assertEqual(len(logs.records), 2)
        with self.assertRaises(cc.CodeCommitError):
            cc.fetch_repo(MockNoCall(), "..", REGION)  # refused before any API call
        with self.assertRaises(cc.CodeCommitError):
            cc.clone_url(REGION, "..")

    def test_batch_get_drops_an_unsafe_name_the_api_returns(self):
        client = _client()
        odd = _repo("..")
        with Stubber(client) as st:
            st.add_response("batch_get_repositories", {"repositories": [odd, _repo("ok")]}, {"repositoryNames": ["ok"]})
            self.assertEqual([r["name"] for r in cc.batch_get_repositories(client, ["ok"], REGION)], ["ok"])


class MockNoCall:
    def __getattr__(self, name):
        raise AssertionError(f"no API call expected, got {name}")


class PaginationTests(unittest.TestCase):
    def test_repeated_token_raises(self):
        client = mock.Mock()
        client.list_repositories.return_value = {"repositories": [{"repositoryName": "a"}], "nextToken": "same"}
        with self.assertRaisesRegex(cc.CodeCommitError, "same nextToken"):
            cc.list_repository_names(client)
        self.assertLessEqual(client.list_repositories.call_count, 3)

    def test_page_cap_raises_for_repositories_and_pull_requests(self):
        counter = iter(range(10_000))
        repos = mock.Mock()
        repos.list_repositories.side_effect = lambda **kw: {"repositories": [], "nextToken": f"t{next(counter)}"}
        prs = mock.Mock()
        prs.list_pull_requests.side_effect = lambda **kw: {"pullRequestIds": [], "nextToken": f"p{next(counter)}"}
        with mock.patch.object(cc, "MAX_PAGES", 5):
            with self.assertRaisesRegex(cc.CodeCommitError, "more than 5 pages"):
                cc.list_repository_names(repos)
            with self.assertRaisesRegex(cc.CodeCommitError, "more than 5 pages"):
                cc.fetch_merged_prs(prs, "widgets")
        self.assertEqual(repos.list_repositories.call_count, 5)
        self.assertEqual(prs.list_pull_requests.call_count, 5)

    def test_repeated_token_in_pull_requests_raises(self):
        prs = mock.Mock()
        prs.list_pull_requests.return_value = {"pullRequestIds": ["1"], "nextToken": "loop"}
        with self.assertRaisesRegex(cc.CodeCommitError, "same nextToken"):
            cc.fetch_merged_prs(prs, "widgets")

    def test_a_normal_multi_page_listing_still_works(self):
        client = mock.Mock()
        client.list_repositories.side_effect = [
            {"repositories": [{"repositoryName": "a"}], "nextToken": "1"},
            {"repositories": [{"repositoryName": "b"}], "nextToken": "2"},
            {"repositories": [{"repositoryName": "c"}]},
        ]
        self.assertEqual(cc.list_repository_names(client), ["a", "b", "c"])


class CredentialErrorTests(unittest.TestCase):
    def _classify(self, exc: BaseException) -> tuple[str, str]:
        client = mock.Mock()
        client.get_repository.side_effect = exc
        with self.assertRaises(cc.CodeCommitError) as ctx:
            cc.fetch_repo(client, "x", REGION, secrets=SECRETS)
        return ex.classify_error(ctx.exception), str(ctx.exception)

    def test_botocore_credential_and_sso_errors_are_auth(self):
        built = [
            bex.NoCredentialsError(),
            bex.PartialCredentialsError(provider="env", cred_var="AWS_SECRET_ACCESS_KEY"),
            bex.CredentialRetrievalError(provider="iam-role", error_msg="no role"),
        ]
        for name, kwargs in (
            ("SSOTokenLoadError", {"error_msg": "expired"}),
            ("UnauthorizedSSOTokenError", {}),
            ("TokenRetrievalError", {"provider": "sso", "error_msg": "x"}),
        ):
            if hasattr(bex, name):
                built.append(getattr(bex, name)(**kwargs))
        self.assertGreaterEqual(len(built), 3)
        for exc in built:
            klass, text = self._classify(exc)
            self.assertEqual(klass, "auth", type(exc).__name__)
            self.assertNotIn(ACCT, text)

    def test_expired_token_codes_are_auth(self):
        for code in ("ExpiredToken", "ExpiredTokenException", "RequestExpired", "UnauthorizedException", "InvalidSignatureException"):
            err = ClientError({"Error": {"Code": code, "Message": f"{ARN}"}}, "GetRepository")
            self.assertEqual(self._classify(err)[0], "auth", code)

    def test_message_explains_session_token_expiry(self):
        _, text = self._classify(bex.NoCredentialsError())
        self.assertIn("about an hour", text)

    def test_throttling_after_retries_is_rate_limit(self):
        err = ClientError({"Error": {"Code": "ThrottlingException", "Message": "Rate exceeded"}}, "ListPullRequests")
        self.assertEqual(self._classify(err)[0], "rate_limit")


class RegionTests(unittest.TestCase):
    def test_wider_region_names(self):
        for good in ("us-east-1", "ap-southeast-4", "cn-north-1", "us-gov-west-1", "eusc-de-east-1", "il-central-1"):
            self.assertEqual(cc.validate_region(good), good)
            self.assertTrue(cc.codecommit_host(good).startswith(f"git-codecommit.{good}."))

    def test_anything_that_could_inject_is_rejected(self):
        for bad in ("us-east-1/x", "us-east-1@evil.com", "us-east-1:443", "us east 1", "us-east-1.evil.com", "../x",
                    "us-east-1#a", "us-east-1?x=1", "US_EAST_1", "-east-1", "us-east", "u-east-1", "us-east-1\n.x"):
            with self.assertRaises(ValueError, msg=bad):
                cc.validate_region(bad)


class EnvTests(unittest.TestCase):
    def test_security_token_is_dropped_from_the_clone_env(self):
        self.assertIn("AWS_SECURITY_TOKEN", cc.CLONE_ENV_DROP)
        seen = {}

        def fake(cmd, *, timeout, env, max_seconds=0):
            seen["env"] = env
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"AWS_SECURITY_TOKEN": "stale-legacy-token"}), \
                mock.patch.object(ex, "_run_clone_process", fake):
            creds = _creds(session_token="")
            ex.clone_repo(cc.clone_url(REGION, "w"), Path(d) / "x", retries=0, extra_env=cc.clone_env(creds),
                          drop_env=cc.CLONE_ENV_DROP, allow_protocol="codecommit")
        self.assertNotIn("AWS_SECURITY_TOKEN", seen["env"])

    def test_explicit_keys_ignore_a_stray_security_token_in_the_botocore_session(self):
        with mock.patch.dict(os.environ, {"AWS_SECURITY_TOKEN": "stale-legacy-token", "AWS_SESSION_TOKEN": "stale"}):
            creds = cc.make_session(_creds(session_token="")).get_credentials()
        self.assertEqual((creds.access_key, creds.token), (KEY_ID, None))


class SharedClientTests(unittest.TestCase):
    def setUp(self):
        ex._KNOWN_SECRETS.clear()
        self.addCleanup(ex._KNOWN_SECRETS.clear)

    def test_context_builds_one_session_two_clients_and_registers_the_account(self):
        sts = _client("sts")
        codecommit = _client()
        made: list[str] = []

        def make_client(creds, service, session=None):
            made.append(service)
            return codecommit if service == "codecommit" else sts

        with Stubber(sts) as st, mock.patch.object(cc, "make_session", return_value=object()) as session, \
                mock.patch.object(cc, "make_client", side_effect=make_client):
            st.add_response("get_caller_identity", {"Account": ACCT, "Arn": ARN, "UserId": "AIDAEXAMPLE"}, {})
            ctx = ex.build_codecommit_context(_creds())
            st.assert_no_pending_responses()
        self.assertEqual(session.call_count, 1)
        self.assertEqual(sorted(made), ["codecommit", "sts"])
        self.assertIs(ctx.client, codecommit)
        self.assertEqual(ctx.account_id, ACCT)
        self.assertNotIn(ACCT, ex.redact_secrets(f"see {ACCT}"))  # masked by value from now on

    def test_process_repo_for_several_repos_builds_no_session_or_client(self):
        client = mock.Mock()
        client.list_pull_requests.return_value = {"pullRequestIds": []}
        ctx = _ctx(client)
        boom = AssertionError("a per-repo session or client was built")
        with tempfile.TemporaryDirectory() as d, mock.patch.object(cc, "make_session", side_effect=boom), \
                mock.patch.object(cc, "make_client", side_effect=boom), \
                mock.patch("boto3.session.Session", side_effect=boom), mock.patch("boto3.client", side_effect=boom), \
                mock.patch.object(ex, "clone_repo", side_effect=RuntimeError("fatal: stop here")):
            run_dir, clones = Path(d) / "run", Path(d) / "clones"
            run_dir.mkdir()
            rows = []
            for name in ("a", "b", "c"):
                target = ex.RepoTarget("codecommit", ctx.org, name, {"name": name, "full_name": name, "region": REGION})
                rows.append(process(target, ctx, run_dir, clones))
        self.assertEqual(client.list_pull_requests.call_count, 3)  # every repo used the one shared client
        self.assertTrue(all(r["error"] for r in rows))
        self.assertFalse(hasattr(ex, "codecommit_clients"))

    def test_workers_share_the_client_across_threads(self):
        client = mock.Mock()
        client.list_pull_requests.return_value = {"pullRequestIds": []}
        ctx = _ctx(client)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ex, "clone_repo", side_effect=RuntimeError("stop")):
            run_dir, clones = Path(d) / "run", Path(d) / "clones"
            run_dir.mkdir()
            threads = []
            for name in ("a", "b", "c", "d"):
                target = ex.RepoTarget("codecommit", ctx.org, name, {"name": name, "full_name": name, "region": REGION})
                threads.append(threading.Thread(target=process, args=(target, ctx, run_dir, clones)))
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(client.list_pull_requests.call_count, 4)


def process(target, ctx, run_dir, clones, log=None):
    import logging

    return ex.process_repo(
        target, tokens={}, github_token_name="g", gitlab_token_name="l", github_token_fn=None, codecommit_ctx=ctx,
        llm_config=None, run_dir=run_dir, clones_dir=clones, github_host="github.com", gitlab_host="gitlab.com",
        log=log or logging.getLogger("cc-hardening"), commit_hashes_enabled=False, clone_retries=0,
    )


class RetriesExhaustedTests(unittest.TestCase):
    def test_throttling_after_botocore_retries_is_a_failed_repo_with_rate_limit(self):
        client = mock.Mock()
        client.list_pull_requests.side_effect = ClientError(
            {"Error": {"Code": "ThrottlingException", "Message": f"Rate exceeded for {ARN}"}}, "ListPullRequests"
        )
        ctx = _ctx(client)
        with tempfile.TemporaryDirectory() as d:
            run_dir = Path(d) / "run"
            run_dir.mkdir()
            target = ex.RepoTarget("codecommit", ctx.org, "widgets", {"name": "widgets", "full_name": "widgets", "region": REGION})
            row = process(target, ctx, run_dir, Path(d) / "clones")
        self.assertEqual(row["error_class"], "rate_limit")
        self.assertIn("rate limit", row["error"].lower())
        self.assertNotIn(ACCT, json.dumps(row))
        self.assertTrue(ex.is_retryable_error_class(row["error_class"]))


class DotNameFolderTests(unittest.TestCase):
    def test_process_repo_never_uses_a_dot_folder(self):
        ctx = _ctx(mock.Mock())
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            run_dir, clones = root / "run", root / "run" / "clones"
            clones.mkdir(parents=True)
            (root / "run" / "keep.txt").write_text("x")
            (clones / "other").mkdir()
            target = ex.RepoTarget("codecommit", ctx.org, "..", {"name": "..", "full_name": "..", "region": REGION})
            row = process(target, ctx, run_dir, clones)
            self.assertTrue(row["error"])
            self.assertTrue((root / "run" / "keep.txt").exists())
            self.assertTrue((clones / "other").is_dir())
            self.assertTrue((run_dir / "api" / "_..").is_dir())


@unittest.skipUnless(shutil.which("git"), "git needed")
class CloneRegionTests(unittest.TestCase):
    """clone_codecommit_region against a local bare repository: no network, no helper."""

    def setUp(self):
        self.work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.work, True)
        src = self.work / "src"
        src.mkdir()
        for cmd in (["git", "init", "-q", "-b", "main"], ["git", "commit", "-q", "--allow-empty", "-m", "init"]):
            subprocess.run(cmd, cwd=src, env=GIT_ENV, check=True, capture_output=True)
        self.bare = self.work / "bare.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(src), str(self.bare)], env=GIT_ENV, check=True, capture_output=True)
        self.calls: list[tuple[str, dict]] = []
        ex._KNOWN_SECRETS.clear()
        self.addCleanup(ex._KNOWN_SECRETS.clear)

    def _fake_clone(self, url, dest, **kwargs):
        self.calls.append((url, kwargs))
        subprocess.run(["git", "clone", "-q", str(self.bare), str(dest)], env=GIT_ENV, check=True, capture_output=True)
        subprocess.run(["git", "-C", str(dest), "remote", "set-url", "origin", url], env=GIT_ENV, check=True, capture_output=True)

    def _run(self, names):
        repos = [{"name": n, "full_name": n} for n in names]
        with mock.patch.object(cl, "list_repos_with_retry", return_value=repos), \
                mock.patch.object(cl, "clone_repo", side_effect=self._fake_clone), \
                mock.patch.object(cl.time, "sleep"), mock.patch("sys.stdout", io.StringIO()):
            return cl.clone_codecommit_region(_creds(), self.work / "root")

    def test_clone_lands_in_the_region_folder_and_config_holds_no_credential(self):
        stats = self._run(["widgets"])
        self.assertEqual((stats["cloned"], stats["failed"]), (1, 0))
        dest = self.work / "root" / "codecommit" / REGION / "widgets"
        config = (dest / ".git" / "config").read_text()
        for secret in (*SECRETS, ACCT):
            self.assertNotIn(secret, config)
        url, kwargs = self.calls[0]
        self.assertEqual(url, f"codecommit::{REGION}://widgets")
        self.assertEqual(kwargs["extra_env"]["AWS_SECRET_ACCESS_KEY"], SECRET)  # env only, never in the URL
        self.assertNotIn(SECRET, url)

    def test_dot_names_never_reach_rmtree(self):
        region_dir = self.work / "root" / "codecommit" / REGION
        region_dir.mkdir(parents=True)
        keep = region_dir.parent / "keep"
        keep.mkdir()
        (keep / "file").write_text("precious")
        (region_dir / "other").mkdir()
        stats = self._run(["..", ".", "widgets"])
        self.assertEqual((stats["cloned"], stats["failed"]), (1, 2))
        self.assertTrue((keep / "file").exists())
        self.assertTrue((region_dir / "other").is_dir())
        self.assertEqual(len(self.calls), 1)  # only the good repo was cloned

    def test_containment_is_checked_even_if_name_validation_is_bypassed(self):
        region_dir = self.work / "root" / "codecommit" / REGION
        region_dir.mkdir(parents=True)
        keep = region_dir.parent / "keep"
        keep.mkdir()
        with mock.patch.object(cl.codecommit_api, "validate_repo_name", side_effect=lambda n: n):
            stats = self._run([".."])
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(self.calls, [])
        self.assertTrue(keep.is_dir())
        with self.assertRaises(ValueError):
            cl.ensure_inside(region_dir / ".." / "codecommit", region_dir)


@unittest.skipUnless(shutil.which("git"), "git needed")
class NoAccountIdInAnyOutputTests(unittest.TestCase):
    """build_targets -> process_repo (one repo cloned, one failing) -> summary.csv/xlsx, repos.json, logs and the zip:
    the fixture carries the account id, a KMS key ARN, a description and clone URLs; none may come out."""

    MARKER = "ZZ_FILE_CONTENT_MARKER"

    def setUp(self):
        ex._KNOWN_SECRETS.clear()
        self.addCleanup(ex._KNOWN_SECRETS.clear)
        self.work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.work, True)

    def _fake_clone(self, url, dest, **kwargs):
        if "broken" in url:
            raise RuntimeError(f"fatal: User {ARN} (account {ACCT}) is not authorized: {KEY_ID} {SECRET}")
        dest.mkdir(parents=True)
        (dest / "app.py").write_text(f"{self.MARKER} = 1\n")
        for cmd in (["git", "init", "-q", "-b", "main"], ["git", "add", "."], ["git", "commit", "-qm", "init"]):
            subprocess.run(cmd, cwd=dest, env=GIT_ENV, check=True, capture_output=True)

    def test_no_account_arn_or_description_in_any_deliverable(self):
        sts, codecommit = _client("sts"), _client()
        with Stubber(sts) as st, mock.patch.object(cc, "make_session", return_value=object()), mock.patch.object(
            cc, "make_client", side_effect=lambda creds, service, session=None: codecommit if service == "codecommit" else sts
        ):
            st.add_response("get_caller_identity", {"Account": ACCT, "Arn": ARN, "UserId": "AIDAEXAMPLE"}, {})
            ctx = ex.build_codecommit_context(_creds())
        args = argparse.Namespace(
            github_org=[], github_repo=[], github_accessible=False, gitlab_group=[], gitlab_repo=[],
            gitlab_accessible=False, bitbucket_workspace=[], bitbucket_repo=[], azure_devops_org=[],
            azure_devops_project=[], azure_devops_repo=[], azure_devops_host="dev.azure.com",
            azure_devops_token_name="azure_devops_token", github_host="github.com", gitlab_host="gitlab.com",
            codecommit_all=True, codecommit_repo=[],
        )
        with Stubber(codecommit) as st:
            st.add_response("list_repositories", {"repositories": [{"repositoryName": "widgets"}, {"repositoryName": "broken"}]}, {})
            st.add_response("batch_get_repositories", {"repositories": [_repo("widgets"), _repo("broken")]},
                            {"repositoryNames": ["widgets", "broken"]})
            targets = ex.build_targets(args, {}, "g", "l", codecommit_ctx=ctx)
        self.assertEqual([(t.org, t.full_name) for t in targets], [(f"codecommit-{REGION}", "widgets"), (f"codecommit-{REGION}", "broken")])

        run_dir, clones = self.work / "run", self.work / "run" / "clones"
        run_dir.mkdir()
        log = ex.setup_logger(run_dir / "logs" / "extract.log")
        rows = []
        with Stubber(codecommit) as st, mock.patch.object(ex, "clone_repo", side_effect=self._fake_clone), \
                mock.patch.object(ex, "run_scc", return_value={"loc": 1, "by_language": {"Python": 1}}):
            st.add_response("list_pull_requests", {"pullRequestIds": ["1"]}, {"repositoryName": "widgets", "pullRequestStatus": "CLOSED"})
            st.add_response("get_pull_request", {"pullRequest": _pr("1", True)}, {"pullRequestId": "1"})
            st.add_response("list_pull_requests", {"pullRequestIds": []}, {"repositoryName": "broken", "pullRequestStatus": "CLOSED"})
            for target in targets:
                rows.append(process(target, ctx, run_dir, clones, log=log))
        for handler in log.handlers:
            handler.flush()
        log.handlers.clear()
        good, broken = rows
        self.assertEqual(good["error"], "")
        self.assertTrue(broken["error"])
        for row in rows:
            self.assertEqual((row["org"], row["project_name"]), (f"codecommit-{REGION}", f"codecommit-{REGION}"))
        self.assertEqual(good["host"], f"git-codecommit.{REGION}.amazonaws.com")
        self.assertEqual(good["repo"], "widgets")
        # the identity is still account-unique: the key is the hash of <account>/<repo> on the regional host
        self.assertEqual(good["source_key"], repo_id.source_key(f"{ACCT}/widgets", cc.codecommit_host(REGION)))
        self.assertNotEqual(good["source_key"], repo_id.source_key(f"999999999999/widgets", cc.codecommit_host(REGION)))

        ex.write_json(run_dir / "repos.json", ex.serialize_targets(targets))
        checkpoint = ex.JobCheckpoint.load_or_create(run_dir, total=2)
        checkpoint.replace_rows(rows)
        summary_xlsx.write_workbook(run_dir / "summary.csv")
        zip_path = ex.zip_run_dir(run_dir)
        unzipped = self.work / "unzipped"
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(unzipped)

        forbidden = (ACCT, ARN, KMS_ARN, DESCRIPTION, "cloneUrlHttp", "cloneUrlSsh", "kmsKeyId", "repositoryId", "accountId",
                     "id-widgets", f"arn:aws:codecommit:{REGION}", KEY_ID, SECRET, SESSION, self.MARKER)
        seen: set[str] = set()
        for path in [*run_dir.rglob("*"), *unzipped.rglob("*")]:
            if not path.is_file() or path.name.endswith(".gz") or "clones" in path.parts:
                continue
            blobs = [path.read_text(errors="ignore")]
            if path.suffix == ".xlsx":
                with zipfile.ZipFile(path) as xz:
                    blobs += [xz.read(n).decode("utf-8", "ignore") for n in xz.namelist()]
            for body in blobs:
                seen.add(path.name)
                for bad in forbidden:
                    self.assertNotIn(bad, body, f"{bad[:12]} leaked into {path.name}")
        for needed in ("repo.json", "repos.json", "merged_prs.json", "summary.csv", "summary.xlsx", "extract.log"):
            self.assertIn(needed, seen)
        self.assertEqual({p.name for p in (run_dir / "api").iterdir()}, {"widgets", "broken"})
        self.assertIn("codecommit-us-east-1", (run_dir / "summary.csv").read_text())


class PrecheckTests(unittest.TestCase):
    def test_profile_without_aws_dir_is_refused_with_docker_advice(self):
        with tempfile.TemporaryDirectory() as home:
            msg = ui.codecommit_precheck_error(pasted_key=False, have_tokens_file=False,
                                               environ={"AWS_PROFILE": "work"}, home=Path(home))
        self.assertIn("AWS_PROFILE", msg)
        self.assertIn("docker-compose.yml", msg)
        self.assertIn("export-credentials", msg)

    def test_profile_with_a_visible_aws_dir_proceeds(self):
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / ".aws").mkdir()
            (Path(home) / ".aws" / "credentials").write_text("[work]\n")
            self.assertEqual(ui.codecommit_precheck_error(pasted_key=False, have_tokens_file=False,
                                                          environ={"AWS_PROFILE": "work"}, home=Path(home)), "")
            self.assertEqual(ui.codecommit_precheck_error(pasted_key=False, have_tokens_file=False,
                                                          environ={"AWS_PROFILE": "work", "AWS_SHARED_CREDENTIALS_FILE": str(Path(home) / ".aws" / "credentials")},
                                                          home=Path("/nonexistent")), "")

    def test_an_empty_mounted_aws_dir_is_not_enough(self):
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / ".aws").mkdir()  # what docker creates for a missing host directory
            self.assertTrue(ui.codecommit_precheck_error(pasted_key=False, have_tokens_file=False,
                                                         environ={"AWS_PROFILE": "work"}, home=Path(home)))

    def test_roles_keys_and_unknowns_are_never_refused(self):
        for env in (
            {}, {"AWS_ACCESS_KEY_ID": KEY_ID}, {"AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/v2/credentials/x"},
            {"AWS_WEB_IDENTITY_TOKEN_FILE": "/var/run/token", "AWS_ROLE_ARN": "arn:aws:iam::1:role/x"},
            {"AWS_PROFILE": "p", "AWS_ACCESS_KEY_ID": KEY_ID},
        ):
            self.assertEqual(ui.codecommit_precheck_error(pasted_key=False, have_tokens_file=False, environ=env, home=Path("/nonexistent")), "", env)
        self.assertEqual(ui.codecommit_precheck_error(pasted_key=True, have_tokens_file=False, environ={"AWS_PROFILE": "p"}, home=Path("/x")), "")
        self.assertEqual(ui.codecommit_precheck_error(pasted_key=False, have_tokens_file=True, environ={"AWS_PROFILE": "p"}, home=Path("/x")), "")


class StartHandlerTests(unittest.TestCase):
    """POST /start for CodeCommit: pasted keys reach the child by environment only, never by argv."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.started: list[tuple[list[str], dict[str, str]]] = []
        ex._KNOWN_SECRETS.clear()
        self.addCleanup(ex._KNOWN_SECRETS.clear)
        env = _clear_aws_env()
        self.addCleanup(env.stop)
        os.environ["DEFAULT_TOKENS_FILE"] = str(self.tmp / "none")
        for patch in (
            mock.patch.object(ui, "run_extraction", side_effect=lambda cmd, env=None: self.started.append((list(cmd), dict(env or {})))),
            mock.patch.object(ui, "persist_state"),
            mock.patch.object(ui, "SUPPORT_LOG_DIR", self.tmp),
            mock.patch.object(ui, "UI_LOG_PATH", self.tmp / "ui.log"),
            mock.patch.object(ui, "DEFAULT_OUTPUT", self.tmp / "out"),
            mock.patch.dict(ui.STATE, {"running": False}),
            mock.patch.object(Path, "home", return_value=self.tmp / "home"),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.server = ui.LocalHTTPServer(("127.0.0.1", 0), ui.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def post(self, **fields):
        body = urllib.parse.urlencode({"csrf_token": ui.CSRF_TOKEN, "mode": "hosted", "hosted_platform": "codecommit", **fields}).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{self.server.server_port}/start", data=body, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode()

    def test_pasted_keys_go_to_env_overrides_not_argv(self):
        status, _ = self.post(aws_access_key_id=KEY_ID, aws_secret_access_key=SECRET, aws_session_token=SESSION, aws_region=REGION)
        self.assertEqual(status, 200)
        command, env = self.started[0]
        self.assertEqual(env["EXTRACT_AWS_ACCESS_KEY_ID"], KEY_ID)
        self.assertEqual(env["EXTRACT_AWS_SECRET_ACCESS_KEY"], SECRET)
        self.assertEqual(env["EXTRACT_AWS_SESSION_TOKEN"], SESSION)
        joined = " ".join(command)
        for secret in SECRETS:
            self.assertNotIn(secret, joined)
        self.assertEqual(command[command.index("--codecommit-region") + 1], REGION)
        self.assertIn("--codecommit-all", command)
        self.assertNotIn(SECRET, ex.redact_secrets(SECRET))  # registered by value in the UI process

    def test_selected_repositories_are_passed_by_name(self):
        status, _ = self.post(aws_access_key_id=KEY_ID, aws_secret_access_key=SECRET, aws_region=REGION,
                              manual_repos="widgets\nledger")
        self.assertEqual(status, 200)
        command, _env = self.started[0]
        picked = [command[i + 1] for i, part in enumerate(command) if part == "--codecommit-repo"]
        self.assertEqual(sorted(picked), ["ledger", "widgets"])
        self.assertNotIn("--codecommit-all", command)
        self.assertFalse(any(ACCT in part for part in command))

    def test_profile_without_aws_dir_is_a_400_and_nothing_starts(self):
        with mock.patch.dict(os.environ, {"AWS_PROFILE": "work"}):
            status, body = self.post(aws_region=REGION)
        self.assertEqual(status, 400)
        self.assertIn("AWS_PROFILE", body)
        self.assertEqual(self.started, [])

    def test_no_hint_at_all_proceeds_so_an_instance_role_can_work(self):
        status, _ = self.post(aws_region=REGION)
        self.assertEqual(status, 200)
        self.assertEqual(self.started[0][1], {})


class PickerAndFilterTests(unittest.TestCase):
    def test_picker_ids_are_repository_names(self):
        client = _client()
        with Stubber(client) as st, mock.patch.object(ex, "build_codecommit_client", return_value=client):
            st.add_response("list_repositories", {"repositories": [{"repositoryName": "widgets"}]}, {})
            st.add_response("batch_get_repositories", {"repositories": [_repo("widgets")]}, {"repositoryNames": ["widgets"]})
            items = ex.list_codecommit_repos_for_region(_creds())
        self.assertEqual(items, [{"id": "widgets", "name": "widgets", "archived": False}])

    def test_repo_filter_accepts_names_and_old_account_slash_names(self):
        client = _client()
        args = argparse.Namespace(
            github_org=[], github_repo=[], github_accessible=False, gitlab_group=[], gitlab_repo=[],
            gitlab_accessible=False, bitbucket_workspace=[], bitbucket_repo=[], azure_devops_org=[],
            azure_devops_project=[], azure_devops_repo=[], azure_devops_host="dev.azure.com",
            azure_devops_token_name="azure_devops_token", github_host="github.com", gitlab_host="gitlab.com",
            codecommit_all=True, codecommit_repo=[f"{ACCT}/ledger"],
        )
        with Stubber(client) as st:
            st.add_response("list_repositories", {"repositories": [{"repositoryName": "widgets"}, {"repositoryName": "ledger"}]}, {})
            st.add_response("batch_get_repositories", {"repositories": [_repo("widgets"), _repo("ledger")]},
                            {"repositoryNames": ["widgets", "ledger"]})
            targets = ex.build_targets(args, {}, "g", "l", codecommit_ctx=_ctx(client))
        self.assertEqual([t.full_name for t in targets], ["ledger"])

    def test_single_repo_with_a_dot_name_exits_cleanly(self):
        args = argparse.Namespace(
            github_org=[], github_repo=[], github_accessible=False, gitlab_group=[], gitlab_repo=[],
            gitlab_accessible=False, bitbucket_workspace=[], bitbucket_repo=[], azure_devops_org=[],
            azure_devops_project=[], azure_devops_repo=[], azure_devops_host="dev.azure.com",
            azure_devops_token_name="azure_devops_token", github_host="github.com", gitlab_host="gitlab.com",
            codecommit_all=False, codecommit_repo=[".."],
        )
        with self.assertRaises(SystemExit) as ctx:
            ex.build_targets(args, {}, "g", "l", codecommit_ctx=_ctx(MockNoCall()))
        self.assertIn("Refusing", str(ctx.exception))


class ResumeTests(unittest.TestCase):
    def test_resumed_targets_keep_region_and_name_only_metadata(self):
        meta = cc._meta(_repo("widgets"), REGION)
        target = ex.RepoTarget("codecommit", f"codecommit-{REGION}", "widgets", meta)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "repos.json"
            path.write_text(json.dumps(ex.serialize_targets([target])))
            self.assertNotIn(ACCT, path.read_text())
            loaded = ex.load_targets_from_repos_json(path)
        self.assertEqual((loaded[0].org, loaded[0].full_name, loaded[0].meta["region"]), (f"codecommit-{REGION}", "widgets", REGION))
        self.assertEqual(ex._id_platform_host(loaded[0], "github.com", "gitlab.com"), ("codecommit", f"git-codecommit.{REGION}.amazonaws.com"))
        self.assertEqual(ex.target_row_key(loaded[0]), f"codecommit-{REGION}/widgets")


if __name__ == "__main__":
    unittest.main()
