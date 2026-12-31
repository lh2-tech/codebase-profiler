#!/usr/bin/env python3
"""Azure DevOps as a hosted git platform. All HTTP is mocked: no real organisation is contacted."""

from __future__ import annotations

import argparse
import base64
import io
import json
import logging
import os
import shutil
import subprocess
import tempfile
import unittest
import urllib.error
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import count_merged_prs as cm
import extract_org_raw_data as ex
import extract_ui as ui
import repo_id
import summary_xlsx

PAT = "ZZ_AZ_PAT_SECRET_1234"
ORG = "contoso"


def repo(name, project="Web", *, default="refs/heads/main", disabled=False, size=2048, rid=None):
    meta = {"id": rid or f"id-{name}", "name": name, "project": {"name": project}, "size": size, "isDisabled": disabled}
    if default is not None:
        meta["defaultBranch"] = default
    return meta


def pr(n, status="completed", who="Dev One"):
    return {"pullRequestId": n, "status": status, "createdBy": {"displayName": who, "uniqueName": f"{who}@x"}}


class FakeHttp:
    """Stand-in for http_get_json: answers by URL substring and records every call."""

    def __init__(self, routes):
        self.routes = routes
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, url, headers, **kwargs):
        self.calls.append((url, headers))
        for needle, answer in self.routes:
            if needle in url:
                return answer(url) if callable(answer) else answer
        raise AssertionError(f"unexpected URL {url}")


class HeadersAndUrlsTests(unittest.TestCase):
    def test_basic_auth_header_is_base64_of_colon_pat(self):
        headers = ex.azure_devops_headers(PAT)
        self.assertEqual(headers["Authorization"], "Basic " + base64.b64encode(f":{PAT}".encode()).decode())
        self.assertEqual(base64.b64decode(headers["Authorization"][6:]).decode(), f":{PAT}")

    def test_collection_url_defaults_to_dev_azure_com_and_encodes_names(self):
        self.assertEqual(ex.azure_devops_base("dev.azure.com", ORG), "https://dev.azure.com/contoso")
        self.assertEqual(
            ex.azure_devops_base("tfs.corp.example.com:8080", "My Org", "My Project"),
            "https://tfs.corp.example.com:8080/My%20Org/My%20Project",
        )
        self.assertEqual(ex.azure_devops_base("http://tfs.local", "o"), "http://tfs.local/o")

    def test_clone_url_encodes_spaces_and_embeds_the_pat_as_password(self):
        url = ex.azure_devops_clone_url("contoso/My Project/my repo", PAT)
        self.assertEqual(url, f"https://azure-devops:{PAT}@dev.azure.com/contoso/My%20Project/_git/my%20repo")
        self.assertEqual(
            ex.azure_devops_remote_url("contoso/My Project/my repo"),
            "https://dev.azure.com/contoso/My%20Project/_git/my%20repo",
        )
        self.assertTrue(ex.azure_devops_clone_url("o/p/r", PAT, "http://tfs.local:8080").startswith("http://azure-devops:"))

    def test_default_branch_strips_refs_heads(self):
        self.assertEqual(ex.azure_devops_default_branch({"defaultBranch": "refs/heads/release/1.0"}), "release/1.0")
        self.assertEqual(ex.azure_devops_default_branch({}), "")


class ListReposTests(unittest.TestCase):
    def test_org_listing_follows_continuation_token_header(self):
        def answer(url):
            if "continuationToken=tok%2F1" in url:
                return {"value": [repo("c", "Mobile")]}, {}
            return {"value": [repo("a"), repo("b")]}, {"X-MS-ContinuationToken": "tok/1"}

        fake = FakeHttp([("/_apis/git/repositories", answer)])
        with mock.patch.object(ex, "http_get_json", fake):
            repos = ex.list_azure_devops_repo_objects(PAT, ORG)
        self.assertEqual([r["full_name"] for r in repos], ["contoso/Web/a", "contoso/Web/b", "contoso/Mobile/c"])
        self.assertEqual(len(fake.calls), 2)
        self.assertTrue(fake.calls[0][0].startswith("https://dev.azure.com/contoso/_apis/git/repositories?api-version=7.1"))
        self.assertNotIn("continuationToken", fake.calls[0][0])
        self.assertEqual(fake.calls[0][1]["Authorization"], ex.azure_devops_headers(PAT)["Authorization"])

    def test_project_listing_uses_the_project_path(self):
        fake = FakeHttp([("/_apis/git/repositories", ({"value": [repo("a", "My Project")]}, {}))])
        with mock.patch.object(ex, "http_get_json", fake):
            ex.list_azure_devops_repo_objects(PAT, ORG, project="My Project")
        self.assertTrue(fake.calls[0][0].startswith("https://dev.azure.com/contoso/My%20Project/_apis/git/repositories?"))

    def test_disabled_repos_are_skipped_and_empty_repos_are_kept(self):
        listing = {"value": [repo("live"), repo("off", disabled=True), repo("empty", default=None, size=0)]}
        with mock.patch.object(ex, "http_get_json", FakeHttp([("_apis", (listing, {}))])):
            repos = ex.list_azure_devops_repo_objects(PAT, ORG)
        self.assertEqual([r["name"] for r in repos], ["live", "empty"])
        self.assertEqual(ex.azure_devops_default_branch(repos[1]), "")

    def test_nothing_enabled_is_an_error(self):
        with mock.patch.object(ex, "http_get_json", FakeHttp([("_apis", ({"value": [repo("off", disabled=True)]}, {}))])):
            with self.assertRaisesRegex(RuntimeError, "No Azure DevOps repositories found"):
                ex.list_azure_devops_repo_objects(PAT, ORG)

    def test_single_repo_path_encodes_names(self):
        fake = FakeHttp([("_apis/git/repositories/", (repo("my repo", "My Project"), {}))])
        with mock.patch.object(ex, "http_get_json", fake):
            meta = ex.fetch_azure_devops_repo(PAT, ORG, "My Project", "my repo")
        self.assertEqual(meta["full_name"], "contoso/My Project/my repo")
        self.assertIn("/contoso/My%20Project/_apis/git/repositories/my%20repo?api-version=7.1", fake.calls[0][0])

    def test_single_disabled_repo_is_refused(self):
        with mock.patch.object(ex, "http_get_json", FakeHttp([("_apis", (repo("x", disabled=True), {}))])):
            with self.assertRaisesRegex(RuntimeError, "disabled"):
                ex.fetch_azure_devops_repo(PAT, ORG, "Web", "x")


