"""LFX-M14-005: fail-closed leak scan of every Factory content bundle before it is staged.

A Factory release (MATCH3-CONTENT-V1 canonical manifest, its signature and its payload files)
is packed into one deterministic in-memory CONTENT_ZIP - exactly the bytes the Factory would
publish - and scanned with ``release_binary_scan``. Staging is allowed only when the scan is
POSITIVELY affirmed clean: scanner exit code 0 AND a report that parses and matches the
bundle (status, empty findings, no unscanned Unity bundles, same SHA-256, same member count,
counted the way the scanner counts them, nested archives included).
Everything else refuses: exit 1 (leak), 2 (unscannable), 3 (partial: Unity bundle blocks not
decompressed), any exception, a missing or malformed report.

A clean scan of the real scanner yields a ``ScannedRelease``: the verified release, the
payload bytes that were scanned and the scan record, sealed with a module-private token.
``require_scan_attestation`` (used by ``m14_ota_replay.factory_promote``, the only Factory
promote path) re-checks the seal, the record (clean, real scanner, same scanner version and
source hash) and that the release's manifest, signature and payload bytes rebuild exactly the
bundle that was scanned. Like ``ecm.VerifiedRelease`` this is a MISUSE GUARD for in-process
code, NOT a security boundary: code that reaches ``_ATTESTATION_SEAL`` can mint an attestation.
``ecm.promote`` itself (the Engine-mirror planner) does not know about scans; calling it
directly skips this guard, so Factory code must promote through ``factory_promote``.

Scope: a scan observation at Factory staging time, offline, on bytes held in memory. It is
NOT a scan of a real APK/AAB/IPA, does NOT decompress UnityFS blocks, does NOT publish to a
CDN/R2 and does NOT authorize a release.
"""
from __future__ import annotations

import hashlib
import io
import json
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Mapping

import engine_content_manifest as ecm
import release_binary_scan as rbs

PACKAGE_KIND = "CONTENT_ZIP"
MANIFEST_MEMBER = "MATCH3-CONTENT-V1.manifest"
SIGNATURE_MEMBER = "MATCH3-CONTENT-V1.signature"
_ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)
# ZipInfo.create_system defaults to 0 on Windows and 3 elsewhere; pinning it keeps the bundle
# bytes (and so bundleSha256) identical on every OS.
ZIP_CREATE_SYSTEM = 0
_ZIP_LOCAL_HEADER = b"PK\x03\x04"
_CLEAN_STATUS = "NO_FACTORY_LEAK_DETECTED_SCAN_ONLY"
REFUSED = "PUBLISH_SCAN_REFUSED"
ATTESTATION_REFUSED = "SCAN_ATTESTATION_REFUSED"


def _source_sha256(path: str) -> str:
    # CRLF -> LF so the hash equals the committed (LF) file on every OS checkout.
    return hashlib.sha256(Path(path).read_bytes().replace(b"\r\n", b"\n")).hexdigest()


# Hashed once, at import: the scanner source this process loaded.
SCANNER_SOURCE_SHA256 = _source_sha256(rbs.__file__)


def scanner_source_sha256() -> str:
    """SHA-256 of release_binary_scan.py (LF-normalized), computed once at import."""
    return SCANNER_SOURCE_SHA256


class PublishScanRefused(ecm.ContentManifestError):
    """Staging refused by the publish-time leak scan; ``record`` holds the scan record."""

    def __init__(self, record: dict[str, Any]) -> None:
        super().__init__(REFUSED, record["reason"])
        self.record = record


def bundle_bytes(canonical: bytes, signature: bytes, files: Mapping[str, bytes]) -> bytes:
    """Deterministic CONTENT_ZIP: manifest, signature, then payload files sorted by path."""
    members = [(MANIFEST_MEMBER, canonical), (SIGNATURE_MEMBER, signature)]
    members += sorted(files.items())
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, data in members:
            if not isinstance(name, str) or not isinstance(data, (bytes, bytearray)):
                raise ecm.ContentManifestError("PUBLISH_BUNDLE_INVALID_MEMBER", repr(name))
            info = zipfile.ZipInfo(name, date_time=_ZIP_EPOCH)
            info.create_system = ZIP_CREATE_SYSTEM
            info.external_attr = 0o644 << 16
            archive.writestr(info, bytes(data))
    return out.getvalue()


