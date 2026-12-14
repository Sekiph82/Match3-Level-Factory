"""LFX-M14-005: publish-time leak scan of Factory content bundles before staging.

Key-like fixtures are generated at test runtime and assembled from parts, so this file holds no
PEM header, token or key literal that a secret scanner would flag.
"""
from __future__ import annotations

import dataclasses
import hashlib
import io
import json
import re
import secrets
import string
import sys
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import engine_content_manifest as ecm  # noqa: E402
import m14_ota_replay as ota  # noqa: E402
import m14_publish_scan as ps  # noqa: E402
import release_binary_scan as rbs  # noqa: E402
from test_engine_content_manifest import (  # noqa: E402
    ENGINE, NOW, build, public_key, runtime_key, sign)

DEV = ecm.CHANNEL_DEVELOPMENT


def runtime_pem_block() -> bytes:
    """A PEM-shaped private-key block assembled at runtime (random body, never committed)."""
    dashes = b"-" * 5
    label = b" ".join([b"RSA", b"PRIVATE", b"KEY"])
    body = secrets.token_hex(24).encode()
    return dashes + b"BEGIN " + label + dashes + b"\\n" + body + b"\\n" + dashes + b"END " \
        + label + dashes


def runtime_access_key_id() -> bytes:
    alphabet = string.ascii_uppercase + string.digits
    return ("AK" + "IA" + "".join(secrets.choice(alphabet) for _ in range(16))).encode()


def nested_zip(name: str, data: bytes) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr(name, data)
    return out.getvalue()


def release(sequence: int, files: dict[str, tuple[int, bytes]] | None = None,
            game: str = "Coral_Rescue", platform: int = ecm.PLATFORM_ANDROID,
            channel: int = DEV):
    files = files or {"levels/pack.json": (ecm.KIND_JSON, json.dumps({"seq": sequence}).encode())}
    _, canonical, payload = build(game=game, platform=platform, channel=channel,
                                  release=f"{game.lower()}-r{sequence}", sequence=sequence,
                                  files=files)
    return canonical, sign(canonical), payload


def refused(fn, *args, **kwargs) -> ps.PublishScanRefused:
    try:
        fn(*args, **kwargs)
    except ps.PublishScanRefused as exc:
        return exc
    raise AssertionError("PublishScanRefused not raised")


class TestBundleAndCleanScan(unittest.TestCase):
    def test_clean_bundle_is_positively_affirmed(self):
        canonical, signature, files = release(2)
        record = ps.scan_bundle(canonical, signature, files)
        bundle = ps.bundle_bytes(canonical, signature, files)
        self.assertIs(record["clean"], True)
        self.assertEqual(record["exitCode"], rbs.EXIT_CLEAN)
        self.assertEqual(record["reason"], "CLEAN_AFFIRMED")
        self.assertEqual(record["resultStatus"], "NO_FACTORY_LEAK_DETECTED_SCAN_ONLY")
        self.assertEqual(record["bundleSha256"], hashlib.sha256(bundle).hexdigest())
        self.assertEqual(record["scannerVersion"], rbs.SCANNER_VERSION)
        self.assertRegex(record["scannerSourceSha256"], r"\A[0-9a-f]{64}\Z")
        self.assertEqual(record["files"], [{"path": "levels/pack.json",
                                            "sha256": hashlib.sha256(files["levels/pack.json"])
                                            .hexdigest()}])

    def test_bundle_is_deterministic_and_holds_exactly_what_is_published(self):
        canonical, signature, files = release(2)
        a = ps.bundle_bytes(canonical, signature, files)
        self.assertEqual(a, ps.bundle_bytes(canonical, signature, dict(reversed(files.items()))))
        with zipfile.ZipFile(io.BytesIO(a)) as archive:
            self.assertEqual(archive.namelist(), [ps.MANIFEST_MEMBER, ps.SIGNATURE_MEMBER,
                                                  "levels/pack.json"])
            self.assertEqual(archive.read(ps.MANIFEST_MEMBER), canonical)
            self.assertEqual(archive.read(ps.SIGNATURE_MEMBER), signature)

    def test_this_test_file_commits_no_key_like_literal(self):
        source = Path(__file__).read_bytes()
        self.assertNotIn(b"-" * 5 + b"BEGIN", source)
        self.assertIsNone(re.search(b"(?<![A-Z0-9])" + b"AK" + b"IA" + b"[0-9A-Z]{16}", source))
        pem_rule = next(p for _, rule, p in rbs._CONTENT_RULES if rule == "pem-private-key")
        self.assertIsNone(pem_rule.search(source))


