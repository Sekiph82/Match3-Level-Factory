"""LFX-M14-005 release-package leak scan: positive, negative and abuse cases.

Key-like fixtures (PEM header, access key id, GitHub and Stripe token prefixes) are assembled
from parts at runtime, so this file holds no literal that a secret scanner would flag.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import random
import stat
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parents[1]
sys.path.insert(0, str(ROOT))

import release_binary_scan as rbs
from release_binary_scan import scan_release_package

ENGINE_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "engine_m20_010"


def pem_private_key_header(kind: bytes) -> bytes:
    """A PEM private-key header line assembled from parts (never committed whole)."""
    return b"-" * 5 + b"BEGIN " + kind + b" " + b"PRIVATE" + b" KEY" + b"-" * 5


def noise(size: int, seed: int = 7) -> bytes:
    return random.Random(seed).randbytes(size)


def make_zip(members: dict[str, bytes], compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def il2cpp_metadata(*names: bytes) -> bytes:
    return b"\xaf\x1b\xb1\xfa" + noise(256, 3) + b"\x00".join(
        (b"Assembly-CSharp", b"UnityEngine.CoreModule", b"Match3.Engine", *names)) + noise(256, 4)


def engine_content() -> dict[str, bytes]:
    return {f"levels/{name}": (ENGINE_FIXTURES / name).read_bytes()
            for name in ("valid_level.json", "valid_world.json", "valid_event.json")}


def apk_members() -> dict[str, bytes]:
    members = {
        "AndroidManifest.xml": b"\x03\x00\x08\x00" + noise(512, 1),
        "classes.dex": b"dex\n035\x00" + noise(2048, 2),
        "resources.arsc": noise(1024, 5),
        "META-INF/MANIFEST.MF": b"Manifest-Version: 1.0\r\nCreated-By: test\r\n",
        "META-INF/CERT.RSA": noise(700, 6),
        "lib/arm64-v8a/libil2cpp.so": b"\x7fELF" + noise(4096, 8),
        "lib/arm64-v8a/libunity.so": b"\x7fELF" + noise(4096, 9),
        "assets/bin/Data/Managed/Metadata/global-metadata.dat": il2cpp_metadata(),
        "assets/bin/Data/data.unity3d": b"UnityFS\x00" + noise(4096, 10),
        "assets/aa/catalog.json": b'{"m_LocatorId":"AddressablesMainContentCatalog","m_InternalIds":[]}',
    }
    members.update({f"assets/{k}": v for k, v in engine_content().items()})
    return members


def aab_members() -> dict[str, bytes]:
    return {
        "base/manifest/AndroidManifest.xml": noise(400, 11),
        "base/dex/classes.dex": b"dex\n035\x00" + noise(1024, 12),
        "base/lib/arm64-v8a/libil2cpp.so": b"\x7fELF" + noise(2048, 13),
        "base/assets/bin/Data/Managed/Metadata/global-metadata.dat": il2cpp_metadata(),
        "BundleConfig.pb": noise(64, 14),
    }


def ipa_members() -> dict[str, bytes]:
    app = "Payload/CoralRescue.app/"
    return {
        app + "Info.plist": b'<?xml version="1.0"?><plist version="1.0"><dict><key>CFBundleName</key>'
                            b'<string>Coral</string></dict></plist>',
        app + "CoralRescue": noise(4096, 15),
        app + "embedded.mobileprovision": noise(900, 16),
        app + "_CodeSignature/CodeResources": b"<plist></plist>",
        app + "Frameworks/UnityFramework.framework/UnityFramework": noise(4096, 17),
        app + "Data/Managed/Metadata/global-metadata.dat": il2cpp_metadata(),
        app + "Data/data.unity3d": b"UnityFS\x00" + noise(1024, 18),
    }


def codes(report: dict) -> set[str]:
    return {item["code"] for item in report["findings"]}


def patch_flag_bits(data: bytes, bit: int) -> bytes:
    raw = bytearray(data)
    for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        start = 0
        while (index := raw.find(signature, start)) != -1:
            raw[index + offset] |= bit
            start = index + 4
    return bytes(raw)


def corrupt_deflate(members: dict[str, bytes], target: str) -> bytes:
    """Overwrite the first deflate byte of `target` with a reserved block type (BTYPE=11)."""
    data = bytearray(make_zip(members))
    with zipfile.ZipFile(io.BytesIO(bytes(data))) as archive:
        info = archive.getinfo(target)
    offset = info.header_offset
    name_len = int.from_bytes(data[offset + 26:offset + 28], "little")
    extra_len = int.from_bytes(data[offset + 28:offset + 30], "little")
    data[offset + 30 + name_len + extra_len] = 0xFF
    return bytes(data)


def run_cli(*args: str) -> tuple[int, dict]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = rbs.main(list(args))
    return code, json.loads(out.getvalue())


class ReleaseBinaryScanTests(unittest.TestCase):
    def test_clean_apk_aab_ipa_and_engine_content_scan_clean_but_never_authorize(self):
        partial = "NO_FACTORY_LEAK_DETECTED_PARTIAL_UNITY_BUNDLES_NOT_SCANNED"
        full = "NO_FACTORY_LEAK_DETECTED_SCAN_ONLY"
        for kind, members, status in (("APK", apk_members(), partial), ("AAB", aab_members(), full),
                                      ("IPA", ipa_members(), partial), ("CONTENT_ZIP", engine_content(), full)):
            with self.subTest(kind=kind):
                report = scan_release_package(make_zip(members), package_kind=kind)
                self.assertEqual(report["findings"], [])
                self.assertEqual(report["resultStatus"], status)
                self.assertEqual(bool(report["unityBundleMembersNotDecompressed"]), status == partial)
                self.assertTrue(report["hashAndScanFromSingleBuffer"])
                self.assertEqual(report["taskId"], "LFX-M14-005")
                self.assertEqual(report["memberCount"], len(members))
                self.assertFalse(report["releaseAuthorized"])
                self.assertFalse(report["realShippedBuildProvenanceVerified"])
                self.assertFalse(report["signedPackageVerified"])
                self.assertEqual(report["engineStatus"], "BLOCKED_ENG_M24")
                self.assertIn("REAL_APK_AAB_IPA_EXPORT_AND_SCAN", report["remainingGates"])
                # Wired by m14_publish_scan; a clean report must not list it as remaining.
                self.assertNotIn("REMOTE_BUNDLE_SCAN_AT_PUBLISH", report["remainingGates"])
                self.assertRegex(report["packageSha256"], r"\A[0-9a-f]{64}\Z")
        apk = scan_release_package(make_zip(apk_members()), package_kind="APK")
        self.assertEqual(apk["unityBundleMembersNotDecompressed"], ["assets/bin/Data/data.unity3d"])

    def test_every_leak_path_class_is_reported(self):
        cases = {
            "assets/bin/Data/Managed/Match3Factory.Core.dll": "FACTORY_ASSEMBLY_OR_TOOL",
            "assets/bin/Data/Managed/Match3.Reference.dll": "FACTORY_ASSEMBLY_OR_TOOL",
            "assets/Tools/UltraGem/gemengine.txt": "FACTORY_ASSEMBLY_OR_TOOL",
            "assets/bin/Data/Managed/UnityEditor.CoreModule.dll": "EDITOR_ASSEMBLY",
            "assets/bin/Data/Managed/Unity.TextMeshPro.Editor.dll": "EDITOR_ASSEMBLY",
            "assets/bin/Data/Managed/nunit.framework.dll": "TEST_FRAMEWORK_OR_ASSEMBLY",
            "assets/bin/Data/Managed/Game.PlayMode.Tests.dll": "TEST_FRAMEWORK_OR_ASSEMBLY",
            "assets/src/LevelDraft.cs": "SOURCE_OR_PROJECT_FILE",
            "assets/tools/export.py": "SOURCE_OR_PROJECT_FILE",
            "assets/Match3/Board.asmdef": "SOURCE_OR_PROJECT_FILE",
            "assets/keys/upload.jks": "CREDENTIAL_FILE",
            "assets/AuthKey_ABC123.p8": "CREDENTIAL_FILE",
            "assets/.env": "CREDENTIAL_FILE",
            "assets/config/service-account-prod.json": "CREDENTIAL_FILE",
            "assets/.git/config": "EVIDENCE_OR_VCS",
            "assets/TestResults/editmode.xml": "EVIDENCE_OR_VCS",
            "assets/logs/Editor.log": "EVIDENCE_OR_VCS",
            "assets/project-control/jobs/x/local-evidence-1.json": "EVIDENCE_OR_VCS",
        }
        for path, expected in cases.items():
            with self.subTest(path=path):
                members = apk_members()
                members[path] = b"x" * 32
                report = scan_release_package(make_zip(members), package_kind="APK")
                self.assertEqual(report["resultStatus"], "RELEASE_PACKAGE_LEAK_DETECTED")
                self.assertIn(expected, {i["code"] for i in report["findings"] if i["path"] == path})
                self.assertFalse(report["releaseAuthorized"])

    def test_every_leak_content_class_is_reported_inside_innocuous_names(self):
        metadata = "assets/bin/Data/Managed/Metadata/global-metadata.dat"
        cases = (
            (metadata, il2cpp_metadata(b"Match3Factory.LevelDraft"), "FACTORY_CODE_MARKER", "factory-namespace"),
            (metadata, il2cpp_metadata(b"UltraGem.Solver"), "FACTORY_CODE_MARKER", "factory-namespace"),
            ("assets/levels/pack.json", b'{"engineStatus":"BLOCKED_ENG_M24"}', "FACTORY_EVIDENCE_MARKER", "factory-evidence"),
            ("assets/levels/meta.json", b'{"task":"LFX-M14-005"}', "FACTORY_EVIDENCE_MARKER", "factory-evidence"),
            ("lib/arm64-v8a/libil2cpp.so", b"\x7fELF" + noise(100) + pem_private_key_header(b"RSA") + b"\nMIIE",
             "CREDENTIAL_MARKER", "pem-private-key"),
            ("lib/arm64-v8a/libunity.so", b"\x7fELF\x00" + b"AK" + b"IA" + b"ABCDEFGHIJKLMNOP\x00", "CREDENTIAL_MARKER", "aws-access-key-id"),
            ("assets/aa/settings.json", b'{"t":"' + b"gh" + b"p_" + b"a1" * 18 + b'"}', "CREDENTIAL_MARKER", "github-token"),
            ("assets/aa/settings.json", b'{"t":"' + b"sk_" + b"live_" + b"Z" * 24 + b'"}', "CREDENTIAL_MARKER", "stripe-live-key"),
            ("assets/aa/settings.json", b'{"apiKey": "abcd1234efgh5678"}', "CREDENTIAL_MARKER", "credential-assignment"),
            ("assets/remote.xml", b"<h>Authorization: Bearer abcdefghijklmnopqrstuvwxyz012345</h>",
             "CREDENTIAL_MARKER", "bearer-token"),
        )
        for path, data, code, rule in cases:
            with self.subTest(rule=rule, path=path):
                members = apk_members()
                members[path] = data
                report = scan_release_package(make_zip(members), package_kind="APK")
                self.assertIn({"code": code, "path": path, "rule": rule}, report["findings"])
                self.assertEqual(report["resultStatus"], "RELEASE_PACKAGE_LEAK_DETECTED")

    def test_credential_assignment_rule_is_limited_to_text_members(self):
        members = apk_members()
        members["lib/arm64-v8a/libgame.so"] = b'\x7fELF"password": "hunter2hunter2"'
        self.assertEqual(scan_release_package(make_zip(members), package_kind="APK")["findings"], [])
        members["assets/aa/settings.json"] = b'{"password": "hunter2hunter2"}'
        self.assertEqual(codes(scan_release_package(make_zip(members), package_kind="APK")),
                         {"CREDENTIAL_MARKER"})

    def test_marker_split_across_stream_chunk_boundary_is_found(self):
        for offset in (1, 5, len(b"Match3Factory") - 1):
            with self.subTest(offset=offset):
                data = noise(rbs.CHUNK - offset, 21) + b"Match3Factory" + noise(4096, 22)
                members = apk_members()
                members["lib/arm64-v8a/libgame.so"] = data
                report = scan_release_package(make_zip(members), package_kind="APK")
                self.assertIn({"code": "FACTORY_CODE_MARKER", "path": "lib/arm64-v8a/libgame.so",
                               "rule": "factory-namespace"}, report["findings"])

    def test_nested_archives_are_scanned_and_depth_is_bounded(self):
        inner = make_zip({"Match3Factory.Core.dll": noise(64)})
        for name in ("assets/bundle.zip", "assets/patch.bin"):
            with self.subTest(name=name):
                members = apk_members()
                members[name] = inner
                report = scan_release_package(make_zip(members), package_kind="APK")
                self.assertEqual(report["nestedArchivesScanned"], 1)
                self.assertIn({"code": "FACTORY_ASSEMBLY_OR_TOOL", "path": name + "!/Match3Factory.Core.dll",
                               "rule": "factory-binary"}, report["findings"])
        two_deep = make_zip({"a.zip": make_zip({"b.txt": b"clean text"})})
        members = apk_members()
        members["assets/ok.zip"] = two_deep
        self.assertEqual(scan_release_package(make_zip(members), package_kind="APK")["nestedArchivesScanned"], 2)
        members["assets/deep.zip"] = make_zip({"a.zip": make_zip({"b.zip": make_zip({"c.txt": b"x"})})})
        with self.assertRaisesRegex(ValueError, "depth"):
            scan_release_package(make_zip(members), package_kind="APK")

    def test_real_repository_factory_bytes_are_detected(self):
        members = engine_content()
        members["levels/pack.json"] = (ROOT / "preview_pack.py").read_bytes()
        members["media/blob.bin"] = (REPO / "Assets/Match3Factory/Core/LevelDraft.cs").read_bytes()
        members["media/asm.bin"] = (REPO / "Assets/Match3Factory/Editor/Match3Factory.Editor.asmdef").read_bytes()
        report = scan_release_package(make_zip(members), package_kind="CONTENT_ZIP")
        found = {(i["path"], i["code"]) for i in report["findings"]}
        self.assertIn(("levels/pack.json", "FACTORY_EVIDENCE_MARKER"), found)
        self.assertIn(("media/blob.bin", "FACTORY_CODE_MARKER"), found)
        self.assertIn(("media/asm.bin", "FACTORY_CODE_MARKER"), found)
        self.assertFalse(any(path.startswith("levels/valid_") for path, _ in found))

    def test_malformed_or_unscannable_packages_fail_closed(self):
        good = make_zip(apk_members())
        symlink = io.BytesIO()
        with zipfile.ZipFile(symlink, "w") as archive:
            archive.writestr("AndroidManifest.xml", b"m")
            info = zipfile.ZipInfo("assets/link")
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(info, b"/etc/passwd")
        stored = make_zip({"AndroidManifest.xml": b"manifest-bytes-0123456789"}, zipfile.ZIP_STORED)
        crc_broken = stored.replace(b"manifest-bytes-0123456789", b"manifest-bytes-9876543210", 1)
        duplicate = io.BytesIO()
        with contextlib.redirect_stderr(io.StringIO()), zipfile.ZipFile(duplicate, "w") as archive:
            import warnings
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                archive.writestr("AndroidManifest.xml", b"a")
                archive.writestr("AndroidManifest.xml", b"b")
        cases = {
            "not-a-zip": (b"not a zip archive at all", "APK"),
            "truncated": (good[: len(good) // 2], "APK"),
            "empty-zip": (make_zip({}), "CONTENT_ZIP"),
            "traversal": (make_zip({"AndroidManifest.xml": b"m", "../evil.txt": b"x"}), "APK"),
            "absolute": (make_zip({"AndroidManifest.xml": b"m", "/abs.txt": b"x"}), "APK"),
            "drive": (make_zip({"AndroidManifest.xml": b"m", "C:/abs.txt": b"x"}), "APK"),
            "symlink": (symlink.getvalue(), "APK"),
            "duplicate": (duplicate.getvalue(), "APK"),
            "encrypted": (patch_flag_bits(good, 0x1), "APK"),
            "bzip2": (make_zip({"AndroidManifest.xml": noise(64)}, zipfile.ZIP_BZIP2), "APK"),
            "zip-bomb-ratio": (make_zip({"AndroidManifest.xml": b"m", "assets/z.bin": b"\x00" * 5_000_000}), "APK"),
            "crc-mismatch": (crc_broken, "APK"),
            "apk-without-manifest": (make_zip(engine_content()), "APK"),
            "aab-layout-declared-as-apk": (make_zip(aab_members()), "APK"),
            "apk-declared-as-ipa": (good, "IPA"),
            "apk-declared-as-aab": (good, "AAB"),
        }
        for label, (data, kind) in cases.items():
            with self.subTest(case=label):
                with self.assertRaises(ValueError):
                    scan_release_package(data, package_kind=kind)
        for bad in ((good, "EXE"), (b"", "APK"), (list(good), "APK"), (None, "APK")):
            with self.subTest(bad=type(bad[0]).__name__ + ":" + bad[1]):
                with self.assertRaises(ValueError):
                    scan_release_package(bad[0], package_kind=bad[1])

    def test_member_size_and_count_budgets_fail_closed(self):
        members = apk_members()
        original = rbs.MAX_MEMBERS
        try:
            rbs.MAX_MEMBERS = len(members) - 1
            with self.assertRaisesRegex(ValueError, "member count"):
                scan_release_package(make_zip(members), package_kind="APK")
        finally:
            rbs.MAX_MEMBERS = original
        original = rbs.MAX_NESTED_ARCHIVE_BYTES
        try:
            rbs.MAX_NESTED_ARCHIVE_BYTES = 128
            members["assets/bundle.zip"] = make_zip({"x.bin": noise(1024)})
            with self.assertRaisesRegex(ValueError, "nested archive exceeds"):
                scan_release_package(make_zip(members), package_kind="APK")
        finally:
            rbs.MAX_NESTED_ARCHIVE_BYTES = original

    def test_file_path_input_and_cli_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            clean = Path(tmp) / "clean.apk"
            clean.write_bytes(make_zip(apk_members()))
            leak_members = apk_members()
            leak_members["assets/bin/Data/Managed/Match3Factory.Core.dll"] = noise(64)
            leaky = Path(tmp) / "leaky.apk"
            leaky.write_bytes(make_zip(leak_members))
            broken = Path(tmp) / "broken.apk"
            broken.write_bytes(b"garbage")
            report = scan_release_package(clean, package_kind="APK")
            self.assertEqual(report, scan_release_package(clean.read_bytes(), package_kind="APK"))
            full = Path(tmp) / "full.aab"
            full.write_bytes(make_zip(aab_members()))
            for path, expected_exit, status in ((clean, 3, "NO_FACTORY_LEAK_DETECTED_PARTIAL_UNITY_BUNDLES_NOT_SCANNED"),
                                                (leaky, 1, "RELEASE_PACKAGE_LEAK_DETECTED"),
                                                (broken, 2, "UNSCANNABLE_FAIL_CLOSED")):
                with self.subTest(path=path.name):
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        code = rbs.main(["--kind", "APK", str(path)])
                    self.assertEqual(expected_exit, {0: rbs.EXIT_CLEAN, 1: rbs.EXIT_LEAK, 2: rbs.EXIT_UNSCANNABLE,
                                                     3: rbs.EXIT_PARTIAL}[expected_exit])
                    self.assertEqual(code, expected_exit)
                    printed = json.loads(out.getvalue())
                    self.assertEqual(printed["resultStatus"], status)
                    self.assertFalse(printed["releaseAuthorized"])
            code, printed = run_cli("--kind", "AAB", str(full))
            self.assertEqual((code, printed["resultStatus"]), (0, "NO_FACTORY_LEAK_DETECTED_SCAN_ONLY"))
            with self.assertRaises(ValueError):
                scan_release_package(Path(tmp), package_kind="APK")
            with self.assertRaises(ValueError):
                scan_release_package(Path(tmp) / "missing.apk", package_kind="APK")


    def test_corrupt_deflate_streams_are_unscannable_not_leaks(self):
        text = b"level data " * 400
        top = apk_members()
        top["assets/levels/big.txt"] = text
        top_bytes = corrupt_deflate(top, "assets/levels/big.txt")
        inner = corrupt_deflate({"payload.txt": text}, "payload.txt")
        nested = apk_members()
        nested["assets/bundle.zip"] = inner
        nested_stored = make_zip(nested, zipfile.ZIP_STORED)
        for label, data in (("top-level", top_bytes), ("nested", nested_stored)):
            with self.subTest(case=label):
                with self.assertRaisesRegex(ValueError, "unreadable package archive.*error"):
                    scan_release_package(data, package_kind="APK")
                with tempfile.TemporaryDirectory() as tmp:
                    target = Path(tmp) / "corrupt.apk"
                    target.write_bytes(data)
                    code, printed = run_cli("--kind", "APK", str(target))
                self.assertEqual(code, 2)
                self.assertEqual(printed["resultStatus"], "UNSCANNABLE_FAIL_CLOSED")
                self.assertFalse(printed["releaseAuthorized"])

    def test_unreadable_missing_or_struct_broken_inputs_exit_unscannable(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "pkg.apk"
            target.write_bytes(make_zip(apk_members()))
            with mock.patch.object(Path, "open", side_effect=PermissionError("denied")):
                with self.assertRaisesRegex(ValueError, "cannot be read.*PermissionError"):
                    scan_release_package(target, package_kind="APK")
                code, printed = run_cli("--kind", "APK", str(target))
            self.assertEqual((code, printed["resultStatus"]), (2, "UNSCANNABLE_FAIL_CLOSED"))
            code, printed = run_cli("--kind", "APK", str(Path(tmp) / "missing.apk"))
            self.assertEqual((code, printed["resultStatus"]), (2, "UNSCANNABLE_FAIL_CLOSED"))
            package = make_zip(apk_members())
            with mock.patch.object(rbs.zipfile, "ZipFile", side_effect=rbs.struct.error("bad header")):
                with self.assertRaisesRegex(ValueError, "unreadable package archive.*error"):
                    scan_release_package(package, package_kind="APK")
                code, printed = run_cli("--kind", "APK", str(target))
            self.assertEqual((code, printed["resultStatus"]), (2, "UNSCANNABLE_FAIL_CLOSED"))
            with mock.patch.object(rbs, "scan_release_package", side_effect=TypeError("boom")):
                code, printed = run_cli("--kind", "APK", str(target))
            self.assertEqual(code, 2)
            self.assertEqual(printed["resultStatus"], "UNSCANNABLE_FAIL_CLOSED")
            self.assertIn("TypeError", printed["error"])

    def test_hash_and_scan_cover_the_same_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "pkg.apk"
            data = make_zip(apk_members())
            target.write_bytes(data)
            small = scan_release_package(target, package_kind="APK")
            self.assertTrue(small["hashAndScanFromSingleBuffer"])
            with mock.patch.object(rbs, "MAX_IN_MEMORY_BYTES", 64):
                large = scan_release_package(target, package_kind="APK")
                self.assertFalse(large["hashAndScanFromSingleBuffer"])
                for key in ("packageSha256", "packageBytes", "findings", "memberCount"):
                    self.assertEqual(large[key], small[key])
                original = rbs._scan_handle

                def tamper(handle, kind):
                    result = original(handle, kind)
                    with target.open("ab") as writer:
                        writer.write(b"appended during scan")
                    return result
                with mock.patch.object(rbs, "_scan_handle", side_effect=tamper):
                    with self.assertRaisesRegex(ValueError, "changed during scan"):
                        scan_release_package(target, package_kind="APK")

    def test_factory_markers_are_case_insensitive(self):
        for marker in (b"MATCH3FACTORY", b"match3factory", b"ultragem", b"blocked_eng_m24"):
            with self.subTest(marker=marker):
                members = apk_members()
                members["lib/arm64-v8a/libgame.so"] = b"\x7fELF\x00" + marker + b"\x00"
                self.assertEqual(scan_release_package(make_zip(members), package_kind="APK")["resultStatus"],
                                 "RELEASE_PACKAGE_LEAK_DETECTED")

    def test_legacy_unity_bundle_signatures_report_partial_not_clean(self):
        for signature in (b"UnityFS", b"UnityWeb", b"UnityRaw"):
            with self.subTest(signature=signature):
                members = aab_members()
                members["base/assets/bin/Data/sharedassets0.bundle"] = signature + b"\x00" + noise(2048, 30)
                report = scan_release_package(make_zip(members), package_kind="AAB")
                self.assertEqual(report["resultStatus"], "NO_FACTORY_LEAK_DETECTED_PARTIAL_UNITY_BUNDLES_NOT_SCANNED")
                self.assertEqual(report["unityBundleMembersNotDecompressed"],
                                 ["base/assets/bin/Data/sharedassets0.bundle"])
                with tempfile.TemporaryDirectory() as tmp:
                    target = Path(tmp) / "partial.aab"
                    target.write_bytes(make_zip(members))
                    code, printed = run_cli("--kind", "AAB", str(target))
                self.assertEqual((code, printed["resultStatus"]),
                                 (rbs.EXIT_PARTIAL, "NO_FACTORY_LEAK_DETECTED_PARTIAL_UNITY_BUNDLES_NOT_SCANNED"))
        members = aab_members()
        members["base/assets/notes.bin"] = b"xUnityWeb" + noise(64, 31)
        self.assertEqual(scan_release_package(make_zip(members), package_kind="AAB")["resultStatus"],
                         "NO_FACTORY_LEAK_DETECTED_SCAN_ONLY")

    def test_cli_usage_errors_emit_json_unscannable(self):
        for argv in ([], ["pkg.apk"], ["--kind", "EXE", "pkg.apk"], ["--kind", "APK"],
                     ["--kind", "APK", "a.apk", "b.apk"], ["--bogus", "--kind", "APK", "a.apk"]):
            with self.subTest(argv=argv):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    code, printed = run_cli(*argv)
                self.assertEqual(code, rbs.EXIT_UNSCANNABLE)
                self.assertEqual(printed["resultStatus"], "UNSCANNABLE_FAIL_CLOSED")
                self.assertTrue(printed["error"].startswith("usage error:"))
                self.assertFalse(printed["releaseAuthorized"])
                self.assertEqual(err.getvalue(), "")

    def test_library_entry_point_raises_only_value_error(self):
        package = make_zip(apk_members())
        for failure in (TypeError("t"), KeyError("k"), AttributeError("a"), IndexError("i"),
                        rbs.zlib.error("z"), LookupError("l")):
            with self.subTest(failure=type(failure).__name__):
                for target in ("_scan_zip", "_scan_stream"):
                    with mock.patch.object(rbs, target, side_effect=failure):
                        with self.assertRaises(ValueError) as caught:
                            scan_release_package(package, package_kind="APK")
                    self.assertIs(type(caught.exception), ValueError)
                    self.assertIsNotNone(caught.exception.__cause__)

    def test_real_os_access_restriction_is_unscannable(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "locked.apk"
            target.write_bytes(make_zip(apk_members()))
            if sys.platform == "win32":
                import ctypes
                from ctypes import wintypes
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                                 wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
                kernel32.CreateFileW.restype = wintypes.HANDLE
                kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
                # GENERIC_READ, share mode 0 (exclusive), OPEN_EXISTING: a real OS sharing lock.
                handle = kernel32.CreateFileW(str(target), 0x80000000, 0, None, 3, 0x80, None)
                self.assertNotEqual(handle, wintypes.HANDLE(-1).value)
                try:
                    with self.assertRaisesRegex(ValueError, "cannot be read.*PermissionError"):
                        scan_release_package(target, package_kind="APK")
                    code, printed = run_cli("--kind", "APK", str(target))
                finally:
                    kernel32.CloseHandle(handle)
            else:
                import os
                if hasattr(os, "geteuid") and os.geteuid() == 0:
                    self.skipTest("root ignores file mode restrictions")
                target.chmod(0)
                try:
                    with self.assertRaisesRegex(ValueError, "cannot be read.*PermissionError"):
                        scan_release_package(target, package_kind="APK")
                    code, printed = run_cli("--kind", "APK", str(target))
                finally:
                    target.chmod(0o600)
            self.assertEqual((code, printed["resultStatus"]), (rbs.EXIT_UNSCANNABLE, "UNSCANNABLE_FAIL_CLOSED"))
            self.assertEqual(scan_release_package(target, package_kind="APK")["findings"], [])

    def test_this_test_file_commits_no_key_like_literal(self):
        source = Path(__file__).read_bytes()
        self.assertNotIn(b"-" * 5 + b"BEGIN", source)
        for prefix in (b"gh" + b"p_", b"sk_" + b"live_", b"AK" + b"IA" + b"ABCD"):
            self.assertNotIn(prefix, source)
        for code, rule, pattern in rbs._CONTENT_RULES:
            if code == "CREDENTIAL_MARKER":
                with self.subTest(rule=rule):
                    self.assertIsNone(pattern.search(source))

    def test_runtime_built_fixtures_equal_the_former_literals(self):
        # SHA-256 of the literals these expressions replaced: same bytes, same scanner behaviour.
        built = (pem_private_key_header(b"RSA") + b"\nMIIE",
                 b"\x7fELF\x00" + b"AK" + b"IA" + b"ABCDEFGHIJKLMNOP\x00",
                 b'{"t":"' + b"gh" + b"p_" + b"a1" * 18 + b'"}',
                 b'{"t":"' + b"sk_" + b"live_" + b"Z" * 24 + b'"}')
        self.assertEqual([hashlib.sha256(b).hexdigest() for b in built], [
            "4f5aa50e97d02545b2f55e347a442f2d58d381cefb415c2f9f2452741b22b914",
            "fa52e5bdd8756eba3004e51d8f5e420577b072ad1078adc41575753c73225a3c",
            "e87b3f2f6b8d7f09f942513b848d9abb9fe03165199bc4f8abf52e1b147b4c0c",
            "33e2096c99eeacf04590dabf263c09d16779e43bcdff768ff7f91419a94fdb37"])


if __name__ == "__main__":
    unittest.main()
