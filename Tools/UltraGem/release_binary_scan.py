"""LFX-M14-005: fail-closed release-package leak scan (Factory/editor/tests/credentials/evidence).

Reads the bytes of a built game package (Android APK or AAB, iOS IPA) or a remote
content ZIP and reports any Level Factory, Unity editor, test-framework, source,
credential or audit-evidence material that must never ship to players. Streaming
and read-only: nothing is extracted to disk and no link is followed.

A clean result is a scan observation only. It is NOT release authorization, NOT
proof that the scanned bytes are the build that ships, and NOT a decompression of
Unity LZ4/LZMA AssetBundle blocks (markers inside those blocks stay NOT_VERIFIED).
Signing, store, ENG-M24, owner approval and independent audit gates remain open.

CLI exit codes: 0 clean (every member byte-scanned), 1 leak detected, 2 unscannable
or usage error (fail closed), 3 partial (no leak found, but Unity bundle members were
not decompressed, so the scan is incomplete). The library entry point
`scan_release_package` raises only ValueError for any scan failure.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import stat
import struct
import sys
import zipfile
import zlib
from pathlib import Path
from typing import Any, BinaryIO

TASK_ID = "LFX-M14-005"
# Bump when rules, limits or report fields change; recorded in publish-scan receipts.
SCANNER_VERSION = "lfx.m14_005.release_binary_scan.v4"
EXIT_CLEAN = 0
EXIT_LEAK = 1
EXIT_UNSCANNABLE = 2
EXIT_PARTIAL = 3
# Unity bundle container signatures whose (typically LZ4/LZMA) blocks are not decompressed.
_UNITY_BUNDLE_SIGNATURES = (b"UnityFS", b"UnityWeb", b"UnityRaw")
PACKAGE_KINDS = ("APK", "AAB", "IPA", "CONTENT_ZIP")

MAX_PACKAGE_BYTES = 4 * 1024 ** 3
# Path inputs up to this size are read once into memory so hashed and scanned bytes are identical.
MAX_IN_MEMORY_BYTES = 512 * 1024 ** 2
MAX_MEMBERS = 200_000
MAX_MEMBER_BYTES = 2 * 1024 ** 3
MAX_TOTAL_UNCOMPRESSED = 16 * 1024 ** 3
MAX_EXPANSION_RATIO = 1_000
MAX_NESTED_ARCHIVE_BYTES = 256 * 1024 ** 2
MAX_NESTING_DEPTH = 2
CHUNK = 1024 * 1024
OVERLAP = 512
_ALLOWED_ZIP_METHODS = {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
_ZIP_MAGIC = b"PK\x03\x04"
_NESTED_SUFFIXES = (".zip", ".jar", ".apk", ".aab", ".apks", ".obb")
_TEXT_SUFFIXES = (".json", ".xml", ".txt", ".plist", ".cfg", ".ini", ".yaml", ".yml",
                  ".properties", ".config", ".csv", ".strings")

# Layout markers proving the declared container type (anchors, not proofs of origin).
_LAYOUT = {
    "APK": re.compile(r"AndroidManifest\.xml\Z"),
    "AAB": re.compile(r"base/manifest/AndroidManifest\.xml\Z"),
    "IPA": re.compile(r"Payload/[^/]+\.app/Info\.plist\Z"),
}

# Path rules: (finding code, rule id, compiled regex over the lower-cased member path).
_PATH_RULES = (
    ("FACTORY_ASSEMBLY_OR_TOOL", "factory-binary",
     re.compile(r"(?:^|/)(?:match3factory|match3\.reference|match3reference|ultragem)[\w.-]*\.(?:dll|pdb|mdb|so|dylib)\Z")),
    ("FACTORY_ASSEMBLY_OR_TOOL", "factory-folder",
     re.compile(r"(?:^|/)(?:match3factory|ultragem|project-control|levelfactory|level-factory)(?:/|\Z)")),
    ("EDITOR_ASSEMBLY", "unity-editor-dll",
     re.compile(r"(?:^|/)unityeditor[\w.-]*\.dll\Z")),
    ("EDITOR_ASSEMBLY", "editor-suffix-dll",
     re.compile(r"(?:^|/)[\w.-]*\.editor(?:\.[\w-]+)*\.dll\Z")),
    ("TEST_FRAMEWORK_OR_ASSEMBLY", "test-framework",
     re.compile(r"(?:^|/)(?:nunit\.framework|unityengine\.testrunner|unity\.testtools[\w.-]*)\.dll\Z")),
    ("TEST_FRAMEWORK_OR_ASSEMBLY", "test-assembly",
     re.compile(r"(?:^|/)[\w.-]*[.-]tests?\.dll\Z")),
    ("SOURCE_OR_PROJECT_FILE", "source-extension",
     re.compile(r"\.(?:cs|py|pyc|pyo|asmdef|asmref|meta|unity|csproj|sln|ps1|sh|bat)\Z")),
    ("CREDENTIAL_FILE", "secret-extension",
     re.compile(r"\.(?:env|pem|key|p8|p12|pfx|jks|keystore|ppk)\Z")),
    ("CREDENTIAL_FILE", "secret-basename",
     re.compile(r"(?:^|/)(?:\.env(?:\.[\w-]+)?|id_rsa|id_ed25519|\.npmrc|\.netrc|\.git-credentials|"
                r"credentials(?:\.json)?|service[-_]account[\w.-]*\.json|secrets?(?:\.[\w-]+)?\.json)\Z")),
    ("EVIDENCE_OR_VCS", "vcs-or-control-folder",
     re.compile(r"(?:^|/)(?:\.git|\.github|\.claude|coordination|testresults)(?:/|\Z)")),
    ("EVIDENCE_OR_VCS", "evidence-file",
     re.compile(r"(?:^|/)(?:testresults[\w.-]*\.xml|[\w.-]+\.log|editor\.log|local-evidence[\w.-]*\.json)\Z")),
)

# Content rules over raw member bytes (all members) and text members only.
# Factory markers are case-insensitive; token formats below keep their exact published case.
_CONTENT_RULES = (
    ("FACTORY_CODE_MARKER", "factory-namespace", re.compile(rb"(?i)Match3Factory|Match3Reference|Match3\.Reference|UltraGem")),
    ("FACTORY_EVIDENCE_MARKER", "factory-evidence", re.compile(rb"(?i)BLOCKED_ENG_M24|LFX-M\d\d-\d{3}|project-control/")),
    ("CREDENTIAL_MARKER", "pem-private-key", re.compile(rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")),
    ("CREDENTIAL_MARKER", "aws-access-key-id", re.compile(rb"(?<![A-Z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Z0-9])")),
    ("CREDENTIAL_MARKER", "github-token", re.compile(rb"gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{22,}")),
    ("CREDENTIAL_MARKER", "slack-token", re.compile(rb"xox[abprs]-[A-Za-z0-9-]{10,}")),
    ("CREDENTIAL_MARKER", "google-api-key", re.compile(rb"AIza[0-9A-Za-z_\-]{35}")),
    ("CREDENTIAL_MARKER", "stripe-live-key", re.compile(rb"(?:sk|rk)_live_[0-9A-Za-z]{16,}")),
)
_TEXT_RULES = (
    ("CREDENTIAL_MARKER", "credential-assignment",
     re.compile(rb"""(?i)["'](?:api[_-]?key|secret|client[_-]?secret|password|private[_-]?key|access[_-]?token|"""
                rb"""refresh[_-]?token|auth[_-]?token)["']\s*[:=]\s*["'][^"'\s]{6,}""")),
    ("CREDENTIAL_MARKER", "bearer-token", re.compile(rb"(?i)bearer\s+[a-z0-9._~+/-]{20,}")),
)


