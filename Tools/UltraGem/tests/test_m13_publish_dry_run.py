"""LFX-M13-008: remote-publishing dry run (m13_publish_dry_run.py).

Keys are generated at test runtime, in memory only (tests/rsa_test_keys.py). The "remote" is
the module's in-memory stand-in; nothing touches R2, a CDN, the network or the disk.
"""
from __future__ import annotations

import ast
import dataclasses
import functools
import hashlib
import io
import json
import struct
import sys
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import engine_content_manifest as ecm  # noqa: E402
import engine_envelope  # noqa: E402
import m13_publish_dry_run as dry  # noqa: E402
import m14_manifest_writer as writer  # noqa: E402
import m14_ota_replay as ota  # noqa: E402
import m14_publish_scan as ps  # noqa: E402
from test_engine_content_manifest import ENGINE, NOW, code_of, public_key  # noqa: E402
from test_m14_manifest_writer import Signer  # noqa: E402

DEV, FAMILY, RELEASE = ecm.CHANNEL_DEVELOPMENT, ecm.CHANNEL_FAMILY_TEST, ecm.CHANNEL_RELEASE
ANDROID = ecm.PLATFORM_ANDROID
KEY_ID = "lfx-m13-publish-test"
PATH = "levels/content.json"


def signer(label="m13-publish", key_id=KEY_ID) -> Signer:
    return Signer(key_id, label)


def trusted(s: Signer, **kw):
    kw.setdefault("not_before", NOW - 86400)
    return (public_key(s._key, s.key_id, **kw),)


@functools.lru_cache(maxsize=None)
def outcome(game="Coral_Rescue", channel=DEV, platform=ANDROID):
    s = signer()
    return dry.publish_dry_run(game, platform, channel, s, trusted(s), engine=ENGINE, now=NOW)


def publisher(game="Coral_Rescue", channel=DEV, s=None):
    s = s or signer()
    return dry.Publisher(game, ANDROID, channel, s, trusted(s), ENGINE, NOW,
                         dry.InMemoryRemoteStandIn())


def rid(game, n, channel=DEV, platform=ANDROID):
    return f"{game.lower()}-c{channel}-p{platform}-pub{n}"


