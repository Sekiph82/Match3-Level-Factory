"""LFX-M10-009: offline R2 wrong-level emergency-response drill (m10_emergency_drill.py).

Every manifest here is signed by the LFX-M14-002 writer with RSA keys generated at test runtime,
in memory only (tests/rsa_test_keys.py); nothing is read from or written to disk, env or network.
Wonder_Pop assertions are limited to its source rules at Wonder_Pop 2258c20 (TASKS.md: remote
disable belongs to the shared Engine/Factory; WOP-G08-009 adjacent valid levels, zero fake
win/grant, previous playable cache) and the Engine 74202f5 RemoteMetaPolicy/
RemoteDisabledLevelPlanner sources mirrored by the drill.
"""
from __future__ import annotations

import ast
import dataclasses
import functools
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import engine_content_manifest as ecm  # noqa: E402
import m10_emergency_drill as drill  # noqa: E402
import m14_manifest_writer as writer  # noqa: E402
from test_engine_content_manifest import ENGINE, NOW, code_of, public_key  # noqa: E402
from test_m14_manifest_writer import Signer  # noqa: E402

DEV, FAMILY, RELEASE = ecm.CHANNEL_DEVELOPMENT, ecm.CHANNEL_FAMILY_TEST, ecm.CHANNEL_RELEASE
ANDROID = ecm.PLATFORM_ANDROID
KEY_ID = "lfx-m10-drill-test"
OWNER_REF = "Owner/LFX-M10-009-drill-approval-reference"
BAD = 4


def drill_signer(label: str = "m10-drill", key_id: str = KEY_ID) -> Signer:
    return Signer(key_id, label)


def trusted(signer: Signer, **kw) -> tuple[ecm.PublicSigningKey, ...]:
    kw.setdefault("not_before", NOW - 86400)
    return (public_key(signer._key, signer.key_id, **kw),)


def run(game="Coral_Rescue", channel=DEV, platform=ANDROID, signer=None):
    signer = signer or drill_signer()
    return drill.run_drill(game, platform, channel, signer, trusted(signer), engine=ENGINE,
                           now=NOW, owner_review_reference=OWNER_REF)


@functools.lru_cache(maxsize=None)
def outcome(game="Coral_Rescue", channel=DEV, platform=ANDROID):
    return run(game, channel, platform)


def rid(game, n, channel=DEV, platform=ANDROID):
    return f"{game.lower()}-c{channel}-p{platform}-m10drill-r{n}"


def verified(out, n, game="Coral_Rescue", channel=DEV, keys=None):
    canonical, signature, files = out.releases[rid(game, n, channel)]
    manifest = ecm.parse_canonical(canonical)
    keys = keys if keys is not None else trusted(drill_signer())
    return ecm.verify_complete(manifest, signature, keys, game, ANDROID, channel, ENGINE, NOW,
                               files), dict(files)


def issue(files, sequence, meta=(), game="Coral_Rescue", signer=None, channel=DEV,
          release_id=None):
    """Sign and verify an arbitrary drill release (test fixture builder)."""
    signer = signer or drill_signer()
    spec = writer.ReleaseSpec(game, ANDROID, channel, release_id or f"fixture-s{sequence}",
                              sequence, signer.key_id, ENGINE, ENGINE, NOW - 3600,
                              NOW + 86400, {p: (ecm.KIND_JSON, b) for p, b in files.items()},
                              tuple(meta))
    canonical, signature = writer.sign(spec, signer, trusted_keys=trusted(signer))
    manifest = ecm.parse_canonical(canonical)
    return ecm.verify_complete(manifest, signature, trusted(signer), game, ANDROID, channel,
                               ENGINE, NOW, files), dict(files)


def issue_unchecked(files, sequence, game="Coral_Rescue"):
    """Sign without the writer (which refuses invalid declared JSON) to model a bad object."""
    signer = drill_signer()
    entries = tuple(ecm.ContentEntry(p, ecm.KIND_JSON, len(b), ecm.sha256_hex(b))
                    for p, b in files.items())
    manifest = ecm.ContentManifest(game, ANDROID, DEV, f"unchecked-s{sequence}", KEY_ID, ENGINE,
                                   ENGINE, NOW - 3600, NOW + 86400, entries, ecm.SCHEMA,
                                   sequence)
    canonical = manifest.canonical_bytes()
    signature = signer.sign_encoded(ecm.expected_pkcs1_v15_sha256(canonical,
                                                                   len(signer.modulus)))
    return ecm.verify_complete(ecm.parse_canonical(canonical), signature, trusted(signer), game,
                               ANDROID, DEV, ENGINE, NOW, files), dict(files)


