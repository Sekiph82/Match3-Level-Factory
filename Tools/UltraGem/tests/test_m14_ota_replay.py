"""Tests for LFX-M14-003: Offline staging manifest validation — OTA replay."""
from __future__ import annotations

import hashlib
import json
import sys
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from m14_ota_replay import (
    legacy_apply_update,
    legacy_check_engine_schema_min,
    legacy_check_rollback,
    legacy_replay_staging_sequence,
    legacy_validate_manifest,
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_digest(manifest: dict) -> str:
    """Compute the integrityDigest over the canonical key set."""
    canonical = json.dumps(
        {k: manifest[k] for k in
         ("profileId", "version", "levelPackSha256", "schemaVersion")},
        sort_keys=True, separators=(",", ":"))
    return _sha256(canonical.encode())


FAKE_SHA = "a" * 64


def _manifest(profile: str = "Coral_Rescue",
              version: int = 1,
              sha: str = FAKE_SHA,
              schema: int = 1,
              engine_min: int = 1,
              claims: list | None = None,
              integrity: bool = False) -> dict:
    m: dict = {
        "profileId": profile,
        "version": version,
        "levelPackSha256": sha,
        "schemaVersion": schema,
        "engineSchemaVersionMin": engine_min,
    }
    if claims is not None:
        m["claimIds"] = claims
    if integrity:
        m["integrityDigest"] = _canonical_digest(m)
    return m


class TestValidateManifest(unittest.TestCase):
    def test_valid_minimal(self):
        r = legacy_validate_manifest(_manifest())
        self.assertEqual(r["status"], "VALID")
        self.assertEqual(r["profileId"], "Coral_Rescue")
        self.assertEqual(r["version"], 1)
        self.assertFalse(r["productionAuthorized"])
        self.assertTrue(r["prototype"])

    def test_valid_with_integrity(self):
        m = _manifest(integrity=True)
        r = legacy_validate_manifest(m)
        self.assertEqual(r["integrityStatus"], "VALID")
        self.assertEqual(r["status"], "VALID")

    def test_corrupted_integrity_digest(self):
        m = _manifest()
        m["integrityDigest"] = "b" * 64  # wrong
        r = legacy_validate_manifest(m)
        self.assertEqual(r["integrityStatus"], "CORRUPTED")
        self.assertEqual(r["status"], "CORRUPTED")

    def test_claims_preserved(self):
        m = _manifest(claims=["clm-001", "clm-002"])
        r = legacy_validate_manifest(m)
        self.assertEqual(r["claimsPreserved"], ["clm-001", "clm-002"])

    def test_all_five_profiles(self):
        for p in ("Coral_Rescue", "Garage_Legends", "Dino_Islands",
                  "The_Fractured_Realms", "Wonder_Pop"):
            r = legacy_validate_manifest(_manifest(profile=p))
            self.assertEqual(r["profileId"], p)

    def test_invalid_profile(self):
        with self.assertRaises(ValueError):
            legacy_validate_manifest(_manifest(profile="Unknown_Game"))

    def test_missing_field(self):
        m = _manifest()
        del m["levelPackSha256"]
        with self.assertRaises((ValueError, KeyError)):
            legacy_validate_manifest(m)

    def test_version_zero_rejected(self):
        with self.assertRaises(ValueError):
            legacy_validate_manifest(_manifest(version=0))

    def test_bad_sha_rejected(self):
        with self.assertRaises(ValueError):
            legacy_validate_manifest(_manifest(sha="tooshort"))

    def test_schema_version_out_of_range(self):
        with self.assertRaises(ValueError):
            legacy_validate_manifest(_manifest(schema=99))

    def test_engine_min_zero_rejected(self):
        with self.assertRaises(ValueError):
            legacy_validate_manifest(_manifest(engine_min=0))

    def test_non_dict_rejected(self):
        with self.assertRaises(ValueError):
            legacy_validate_manifest([])

    def test_bad_claim_type_rejected(self):
        m = _manifest()
        m["claimIds"] = [123]  # int instead of str
        with self.assertRaises(ValueError):
            legacy_validate_manifest(m)

    def test_empty_claim_id_rejected(self):
        m = _manifest()
        m["claimIds"] = [""]
        with self.assertRaises(ValueError):
            legacy_validate_manifest(m)


class TestApplyUpdate(unittest.TestCase):
    def test_basic_update(self):
        old = _manifest(version=1, claims=["clm-1"])
        new = _manifest(version=2, claims=["clm-2"])
        r = legacy_apply_update(old, new)
        self.assertEqual(r["status"], "UPDATE_APPLIED")
        self.assertEqual(r["oldVersion"], 1)
        self.assertEqual(r["newVersion"], 2)
        # Both claims merged
        self.assertIn("clm-1", r["claimsPreserved"])
        self.assertIn("clm-2", r["claimsPreserved"])
        self.assertFalse(r["productionAuthorized"])

    def test_rollback_sha_recorded(self):
        old = _manifest(version=1)
        new = _manifest(version=2)
        r = legacy_apply_update(old, new)
        # rollbackManifestSha256 should be non-empty 64-char hex
        self.assertRegex(r["rollbackManifestSha256"], r"[0-9a-f]{64}")

    def test_same_version_rejected(self):
        m = _manifest(version=1)
        with self.assertRaises(ValueError):
            legacy_apply_update(m, _manifest(version=1))

    def test_downgrade_rejected(self):
        with self.assertRaises(ValueError):
            legacy_apply_update(_manifest(version=3), _manifest(version=2))

    def test_profile_mismatch_rejected(self):
        with self.assertRaises(ValueError):
            legacy_apply_update(_manifest(profile="Coral_Rescue"),
                         _manifest(profile="Dino_Islands"))

    def test_corrupted_old_rejected(self):
        old = _manifest()
        old["integrityDigest"] = "c" * 64  # corrupt
        with self.assertRaises(ValueError):
            legacy_apply_update(old, _manifest(version=2))

    def test_corrupted_new_rejected(self):
        new = _manifest(version=2)
        new["integrityDigest"] = "c" * 64  # corrupt
        with self.assertRaises(ValueError):
            legacy_apply_update(_manifest(version=1), new)


class TestCheckRollback(unittest.TestCase):
    def test_valid_rollback(self):
        cur = _manifest(version=3, claims=["clm-3"])
        prev = _manifest(version=1, claims=["clm-1"])
        r = legacy_check_rollback(cur, prev)
        self.assertEqual(r["status"], "ROLLBACK_ELIGIBLE")
        self.assertEqual(r["currentVersion"], 3)
        self.assertEqual(r["rollbackVersion"], 1)
        self.assertIn("clm-1", r["claimsPreserved"])
        self.assertIn("clm-3", r["claimsPreserved"])

    def test_rollback_to_higher_version_rejected(self):
        with self.assertRaises(ValueError):
            legacy_check_rollback(_manifest(version=1), _manifest(version=2))

    def test_rollback_to_same_version_rejected(self):
        with self.assertRaises(ValueError):
            legacy_check_rollback(_manifest(version=2), _manifest(version=2))

    def test_corrupted_target_rejected(self):
        prev = _manifest(version=1)
        prev["integrityDigest"] = "d" * 64  # corrupt
        with self.assertRaises(ValueError):
            legacy_check_rollback(_manifest(version=2), prev)

    def test_profile_mismatch_rejected(self):
        with self.assertRaises(ValueError):
            legacy_check_rollback(_manifest(profile="Coral_Rescue", version=2),
                           _manifest(profile="Garage_Legends", version=1))


class TestCheckEngineCompatibility(unittest.TestCase):
    def test_compatible(self):
        m = _manifest(engine_min=1)
        r = legacy_check_engine_schema_min(m, installed_version=1)
        self.assertEqual(r["compatibilityStatus"], "COMPATIBLE")

    def test_compatible_higher_installed(self):
        m = _manifest(engine_min=1)
        r = legacy_check_engine_schema_min(m, installed_version=5)
        self.assertEqual(r["compatibilityStatus"], "COMPATIBLE")

    def test_incompatible(self):
        m = _manifest(engine_min=5)
        r = legacy_check_engine_schema_min(m, installed_version=1)
        self.assertEqual(r["compatibilityStatus"], "INCOMPATIBLE")

    def test_zero_installed_rejected(self):
        with self.assertRaises(ValueError):
            legacy_check_engine_schema_min(_manifest(), installed_version=0)

    def test_negative_installed_rejected(self):
        with self.assertRaises(ValueError):
            legacy_check_engine_schema_min(_manifest(), installed_version=-1)

    def test_engine_status_always_blocked(self):
        r = legacy_check_engine_schema_min(_manifest(), installed_version=1)
        self.assertEqual(r["engineStatus"], "BLOCKED_ENG_M24")


class TestReplayStagingSequence(unittest.TestCase):
    def test_two_step_sequence(self):
        seq = [_manifest(version=1, claims=["clm-1"]),
               _manifest(version=2, claims=["clm-2"])]
        r = legacy_replay_staging_sequence(seq)
        self.assertEqual(r["status"], "SEQUENCE_REPLAYED")
        self.assertEqual(r["steps"], 2)
        self.assertEqual(r["finalVersion"], 2)
        self.assertIn("clm-1", r["claimsPreserved"])
        self.assertIn("clm-2", r["claimsPreserved"])
        self.assertFalse(r["productionAuthorized"])
        self.assertFalse(r["officialMilestonePass"])

    def test_three_step_sequence(self):
        seq = [_manifest(version=1),
               _manifest(version=2),
               _manifest(version=3)]
        r = legacy_replay_staging_sequence(seq)
        self.assertEqual(r["finalVersion"], 3)
        self.assertEqual(r["steps"], 3)

    def test_single_item_rejected(self):
        with self.assertRaises(ValueError):
            legacy_replay_staging_sequence([_manifest(version=1)])

    def test_empty_rejected(self):
        with self.assertRaises(ValueError):
            legacy_replay_staging_sequence([])

    def test_non_monotonic_sequence_rejected(self):
        seq = [_manifest(version=1),
               _manifest(version=3),
               _manifest(version=2)]  # downgrade
        with self.assertRaises(ValueError):
            legacy_replay_staging_sequence(seq)

    def test_prototype_always_true(self):
        seq = [_manifest(version=1), _manifest(version=2)]
        r = legacy_replay_staging_sequence(seq)
        self.assertTrue(r["prototype"])


# ------------------------------------------------------------------------------------------
# Engine-bound staging replay (MATCH3-CONTENT-V1 mirror, Engine 74202f5)
# ------------------------------------------------------------------------------------------
sys.path.insert(0, str(Path(__file__).resolve().parent))

import engine_content_manifest as ecm  # noqa: E402
import m14_ota_replay as ota  # noqa: E402
import rsa_test_keys  # noqa: E402
from test_engine_content_manifest import (  # noqa: E402
    ENGINE, NOW, build, engine_starter, pinned_keys, public_key, runtime_key, sign)


def _signed(game, platform, channel, sequence, body=None, **kw):
    body = body if body is not None else json.dumps({"seq": sequence}).encode()
    _, canonical, files = build(game=game, platform=platform, channel=channel,
                                release=f"{game.lower()}-r{sequence}", sequence=sequence,
                                files={"levels/pack.json": (ecm.KIND_JSON, body)}, **kw)
    return canonical, sign(canonical), files


class TestEngineBoundStagingReplay(unittest.TestCase):
    def setUp(self):
        self.keys = [public_key(runtime_key(), "lfx-test")]

    def scenario(self, game, platform, channel):
        starter = _signed(game, platform, channel, 1)
        r2 = _signed(game, platform, channel, 2)
        stale = _signed(game, platform, channel, 1, b'{"seq":"old"}')
        c3, s3, f3 = _signed(game, platform, channel, 3)
        corrupt = (c3, s3, {"levels/pack.json": b'{"seq":"tampered"}'})
        incompatible = _signed(game, platform, channel, 3, min_v="1.2.0", max_v="1.3.0")
        wrong_title = _signed("Wonder_Pop" if game != "Wonder_Pop" else "Coral_Rescue",
                              platform, channel, 3)
        return starter, [r2, stale, r2, corrupt, incompatible, wrong_title, (c3, s3, f3)]

    def test_five_profiles_two_staging_channels_full_sequence(self):
        for game in ecm.GAME_IDS:
            for channel in ota.FACTORY_STAGING_CHANNELS:
                with self.subTest(game=game, channel=channel):
                    starter, updates = self.scenario(game, ecm.PLATFORM_ANDROID, channel)
                    receipt = ota.replay_engine_staging(
                        game, ecm.PLATFORM_ANDROID, channel, self.keys, ENGINE, NOW, starter,
                        updates, ["claim-daily-1", "claim-star-chest-2"],
                        rollback_release_id=f"{game.lower()}-r3")
                    results = [(s["step"], s["result"], s.get("code")) for s in receipt["steps"]]
                    self.assertEqual(results, [
                        ("offline_starter", "VERIFIED", None),
                        ("update_1", "patch.verified_ready", None),
                        ("update_2", "REJECTED", "DOWNGRADE_OR_SEQUENCE_REUSE_REFUSED"),
                        ("update_3", "patch.no_update", None),
                        ("update_4", "REJECTED", "MISSING_OR_CORRUPTED_STAGED_PAYLOAD"),
                        ("update_5", "REJECTED",
                         "INCOMPATIBLE_GAME_PLATFORM_CHANNEL_VERSION_OR_TIME"),
                        ("update_6", "REJECTED",
                         "INCOMPATIBLE_GAME_PLATFORM_CHANNEL_VERSION_OR_TIME"),
                        ("update_7", "patch.verified_ready", None),
                        ("rollback", "patch.restored_last_known_good", None),
                    ])
                    self.assertEqual(receipt["active"]["releaseId"], f"{game.lower()}-r2")
                    self.assertIsNone(receipt["previousValid"])
                    self.assertEqual(receipt["highestSequence"], 3)
                    self.assertEqual(receipt["offlineSelection"]["releaseId"],
                                     f"{game.lower()}-r2")
                    self.assertEqual(receipt["claimsPreserved"],
                                     ["claim-daily-1", "claim-star-chest-2"])
                    self.assertEqual(receipt["engineContractSha"],
                                     ecm.ENGINE_CONTENT_CONTRACT_SHA)
                    self.assertEqual(receipt["engineCertification"], "BLOCKED_ENG_M24")
                    self.assertFalse(receipt["productionAuthorized"])
                    self.assertFalse(receipt["officialMilestonePass"])
                    self.assertIn("independent QA", receipt["notVerified"])

    def test_ios_and_windows_partitions(self):
        for platform in (ecm.PLATFORM_IOS, ecm.PLATFORM_WINDOWS):
            starter, updates = self.scenario("Garage_Legends", platform, ecm.CHANNEL_FAMILY_TEST)
            receipt = ota.replay_engine_staging("Garage_Legends", platform,
                                                ecm.CHANNEL_FAMILY_TEST, self.keys, ENGINE, NOW,
                                                starter, updates[:1], [])
            self.assertEqual(receipt["active"]["sequence"], 2)
            other = (ecm.PLATFORM_ANDROID if platform != ecm.PLATFORM_ANDROID
                     else ecm.PLATFORM_IOS)
            foreign = _signed("Garage_Legends", other, ecm.CHANNEL_FAMILY_TEST, 5)
            receipt = ota.replay_engine_staging("Garage_Legends", platform,
                                                ecm.CHANNEL_FAMILY_TEST, self.keys, ENGINE, NOW,
                                                starter, [foreign], [])
            self.assertEqual(receipt["steps"][1]["code"],
                             "INCOMPATIBLE_GAME_PLATFORM_CHANNEL_VERSION_OR_TIME")
            self.assertIsNone(receipt["active"])
            self.assertEqual(receipt["offlineSelection"]["sequence"], 1)

    def test_release_channel_is_refused(self):
        starter = _signed("Coral_Rescue", 0, ecm.CHANNEL_RELEASE, 1)
        with self.assertRaises(ecm.ContentManifestError) as ctx:
            ota.replay_engine_staging("Coral_Rescue", 0, ecm.CHANNEL_RELEASE, self.keys, ENGINE,
                                      NOW, starter, [], [])
        self.assertEqual(ctx.exception.code, "RELEASE_CHANNEL_REFUSED")
        c, s, f = starter
        with self.assertRaises(ecm.ContentManifestError) as ctx:
            ota.stage_release(c, s, f, self.keys, "Coral_Rescue", 0, ecm.CHANNEL_RELEASE, ENGINE,
                              NOW)
        self.assertEqual(ctx.exception.code, "RELEASE_CHANNEL_REFUSED")
        for bad in (3, -1, True, "0", None):
            self.assertRaises(ecm.ContentManifestError, ota.require_staging_channel, bad)

    def test_engine_signed_starter_with_factory_updates(self):
        keys = self.keys + [pinned_keys()["m11-mobile-qa"]]
        starter = engine_starter(ecm.PLATFORM_ANDROID)
        update = _signed("Coral_Rescue", ecm.PLATFORM_ANDROID, ecm.CHANNEL_DEVELOPMENT, 2)
        receipt = ota.replay_engine_staging("Coral_Rescue", ecm.PLATFORM_ANDROID,
                                            ecm.CHANNEL_DEVELOPMENT, keys, ENGINE, NOW, starter,
                                            [update], ["claim-a"])
        self.assertEqual(receipt["steps"][0]["releaseId"], "m11-mobile-neutral-v1")
        self.assertEqual(receipt["active"]["releaseId"], "coral_rescue-r2")
        # Without the Factory test key the update is rejected and the Engine starter stays.
        receipt = ota.replay_engine_staging("Coral_Rescue", ecm.PLATFORM_ANDROID,
                                            ecm.CHANNEL_DEVELOPMENT,
                                            [pinned_keys()["m11-mobile-qa"]], ENGINE, NOW,
                                            starter, [update], [])
        self.assertEqual(receipt["steps"][1]["code"], "SIGNING_KEY_MISSING_EXPIRED_OR_REVOKED")
        self.assertEqual(receipt["offlineSelection"]["releaseId"], "m11-mobile-neutral-v1")

    def test_unverifiable_starter_and_bad_inputs_fail_closed(self):
        c, s, f = _signed("Dino_Islands", 0, 0, 1)
        bad_sig = bytearray(s)
        bad_sig[10] ^= 0xFF
        with self.assertRaises(ecm.ContentManifestError):
            ota.replay_engine_staging("Dino_Islands", 0, 0, self.keys, ENGINE, NOW,
                                      (c, bytes(bad_sig), f), [], [])
        for claims in (["dup", "dup"], ["bad claim"], "claim", [""]):
            with self.assertRaises(ValueError):
                ota.replay_engine_staging("Dino_Islands", 0, 0, self.keys, ENGINE, NOW,
                                          (c, s, f), [], claims)
        receipt = ota.replay_engine_staging("Dino_Islands", 0, 0, self.keys, ENGINE, NOW,
                                            (c, s, f), [], [], rollback_release_id="nope")
        self.assertEqual(receipt["steps"][-1]["code"],
                         "ROLLBACK_NEEDS_IDENTIFIED_INVALID_ACTIVE_AND_PRIOR_RELEASE")

    def test_check_engine_bounds(self):
        manifest = ecm.parse_canonical(engine_starter(0)[0])
        for version, expected in (((1, 0, 0), "COMPATIBLE"), ((1, 1, 0), "COMPATIBLE"),
                                  ((1, 1, 1), "INCOMPATIBLE"), ((0, 9, 9), "INCOMPATIBLE"),
                                  ((2, 0, 0), "INCOMPATIBLE")):
            r = ota.check_engine_bounds(manifest, ecm.EngineVersion(*version))
            self.assertEqual(r["compatibilityStatus"], expected, version)
        self.assertEqual(r["engineCertification"], "BLOCKED_ENG_M24")
        with self.assertRaises(ValueError):
            ota.check_engine_bounds({"profileId": "Coral_Rescue"}, ENGINE)


class TestClaimLedgerIsCheckedEveryStep(unittest.TestCase):
    CLAIMS = ["claim-star-chest-2", "claim-daily-1", "claim-album-7"]

    def setUp(self):
        self.keys = [public_key(runtime_key(), "lfx-test")]
        self.starter = _signed("Coral_Rescue", 0, 0, 1)
        self.updates = [_signed("Coral_Rescue", 0, 0, 2), _signed("Coral_Rescue", 0, 0, 3)]

    def run_replay(self, **kw):
        return ota.replay_engine_staging("Coral_Rescue", 0, 0, self.keys, ENGINE, NOW,
                                         self.starter, self.updates, list(self.CLAIMS),
                                         rollback_release_id="coral_rescue-r3", **kw)

    def test_digest_recorded_and_unchanged_on_every_step(self):
        receipt = self.run_replay()
        ledger = ota.claim_ledger(list(self.CLAIMS))
        self.assertEqual(receipt["claimsPreserved"], sorted(self.CLAIMS))
        self.assertEqual(receipt["claimsDigest"], ledger.digest)
        self.assertEqual([s["claimsDigest"] for s in receipt["steps"]], [ledger.digest] * 4)
        self.assertEqual(receipt["steps"][-1]["result"], "patch.restored_last_known_good")

    def test_rollback_that_drops_a_claim_fails_closed(self):
        def lossy_rollback(state, claims, release_id):
            plan = ecm.recover_from_invalid_active(state, release_id)
            return plan, ota.ClaimLedger(claims.claim_ids[:-1], claims.digest)
        with mock.patch.object(ota, "_rollback_step", lossy_rollback):
            with self.assertRaisesRegex(ValueError, "claims changed .* rollback"):
                self.run_replay()

    def test_update_that_rewrites_claims_fails_closed(self):
        # Deterministic, valid forged ledger built from the original claims, so the only thing
        # that can stop the replay is the claim comparison itself (not claim_ledger validation).
        forged = ota.claim_ledger(sorted(self.CLAIMS)[1:] + ["claim-injected"])

        def rewriting_update(state, claims, release):
            return ota.factory_promote(state, release), forged
        with mock.patch.object(ota, "_update_step", rewriting_update):
            with self.assertRaisesRegex(ValueError, "claims changed .* update_1"):
                self.run_replay()

    def test_ledger_with_forged_digest_fails_closed(self):
        def forged_digest(state, claims, release):
            return ota.factory_promote(state, release), ota.ClaimLedger(claims.claim_ids, "0" * 64)
        with mock.patch.object(ota, "_update_step", forged_digest):
            with self.assertRaisesRegex(ValueError, "claims changed .* update_1"):
                self.run_replay()


class TestLegacyPrototypeIsLabelled(unittest.TestCase):
    def test_every_legacy_receipt_names_the_legacy_wire_format(self):
        m1, m2 = _manifest(version=1), _manifest(version=2)
        receipts = [legacy_validate_manifest(m1), legacy_apply_update(m1, m2),
                    legacy_check_rollback(m2, m1), legacy_check_engine_schema_min(m1, 1),
                    legacy_replay_staging_sequence([m1, m2])]
        for r in receipts:
            self.assertEqual(r["wireFormat"], "LEGACY_FACTORY_JSON_NOT_ENGINE")
            self.assertNotIn("engineContractSha", r)

    def test_legacy_docstrings_and_deprecated_aliases(self):
        for name in ("legacy_validate_manifest", "legacy_apply_update", "legacy_check_rollback",
                     "legacy_check_engine_schema_min", "legacy_replay_staging_sequence"):
            self.assertTrue(getattr(ota, name).__doc__.startswith(
                "LEGACY PROTOTYPE, NOT the Engine wire format"), name)
        m1 = _manifest()
        with self.assertWarns(DeprecationWarning) as ctx:
            r = ota.check_engine_compatibility(m1, 1)
        self.assertIn("LEGACY", str(ctx.warning))
        self.assertEqual(r, legacy_check_engine_schema_min(m1, 1))
        with self.assertWarns(DeprecationWarning):
            ota.validate_manifest(m1)
        self.assertIn("ENGINE-BOUND", ota.check_engine_bounds.__doc__)
        self.assertNotIn("wireFormat", ota.check_engine_bounds(
            ecm.parse_canonical(engine_starter(0)[0]), ENGINE))


if __name__ == "__main__":
    unittest.main()
