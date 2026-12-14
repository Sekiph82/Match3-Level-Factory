"""LFX-M09-009: disabled-level content hotfix pack (m09_disable_hotfix_pack.py).

Level bytes are the LFX-M10-009 drill's synthetic level documents (not certified levels).
Keys are generated at test runtime in memory (tests/rsa_test_keys.py); nothing touches disk,
env or network. Wonder_Pop assertions are limited to its source rules at Wonder_Pop 2258c20
(TASKS.md WOP-G08-009: signed disabled_levels/restore, adjacent valid levels, zero fake
win/grant).
"""
from __future__ import annotations

import ast
import dataclasses
import functools
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import engine_content_manifest as ecm  # noqa: E402
import m09_disable_hotfix_pack as hp  # noqa: E402
import m10_emergency_drill as drill  # noqa: E402
import m14_manifest_writer as writer  # noqa: E402
import m14_ota_replay as ota  # noqa: E402
import m14_publish_scan as ps  # noqa: E402
from test_engine_content_manifest import ENGINE, NOW, code_of, public_key  # noqa: E402
from test_m14_manifest_writer import Signer  # noqa: E402

DEV, FAMILY, RELEASE = ecm.CHANNEL_DEVELOPMENT, ecm.CHANNEL_FAMILY_TEST, ecm.CHANNEL_RELEASE
ANDROID = ecm.PLATFORM_ANDROID
KEY_ID = "lfx-m09-hotfix-test"
OWNER_REF = "Owner/LFX-M09-009-hotfix-review-reference"
REQUIRED = (1, 2, 3, 4, 5)
BONUS = 6  # optional level, the playable alternative to level 4
PLAN = hp.progression(REQUIRED, {4: (BONUS,)})


def signer(label="m09-hotfix", key_id=KEY_ID):
    return Signer(key_id, label)


SIGNER = signer()


def trusted(s=SIGNER, **kw):
    kw.setdefault("not_before", NOW - 86400)
    return (public_key(s._key, s.key_id, **kw),)


def certified(game):
    docs = {i: drill.level_document(game, i, 1, 20 + i) for i in (*REQUIRED, BONUS)}
    docs[4] = drill.level_document(game, 4, 2, 24)  # canonical v2 of level 4
    docs[BONUS] = drill.level_document(game, BONUS, 1, 30)
    return docs


def active(game="Coral_Rescue", channel=DEV, bad=(4,), sequence=1, s=SIGNER, meta=()):
    """A staged, promoted active release that serves stale (v1) drafts of the ``bad`` levels."""
    docs = certified(game)
    served = {i: drill.level_document(game, i, 1, 0) if i in bad else docs[i] for i in docs}
    spec = writer.ReleaseSpec(game, ANDROID, channel, f"{game.lower()}-hotfix-base-s{sequence}",
                              sequence, s.key_id, ENGINE, ENGINE, NOW - 4 * 3600, NOW + 86400,
                              {drill.level_path(i): (ecm.KIND_JSON, b) for i, b in served.items()},
                              tuple(meta))
    canonical, signature = writer.sign(spec, s, trusted_keys=trusted(s))
    files = {p: b for p, (_, b) in spec.files.items()}
    scanned = ota.stage_release(canonical, signature, files, list(trusted(s)), game, ANDROID,
                                channel, ENGINE, NOW)
    state = ota.factory_promote(ecm.ReleaseState(game, ANDROID, channel), scanned).result
    return scanned, state, drill.canonical_registry(game, docs), docs


def hotfix(game="Coral_Rescue", base=None, targets=(4,), plan=PLAN, sequence=2, s=SIGNER,
           owner=OWNER_REF, **kw):
    base = base or active(game)
    return hp.build_hotfix_pack(game, base[0], base[2], targets, owner, plan,
                                sequence=sequence, signer=s, trusted_keys=trusted(SIGNER),
                                engine=ENGINE, now=NOW, **kw)