def certified(game="Coral_Rescue"):
    docs = {i: drill.level_document(game, i, 1, 20 + i) for i in range(1, BAD)}
    docs[BAD] = drill.level_document(game, BAD, 2, 24)
    return docs


def level_files(docs):
    return {drill.level_path(i): b for i, b in docs.items()}


class TestDrillAllProfiles(unittest.TestCase):
    def check_receipt(self, game, channel):
        r = outcome(game, channel).receipt
        self.assertEqual((r["taskId"], r["gameId"], r["channel"]), ("LFX-M10-009", game, channel))
        self.assertEqual(r["mode"], "OFFLINE_DETERMINISTIC_DRILL")
        self.assertEqual([e["step"] for e in r["timeline"]], [0, 1, 2, 3, 4, 5, 6])
        ats = [e["at"] for e in r["timeline"]]
        self.assertEqual(ats, sorted(ats))
        steps = {e["step"]: e for e in r["timeline"]}
        # 0 baseline clean, 1 bad level staged with a valid signature, 2 detected.
        self.assertEqual(steps[0]["findings"], 0)
        self.assertTrue(steps[1]["signatureVerified"])
        self.assertEqual((steps[2]["levelId"], steps[2]["rule"], steps[2]["reason"]),
                         (BAD, "LEVEL_VERSION_BELOW_CANONICAL", "BAD_HASH"))
        # 3 one signed release carries the payload change and META_DISABLED_LEVEL.
        self.assertEqual(steps[3]["releaseId"], rid(game, 3, channel))
        self.assertEqual(steps[3]["neutralId"], f"level.{BAD}")
        self.assertTrue(steps[3]["atomicPayloadAndDisable"])
        self.assertTrue(steps[3]["reissueByteIdentical"])
        # 4 fallback: cached client recovers to last-known-good, fresh install uses the starter.
        cached = steps[4]["cachedClient"]
        self.assertEqual(cached["recoverStatus"], "patch.restored_last_known_good")
        self.assertEqual(cached["offlineSelected"], rid(game, 1, channel))
        self.assertEqual(cached["state"], {"active": rid(game, 1, channel),
                                           "previousValid": None, "highestSequence": 2})
        self.assertEqual(cached["laterPromoteDisable"], "patch.verified_ready")
        self.assertEqual(steps[4]["freshInstallOfflineSelected"], rid(game, 1, channel))
        online = steps[4]["onlineClient"]
        self.assertEqual(online["promoteStatus"], "patch.verified_ready")
        self.assertTrue(online["levelDisabled"])
        self.assertEqual(online["reasonKey"], "level.remote_disabled")
        self.assertEqual(online["playableNeighborIds"], [BAD - 1, BAD + 1])
        self.assertIs(online["canGrantReward"], False)
        self.assertIs(online["canForgeCompletedState"], False)
        # 5 re-enable at the canonical version, 6 invariants.
        self.assertEqual((steps[5]["levelVersion"], steps[5]["levelDisabled"],
                          steps[5]["promoteStatus"]), (2, False, "patch.verified_ready"))
        self.assertEqual(steps[6]["doubleDisableRefused"], "DOUBLE_DISABLE_REFUSED")
        self.assertEqual(steps[6]["reenableBelowCanonicalRefused"],
                         "LEVEL_VERSION_BELOW_CANONICAL")
        self.assertEqual(steps[6]["staleDisableReplayRefused"],
                         "DOWNGRADE_OR_SEQUENCE_REUSE_REFUSED")
        self.assertEqual(steps[6]["staleBadReleaseReplayRefused"],
                         "DOWNGRADE_OR_SEQUENCE_REUSE_REFUSED")
        self.assertEqual((steps[6]["activeReplayStatus"], steps[6]["activeReplayApplied"]),
                         ("patch.no_update", False))
        # Versions, hashes, decision, owner approval, NOT_VERIFIED.
        v = r["versions"]
        self.assertEqual((v["canonicalLevel"]["levelVersion"], v["stagedBadLevel"]["levelVersion"]),
                         (2, 1))
        self.assertNotEqual(v["canonicalLevel"]["sha256"], v["stagedBadLevel"]["sha256"])
        self.assertEqual(list(v["releaseSequences"].values()), [1, 2, 3, 4])
        h = r["hashes"]
        self.assertEqual(h[rid(game, 3, channel)]["disabledLevelIds"], [BAD])
        self.assertEqual(h[rid(game, 4, channel)]["disabledLevelIds"], [])
        self.assertEqual(h[rid(game, 4, channel)]["enabledLevelIds"], [BAD])
        for item in h.values():
            self.assertEqual(len(item["signedEnvelopeDigest"]), 64)
        self.assertEqual(r["decision"]["disableReleaseId"], rid(game, 3, channel))
        self.assertEqual(r["decision"]["reenableReleaseId"], rid(game, 4, channel))
        self.assertEqual(r["ownerApproval"], {"reference": OWNER_REF, "status": "UNVERIFIED"})
        for item in ("REAL_INCIDENT", "DRIVE_INCIDENT_REPORT", "R2_CDN_WRITE_OR_DELETE",
                     "OWNER_APPROVAL", "INDEPENDENT_QA"):
            self.assertIn(item, r["notVerified"])
        for flag in ("playerSaveModified", "rewardsGranted", "remoteObjectsWrittenOrDeleted",
                     "releaseChannelWritable", "productionAuthorized"):
            self.assertIs(r[flag], False)
        self.assertEqual(r["productionKeysStatus"], "BLOCKED_LFX_M14_006")

    def test_drill_for_all_five_profiles_on_development_and_family_test(self):
        self.assertEqual(len(ecm.GAME_IDS), 5)
        for game in ecm.GAME_IDS:
            for channel in (DEV, FAMILY):
                with self.subTest(game=game, channel=channel):
                    self.check_receipt(game, channel)

    def test_drill_on_every_platform(self):
        for platform in ecm.PLATFORMS:
            with self.subTest(platform=platform):
                r = outcome("Garage_Legends", FAMILY, platform).receipt
                self.assertEqual(r["platform"], platform)
                self.assertEqual(r["timeline"][-1]["staleDisableReplayRefused"],
                                 "DOWNGRADE_OR_SEQUENCE_REUSE_REFUSED")

    def test_receipt_is_deterministic_and_json_safe(self):
        first = drill.receipt_json(run().receipt)
        second = drill.receipt_json(run().receipt)
        self.assertEqual(first, second)
        self.assertEqual(json.loads(first)["taskId"], "LFX-M10-009")
        signer = drill_signer()
        self.assertNotIn(signer.modulus.hex()[:32], first)
        self.assertNotIn(str(signer._key.d)[:32], first)

    def test_receipt_differs_across_runtime_keys_only_in_signature_digests(self):
        """Runtime test keys differ per process; only signature-bound digests may change."""
        def strip(receipt):
            doc = json.loads(drill.receipt_json(receipt))
            for item in doc["hashes"].values():
                self.assertEqual(len(item.pop("signedEnvelopeDigest")), 64)
            return doc
        first = run(signer=drill_signer()).receipt
        second = run(signer=drill_signer(label="m10-drill-alt")).receipt
        self.assertNotEqual(drill.receipt_json(first), drill.receipt_json(second))
        self.assertEqual(strip(first), strip(second))

    def test_release_channel_is_refused_before_anything_is_signed(self):
        signer = drill_signer()
        for channel in (RELEASE, True, 7, "0", None):
            with self.subTest(channel=channel):
                self.assertEqual(code_of(drill.run_drill, "Coral_Rescue", ANDROID, channel,
                                         signer, trusted(signer), engine=ENGINE, now=NOW,
                                         owner_review_reference=OWNER_REF),
                                 "DRILL_CHANNEL_REFUSED")
        self.assertEqual(signer.calls, 0)
        # The writer itself also refuses a Release-channel disable manifest.
        meta = (ecm.MetaCommand("Coral_Rescue", "rel-disable", ecm.META_DISABLED_LEVEL,
                                "level.4", False),)
        spec = writer.ReleaseSpec("Coral_Rescue", ANDROID, RELEASE, "rel-1", 3, KEY_ID, ENGINE,
                                  ENGINE, NOW - 3600, NOW + 86400,
                                  {drill.level_path(1): (ecm.KIND_JSON, certified()[1])}, meta)
        self.assertEqual(code_of(writer.sign, spec, signer), "RELEASE_CHANNEL_REFUSED")
        self.assertEqual(signer.calls, 0)

    def test_unknown_game_and_missing_owner_reference_are_refused(self):
        signer = drill_signer()
        self.assertEqual(code_of(drill.run_drill, "Unknown_Game", ANDROID, DEV, signer,
                                 trusted(signer), engine=ENGINE, now=NOW,
                                 owner_review_reference=OWNER_REF), "DRILL_GAME_UNKNOWN")
        with self.assertRaises(ValueError):  # propose_disabled_levels requires a reference
            drill.run_drill("Coral_Rescue", ANDROID, DEV, signer, trusted(signer),
                            engine=ENGINE, now=NOW, owner_review_reference=" ")


