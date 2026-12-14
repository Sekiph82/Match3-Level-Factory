"""LFX-M09-001 + LFX-M09-002: immutable signed level pack (offline source step).

Turns validated LevelDraft documents, grouped by ``preview_pack.build_preview_pack``, into ONE
MATCH3-CONTENT-V1 release per game (Engine content-manifest mirror ``engine_content_manifest``,
pinned at Engine ``ecm.ENGINE_CONTENT_CONTRACT_SHA``) and stages it through the Factory's real
path: ``m14_manifest_writer.sign`` (LFX-M14-002) -> ``m14_ota_replay.stage_release``
(signature/key/compatibility/payload verification, then the LFX-M14-005 publish scan) ->
``m14_ota_replay.factory_promote``. It never calls ``ecm.promote`` directly.

Content honesty: the drafts are LevelDraft PROTOTYPE_ONLY documents (``leveldraft.validate``
refuses anything else). Nothing here is a certified level; certification (LFX-M14), Engine
acceptance (ENG-M24) and any R2/CDN publication stay BLOCKED / NOT_VERIFIED. Every pack index
and receipt says ``contentStatus = PROTOTYPE_ONLY_NOT_CERTIFIED``.

Pack layout (all KIND_JSON, canonical LevelDraft bytes, ``leveldraft.dumps_canonical``):

* ``levels/<worldId>/<chapterId>/<levelId>.json`` - one file per level;
* ``levels/pack.json`` - the pack index: pack kind, game, preview channel, content status and,
  per level, its ids, path, draft sha256 and byte length (cross-checked with the preview pack).

Immutable version id: ``versionId`` is the sha256 of the canonical pack identity: pack kind,
``PACK_VERSION``, game, Engine channel, platform, Engine min/max bounds, every level
(path, sha256) pair and the sha256 of the pack index ``levels/pack.json`` without its own
``versionId`` field. Byte-identical input gives the same version id, manifest bytes and
signature (RSASSA-PKCS1-v1_5 is deterministic); any change to a level, an id, the channel, the
platform, the bounds, the index content or ``PACK_VERSION`` gives a new id. The
manifest release id is ``lp-<versionId[:32]>-s<sequence>``; the sequence is the Engine
monotonic counter (reuse is refused by ``factory_promote``).

Channel mapping (Factory assumption, recorded in every receipt): preview channel
``development`` -> Engine Development, ``staging`` -> Engine FamilyTest. ``local`` previews are
not packaged and Release is refused before anything is signed. Engine min/max bounds come from
the caller (LevelDraft min/maxEngineVersion must stay null until ENG-M24).

Platform: every draft's LevelDraft ``platform`` must name the pack's Engine platform
(``android`` -> Android, ``ios`` -> iOS, ``windows`` -> Windows). ``windows-editor`` (editor
preview) and ``webgl`` have no Engine content platform and are refused (PACK_PLATFORM_MISMATCH).

No file, environment, network or key code: drafts arrive as parsed objects and the signer is an
in-memory object (in this task only the tests build one, from keys generated at test runtime).
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Iterable, Mapping

import engine_content_manifest as ecm
import leveldraft
import m14_manifest_writer as writer
import m14_ota_replay as ota
import m14_publish_scan as publish_scan
from preview_pack import build_preview_pack

TASK_IDS = ("LFX-M09-001", "LFX-M09-002")
PACK_VERSION = "lfx.m09_001.signed_level_pack.v1"
PACK_KIND = "LFX_M09_LEVEL_PACK"
CONTENT_STATUS = "PROTOTYPE_ONLY_NOT_CERTIFIED"
INDEX_PATH = "levels/pack.json"
DRAFT_PLATFORMS = MappingProxyType({"android": ecm.PLATFORM_ANDROID, "ios": ecm.PLATFORM_IOS,
                                    "windows": ecm.PLATFORM_WINDOWS})
CHANNEL_MAPPING = MappingProxyType({"development": ecm.CHANNEL_DEVELOPMENT,
                                    "staging": ecm.CHANNEL_FAMILY_TEST})
NOT_VERIFIED = (
    "ENG_M24_CERTIFICATION", "LFX_M14_CERTIFIED_LEVELS", "R2_CDN_PUBLISH",
    "ENGINE_UNITY_IMPORTS_FACTORY_LEVEL_PACK", "PRODUCTION_KEY_CUSTODY_LFX_M14_006",
    "REDACTED_DRIVE_EVIDENCE", "INDEPENDENT_QA")


def _fail(code: str, detail: str = "") -> None:
    raise ecm.ContentManifestError(code, detail)


def level_path(world_id: str, chapter_id: str, level_id: str) -> str:
    path = f"levels/{world_id}/{chapter_id}/{level_id}.json"
    if path == INDEX_PATH or not ecm.allowed_kind_path(ecm.KIND_JSON, path):
        _fail("PACK_LEVEL_PATH_UNSAFE", repr(path))
    return path


def engine_channel(preview_channel: Any) -> int:
    if not isinstance(preview_channel, str) or preview_channel not in CHANNEL_MAPPING:
        _fail("RELEASE_CHANNEL_REFUSED",
              "level packs are signed for development/staging previews only")
    return CHANNEL_MAPPING[preview_channel]


@dataclass(frozen=True)
class PackContent:
    game_id: str
    preview_channel: str
    channel: int
    files: Mapping[str, bytes]
    index: Mapping[str, Any]
    version_id: str


def pack_content(game_id: str, drafts: list[dict[str, Any]], *, preview_channel: str,
                 platform: int, min_engine: ecm.EngineVersion,
                 max_engine: ecm.EngineVersion) -> PackContent:
    """Validate and group the drafts (preview_pack) and build the immutable pack payload."""
    if game_id not in ecm.GAME_IDS:
        _fail("PACK_GAME_UNKNOWN", repr(game_id))
    channel = engine_channel(preview_channel)
    if type(platform) is not int or platform not in ecm.PLATFORMS:
        _fail("PACK_PLATFORM_INVALID")
    if (not isinstance(min_engine, ecm.EngineVersion) or not isinstance(max_engine, ecm.EngineVersion)
            or min_engine.key() > max_engine.key()):
        _fail("PACK_ENGINE_BOUNDS_INVALID")
    try:
        preview = build_preview_pack(drafts, channel=preview_channel)
    except ValueError as exc:  # includes leveldraft.DraftError
        raise ecm.ContentManifestError("PACK_PREVIEW_REFUSED", str(exc)[:200]) from exc
    by_identity: dict[tuple[str, str, str], bytes] = {}
    level_ids: set[str] = set()
    for draft in drafts:
        if draft["gameProfileId"] != game_id:
            _fail("PACK_WRONG_GAME", f"{draft['gameProfileId']} != {game_id}")
        # Factory packaging rule: a levelId names one level per pack, whatever its chapter.
        if draft["levelId"] in level_ids:
            _fail("PACK_DUPLICATE_LEVEL_ID", draft["levelId"])
        level_ids.add(draft["levelId"])
        if DRAFT_PLATFORMS.get(draft["platform"]) != platform:
            _fail("PACK_PLATFORM_MISMATCH", f"{draft['platform']} != {platform}")
        body = leveldraft.dumps_canonical(draft).encode("utf-8")
        by_identity[(draft["worldId"], draft["chapterId"], draft["levelId"])] = body
    files: dict[str, bytes] = {}
    entries = []
    for group in preview["groups"]:
        for level in group["levels"]:
            key = (group["worldId"], group["chapterId"], level["levelId"])
            body = by_identity[key]
            if (hashlib.sha256(body).hexdigest() != level["draftSha256"]
                    or len(body) != level["draftJsonUtf8Bytes"]):
                _fail("PACK_PREVIEW_HASH_MISMATCH", "/".join(key))
            path = level_path(*key)
            if path in files:
                _fail("PACK_DUPLICATE_LEVEL_PATH", path)
            files[path] = body
            entries.append({"worldId": key[0], "chapterId": key[1], "levelId": key[2],
                            "path": path, "draftSha256": level["draftSha256"],
                            "bytes": len(body)})
    index_core = {
        "schemaVersion": 1, "packKind": PACK_KIND, "packVersion": PACK_VERSION,
        "gameProfileId": game_id,
        "previewChannel": preview_channel, "contentStatus": CONTENT_STATUS,
        "levelCount": len(entries),
        "levels": sorted(entries, key=lambda e: e["path"]),
    }
    identity = {
        "packKind": PACK_KIND, "packVersion": PACK_VERSION, "gameProfileId": game_id,
        "channel": channel, "platform": platform, "minEngine": str(min_engine),
        "maxEngine": str(max_engine),
        "files": sorted((p, hashlib.sha256(b).hexdigest()) for p, b in files.items()),
        "indexWithoutVersionIdSha256": hashlib.sha256(json.dumps(
            index_core, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest(),
    }
    version_id = hashlib.sha256(json.dumps(identity, sort_keys=True,
                                           separators=(",", ":")).encode("ascii")).hexdigest()
    index = dict(index_core, versionId=version_id)
    files[INDEX_PATH] = json.dumps(index, sort_keys=True,
                                   separators=(",", ":")).encode("ascii")
    return PackContent(game_id, preview_channel, channel, MappingProxyType(files),
                       MappingProxyType(index), version_id)


def release_spec(content: PackContent, *, platform: int, sequence: int, key_id: str,
                 min_engine: ecm.EngineVersion, max_engine: ecm.EngineVersion,
                 issued_at: int, expires_at: int) -> writer.ReleaseSpec:
    if type(sequence) is not int or sequence < 1:
        _fail("PACK_SEQUENCE_INVALID")
    return writer.ReleaseSpec(
        content.game_id, platform, content.channel, f"lp-{content.version_id[:32]}-s{sequence}",
        sequence, key_id, min_engine, max_engine, issued_at, expires_at,
        {p: (ecm.KIND_JSON, b) for p, b in content.files.items()})


@dataclass(frozen=True)
class SignedLevelPack:
    content: PackContent
    canonical: bytes
    signature: bytes
    scanned: publish_scan.ScannedRelease
    receipt: Mapping[str, Any]


def build_signed_pack(game_id: str, drafts: list[dict[str, Any]], *, preview_channel: str,
                      platform: int, sequence: int, signer: writer.InMemorySigner,
                      trusted_keys: Iterable[ecm.PublicSigningKey],
                      min_engine: ecm.EngineVersion, max_engine: ecm.EngineVersion,
                      now: int, runtime_engine: ecm.EngineVersion | None = None
                      ) -> SignedLevelPack:
    """Writer -> stage_release (verify + publish scan). Release is refused before signing."""
    keys = tuple(trusted_keys)
    content = pack_content(game_id, drafts, preview_channel=preview_channel, platform=platform,
                           min_engine=min_engine, max_engine=max_engine)
    spec = release_spec(content, platform=platform, sequence=sequence, key_id=signer.key_id,
                        min_engine=min_engine, max_engine=max_engine, issued_at=now - 3600,
                        expires_at=now + 30 * 86400)
    canonical, signature = writer.sign(spec, signer, trusted_keys=keys)
    runtime = runtime_engine or min_engine
    scanned = ota.stage_release(canonical, signature, dict(content.files), list(keys), game_id,
                                platform, content.channel, runtime, now)
    manifest = scanned.release.manifest
    record = scanned.scan_record
    receipt = {
        "schemaVersion": 1, "taskIds": list(TASK_IDS), "packVersion": PACK_VERSION,
        "writerVersion": writer.WRITER_VERSION,
        "engineContractSha": ecm.ENGINE_CONTENT_CONTRACT_SHA,
        "gameId": game_id, "platform": platform, "channel": content.channel,
        "previewChannel": preview_channel,
        "channelMapping": {"rule": dict(CHANNEL_MAPPING), "status": "FACTORY_ASSUMPTION"},
        "contentStatus": CONTENT_STATUS,
        "versionId": content.version_id,
        "releaseId": manifest.release_id, "sequence": manifest.sequence,
        "keyId": manifest.key_id,
        "engineBounds": {"min": str(manifest.min_engine), "max": str(manifest.max_engine),
                         "runtimeCheck": ota.check_engine_bounds(manifest, runtime)[
                             "compatibilityStatus"]},
        "canonicalSha256": hashlib.sha256(canonical).hexdigest(),
        "signatureSha256": hashlib.sha256(signature).hexdigest(),
        "signedEnvelopeDigest": scanned.release.signed_envelope_digest,
        "bundleSha256": record["bundleSha256"],
        "files": [{"path": e.path, "kind": e.kind, "length": e.length, "sha256": e.sha256}
                  for e in manifest.entries],
        "levelCount": content.index["levelCount"],
        "scan": {"scannerVersion": record["scannerVersion"], "attested": record["attested"],
                 "reason": record["reason"]},
        "productionKeysStatus": "BLOCKED_LFX_M14_006",
        "notVerified": list(NOT_VERIFIED),
        "productionAuthorized": False,
    }
    return SignedLevelPack(content, canonical, signature, scanned, MappingProxyType(receipt))


def promote_pack(state: ecm.ReleaseState, pack: SignedLevelPack) -> ecm.ActivationPlan:
    """Factory promote path only (clean-scan attestation required; sequence monotonic)."""
    return ota.factory_promote(state, pack.scanned)


def receipt_json(receipt: Mapping[str, Any]) -> str:
    return json.dumps(dict(receipt), sort_keys=True, separators=(",", ":"))