class TestRealScannerRefusals(unittest.TestCase):
    """Exit 1 / 2 / 3 from the real scanner each refuse staging."""

    def setUp(self):
        self.keys = [public_key(runtime_key(), "lfx-test")]

    def stage(self, files):
        canonical, signature, payload = release(2, files)
        records: list = []
        exc = refused(ota.stage_release, canonical, signature, payload, self.keys,
                      "Coral_Rescue", ecm.PLATFORM_ANDROID, DEV, ENGINE, NOW,
                      scan_records=records)
        self.assertEqual(exc.code, ps.REFUSED)
        self.assertEqual(records, [exc.record])
        self.assertIs(exc.record["clean"], False)
        return exc.record

    def test_runtime_pem_block_is_a_leak(self):
        body = b'{"note":"' + runtime_pem_block() + b'"}'
        record = self.stage({"levels/pack.json": (ecm.KIND_JSON, body)})
        self.assertEqual((record["exitCode"], record["reason"]), (rbs.EXIT_LEAK, "LEAK_DETECTED"))
        self.assertIn("pem-private-key", {f["rule"] for f in record["findings"]})

    def test_runtime_access_key_id_is_a_leak(self):
        body = b'{"id":"' + runtime_access_key_id() + b'"}'
        record = self.stage({"levels/pack.json": (ecm.KIND_JSON, body)})
        self.assertEqual(record["exitCode"], rbs.EXIT_LEAK)
        self.assertIn("aws-access-key-id", {f["rule"] for f in record["findings"]})

    def test_factory_marker_is_a_leak(self):
        record = self.stage({"levels/pack.json": (ecm.KIND_JSON, b'{"tool":"UltraGem"}')})
        self.assertEqual(record["exitCode"], rbs.EXIT_LEAK)
        self.assertEqual(record["findingCounts"], {"FACTORY_CODE_MARKER": 1})

    def test_source_file_inside_a_nested_archive_is_a_leak(self):
        bundle = nested_zip("Assets/Editor/Tool.cs", b"class Tool {}")
        record = self.stage({"bundles/art.bundle": (ecm.KIND_ADDRESSABLES_BUNDLE, bundle)})
        self.assertEqual(record["exitCode"], rbs.EXIT_LEAK)
        self.assertIn("SOURCE_OR_PROJECT_FILE", record["findingCounts"])

    def test_corrupt_nested_archive_is_unscannable(self):
        record = self.stage({"bundles/art.bundle": (ecm.KIND_ADDRESSABLES_BUNDLE,
                                                    b"PK\x03\x04" + b"\x00" * 40)})
        self.assertEqual((record["exitCode"], record["reason"]),
                         (rbs.EXIT_UNSCANNABLE, "UNSCANNABLE"))

    def test_unity_bundle_is_partial_and_refused(self):
        record = self.stage({"bundles/art.bundle": (ecm.KIND_ADDRESSABLES_BUNDLE,
                                                    b"UnityFS\x00" + b"\x01" * 64)})
        self.assertEqual((record["exitCode"], record["reason"]),
                         (rbs.EXIT_PARTIAL, "PARTIAL_UNITY_BUNDLES_NOT_DECOMPRESSED"))
        self.assertEqual(record["unityBundleMembersNotDecompressed"], ["bundles/art.bundle"])

    def test_verify_failure_happens_before_the_scan(self):
        canonical, signature, payload = release(2)
        records: list = []
        with self.assertRaises(ecm.ContentManifestError) as ctx:
            ota.stage_release(canonical, signature, {"levels/pack.json": b'{"x":1}'}, self.keys,
                              "Coral_Rescue", ecm.PLATFORM_ANDROID, DEV, ENGINE, NOW,
                              scan_records=records)
        self.assertEqual(ctx.exception.code, "MISSING_OR_CORRUPTED_STAGED_PAYLOAD")
        self.assertEqual(records, [])


