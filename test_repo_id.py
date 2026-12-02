import json, os, shutil, tempfile, unittest
import repo_id as r, fixtures as f

V = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "repo_id_vectors.json")))


class Vectors(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = tempfile.mkdtemp()
        cls.p = f.build(cls.d)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.d)

    def test_source(self):
        for c in V["source"]:
            with self.subTest(c["name"]):
                n = r.normalize_source(c["input"]["remote"], c["input"].get("host"))
                self.assertEqual(n, None if c["host"] is None else (c["host"], c["path"]))
                self.assertEqual(r.source_key(c["input"]["remote"], c["input"].get("host")), c["source_key"])

    def test_same_key_across_forms(self):
        keys = {c["source_key"] for c in V["source"] if c["path"] == "acme/widgets"}
        self.assertEqual(len(keys), 1)

    def test_uid(self):
        for c in V["uid"]:
            with self.subTest(c["name"]):
                self.assertEqual(r.repo_uid(c["roots"]), c["repo_uid"])

    def test_git_fixtures(self):
        got = {k: r.compute(self.p[k], default_branch="main") for k in self.p}
        for k, exp in V["git_fixtures"].items():
            with self.subTest(k):
                if "same_uid_as" in exp:
                    self.assertEqual(got[k]["repo_uid"], got[exp["same_uid_as"]]["repo_uid"])
                    self.assertEqual(got[k]["repo_uid"], V["git_fixtures"][exp["same_uid_as"]]["repo_uid"])
                else:
                    for fld, val in exp.items():
                        self.assertEqual(got[k][fld], val, fld)

    def test_org_a_vs_org_b(self):
        a = r.compute(self.p["one_root"], "https://github.com/org-a/widgets.git", default_branch="main")
        b = r.compute(self.p["same_clone"], "https://github.com/org-b/widgets.git", default_branch="main")
        self.assertEqual(a["repo_uid"], b["repo_uid"])
        self.assertNotEqual(a["source_key"], b["source_key"])

    def test_default_branch_fallback_to_head_and_missing_branch(self):
        self.assertEqual(r.compute(self.p["one_root"])["uid_branch"], "main")
        self.assertEqual(r.compute(self.p["one_root"], default_branch="nope")["uid_branch"], "main")

    def test_non_git_and_no_path(self):
        self.assertEqual(r.compute(None)["uid_basis"], "non-git")
        self.assertEqual(r.compute(self.p["one_root"], vcs="hg")["repo_uid"], None)

    def test_fields(self):
        self.assertEqual(tuple(r.compute(self.p["one_root"]).keys()), r.FIELDS)


if __name__ == "__main__":
    unittest.main()