class TestDetection(unittest.TestCase):
    def test_signed_wrong_level_verifies_but_is_detected(self):
        out = outcome()
        r2, files = verified(out, 2)  # the signature does not catch a wrong object
        findings = drill.detect_wrong_levels(r2, files, out.registry)
        self.assertEqual([(f.level_id, f.rule, f.reason, f.served_version, f.canonical_version)
                          for f in findings],
                         [(BAD, "LEVEL_VERSION_BELOW_CANONICAL", "BAD_HASH", 1, 2)])
        for n in (1, 3, 4):
            release, files = verified(out, n)
            self.assertEqual(drill.detect_wrong_levels(release, files, out.registry), ())

    def test_each_detection_rule(self):
        docs = certified()
        registry = drill.canonical_registry("Coral_Rescue", docs)
        other = drill.level_document("Garage_Legends", BAD, 2, 24)
        cases = {
            "LEVEL_JSON_UNPARSEABLE": b'{"levelId":4,',
            "LEVEL_IDENTITY_MISMATCH": docs[3],  # level 3 object served at level 4's path
            "LEVEL_VERSION_BELOW_CANONICAL": drill.level_document("Coral_Rescue", BAD, 1, 24),
            "LEVEL_NOT_CANONICAL_BYTES": drill.level_document("Coral_Rescue", BAD, 2, 25),
        }
        for seq, (rule, data) in enumerate(cases.items(), start=1):
            with self.subTest(rule=rule):
                files = level_files(docs)
                files[drill.level_path(BAD)] = data
                if rule == "LEVEL_JSON_UNPARSEABLE":
                    self.assertEqual(code_of(issue, files, seq), "WRITER_JSON_INVALID")
                    release, files = issue_unchecked(files, seq)
                else:
                    release, files = issue(files, seq)
                found = drill.detect_wrong_levels(release, files, registry)
                self.assertEqual([(f.level_id, f.rule) for f in found], [(BAD, rule)])
                self.assertEqual(found[0].reason,
                                 "CRASH_ON_OPEN" if rule == "LEVEL_JSON_UNPARSEABLE"
                                 else "BAD_HASH")
        files = level_files(docs)
        files[drill.level_path(BAD)] = other  # another title's level object
        release, files = issue(files, 9)
        self.assertEqual([f.rule for f in drill.detect_wrong_levels(release, files, registry)],
                         ["LEVEL_IDENTITY_MISMATCH"])
        files = level_files(docs)
        files[drill.level_path(7)] = drill.level_document("Coral_Rescue", 7, 1, 20)
        release, files = issue(files, 10)
        self.assertEqual([f.rule for f in drill.detect_wrong_levels(release, files, registry)],
                         ["LEVEL_NOT_IN_CANONICAL_REGISTRY"])
        newer = drill.level_document("Coral_Rescue", BAD, 3, 24)
        files = level_files(docs)
        files[drill.level_path(BAD)] = newer
        release, files = issue(files, 11)
        self.assertEqual([f.rule for f in drill.detect_wrong_levels(release, files, registry)],
                         ["LEVEL_NOT_CANONICAL_BYTES"])

    def test_detection_only_reads_the_verified_release_payload(self):
        out = outcome()
        r2, files = verified(out, 2)
        swapped = dict(files)
        swapped[drill.level_path(BAD)] = certified()[BAD]
        self.assertEqual(code_of(drill.detect_wrong_levels, r2, swapped, out.registry),
                         "DRILL_PAYLOAD_NOT_RELEASE_BYTES")
        extra = dict(files, **{"levels/level_0009.json": b"{}"})
        self.assertEqual(code_of(drill.detect_wrong_levels, r2, extra, out.registry),
                         "DRILL_PAYLOAD_NOT_RELEASE_BYTES")
        self.assertEqual(code_of(drill.detect_wrong_levels, object(), files, out.registry),
                         "UNVERIFIED_RELEASE_REFUSED")

    def test_level_paths_round_trip_exactly(self):
        self.assertEqual(drill.level_path(4), "levels/level_0004.json")
        self.assertEqual(drill.level_id_of_path("levels/level_0004.json"), 4)
        for path in ("levels/level_04.json", "levels/level_00004.json", "levels/level_0000.json",
                     "levels/level_0004.JSON", "x/levels/level_0004.json", 4, None):
            self.assertIsNone(drill.level_id_of_path(path))


