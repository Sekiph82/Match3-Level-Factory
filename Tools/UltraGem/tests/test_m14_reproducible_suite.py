"""LFX-M14-007 reproducible local suite receipt: real child runs in throwaway Git repositories."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import m14_reproducible_suite as m14r

GIT = shutil.which("git")

PASSING = textwrap.dedent('''
    import unittest
    class Sample(unittest.TestCase):
        def test_ok(self):
            """Docstring line that the verbose runner prints."""
            self.assertTrue(True)
        def test_subtests_ok(self):
            for i in range(3):
                with self.subTest(i=i):
                    self.assertGreaterEqual(i, 0)
        @unittest.skip("not on this host")
        def test_skipped(self):
            pass
        @unittest.expectedFailure
        def test_expected_failure(self):
            self.assertEqual(1, 2)
''')
POLICY = "import unittest\nclass Policy(unittest.TestCase):\n    def test_policy(self):\n        pass\n"
FAILING = textwrap.dedent('''
    import unittest
    class Broken(unittest.TestCase):
        def test_fail(self):
            self.assertEqual(1, 2)
        def test_error(self):
            raise RuntimeError("boom")
        def test_subtest_fail(self):
            for i in range(2):
                with self.subTest(i=i):
                    self.assertEqual(i, 0)
        @unittest.expectedFailure
        def test_unexpected_success(self):
            pass
    class BrokenSetup(unittest.TestCase):
        @classmethod
        def setUpClass(cls):
            raise RuntimeError("setup broke")
        def test_never_runs(self):
            pass
''')
NUNIT = (b'<?xml version="1.0"?><test-run total="2" passed="2" failed="0" skipped="0" inconclusive="0" '
         b'result="Passed"><test-case result="Passed"/><test-case result="Passed"/></test-run>')


@unittest.skipIf(GIT is None, "git is required for source-state checks")
class ReproducibleSuiteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lfx-m14-007-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def make_repo(self, modules: dict[str, str], extra: dict[str, str] | None = None) -> Path:
        repo = self.tmp / "repo"
        tests = repo / "Tools" / "UltraGem" / "tests"
        tests.mkdir(parents=True)
        (repo / "Assets" / "Match3Factory").mkdir(parents=True)
        (repo / "Assets" / "Match3Factory" / "Stub.cs").write_text("namespace Match3Factory {}\n", encoding="utf-8")
        (repo / "Tools" / "UltraGem" / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
        (repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
        for name, body in modules.items():
            (tests / f"{name}.py").write_text(body, encoding="utf-8")
        for relative, body in (extra or {}).items():
            (repo / relative).parent.mkdir(parents=True, exist_ok=True)
            (repo / relative).write_text(body, encoding="utf-8")
        git = [GIT, "-C", str(repo), "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
               "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false"]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "add", "-A"], check=True)
        subprocess.run([*git, "commit", "-q", "-m", "fixture"], check=True)
        return repo

    def test_clean_repeated_run_writes_hash_bound_receipt(self):
        repo = self.make_repo({"test_sample": PASSING, "test_content_exclusion": POLICY})
        out = self.tmp / "receipt"
        receipt = m14r.build_receipt(repo, out, repeat=2, timeout_seconds=120)
        self.assertEqual(receipt["resultStatus"], "M14_007_LOCAL_EVIDENCE_PARTIAL")
        self.assertTrue(receipt["sourceReproducible"])
        self.assertRegex(receipt["sourceCommitSha"], r"\A[0-9a-f]{40}\Z")
        self.assertEqual(receipt["inputFileCount"], 4)
        suite = receipt["pythonSuite"]
        self.assertEqual((suite["status"], suite["repeat"], suite["outcomesIdenticalAcrossRuns"]), ("PASS", 2, True))
        for run in suite["runs"]:
            self.assertEqual(run["status"], "PASS")
            self.assertEqual(run["ranTests"], 5)
            self.assertEqual(run["counts"], {"PASSED": 3, "FAILED": 0, "ERROR": 0, "SKIPPED": 1,
                                             "EXPECTED_FAILURE": 1, "UNEXPECTED_SUCCESS": 0})
            self.assertEqual(run["categories"]["CONTENT_POLICY"], {"PASSED": 1, "TOTAL": 1})
            self.assertEqual(run["categories"]["UNIT"]["TOTAL"], 4)
            self.assertLessEqual(run["startedUtc"], run["finishedUtc"])
        for flag in ("officialMilestonePass", "independentAuditPass", "releaseAuthorized", "unityPlayerBuildPerformed"):
            self.assertIs(receipt[flag], False)
        self.assertEqual(receipt["driveUploadStatus"], "DRIVE_UPLOAD_PENDING")
        self.assertEqual(receipt["unityEditMode"]["status"], "NOT_RUN")
        self.assertIn("adb", receipt["unityEditMode"]["reason"])
        sums = (out / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
        self.assertEqual(sorted(line.split("  ")[1] for line in sums),
                         ["input-manifest.json", "python-suite-outcomes.json", "python-suite-run1.log",
                          "python-suite-run2.log", "receipt.json"])
        for line in sums:
            digest, name = line.split("  ")
            self.assertEqual(hashlib.sha256((out / name).read_bytes()).hexdigest(), digest)
        self.assertEqual(sorted(p.name for p in out.iterdir()),
                         sorted(["SHA256SUMS", *(line.split("  ")[1] for line in sums)]))
        log = (out / "python-suite-run1.log").read_text(encoding="utf-8")
        self.assertIn("Ran 5 tests", log)
        outcomes = json.loads((out / "python-suite-outcomes.json").read_text(encoding="utf-8"))
        self.assertEqual(outcomes["run1"]["test_sample.Sample.test_skipped"], "SKIPPED")
        self.assertNotIn(str(Path.home()), json.dumps(receipt))

    def test_failures_errors_subtests_and_setup_errors_are_failures(self):
        repo = self.make_repo({"test_broken": FAILING})
        receipt = m14r.build_receipt(repo, self.tmp / "receipt", timeout_seconds=120)
        run = receipt["pythonSuite"]["runs"][0]
        self.assertEqual(receipt["pythonSuite"]["status"], "FAIL_OR_UNKNOWN")
        self.assertEqual(run["status"], "FAIL")
        self.assertEqual(run["exitCode"], 1)
        self.assertEqual(run["counts"]["FAILED"], 2)
        self.assertEqual(run["counts"]["ERROR"], 2)
        self.assertEqual(run["counts"]["UNEXPECTED_SUCCESS"], 1)
        outcomes = json.loads((self.tmp / "receipt" / "python-suite-outcomes.json").read_text(encoding="utf-8"))
        self.assertEqual(outcomes["run1"]["test_broken.Broken.test_subtest_fail"], "FAILED")

    def test_dirty_tree_is_refused_or_marked_not_reproducible(self):
        repo = self.make_repo({"test_sample": PASSING})
        (repo / "Tools" / "UltraGem" / "untracked.py").write_text("X = 2\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "dirty"):
            m14r.build_receipt(repo, self.tmp / "refused", timeout_seconds=60)
        self.assertFalse((self.tmp / "refused").exists())
        receipt = m14r.build_receipt(repo, self.tmp / "dirty", timeout_seconds=60, allow_dirty=True)
        self.assertFalse(receipt["sourceReproducible"])
        self.assertEqual(receipt["sourceStateBefore"]["dirtyPathsSample"], ["Tools/UltraGem/untracked.py"])

    def test_source_change_during_the_run_breaks_reproducibility(self):
        mutating = ("import unittest, pathlib\nclass Mutate(unittest.TestCase):\n    def test_write(self):\n"
                    "        (pathlib.Path(__file__).parent / 'stray.txt').write_text('x')\n")
        repo = self.make_repo({"test_mutate": mutating})
        receipt = m14r.build_receipt(repo, self.tmp / "receipt", timeout_seconds=60)
        self.assertEqual(receipt["pythonSuite"]["status"], "PASS")
        self.assertFalse(receipt["sourceReproducible"])
        self.assertFalse(receipt["sourceStateAfter"]["cleanWorkingTree"])

    def test_timeout_is_unknown_never_pass(self):
        sleeper = "import time, unittest\nclass Slow(unittest.TestCase):\n    def test_slow(self):\n        time.sleep(60)\n"
        repo = self.make_repo({"test_slow": sleeper})
        receipt = m14r.build_receipt(repo, self.tmp / "receipt", timeout_seconds=10)
        run = receipt["pythonSuite"]["runs"][0]
        self.assertTrue(run["timedOut"])
        self.assertEqual(run["status"], "UNKNOWN_TIMEOUT")
        self.assertEqual(receipt["pythonSuite"]["status"], "FAIL_OR_UNKNOWN")

    def test_bad_arguments_and_output_locations_are_refused(self):
        repo = self.make_repo({"test_sample": PASSING})
        existing = self.tmp / "exists"
        existing.mkdir()
        for kwargs, pattern in (({"output_dir": existing}, "already exist"),
                                ({"output_dir": repo / "receipt"}, "outside the repository"),
                                ({"output_dir": self.tmp / "a", "repeat": 0}, "repeat"),
                                ({"output_dir": self.tmp / "b", "repeat": 4}, "repeat"),
                                ({"output_dir": self.tmp / "c", "timeout_seconds": 5}, "timeout"),
                                ({"output_dir": self.tmp / "d", "unity_xml": self.tmp / "x.xml"}, "both")):
            with self.subTest(pattern=pattern):
                output_dir = kwargs.pop("output_dir")
                with self.assertRaisesRegex(ValueError, pattern):
                    m14r.build_receipt(repo, output_dir, **kwargs)
        with self.assertRaisesRegex(ValueError, "tests not found"):
            m14r.build_receipt(self.tmp, self.tmp / "e")

    def test_attached_unity_evidence_is_parsed_and_marked_unverified(self):
        xml, log = self.tmp / "editmode.xml", self.tmp / "editmode.log"
        xml.write_bytes(NUNIT)
        log.write_bytes(b"...\nTest run completed. Exiting with code 0 (Ok). Run completed.\n")
        repo = self.make_repo({"test_sample": PASSING})
        receipt = m14r.build_receipt(repo, self.tmp / "receipt", timeout_seconds=60, unity_xml=xml, unity_log=log)
        unity = receipt["unityEditMode"]
        self.assertEqual(unity["status"], "ATTACHED_PROVENANCE_UNVERIFIED")
        self.assertEqual((unity["nunit"]["total"], unity["nunit"]["scopeStatus"]), (2, "SCOPED_PASS"))
        self.assertTrue(unity["unityLogCompletionMarkerFound"])
        self.assertEqual(unity["nunitXmlSha256"], hashlib.sha256(NUNIT).hexdigest())

    def test_cli_exit_codes(self):
        repo = self.make_repo({"test_sample": PASSING})
        for argv, expected in (([], 0), ([], 2), (["--repeat", "9"], 2)):
            with self.subTest(argv=argv, expected=expected):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = m14r.main(["--repo-root", str(repo), "--output-dir", str(self.tmp / "cli"),
                                      "--timeout", "60", *argv])
                self.assertEqual(code, expected)
                printed = json.loads(out.getvalue())
                self.assertEqual(printed["resultStatus"], "M14_007_LOCAL_EVIDENCE_PARTIAL" if expected == 0
                                 else "REFUSED")
        failing = self.make_repo_named("failing", {"test_broken": FAILING})
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(m14r.main(["--repo-root", str(failing), "--output-dir", str(self.tmp / "cli2"),
                                        "--timeout", "60"]), 1)

    def test_absolute_home_and_repo_paths_are_redacted_from_every_artifact(self):
        traceback_fixture = ("import unittest\nclass Boom(unittest.TestCase):\n    def test_boom(self):\n"
                             "        raise RuntimeError('fixture failure with traceback')\n")
        repo = self.make_repo({"test_boom": traceback_fixture})
        out = self.tmp / "receipt"
        receipt = m14r.build_receipt(repo, out, timeout_seconds=60)
        self.assertEqual(receipt["pythonSuite"]["runs"][0]["status"], "FAIL")
        log = (out / "python-suite-run1.log").read_text(encoding="utf-8")
        self.assertIn("Traceback", log)
        self.assertIn("<REPO>", log)
        forbidden = {v.lower() for path in (Path.home(), repo.resolve(), Path(tempfile.gettempdir()).resolve())
                     for v in m14r._path_variants(path) if Path.home().resolve() in (path, *path.parents)}
        self.assertTrue(forbidden)
        for artifact in out.iterdir():
            content = artifact.read_text(encoding="utf-8", errors="replace").lower()
            for variant in forbidden:
                self.assertNotIn(variant, content, f"{variant} leaked into {artifact.name}")

    def test_import_error_module_is_a_failure(self):
        bad = "import unittest\nimport lfx_module_that_does_not_exist_xyz\n"
        repo = self.make_repo({"test_sample": PASSING, "test_importbad": bad})
        receipt = m14r.build_receipt(repo, self.tmp / "receipt", timeout_seconds=60)
        run = receipt["pythonSuite"]["runs"][0]
        self.assertEqual(run["status"], "FAIL")
        self.assertEqual(run["counts"]["ERROR"], 1)
        outcomes = json.loads((self.tmp / "receipt" / "python-suite-outcomes.json").read_text(encoding="utf-8"))
        self.assertIn("ERROR", {v for k, v in outcomes["run1"].items() if "test_importbad" in k})

    def test_changing_outcomes_across_runs_is_nondeterministic_not_pass(self):
        marker_file = (self.tmp / "flip-marker").as_posix()
        flipping = ("import os, unittest\nclass Flip(unittest.TestCase):\n    def test_flip(self):\n"
                    f"        marker = {marker_file!r}\n"
                    "        if not os.path.exists(marker):\n"
                    "            open(marker, 'w').close()\n"
                    "            self.skipTest('first run')\n")
        repo = self.make_repo({"test_flip": flipping})
        receipt = m14r.build_receipt(repo, self.tmp / "receipt", repeat=2, timeout_seconds=60)
        suite = receipt["pythonSuite"]
        self.assertEqual([r["status"] for r in suite["runs"]], ["PASS", "PASS"])
        self.assertFalse(suite["outcomesIdenticalAcrossRuns"])
        self.assertEqual(suite["status"], "NONDETERMINISTIC_OUTCOMES")
        with contextlib.redirect_stdout(io.StringIO()):
            Path(marker_file).unlink()
            self.assertEqual(m14r.main(["--repo-root", str(repo), "--output-dir", str(self.tmp / "cli"),
                                        "--repeat", "2", "--timeout", "60"]), 1)

    def test_unity_inputs_log_only_malformed_xml_and_oversized_log_are_refused(self):
        repo = self.make_repo({"test_sample": PASSING})
        xml, log, bad = self.tmp / "e.xml", self.tmp / "e.log", self.tmp / "bad.xml"
        xml.write_bytes(NUNIT)
        log.write_bytes(b"Test run completed. Exiting with code 0 (Ok). Run completed.\n" + b"x" * 4096)
        bad.write_bytes(b"<test-run total='1' passed='1'")
        cases = (({"unity_log": log}, "both"), ({"unity_xml": bad, "unity_log": log}, "NUnit XML"))
        for index, (kwargs, pattern) in enumerate(cases):
            with self.subTest(pattern=pattern):
                with self.assertRaisesRegex(ValueError, pattern):
                    m14r.build_receipt(repo, self.tmp / f"r{index}", timeout_seconds=60, **kwargs)
                self.assertFalse((self.tmp / f"r{index}").exists())
        with mock.patch.object(m14r, "MAX_UNITY_LOG_BYTES", 1024):
            with self.assertRaisesRegex(ValueError, "Unity log exceeds the bounded read"):
                m14r.build_receipt(repo, self.tmp / "r9", timeout_seconds=60, unity_xml=xml, unity_log=log)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = m14r.main(["--repo-root", str(repo), "--output-dir", str(self.tmp / "cli"),
                              "--unity-log", str(log)])
        self.assertEqual((code, json.loads(out.getvalue())["resultStatus"]), (2, "REFUSED"))

    def test_dependency_pins_are_recorded_without_unity(self):
        manifest = json.dumps({"dependencies": {
            "com.example.match3engine": "https://example.invalid/MATCH3_ENGINE.git?path=sdk#" + "a" * 40,
            "com.example.branch": "https://example.invalid/x.git#main",
            "com.unity.ugui": "2.0.0"}})
        envelope = 'ENGINE_CONTRACT_SHA = "' + "b" * 40 + '"\n'
        repo = self.make_repo({"test_sample": PASSING},
                              {"Packages/manifest.json": manifest, "Tools/UltraGem/engine_envelope.py": envelope})
        pins = m14r.build_receipt(repo, self.tmp / "receipt", timeout_seconds=60)["dependencyPins"]
        self.assertEqual(pins["engineContractPin"], "b" * 40)
        self.assertEqual(pins["packagesManifest"]["sha256"], hashlib.sha256(manifest.encode("utf-8")).hexdigest())
        self.assertIsNone(pins["packagesLock"])
        self.assertTrue(pins["engineSdkPackagePinned"])
        self.assertEqual([(p["package"], p["pinnedToCommit"]) for p in pins["gitPinnedPackages"]],
                         [("com.example.branch", False), ("com.example.match3engine", True)])
        bare = m14r.dependency_pins(self.make_repo_named("bare", {"test_sample": PASSING}))
        self.assertEqual((bare["engineContractPin"], bare["packagesManifest"], bare["gitPinnedPackages"]),
                         (None, None, []))
        broken = self.make_repo_named("broken", {"test_sample": PASSING}, {"Packages/manifest.json": "{not json"})
        self.assertTrue(m14r.dependency_pins(broken)["packagesManifest"]["parseError"])

    def test_pass_scope_is_stated_in_help_receipt_and_cli_summary(self):
        repo = self.make_repo({"test_sample": PASSING})
        receipt = m14r.build_receipt(repo, self.tmp / "receipt", timeout_seconds=60)
        self.assertIn("NOT an LFX-M14 milestone PASS", receipt["passScope"])
        self.assertEqual(receipt["pythonSuite"]["statusScope"], "LOCAL_PYTHON_SUITE_ONLY")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            m14r.main(["--repo-root", str(repo), "--output-dir", str(self.tmp / "cli"), "--timeout", "60"])
        self.assertIn("NOT an LFX-M14 milestone PASS", json.loads(out.getvalue())["passScope"])
        completed = subprocess.run([sys.executable, "-I", str(ROOT / "m14_reproducible_suite.py"), "--help"],
                                   capture_output=True, text=True, timeout=60, check=False)
        self.assertIn("not an LFX-M14 milestone PASS", " ".join(completed.stdout.split()))

    def test_engine_sdk_pin_requires_a_commit_pin(self):
        def pins_for(spec: str) -> dict:
            name = f"repo{abs(hash(spec)) % 10_000}"
            repo = self.make_repo_named(name, {"test_sample": PASSING},
                                        {"Packages/manifest.json": json.dumps({"dependencies": {
                                            "com.example.match3engine": spec}})})
            return m14r.dependency_pins(repo)
        branch = pins_for("https://example.invalid/MATCH3_ENGINE.git#main")
        self.assertEqual([p["pinnedToCommit"] for p in branch["gitPinnedPackages"]], [False])
        self.assertFalse(branch["engineSdkPackagePinned"])
        short_sha = pins_for("https://example.invalid/MATCH3_ENGINE.git#5f5aaac")
        self.assertFalse(short_sha["engineSdkPackagePinned"])
        commit = pins_for("https://example.invalid/MATCH3_ENGINE.git#" + "c" * 40)
        self.assertTrue(commit["engineSdkPackagePinned"])

    def test_deeply_nested_manifest_is_a_parse_error_not_a_traceback(self):
        nested = '{"dependencies":' + "[" * 200_000 + "]" * 200_000 + "}"
        repo = self.make_repo({"test_sample": PASSING}, {"Packages/manifest.json": nested})
        pins = m14r.dependency_pins(repo)
        self.assertTrue(pins["packagesManifest"]["parseError"])
        self.assertEqual(pins["gitPinnedPackages"], [])
        stderr = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(stderr):
            code = m14r.main(["--repo-root", str(repo), "--output-dir", str(self.tmp / "cli"), "--timeout", "60"])
        self.assertEqual(code, 0)
        self.assertNotIn("Traceback", stderr.getvalue())
        receipt = json.loads((self.tmp / "cli" / "receipt.json").read_text(encoding="utf-8"))
        self.assertTrue(receipt["dependencyPins"]["packagesManifest"]["parseError"])
        with mock.patch.object(m14r, "build_receipt", side_effect=RecursionError("deep")):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = m14r.main(["--repo-root", str(repo), "--output-dir", str(self.tmp / "cli2")])
        self.assertEqual((code, json.loads(out.getvalue())["resultStatus"]), (2, "REFUSED"))

    def test_oversized_nunit_xml_is_refused(self):
        repo = self.make_repo({"test_sample": PASSING})
        xml, log = self.tmp / "big.xml", self.tmp / "e.log"
        xml.write_bytes(NUNIT + b" " * m14r.MAX_UNITY_XML_BYTES)
        log.write_bytes(b"Test run completed. Exiting with code 0 (Ok).\n")
        with self.assertRaisesRegex(ValueError, "Unity NUnit XML exceeds the bounded read"):
            m14r.build_receipt(repo, self.tmp / "receipt", timeout_seconds=60, unity_xml=xml, unity_log=log)
        self.assertFalse((self.tmp / "receipt").exists())

    def test_refusal_error_text_is_redacted(self):
        repo = self.make_repo({"test_sample": PASSING})
        missing = self.tmp / "no such unity.xml"
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = m14r.main(["--repo-root", str(repo), "--output-dir", str(self.tmp / "cli"),
                              "--unity-nunit-xml", str(missing), "--unity-log", str(missing)])
        printed = out.getvalue()
        self.assertEqual((code, json.loads(printed)["resultStatus"]), (2, "REFUSED"))
        self.assertIn("<HOME>", json.loads(printed)["error"])
        lowered = printed.lower()
        for variant in m14r._path_variants(Path.home()):
            self.assertNotIn(variant.lower(), lowered)

    def make_repo_named(self, name: str, modules: dict[str, str], extra: dict[str, str] | None = None) -> Path:
        original = self.tmp
        self.tmp = original / name
        self.tmp.mkdir()
        try:
            return self.make_repo(modules, extra)
        finally:
            self.tmp = original


class SummaryAndCategoryTests(unittest.TestCase):
    OK_LOG = "test_a (test_x.C.test_a) ... ok\n\n----\nRan 1 test in 0.001s\n\nOK\n"

    def test_summary_cross_check_never_turns_disagreement_into_pass(self):
        good = {"testsRun": 1, "wasSuccessful": True, "outcomes": {"test_x.C.test_a": "PASSED"}}
        self.assertEqual(m14r.summarize_run(self.OK_LOG, good, 0)["status"], "PASS")
        cases = (
            (self.OK_LOG, None, 0, "UNKNOWN_NO_STRUCTURED_RESULT"),
            (self.OK_LOG.replace("Ran 1 test", "Ran 2 tests"), good, 0, "UNKNOWN_SUMMARY_MISMATCH"),
            (self.OK_LOG + "Ran 1 test in 0.001s\n", good, 0, "UNKNOWN_SUMMARY_MISMATCH"),
            ("no summary at all", good, 0, "UNKNOWN_SUMMARY_MISMATCH"),
            (self.OK_LOG, {**good, "outcomes": {"test_x.C.test_a": "MAYBE"}}, 0, "UNKNOWN_SUMMARY_MISMATCH"),
            (self.OK_LOG, {**good, "outcomes": {}}, 0, "UNKNOWN_SUMMARY_MISMATCH"),
            (self.OK_LOG, good, 1, "UNKNOWN_EXIT_CODE_MISMATCH"),
            (self.OK_LOG, {**good, "wasSuccessful": False}, 0, "UNKNOWN_EXIT_CODE_MISMATCH"),
            (self.OK_LOG, {**good, "wasSuccessful": False, "outcomes": {"test_x.C.test_a": "FAILED"}}, 1, "FAIL"),
        )
        for log, structured, code, expected in cases:
            with self.subTest(expected=expected, code=code):
                self.assertEqual(m14r.summarize_run(log, structured, code)["status"], expected)

    def test_script_runs_under_isolated_mode(self):
        completed = subprocess.run([sys.executable, "-I", str(ROOT / "m14_reproducible_suite.py"), "--help"],
                                   capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("exit codes", completed.stdout)

    def test_redact_paths_handles_case_separators_doubling_url_encoding_and_short_names(self):
        home = Path(r"C:\Users\Fixture User") if sys.platform == "win32" else Path("/home/Fixture User")
        repo = home / "Desktop" / "Repo Root"
        drive = "C:" if sys.platform == "win32" else ""
        samples = [
            drive + r"\Users\Fixture User\Desktop\Repo Root\Tools\a.py",
            drive.lower() + "/users/fixture user/desktop/repo root/Tools/a.py",
            drive + r"\\Users\\Fixture User\\Desktop\\Repo Root\\Tools\\a.py",
            drive + r"/Users\Fixture User/Desktop\Repo Root/Tools/a.py",
            drive.replace(":", "%3A") + "%5CUsers%5CFixture%20User%5CDesktop%5CRepo%20Root%5Ca.py",
            "file:///" + drive + "/Users/Fixture%20User/Desktop/Repo%20Root/a.py",
            drive + "%2fusers%2ffixture+user%2fdesktop%2frepo+root",
            drive + r"\USERS\FIXTURE USER\AppData\Local\Temp\x.py",
            drive + "/Users/Fixture%20User/.cache/y",
        ]
        forbidden = ["fixture user", "fixture%20user", "fixture+user", "repo root", "repo%20root", "repo+root"]
        with mock.patch.object(m14r.Path, "home", return_value=home), \
                mock.patch.object(m14r, "_short_path_name", return_value=None):
            for sample in samples:
                with self.subTest(sample=sample):
                    redacted = m14r.redact_paths(f'File "{sample}", line 1', repo)
                    self.assertRegex(redacted, r"<(REPO|HOME)>")
                    for fragment in forbidden:
                        self.assertNotIn(fragment, redacted.lower())
            self.assertIn("<REPO>", m14r.redact_paths(samples[0], repo))
            self.assertIn("<HOME>", m14r.redact_paths(samples[7], repo))
            self.assertEqual(m14r.redact_paths("C:/Other/place.py", repo), "C:/Other/place.py")
        short_home = r"C:\Users\FIXTUR~1"
        with mock.patch.object(m14r.Path, "home", return_value=home), \
                mock.patch.object(m14r, "_short_path_name",
                                  side_effect=lambda p: short_home if p == home else None):
            for sample in (short_home + r"\AppData\x.py", "c:/users/fixtur~1/x.py", "C:%5CUsers%5CFIXTUR%7E1%5Cx"):
                with self.subTest(short=sample):
                    redacted = m14r.redact_paths(sample, repo)
                    self.assertIn("<HOME>", redacted)
                    self.assertNotIn("fixtur", redacted.lower())

    @unittest.skipUnless(sys.platform == "win32", "8.3 short names are a Windows feature")
    def test_real_windows_short_name_is_redacted_when_the_volume_provides_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            long_dir = Path(tmp) / "LFX long folder name with spaces"
            long_dir.mkdir()
            short = m14r._short_path_name(long_dir)
            if short is None:
                self.skipTest("8.3 short-name generation is disabled on this volume")
            redacted = m14r.redact_paths(f"see {short}\\x.py", long_dir)
            self.assertIn("<REPO>", redacted)
            self.assertNotIn(Path(short).name.lower(), redacted.lower())

    def test_log_is_redacted_before_it_is_cut_on_a_line_boundary(self):
        home = Path.home()
        line = f"  File \"{home}\\pkg\\mod.py\", line 1\n"
        text = line * 200
        with mock.patch.object(m14r, "_short_path_name", return_value=None):
            redacted = m14r.redact_paths(text, home / "repo")
        cut = m14r._cut_log_tail(redacted, 1000)
        self.assertLessEqual(len(cut.encode("utf-8")), 1000 + len("[earlier log lines truncated]\n"))
        self.assertTrue(cut.startswith("[earlier log lines truncated]\n  File \"<HOME>"))
        self.assertNotIn(str(home).lower(), cut.lower())
        self.assertEqual(m14r._cut_log_tail("short\n", 1000), "short\n")

    def test_declared_category_modules_exist_in_the_real_suite(self):
        real = {p.stem for p in (ROOT / "tests").glob("test_*.py")}
        self.assertFalse(m14r.CONTENT_POLICY_MODULES - real)
        self.assertFalse(m14r.REFERENCE_SOLVER_MODULES - real)
        self.assertFalse(m14r.CONTENT_POLICY_MODULES & m14r.REFERENCE_SOLVER_MODULES)
        self.assertEqual(m14r.categorize({"setUpClass (test_unity_firewall.T)": "ERROR",
                                          "test_seed_matrix.T.test_a": "PASSED",
                                          "test_theme_contract.T.test_b": "SKIPPED"}),
                         {"CONTENT_POLICY": {"ERROR": 1, "TOTAL": 1},
                          "REFERENCE_SOLVER_ULTRAGEM": {"PASSED": 1, "TOTAL": 1},
                          "UNIT": {"SKIPPED": 1, "TOTAL": 1}})


if __name__ == "__main__":
    unittest.main()