class TestDryRunAllProfiles(unittest.TestCase):
    def check(self, game, channel):
        r = outcome(game, channel).receipt
        self.assertEqual((r["taskId"], r["gameId"], r["channel"], r["mode"]),
                         ("LFX-M13-008", game, channel, "STAGING_DRY_RUN_OFFLINE"))
        self.assertEqual(r["path"][:4], ["m14_manifest_writer.sign",
                                         "m14_ota_replay.stage_release",
                                         "m14_publish_scan.scan_and_attest",
                                         "m14_ota_replay.factory_promote"])
        versions = r["versions"]
        self.assertEqual([v["sequence"] for v in versions], [1, 2, 3, 3])
        self.assertEqual([v["promoteStatus"] for v in versions],
                         ["patch.verified_ready"] * 3 + ["patch.no_update"])
        for v in versions:
            self.assertEqual(v["scan"]["attested"], True)
            self.assertEqual(v["scan"]["reason"], "CLEAN_AFFIRMED")
            self.assertEqual(v["engineBounds"], "COMPATIBLE")
            for h in ("canonicalSha256", "signatureSha256", "signedEnvelopeDigest",
                      "bundleSha256"):
                self.assertEqual(len(v[h]), 64)
        # Publish version hashes: each published bundle in the stand-in is the scanned bytes.
        remote = outcome(game, channel).publisher.remote
        for v in versions[:3]:
            self.assertEqual(hashlib.sha256(remote.fetch(v["remoteKey"], v["bundleSha256"]))
                             .hexdigest(), v["bundleSha256"])
        self.assertNotIn("remoteKey", versions[3])  # idempotent republish wrote nothing
        self.assertEqual(len(r["remote"]["objects"]), 3)
        # Rollback receipt.
        rb = r["rollback"]
        self.assertEqual((rb["invalidReleaseId"], rb["restoredReleaseId"], rb["status"]),
                         (rid(game, 3, channel), rid(game, 2, channel),
                          "patch.restored_last_known_good"))
        self.assertEqual(rb["remotePointer"], versions[1]["remoteKey"])
        self.assertEqual(r["remote"]["pointer"], versions[1]["remoteKey"])
        self.assertEqual(rb["restoredBundleSha256"], versions[1]["bundleSha256"])
        self.assertEqual(rb["stateAfter"], {"active": rid(game, 2, channel),
                                            "previousValid": None, "highestSequence": 3})
        self.assertEqual(rb["nextAcceptedSequenceMin"], 4)
        gap = rb["engineFallbackGap"]
        self.assertEqual(gap["previousValidAtRollback"], rid(game, 2, channel))
        self.assertIs(gap["previousValidIsCheckedKnownGood"], False)
        self.assertIs(gap["rollbackTargetKnownBad"], False)
        self.assertEqual(gap["clientStaysOnRestoredUntilSequence"], 4)
        # Client OTA replay from the stand-in matches the publisher.
        cr = r["clientReplay"]
        self.assertEqual([s["step"] for s in cr["steps"]],
                         ["offline_starter", "update_1", "update_2", "rollback"])
        self.assertEqual([s["result"] for s in cr["steps"]],
                         ["VERIFIED", "patch.verified_ready", "patch.verified_ready",
                          "patch.restored_last_known_good"])
        self.assertEqual(cr["active"]["releaseId"], rid(game, 2, channel))
        self.assertEqual(cr["active"]["signedEnvelopeDigest"], versions[1]["signedEnvelopeDigest"])
        self.assertEqual(cr["highestSequence"], 3)
        self.assertIs(cr["stagedBundlesAllAffirmedClean"], True)
        # Engine contract mirrors, stage vs production config, blocked gates.
        ec = r["engineContract"]
        self.assertEqual(ec["contentManifestMirrorEngineSha"],
                         "74202f5b37d584067b053d5b1096db3530699342")
        self.assertEqual(ec["contentEnvelopeMirrorEngineSha"], engine_envelope.ENGINE_CONTRACT_SHA)
        self.assertEqual(ec["certification"], "BLOCKED_ENG_M24")
        self.assertEqual(r["stageConfig"]["remote"], dry.STAND_IN_KIND)
        self.assertIs(r["stageConfig"]["network"], False)
        self.assertEqual(r["productionConfig"]["status"], "BLOCKED")
        self.assertEqual(r["productionConfig"]["remote"], "NOT_CONFIGURED")
        self.assertEqual(r["ownerProductionApproval"], "BLOCKED")
        for item in ("R2_CDN_WRITE", "ENG_M24_CERTIFICATION", "OWNER_PRODUCTION_APPROVAL",
                     "INDEPENDENT_QA"):
            self.assertIn(item, r["notVerified"])
        self.assertIs(r["productionAuthorized"], False)

    def test_all_five_profiles_on_development_and_family_test(self):
        self.assertEqual(len(ecm.GAME_IDS), 5)
        for game in ecm.GAME_IDS:
            for channel in (DEV, FAMILY):
                with self.subTest(game=game, channel=channel):
                    self.check(game, channel)

    def test_every_platform(self):
        for platform in ecm.PLATFORMS:
            with self.subTest(platform=platform):
                r = outcome("Dino_Islands", FAMILY, platform).receipt
                self.assertEqual(r["clientReplay"]["active"]["releaseId"],
                                 rid("Dino_Islands", 2, FAMILY, platform))

    def test_receipt_is_deterministic_for_one_key_and_json_safe(self):
        s = signer()
        a = dry.receipt_json(dry.publish_dry_run("Wonder_Pop", ANDROID, DEV, s, trusted(s),
                                                 engine=ENGINE, now=NOW).receipt)
        b = dry.receipt_json(dry.publish_dry_run("Wonder_Pop", ANDROID, DEV, s, trusted(s),
                                                 engine=ENGINE, now=NOW).receipt)
        self.assertEqual(a, b)
        self.assertNotIn(s.modulus.hex()[:32], a)
        self.assertNotIn(str(s._key.d)[:32], a)
        self.assertEqual(json.loads(a)["taskId"], "LFX-M13-008")