class TestInjectedScannerFailClosed(unittest.TestCase):
    """Exceptions, missing or inconsistent reports never count as clean."""

    def setUp(self):
        self.canonical, self.signature, self.files = release(2)
        bundle = ps.bundle_bytes(self.canonical, self.signature, self.files)
        self.good = rbs.scan_release_package(bundle, package_kind="CONTENT_ZIP")

    def record_for(self, scanner):
        return refused(ps.scan_bundle, self.canonical, self.signature, self.files,
                       scanner=scanner).record

    def test_value_error_is_unscannable(self):
        def scanner(data, *, package_kind):
            raise ValueError("boom")
        r = self.record_for(scanner)
        self.assertEqual((r["exitCode"], r["reason"]), (rbs.EXIT_UNSCANNABLE, "UNSCANNABLE"))

    def test_unexpected_exception_is_unscannable_not_clean(self):
        for error in (TypeError("x"), RuntimeError("x"), KeyError("x"), MemoryError()):
            def scanner(data, *, package_kind, _e=error):
                raise _e
            r = self.record_for(scanner)
            self.assertEqual(r["exitCode"], rbs.EXIT_UNSCANNABLE)
            self.assertEqual(r["reason"], f"UNSCANNABLE_UNEXPECTED_{type(error).__name__}")
            self.assertIs(r["clean"], False)

    def test_missing_result(self):
        r = self.record_for(lambda data, *, package_kind: None)
        self.assertEqual(r["reason"], "SCANNER_RESULT_MISSING")
        r = self.record_for(lambda data, *, package_kind: "clean")
        self.assertEqual(r["reason"], "SCANNER_REPORT_NOT_A_DICT")
        r = self.record_for(lambda data, *, package_kind: {})
        self.assertEqual(r["reason"], "SCANNER_REPORT_FIELD_MISSING:taskId")

    def tampered(self, **changes):
        report = {**self.good, **changes}
        return self.record_for(lambda data, *, package_kind: report)

    def test_report_must_match_the_bundle(self):
        self.assertEqual(self.tampered(packageSha256="0" * 64)["reason"],
                         "SCANNER_REPORT_FIELD_MISMATCH:packageSha256")
        self.assertEqual(self.tampered(memberCount=99)["reason"],
                         "SCANNER_REPORT_FIELD_MISMATCH:memberCount")
        self.assertEqual(self.tampered(packageKind="APK")["reason"],
                         "SCANNER_REPORT_FIELD_MISMATCH:packageKind")
        self.assertEqual(self.tampered(releaseAuthorized=True)["reason"],
                         "SCANNER_REPORT_FIELD_MISMATCH:releaseAuthorized")
        partial_status = "NO_FACTORY_LEAK_DETECTED_PARTIAL_UNITY_BUNDLES_NOT_SCANNED"
        self.assertEqual(self.tampered(resultStatus=partial_status)["reason"],
                         "SCANNER_REPORT_FIELD_MISMATCH:resultStatus")
        report = dict(self.good)
        del report["resultStatus"]
        self.assertEqual(self.record_for(lambda data, *, package_kind: report)["reason"],
                         "SCANNER_REPORT_FIELD_MISSING:resultStatus")

    def test_exit_codes_from_reports(self):
        leak = self.tampered(findings=[{"code": "X", "path": "p", "rule": "r"}])
        self.assertEqual((leak["exitCode"], leak["reason"]), (rbs.EXIT_LEAK, "LEAK_DETECTED"))
        partial = self.tampered(unityBundleMembersNotDecompressed=["b.bundle"])
        self.assertEqual((partial["exitCode"], partial["reason"]),
                         (rbs.EXIT_PARTIAL, "PARTIAL_UNITY_BUNDLES_NOT_DECOMPRESSED"))
        broken = self.tampered(findings=None)
        self.assertIs(broken["clean"], False)

    def test_genuine_report_is_clean(self):
        r = ps.scan_bundle(self.canonical, self.signature, self.files,
                           scanner=lambda data, *, package_kind: dict(self.good))
        self.assertIs(r["clean"], True)