# Every low-level failure while reading a package maps to the fail-closed unscannable path.
_UNREADABLE = (zipfile.BadZipFile, zipfile.LargeZipFile, EOFError, RuntimeError, NotImplementedError,
               zlib.error, struct.error, OSError, OverflowError, MemoryError)


def _error_name(exc: BaseException) -> str:
    module = type(exc).__module__
    return type(exc).__qualname__ if module == "builtins" else f"{module}.{type(exc).__qualname__}"


class _Scan:
    def __init__(self) -> None:
        self.findings: set[tuple[str, str, str]] = set()
        self.members = 0
        self.uncompressed = 0
        self.nested = 0
        self.unity_bundles: list[str] = []


def _safe_member_name(name: str) -> str:
    if (not name or "\x00" in name or "\\" in name or name.startswith("/")
            or re.match(r"[A-Za-z]:", name) or any(part == ".." for part in name.split("/"))):
        raise ValueError(f"unsafe package member path: {name!r}")
    return name


def _scan_stream(stream: BinaryIO, path: str, size: int, depth: int, scan: _Scan) -> None:
    lower = path.lower()
    text_member = lower.endswith(_TEXT_SUFFIXES)
    rules = _CONTENT_RULES + (_TEXT_RULES if text_member else ())
    nested_candidate = lower.endswith(_NESTED_SUFFIXES)
    buffer = bytearray() if nested_candidate else None
    tail = b""
    read = 0
    first = True
    while chunk := stream.read(CHUNK):
        read += len(chunk)
        if read > size or read > MAX_MEMBER_BYTES:
            raise ValueError(f"package member decompressed beyond its declared size: {path}")
        if first:
            first = False
            if chunk.startswith(_UNITY_BUNDLE_SIGNATURES):
                scan.unity_bundles.append(path)
            if chunk.startswith(_ZIP_MAGIC) and buffer is None:
                buffer = bytearray()
        if buffer is not None:
            if len(buffer) + len(chunk) > MAX_NESTED_ARCHIVE_BYTES:
                raise ValueError(f"nested archive exceeds the bounded scan budget: {path}")
            buffer.extend(chunk)
        window = tail + chunk
        for code, rule, pattern in rules:
            if pattern.search(window):
                scan.findings.add((code, path, rule))
        tail = window[-OVERLAP:]
    if read != size:
        raise ValueError(f"package member length differs from its directory entry: {path}")
    if buffer is not None and bytes(buffer[:4]) == _ZIP_MAGIC:
        if depth >= MAX_NESTING_DEPTH:
            raise ValueError(f"nested archive depth exceeds bounded scan: {path}")
        scan.nested += 1
        _scan_zip(io.BytesIO(bytes(buffer)), path + "!/", depth + 1, scan)