class TestNegatives(unittest.TestCase):
    def test_release_and_invalid_channels_are_refused_before_signing(self):
        s = signer()
        for channel in (RELEASE, True, 9, "0", None):
            with self.subTest(channel=channel):
                self.assertEqual(code_of(dry.publish_dry_run, "Coral_Rescue", ANDROID, channel,
                                         s, trusted(s), engine=ENGINE, now=NOW),
                                 "RELEASE_CHANNEL_REFUSED")
        self.assertEqual(s.calls, 0)
        # The underlying stages refuse it as well.
        spec = dataclasses.replace(publisher(s=s).spec(1, {PATH: dry.content_document(
            "Coral_Rescue", 1)}), channel=RELEASE)
        self.assertEqual(code_of(writer.sign, spec, s), "RELEASE_CHANNEL_REFUSED")
        self.assertEqual(code_of(ota.stage_release, b"x", b"y", {}, list(trusted(s)),
                                 "Coral_Rescue", ANDROID, RELEASE, ENGINE, NOW),
                         "RELEASE_CHANNEL_REFUSED")
        self.assertEqual(s.calls, 0)

    def test_scan_refusal_publishes_nothing(self):
        pub = publisher()
        pub.publish(pub.spec(1, {PATH: dry.content_document("Coral_Rescue", 1)}))
        before = (pub.state, pub.remote.keys(), pub.remote.pointer(pub.partition))
        leaking = pub.spec(2, {PATH: b'{"tool":"UltraGem"}'})  # Factory code marker
        with self.assertRaises(ps.PublishScanRefused) as ctx:
            pub.publish(leaking)
        self.assertEqual(ctx.exception.code, ps.REFUSED)
        self.assertEqual(ctx.exception.record["reason"], "LEAK_DETECTED")
        self.assertEqual((pub.state, pub.remote.keys(), pub.remote.pointer(pub.partition)),
                         before)
        self.assertEqual(len(pub.versions), 1)

    def test_unregistered_attestation_is_refused_and_publishes_nothing(self):
        pub = publisher()
        s = pub.signer
        spec = pub.spec(1, {PATH: dry.content_document("Coral_Rescue", 1)})
        canonical, signature = writer.sign(spec, s, trusted_keys=pub.trusted_keys)
        files = {PATH: spec.files[PATH][1]}
        scanned = ota.stage_release(canonical, signature, files, list(pub.trusted_keys),
                                    "Coral_Rescue", ANDROID, DEV, ENGINE, NOW)
        copy = dataclasses.replace(scanned)
        bare = scanned.release
        for name, candidate in (("copy", copy), ("bare", bare)):
            with self.subTest(name=name):
                with self.assertRaises(ps.ScanAttestationRefused) as ctx:
                    pub.promote_and_publish(candidate, canonical, signature)
                self.assertEqual(ctx.exception.code, ps.ATTESTATION_REFUSED)
        self.assertEqual(pub.remote.keys(), ())
        self.assertIsNone(pub.state.active)
        # An injected-scanner "clean" scan never becomes promotable either.
        clean = {"findings": [], "unityBundleMembersNotDecompressed": []}
        self.assertIn(code_of(ota.stage_release, canonical, signature, files,
                              list(pub.trusted_keys), "Coral_Rescue", ANDROID, DEV, ENGINE,
                              NOW, scanner=lambda *a, **k: clean),
                      {ps.REFUSED, ps.ATTESTATION_REFUSED})
        pub.promote_and_publish(scanned, canonical, signature)  # the genuine one publishes
        self.assertEqual(len(pub.remote.keys()), 1)

    def test_tampered_artifact_is_refused_at_fetch_and_by_the_client(self):
        out = outcome()
        pub = out.publisher
        v2 = pub.published[rid("Coral_Rescue", 2)]
        canonical, signature, files = pub.fetch_for_client(v2["releaseId"])
        swapped = dict(files, **{PATH: dry.content_document("Coral_Rescue", 9)})
        tampered = ps.bundle_bytes(canonical, signature, swapped)
        remote = dry.InMemoryRemoteStandIn()
        remote.put(v2["remoteKey"], tampered)  # a swapped object under the published key
        self.assertEqual(code_of(remote.fetch, v2["remoteKey"], v2["bundleSha256"]),
                         "REMOTE_OBJECT_HASH_MISMATCH")
        # Without the fetch hash check the client still rejects the swapped payload.
        starter = pub.fetch_for_client(rid("Coral_Rescue", 1))
        replay = ota.replay_engine_staging("Coral_Rescue", ANDROID, DEV, list(pub.trusted_keys),
                                           ENGINE, NOW, starter,
                                           [dry.unpack_bundle(tampered)], ["c.1"])
        self.assertEqual((replay["steps"][1]["result"], replay["steps"][1]["code"]),
                         ("REJECTED", "MISSING_OR_CORRUPTED_STAGED_PAYLOAD"))
        self.assertIsNone(replay["active"])  # nothing promoted; the client stays offline on v1
        self.assertEqual(replay["offlineSelection"]["releaseId"], rid("Coral_Rescue", 1))
        # A tampered manifest byte fails the signature; a corrupt zip is unreadable.
        forged = ps.bundle_bytes(canonical.replace(b"pub2", b"pub8"), signature, files)
        replay = ota.replay_engine_staging("Coral_Rescue", ANDROID, DEV, list(pub.trusted_keys),
                                           ENGINE, NOW, starter, [dry.unpack_bundle(forged)],
                                           ["c.1"])
        self.assertEqual(replay["steps"][1]["code"], "SIGNATURE_VERIFICATION_FAILED")
        broken = bytearray(tampered)
        broken[len(broken) // 2] ^= 0xFF
        self.assertIn(code_of(dry.unpack_bundle, bytes(broken)),
                      {"REMOTE_BUNDLE_UNREADABLE", "REMOTE_BUNDLE_LAYOUT_INVALID"})

    def test_sequence_reuse_and_stale_republish_are_refused_and_publish_nothing(self):
        pub = publisher()
        for version in (1, 2, 3):
            pub.publish(pub.spec(version, {PATH: dry.content_document("Coral_Rescue", version)}))
        keys = pub.remote.keys()
        state = pub.state
        reuse = pub.spec(3, {PATH: dry.content_document("Coral_Rescue", 7)},
                         release_id="coral-reuse-s3")
        self.assertEqual(code_of(pub.publish, reuse), "DOWNGRADE_OR_SEQUENCE_REUSE_REFUSED")
        older = pub.spec(2, {PATH: dry.content_document("Coral_Rescue", 8)},
                         release_id="coral-older-s2")
        self.assertEqual(code_of(pub.publish, older), "DOWNGRADE_OR_SEQUENCE_REUSE_REFUSED")
        self.assertEqual((pub.remote.keys(), pub.state), (keys, state))
        # After rollback the rolled-back version cannot be republished; a fix needs seq >= 4.
        rb = pub.rollback(rid("Coral_Rescue", 3))
        self.assertEqual(code_of(pub.publish, pub.spec(3, {PATH: dry.content_document(
            "Coral_Rescue", 3)})), "DOWNGRADE_OR_SEQUENCE_REUSE_REFUSED")
        fix = pub.publish(pub.spec(rb["nextAcceptedSequenceMin"], {PATH: dry.content_document(
            "Coral_Rescue", 4)}))
        self.assertEqual(fix["promoteStatus"], "patch.verified_ready")
        self.assertEqual(pub.remote.pointer(pub.partition), fix["remoteKey"])

    def test_stand_in_versions_are_immutable(self):
        remote = dry.InMemoryRemoteStandIn()
        self.assertEqual(remote.put("k", b"a"), "STORED")
        self.assertEqual(remote.put("k", b"a"), "IDENTICAL_NO_OP")
        self.assertEqual(code_of(remote.put, "k", b"b"), "REMOTE_VERSION_IMMUTABLE")
        self.assertEqual(remote.fetch("k", hashlib.sha256(b"a").hexdigest()), b"a")
        self.assertEqual(code_of(remote.fetch, "missing", "0" * 64), "REMOTE_OBJECT_MISSING")
        self.assertEqual(code_of(remote.set_pointer, ("g", 0, 0), "missing"),
                         "REMOTE_POINTER_TO_MISSING_OBJECT")
        self.assertEqual(remote.kind, "IN_MEMORY_REMOTE_STAND_IN_NOT_R2_NOT_CDN")

    def test_rollback_receipt_reports_the_engine_fallback_gap(self):
        """LFX-M10-009 finding: previous_valid is whatever was active before, known-bad or not."""
        pub = publisher("Garage_Legends", FAMILY)
        for version in (1, 2, 3):
            pub.publish(pub.spec(version, {PATH: dry.content_document("Garage_Legends",
                                                                      version)}))
        bad = rid("Garage_Legends", 2, FAMILY)  # suppose v2 was later found bad
        rb = pub.rollback(rid("Garage_Legends", 3, FAMILY), known_bad_release_ids=[bad])
        self.assertEqual(rb["restoredReleaseId"], bad)
        self.assertIs(rb["engineFallbackGap"]["rollbackTargetKnownBad"], True)
        self.assertEqual(rb["engineFallbackGap"]["rollbackTargetKnownBadSource"],
                         "CALLER_ASSERTED_NOT_CHECKED")
        self.assertEqual(rb["engineFallbackGap"]["clientStaysOnRestoredUntilSequence"], 4)
        # A second rollback has no previous valid release to go to.
        self.assertEqual(code_of(pub.rollback, bad),
                         "ROLLBACK_NEEDS_IDENTIFIED_INVALID_ACTIVE_AND_PRIOR_RELEASE")
        self.assertEqual(code_of(pub.rollback, "not-active"),
                         "ROLLBACK_NEEDS_IDENTIFIED_INVALID_ACTIVE_AND_PRIOR_RELEASE")

    def test_unreadable_bundles_raise_a_coded_error(self):
        """zlib/EOF/encrypted/unsupported-member failures become REMOTE_BUNDLE_UNREADABLE."""
        def deflated(data=b'{"level":1}' * 64):
            out = io.BytesIO()
            with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr(ps.MANIFEST_MEMBER, b"m")
                archive.writestr(ps.SIGNATURE_MEMBER, b"s")
                archive.writestr(PATH, data)
            return out.getvalue()

        def last_central_entry(raw):
            return raw.rfind(b"PK\x01\x02")

        def detail(bundle):
            with self.assertRaises(ecm.ContentManifestError) as ctx:
                dry.unpack_bundle(bundle)
            self.assertEqual(ctx.exception.code, "REMOTE_BUNDLE_UNREADABLE")
            return str(ctx.exception)

        raw = deflated()
        start = raw.find(PATH.encode("ascii")) + len(PATH)  # local header, no extra field
        details = set()
        for offset in range(0, 8):
            corrupt = bytearray(raw)
            corrupt[start + offset] ^= 0xFF
            details.add(detail(bytes(corrupt)).rsplit(": ", 1)[-1])
        self.assertIn("zlib.error", details)  # corrupt deflate data
        self.assertLessEqual(details, {"zlib.error", "zipfile.BadZipFile"})
        good = ps.bundle_bytes(b"m", b"s", {PATH: b'{"a":1}'})
        encrypted = bytearray(good)
        k = last_central_entry(encrypted)
        encrypted[k + 8:k + 10] = struct.pack("<H", 1)
        self.assertTrue(detail(bytes(encrypted)).endswith("builtins.RuntimeError"))
        unsupported = bytearray(good)
        k = last_central_entry(unsupported)
        unsupported[k + 10:k + 12] = struct.pack("<H", 99)
        self.assertTrue(detail(bytes(unsupported)).endswith("builtins.NotImplementedError"))
        for exc in (EOFError, OSError, zipfile.LargeZipFile, OverflowError):
            with self.subTest(injected=exc.__name__), \
                    mock.patch.object(dry.zipfile.ZipFile, "read", side_effect=exc("x")):
                self.assertTrue(detail(good).endswith(exc.__name__))
        self.assertEqual(dry.unpack_bundle(good)[2], {PATH: b'{"a":1}'})

    def test_corrupt_lzma_member_raises_a_coded_error(self):
        """A real ZIP_LZMA member with corrupt LZMA data -> REMOTE_BUNDLE_UNREADABLE."""
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_LZMA) as archive:
            archive.writestr(ps.MANIFEST_MEMBER, b"m")
            archive.writestr(ps.SIGNATURE_MEMBER, b"s")
            archive.writestr(PATH, b'{"level":1}' * 64)
        raw = out.getvalue()
        start = raw.find(PATH.encode("ascii")) + len(PATH)  # local header, no extra field
        details = set()
        for offset in range(9, 16):  # inside the LZMA stream, after zipfile's LZMA header
            corrupt = bytearray(raw)
            corrupt[start + offset] ^= 0xFF
            with self.assertRaises(ecm.ContentManifestError) as ctx:
                dry.unpack_bundle(bytes(corrupt))
            self.assertEqual(ctx.exception.code, "REMOTE_BUNDLE_UNREADABLE")
            details.add(str(ctx.exception).rsplit(": ", 1)[-1])
        self.assertIn("_lzma.LZMAError", details)
        self.assertLessEqual(details, {"_lzma.LZMAError", "zipfile.BadZipFile"})

    def test_wrong_key_is_refused_before_signing(self):
        pub = publisher()
        rogue = signer(label="m13-rogue")
        pub.signer = rogue  # same key id, different modulus than the pinned key
        self.assertEqual(code_of(pub.publish, pub.spec(1, {PATH: dry.content_document(
            "Coral_Rescue", 1)})), "WRITER_SIGNER_NOT_PINNED")
        self.assertEqual(rogue.calls, 0)
        self.assertEqual(pub.remote.keys(), ())