class MergedPrTests(unittest.TestCase):
    def test_top_skip_paging_until_a_short_page(self):
        pages = {0: [pr(i) for i in range(100)], 100: [pr(i) for i in range(100, 200)], 200: [pr(i) for i in range(200, 230)]}

        def answer(url):
            skip = int(url.split("$skip=")[1].split("&")[0])
            return {"value": pages[skip]}, {}

        fake = FakeHttp([("/pullrequests", answer)])
        with mock.patch.object(ex, "http_get_json", fake):
            prs = ex.fetch_azure_devops_merged_prs(PAT, ORG, "My Project", "rid-1")
        self.assertEqual(len(prs), 230)
        self.assertEqual(len(fake.calls), 3)
        first = fake.calls[0][0]
        self.assertIn("/contoso/My%20Project/_apis/git/repositories/rid-1/pullrequests?", first)
        self.assertIn("searchCriteria.status=completed", first)
        self.assertIn("$top=100&$skip=0", first)
        self.assertIn("api-version=7.1", first)

    def test_exact_full_page_asks_for_one_more(self):
        calls = [{"value": [pr(i) for i in range(100)]}, {"value": []}]
        fake = FakeHttp([("/pullrequests", lambda url: (calls.pop(0), {}))])
        with mock.patch.object(ex, "http_get_json", fake):
            self.assertEqual(len(ex.fetch_azure_devops_merged_prs(PAT, ORG, "Web", "r")), 100)
        self.assertEqual(len(fake.calls), 2)

    def test_only_completed_prs_count_and_records_match_the_bitbucket_shape(self):
        listing = {"value": [pr(1), pr(2, "abandoned"), pr(3, "active"), pr(4, who="build-bot")]}
        with mock.patch.object(ex, "http_get_json", FakeHttp([("/pullrequests", (listing, {}))])):
            prs = ex.fetch_azure_devops_merged_prs(PAT, ORG, "Web", "r")
        self.assertEqual([p["pullRequestId"] for p in prs], [1, 4])
        self.assertEqual([p["id"] for p in prs], [1, 4])
        self.assertEqual([p["author_is_bot"] for p in prs], [False, True])
        fields, tiers = ex.pr_tier_metrics("azure-devops", prs)
        self.assertEqual([t["number"] for t in tiers], [1, 4])
        self.assertTrue(all(t["tier"] is None for t in tiers))  # tiers stay blank, as on Bitbucket
        self.assertEqual(fields["pr_tiers_classified"], "")


class ThrottleTests(unittest.TestCase):
    def test_429_with_retry_after_is_retried_through_the_shared_helper(self):
        err = urllib.error.HTTPError("https://dev.azure.com/x", 429, "Too Many", {"Retry-After": "7"}, io.BytesIO(b"slow down"))
        ok = mock.MagicMock()
        ok.__enter__.return_value = ok
        ok.read.return_value = json.dumps({"value": []}).encode()
        ok.headers.items.return_value = []
        waits = []
        with mock.patch("urllib.request.urlopen", side_effect=[err, ok]), \
                mock.patch.object(cm.time, "sleep", side_effect=waits.append), \
                mock.patch.object(cm, "_GITHUB_RATE_LIMIT_RESUME_AT", 0.0):
            data, _ = cm.http_get_json("https://dev.azure.com/contoso/_apis/git/repositories", ex.azure_devops_headers(PAT))
        self.assertEqual(data, {"value": []})
        self.assertEqual(waits[0], 7.0)  # Retry-After honoured (the cooldown gate may add a ~0 s residual wait)
        self.assertLess(max(waits[1:], default=0), 7.0 + 0.001)

    def test_503_with_retry_after_backs_off(self):
        err = urllib.error.HTTPError("https://dev.azure.com/x", 503, "Unavailable", {"Retry-After": "3"}, io.BytesIO(b""))
        ok = mock.MagicMock()
        ok.__enter__.return_value = ok
        ok.read.return_value = b"{}"
        ok.headers.items.return_value = []
        waits = []
        with mock.patch("urllib.request.urlopen", side_effect=[err, ok]), mock.patch.object(cm.time, "sleep", side_effect=waits.append):
            cm.http_get_json("https://dev.azure.com/contoso/_apis/x", {})
        self.assertEqual(waits, [3.0])