class TestReplayReceiptScanStatus(unittest.TestCase):
    def setUp(self):
        self.keys = [public_key(runtime_key(), "lfx-test")]

    def test_leaking_update_is_rejected_and_state_unchanged(self):
        starter = release(1)
        r2 = release(2)
        leak = release(3, {"levels/pack.json": (ecm.KIND_JSON,
                                                b'{"k":"' + runtime_access_key_id() + b'"}')})
        c4, s4, _ = release(4)
        corrupt = (c4, s4, {"levels/pack.json": b'{"x":1}'})
        receipt = ota.replay_engine_staging("Coral_Rescue", ecm.PLATFORM_ANDROID, DEV, self.keys,
                                            ENGINE, NOW, starter, [r2, leak, corrupt], ["c-1"])
        results = [(s["step"], s["result"], s.get("code")) for s in receipt["steps"]]
        self.assertEqual(results[2], ("update_2", "REJECTED", ps.REFUSED))
        self.assertEqual(results[3], ("update_3", "REJECTED", "MISSING_OR_CORRUPTED_STAGED_PAYLOAD"))
        self.assertEqual(receipt["active"]["releaseId"], "coral_rescue-r2")
        scan = receipt["scanStatus"]
        self.assertEqual(scan["scannerVersion"], rbs.SCANNER_VERSION)
        self.assertEqual([(b["step"], b["exitCode"], b["reason"]) for b in scan["bundles"]], [
            ("update_1", 0, "CLEAN_AFFIRMED"),
            ("update_2", 1, "LEAK_DETECTED"),
            ("update_3", None, "NOT_SCANNED_REJECTED_BEFORE_SCAN")])
        self.assertTrue(all(re.fullmatch(r"[0-9a-f]{64}", b["bundleSha256"])
                            for b in scan["bundles"][:2]))
        self.assertIs(scan["stagedBundlesAllAffirmedClean"], True)
        self.assertEqual(scan["offlineStarter"], "NOT_SCANNED_ENGINE_PACKAGED_STARTER")
        self.assertIn("REAL_APK_AAB_IPA_SCAN", scan["notVerified"])

    def test_five_profiles_two_channels_clean_bundles(self):
        for game in ecm.GAME_IDS:
            for channel in ota.FACTORY_STAGING_CHANNELS:
                with self.subTest(game=game, channel=channel):
                    kw = {"game": game, "channel": channel}
                    receipt = ota.replay_engine_staging(
                        game, ecm.PLATFORM_ANDROID, channel, self.keys, ENGINE, NOW,
                        release(1, **kw), [release(2, **kw), release(3, **kw)], ["c-1"])
                    bundles = receipt["scanStatus"]["bundles"]
                    self.assertEqual([b["reason"] for b in bundles], ["CLEAN_AFFIRMED"] * 2)
                    self.assertEqual(receipt["active"]["releaseId"], f"{game.lower()}-r3")

    def test_injected_scanner_exception_rejects_in_replay(self):
        def scanner(data, *, package_kind):
            raise TypeError("scanner bug")
        receipt = ota.replay_engine_staging("Dino_Islands", ecm.PLATFORM_ANDROID, DEV, self.keys,
                                            ENGINE, NOW, release(1, game="Dino_Islands"),
                                            [release(2, game="Dino_Islands")], ["c-1"],
                                            scanner=scanner)
        self.assertEqual(receipt["steps"][1]["code"], ps.REFUSED)
        self.assertIsNone(receipt["active"])
        self.assertEqual(receipt["offlineSelection"]["releaseId"], "dino_islands-r1")
        self.assertEqual(receipt["scanStatus"]["bundles"][0]["reason"],
                         "UNSCANNABLE_UNEXPECTED_TypeError")