class TestNegativeFixtures(unittest.TestCase):
    def test_tampered_disable_manifest_is_refused(self):
        out = outcome()
        canonical, signature, files = out.releases[rid("Coral_Rescue", 3)]
        keys = trusted(drill_signer())
        manifest = ecm.parse_canonical(canonical)
        # Retarget the signed disable to another level, or flip it to enable.
        retarget = ecm.parse_canonical(canonical.replace(b"level.4", b"level.3"))
        flipped = dataclasses.replace(manifest, meta_commands=tuple(
            dataclasses.replace(m, enable=True) for m in manifest.meta_commands))
        for name, forged in (("retarget", retarget), ("flip", flipped)):
            with self.subTest(name=name):
                self.assertEqual(code_of(ecm.verify_complete, forged, signature, keys,
                                         "Coral_Rescue", ANDROID, DEV, ENGINE, NOW, files),
                                 "SIGNATURE_VERIFICATION_FAILED")
        # Re-adding the bad object to the disable release's payload is not the signed set.
        r2_files = out.releases[rid("Coral_Rescue", 2)][2]
        padded = dict(files)
        padded[drill.level_path(BAD)] = r2_files[drill.level_path(BAD)]
        self.assertEqual(code_of(ecm.verify_complete, manifest, signature, keys,
                                 "Coral_Rescue", ANDROID, DEV, ENGINE, NOW, padded),
                         "INCOMPLETE_EXTRA_OR_UNSAFE_STAGED_PATHS")
        self.assertEqual(code_of(ecm.verify_complete, manifest, bytes(signature[:-1]) + bytes(
            [signature[-1] ^ 1]), keys, "Coral_Rescue", ANDROID, DEV, ENGINE, NOW, files),
                         "SIGNATURE_VERIFICATION_FAILED")

    def disable_spec_for(self, out):
        r2, files = verified(out, 2)
        findings = drill.detect_wrong_levels(r2, files, out.registry)
        proposal = drill.plan_disable(r2, findings, (BAD,), OWNER_REF)
        return drill.disable_release_spec(r2, files, findings, proposal,
                                          release_id="wrong-key-r3", sequence=3,
                                          key_id=KEY_ID, issued_at=NOW - 3600,
                                          expires_at=NOW + 86400)

    def test_wrong_key_disable_is_refused(self):
        out = outcome()
        spec = self.disable_spec_for(out)
        pinned = drill_signer()
        rogue = drill_signer(label="m10-rogue")  # same key id, different modulus
        self.assertEqual(code_of(writer.sign, spec, rogue, trusted_keys=trusted(pinned)),
                         "WRITER_SIGNER_NOT_PINNED")
        self.assertEqual(rogue.calls, 0)
        # Without the writer's pin check the rogue signature still fails every client check.
        canonical, signature = writer.sign(spec, rogue)
        manifest = ecm.parse_canonical(canonical)
        files = {p: b for p, (_, b) in spec.files.items()}
        self.assertEqual(code_of(ecm.verify_complete, manifest, signature, trusted(pinned),
                                 "Coral_Rescue", ANDROID, DEV, ENGINE, NOW, files),
                         "SIGNATURE_VERIFICATION_FAILED")
        # A cached rogue-signed disable is skipped at launch: last-known-good is used.
        rogue_sealed = ecm.verify_complete(manifest, signature, trusted(rogue), "Coral_Rescue",
                                           ANDROID, DEV, ENGINE, NOW, files)
        r1, _ = verified(out, 1)
        state = ecm.ReleaseState("Coral_Rescue", ANDROID, DEV, rogue_sealed, r1, 3)
        chosen = ecm.offline_bootstrap_select(state, None, trusted(pinned), ENGINE, NOW)
        self.assertEqual(chosen.manifest.release_id, rid("Coral_Rescue", 1))
        # An unpinned key id, and a revoked pinned key.
        other = drill_signer(key_id="lfx-m10-unpinned")
        other_spec = dataclasses.replace(spec, key_id="lfx-m10-unpinned")
        canonical, signature = writer.sign(other_spec, other)
        self.assertEqual(code_of(ecm.verify_complete, ecm.parse_canonical(canonical), signature,
                                 trusted(pinned), "Coral_Rescue", ANDROID, DEV, ENGINE, NOW,
                                 files), "SIGNING_KEY_MISSING_EXPIRED_OR_REVOKED")
        canonical, signature = writer.sign(spec, pinned)
        self.assertEqual(code_of(ecm.verify_complete, ecm.parse_canonical(canonical), signature,
                                 trusted(pinned, revoked=True), "Coral_Rescue", ANDROID, DEV,
                                 ENGINE, NOW, files), "SIGNING_KEY_MISSING_EXPIRED_OR_REVOKED")

    def test_disable_aimed_at_the_wrong_level_is_refused(self):
        out = outcome()
        r2, files = verified(out, 2)
        findings = drill.detect_wrong_levels(r2, files, out.registry)
        for targets, code in (((3,), "DISABLE_TARGET_NOT_DETECTED"),
                              ((3, BAD), "DISABLE_TARGET_NOT_DETECTED"),
                              ((), "DISABLE_REQUEST_INVALID"),
                              ((BAD, BAD), "DISABLE_REQUEST_INVALID"),
                              (("4",), "DISABLE_REQUEST_INVALID")):
            with self.subTest(targets=targets):
                self.assertEqual(code_of(drill.plan_disable, r2, findings, targets, OWNER_REF),
                                 code)
        # A forged-through wrong-level disable (level 3) leaves level 4 served and enabled.
        meta = (ecm.MetaCommand("Coral_Rescue", "wrong-target", ecm.META_DISABLED_LEVEL,
                                "level.3", False),)
        wrong, wrong_files = issue(files, 3, meta)
        self.assertEqual(code_of(drill.verify_disable_effective, wrong, wrong_files, findings),
                         "DISABLE_DOES_NOT_COVER_DETECTED_LEVEL")
        self.assertFalse(drill.evaluate_level("Coral_Rescue", wrong, BAD, (3, 5)).disabled)
        self.assertEqual(drill.evaluate_level("Coral_Rescue", wrong, BAD, (3, 5))
                         .playable_neighbor_ids, (5,))
        # A proposal pinned to another release, or for other findings, is refused.
        r1, r1_files = verified(out, 1)
        proposal = drill.plan_disable(r2, findings, (BAD,), OWNER_REF)
        stale = dict(proposal, pinnedManifestSha256=r1.signed_envelope_digest)
        self.assertEqual(code_of(drill.disable_release_spec, r2, files, findings, stale,
                                 release_id="x-r3", sequence=3, key_id=KEY_ID,
                                 issued_at=NOW - 3600, expires_at=NOW + 86400),
                         "DISABLE_PROPOSAL_NOT_FOR_STAGED_RELEASE")
        self.assertEqual(code_of(drill.disable_release_spec, r2, files, (), proposal,
                                 release_id="x-r3", sequence=3, key_id=KEY_ID,
                                 issued_at=NOW - 3600, expires_at=NOW + 86400),
                         "DISABLE_PROPOSAL_FINDINGS_MISMATCH")
        # A cross-title disable command is refused by the manifest model.
        with self.assertRaises(ecm.ContentManifestError):
            issue(files, 3, (ecm.MetaCommand("Garage_Legends", "cross", ecm.META_DISABLED_LEVEL,
                                              "level.4", False),))

    def test_stale_disable_replayed_after_reenable_is_refused(self):
        out = outcome()
        releases = [verified(out, n)[0] for n in (1, 2, 3, 4)]
        state = ecm.ReleaseState("Coral_Rescue", ANDROID, DEV)
        for release in releases:
            state = ecm.promote(state, release).result
        self.assertEqual(state.active.manifest.release_id, rid("Coral_Rescue", 4))
        for stale in releases[:3]:
            with self.subTest(release=stale.manifest.release_id):
                self.assertEqual(code_of(ecm.promote, state, stale),
                                 "DOWNGRADE_OR_SEQUENCE_REUSE_REFUSED")
        replay = ecm.promote(state, releases[3])
        self.assertEqual((replay.applied, replay.status_key), (False, "patch.no_update"))
        self.assertIs(replay.result, state)
        self.assertFalse(drill.evaluate_level("Coral_Rescue", state.active, BAD, (3,)).disabled)
        # A re-signed copy of the old disable at a reused sequence is also refused.
        out_files = out.releases[rid("Coral_Rescue", 3)][2]
        resigned, _ = issue(dict(out_files), 4, releases[2].manifest.meta_commands,
                            release_id="replay-r3")
        self.assertEqual(code_of(ecm.promote, state, resigned),
                         "DOWNGRADE_OR_SEQUENCE_REUSE_REFUSED")

    def test_double_disable_and_rollback_below_canonical_are_refused(self):
        out = outcome()
        r2, r2_files = verified(out, 2)
        r3, r3_files = verified(out, 3)
        r4, r4_files = verified(out, 4)
        findings = drill.detect_wrong_levels(r2, r2_files, out.registry)
        self.assertEqual(code_of(drill.plan_disable, r3, findings, (BAD,), OWNER_REF),
                         "DOUBLE_DISABLE_REFUSED")
        docs = certified()
        kw = dict(release_id="x-r4", sequence=5, key_id=KEY_ID, issued_at=NOW - 3600,
                  expires_at=NOW + 86400)
        stale = out.releases[rid("Coral_Rescue", 2)][2][drill.level_path(BAD)]
        for data, code in ((stale, "LEVEL_VERSION_BELOW_CANONICAL"),
                           (drill.level_document("Coral_Rescue", BAD, 2, 99),
                            "REENABLE_NOT_CANONICAL_BYTES"),
                           (drill.level_document("Coral_Rescue", BAD, 3, 24),
                            "REENABLE_NOT_CANONICAL_BYTES"),
                           (b"{", "REENABLE_NOT_CANONICAL_BYTES")):
            with self.subTest(data=data[:40]):
                self.assertEqual(code_of(drill.reenable_release_spec, r3, r3_files,
                                         out.registry, {BAD: data}, **kw), code)
        self.assertEqual(code_of(drill.reenable_release_spec, r3, r3_files, out.registry,
                                 {3: docs[3]}, **kw), "REENABLE_TARGET_NOT_DISABLED")
        self.assertEqual(code_of(drill.reenable_release_spec, r4, r4_files, out.registry,
                                 {BAD: docs[BAD]}, **kw), "REENABLE_TARGET_NOT_DISABLED")
        self.assertEqual(code_of(drill.reenable_release_spec, r3, r3_files, out.registry,
                                 {BAD: docs[BAD]}, **dict(kw, sequence=3)),
                         "DRILL_SEQUENCE_NOT_MONOTONIC")
        proposal = drill.plan_disable(r2, findings, (BAD,), OWNER_REF)
        self.assertEqual(code_of(drill.disable_release_spec, r2, r2_files, findings, proposal,
                                 **dict(kw, sequence=2)), "DRILL_SEQUENCE_NOT_MONOTONIC")

    def test_reenable_restores_canonical_bytes_exactly(self):
        out = outcome()
        r4, files = verified(out, 4)
        self.assertEqual(files[drill.level_path(BAD)], certified()[BAD])
        drill.verify_reenable_effective(r4, files, out.registry, (BAD,))
        r3, r3_files = verified(out, 3)
        self.assertEqual(code_of(drill.verify_reenable_effective, r3, r3_files, out.registry,
                                 (BAD,)), "REENABLE_NOT_EFFECTIVE")
        r2, r2_files = verified(out, 2)
        self.assertEqual(code_of(drill.verify_reenable_effective, r2, r2_files, out.registry,
                                 (BAD,)), "REENABLE_RELEASE_STILL_SERVES_WRONG_LEVEL")