class BuildTargetsTests(unittest.TestCase):
    def _args(self, **kw):
        base = dict(
            github_org=[], github_repo=[], github_accessible=False, gitlab_group=[], gitlab_repo=[],
            gitlab_accessible=False, bitbucket_workspace=[], bitbucket_repo=[], azure_devops_org=[],
            azure_devops_project=[], azure_devops_repo=[], azure_devops_host="dev.azure.com",
            azure_devops_token_name="azure_devops_token", github_host="github.com", gitlab_host="gitlab.com",
        )
        base.update(kw)
        return argparse.Namespace(**base)

    def test_org_targets_cover_all_projects_and_filter_by_repo(self):
        listing = {"value": [repo("api", "Web"), repo("app", "Mobile")]}
        with mock.patch.object(ex, "http_get_json", FakeHttp([("_apis", (listing, {}))])):
            targets = ex.build_targets(
                self._args(azure_devops_org=[ORG]), {"azure_devops_token": PAT}, "gh", "gl"
            )
            self.assertEqual([t.full_name for t in targets], ["contoso/Web/api", "contoso/Mobile/app"])
            self.assertEqual({t.platform for t in targets}, {"azure-devops"})
            self.assertEqual([ex.target_subgroup(t) for t in targets], ["Web", "Mobile"])
            self.assertEqual([ex.target_row_key(t) for t in targets], ["contoso/Web/api", "contoso/Mobile/app"])
            picked = ex.build_targets(
                self._args(azure_devops_org=[ORG], azure_devops_repo=["contoso/Mobile/app"]),
                {"azure_devops_token": PAT}, "gh", "gl",
            )
        self.assertEqual([t.full_name for t in picked], ["contoso/Mobile/app"])

    def test_repo_only_fetches_each_repo(self):
        fake = FakeHttp([("_apis/git/repositories/", (repo("my repo", "My Project"), {}))])
        with mock.patch.object(ex, "http_get_json", fake):
            targets = ex.build_targets(
                self._args(azure_devops_repo=["contoso/My Project/my repo"]), {"azure_devops_token": PAT}, "gh", "gl"
            )
        self.assertEqual([(t.org, t.full_name) for t in targets], [("contoso", "contoso/My Project/my repo")])

    def test_repo_needs_three_parts_and_a_token(self):
        with self.assertRaises(SystemExit):
            ex.build_targets(self._args(azure_devops_repo=["contoso/repo"]), {"azure_devops_token": PAT}, "gh", "gl")
        with self.assertRaises(SystemExit):
            ex.build_targets(self._args(azure_devops_org=[ORG]), {}, "gh", "gl")


class IdentityTests(unittest.TestCase):
    def _target(self):
        return ex.RepoTarget(platform="azure-devops", org=ORG, full_name="contoso/Web/api", meta={})

    def test_platform_and_host(self):
        self.assertEqual(ex._id_platform_host(self._target(), "github.com", "gitlab.com"), ("azure-devops", "dev.azure.com"))
        self.assertEqual(
            ex._id_platform_host(self._target(), "github.com", "gitlab.com", "https://TFS.corp.example.com/"),
            ("azure-devops", "tfs.corp.example.com"),
        )
        self.assertEqual(ex._id_platform_host(
            ex.RepoTarget(platform="bitbucket", org="w", full_name="w/r", meta={}), "github.com", "gitlab.com"
        ), ("bitbucket", "bitbucket.org"))

    def test_source_key_keeps_all_three_segments(self):
        remote = "https://dev.azure.com/contoso/Web/api"
        self.assertEqual(repo_id.normalize_source(remote), ("dev.azure.com", "contoso/web/api"))
        other = repo_id.source_key("https://dev.azure.com/contoso/Mobile/api")
        self.assertNotEqual(repo_id.source_key(remote), other)  # same repo name in two projects stays distinct


class RedactionTests(unittest.TestCase):
    def test_clone_credentials_are_masked_in_logs_and_text(self):
        url = ex.azure_devops_clone_url("contoso/My Project/api", PAT)
        for text in (f"fatal: unable to access '{url}': 401", f"git clone {url}"):
            self.assertNotIn(PAT, ex.redact_secrets(text))
            self.assertNotIn(PAT, ex.redact_secrets(ex.CLONE_CREDENTIAL_RE.sub(r"\1***:***@", text)))
        buf = io.StringIO()
        handler = logging.StreamHandler(buf)
        handler.setFormatter(ex.RedactingFormatter("%(message)s"))
        log = logging.getLogger("azure-leak-test")
        log.handlers[:] = [handler]
        log.propagate = False
        log.error("clone failed for %s", url)
        self.assertNotIn(PAT, buf.getvalue())
        auth = ex.azure_devops_headers(PAT)["Authorization"]
        log.error("headers Authorization: %s", auth)
        self.assertNotIn(auth.split()[1], buf.getvalue())

    def test_failed_clone_error_never_carries_the_pat(self):
        url = ex.azure_devops_clone_url("contoso/Web/api", PAT)
        run = mock.Mock(return_value=SimpleNamespace(returncode=128, stdout="", stderr=f"fatal: could not read from '{url}'"))
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(ex, "_run_clone_process", run), mock.patch.object(ex.time, "sleep"):
            with self.assertRaises(RuntimeError) as ctx:
                ex.clone_repo(url, Path(tmp) / "d", timeout=30, retries=0, extended_timeout=0)
        self.assertNotIn(PAT, str(ctx.exception))
        self.assertNotIn(PAT, ex.redact_secrets(str(ctx.exception)))