def scanner_member_count(bundle: bytes) -> int:
    """Members ``release_binary_scan`` counts in ``bundle``.

    Same rule as the scanner: every member of the archive, plus - recursively, up to
    ``rbs.MAX_NESTING_DEPTH`` - every member of each non-directory member whose bytes start
    with a ZIP local-file header. Raises ValueError where the scanner would refuse to recurse.
    """
    def count(data: bytes, depth: int) -> int:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            total = 0
            for info in archive.infolist():
                total += 1
                if info.is_dir():
                    continue
                member = archive.read(info)
                if member[:4] == _ZIP_LOCAL_HEADER:
                    if depth >= rbs.MAX_NESTING_DEPTH:
                        raise ValueError("nested archive depth exceeds bounded scan")
                    total += count(member, depth + 1)
            return total
    return count(bytes(bundle), 0)


def _expected_members(bundle: bytes) -> int | None:
    try:
        return scanner_member_count(bundle)
    except Exception:  # noqa: BLE001 - unknown count never matches a report
        return None


def _check_report(report: Any, bundle_sha: str, members: int | None) -> str | None:
    """None when the report positively affirms a clean scan of this bundle, else the reason."""
    if report is None:
        return "SCANNER_RESULT_MISSING"
    if not isinstance(report, dict):
        return "SCANNER_REPORT_NOT_A_DICT"
    if members is None:
        return "EXPECTED_MEMBER_COUNT_UNAVAILABLE"
    expected = {
        "taskId": rbs.TASK_ID, "resultStatus": _CLEAN_STATUS, "packageKind": PACKAGE_KIND,
        "packageSha256": bundle_sha, "memberCount": members, "findings": [],
        "unityBundleMembersNotDecompressed": [], "releaseAuthorized": False,
    }
    for key, value in expected.items():
        if key not in report:
            return f"SCANNER_REPORT_FIELD_MISSING:{key}"
        if type(report[key]) is not type(value) or report[key] != value:
            return f"SCANNER_REPORT_FIELD_MISMATCH:{key}"
    return None