class TestEngineMirrorAndWonderPop(unittest.TestCase):
    def test_evaluate_level_mirrors_engine_bounds(self):
        out = outcome()
        r3, _ = verified(out, 3)
        for neighbors in ((BAD,), (0,), (3, 3), tuple(range(5, 70)), ("3",), (True,)):
            with self.subTest(neighbors=neighbors[:3]):
                self.assertEqual(code_of(drill.evaluate_level, "Coral_Rescue", r3, BAD,
                                         neighbors), "UNTRUSTED_NEIGHBOR_CANDIDATES")
        self.assertEqual(code_of(drill.evaluate_level, "Garage_Legends", r3, BAD, (3,)),
                         "FOREIGN_DISABLED_LEVEL_MANIFEST")
        view = drill.evaluate_level("Coral_Rescue", r3, 3, (BAD, 2))
        self.assertEqual((view.disabled, view.playable_neighbor_ids), (False, (2,)))
        self.assertEqual(len(drill.evaluate_level("Coral_Rescue", r3, 1,
                                                  tuple(range(2, 66))).playable_neighbor_ids),
                         63)

    def test_wonder_pop_only_source_rule_assertions(self):
        game = "Wonder_Pop"
        out = outcome(game, FAMILY)
        r = out.receipt
        steps = {e["step"]: e for e in r["timeline"]}
        # Wonder_Pop TASKS (2258c20): remote disable is shared Engine/Factory behaviour, so the
        # same drill path runs; WOP-G08-009: adjacent valid levels playable, zero fake
        # win/grant, previous playable cache.
        self.assertEqual(steps[4]["onlineClient"]["playableNeighborIds"], [BAD - 1, BAD + 1])
        self.assertIs(steps[4]["onlineClient"]["canGrantReward"], False)
        self.assertIs(steps[4]["onlineClient"]["canForgeCompletedState"], False)
        self.assertEqual(steps[4]["cachedClient"]["offlineSelected"], rid(game, 1, FAMILY))
        coral = outcome("Coral_Rescue", FAMILY).receipt
        self.assertEqual([sorted(e) for e in r["timeline"]],
                         [sorted(e) for e in coral["timeline"]])
        # Engine 74202f5 RemoteMetaPolicy.Allow: a signed, bound DisabledLevel command is
        # allowed for every profile without an age or commerce condition.
        r3, _ = verified(out, 3, game, FAMILY)
        command = r3.manifest.meta_commands[0]
        self.assertEqual(command.kind, ecm.META_DISABLED_LEVEL)
        self.assertTrue(drill.meta_policy_allows(game, command, r3, age_eligible=False,
                                                 commerce_approved=False))
        unbound = dataclasses.replace(command, enable=True)
        self.assertEqual(code_of(drill.meta_policy_allows, game, unbound, r3,
                                 age_eligible=True, commerce_approved=True),
                         "META_UNSIGNED_UNBOUND_OR_CROSS_TITLE")
        self.assertEqual(code_of(drill.meta_policy_allows, "Coral_Rescue", command, r3,
                                 age_eligible=True, commerce_approved=True),
                         "META_UNSIGNED_UNBOUND_OR_CROSS_TITLE")

    def test_every_drill_release_carries_only_disabled_level_meta(self):
        for game in ecm.GAME_IDS:
            for channel in (DEV, FAMILY):
                for canonical, _s, _f in outcome(game, channel).releases.values():
                    kinds = {m.kind for m in ecm.parse_canonical(canonical).meta_commands}
                    self.assertLessEqual(kinds, {ecm.META_DISABLED_LEVEL})


class TestKeyPolicy(unittest.TestCase):
    def test_drill_has_no_key_loading_file_env_or_network_code(self):
        source = Path(drill.__file__).read_text(encoding="ascii")
        tree = ast.parse(source)
        imported = {alias.name.split(".")[0] for node in ast.walk(tree)
                    if isinstance(node, (ast.Import, ast.ImportFrom))
                    for alias in (node.names if isinstance(node, ast.Import)
                                  else [ast.alias(node.module or "")])}
        self.assertEqual(imported - {"__future__", "hashlib", "json", "re", "dataclasses",
                                     "types", "typing", "engine_content_manifest",
                                     "m14_manifest_writer", "disabled_levels",
                                     "emergency_gate"}, set())
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | \
            {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        for banned in ("open", "environ", "getenv", "Path", "read_bytes", "read_text",
                       "load_pem_private_key", "urlopen", "socket", "subprocess", "print",
                       "__import__", "eval", "exec", "compile", "importlib", "builtins",
                       "globals", "getattr_static", "vars", "locals", "_SEAL", "_seal"):
            self.assertNotIn(banned, names)
        self.assertNotIn(b"-" * 5 + b"BEGIN", Path(drill.__file__).read_bytes())


if __name__ == "__main__":
    unittest.main()