class TestKeyPolicy(unittest.TestCase):
    def test_no_network_disk_env_or_key_code(self):
        source = Path(dry.__file__).read_text(encoding="ascii")
        tree = ast.parse(source)
        imported = {alias.name.split(".")[0] for node in ast.walk(tree)
                    if isinstance(node, (ast.Import, ast.ImportFrom))
                    for alias in (node.names if isinstance(node, ast.Import)
                                  else [ast.alias(node.module or "")])}
        self.assertEqual(imported - {"__future__", "hashlib", "io", "json", "lzma", "zipfile", "zlib",
                                     "dataclasses", "types", "typing",
                                     "engine_content_manifest", "engine_envelope",
                                     "m14_manifest_writer", "m14_ota_replay",
                                     "m14_publish_scan"}, set())
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | \
            {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        for banned in ("open", "environ", "getenv", "Path", "read_bytes", "read_text",
                       "write_bytes", "write_text", "load_pem_private_key", "urlopen",
                       "socket", "subprocess", "requests", "boto3", "print", "__import__",
                       "eval", "exec", "compile", "importlib", "builtins", "globals", "vars",
                       "locals", "_ATTESTATION_SEAL", "_register", "_REGISTRY", "_SEAL",
                       "promote", "getattr", "setattr", "delattr", "hasattr", "__getattr__",
                       "__getattribute__", "__setattr__", "__dict__", "attrgetter",
                       "methodcaller", "operator"):
            self.assertNotIn(banned, names)
        self.assertNotIn(b"-" * 5 + b"BEGIN", Path(dry.__file__).read_bytes())

    def test_receipt_records_mirror_pins_against_engine_main(self):
        contract = outcome().receipt["engineContract"]
        self.assertEqual(contract["contentManifestMirrorEngineSha"],
                         "74202f5b37d584067b053d5b1096db3530699342")
        self.assertEqual(contract["contentEnvelopeMirrorEngineSha"],
                         "5f5aaac37a844b2d152dcc1a07e0c962a1b47ace")
        self.assertIs(contract["mirrorsArePinsNotEngineMain"], True)
        self.assertEqual(contract["engineMainAtQaReview"],
                         "3ccc1e3af72a6a4e241cb931f67641be57a5e52e")
        self.assertEqual(contract["mirrorDriftAtQaReview"],
                         "NONE_OBSERVED_PROMOTE_RECOVER_CANONICAL_BYTES_FORBIDDEN_KEYS")


if __name__ == "__main__":
    unittest.main()
