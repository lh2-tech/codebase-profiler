#!/usr/bin/env python3
"""CodeCommit UI: credential fields (pasted keys, tokens file, region) and the page option."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import extract_org_raw_data as ex
import extract_ui as ui

# Obviously fake; the shapes are AWS's documented examples.
KEY_ID = "AKIAIOSFODNN7EXAMPLE"
SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
REGION = "us-east-1"

AWS_ENV_KEYS = (
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_PROFILE", "AWS_DEFAULT_PROFILE",
    "AWS_REGION", "AWS_DEFAULT_REGION", "EXTRACT_AWS_ACCESS_KEY_ID", "EXTRACT_AWS_SECRET_ACCESS_KEY",
    "EXTRACT_AWS_SESSION_TOKEN", "EXTRACT_AWS_REGION",
)


class UiTests(unittest.TestCase):
    def setUp(self):
        ex._KNOWN_SECRETS.clear()
        self.addCleanup(ex._KNOWN_SECRETS.clear)

    def test_page_offers_codecommit(self):
        html = ui.page()
        self.assertIn('<option value="codecommit">AWS CodeCommit</option>', html)
        for name in ("aws_access_key_id", "aws_secret_access_key", "aws_session_token", "aws_region"):
            self.assertIn(f'name="{name}"', html)

    def test_pasted_keys_beat_the_tokens_file_as_a_pair(self):
        with tempfile.TemporaryDirectory() as d:
            tokens = Path(d) / "tokens"
            tokens.write_text("aws_access_key_id=FILEKEYID\naws_secret_access_key=filesecret123\naws_region=eu-west-2\n")
            with mock.patch.dict(os.environ, {"DEFAULT_TOKENS_FILE": str(tokens)}):
                for key in AWS_ENV_KEYS:
                    os.environ.pop(key, None)
                fields = {"aws_access_key_id": [KEY_ID], "aws_secret_access_key": [SECRET], "aws_region": [REGION]}
                creds = ui.read_codecommit_creds(fields)
                self.assertEqual((creds.access_key_id, creds.secret_access_key, creds.region), (KEY_ID, SECRET, REGION))
                from_file = ui.read_codecommit_creds({})
                self.assertEqual((from_file.access_key_id, from_file.region), ("FILEKEYID", "eu-west-2"))
        self.assertNotIn("aws_secret_access_key", ui.safe_form_settings_for_logs({"aws_secret_access_key": SECRET, "aws_region": REGION}))

    def test_missing_region_is_reported(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"DEFAULT_TOKENS_FILE": str(Path(d) / "none")}):
            for key in AWS_ENV_KEYS:
                os.environ.pop(key, None)
            with self.assertRaisesRegex(ValueError, "AWS region"):
                ui.read_codecommit_creds({"aws_access_key_id": [KEY_ID], "aws_secret_access_key": [SECRET]})


if __name__ == "__main__":
    unittest.main()
