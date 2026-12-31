#!/usr/bin/env python3
"""test_source_loc_pct: test share of code LOC, bounded 0-100 and consistent with loc."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

import extract_org_raw_data as ex


class PathIsTestTests(unittest.TestCase):
    def test_test_files_are_recognised(self):
        for path in [
            "tests/helpers.py",
            "src/test/java/com/acme/Foo.java",
            "app/src/androidTest/java/FooUi.kt",
            "spec/models/user_spec.rb",
            "web/__tests__/App.js",
            "Acme.Billing.Tests/InvoiceFixture.cs",
            "Acme.UnitTests/Thing.cs",
            "test_parser.py",
            "pkg/parser_test.go",
            "lib/user_spec.rb",
            "web/App.test.tsx",
            "web/api.spec.js",
            "conftest.py",
            "src/main/FooTest.java",
            "src/main/FooTests.cs",
            "src/main/FooSpec.scala",
            "src/main/FooIT.java",
            "src/main/TestFoo.java",
            "Sources/AppTests.swift",
            "app/UserTest.php",
        ]:
            with self.subTest(path=path):
                self.assertTrue(ex._path_is_test(path))

    def test_ordinary_files_are_not_tests(self):
        for path in [
            "src/Contest.java",
            "src/Latest.cs",
            "src/Attest.kt",
            "src/Manifest.php",
            "src/protest.py",
            "src/latest_tests_report.md",
            "src/main/Test.java",
            "src/main/Testimony.java",
            "src/greatest.js",
        ]:
            with self.subTest(path=path):
                self.assertFalse(ex._path_is_test(path))

    def test_vendored_tests_are_not_client_tests(self):
        for path in [
            "node_modules/lodash/test/test.js",
            "vendor/acme/lib/tests/FooTest.php",
            "ios/Pods/Alamofire/Tests/SessionTests.swift",
            "third_party/zlib/test/example.c",
        ]:
            with self.subTest(path=path):
                self.assertFalse(ex._path_is_test(path))

    def test_windows_separators(self):
        self.assertTrue(ex._path_is_test("src\\test\\Foo.java"))


class TestSourceLocPctTests(unittest.TestCase):
    def test_share_of_total_not_ratio_to_source(self):
        # 300 test lines against 100 source lines: the old test:source ratio said 300%.
        files = [("src/app.py", 100), ("tests/test_app.py", 300)]
        self.assertEqual(ex.test_source_loc_pct(files), 75.0)

    def test_never_above_100(self):
        self.assertEqual(ex.test_source_loc_pct([("tests/a.py", 50), ("spec/b_spec.rb", 10)]), 100.0)

    def test_no_tests_is_zero(self):
        self.assertEqual(ex.test_source_loc_pct([("src/a.py", 10)]), 0.0)

    def test_empty_is_blank(self):
        self.assertEqual(ex.test_source_loc_pct([]), "")
        self.assertEqual(ex.test_source_loc_pct([("src/a.py", 0)]), "")


@unittest.skipUnless(shutil.which("scc"), "scc not available")
class RunSccFilesTests(unittest.TestCase):
    def test_files_are_relative_add_up_to_loc_and_stay_out_of_raw(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "src").mkdir()
            (repo / "tests").mkdir()
            (repo / "src" / "app.py").write_text("def f():\n    return 1\n\n# note\n")
            (repo / "tests" / "test_app.py").write_text("from app import f\n\ndef test_f():\n    assert f() == 1\n")
            scc = ex.run_scc(repo)
            files = dict(scc["files"])
            self.assertEqual(set(files), {"src/app.py", "tests/test_app.py"})
            self.assertEqual(sum(files.values()), scc["loc"])
            self.assertNotIn("Files", repr(scc["raw"]))
            self.assertNotIn("app.py", repr(scc["raw"]))
            self.assertEqual(ex.test_source_loc_pct(scc["files"]), 60.0)


if __name__ == "__main__":
    unittest.main()