@functools.lru_cache(maxsize=None)
def cached(game, channel):
    base = active(game, channel)
    return base, hotfix(game, base)


class TestHotfixAllProfiles(unittest.TestCase):
    def test_five_profiles_disable_promote_and_reenable(self):
        for game in ecm.GAME_IDS:
            for channel in (DEV, FAMILY):
                with self.subTest(game=game, channel=channel):
                    (scanned, state, registry, docs), pack = cached(game, channel)
                    r = pack.receipt
                    self.assertEqual((r["gameId"], r["channel"], r["sequence"]),
                                     (game, channel, 2))
                    self.assertEqual(r["releaseId"], f"hotfix-{r['hotfixId'][:24]}-s2")
                    self.assertEqual(r["disabledLevels"], [{
                        "levelId": "level.4", "path": "levels/level_0004.json",
                        "rule": "LEVEL_VERSION_BELOW_CANONICAL", "reason": "BAD_HASH"}])
                    self.assertEqual(r["requiredNextLevelGuard"], [{
                        "levelId": 4, "required": True, "nextRequiredLevelId": 5,
                        "playableAlternativeIds": [BONUS],
                        "guard": "PLAYABLE_ALTERNATIVE_PRESENT"}])
                    self.assertEqual(r["presentation"], [{
                        "levelId": 4, "disabled": True, "reasonKey": "level.remote_disabled",
                        "playableNeighborIds": [BONUS], "canGrantReward": False,
                        "canForgeCompletedState": False}])
                    self.assertEqual(set(r["noFakeProgress"].values()) - {False},
                                     {"META_DISABLED_LEVEL_ENABLE_FALSE_ONLY"})
                    self.assertEqual(r["safeFrontier"]["status"], "NOT_VERIFIED")
                    self.assertEqual(r["safeFrontier"]["pendingEngineFix"]["commit"], "dc52677")
                    self.assertIs(r["productionAuthorized"], False)
                    self.assertEqual(r["contentStatus"], "SYNTHETIC_DRILL_LEVELS_NOT_CERTIFIED")
                    manifest = pack.scanned.release.manifest
                    self.assertNotIn("levels/level_0004.json", pack.scanned.files)
                    self.assertTrue(drill.is_level_disabled(manifest, 4))
                    self.assertEqual([(m.kind, m.neutral_id, m.enable)
                                      for m in manifest.meta_commands],
                                     [(ecm.META_DISABLED_LEVEL, "level.4", False)])
                    # Neutral receipt ids: the publish scan refuses Factory task markers.
                    self.assertEqual([m.source_receipt_id for m in manifest.meta_commands],
                                     ["content-hotfix.disable.level.4.s2"])
                    plan = hp.promote_hotfix(state, pack)
                    self.assertEqual((plan.applied, plan.status_key),
                                     (True, "patch.verified_ready"))
                    back = hp.build_reenable_pack(game, pack.scanned, registry, {4: docs[4]},
                                                  sequence=3, signer=SIGNER,
                                                  trusted_keys=trusted(), engine=ENGINE,
                                                  now=NOW)
                    self.assertFalse(drill.is_level_disabled(back.scanned.release.manifest, 4))
                    self.assertEqual(back.scanned.files["levels/level_0004.json"], docs[4])
                    after = hp.promote_hotfix(plan.result, back)
                    self.assertEqual(after.status_key, "patch.verified_ready")
                    # The stale disable cannot be replayed after the re-enable.
                    self.assertEqual(code_of(hp.promote_hotfix, after.result, pack),
                                     "DOWNGRADE_OR_SEQUENCE_REUSE_REFUSED")

    def test_wonder_pop_source_rules_only(self):
        """WOP-G08-009: adjacent valid levels, truthful UI, zero fake win/grant."""
        _, pack = cached("Wonder_Pop", FAMILY)
        view = pack.receipt["presentation"][0]
        self.assertEqual(view["playableNeighborIds"], [BONUS])
        self.assertFalse(view["canGrantReward"] or view["canForgeCompletedState"])
        self.assertEqual(view["reasonKey"], "level.remote_disabled")
        self.assertEqual({m.game_id for m in pack.scanned.release.manifest.meta_commands},
                         {"Wonder_Pop"})

    def test_hotfix_is_deterministic_and_changes_give_a_new_id(self):
        base = active()
        a, b = hotfix(base=base), hotfix(base=base)
        self.assertEqual((a.canonical, a.signature, a.receipt["hotfixId"]),
                         (b.canonical, b.signature, b.receipt["hotfixId"]))
        self.assertEqual(hp.receipt_json(a.receipt), hp.receipt_json(b.receipt))
        both = hotfix(base=active(bad=(BONUS,)), targets=(BONUS,))
        later = hotfix(base=base, sequence=5)
        ids = {a.receipt["hotfixId"], both.receipt["hotfixId"],
               hotfix("Dino_Islands").receipt["hotfixId"]}
        self.assertEqual(len(ids), 3)
        # The hotfix id names the content (files + disable commands), not the sequence; the
        # signed release (release id, sequence, receipt ids) still differs.
        self.assertEqual(later.receipt["hotfixId"], a.receipt["hotfixId"])
        self.assertNotEqual(later.canonical, a.canonical)

    def test_optional_level_may_be_disabled_without_alternative(self):
        base = active(bad=(BONUS,))
        pack = hotfix(base=base, targets=(BONUS,))
        self.assertEqual(pack.receipt["requiredNextLevelGuard"][0]["guard"],
                         "OPTIONAL_LEVEL_DISABLE_ALLOWED")
        self.assertEqual(pack.receipt["presentation"][0]["playableNeighborIds"], [])

    def test_operator_reason_codes(self):
        pack = hotfix(reasons={4: "PLAYER_PROGRESS_RISK"})
        self.assertEqual(pack.receipt["disabledLevels"][0]["reason"], "PLAYER_PROGRESS_RISK")


