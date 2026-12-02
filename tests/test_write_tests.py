"""POST /repos/<owner>/<repo>/tests (capability write_tests) against the fake
Gitea and the fake GitHub: one commit on a new mt-record/... branch and a pull
request into `base`. No real forge is contacted.
"""
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for _p in (str(ROOT), str(Path(__file__).resolve().parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import build_plugin  # noqa: E402
import fake_github  # noqa: E402
import sources  # noqa: E402
from fake_gitea import READ_ONLY, REPO  # noqa: E402
from test_build_local import PAIR, PluginCase  # noqa: E402

CONTENT = 'AI: CLICK Login button\nWAIT: 2.5\nAI: INPUT Email field "a@b.c"\n'
BRANCH_RE = re.compile(r"^mt-record/onboarding-login_recorded-\d{14}$")


def request(**over):
    body = {"base": "master", "case": "onboarding", "new_case": False, "file": "login_recorded.txt",
            "content": CONTENT, "instruction": "MODE: everytime\n",
            "title": "Add recorded test onboarding/login_recorded.txt",
            "body": "Recorded on the MonkeyTester Devices page (device Pixel, AI plugin AI)."}
    body.update(over)
    return body


class UnitTests(unittest.TestCase):
    def test_branch_name(self):
        self.assertEqual(sources.record_branch("onboarding", "login_recorded.txt", 0),
                         "mt-record/onboarding-login_recorded-19700101000000")
        self.assertEqual(sources.record_branch("c", "a..b.txt", 0), "mt-record/c-a.b-19700101000000")
        self.assertTrue(build_plugin.BRANCH_RE.match(sources.record_branch("c", "x...y.txt", 0)))

    def test_title_defaults_and_is_one_line(self):
        req = build_plugin.check_write_tests(request(title=None))
        self.assertEqual(req["title"], "Add recorded test onboarding/login_recorded.txt")
        req = build_plugin.check_write_tests(request(title="a\nb  c"))
        self.assertEqual(req["title"], "a b c")
        self.assertEqual(req["instruction"], "")   # only used for a new case


class WriteTestsMixin:
    """Shared cases; subclasses configure one forge and expose files()/pulls."""

    pairing_token = PAIR

    def post(self, body, headers=None):
        return self.call("POST", f"/repos/{REPO}/tests", body, headers=headers)

    def test_health_advertises_write_tests(self):
        status, body = self.call("GET", "/health")
        self.assertIn("write_tests", body["capabilities"])

    def test_existing_case_success(self):
        status, body = self.post(request())
        self.assertEqual(status, 200, body)
        self.assertEqual(set(body), {"ok", "branch", "pr_url", "pr_number"})
        self.assertTrue(body["ok"])
        self.assertRegex(body["branch"], BRANCH_RE)
        self.assertEqual(body["pr_number"], 1)
        self.assertTrue(body["pr_url"].endswith(f"{REPO}/pull/1") or body["pr_url"].endswith(f"{REPO}/pulls/1"))
        files = self.files(body["branch"])
        self.assertEqual(files["mt-tests/onboarding/login_recorded.txt"], CONTENT)
        self.assertNotIn("mt-tests/onboarding/login_recorded.txt", self.files("master"))
        pr = self.pulls()[0]
        self.assertEqual((pr["head"], pr["base"], pr["title"]),
                         (body["branch"], "master", "Add recorded test onboarding/login_recorded.txt"))
        self.assertIn("Devices page", pr["body"])
        self.assertEqual(self.commit_messages(), ["Add recorded test onboarding/login_recorded.txt"])

    def test_new_case_success_writes_instruction_in_the_same_commit(self):
        status, body = self.post(request(case="checkout", new_case=True, file="pay.txt",
                                         title="Add recorded test checkout/pay.txt"))
        self.assertEqual(status, 200, body)
        self.assertTrue(body["branch"].startswith("mt-record/checkout-pay-"))
        files = self.files(body["branch"])
        self.assertEqual(files["mt-tests/checkout/pay.txt"], CONTENT)
        self.assertEqual(files["mt-tests/checkout/INSTRUCTION.txt"], "MODE: everytime\n")
        self.assertEqual(len(self.commit_messages()), 1)

    def test_file_exists(self):
        status, body = self.post(request(file="INSTRUCTION2.txt"))
        self.assertEqual(status, 200, body)
        # The same file on a base that already has it (the branch just created).
        status, body2 = self.post(request(base=body["branch"], file="INSTRUCTION2.txt"))
        self.assertEqual((status, body2["code"]), (409, "file_exists"), body2)
        self.assertIn("error", body2)
        self.assertEqual(len(self.pulls()), 1)

    def test_case_exists(self):
        status, body = self.post(request(new_case=True))
        self.assertEqual((status, body["code"]), (409, "case_exists"), body)
        self.assertEqual(self.pulls(), [])

    def test_new_case_needs_instruction(self):
        for instruction in (None, "", "  \n"):
            status, body = self.post(request(case="fresh", new_case=True, instruction=instruction))
            self.assertEqual((status, body["code"]), (400, "bad_request"), instruction)

    def test_unknown_case(self):
        status, body = self.post(request(case="nope"))
        self.assertEqual((status, body["code"]), (404, "unknown_case"), body)

    def test_unknown_branch(self):
        status, body = self.post(request(base="no-such-branch"))
        self.assertEqual((status, body["code"]), (404, "unknown_branch"), body)

    def test_bad_names_and_content(self):
        bad = [
            {"case": "../etc"}, {"case": "-x"}, {"case": "a.b"}, {"case": "a" * 65}, {"case": ""},
            {"case": 5}, {"file": "x.sh"}, {"file": "../x.txt"}, {"file": ".x.txt"}, {"file": "a/b.txt"},
            {"file": "INSTRUCTION.txt"}, {"file": "instruction.txt"}, {"file": "a" * 101 + ".txt"},
            {"base": "a..b"}, {"base": ""}, {"new_case": "yes"}, {"content": ""}, {"content": "  \n"},
            {"content": None}, {"content": ["x"]}, {"content": "\ud800"}, {"title": 3},
        ]
        for over in bad:
            status, body = self.post(request(**over))
            self.assertEqual((status, body["code"]), (400, "bad_request"), over)
        status, body = self.post(request(content="x" * (256 * 1024 + 1)))
        self.assertEqual((status, body["code"]), (413, "too_large"))
        status, body = self.call("POST", "/repos/../x/tests", request())
        self.assertEqual(status, 400)
        self.assertEqual(self.pulls(), [])

    def test_content_limit_is_utf8_bytes(self):
        status, body = self.post(request(content="é" * (128 * 1024)))   # exactly 256 KiB
        self.assertEqual(status, 200, body)
        status, body = self.post(request(file="b.txt", content="é" * (128 * 1024) + "x"))
        self.assertEqual((status, body["code"]), (413, "too_large"))

    def test_pairing_token_missing_or_wrong_is_401(self):
        for headers in ({"X-Plugin-Token": ""}, {"X-Plugin-Token": "wrong"}):
            status, body = self.post(request(), headers=headers)
            self.assertEqual((status, body["code"]), (401, "unauthorized"))
        self.assertEqual(self.pulls(), [])

    def test_bearer_pairing_token_works(self):
        status, body = self.post(request(), headers={"X-Plugin-Token": "", "Authorization": f"Bearer {PAIR}"})
        self.assertEqual(status, 200, body)

    def test_read_only_token_is_403_forbidden_with_forge_message(self):
        self.use_read_only_token()
        status, body = self.post(request())
        self.assertEqual((status, body["code"]), (403, "forbidden"), body)
        self.assertIn(self.forbidden_message, body["error"])
        self.assertEqual(body["forge_status"], 403)
        self.assertEqual(self.pulls(), [])

    def test_failed_pull_request_removes_the_branch(self):
        self.fail_pulls(422)
        status, body = self.post(request())
        self.assertEqual((status, body["code"]), (400, "forge_refused"), body)
        self.assertFalse([b for b in self.branch_names() if b.startswith("mt-record/")])

    def test_not_configured(self):
        self.call("POST", "/config", {"token": None})
        status, body = self.post(request())
        self.assertEqual((status, body["code"]), (409, "not_configured"))


class GiteaWriteTests(WriteTestsMixin, PluginCase):
    forbidden_message = "user should have a permission to write to a branch"

    def setUp(self):
        super().setUp()
        self.start_plugin()
        status, body = self.configure()
        self.assertEqual(status, 200, body)

    def files(self, branch):
        files = self.gs.repos[REPO]["branches"][branch]
        return files if isinstance(files, dict) else {p: "" for p in files}

    def branch_names(self):
        return list(self.gs.repos[REPO]["branches"])

    def pulls(self):
        return self.gs.pulls

    def commit_messages(self):
        return [c["message"] for c in self.gs.commits]

    def fail_pulls(self, status):
        self.gs.fail_pulls = status

    def use_read_only_token(self):
        status, body = self.configure(token=READ_ONLY)
        self.assertEqual(status, 200, body)

    def test_one_contents_call_creates_branch_and_files(self):
        status, body = self.post(request(case="checkout", new_case=True, file="pay.txt"))
        self.assertEqual(status, 200, body)
        commit = self.gs.commits[0]
        self.assertEqual((commit["branch"], commit["new_branch"]), ("master", body["branch"]))
        self.assertEqual(sorted(f["path"] for f in commit["files"]),
                         ["mt-tests/checkout/INSTRUCTION.txt", "mt-tests/checkout/pay.txt"])
        self.assertTrue(body["pr_url"].endswith(f"{REPO}/pulls/1"))


class GithubWriteTests(WriteTestsMixin, PluginCase):
    forbidden_message = "Resource not accessible by personal access token"

    def setUp(self):
        super().setUp()
        self.start_plugin()
        status, body = self.configure_gh()
        self.assertEqual(status, 200, body)

    def files(self, branch):
        files = self.gh.repos[REPO]["branches"][branch]
        return files if isinstance(files, dict) else {p: "" for p in files}

    def branch_names(self):
        return list(self.gh.repos[REPO]["branches"])

    def pulls(self):
        return self.gh.pulls

    def commit_messages(self):
        return [c["message"] for c in self.gh.commits.values()]

    def fail_pulls(self, status):
        self.gh.fail_pulls = status

    def use_read_only_token(self):
        self.gh.repos[REPO]["writers"] = set()

    def test_commit_parent_is_base_and_pr_url_is_github(self):
        status, body = self.post(request())
        self.assertEqual(status, 200, body)
        self.assertEqual(body["pr_url"], f"https://github.com/{REPO}/pull/1")
        (commit,) = self.gh.commits.values()
        self.assertEqual(commit["parents"], [fake_github.sha("master")])
        refs = [r for r in self.gh.calls("POST") if r[1].endswith("/git/refs")]
        self.assertEqual(len(refs), 1)


if __name__ == "__main__":
    unittest.main()
