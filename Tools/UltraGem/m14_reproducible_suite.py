"""LFX-M14-007: reproducible local test-suite receipt (Python suite; Unity attached or NOT_RUN).

Runs the Factory Python regression suite in an isolated child interpreter at an exact,
clean Git commit, optionally several times, and writes a timestamped, hash-bound
receipt: source SHA, tracked-input SHA256 manifest, environment, raw logs, per-test
outcomes, per-category counts and a SHA256SUMS file over every written artifact.

It never uploads (Drive status stays DRIVE_UPLOAD_PENDING), never launches Unity
(the repository's adb startup warning applies), never builds a Player and never
declares an official milestone PASS. Existing Unity NUnit XML and log files may be
attached; their provenance is recorded as unverified.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import platform
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

if __package__ in (None, "") and str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))  # script run with python -I

from evidence_receipt import parse_nunit_xml  # noqa: E402

TASK_ID = "LFX-M14-007"
INPUT_ROOTS = ("Tools/UltraGem", "Assets/Match3Factory")
MAX_INPUT_FILES = 5_000
MAX_LOG_BYTES = 16 * 1024 * 1024
MAX_UNITY_LOG_BYTES = 64 * 1024 * 1024
MAX_UNITY_XML_BYTES = 1_000_000
MAX_PIN_FILE_BYTES = 2 * 1024 * 1024
PASS_SCOPE = ("LOCAL_PYTHON_SUITE_ONLY: exit 0 / PASS means the local Python regression suite passed at a clean, "
              "reproducible source commit. It is NOT an LFX-M14 milestone PASS, NOT a Unity compile/EditMode PASS, "
              "NOT an ENG-M24 solver PASS and NOT an independent audit.")
MAX_REPEAT = 3
MAX_TIMEOUT_SECONDS = 3_600
_HEX40 = re.compile(r"[0-9a-f]{40}\Z")

# Explicit categories for the acceptance wording "unit/solver and content policy tests".
# Every listed module must exist (checked by the tests); everything else counts as UNIT.
CONTENT_POLICY_MODULES = frozenset({
    "test_age_liveops_policy", "test_audience_caps", "test_content_exclusion", "test_iap_binding_guard",
    "test_release_binary_scan", "test_unity_firewall", "test_preview_archive_scan", "test_emergency_gate",
    "test_experiment_config", "test_m14_release_readiness", "test_asset_rights", "test_store_catalog",
    "test_optional_modes", "test_engine_envelope", "test_negative_contracts", "test_publish_preflight",
})
# UltraGem is a REFERENCE ONLY generator; the authoritative solver is Engine ENG-M24 (BLOCKED).
REFERENCE_SOLVER_MODULES = frozenset({
    "test_reference_analysis", "test_reference_features", "test_reference_thresholds",
    "test_reference_tuning", "test_seed_matrix", "test_preview_reference_checkpoints",
    "test_bounded_benchmark",
})

_SUMMARY = re.compile(r"(?m)^Ran (\d+) tests? in ([0-9.]+)s\s*$")
_MODULE = re.compile(r"\b(test_\w+)\.")
_LABELS = ("PASSED", "FAILED", "ERROR", "SKIPPED", "EXPECTED_FAILURE", "UNEXPECTED_SUCCESS")

# Child-process runner: the stock verbose TextTestRunner log plus a machine-readable
# per-test outcome file written by a TextTestResult subclass (no text scraping).
_CHILD_RUNNER = r"""
import json, sys, unittest
tests_dir, out_path = sys.argv[1], sys.argv[2]
RANK = {"PASSED": 0, "EXPECTED_FAILURE": 0, "SKIPPED": 1, "UNEXPECTED_SUCCESS": 2, "FAILED": 3, "ERROR": 4}
class Result(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.outcomes = {}
    def _set(self, test, label):
        test_id = test.id()
        if RANK[label] >= RANK.get(self.outcomes.get(test_id), -1):
            self.outcomes[test_id] = label
    def addSuccess(self, test):
        super().addSuccess(test); self._set(test, "PASSED")
    def addFailure(self, test, err):
        super().addFailure(test, err); self._set(test, "FAILED")
    def addError(self, test, err):
        super().addError(test, err); self._set(test, "ERROR")
    def addSkip(self, test, reason):
        super().addSkip(test, reason); self._set(test, "SKIPPED")
    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err); self._set(test, "EXPECTED_FAILURE")
    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test); self._set(test, "UNEXPECTED_SUCCESS")
    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is not None:
            self._set(test, "FAILED" if issubclass(err[0], test.failureException) else "ERROR")