class TestNegatives(unittest.TestCase):
    def assertRefusedBeforeSigning(self, code, **kw):
        s = signer()
        s._key = SIGNER._key
        self.assertEqual(code_of(hotfix, s=s, **kw), code)
        self.assertEqual(s.calls, 0)

    def test_required_next_level_guard(self):
        base = active()
        # No alternative declared for the required level 4.
        self.assertRefusedBeforeSigning("DISABLE_MAKES_REQUIRED_NEXT_LEVEL_UNAVAILABLE",
                                        base=base, plan=hp.progression(REQUIRED, {}))
        # The only alternative is disabled by the same hotfix.
        both = active(bad=(4, BONUS))
        self.assertRefusedBeforeSigning("DISABLE_MAKES_REQUIRED_NEXT_LEVEL_UNAVAILABLE",
                                        base=both, targets=(4, BONUS))
        # The alternative is served but already disabled by the active release.
        pre = active(meta=(ecm.MetaCommand("Coral_Rescue", "content-hotfix.disable.level.6.s0",
                                           ecm.META_DISABLED_LEVEL, "level.6", False),))
        self.assertRefusedBeforeSigning("DISABLE_MAKES_REQUIRED_NEXT_LEVEL_UNAVAILABLE",
                                        base=pre)
        # The alternative is not served by the release.
        self.assertRefusedBeforeSigning("DISABLE_MAKES_REQUIRED_NEXT_LEVEL_UNAVAILABLE",
                                        base=base, plan=hp.progression(REQUIRED, {4: (99,)}))
        # Required level 5 disabled with no alternative (also the last required level).
        five = active(bad=(5,))
        self.assertRefusedBeforeSigning("DISABLE_MAKES_REQUIRED_NEXT_LEVEL_UNAVAILABLE",
                                        base=five, targets=(5,))
        for bad_plan in (((1, 1), {}), ((1, 2), {7: (1,)}), ((1, 2), {2: (2,)}),
                         ((), {}), ((0,), {})):
            with self.subTest(plan=bad_plan):
                self.assertEqual(code_of(hp.progression, *bad_plan), "PROGRESSION_INVALID")

    def test_reason_codes_owner_reference_and_targets(self):
        for reason in ("", "WIN_GRANTED", None):
            with self.subTest(reason=reason):
                self.assertRefusedBeforeSigning("HOTFIX_REASON_CODE_REQUIRED",
                                                reasons={4: reason})
        self.assertRefusedBeforeSigning("HOTFIX_REASON_CODE_REQUIRED", reasons={5: "BAD_HASH"})
        self.assertRefusedBeforeSigning("HOTFIX_PROPOSAL_REFUSED", owner="")
        self.assertRefusedBeforeSigning("DISABLE_TARGET_NOT_DETECTED", targets=(3,))
        self.assertRefusedBeforeSigning("DISABLE_INCOMPLETE", base=active(bad=(4, BONUS)),
                                        targets=(4,))

    def test_wrong_game_unscanned_active_nothing_detected(self):
        base = active()
        self.assertEqual(code_of(hp.build_hotfix_pack, "Garage_Legends", base[0], base[2], (4,),
                                 OWNER_REF, PLAN, sequence=2, signer=SIGNER,
                                 trusted_keys=trusted(), engine=ENGINE, now=NOW),
                         "HOTFIX_WRONG_GAME")
        self.assertEqual(code_of(hp.build_hotfix_pack, "Coral_Rescue", base[0].release, base[2],
                                 (4,), OWNER_REF, PLAN, sequence=2, signer=SIGNER,
                                 trusted_keys=trusted(), engine=ENGINE, now=NOW),
                         "HOTFIX_ACTIVE_NOT_SCANNED")
        clean = active(bad=())
        self.assertRefusedBeforeSigning("HOTFIX_NOTHING_DETECTED", base=clean)
        _, pack = cached("Coral_Rescue", DEV)
        # A second disable on the disabled release: nothing left to detect.
        self.assertEqual(code_of(hp.build_hotfix_pack, "Coral_Rescue", pack.scanned, base[2],
                                 (4,), OWNER_REF, PLAN, sequence=3, signer=SIGNER,
                                 trusted_keys=trusted(), engine=ENGINE, now=NOW),
                         "HOTFIX_NOTHING_DETECTED")

    def test_no_fake_progress_is_refused(self):
        base_t = active()
        scanned, _, _, docs = base_t
        base, files = scanned.release.manifest, dict(scanned.files)
        good = hotfix(base=base_t).spec
        hp.check_no_fake_progress(base, files, good)
        extra = dict(good.files, **{"levels/level_0099.json": (ecm.KIND_JSON, docs[1])})
        self.assertEqual(code_of(hp.check_no_fake_progress, base, files,
                                 dataclasses.replace(good, files=extra)),
                         "HOTFIX_ADDS_CONTENT_REFUSED")
        swapped = dict(good.files, **{"levels/level_0001.json": (ecm.KIND_JSON, docs[2])})
        self.assertEqual(code_of(hp.check_no_fake_progress, base, files,
                                 dataclasses.replace(good, files=swapped)),
                         "HOTFIX_ADDS_CONTENT_REFUSED")
        for kind, enable in ((ecm.META_EVENT, True), (ecm.META_OFFER, True),
                             (ecm.META_ALBUM, True), (ecm.META_DISABLED_LEVEL, True)):
            with self.subTest(kind=kind, enable=enable):
                extra_meta = good.meta_commands + (ecm.MetaCommand(
                    "Coral_Rescue", "fake.grant.receipt", kind, "level.5", enable),)
                self.assertEqual(code_of(hp.check_no_fake_progress, base, files,
                                         dataclasses.replace(good, meta_commands=extra_meta)),
                                 "HOTFIX_META_NOT_DISABLE_ONLY")
        self.assertEqual(code_of(hp.check_no_fake_progress, base, files,
                                 dataclasses.replace(good, meta_commands=())),
                         "HOTFIX_META_NOT_DISABLE_ONLY")

    def test_release_channel_tamper_sequence_and_attestation(self):
        _, pack = cached("Coral_Rescue", DEV)
        s = signer()
        s._key = SIGNER._key
        self.assertEqual(code_of(writer.sign, dataclasses.replace(pack.spec, channel=RELEASE), s,
                                 trusted_keys=trusted()), "RELEASE_CHANNEL_REFUSED")
        self.assertEqual(s.calls, 0)
        files = dict(pack.scanned.files)
        files["levels/level_0001.json"] = files["levels/level_0001.json"].replace(b"21", b"99")
        self.assertEqual(code_of(ota.stage_release, pack.canonical, pack.signature, files,
                                 list(trusted()), "Coral_Rescue", ANDROID, DEV, ENGINE, NOW),
                         "MISSING_OR_CORRUPTED_STAGED_PAYLOAD")
        forged = pack.canonical.replace(b"level.4", b"level.5")
        self.assertEqual(code_of(ota.stage_release, forged, pack.signature,
                                 dict(pack.scanned.files), list(trusted()), "Coral_Rescue",
                                 ANDROID, DEV, ENGINE, NOW), "SIGNATURE_VERIFICATION_FAILED")
        self.assertEqual(code_of(hotfix, sequence=1), "DRILL_SEQUENCE_NOT_MONOTONIC")
        base = active()
        promoted = hp.promote_hotfix(base[1], hotfix(base=base, sequence=3)).result
        self.assertEqual(code_of(hp.promote_hotfix, promoted, hotfix(base=base, sequence=2)),
                         "DOWNGRADE_OR_SEQUENCE_REUSE_REFUSED")
        copied = dataclasses.replace(pack, scanned=dataclasses.replace(pack.scanned))
        self.assertEqual(code_of(hp.promote_hotfix, active()[1], copied),
                         "SCAN_ATTESTATION_REFUSED")
        self.assertEqual(code_of(hp.build_reenable_pack, "Coral_Rescue", pack.scanned,
                                 base[2], {4: drill.level_document("Coral_Rescue", 4, 1, 0)},
                                 sequence=3, signer=SIGNER, trusted_keys=trusted(),
                                 engine=ENGINE, now=NOW), "LEVEL_VERSION_BELOW_CANONICAL")