class ProcessRepoTests(unittest.TestCase):
    """Run an Azure repo through process_repo with HTTP and clone mocked; the PAT and file contents must not reach
    any file of the run folder, the zip or the xlsx."""

    MARKER = "ZZ_FILE_CONTENT_MARKER"

    def _fake_clone(self, url, dest, **kwargs):
        self.clone_urls.append(url)
        dest.mkdir(parents=True)
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
        (dest / "app.py").write_text(f"{self.MARKER} = 1\n")
        for cmd in (["git", "init", "-q", "-b", "main"], ["git", "add", "."], ["git", "commit", "-qm", "init"]):
            subprocess.run(cmd, cwd=dest, env=env, check=True, capture_output=True)

    @unittest.skipUnless(shutil.which("git"), "git needed")
    def test_row_columns_and_no_pat_in_any_output(self):
        self.clone_urls = []
        work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, work, True)
        run_dir = work / "run"
        run_dir.mkdir()
        meta = repo("api", "My Project", size=4096, rid="rid-9")
        meta["full_name"] = "contoso/My Project/api"
        target = ex.RepoTarget(platform="azure-devops", org=ORG, full_name=meta["full_name"], meta=meta)
        fake = FakeHttp([("/pullrequests", ({"value": [pr(1), pr(2, "abandoned"), pr(3)]}, {}))])
        logbuf = io.StringIO()
        handler = logging.StreamHandler(logbuf)
        handler.setFormatter(ex.RedactingFormatter("%(message)s"))
        log = logging.getLogger("azure-process-test")
        log.handlers[:] = [handler]
        log.propagate = False
        log.setLevel(logging.DEBUG)
        with mock.patch.object(ex, "http_get_json", fake), \
                mock.patch.object(ex, "clone_repo", side_effect=self._fake_clone), \
                mock.patch.object(ex, "run_scc", return_value={"loc": 1, "by_language": {"Python": 1}}):
            row = ex.process_repo(
                target, tokens={"azure_devops_token": PAT}, github_token_name="g", gitlab_token_name="l",
                github_token_fn=None, llm_config=None, run_dir=run_dir, clones_dir=work / "clones",
                github_host="github.com", gitlab_host="gitlab.com", log=log,
            )
        self.assertEqual(row["error"], "")
        self.assertEqual(self.clone_urls, [f"https://azure-devops:{PAT}@dev.azure.com/contoso/My%20Project/_git/api"])
        self.assertEqual(row["merged_prs"], 2)
        self.assertEqual(row["local_merges"], "")
        self.assertEqual((row["platform"], row["host"]), ("azure-devops", "dev.azure.com"))
        self.assertTrue(row["source_key"].startswith("s1-"))
        self.assertTrue(row["repo_uid"].startswith("r1-"))
        self.assertEqual(row["default_branch"], "main")
        self.assertEqual(row["subgroup"], "My Project")
        self.assertEqual(row["size_kb"], 4)
        self.assertEqual(row["primary_language"], "Python")
        self.assertEqual(row["languages_breakdown"], "Python:100.0%")
        self.assertEqual(row["contributor_count"], 1)
        self.assertEqual(row["pr_simple_pct"], "")
        self.assertIn("pullrequests?searchCriteria.status=completed", fake.calls[0][0])

        (run_dir / "repos.json").write_text(json.dumps([{"full_name": target.full_name}]))
        (run_dir / "summary.csv").write_text("org,repo,loc\no,r,1\n")
        summary_xlsx.write_workbook(run_dir / "summary.csv")
        zip_path = ex.zip_run_dir(run_dir)
        unzipped = work / "unzipped"
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(unzipped)
        secrets = (PAT, base64.b64encode(f":{PAT}".encode()).decode())
        seen = 0
        for path in [*run_dir.rglob("*"), *unzipped.rglob("*")]:
            if not path.is_file() or path.name.endswith(".gz") or "clones" in path.parts:
                continue
            blobs = [path.read_text(errors="ignore")]
            if path.suffix == ".xlsx":
                with zipfile.ZipFile(path) as xz:
                    blobs += [xz.read(n).decode("utf-8", "ignore") for n in xz.namelist()]
            for body in blobs:
                seen += 1
                for secret in (*secrets, self.MARKER):
                    self.assertNotIn(secret, body, f"{secret[:8]} leaked into {path.name}")
        self.assertGreater(seen, 5)
        for secret in secrets:
            self.assertNotIn(secret, logbuf.getvalue())

    def test_a_clone_failure_is_recorded_without_the_pat(self):
        work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, work, True)
        run_dir = work / "run"
        run_dir.mkdir()
        meta = repo("api", "Web", default=None, size=0)
        meta["full_name"] = "contoso/Web/api"
        target = ex.RepoTarget(platform="azure-devops", org=ORG, full_name=meta["full_name"], meta=meta)
        url = ex.azure_devops_clone_url(meta["full_name"], PAT)
        run = mock.Mock(return_value=SimpleNamespace(returncode=128, stdout="", stderr=f"fatal: unable to access '{url}': 401"))
        with mock.patch.object(ex, "http_get_json", FakeHttp([("/pullrequests", ({"value": []}, {}))])), \
                mock.patch.object(ex, "_run_clone_process", run), mock.patch.object(ex.time, "sleep"):
            row = ex.process_repo(
                target, tokens={"azure_devops_token": PAT}, github_token_name="g", gitlab_token_name="l",
                github_token_fn=None, llm_config=None, run_dir=run_dir, clones_dir=work / "clones",
                github_host="github.com", gitlab_host="gitlab.com", log=logging.getLogger("t"), clone_retries=0,
            )
        self.assertTrue(row["error"])
        self.assertNotIn(PAT, row["error"])
        self.assertEqual(row["default_branch"], "")
        self.assertEqual(row["merged_prs"], 0)
        for path in run_dir.rglob("*"):
            if path.is_file() and not path.name.endswith(".gz"):
                self.assertNotIn(PAT, path.read_text(errors="ignore"), path.name)


class UiTests(unittest.TestCase):
    def test_pasted_pat_wins_and_is_never_in_form_settings(self):
        fields = {"azure_devops_token": [f" {PAT} "], "azure_devops_org": [ORG], "hosted_platform": ["azure-devops"]}
        self.assertEqual(ui.read_token_from_fields(fields, "azure-devops"), PAT)
        settings = ui.extract_form_settings(fields)
        self.assertEqual((settings["azure_devops_org"], settings["azure_devops_token_name"]), (ORG, "azure_devops_token"))
        self.assertNotIn(PAT, json.dumps(settings))
        self.assertNotIn("azure_devops_token", ui.safe_form_settings_for_logs({"azure_devops_token": PAT, "x": 1}))

    def test_token_file_fallback_uses_the_key_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tokens"
            path.write_text(f"my_az_key={PAT}\n")
            with mock.patch.object(ui, "default_tokens_file", return_value=str(path)):
                self.assertEqual(ui.read_azure_devops_token({"azure_devops_token_name": ["my_az_key"]}), PAT)
                with self.assertRaisesRegex(ValueError, "Missing"):
                    ui.read_azure_devops_token({"azure_devops_token_name": ["nope"]})

    def test_host_is_validated_before_it_can_receive_the_pat(self):
        self.assertEqual(ui.normalize_azure_devops_host(""), "")
        self.assertEqual(ui.normalize_azure_devops_host("tfs.corp.example.com"), "tfs.corp.example.com")
        with self.assertRaises(ValueError):
            ui.normalize_azure_devops_host("evil.example.com/x@y")

    def test_repo_listing_for_the_picker(self):
        listing = {"value": [repo("api", "Web"), repo("app", "Mobile")]}
        with mock.patch.object(ex, "http_get_json", FakeHttp([("_apis", (listing, {}))])):
            items = ex.list_azure_devops_repos_for_org(PAT, ORG)
        self.assertEqual([i["id"] for i in items], ["contoso/Web/api", "contoso/Mobile/app"])


