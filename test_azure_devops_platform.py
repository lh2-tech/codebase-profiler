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


if __name__ == "__main__":
    unittest.main()