class TestKeyPolicy(unittest.TestCase):
    def test_no_file_env_network_key_or_promote_shortcut(self):
        source = Path(hp.__file__).read_text(encoding="ascii")
        tree = ast.parse(source)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                imported.add((node.module or "").split(".")[0])
                for alias in node.names:
                    self.assertNotIn(alias.name, ("promote", "*"))
                    self.assertFalse(alias.asname and "promote" in alias.asname)
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
                    self.assertNotIn("promote", alias.name.split("."))
        self.assertEqual(imported - {"__future__", "dataclasses", "hashlib", "json", "types",
                                     "typing", "disabled_levels", "engine_content_manifest",
                                     "m10_emergency_drill", "m14_manifest_writer",
                                     "m14_ota_replay", "m14_publish_scan"}, set())
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | \
            {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        for banned in ("open", "environ", "getenv", "Path", "read_bytes", "read_text",
                       "write_bytes", "write_text", "urlopen", "socket", "subprocess", "print",
                       "__import__", "eval", "exec", "compile", "importlib", "builtins",
                       "globals", "vars", "locals", "_ATTESTATION_SEAL", "_register",
                       "_REGISTRY", "_SEAL", "promote", "getattr", "setattr", "delattr",
                       "hasattr", "__getattr__", "__getattribute__", "__setattr__", "__dict__",
                       "attrgetter", "methodcaller", "operator", "_payload"):
            self.assertNotIn(banned, names)
        self.assertNotIn(b"-" * 5 + b"BEGIN", Path(hp.__file__).read_bytes())


if __name__ == "__main__":
    unittest.main()