def _json_response(body: bytes, status: int = 200):
    resp = mock.MagicMock()
    resp.__enter__.return_value = resp
    resp.status = status
    resp.read.return_value = body
    resp.headers.items.return_value = []
    return resp


class SecretMaskingTests(unittest.TestCase):
    def setUp(self):
        ex._KNOWN_SECRETS.clear()
        self.addCleanup(ex._KNOWN_SECRETS.clear)

    def test_bare_pat_and_base64_form_pass_through_until_registered(self):
        b64 = base64.b64encode(f":{PAT}".encode()).decode()
        self.assertIn(PAT, ex.redact_secrets(f"saw {PAT}"))  # the gap this fixes: no shape to recognise
        ex.register_azure_devops_pat(PAT)
        for text in (f"saw {PAT} here", f"saw {b64} here", f"x?t={PAT.replace('_', '%5F')}"):
            masked = ex.redact_secrets(text)
            self.assertNotIn(PAT, masked)
            self.assertNotIn(b64, masked)
        self.assertNotIn(urllib_quote(PAT), ex.redact_secrets(f"url {urllib_quote(PAT)}"))

    def test_user_pat_base64_of_the_clone_form_is_masked_too(self):
        ex.register_azure_devops_pat(PAT)
        both = base64.b64encode(f"{ex.AZURE_DEVOPS_CLONE_USER}:{PAT}".encode()).decode()
        self.assertNotIn(both, ex.redact_secrets(f"Authorization-ish {both}"))

    def test_log_line_masks_registered_pat(self):
        ex.register_azure_devops_pat(PAT)
        buf = io.StringIO()
        handler = logging.StreamHandler(buf)
        handler.setFormatter(ex.RedactingFormatter("%(message)s"))
        log = logging.getLogger("azure-by-value-test")
        log.handlers[:] = [handler]
        log.propagate = False
        b64 = base64.b64encode(f":{PAT}".encode()).decode()
        log.error("boom token=%s header=%s", PAT, b64)
        self.assertNotIn(PAT, buf.getvalue())
        self.assertNotIn(b64, buf.getvalue())

    def test_ui_registers_a_pasted_and_a_file_pat(self):
        ui.read_azure_devops_token({"azure_devops_token": [PAT]})
        self.assertNotIn(PAT, ex.redact_secrets(PAT))
        ex._KNOWN_SECRETS.clear()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tokens"
            path.write_text(f"azure_devops_token={PAT}\n")
            with mock.patch.object(ui, "default_tokens_file", return_value=str(path)):
                ui.read_azure_devops_token({})
        self.assertNotIn(PAT, ex.redact_secrets(PAT))

    def test_clone_all_repos_log_masks_the_pat(self):
        import clone_all_repos as cl
        ex.register_azure_devops_pat(PAT)
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            cl.log(f"  FAIL x: {PAT}")
        self.assertNotIn(PAT, buf.getvalue())


def urllib_quote(value: str) -> str:
    import urllib.parse
    return urllib.parse.quote(value, safe="")


