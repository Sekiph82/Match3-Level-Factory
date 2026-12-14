"""LFX-M14-005: fail-closed release-package leak scan (Factory/editor/tests/credentials/evidence).

Reads the bytes of a built game package (Android APK or AAB, iOS IPA) or a remote
content ZIP and reports any Level Factory, Unity editor, test-framework, source,
credential or audit-evidence material that must never ship to players. Streaming
and read-only: nothing is extracted to disk and no link is followed.

A clean result is a scan observation only. It is NOT release authorization, NOT
proof that the scanned bytes are the build that ships, and NOT a decompression of
Unity LZ4/LZMA AssetBundle blocks (markers inside those blocks stay NOT_VERIFIED).
Signing, store, ENG-M24, owner approval and independent audit gates remain open.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import stat
import sys
import zipfile
from pathlib import Path
from typing import Any, BinaryIO

TASK_ID = "LFX-M14-005"
PACKAGE_KINDS = ("APK", "AAB", "IPA", "CONTENT_ZIP")

MAX_PACKAGE_BYTES = 4 * 1024 ** 3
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
_CONTENT_RULES = (
    ("FACTORY_CODE_MARKER", "factory-namespace", re.compile(rb"Match3Factory|Match3Reference|Match3\.Reference|UltraGem")),
    ("FACTORY_EVIDENCE_MARKER", "factory-evidence", re.compile(rb"BLOCKED_ENG_M24|LFX-M\d\d-\d{3}|project-control/")),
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
            if chunk.startswith(b"UnityFS"):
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
    except (zipfile.BadZipFile, zipfile.LargeZipFile, EOFError, RuntimeError, NotImplementedError) as exc:
        raise ValueError(f"invalid, truncated or corrupt package archive: {prefix or 'root'}") from exc


def _digest(source: bytes | Path) -> tuple[str, int]:
    if isinstance(source, bytes):
        return hashlib.sha256(source).hexdigest(), len(source)
    digest = hashlib.sha256()
    size = 0
    with source.open("rb") as handle:
        while chunk := handle.read(CHUNK):
            size += len(chunk)
            digest.update(chunk)
    return digest.hexdigest(), size


def scan_release_package(source: bytes | str | os.PathLike[str], *, package_kind: str) -> dict[str, Any]:
    """Scan one package. Unscannable or malformed input raises ValueError (fail closed)."""
    if package_kind not in PACKAGE_KINDS:
        raise ValueError(f"package_kind must be one of {PACKAGE_KINDS}")
    if isinstance(source, bytes):
        if not 1 <= len(source) <= MAX_PACKAGE_BYTES:
            raise ValueError("bounded package bytes are required")
        payload: bytes | Path = source
        handle: BinaryIO | str = io.BytesIO(source)
    elif isinstance(source, (str, os.PathLike)):
        path = Path(source)
        if path.is_symlink() or not path.is_file():
            raise ValueError("package path must be a regular, non-symlink file")
        if not 1 <= path.stat().st_size <= MAX_PACKAGE_BYTES:
            raise ValueError("package file size outside bounded scan")
        payload = path
        handle = str(path)
    else:
        raise ValueError("package bytes or a file path are required")
    sha256, size = _digest(payload)
    scan = _Scan()
    names = _scan_zip(handle, "", 0, scan)
    layout = _LAYOUT.get(package_kind)
    if layout is not None and not any(layout.fullmatch(name) for name in names):
        raise ValueError(f"package layout does not match declared kind {package_kind}")
    findings = [{"code": code, "path": path, "rule": rule} for code, path, rule in sorted(scan.findings)]
    counts: dict[str, int] = {}
    for item in findings:
        counts[item["code"]] = counts.get(item["code"], 0) + 1
    return {
        "taskId": TASK_ID,
        "resultStatus": "RELEASE_PACKAGE_LEAK_DETECTED" if findings else "NO_FACTORY_LEAK_DETECTED_SCAN_ONLY",
        "packageKind": package_kind,
        "packageSha256": sha256,
        "packageBytes": size,
        "memberCount": scan.members,
        "scannedUncompressedBytes": scan.uncompressed,
        "nestedArchivesScanned": scan.nested,
        "findings": findings,
        "findingCounts": dict(sorted(counts.items())),
        "unityBundleMembersNotDecompressed": sorted(scan.unity_bundles),
        "limitations": [
            "Unity AssetBundle (UnityFS) LZ4/LZMA blocks are byte-scanned but not decompressed; "
            "markers inside compressed blocks are NOT_VERIFIED.",
            "Native code is byte-scanned for marker strings only; stripped or obfuscated names are NOT_VERIFIED.",
            "A clean scan does not prove the scanned bytes are the build distributed to players.",
        ],
        "engineStatus": "BLOCKED_ENG_M24",
        "realShippedBuildProvenanceVerified": False,
        "signedPackageVerified": False,
        "releaseAuthorized": False,
        "remainingGates": ["REAL_APK_AAB_IPA_EXPORT_AND_SCAN", "REMOTE_BUNDLE_SCAN_AT_PUBLISH",
                           "ENG_M24", "OWNER_APPROVAL", "INDEPENDENT_AUDIT"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="LFX-M14-005 offline release-package leak scan.")
    parser.add_argument("--kind", required=True, choices=PACKAGE_KINDS)
    parser.add_argument("package", type=Path)
    args = parser.parse_args(argv)
    try:
        report = scan_release_package(args.package, package_kind=args.kind)
    except ValueError as exc:
        print(json.dumps({"taskId": TASK_ID, "resultStatus": "UNSCANNABLE_FAIL_CLOSED",
                          "error": str(exc), "releaseAuthorized": False}, indent=2))
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 1 if report["findings"] else 0


if __name__ == "__main__":
    sys.exit(main())
