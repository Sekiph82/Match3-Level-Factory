"""LFX-M14-005: fail-closed leak scan of every Factory content bundle before it is staged.

A Factory release (MATCH3-CONTENT-V1 canonical manifest, its signature and its payload files)
is packed into one deterministic in-memory CONTENT_ZIP - exactly the bytes the Factory would
publish - and scanned with ``release_binary_scan``. Staging is allowed only when the scan is
POSITIVELY affirmed clean: scanner exit code 0 AND a report that parses and matches the
bundle (status, empty findings, no unscanned Unity bundles, same SHA-256, same member count).
Everything else refuses: exit 1 (leak), 2 (unscannable), 3 (partial: Unity bundle blocks not
decompressed), any exception, a missing or malformed report.

Scope: a scan observation at Factory staging time, offline, on bytes held in memory. It is
NOT a scan of a real APK/AAB/IPA, does NOT decompress UnityFS blocks, does NOT publish to a
CDN/R2 and does NOT authorize a release.
"""
from __future__ import annotations

import hashlib
import io
import zipfile
from pathlib import Path
from typing import Any, Callable, Mapping

import engine_content_manifest as ecm
import release_binary_scan as rbs

PACKAGE_KIND = "CONTENT_ZIP"
MANIFEST_MEMBER = "MATCH3-CONTENT-V1.manifest"
SIGNATURE_MEMBER = "MATCH3-CONTENT-V1.signature"
_ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)
_CLEAN_STATUS = "NO_FACTORY_LEAK_DETECTED_SCAN_ONLY"
REFUSED = "PUBLISH_SCAN_REFUSED"


def scanner_source_sha256() -> str:
    return hashlib.sha256(Path(rbs.__file__).read_bytes()).hexdigest()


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
            info.external_attr = 0o644 << 16
            archive.writestr(info, bytes(data))
    return out.getvalue()


def _check_report(report: Any, bundle_sha: str, members: int) -> str | None:
    """None when the report positively affirms a clean scan of this bundle, else the reason."""
    if report is None:
        return "SCANNER_RESULT_MISSING"
    if not isinstance(report, dict):
        return "SCANNER_REPORT_NOT_A_DICT"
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
    """Scan one Factory bundle. Returns the record when clean; raises PublishScanRefused."""
    scan = rbs.scan_release_package if scanner is None else scanner
    bundle = bundle_bytes(canonical, signature, files)
    bundle_sha = hashlib.sha256(bundle).hexdigest()
    record: dict[str, Any] = {
        "scannerVersion": rbs.SCANNER_VERSION,
        "scannerSourceSha256": scanner_source_sha256(),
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
        record.update(exitCode=None, reason=_check_report(report, bundle_sha, len(files) + 2)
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
    reason = _check_report(report, bundle_sha, len(files) + 2)
    if reason is not None:
        record["reason"] = reason
        raise PublishScanRefused(record)
    record.update(reason="CLEAN_AFFIRMED", clean=True)
    return record
