"""LFX-M09-001 + LFX-M09-002: immutable signed level pack (m09_signed_level_pack.py).

Input content: the committed LevelDraft test fixture
Assets/Match3Factory/Tests/Fixtures/leveldraft_v1_unicode.json (PROTOTYPE_ONLY, neutral
cross-language fixture), re-targeted per profile, channel and level id. It is preview/test
content, not a certified level. The other committed LevelDraft fixture
(ultragem_seed_712_draft.json) is donor-derived and is used only to show that the publish scan
refuses it. Keys are generated at test runtime in memory (tests/rsa_test_keys.py).
"""
from __future__ import annotations

import ast
import copy
import dataclasses
import functools
import hashlib
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import engine_content_manifest as ecm  # noqa: E402
import leveldraft  # noqa: E402
import m09_signed_level_pack as lp  # noqa: E402
import m14_manifest_writer as writer  # noqa: E402
import m14_ota_replay as ota  # noqa: E402
import m14_publish_scan as ps  # noqa: E402
from test_engine_content_manifest import ENGINE, NOW, code_of, public_key  # noqa: E402
from test_m14_manifest_writer import Signer  # noqa: E402

FIXTURES = ROOT.parents[1] / "Assets" / "Match3Factory" / "Tests" / "Fixtures"
DEV, FAMILY, RELEASE = ecm.CHANNEL_DEVELOPMENT, ecm.CHANNEL_FAMILY_TEST, ecm.CHANNEL_RELEASE
ANDROID = ecm.PLATFORM_ANDROID
KEY_ID = "lfx-m09-pack-test"
MAX_ENGINE = ecm.EngineVersion(1, 1, 0)


def fixture(name="leveldraft_v1_unicode.json"):
    return leveldraft.loads_strict((FIXTURES / name).read_text(encoding="utf-8"))


def drafts(game="Coral_Rescue", channel="development", count=3, platform="android"):
    base = fixture()
    out = []
    for i in range(count):
        item = copy.deepcopy(base)
        item.update(gameProfileId=game, releaseChannel=channel, levelId=f"level.pack-{i + 1}",
                    platform=platform,
                    chapterId="chapter.a" if i < 2 else "chapter.b", moveBudget=15 + i)
        out.append(item)
    return out


def signer(label="m09-pack", key_id=KEY_ID):
    return Signer(key_id, label)


def trusted(s, **kw):
    kw.setdefault("not_before", NOW - 86400)
    return (public_key(s._key, s.key_id, **kw),)


def build(game="Coral_Rescue", channel="development", items=None, sequence=1, s=None,
          platform=ANDROID, max_engine=MAX_ENGINE):
    s = s or signer()
    return lp.build_signed_pack(game, items if items is not None else drafts(game, channel),
                                preview_channel=channel, platform=platform, sequence=sequence,
                                signer=s, trusted_keys=trusted(s), min_engine=ENGINE,
                                max_engine=max_engine, now=NOW)


@functools.lru_cache(maxsize=None)
def cached(game, channel):
    return build(game, channel)