def _scan_zip(handle: BinaryIO | str, prefix: str, depth: int, scan: _Scan) -> list[str]:
    try:
        with zipfile.ZipFile(handle) as archive:
            infos = archive.infolist()
            if not infos:
                raise ValueError(f"empty package archive: {prefix or 'root'}")
            names = [info.filename for info in infos]
            if len(set(names)) != len(names):
                raise ValueError(f"duplicate package member names: {prefix or 'root'}")
            for info in infos:
                name = _safe_member_name(info.filename)
                scan.members += 1
                if scan.members > MAX_MEMBERS:
                    raise ValueError("package member count exceeds bounded scan")
                path = prefix + name
                mode = (info.external_attr >> 16) & 0xFFFF
                if info.create_system == 3 and stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR):
                    raise ValueError(f"symbolic link or special package member cannot be audited: {path}")
                lower = path.lower()
                for code, rule, pattern in _PATH_RULES:
                    if pattern.search(lower.rstrip("/")):
                        scan.findings.add((code, path, rule))
                if info.is_dir():
                    continue
                if info.flag_bits & 0x1:
                    raise ValueError(f"encrypted package member cannot be audited: {path}")
                if info.compress_type not in _ALLOWED_ZIP_METHODS:
                    raise ValueError(f"unsupported compression cannot be audited: {path}")
                if info.file_size > MAX_MEMBER_BYTES:
                    raise ValueError(f"package member exceeds bounded scan: {path}")
                if info.file_size and (info.compress_size == 0
                                       or info.file_size > MAX_EXPANSION_RATIO * info.compress_size):
                    raise ValueError(f"package member expansion ratio exceeds budget: {path}")
                scan.uncompressed += info.file_size
                if scan.uncompressed > MAX_TOTAL_UNCOMPRESSED:
                    raise ValueError("package uncompressed total exceeds bounded scan")
                with archive.open(info) as stream:
                    _scan_stream(stream, path, info.file_size, depth, scan)
            return names
    except _UNREADABLE as exc:
        raise ValueError(f"invalid, truncated, corrupt or unreadable package archive: {prefix or 'root'}"
                         f" ({_error_name(exc)})") from exc