class SignInPageTests(unittest.TestCase):
    HTML = b"<html><head><title>Sign In</title></head><body>Sign in to your account</body></html>"

    def test_header_suppresses_the_sign_in_redirect(self):
        self.assertEqual(ex.azure_devops_headers(PAT)["X-TFS-FedAuthRedirect"], "Suppress")
        fake = FakeHttp([("_apis", ({"value": [repo("a")]}, {}))])
        with mock.patch.object(ex, "http_get_json", fake):
            ex.list_azure_devops_repo_objects(PAT, ORG)
        self.assertEqual(fake.calls[0][1]["X-TFS-FedAuthRedirect"], "Suppress")

    def test_html_203_is_a_clear_auth_error_end_to_end(self):
        with mock.patch("urllib.request.urlopen", return_value=_json_response(self.HTML, 203)):
            with self.assertRaises(RuntimeError) as ctx:
                ex.list_azure_devops_repo_objects(PAT, ORG)
        message = str(ctx.exception)
        self.assertIn("sign-in page", message)
        self.assertIn("lacking Code (Read)", message)
        self.assertEqual(ex.classify_error(ctx.exception), "auth")
        self.assertNotIn(PAT, message)

    def test_every_api_call_turns_html_into_an_auth_error(self):
        with mock.patch("urllib.request.urlopen", return_value=_json_response(self.HTML, 200)):
            for call in (
                lambda: ex.fetch_azure_devops_repo(PAT, ORG, "Web", "api"),
                lambda: ex.fetch_azure_devops_merged_prs(PAT, ORG, "Web", "rid"),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    call()
                self.assertEqual(ex.classify_error(ctx.exception), "auth")


class OnPremHostTests(unittest.TestCase):
    def test_collection_path_validation_is_narrow(self):
        ok = cm.validate_azure_devops_host
        self.assertEqual(ok("dev.azure.com"), "dev.azure.com")
        self.assertEqual(ok("https://tfs.corp:8080/tfs/DefaultCollection/"), "https://tfs.corp:8080/tfs/DefaultCollection")
        self.assertEqual(ok("server.corp/tfs/Default_Collection-1"), "server.corp/tfs/Default_Collection-1")
        for bad in (
            "evil.com/x@y", "server/tfs?x=1", "server/tfs#frag", "server/a b", "server/../x", "server/%2e%2e",
            "server\\x", "user@server/tfs", "server/tfs/Col lection", "", "server//@x",
        ):
            with self.assertRaises(ValueError, msg=bad):
                ok(bad)
        # every other host flag keeps the strict, path-free rule
        with self.assertRaises(ValueError):
            cm.validate_host("github.corp/tfs")

    def test_urls_use_the_collection_path_and_drop_the_org_segment(self):
        host = "server.corp/tfs/DefaultCollection"
        self.assertEqual(ex.azure_devops_base(host, "label"), "https://server.corp/tfs/DefaultCollection")
        self.assertEqual(
            ex.azure_devops_base("http://server.corp:8080/tfs/Col", "label", "My Project"),
            "http://server.corp:8080/tfs/Col/My%20Project",
        )
        self.assertEqual(
            ex.azure_devops_remote_url("label/My Project/my repo", host),
            "https://server.corp/tfs/DefaultCollection/My%20Project/_git/my%20repo",
        )
        self.assertEqual(
            ex.azure_devops_clone_url("label/Web/api", PAT, "http://server.corp/tfs/Col"),
            f"http://azure-devops:{PAT}@server.corp/tfs/Col/Web/_git/api",
        )
        # dev.azure.com and a path-free on-prem host are unchanged
        self.assertEqual(ex.azure_devops_base("dev.azure.com", ORG), "https://dev.azure.com/contoso")
        self.assertEqual(ex.azure_devops_base("server.corp:8080", "Col"), "https://server.corp:8080/Col")
        self.assertEqual(ex.azure_devops_collection_label(host), "DefaultCollection")

    def test_listing_requests_hit_the_collection(self):
        fake = FakeHttp([("_apis", ({"value": [repo("a")]}, {}))])
        with mock.patch.object(ex, "http_get_json", fake):
            repos = ex.list_azure_devops_repo_objects(PAT, "DefaultCollection", "server.corp/tfs/DefaultCollection")
        self.assertTrue(fake.calls[0][0].startswith("https://server.corp/tfs/DefaultCollection/_apis/git/repositories?"))
        self.assertEqual(repos[0]["full_name"], "DefaultCollection/Web/a")

    def test_identity_keeps_the_host_bare_and_the_collection_in_the_path(self):
        target = ex.RepoTarget(platform="azure-devops", org="Col", full_name="Col/Web/api", meta={})
        self.assertEqual(
            ex._id_platform_host(target, "github.com", "gitlab.com", "http://Server.corp:8080/tfs/Col"),
            ("azure-devops", "server.corp:8080"),
        )

    def test_extractor_and_clone_all_repos_and_ui_share_the_validation(self):
        self.assertEqual(ui.normalize_azure_devops_host("server.corp/tfs/Col"), "server.corp/tfs/Col")
        with self.assertRaises(ValueError):
            ui.normalize_azure_devops_host("server.corp/tfs/x@y")
        import clone_all_repos as cl
        with mock.patch("sys.argv", ["clone_all_repos.py", "--azure-devops-host", "evil.example/x@y", "--tokens-file", "/nonexistent"]):
            with self.assertRaises(SystemExit) as ctx:
                cl.main()
        self.assertIn("invalid", str(ctx.exception))
        with mock.patch.object(cl, "list_repos_with_retry") as listing:
            with self.assertRaises(ValueError):
                cl.clone_azure_devops_org(PAT, ORG, Path("/nonexistent"), host="a/../b")
            listing.assert_not_called()


class ApiVersionTests(unittest.TestCase):
    def test_default_and_override_reach_every_call(self):
        fake = FakeHttp([("pullrequests", ({"value": []}, {})), ("/_apis/git/repositories/", (repo("a"), {})),
                         ("_apis", ({"value": [repo("a")]}, {}))])
        with mock.patch.object(ex, "http_get_json", fake):
            ex.list_azure_devops_repo_objects(PAT, ORG, api_version="6.0")
            ex.fetch_azure_devops_repo(PAT, ORG, "Web", "a", api_version="6.0")
            ex.fetch_azure_devops_merged_prs(PAT, ORG, "Web", "rid", api_version="6.0")
            ex.fetch_azure_devops_merged_prs(PAT, ORG, "Web", "rid")
        self.assertTrue(all("api-version=6.0" in c[0] for c in fake.calls[:3]))
        self.assertIn("api-version=7.1", fake.calls[3][0])

    def test_validation(self):
        for good in ("7.1", "6.0", "7.1-preview.1", "5.0"):
            self.assertEqual(ex.validate_azure_devops_api_version(good), good)
        for bad in ("", "seven", "7.1&x=1", "7.1/../", "7"):
            with self.assertRaises(ValueError):
                ex.validate_azure_devops_api_version(bad)
        self.assertEqual(ui.normalize_azure_devops_api_version(""), "")

    def test_cli_flag_exists_and_defaults_to_7_1(self):
        self.assertEqual(ex.DEFAULT_AZURE_DEVOPS_API_VERSION, "7.1")
        self.assertIn("--azure-devops-api-version", Path(ex.__file__).read_text())


class PagingCapTests(unittest.TestCase):
    def test_prs_are_deduplicated_by_pull_request_id(self):
        pages = {0: [pr(i) for i in range(100)], 100: [pr(99)] + [pr(i) for i in range(100, 199)], 200: [pr(5), pr(300)]}

        def answer(url):
            skip = int(url.split("$skip=")[1].split("&")[0])
            return {"value": pages[skip]}, {}

        with mock.patch.object(ex, "http_get_json", FakeHttp([("/pullrequests", answer)])):
            prs = ex.fetch_azure_devops_merged_prs(PAT, ORG, "Web", "rid")
        ids = [p["pullRequestId"] for p in prs]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(ids), 200)  # distinct ids: 0..198 (199) and 300
        self.assertIn(300, ids)

    def test_pr_page_cap_raises_instead_of_truncating(self):
        full = {"value": [pr(i) for i in range(100)]}
        with mock.patch.object(ex, "http_get_json", FakeHttp([("/pullrequests", (full, {}))])):
            with self.assertRaisesRegex(RuntimeError, "truncated PR count"):
                ex.fetch_azure_devops_merged_prs(PAT, ORG, "Web", "rid", max_pages=3)

    def test_repo_listing_cap_raises_instead_of_truncating(self):
        endless = ({"value": [repo("a")]}, {"x-ms-continuationtoken": "more"})
        with mock.patch.object(ex, "http_get_json", FakeHttp([("_apis", endless)])):
            with self.assertRaisesRegex(RuntimeError, "truncated list"):
                ex.list_azure_devops_repo_objects(PAT, ORG, max_pages=3)

    def test_a_listing_that_ends_exactly_at_the_cap_is_fine(self):
        calls = {"n": 0}

        def answer(url):
            calls["n"] += 1
            return {"value": [repo(f"r{calls['n']}")]}, ({"x-ms-continuationtoken": "more"} if calls["n"] < 3 else {})

        with mock.patch.object(ex, "http_get_json", FakeHttp([("_apis", answer)])):
            self.assertEqual(len(ex.list_azure_devops_repo_objects(PAT, ORG, max_pages=3)), 3)