suite = unittest.defaultTestLoader.discover(tests_dir)
result = unittest.TextTestRunner(stream=sys.stderr, verbosity=2, resultclass=Result).run(suite)
with open(out_path, "w", encoding="utf-8") as handle:
    json.dump({"testsRun": result.testsRun, "wasSuccessful": result.wasSuccessful(),
               "outcomes": result.outcomes}, handle, sort_keys=True)
sys.exit(0 if result.wasSuccessful() else 1)
"""


def _git(repo_root: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=120, check=False)
    if result.returncode != 0:
        raise ValueError(f"git {args[0]} failed with exit {result.returncode}")
    return result.stdout


def git_source_state(repo_root: Path) -> dict[str, Any]:
    head = _git(repo_root, "rev-parse", "HEAD").strip()
    if not _HEX40.fullmatch(head):
        raise ValueError("HEAD is not a 40-hex commit")
    dirty = [line[3:] for line in _git(repo_root, "status", "--porcelain", "--untracked-files=all").splitlines()
             if line.strip()]
    return {"headSha": head, "cleanWorkingTree": not dirty, "dirtyPathCount": len(dirty),
            "dirtyPathsSample": sorted(dirty)[:20]}


def input_manifest(repo_root: Path, roots: tuple[str, ...] = INPUT_ROOTS) -> dict[str, Any]:
    tracked = sorted(p for p in _git(repo_root, "ls-files", "-z", "--", *roots).split("\0") if p)
    if not tracked or len(tracked) > MAX_INPUT_FILES:
        raise ValueError("tracked input inventory empty or over budget")
    files = []
    aggregate = hashlib.sha256()
    for relative in tracked:
        path = repo_root / relative
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"tracked input is missing or a symlink: {relative}")
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        files.append({"path": relative, "sha256": digest, "bytes": len(data)})
        aggregate.update(f"{digest}  {relative}\n".encode("utf-8"))
    return {"roots": list(roots), "fileCount": len(files), "aggregateSha256": aggregate.hexdigest(),
            "files": files}


def summarize_run(log: str, structured: dict[str, Any] | None, returncode: int | None) -> dict[str, Any]:
    """Cross-check the text summary against the structured outcomes; disagreement is UNKNOWN, never PASS."""
    if not isinstance(structured, dict) or not isinstance(structured.get("outcomes"), dict):
        return {"status": "UNKNOWN_NO_STRUCTURED_RESULT", "counts": {}, "outcomes": {}}
    outcomes = {str(k): str(v) for k, v in structured["outcomes"].items()}
    counts = {label: sum(v == label for v in outcomes.values()) for label in _LABELS}
    summary = _SUMMARY.findall(log)
    tests_run = structured.get("testsRun")
    result: dict[str, Any] = {"ranTests": tests_run, "counts": counts, "outcomes": outcomes,
                              "textSummaryRanTests": int(summary[-1][0]) if summary else None}
    if (len(summary) != 1 or type(tests_run) is not int or int(summary[0][0]) != tests_run
            or any(v not in _LABELS for v in outcomes.values()) or len(outcomes) < tests_run):
        result["status"] = "UNKNOWN_SUMMARY_MISMATCH"
    elif (structured.get("wasSuccessful") is True and returncode == 0
          and not (counts["FAILED"] or counts["ERROR"] or counts["UNEXPECTED_SUCCESS"])):
        result["status"] = "PASS"
    elif returncode == 0 or structured.get("wasSuccessful") is True:
        result["status"] = "UNKNOWN_EXIT_CODE_MISMATCH"
    else:
        result["status"] = "FAIL"
    return result


def categorize(outcomes: dict[str, str]) -> dict[str, dict[str, int]]:
    categories: dict[str, dict[str, int]] = {}
    for test_id, label in outcomes.items():
        found = _MODULE.search(test_id + ".")
        module = found.group(1) if found else ""
        category = ("CONTENT_POLICY" if module in CONTENT_POLICY_MODULES
                    else "REFERENCE_SOLVER_ULTRAGEM" if module in REFERENCE_SOLVER_MODULES else "UNIT")
        bucket = categories.setdefault(category, {})
        bucket[label] = bucket.get(label, 0) + 1
        bucket["TOTAL"] = bucket.get("TOTAL", 0) + 1
    return dict(sorted(categories.items()))


def _utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _path_variants(path: Path) -> list[str]:
    text = str(path)
    variants = {text, text.replace("\\", "/"), text.replace("/", "\\"), text.replace("\\", "\\\\")}
    return sorted((v for v in variants if len(v) > 3), key=len, reverse=True)


def _short_path_name(path: Path) -> str | None:
    """Windows 8.3 short form of an existing path (None elsewhere or on any failure)."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetShortPathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
        kernel32.GetShortPathNameW.restype = wintypes.DWORD
        buffer = ctypes.create_unicode_buffer(32_768)
        length = kernel32.GetShortPathNameW(str(path), buffer, len(buffer))
        if not 0 < length < len(buffer):
            return None
        short = buffer.value
        return short if short and short.lower() != str(path).lower() else None
    except Exception:  # noqa: BLE001 - redaction helper must never break a run
        return None