class TestSignedPackAllProfiles(unittest.TestCase):
    def test_five_profiles_development_and_staging(self):
        self.assertEqual(len(ecm.GAME_IDS), 5)
        for game in ecm.GAME_IDS:
            for preview, channel in (("development", DEV), ("staging", FAMILY)):
                with self.subTest(game=game, channel=preview):
                    pack = cached(game, preview)
                    r = pack.receipt
                    self.assertEqual((r["gameId"], r["channel"], r["previewChannel"]),
                                     (game, channel, preview))
                    self.assertEqual(r["contentStatus"], "PROTOTYPE_ONLY_NOT_CERTIFIED")
                    self.assertEqual(r["channelMapping"]["status"], "FACTORY_ASSUMPTION")
                    self.assertEqual(r["levelCount"], 3)
                    self.assertEqual(r["engineBounds"], {"min": "1.0.0", "max": "1.1.0",
                                                         "runtimeCheck": "COMPATIBLE"})
                    self.assertEqual(r["scan"]["attested"], True)
                    self.assertEqual(r["releaseId"], f"lp-{r['versionId'][:32]}-s1")
                    paths = [f["path"] for f in r["files"]]
                    self.assertEqual(sorted(paths), sorted([
                        "levels/pack.json",
                        "levels/world.prototype/chapter.a/level.pack-1.json",
                        "levels/world.prototype/chapter.a/level.pack-2.json",
                        "levels/world.prototype/chapter.b/level.pack-3.json"]))
                    # Per-file hashes match the canonical LevelDraft bytes and the index.
                    index = json.loads(pack.content.files["levels/pack.json"])
                    self.assertEqual(index["contentStatus"], "PROTOTYPE_ONLY_NOT_CERTIFIED")
                    self.assertEqual(index["versionId"], r["versionId"])
                    for f in r["files"]:
                        self.assertEqual(f["sha256"], hashlib.sha256(
                            pack.content.files[f["path"]]).hexdigest())
                    for level in index["levels"]:
                        self.assertEqual(level["draftSha256"], hashlib.sha256(
                            pack.content.files[level["path"]]).hexdigest())
                    # Promotion goes through factory_promote (registered scan attestation).
                    state = ecm.ReleaseState(game, ANDROID, channel)
                    plan = lp.promote_pack(state, pack)
                    self.assertEqual((plan.applied, plan.status_key),
                                     (True, "patch.verified_ready"))
                    self.assertIs(r["productionAuthorized"], False)
                    for item in ("ENG_M24_CERTIFICATION", "LFX_M14_CERTIFIED_LEVELS",
                                 "R2_CDN_PUBLISH", "INDEPENDENT_QA"):
                        self.assertIn(item, r["notVerified"])

    def test_wonder_pop_source_rules_only(self):
        """Wonder_Pop 2258c20 TASKS: per-game content channel without cross-game contamination
        (WOP-G00-004); test fixtures never in player builds (release hygiene): the pack is
        single-title and labelled prototype/test content for Development/FamilyTest only."""
        pack = cached("Wonder_Pop", "staging")
        self.assertEqual(pack.scanned.release.manifest.game_id, "Wonder_Pop")
        self.assertEqual({json.loads(b)["gameProfileId"] for p, b in pack.content.files.items()
                          if p != "levels/pack.json"}, {"Wonder_Pop"})
        self.assertEqual(pack.receipt["contentStatus"], "PROTOTYPE_ONLY_NOT_CERTIFIED")
        mixed = drafts("Wonder_Pop", "staging") + drafts("Coral_Rescue", "staging")[:1]
        mixed[-1]["levelId"] = "level.other"
        self.assertEqual(code_of(build, "Wonder_Pop", "staging", mixed), "PACK_WRONG_GAME")