def scan_bundle(canonical: bytes, signature: bytes, files: Mapping[str, bytes], *,
                scanner: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Scan one Factory bundle. Returns the record when clean; raises PublishScanRefused.

    ``scanner`` replaces the real scanner (tests only). The record then says
    ``scannerInjected: true`` and claims no scanner version or source hash, and
    ``require_scan_attestation`` refuses to promote on it.
    """
    injected = scanner is not None
    scan = scanner if injected else rbs.scan_release_package
    bundle = bundle_bytes(canonical, signature, files)
    bundle_sha = hashlib.sha256(bundle).hexdigest()
    record: dict[str, Any] = {
        "scannerInjected": injected,
        "scannerVersion": None if injected else rbs.SCANNER_VERSION,
        "scannerSourceSha256": None if injected else SCANNER_SOURCE_SHA256,
        "packageKind": PACKAGE_KIND,
        "bundleSha256": bundle_sha,
        "bundleBytes": len(bundle),
        "files": [{"path": p, "sha256": hashlib.sha256(bytes(b)).hexdigest()}
                  for p, b in sorted(files.items())],
        "clean": False,
    }
    try:
        report = scan(bundle, package_kind=PACKAGE_KIND)
    except ValueError as exc:
        record.update(exitCode=rbs.EXIT_UNSCANNABLE, reason="UNSCANNABLE",
                      detail=str(exc)[:300], resultStatus="UNSCANNABLE_FAIL_CLOSED")
        raise PublishScanRefused(record) from exc
    except Exception as exc:  # noqa: BLE001 - any scanner failure refuses staging
        record.update(exitCode=rbs.EXIT_UNSCANNABLE,
                      reason=f"UNSCANNABLE_UNEXPECTED_{type(exc).__name__}",
                      detail=str(exc)[:300], resultStatus="UNSCANNABLE_FAIL_CLOSED")
        raise PublishScanRefused(record) from exc
    if not isinstance(report, dict) or "findings" not in report \
            or "unityBundleMembersNotDecompressed" not in report:
        record.update(exitCode=None, reason=_check_report(report, bundle_sha,
                                                          _expected_members(bundle))
                      or "SCANNER_REPORT_INVALID", resultStatus=None)
        raise PublishScanRefused(record)
    try:
        exit_code = rbs.exit_code_for_report(report)
    except Exception as exc:  # noqa: BLE001
        record.update(exitCode=None, reason=f"SCANNER_REPORT_INVALID_{type(exc).__name__}",
                      resultStatus=report.get("resultStatus"))
        raise PublishScanRefused(record) from exc
    record.update(exitCode=exit_code, resultStatus=report.get("resultStatus"),
                  findingCounts=report.get("findingCounts"))
    if exit_code == rbs.EXIT_LEAK:
        record["reason"] = "LEAK_DETECTED"
        record["findings"] = report["findings"]
        raise PublishScanRefused(record)
    if exit_code == rbs.EXIT_PARTIAL:
        record["reason"] = "PARTIAL_UNITY_BUNDLES_NOT_DECOMPRESSED"
        record["unityBundleMembersNotDecompressed"] = report["unityBundleMembersNotDecompressed"]
        raise PublishScanRefused(record)
    if exit_code != rbs.EXIT_CLEAN:
        record["reason"] = f"SCANNER_EXIT_{exit_code}"
        raise PublishScanRefused(record)
    reason = _check_report(report, bundle_sha, _expected_members(bundle))
    if reason is not None:
        record["reason"] = reason
        raise PublishScanRefused(record)
    record.update(reason="CLEAN_AFFIRMED", clean=True)
    return record


_ATTESTATION_SEAL = object()


class ScanAttestationRefused(ecm.ContentManifestError):
    """Promotion refused: no valid clean-scan attestation; ``reason`` says why."""

    def __init__(self, reason: str) -> None:
        super().__init__(ATTESTATION_REFUSED, reason)
        self.reason = reason


@dataclass(frozen=True)
class ScannedRelease:
    """A verified release plus the clean publish-time scan of exactly its bytes.

    Built only by ``attest`` after ``scan_bundle`` affirmed clean. Misuse guard, not a security
    boundary (see the module docstring).
    """
    release: ecm.VerifiedRelease
    files: Mapping[str, bytes]
    record_json: str
    _seal: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._seal is not _ATTESTATION_SEAL:
            raise ScanAttestationRefused("UNATTESTED_RELEASE")
        object.__setattr__(self, "files", MappingProxyType(
            {p: bytes(b) for p, b in self.files.items()}))

    @property
    def scan_record(self) -> dict[str, Any]:
        return json.loads(self.record_json)


def attest(release: ecm.VerifiedRelease, files: Mapping[str, bytes],
           record: dict[str, Any]) -> ScannedRelease:
    """Seal a verified release with its scan record; re-checked before it is returned."""
    scanned = ScannedRelease(release, dict(files), json.dumps(record, sort_keys=True),
                             _ATTESTATION_SEAL)
    require_scan_attestation(scanned)
    return scanned


def _attestation_problem(scanned: Any) -> str | None:
    if not isinstance(scanned, ScannedRelease) or scanned._seal is not _ATTESTATION_SEAL:
        return "UNATTESTED_RELEASE"
    release = scanned.release
    if not ecm.is_sealed_release(release):
        return "RELEASE_NOT_VERIFIED"
    try:
        record = json.loads(scanned.record_json)
    except (TypeError, ValueError):
        return "SCAN_RECORD_UNREADABLE"
    if not isinstance(record, dict) or record.get("clean") is not True \
            or record.get("reason") != "CLEAN_AFFIRMED" \
            or record.get("exitCode") != rbs.EXIT_CLEAN:
        return "SCAN_NOT_AFFIRMED_CLEAN"
    if record.get("scannerInjected") is not False:
        return "SCAN_BY_INJECTED_SCANNER"
    if (record.get("scannerVersion") != rbs.SCANNER_VERSION
            or record.get("scannerSourceSha256") != SCANNER_SOURCE_SHA256):
        return "SCANNER_IDENTITY_MISMATCH"
    files = dict(scanned.files)
    if {p: hashlib.sha256(b).hexdigest() for p, b in files.items()} \
            != dict(release.file_digests):
        return "SCANNED_FILES_DIFFER_FROM_RELEASE"
    try:
        rebuilt = bundle_bytes(release.manifest.canonical_bytes(), release.signature, files)
    except Exception:  # noqa: BLE001
        return "BUNDLE_NOT_REBUILDABLE"
    if hashlib.sha256(rebuilt).hexdigest() != record.get("bundleSha256"):
        return "SCANNED_BUNDLE_DIFFERS_FROM_RELEASE"
    return None


def require_scan_attestation(scanned: Any) -> ecm.VerifiedRelease:
    """Return the verified release if ``scanned`` is a valid clean-scan attestation of it."""
    problem = _attestation_problem(scanned)
    if problem is not None:
        raise ScanAttestationRefused(problem)
    return scanned.release