_SEPARATOR = r"(?:[\\/]|%5[cC]|%2[fF])+"


def _path_pattern(path_text: str) -> str:
    """Regex for one absolute path in any slash style, doubled backslashes or URL-encoded form."""
    parts = [part for part in re.split(r"[\\/]+", path_text) if part]
    special = {" ": r"(?:\ |%20|\+)", ":": r"(?::|%3[aA])", "~": r"(?:~|%7[eE])"}
    encoded = ["".join(special.get(char, re.escape(char)) for char in part) for part in parts]
    return _SEPARATOR.join(encoded)


def redact_paths(text: str, repo_root: Path) -> str:
    """Replace absolute repository and user-profile paths (any slash style, doubled backslashes,
    URL-encoded, case-insensitive, and Windows 8.3 short names) with <REPO> / <HOME>."""
    targets = []
    for path, token in ((repo_root, "<REPO>"), (Path.home(), "<HOME>")):
        for form in (str(path), _short_path_name(path)):
            if form and len(form) > 3:
                targets.append((form, token))
    # Longest first so the repository (usually under the profile) wins over the profile prefix.
    for form, token in sorted(targets, key=lambda item: len(item[0]), reverse=True):
        text = re.sub(_path_pattern(form), token, text, flags=re.IGNORECASE)
    return text


def _cut_log_tail(text: str, limit: int) -> str:
    """Keep at most `limit` UTF-8 bytes of the (already redacted) log tail, starting on a line boundary."""
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    tail = data[-limit:]
    newline = tail.find(b"\n")
    tail = tail[newline + 1:] if newline != -1 else b""
    return "[earlier log lines truncated]\n" + tail.decode("utf-8", errors="replace")


def _read_capped(path: Path, cap: int, label: str) -> bytes:
    with path.open("rb") as handle:
        data = handle.read(cap + 1)
    if len(data) > cap:
        raise ValueError(f"{label} exceeds the bounded read of {cap} bytes")
    return data