class TestImmutableVersionId(unittest.TestCase):
    def test_identical_input_gives_identical_pack(self):
        s = signer()
        a = build(s=s)
        b = build(items=list(reversed(drafts())), s=s)  # order of drafts does not matter
        self.assertEqual(a.content.version_id, b.content.version_id)
        self.assertEqual((a.canonical, a.signature), (b.canonical, b.signature))
        self.assertEqual(a.receipt["bundleSha256"], b.receipt["bundleSha256"])
        self.assertEqual(lp.receipt_json(a.receipt), lp.receipt_json(b.receipt))
        # Only the sequence-bearing release id changes with the sequence.
        c = build(s=s, sequence=2)
        self.assertEqual(c.content.version_id, a.content.version_id)
        self.assertNotEqual(c.receipt["releaseId"], a.receipt["releaseId"])

    def test_version_id_covers_pack_version_and_index(self):
        pack = build()
        with mock.patch.object(lp, "PACK_VERSION", "lfx.m09_001.signed_level_pack.v2"):
            bumped = build()
        self.assertNotEqual(bumped.content.version_id, pack.content.version_id)
        self.assertEqual(json.loads(bumped.content.files["levels/pack.json"])["packVersion"],
                         "lfx.m09_001.signed_level_pack.v2")
        # The identity is recomputable from the shipped bytes: index minus its own versionId.
        files = pack.content.files
        index = json.loads(files["levels/pack.json"])
        version_id = index.pop("versionId")
        identity = {
            "packKind": "LFX_M09_LEVEL_PACK", "packVersion": lp.PACK_VERSION,
            "gameProfileId": "Coral_Rescue", "channel": DEV, "platform": ANDROID,
            "minEngine": "1.0.0", "maxEngine": "1.1.0",
            "files": sorted((p, hashlib.sha256(b).hexdigest()) for p, b in files.items()
                            if p != "levels/pack.json"),
            "indexWithoutVersionIdSha256": hashlib.sha256(json.dumps(
                index, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()}
        self.assertEqual(version_id, hashlib.sha256(json.dumps(
            identity, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest())
        self.assertEqual(version_id, pack.content.version_id)

    def test_any_change_gives_a_new_version_id(self):
        base = build().content.version_id
        variants = {}
        items = drafts()
        items[0]["moveBudget"] += 1
        variants["moveBudget"] = build(items=items)
        items = drafts()
        items[1]["cells"][0]["contentId"] = "gem.blue"
        variants["cell"] = build(items=items)
        items = drafts()
        items[2]["levelId"] = "level.pack-9"
        variants["levelId"] = build(items=items)
        variants["channel"] = build(channel="staging")
        variants["platform"] = build(platform=ecm.PLATFORM_IOS, items=drafts(platform="ios"))
        variants["bounds"] = build(max_engine=ecm.EngineVersion(1, 2, 0))
        variants["fewer"] = build(items=drafts()[:2])
        ids = {name: pack.content.version_id for name, pack in variants.items()}
        for name, version_id in ids.items():
            with self.subTest(change=name):
                self.assertNotEqual(version_id, base)
        self.assertEqual(len(set(ids.values())), len(ids))


class TestNegatives(unittest.TestCase):
    def test_release_and_local_channels_are_refused_before_signing(self):
        s = signer()
        for channel in ("production", "release", "local", None, 2):
            with self.subTest(channel=channel):
                self.assertEqual(code_of(build, "Coral_Rescue", channel, drafts(), s=s),
                                 "RELEASE_CHANNEL_REFUSED")
        self.assertEqual(s.calls, 0)
        content = lp.pack_content("Coral_Rescue", drafts(), preview_channel="development",
                                  platform=ANDROID, min_engine=ENGINE, max_engine=MAX_ENGINE)
        spec = dataclasses.replace(lp.release_spec(
            content, platform=ANDROID, sequence=1, key_id=KEY_ID, min_engine=ENGINE,
            max_engine=MAX_ENGINE, issued_at=NOW - 3600, expires_at=NOW + 86400),
            channel=RELEASE)
        self.assertEqual(code_of(writer.sign, spec, s), "RELEASE_CHANNEL_REFUSED")
        self.assertEqual(s.calls, 0)

    def test_mixed_channels_duplicates_and_wrong_game(self):
        s = signer()
        items = drafts()
        items[1]["releaseChannel"] = "staging"
        self.assertEqual(code_of(build, items=items, s=s), "PACK_PREVIEW_REFUSED")
        items = drafts()
        items[1]["levelId"] = items[0]["levelId"]  # same world/chapter/level identity
        self.assertEqual(code_of(build, items=items, s=s), "PACK_PREVIEW_REFUSED")
        items = drafts()
        items[2]["levelId"] = items[0]["levelId"]  # same level id in another chapter
        self.assertEqual(code_of(build, items=items, s=s), "PACK_DUPLICATE_LEVEL_ID")
        self.assertEqual(code_of(build, "Garage_Legends", "development", drafts(), s=s),
                         "PACK_WRONG_GAME")
        self.assertEqual(code_of(build, "Unknown_Game", "development", drafts(), s=s),
                         "PACK_GAME_UNKNOWN")
        items = drafts()
        items[0]["validationStatus"] = "CERTIFIED"  # never presented as certified
        self.assertEqual(code_of(build, items=items, s=s), "PACK_PREVIEW_REFUSED")
        items = drafts()
        items[0]["minEngineVersion"] = "1.0.0"
        self.assertEqual(code_of(build, items=items, s=s), "PACK_PREVIEW_REFUSED")
        self.assertEqual(code_of(build, items=[], s=s), "PACK_PREVIEW_REFUSED")
        self.assertEqual(s.calls, 0)

    def test_draft_platform_must_match_the_pack_platform(self):
        s = signer()
        for name in ("ios", "windows", "windows-editor", "webgl"):
            with self.subTest(draft_platform=name):
                self.assertEqual(code_of(build, items=drafts(platform=name), s=s),
                                 "PACK_PLATFORM_MISMATCH")
        mixed = drafts()
        mixed[2]["platform"] = "ios"
        self.assertEqual(code_of(build, items=mixed, s=s), "PACK_PLATFORM_MISMATCH")
        self.assertEqual(s.calls, 0)
        for name, platform in (("ios", ecm.PLATFORM_IOS), ("windows", ecm.PLATFORM_WINDOWS)):
            pack = build(items=drafts(platform=name), platform=platform)
            self.assertEqual(pack.scanned.release.manifest.platform, platform)

    def test_promote_pack_refuses_a_copied_attestation(self):
        pack = build()
        state = ecm.ReleaseState("Coral_Rescue", ANDROID, DEV)
        copied = dataclasses.replace(pack, scanned=dataclasses.replace(pack.scanned))
        with self.assertRaises(ps.ScanAttestationRefused):
            lp.promote_pack(state, copied)
        self.assertEqual(code_of(lp.promote_pack, state, copied), "SCAN_ATTESTATION_REFUSED")
        self.assertTrue(lp.promote_pack(state, pack).applied)

    def test_tampered_bytes_are_refused(self):
        pack = cached("Coral_Rescue", "development")
        keys = list(trusted(signer()))
        files = dict(pack.content.files)
        path = "levels/world.prototype/chapter.a/level.pack-1.json"
        tampered = dict(files, **{path: files[path].replace(b'"moveBudget":15',
                                                            b'"moveBudget":99')})
        self.assertNotEqual(tampered[path], files[path])
        self.assertEqual(code_of(ota.stage_release, pack.canonical, pack.signature, tampered,
                                 keys, "Coral_Rescue", ANDROID, DEV, ENGINE, NOW),
                         "MISSING_OR_CORRUPTED_STAGED_PAYLOAD")
        index = dict(files, **{"levels/pack.json": files["levels/pack.json"].replace(
            b"PROTOTYPE_ONLY_NOT_CERTIFIED", b"CERTIFIED_LEVELS_NOT_PROTOTYP")})
        self.assertEqual(code_of(ota.stage_release, pack.canonical, pack.signature, index,
                                 keys, "Coral_Rescue", ANDROID, DEV, ENGINE, NOW),
                         "MISSING_OR_CORRUPTED_STAGED_PAYLOAD")
        release_id = pack.receipt["releaseId"].encode("ascii")
        flipped = b"lp-" + (b"0" if release_id[3:4] != b"0" else b"1") + release_id[4:]
        forged = pack.canonical.replace(release_id, flipped)
        self.assertNotEqual(forged, pack.canonical)
        self.assertEqual(code_of(ota.stage_release, forged, pack.signature, files, keys,
                                 "Coral_Rescue", ANDROID, DEV, ENGINE, NOW),
                         "SIGNATURE_VERIFICATION_FAILED")
        rogue = signer(label="m09-rogue")
        self.assertEqual(code_of(
            lp.build_signed_pack, "Coral_Rescue", drafts(), preview_channel="development",
            platform=ANDROID, sequence=1, signer=rogue, trusted_keys=trusted(signer()),
            min_engine=ENGINE, max_engine=MAX_ENGINE, now=NOW), "WRITER_SIGNER_NOT_PINNED")
        self.assertEqual(rogue.calls, 0)

    def test_sequence_reuse_is_refused_by_factory_promote(self):
        s = signer()
        first = build(s=s, sequence=1)
        state = lp.promote_pack(ecm.ReleaseState("Coral_Rescue", ANDROID, DEV), first).result
        replay = lp.promote_pack(state, first)
        self.assertEqual((replay.applied, replay.status_key), (False, "patch.no_update"))
        items = drafts()
        items[0]["moveBudget"] = 40
        changed = build(items=items, s=s, sequence=1)
        self.assertEqual(code_of(lp.promote_pack, state, changed),
                         "DOWNGRADE_OR_SEQUENCE_REUSE_REFUSED")
        second = build(items=items, s=s, sequence=2)
        state = lp.promote_pack(state, second).result
        self.assertEqual(code_of(lp.promote_pack, state, first),
                         "DOWNGRADE_OR_SEQUENCE_REUSE_REFUSED")
        # A copy of a genuine attestation is not promotable (no ecm.promote shortcut).
        third = build(items=drafts()[:1], s=s, sequence=3)
        with self.assertRaises(ps.ScanAttestationRefused):
            ota.factory_promote(state, dataclasses.replace(third.scanned))

    def test_donor_derived_draft_is_refused_by_the_publish_scan(self):
        donor = fixture("ultragem_seed_712_draft.json")
        donor["releaseChannel"] = "development"
        donor["platform"] = "android"
        with self.assertRaises(ps.PublishScanRefused) as ctx:
            build(items=[donor])
        self.assertEqual(ctx.exception.record["reason"], "LEAK_DETECTED")
        self.assertEqual(ctx.exception.record["findingCounts"], {"FACTORY_CODE_MARKER": 1})


class TestKeyPolicy(unittest.TestCase):
    def test_no_file_env_network_key_or_promote_shortcut(self):
        source = Path(lp.__file__).read_text(encoding="ascii")
        tree = ast.parse(source)
        imported = {alias.name.split(".")[0] for node in ast.walk(tree)
                    if isinstance(node, (ast.Import, ast.ImportFrom))
                    for alias in (node.names if isinstance(node, ast.Import)
                                  else [ast.alias(node.module or "")])}
        self.assertEqual(imported - {"__future__", "hashlib", "json", "dataclasses", "types",
                                     "typing", "engine_content_manifest", "leveldraft",
                                     "m14_manifest_writer", "m14_ota_replay",
                                     "m14_publish_scan", "preview_pack"}, set())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:  # no `from x import promote [as y]`, no star import
                    self.assertNotIn(alias.name, ("promote", "*"))
                    self.assertFalse(alias.asname and "promote" in alias.asname)
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn("promote", alias.name.split("."))
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | \
            {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        for banned in ("open", "environ", "getenv", "Path", "read_bytes", "read_text",
                       "write_bytes", "write_text", "urlopen", "socket", "subprocess", "print",
                       "__import__", "eval", "exec", "compile", "importlib", "builtins",
                       "globals", "vars", "locals", "_ATTESTATION_SEAL", "_register",
                       "_REGISTRY", "_SEAL", "promote", "getattr", "setattr", "delattr",
                       "hasattr", "__getattr__", "__getattribute__", "__setattr__", "__dict__",
                       "attrgetter", "methodcaller", "operator"):
            self.assertNotIn(banned, names)
        self.assertNotIn(b"-" * 5 + b"BEGIN", Path(lp.__file__).read_bytes())


if __name__ == "__main__":
    unittest.main()