class TestFollowUps(unittest.TestCase):
    """QA follow-ups on 03cead6: N1-N6 and the promote bypass."""

    def setUp(self):
        self.keys = [public_key(runtime_key(), "lfx-test")]

    def stage(self, rel, game="Coral_Rescue", channel=DEV, **kw):
        canonical, signature, payload = rel
        return ota.stage_release(canonical, signature, payload, self.keys, game,
                                 ecm.PLATFORM_ANDROID, channel, ENGINE, NOW, **kw)

    def fresh_state(self, game="Coral_Rescue"):
        return ecm.ReleaseState(game, ecm.PLATFORM_ANDROID, DEV)

    # N1: an injected scanner is recorded and never claims the real scanner's identity.
    def test_n1_real_scanner_record_names_itself(self):
        record = ps.scan_bundle(*release(2))
        self.assertIs(record["scannerInjected"], False)
        self.assertEqual(record["scannerVersion"], rbs.SCANNER_VERSION)
        self.assertEqual(record["scannerSourceSha256"], ps.SCANNER_SOURCE_SHA256)

    def test_n1_injected_scanner_record_claims_no_identity(self):
        canonical, signature, files = release(2)
        good = rbs.scan_release_package(ps.bundle_bytes(canonical, signature, files),
                                        package_kind="CONTENT_ZIP")
        record = ps.scan_bundle(canonical, signature, files,
                                scanner=lambda data, *, package_kind: dict(good))
        self.assertIs(record["clean"], True)
        self.assertIs(record["scannerInjected"], True)
        self.assertIsNone(record["scannerVersion"])
        self.assertIsNone(record["scannerSourceSha256"])

    def test_n1_receipt_records_injection(self):
        game = "Wonder_Pop"
        starter, update = release(1, game=game), release(2, game=game)
        good = rbs.scan_release_package(ps.bundle_bytes(*update), package_kind="CONTENT_ZIP")
        real = ota.replay_engine_staging(game, ecm.PLATFORM_ANDROID, DEV, self.keys, ENGINE,
                                         NOW, starter, [update], ["c-1"])["scanStatus"]
        self.assertEqual((real["scannerInjected"], real["scannerVersion"],
                          real["scannerSourceSha256"]),
                         (False, rbs.SCANNER_VERSION, ps.SCANNER_SOURCE_SHA256))
        receipt = ota.replay_engine_staging(
            game, ecm.PLATFORM_ANDROID, DEV, self.keys, ENGINE, NOW, starter, [update],
            ["c-1"], scanner=lambda data, *, package_kind: dict(good))
        injected = receipt["scanStatus"]
        self.assertEqual((injected["scannerInjected"], injected["scannerVersion"],
                          injected["scannerSourceSha256"]), (True, None, None))
        # A fake clean report from an injected scanner never reaches promote.
        self.assertEqual((receipt["steps"][1]["result"], receipt["steps"][1]["code"]),
                         ("REJECTED", ps.ATTESTATION_REFUSED))
        self.assertIsNone(receipt["active"])
        self.assertEqual(injected["stagedBundleCount"], 0)
        self.assertIsNone(injected["stagedBundlesAllAffirmedClean"])

    # N2: the expected member count counts nested-archive members the way the scanner does.
    def test_n2_member_count_matches_the_scanner(self):
        canonical, signature, _ = release(2)
        deep = nested_zip("inner.zip", nested_zip("levels/a.json", b'{"a":1}'))
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            archive.writestr("data/", b"")
            archive.writestr("data/a.json", b'{"a":1}')
            archive.writestr("data/b.zip", nested_zip("b.json", b'{"b":2}'))
        with_dir = out.getvalue()
        for files, expected in (({"levels/pack.json": b'{"x":1}'}, 3),
                                ({"bundles/art.bundle": nested_zip("a.json", b"{}")}, 4),
                                ({"bundles/deep.bundle": deep}, 5),
                                ({"bundles/dir.bundle": with_dir}, 7)):
            with self.subTest(expected=expected):
                bundle = ps.bundle_bytes(canonical, signature, files)
                report = rbs.scan_release_package(bundle, package_kind="CONTENT_ZIP")
                self.assertEqual(report["memberCount"], expected)
                self.assertEqual(ps.scanner_member_count(bundle), expected)

    def test_n2_clean_nested_archive_is_staged(self):
        for name, data in (("bundles/art.bundle", nested_zip("levels/a.json", b'{"a":1}')),
                           ("bundles/deep.bundle",
                            nested_zip("inner.zip", nested_zip("levels/a.json", b"{}")))):
            with self.subTest(name=name):
                records: list = []
                scanned = self.stage(release(2, {name: (ecm.KIND_ADDRESSABLES_BUNDLE, data)}),
                                     scan_records=records)
                self.assertIsInstance(scanned, ps.ScannedRelease)
                self.assertEqual((records[0]["clean"], records[0]["reason"]),
                                 (True, "CLEAN_AFFIRMED"))
                self.assertTrue(ota.factory_promote(self.fresh_state(), scanned).applied)

    def test_n2_dirty_nested_archive_is_refused(self):
        data = nested_zip("levels/a.json", b'{"k":"' + runtime_pem_block() + b'"}')
        rel = release(2, {"bundles/art.bundle": (ecm.KIND_ADDRESSABLES_BUNDLE, data)})
        exc = refused(self.stage, rel)
        self.assertEqual((exc.record["exitCode"], exc.record["reason"]),
                         (rbs.EXIT_LEAK, "LEAK_DETECTED"))
        self.assertIn("pem-private-key", {f["rule"] for f in exc.record["findings"]})

    def test_n2_unknown_member_count_never_matches(self):
        self.assertEqual(ps._check_report(
            rbs.scan_release_package(ps.bundle_bytes(*release(2)), package_kind="CONTENT_ZIP"),
            "0" * 64, None), "EXPECTED_MEMBER_COUNT_UNAVAILABLE")

    # N3: no staged bundle -> null, not all([]) == True.
    def test_n3_no_staged_bundle_is_not_all_clean(self):
        starter = release(1)
        leak = release(2, {"levels/pack.json": (ecm.KIND_JSON,
                                                b'{"k":"' + runtime_access_key_id() + b'"}')})
        for updates in ([], [leak]):
            with self.subTest(updates=len(updates)):
                scan = ota.replay_engine_staging(
                    "Coral_Rescue", ecm.PLATFORM_ANDROID, DEV, self.keys, ENGINE, NOW, starter,
                    updates, ["c-1"])["scanStatus"]
                self.assertEqual(scan["stagedBundleCount"], 0)
                self.assertIsNone(scan["stagedBundlesAllAffirmedClean"])

    def test_n3_staged_bundles_are_counted(self):
        scan = ota.replay_engine_staging(
            "Coral_Rescue", ecm.PLATFORM_ANDROID, DEV, self.keys, ENGINE, NOW, release(1),
            [release(2), release(3)], ["c-1"])["scanStatus"]
        self.assertEqual(scan["stagedBundleCount"], 2)
        self.assertIs(scan["stagedBundlesAllAffirmedClean"], True)

    # N4: create_system pinned, so the bundle bytes do not depend on the OS.
    def test_n4_bundle_bytes_do_not_depend_on_the_os(self):
        rel = release(2)
        built = {}
        for platform in ("win32", "linux", "darwin"):
            with mock.patch.object(sys, "platform", platform):
                built[platform] = ps.bundle_bytes(*rel)
        self.assertEqual(len(set(built.values())), 1)
        with zipfile.ZipFile(io.BytesIO(built["linux"])) as archive:
            self.assertEqual({i.create_system for i in archive.infolist()},
                             {ps.ZIP_CREATE_SYSTEM})
        self.assertEqual(ps.ZIP_CREATE_SYSTEM, 0)

    # N5: scanner source hashed once at import.
    def test_n5_scanner_source_is_hashed_once_at_import(self):
        source = Path(rbs.__file__).read_bytes().replace(b"\r\n", b"\n")
        self.assertEqual(ps.SCANNER_SOURCE_SHA256, hashlib.sha256(source).hexdigest())
        with mock.patch.object(Path, "read_bytes", side_effect=AssertionError("re-hashed")):
            record = ps.scan_bundle(*release(2))
            self.assertEqual(ps.scanner_source_sha256(), ps.SCANNER_SOURCE_SHA256)
        self.assertEqual(record["scannerSourceSha256"], ps.SCANNER_SOURCE_SHA256)

    # N6: a clean report no longer lists the publish-time scan as a remaining gate.
    def test_n6_clean_report_does_not_list_publish_scan_gate(self):
        report = rbs.scan_release_package(ps.bundle_bytes(*release(2)),
                                          package_kind="CONTENT_ZIP")
        self.assertEqual(report["resultStatus"], "NO_FACTORY_LEAK_DETECTED_SCAN_ONLY")
        self.assertNotIn("REMOTE_BUNDLE_SCAN_AT_PUBLISH", report["remainingGates"])
        self.assertIn("REAL_APK_AAB_IPA_EXPORT_AND_SCAN", report["remainingGates"])

    # Library bypass: the Factory promote path requires the scan attestation.
    def attestation_reason(self, candidate):
        with self.assertRaises(ps.ScanAttestationRefused) as ctx:
            ota.factory_promote(self.fresh_state(), candidate)
        self.assertEqual(ctx.exception.code, ps.ATTESTATION_REFUSED)
        return ctx.exception.reason

    def test_bypass_valid_attestation_promotes(self):
        scanned = self.stage(release(2))
        plan = ota.factory_promote(self.fresh_state(), scanned)
        self.assertTrue(plan.applied)
        self.assertIs(plan.result.active, scanned.release)

    def test_bypass_bare_verified_release_is_refused(self):
        scanned = self.stage(release(2))
        self.assertEqual(self.attestation_reason(scanned.release), "UNATTESTED_RELEASE")
        self.assertEqual(self.attestation_reason(None), "UNATTESTED_RELEASE")

    def test_bypass_attestation_cannot_be_constructed_or_unsealed(self):
        scanned = self.stage(release(2))
        with self.assertRaises(ps.ScanAttestationRefused):
            ps.ScannedRelease(scanned.release, dict(scanned.files), scanned.record_json)
        with self.assertRaises(ps.ScanAttestationRefused):
            ps.ScannedRelease(scanned.release, dict(scanned.files), scanned.record_json,
                              object())
        forged = dataclasses.replace(scanned)
        object.__setattr__(forged, "_seal", None)
        self.assertEqual(self.attestation_reason(forged), "UNATTESTED_RELEASE")

    def test_bypass_tampered_attestation_is_refused(self):
        scanned = self.stage(release(2))
        record = scanned.scan_record

        def with_record(**changes):
            return dataclasses.replace(scanned, record_json=json.dumps({**record, **changes}))
        cases = (
            (with_record(clean=False), "SCAN_NOT_AFFIRMED_CLEAN"),
            (with_record(reason="LEAK_DETECTED"), "SCAN_NOT_AFFIRMED_CLEAN"),
            (with_record(exitCode=rbs.EXIT_PARTIAL), "SCAN_NOT_AFFIRMED_CLEAN"),
            (with_record(scannerInjected=True), "SCAN_BY_INJECTED_SCANNER"),
            (with_record(scannerVersion="v0"), "SCANNER_IDENTITY_MISMATCH"),
            (with_record(scannerSourceSha256="0" * 64), "SCANNER_IDENTITY_MISMATCH"),
            (with_record(bundleSha256="0" * 64), "SCANNED_BUNDLE_DIFFERS_FROM_RELEASE"),
            (dataclasses.replace(scanned, record_json="{"), "SCAN_RECORD_UNREADABLE"),
            (dataclasses.replace(scanned, files={"levels/pack.json": b'{"x":1}'}),
             "SCANNED_FILES_DIFFER_FROM_RELEASE"),
        )
        for candidate, reason in cases:
            with self.subTest(reason=reason):
                self.assertEqual(self.attestation_reason(candidate), reason)

    def test_bypass_attestation_of_another_release_is_refused(self):
        files = {"levels/pack.json": (ecm.KIND_JSON, b'{"same":true}')}
        a, b = self.stage(release(2, files)), self.stage(release(3, files))
        self.assertEqual(dict(a.release.file_digests), dict(b.release.file_digests))
        swapped = dataclasses.replace(a, release=b.release)
        self.assertEqual(self.attestation_reason(swapped), "SCANNED_BUNDLE_DIFFERS_FROM_RELEASE")

    def test_bypass_replay_promotes_only_through_the_attestation(self):
        calls = []
        original = ps.require_scan_attestation

        def spy(scanned):
            calls.append(scanned)
            return original(scanned)
        with mock.patch.object(ps, "require_scan_attestation", spy):
            receipt = ota.replay_engine_staging(
                "Coral_Rescue", ecm.PLATFORM_ANDROID, DEV, self.keys, ENGINE, NOW, release(1),
                [release(2), release(3)], ["c-1"])
        self.assertEqual(receipt["active"]["releaseId"], "coral_rescue-r3")
        # attest() re-checks once at staging, factory_promote checks again before promote.
        self.assertEqual(len(calls), 4)
        self.assertTrue(all(isinstance(c, ps.ScannedRelease) for c in calls))


if __name__ == "__main__":
    unittest.main()