class ResumeSettingsTests(unittest.TestCase):
    def _args(self, **kw):
        base = dict(
            github_org=[], github_repo=[], github_accessible=False, gitlab_group=[], gitlab_repo=[],
            gitlab_accessible=False, bitbucket_workspace=[], bitbucket_repo=[], azure_devops_org=[ORG],
            azure_devops_project=[], azure_devops_repo=[], azure_devops_host="server.corp/tfs/Col",
            azure_devops_api_version="6.0", azure_devops_token_name="azure_devops_token",
            github_host="github.com", gitlab_host="gitlab.com",
        )
        base.update(kw)
        return argparse.Namespace(**base)

    def test_host_and_api_version_survive_repos_json_and_resume(self):
        listing = {"value": [repo("api", "Web")]}
        with mock.patch.object(ex, "http_get_json", FakeHttp([("_apis", (listing, {}))])):
            targets = ex.build_targets(self._args(), {"azure_devops_token": PAT}, "gh", "gl")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "repos.json"
            path.write_text(json.dumps(ex.serialize_targets(targets)))
            self.assertNotIn(PAT, path.read_text())
            loaded = ex.load_targets_from_repos_json(path)
        resumed = argparse.Namespace(azure_devops_host="dev.azure.com", azure_devops_api_version="7.1")
        ex.restore_azure_devops_settings(resumed, loaded, host_given=False, api_given=False)
        self.assertEqual(resumed.azure_devops_host, "server.corp/tfs/Col")
        self.assertEqual(resumed.azure_devops_api_version, "6.0")

    def test_an_explicit_flag_wins_and_a_tampered_host_is_refused(self):
        meta = {"azure_devops_host": "server.corp/tfs/Col", "azure_devops_api_version": "6.0"}
        target = ex.RepoTarget(platform="azure-devops", org=ORG, full_name="c/W/a", meta=meta)
        args = argparse.Namespace(azure_devops_host="other.corp", azure_devops_api_version="7.1")
        ex.restore_azure_devops_settings(args, [target], host_given=True, api_given=True)
        self.assertEqual((args.azure_devops_host, args.azure_devops_api_version), ("other.corp", "7.1"))
        bad = ex.RepoTarget(platform="azure-devops", org=ORG, full_name="c/W/a", meta={"azure_devops_host": "evil/x@y"})
        with self.assertRaises(ValueError):
            ex.restore_azure_devops_settings(argparse.Namespace(), [bad], host_given=False, api_given=False)

    def test_run_without_saved_settings_keeps_the_cli_values(self):
        args = argparse.Namespace(azure_devops_host="dev.azure.com", azure_devops_api_version="7.1")
        ex.restore_azure_devops_settings(args, [ex.RepoTarget(platform="github", org="o", full_name="o/r", meta={})],
                                         host_given=False, api_given=False)
        self.assertEqual(args.azure_devops_host, "dev.azure.com")


