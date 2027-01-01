#!/usr/bin/env python3
"""Clone stall limit (not wall clock), local permission errors, serial retry pass, and no token in logs/bundles."""

from __future__ import annotations

import io
import json
import logging
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import extract_org_raw_data as ex
import extract_ui as ui

FAKE = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
URL = f"https://x-access-token:{FAKE}@github.com/acme/big.git"
AXYNT = (
    "Cloning into '/app/outputs/raw-extracts/run/clones/acme__axynt'...\n"
    "error: could not write config file /app/outputs/raw-extracts/run/clones/acme__axynt/.git/config: "
    "Permission denied\nfatal: could not set 'core.ignorecase' to 'true'"
)


def _py(code: str) -> list[str]:
    return [sys.executable, "-I", "-c", code]


class StallLimitTests(unittest.TestCase):
    def test_slow_but_steady_output_outlives_the_limit(self):
        code = "import sys,time\nfor i in range(8):\n sys.stderr.write('Receiving objects: %d%%\\r'%i); sys.stderr.flush(); time.sleep(0.5)"
        proc = ex._run_clone_process(_py(code), timeout=2, env=dict(os.environ))  # runs ~4s > 2s limit
        self.assertEqual(proc.returncode, 0)
        self.assertNotIn("Receiving objects", proc.stderr)

    def test_silence_longer_than_the_limit_is_a_stall(self):
        with self.assertRaises(subprocess.TimeoutExpired) as ctx:
            ex._run_clone_process(_py("import time; time.sleep(30)"), timeout=2, env=dict(os.environ))
        self.assertTrue(ctx.exception.stalled)
        self.assertEqual(ctx.exception.cmd, "git clone")

    def test_hard_ceiling_still_applies(self):
        code = "import sys,time\nwhile True:\n sys.stderr.write('.'); sys.stderr.flush(); time.sleep(0.2)"
        with self.assertRaises(subprocess.TimeoutExpired) as ctx:
            ex._run_clone_process(_py(code), timeout=2, env=dict(os.environ), max_seconds=2)
        self.assertFalse(ctx.exception.stalled)

    def test_error_text_survives_progress_stripping(self):
        code = "import sys\nsys.stderr.write('Receiving objects: 5%\\rfatal: early EOF\\n'); sys.exit(128)"
        proc = ex._run_clone_process(_py(code), timeout=5, env=dict(os.environ))
        self.assertEqual(proc.returncode, 128)
        self.assertEqual(proc.stderr.strip(), "fatal: early EOF")

    def test_real_local_clone_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src"
            env = {**os.environ, "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@x", "GIT_COMMITTER_NAME": "a",
                   "GIT_COMMITTER_EMAIL": "a@x"}
            subprocess.run(["git", "init", "-q", str(src)], check=True, env=env)
            (src / "f.txt").write_text("x")
            subprocess.run(["git", "-C", str(src), "add", "."], check=True, env=env)
            subprocess.run(["git", "-C", str(src), "commit", "-qm", "c"], check=True, env=env)
            dest = Path(tmp) / "dest"
            ex.clone_repo(src.as_uri(), dest, timeout=30, retries=0)
            self.assertTrue((dest / "f.txt").is_file())


class LocalPermissionTests(unittest.TestCase):
    def test_a_local_write_error_is_filesystem_not_auth(self):
        self.assertEqual(ex.classify_error(RuntimeError(AXYNT)), "filesystem")
        self.assertEqual(ex.classify_error(PermissionError(13, "Permission denied", "/x")), "filesystem")

    def test_server_refusals_are_still_auth(self):
        for text in ("git@github.com: Permission denied (publickey).",
                     "remote: Permission to acme/x.git denied to bot.\nfatal: ... returned error: 403"):
            self.assertEqual(ex.classify_error(RuntimeError(text)), "auth", text)

    def test_a_local_write_error_is_retried_but_gets_no_extended_try(self):
        run = mock.Mock(return_value=SimpleNamespace(returncode=128, stdout="", stderr=AXYNT))
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(ex, "_run_clone_process", run), \
                mock.patch.object(ex.time, "sleep"):
            with self.assertRaises(RuntimeError):
                ex.clone_repo("https://x/y.git", Path(tmp) / "d", timeout=30, retries=2, extended_timeout=90)
        self.assertEqual([c.kwargs["timeout"] for c in run.call_args_list], [30, 30, 30])
        self.assertTrue(ex.is_retryable_error_class("filesystem"))


class RetryPassTests(unittest.TestCase):
    def test_retry_pass_runs_one_repo_at_a_time(self):
        target = ex.RepoTarget(platform="github", org="acme", full_name="acme/big", meta={})
        seen = []
        with mock.patch.object(ex, "run_pass", side_effect=lambda *a, **k: seen.append(k["workers"])), \
                mock.patch.object(ex, "retryable_failed_targets", side_effect=[[target], []]):
            ex.run_passes([target], mock.Mock(), workers=20, retry_passes=2, log=logging.getLogger("t"),
                          process_kwargs={})
        self.assertEqual(seen, [20, 1])