def dependency_pins(repo_root: Path) -> dict[str, Any]:
    """Engine contract pin and Unity package pins read from files only (Unity is never launched)."""
    pins: dict[str, Any] = {"engineContractPin": None, "engineContractPinSource": None,
                            "packagesManifest": None, "packagesLock": None, "gitPinnedPackages": [],
                            "engineSdkPackagePinned": False}
    envelope = repo_root / "Tools" / "UltraGem" / "engine_envelope.py"
    if envelope.is_file():
        found = re.search(r'^ENGINE_CONTRACT_SHA\s*=\s*"([0-9a-f]{40})"\s*$',
                          _read_capped(envelope, MAX_PIN_FILE_BYTES, "engine_envelope.py").decode("utf-8", "replace"),
                          re.MULTILINE)
        if found:
            pins["engineContractPin"] = found.group(1)
            pins["engineContractPinSource"] = "Tools/UltraGem/engine_envelope.py:ENGINE_CONTRACT_SHA"
    for relative, key in (("Packages/manifest.json", "packagesManifest"), ("Packages/packages-lock.json", "packagesLock")):
        path = repo_root / relative
        if not path.is_file():
            continue
        data = _read_capped(path, MAX_PIN_FILE_BYTES, relative)
        pins[key] = {"path": relative, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
        if key != "packagesManifest":
            continue
        try:
            dependencies = json.loads(data.decode("utf-8")).get("dependencies", {})
            if not isinstance(dependencies, dict):
                raise ValueError("dependencies is not an object")
        except (ValueError, AttributeError, UnicodeDecodeError, RecursionError):
            pins[key]["parseError"] = True
            continue
        for name, spec in sorted(dependencies.items()):
            if isinstance(spec, str) and "#" in spec and (".git" in spec or spec.startswith(("git", "https://"))):
                source, ref = spec.rsplit("#", 1)
                pins["gitPinnedPackages"].append({"package": name, "source": source, "gitRef": ref,
                                                  "pinnedToCommit": bool(_HEX40.fullmatch(ref))})
                if (_HEX40.fullmatch(ref) and ("engine" in name.lower() or "match3_engine" in source.lower())):
                    pins["engineSdkPackagePinned"] = True
    return pins


def run_python_suite(tests_dir: Path, *, timeout_seconds: int, scratch_dir: Path, repo_root: Path) -> dict[str, Any]:
    result_path = scratch_dir / f"outcomes-{time.monotonic_ns()}.json"
    argv = [sys.executable, "-I", "-B", "-c", _CHILD_RUNNER, str(tests_dir), str(result_path)]
    started, clock = _utc(), time.monotonic()
    try:
        completed = subprocess.run(argv, cwd=str(tests_dir.parent), capture_output=True, timeout=timeout_seconds,
                                   check=False)
        raw, returncode, timed_out = completed.stdout + completed.stderr, completed.returncode, False
    except subprocess.TimeoutExpired as exc:
        raw = (exc.stdout or b"") + (exc.stderr or b"")
        returncode, timed_out = None, True
    elapsed = round(time.monotonic() - clock, 3)
    # Redact the whole capture first, then cut at a line boundary, so no path can be split by the cut.
    raw = _cut_log_tail(redact_paths(raw.decode("utf-8", errors="replace"), repo_root),
                        MAX_LOG_BYTES).encode("utf-8")
    try:
        structured = json.loads(result_path.read_text(encoding="utf-8"))
        result_path.unlink()
    except (OSError, ValueError):
        structured = None
    parsed = summarize_run(raw.decode("utf-8", errors="replace").replace("\r\n", "\n"), structured, returncode)
    if timed_out:
        parsed["status"] = "UNKNOWN_TIMEOUT"
    return {"commandArgv": ["<python>", "-I", "-B", "-c", "<m14_reproducible_suite child runner>",
                            "<repo>/Tools/UltraGem/tests", "<outcomes.json>"],
            "startedUtc": started, "finishedUtc": _utc(), "wallSeconds": elapsed, "exitCode": returncode,
            "timedOut": timed_out, "rawLog": raw, **parsed}


def attach_unity_evidence(xml_path: Path | None, log_path: Path | None) -> dict[str, Any]:
    if xml_path is None and log_path is None:
        return {"status": "NOT_RUN",
                "reason": "Unity is not launched by this tool: repository CLAUDE.md records that a Unity Editor "
                          "startup launched adb.exe and forbids repeating it until a desktop-only startup is "
                          "verified.",
                "unityVersionRequired": "6000.6.5f1"}
    if xml_path is None or log_path is None:
        raise ValueError("Unity evidence needs both the NUnit XML and the Unity log")
    xml_bytes = _read_capped(xml_path, MAX_UNITY_XML_BYTES, "Unity NUnit XML")
    log_bytes = _read_capped(log_path, MAX_UNITY_LOG_BYTES, "Unity log")
    parsed = parse_nunit_xml(xml_bytes)
    completed = b"Test run completed. Exiting with code 0 (Ok)." in log_bytes
    return {"status": "ATTACHED_PROVENANCE_UNVERIFIED", "nunit": parsed,
            "nunitXmlSha256": hashlib.sha256(xml_bytes).hexdigest(),
            "unityLogSha256": hashlib.sha256(log_bytes).hexdigest(),
            "unityLogCompletionMarkerFound": completed}


def build_receipt(repo_root: Path, output_dir: Path, *, repeat: int = 1, timeout_seconds: int = 1_800,
                  allow_dirty: bool = False, unity_xml: Path | None = None,
                  unity_log: Path | None = None) -> dict[str, Any]:
    if type(repeat) is not int or not 1 <= repeat <= MAX_REPEAT:
        raise ValueError(f"repeat must be 1..{MAX_REPEAT}")
    if type(timeout_seconds) is not int or not 10 <= timeout_seconds <= MAX_TIMEOUT_SECONDS:
        raise ValueError("timeout must be 10..3600 seconds")
    repo_root = repo_root.resolve()
    tests_dir = repo_root / "Tools" / "UltraGem" / "tests"
    if not tests_dir.is_dir():
        raise ValueError("Tools/UltraGem/tests not found under repo root")
    output_dir = output_dir.resolve()
    if output_dir.exists():
        raise ValueError("output directory must not already exist (receipts are never overwritten)")
    if output_dir == repo_root or repo_root in output_dir.parents:
        raise ValueError("output directory must be outside the repository so the source stays clean")
    source_before = git_source_state(repo_root)
    if not source_before["cleanWorkingTree"] and not allow_dirty:
        raise ValueError("working tree is dirty; commit or use allow_dirty (receipt then NOT_REPRODUCIBLE)")
    manifest = input_manifest(repo_root)
    pins = dependency_pins(repo_root)
    unity = attach_unity_evidence(unity_xml, unity_log)
    output_dir.mkdir(parents=True)
    runs = [run_python_suite(tests_dir, timeout_seconds=timeout_seconds, scratch_dir=output_dir, repo_root=repo_root)
            for _ in range(repeat)]
    source_after = git_source_state(repo_root)
    manifest_after = input_manifest(repo_root)
    artifacts = {}
    run_records = []
    for index, run in enumerate(runs, start=1):
        name = f"python-suite-run{index}.log"
        (output_dir / name).write_bytes(run.pop("rawLog"))
        artifacts[name] = hashlib.sha256((output_dir / name).read_bytes()).hexdigest()
        outcomes = run.pop("outcomes")
        run_records.append({**run, "logFile": name, "logSha256": artifacts[name],
                            "categories": categorize(outcomes), "_outcomes": outcomes})
    identical = all(r["_outcomes"] == run_records[0]["_outcomes"] for r in run_records)
    outcome_file = "python-suite-outcomes.json"
    (output_dir / outcome_file).write_text(
        json.dumps({f"run{i}": r.pop("_outcomes") for i, r in enumerate(run_records, start=1)},
                   indent=2, sort_keys=True), encoding="utf-8")
    artifacts[outcome_file] = hashlib.sha256((output_dir / outcome_file).read_bytes()).hexdigest()
    manifest_file = "input-manifest.json"
    (output_dir / manifest_file).write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
    artifacts[manifest_file] = hashlib.sha256((output_dir / manifest_file).read_bytes()).hexdigest()
    reproducible = (source_before["cleanWorkingTree"] and source_after == source_before
                    and manifest_after["aggregateSha256"] == manifest["aggregateSha256"])
    all_pass = all(r["status"] == "PASS" for r in run_records)
    python_status = ("PASS" if all_pass and identical else "FAIL_OR_UNKNOWN" if not all_pass
                     else "NONDETERMINISTIC_OUTCOMES")
    receipt = {
        "taskId": TASK_ID,
        "resultStatus": "M14_007_LOCAL_EVIDENCE_PARTIAL",
        "createdUtc": _utc(),
        "sourceCommitSha": source_before["headSha"],
        "sourceStateBefore": source_before,
        "sourceStateAfter": source_after,
        "sourceReproducible": reproducible,
        "inputManifestFile": manifest_file,
        "inputAggregateSha256": manifest["aggregateSha256"],
        "inputFileCount": manifest["fileCount"],
        "environment": {"os": platform.system(), "osRelease": platform.release(), "osVersion": platform.version(),
                        "machine": platform.machine(), "pythonImplementation": platform.python_implementation(),
                        "pythonVersion": platform.python_version()},
        "passScope": PASS_SCOPE,
        "dependencyPins": pins,
        "pythonSuite": {"status": python_status, "statusScope": "LOCAL_PYTHON_SUITE_ONLY", "repeat": repeat, "outcomesIdenticalAcrossRuns": identical,
                        "outcomesFile": outcome_file, "runs": run_records},
        "unityEditMode": unity,
        "driveUploadStatus": "DRIVE_UPLOAD_PENDING",
        "engineStatus": "BLOCKED_ENG_M24",
        "solverNote": "Reference UltraGem tests only; the authoritative ENG-M24 solver is not part of this suite.",
        "unityPlayerBuildPerformed": False,
        "officialMilestonePass": False,
        "independentAuditPass": False,
        "releaseAuthorized": False,
    }
    receipt_file = "receipt.json"
    (output_dir / receipt_file).write_text(json.dumps(receipt, indent=2, sort_keys=True), encoding="utf-8")
    artifacts[receipt_file] = hashlib.sha256((output_dir / receipt_file).read_bytes()).hexdigest()
    (output_dir / "SHA256SUMS").write_text("".join(f"{digest}  {name}\n" for name, digest in sorted(artifacts.items())),
                                           encoding="utf-8")
    return receipt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="LFX-M14-007 reproducible local suite receipt.",
                                     epilog="exit codes: 0 = local Python suite PASS at a clean, reproducible source commit "
                                            "ONLY (not an LFX-M14 milestone PASS, not a Unity PASS, not an "
                                            "independent audit); 1 = otherwise; 2 = refused")
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--timeout", type=int, default=1_800)
    parser.add_argument("--allow-dirty", action="store_true")
    parser.add_argument("--unity-nunit-xml", type=Path)
    parser.add_argument("--unity-log", type=Path)
    args = parser.parse_args(argv)
    try:
        receipt = build_receipt(args.repo_root, args.output_dir, repeat=args.repeat, timeout_seconds=args.timeout,
                                allow_dirty=args.allow_dirty, unity_xml=args.unity_nunit_xml,
                                unity_log=args.unity_log)
    except Exception as exc:  # noqa: BLE001 - any failure is a clean refusal, never a traceback or PASS
        message = str(exc) if isinstance(exc, (ValueError, OSError)) else f"unexpected {type(exc).__name__}: {exc}"
        try:
            message = redact_paths(message, Path(args.repo_root).resolve())
        except Exception:  # noqa: BLE001
            message = redact_paths(message, Path.home())
        print(json.dumps({"taskId": TASK_ID, "resultStatus": "REFUSED", "error": message}, indent=2))
        return 2
    summary = {k: receipt[k] for k in ("taskId", "resultStatus", "sourceCommitSha", "sourceReproducible",
                                       "inputAggregateSha256")}
    summary["pythonSuite"] = {"status": receipt["pythonSuite"]["status"],
                              "runs": [{k: r[k] for k in ("status", "ranTests", "counts", "wallSeconds")
                                        if k in r} for r in receipt["pythonSuite"]["runs"]]}
    summary["unityEditMode"] = receipt["unityEditMode"]["status"]
    summary["passScope"] = PASS_SCOPE
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0 if receipt["sourceReproducible"] and receipt["pythonSuite"]["status"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