def _sha256_handle(handle: BinaryIO) -> tuple[str, int]:
    handle.seek(0)
    digest = hashlib.sha256()
    size = 0
    while chunk := handle.read(CHUNK):
        size += len(chunk)
        digest.update(chunk)
    handle.seek(0)
    return digest.hexdigest(), size


def _scan_handle(handle: BinaryIO, package_kind: str) -> tuple[_Scan, list[str]]:
    scan = _Scan()
    names = _scan_zip(handle, "", 0, scan)
    layout = _LAYOUT.get(package_kind)
    if layout is not None and not any(layout.fullmatch(name) for name in names):
        raise ValueError(f"package layout does not match declared kind {package_kind}")
    return scan, names


def _scan_source(source: bytes | str | os.PathLike[str], package_kind: str) -> tuple[str, int, _Scan, bool]:
    """Returns (sha256, size, scan, single_buffer). Hash and scan always cover the same bytes:
    bytes and path inputs up to MAX_IN_MEMORY_BYTES are scanned from one in-memory copy; a
    larger file is scanned through one open handle and re-hashed afterwards, and any change
    during the scan fails closed."""
    if isinstance(source, bytes):
        if not 1 <= len(source) <= MAX_PACKAGE_BYTES:
            raise ValueError("bounded package bytes are required")
        scan, _ = _scan_handle(io.BytesIO(source), package_kind)
        return hashlib.sha256(source).hexdigest(), len(source), scan, True
    if not isinstance(source, (str, os.PathLike)):
        raise ValueError("package bytes or a file path are required")
    path = Path(source)
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError("package path must be a regular, non-symlink file")
        with path.open("rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            if not 1 <= size <= MAX_PACKAGE_BYTES:
                raise ValueError("package file size outside bounded scan")
            if size <= MAX_IN_MEMORY_BYTES:
                data = handle.read(MAX_IN_MEMORY_BYTES + 1)
                if len(data) != size:
                    raise ValueError("package file changed while being read")
                scan, _ = _scan_handle(io.BytesIO(data), package_kind)
                return hashlib.sha256(data).hexdigest(), size, scan, True
            before = _sha256_handle(handle)
            scan, _ = _scan_handle(handle, package_kind)
            if _sha256_handle(handle) != before or before[1] != size:
                raise ValueError("package file changed during scan")
            return before[0], size, scan, False
    except _UNREADABLE as exc:
        raise ValueError(f"package file cannot be read ({_error_name(exc)})") from exc


def scan_release_package(source: bytes | str | os.PathLike[str], *, package_kind: str) -> dict[str, Any]:
    """Scan one package. Any scan failure raises ValueError only (fail closed)."""
    try:
        return _scan_release_package(source, package_kind=package_kind)
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001 - library contract: ValueError is the only failure type
        raise ValueError(f"unexpected scan failure ({_error_name(exc)}): {exc}") from exc


def _scan_release_package(source: bytes | str | os.PathLike[str], *, package_kind: str) -> dict[str, Any]:
    if package_kind not in PACKAGE_KINDS:
        raise ValueError(f"package_kind must be one of {PACKAGE_KINDS}")
    sha256, size, scan, single_buffer = _scan_source(source, package_kind)
    findings = [{"code": code, "path": path, "rule": rule} for code, path, rule in sorted(scan.findings)]
    counts: dict[str, int] = {}
    for item in findings:
        counts[item["code"]] = counts.get(item["code"], 0) + 1
    if findings:
        status = "RELEASE_PACKAGE_LEAK_DETECTED"
    elif scan.unity_bundles:
        status = "NO_FACTORY_LEAK_DETECTED_PARTIAL_UNITY_BUNDLES_NOT_SCANNED"
    else:
        status = "NO_FACTORY_LEAK_DETECTED_SCAN_ONLY"
    return {
        "taskId": TASK_ID,
        "resultStatus": status,
        "packageKind": package_kind,
        "packageSha256": sha256,
        "packageBytes": size,
        "hashAndScanFromSingleBuffer": single_buffer,
        "memberCount": scan.members,
        "scannedUncompressedBytes": scan.uncompressed,
        "nestedArchivesScanned": scan.nested,
        "findings": findings,
        "findingCounts": dict(sorted(counts.items())),
        "unityBundleMembersNotDecompressed": sorted(scan.unity_bundles),
        "limitations": [
            "Unity bundle (UnityFS, UnityWeb, UnityRaw) LZ4/LZMA blocks are byte-scanned but not decompressed; "
            "markers inside compressed blocks are NOT_VERIFIED.",
            "Nested archives are recursed only when the member starts with a ZIP local-file header; "
            "prefixed or self-extracting archives are byte-scanned only.",
            "Generic credential-assignment and bearer rules run on text-suffix members only.",
            "Native code is byte-scanned for marker strings only; stripped or obfuscated names are NOT_VERIFIED.",
            "A clean scan does not prove the scanned bytes are the build distributed to players.",
        ],
        "engineStatus": "BLOCKED_ENG_M24",
        "realShippedBuildProvenanceVerified": False,
        "signedPackageVerified": False,
        "releaseAuthorized": False,
        # REMOTE_BUNDLE_SCAN_AT_PUBLISH was dropped in v4: m14_publish_scan scans every Factory
        # content bundle before it is staged (CDN/R2 publishing itself is still NOT_VERIFIED).
        "remainingGates": ["REAL_APK_AAB_IPA_EXPORT_AND_SCAN", "ENG_M24", "OWNER_APPROVAL",
                           "INDEPENDENT_AUDIT"],
    }


def exit_code_for_report(report: dict[str, Any]) -> int:
    """CLI exit code for a report from scan_release_package (0 clean, 1 leak, 3 partial)."""
    if report["findings"]:
        return EXIT_LEAK
    return EXIT_PARTIAL if report["unityBundleMembersNotDecompressed"] else EXIT_CLEAN


class _UsageError(Exception):
    pass


class _JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # argparse would print text and exit 2
        raise _UsageError(message)


def _unscannable(error: str) -> int:
    print(json.dumps({"taskId": TASK_ID, "resultStatus": "UNSCANNABLE_FAIL_CLOSED",
                      "error": error, "releaseAuthorized": False}, indent=2))
    return EXIT_UNSCANNABLE


def main(argv: list[str] | None = None) -> int:
    parser = _JsonArgumentParser(
        description="LFX-M14-005 offline release-package leak scan.",
        epilog="exit codes: 0 clean (all members scanned), 1 leak detected, "
               "2 unscannable or usage error (fail closed), "
               "3 partial (no leak found, Unity bundle members not decompressed)")
    parser.add_argument("--kind", required=True, choices=PACKAGE_KINDS)
    parser.add_argument("package", type=Path)
    try:
        args = parser.parse_args(argv)
    except _UsageError as exc:
        return _unscannable(f"usage error: {exc}")
    try:
        report = scan_release_package(args.package, package_kind=args.kind)
    except Exception as exc:  # noqa: BLE001 - any failure is unscannable, never a leak/clean verdict
        return _unscannable(str(exc) if isinstance(exc, ValueError) else f"unexpected {type(exc).__name__}: {exc}")
    print(json.dumps(report, indent=2, sort_keys=True))
    return exit_code_for_report(report)


if __name__ == "__main__":
    sys.exit(main())