@unittest.skipUnless(shutil.which("git"), "git needed")
class CloneAllReposTests(unittest.TestCase):
    """clone_azure_devops_org against a local bare repository: no network, no real PAT-bearing remote."""

    ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}

    def setUp(self):
        import clone_all_repos as cl
        self.cl = cl
        self.work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.work, True)
        src = self.work / "src"
        src.mkdir()
        for cmd in (["git", "init", "-q", "-b", "main"], ["git", "commit", "-q", "--allow-empty", "-m", "init"]):
            subprocess.run(cmd, cwd=src, env=self.ENV, check=True, capture_output=True)
        self.bare = self.work / "bare.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(src), str(self.bare)], env=self.ENV, check=True, capture_output=True)
        self.urls: list[str] = []
        ex._KNOWN_SECRETS.clear()
        self.addCleanup(ex._KNOWN_SECRETS.clear)

    def _fake_clone(self, url, dest, **kwargs):
        """Clone the local bare repo, but leave the PAT URL as origin, which is what a real clone of it does."""
        self.urls.append(url)
        subprocess.run(["git", "clone", "-q", str(self.bare), str(dest)], env=self.ENV, check=True, capture_output=True)
        subprocess.run(["git", "-C", str(dest), "remote", "set-url", "origin", url], env=self.ENV, check=True, capture_output=True)

    def _run(self, repos, **kw):
        with mock.patch.object(self.cl, "list_repos_with_retry", return_value=repos), \
                mock.patch.object(self.cl, "clone_repo", side_effect=self._fake_clone), \
                mock.patch.object(self.cl.time, "sleep"), mock.patch("sys.stdout", io.StringIO()):
            return self.cl.clone_azure_devops_org(PAT, ORG, self.work / "root", **kw)

    def test_no_pat_stays_in_git_config_after_clone(self):
        stats = self._run([{"full_name": "contoso/Web/api"}])
        self.assertEqual((stats["cloned"], stats["failed"]), (1, 0))
        dest = self.work / "root" / "azure-devops" / "contoso" / "Web__api"
        config = (dest / ".git" / "config").read_text()
        self.assertNotIn(PAT, config)
        self.assertIn("https://dev.azure.com/contoso/Web/_git/api", config)
        self.assertIn(PAT, self.urls[0])  # the clone itself did use it

    def test_scrub_failure_deletes_the_clone_and_warns(self):
        real_run = subprocess.run

        def run(cmd, *a, **kw):
            if "set-url" in cmd:
                return SimpleNamespace(returncode=1, stdout=b"", stderr=b"boom")
            return real_run(cmd, *a, **kw)

        out = io.StringIO()
        with mock.patch.object(self.cl, "list_repos_with_retry", return_value=[{"full_name": "contoso/Web/api"}]), \
                mock.patch.object(self.cl, "clone_repo", side_effect=self._fake_clone), \
                mock.patch.object(self.cl.subprocess, "run", side_effect=run), \
                mock.patch.object(self.cl.time, "sleep"), mock.patch("sys.stdout", out):
            stats = self.cl.clone_azure_devops_org(PAT, ORG, self.work / "root")
        self.assertEqual((stats["cloned"], stats["failed"]), (0, 1))
        self.assertFalse((self.work / "root" / "azure-devops" / "contoso" / "Web__api").exists())
        self.assertIn("WARNING", out.getvalue())
        self.assertNotIn(PAT, out.getvalue())

    def test_destination_must_stay_inside_the_org_folder(self):
        org_dir = self.work / "root" / "azure-devops" / "contoso"
        org_dir.mkdir(parents=True)
        victim = org_dir.parent / "keep"
        victim.mkdir()
        (victim / "file").write_text("x")
        with self.assertRaises(ValueError):
            self.cl.ensure_inside(org_dir / "..", org_dir)
        with self.assertRaises(ValueError):
            self.cl.ensure_inside(org_dir, org_dir)
        self.assertEqual(self.cl.ensure_inside(org_dir / "ok", org_dir), (org_dir / "ok").resolve())
        # a symlink that points out of the folder is refused too
        link = org_dir / "link"
        link.symlink_to(victim)
        with self.assertRaises(ValueError):
            self.cl.ensure_inside(link, org_dir)
        self.assertTrue((victim / "file").exists())


class StartHandlerTests(unittest.TestCase):
    """POST /start for Azure DevOps: the pasted PAT must reach the child by environment, never by argv."""

    def setUp(self):
        import threading
        import urllib.parse
        import urllib.request
        self._urllib = (urllib.parse, urllib.request)
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.started: list[tuple[list[str], dict[str, str]]] = []
        patches = [
            mock.patch.object(ui, "run_extraction", side_effect=lambda cmd, env=None: self.started.append((list(cmd), dict(env or {})))),
            mock.patch.object(ui, "persist_state"),
            mock.patch.object(ui, "SUPPORT_LOG_DIR", self.tmp),
            mock.patch.object(ui, "UI_LOG_PATH", self.tmp / "ui.log"),
            mock.patch.object(ui, "DEFAULT_OUTPUT", self.tmp / "out"),
            mock.patch.dict(ui.STATE, {"running": False}),
            mock.patch.dict(os.environ, {"DEFAULT_TOKENS_FILE": str(self.tmp / "none")}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        ex._KNOWN_SECRETS.clear()
        self.addCleanup(ex._KNOWN_SECRETS.clear)
        self.server = ui.LocalHTTPServer(("127.0.0.1", 0), ui.Handler)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def post(self, **fields):
        parse, request = self._urllib
        body = parse.urlencode({"csrf_token": ui.CSRF_TOKEN, "mode": "hosted", **fields}).encode()
        req = request.Request(f"http://127.0.0.1:{self.server.server_port}/start", data=body, method="POST")
        try:
            with request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode()

    def test_pasted_pat_goes_to_env_overrides_not_argv(self):
        status, _ = self.post(hosted_platform="azure-devops", azure_devops_token=PAT, azure_devops_org=ORG,
                              azure_devops_host="server.corp/tfs/Col", azure_devops_api_version="6.0")
        self.assertEqual(status, 200)
        command, env = self.started[0]
        self.assertEqual(env["EXTRACT_AZURE_DEVOPS_TOKEN"], PAT)
        self.assertNotIn(PAT, " ".join(command))
        self.assertNotIn(base64.b64encode(f":{PAT}".encode()).decode(), " ".join(command))
        self.assertIn("--azure-devops-org", command)
        self.assertEqual(command[command.index("--azure-devops-host") + 1], "server.corp/tfs/Col")
        self.assertEqual(command[command.index("--azure-devops-api-version") + 1], "6.0")
        self.assertNotIn(PAT, ex.redact_secrets(PAT))  # registered by value in the UI process

    def test_bad_host_is_refused_before_the_pat_is_used(self):
        status, body = self.post(hosted_platform="azure-devops", azure_devops_token=PAT, azure_devops_org=ORG,
                                 azure_devops_host="evil.example/x@y")
        self.assertEqual(status, 400)
        self.assertEqual(self.started, [])
        self.assertNotIn(PAT, body)


if __name__ == "__main__":
    unittest.main()