class TokenLeakTests(unittest.TestCase):
    def _logger(self):
        buf = io.StringIO()
        handler = logging.StreamHandler(buf)
        handler.setFormatter(ex.RedactingFormatter("%(levelname)s %(message)s"))
        log = logging.getLogger("leak-test")
        log.handlers[:] = [handler]
        log.propagate = False
        return log, buf

    def test_a_timed_out_clone_does_not_chain_the_command_into_the_traceback(self):
        def stall(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs["timeout"])  # worst case: URL in cmd

        log, buf = self._logger()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(ex, "_run_clone_process", side_effect=stall), \
                mock.patch.object(ex.time, "sleep"):
            try:
                ex.clone_repo(URL, Path(tmp) / "d", timeout=1, retries=0, extended_timeout=2, log=log)
            except RuntimeError as exc:
                self.assertIsNone(exc.__cause__)
                self.assertTrue(exc.__suppress_context__)
                log.exception("FAIL acme/big [timeout]: %s", exc)
        self.assertIn("FAIL acme/big", buf.getvalue())
        self.assertNotIn(FAKE, buf.getvalue())

    def test_formatter_redacts_even_a_raw_traceback(self):
        log, buf = self._logger()
        try:
            raise subprocess.TimeoutExpired(cmd=["git", "clone", URL], timeout=1)
        except subprocess.TimeoutExpired:
            log.exception("boom")
        self.assertNotIn(FAKE, buf.getvalue())
        self.assertIn("https://***:***@github.com/acme/big.git", buf.getvalue())

    def test_redact_secrets_shapes(self):
        for raw in (URL, FAKE, "github_pat_" + "x" * 40, "glpat-" + "y" * 20, "Authorization: Bearer abc.def",
                    "https://user:pw@gitlab.example.com/a/b.git"):
            self.assertNotIn(raw.split()[-1].split("@")[0][-10:], ex.redact_secrets(raw), raw)
        self.assertEqual(ex.redact_secrets("https://api.github.com/users/acme"), "https://api.github.com/users/acme")

    def test_support_bundle_redacts_every_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "raw-extracts"
            run = out / "raw-extract-x"
            (run / "logs").mkdir(parents=True)
            (run / "logs" / "extract.log").write_text(f"ERROR clone {URL}\n")
            (run / "job.json").write_text(json.dumps({"x": URL}))
            support = out / "support-logs"
            support.mkdir()
            (support / "ui.log").write_text(f"old line {URL}\n")
            state = {"run_dir": str(run), "log": [f"child said {URL}"], "phase": "running"}
            with mock.patch.object(ui, "DEFAULT_OUTPUT", out), mock.patch.object(ui, "SUPPORT_LOG_DIR", support), \
                    mock.patch.object(ui, "UI_LOG_PATH", support / "ui.log"), mock.patch.dict(ui.STATE, state):
                bundle = ui.build_support_bundle()
            with zipfile.ZipFile(bundle) as zf:
                names = zf.namelist()
                blob = "".join(zf.read(n).decode() for n in names)
        self.assertIn("run/logs/extract.log", names)
        self.assertIn("ui.log", names)
        self.assertNotIn(FAKE, blob)

    def test_support_bundle_masks_a_registered_aws_secret(self):
        """An AWS secret key has no recognisable shape: it is masked by value once /start has registered it."""
        aws_secret = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
        ex._KNOWN_SECRETS.clear()
        self.addCleanup(ex._KNOWN_SECRETS.clear)
        ex.register_secrets(aws_secret)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "raw-extracts"
            run = out / "raw-extract-x"
            (run / "logs").mkdir(parents=True)
            (run / "logs" / "extract.log").write_text(f"ERROR boom {aws_secret}\n")
            support = out / "support-logs"
            support.mkdir()
            (support / "ui.log").write_text("x\n")
            state = {"run_dir": str(run), "log": [f"child said {aws_secret}"], "phase": "running"}
            with mock.patch.object(ui, "DEFAULT_OUTPUT", out), mock.patch.object(ui, "SUPPORT_LOG_DIR", support), \
                    mock.patch.object(ui, "UI_LOG_PATH", support / "ui.log"), mock.patch.dict(ui.STATE, state):
                bundle = ui.build_support_bundle()
            with zipfile.ZipFile(bundle) as zf:
                blob = "".join(zf.read(n).decode() for n in zf.namelist())
        self.assertNotIn(aws_secret, blob)
        self.assertIn("***", blob)


if __name__ == "__main__":
    unittest.main()
