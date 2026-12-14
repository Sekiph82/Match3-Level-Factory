"""LFX-M14-005 release-package leak scan: positive, negative and abuse cases."""
from __future__ import annotations

import contextlib
import io
import json
import random
import stat
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parents[1]
sys.path.insert(0, str(ROOT))

import release_binary_scan as rbs
from release_binary_scan import scan_release_package

ENGINE_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "engine_m20_010"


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


class ReleaseBinaryScanTests(unittest.TestCase):
    def test_clean_apk_aab_ipa_and_engine_content_scan_clean_but_never_authorize(self):
        for kind, members in (("APK", apk_members()), ("AAB", aab_members()),
                              ("IPA", ipa_members()), ("CONTENT_ZIP", engine_content())):
            with self.subTest(kind=kind):
                report = scan_release_package(make_zip(members), package_kind=kind)
                self.assertEqual(report["findings"], [])
                self.assertEqual(report["resultStatus"], "NO_FACTORY_LEAK_DETECTED_SCAN_ONLY")
                self.assertEqual(report["taskId"], "LFX-M14-005")
                self.assertEqual(report["memberCount"], len(members))
                self.assertFalse(report["releaseAuthorized"])
                self.assertFalse(report["realShippedBuildProvenanceVerified"])
                self.assertFalse(report["signedPackageVerified"])
                self.assertEqual(report["engineStatus"], "BLOCKED_ENG_M24")
                self.assertIn("REAL_APK_AAB_IPA_EXPORT_AND_SCAN", report["remainingGates"])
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
            ("lib/arm64-v8a/libil2cpp.so", b"\x7fELF" + noise(100) + b"-----BEGIN RSA PRIVATE KEY-----\nMIIE",
             "CREDENTIAL_MARKER", "pem-private-key"),
            ("lib/arm64-v8a/libunity.so", b"\x7fELF\x00AKIAABCDEFGHIJKLMNOP\x00", "CREDENTIAL_MARKER", "aws-access-key-id"),
            ("assets/aa/settings.json", b'{"t":"ghp_' + b"a1" * 18 + b'"}', "CREDENTIAL_MARKER", "github-token"),
            ("assets/aa/settings.json", b'{"t":"sk_live_' + b"Z" * 24 + b'"}', "CREDENTIAL_MARKER", "stripe-live-key"),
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
            for path, expected_exit, status in ((clean, 0, "NO_FACTORY_LEAK_DETECTED_SCAN_ONLY"),
                                                (leaky, 1, "RELEASE_PACKAGE_LEAK_DETECTED"),
                                                (broken, 2, "UNSCANNABLE_FAIL_CLOSED")):
                with self.subTest(path=path.name):
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        code = rbs.main(["--kind", "APK", str(path)])
                    self.assertEqual(code, expected_exit)
                    printed = json.loads(out.getvalue())
                    self.assertEqual(printed["resultStatus"], status)
                    self.assertFalse(printed["releaseAuthorized"])
            with self.assertRaises(ValueError):
                scan_release_package(Path(tmp), package_kind="APK")
            with self.assertRaises(ValueError):
                scan_release_package(Path(tmp) / "missing.apk", package_kind="APK")


if __name__ == "__main__":
    unittest.main()
