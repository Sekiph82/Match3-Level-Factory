"""LFX-M09-009: disabled-level content hotfix pack (offline, Development/FamilyTest only).

Original row (TASKS.md LFX-M09-009): "Build signed disabled_levels list with valid
reasons/game_id/version, safe frontier behavior and re-enable, no fake win/star/grant; prevent
accidental unavailable required next level."

A hotfix pack is ONE signed MATCH3-CONTENT-V1 release that stops serving every detected bad
level object AND carries a ``META_DISABLED_LEVEL`` command for it, built from the LFX-M10-009
primitives (``m10_emergency_drill``):

1. ``detect_wrong_levels`` (canonical level registry rule) finds the bad levels of the ACTIVE
   release; the active release must be a ``ScannedRelease`` (it came through
   ``m14_ota_replay.stage_release``).
2. ``plan_disable`` -> owner-referenced ``disabled_levels.propose_disabled_levels`` proposal:
   every target needs a reason code from ``disabled_levels.REASONS`` (BAD_HASH, CRASH_ON_OPEN,
   ...); a missing or unknown reason is refused (HOTFIX_REASON_CODE_REQUIRED).
3. ``disable_release_spec`` builds the release spec (payload and disable under one sequence).
4. Factory guards, BEFORE anything is signed:
   * no fake progress: the hotfix only removes level objects and only adds disable commands
     (``enable=False``); it never adds a file, an offer/event/album command or a re-enable, so
     it cannot grant a win, stars or a reward (HOTFIX_ADDS_CONTENT_REFUSED,
     HOTFIX_META_NOT_DISABLE_ONLY);
   * required next level (the row's guard): for each disabled level on the caller-declared
     required progression path there must be at least one playable alternative: a declared
     alternative level that the hotfix still serves and does not disable. Otherwise the disable
     would make a required next level unavailable and is refused
     (DISABLE_MAKES_REQUIRED_NEXT_LEVEL_UNAVAILABLE). Optional levels may be disabled without an
     alternative.
5. ``m14_manifest_writer.sign`` (LFX-M14-002; Release refused) -> ``m14_ota_replay.stage_release``
   (verify + LFX-M14-005 publish scan) -> ``m14_ota_replay.factory_promote`` only.
6. After signing, ``verify_disable_effective`` and the Engine-mirrored ``evaluate_level`` must
   agree with the pre-sign guard: disabled, only playable alternatives, no reward, no forged
   completion.

Re-enable: ``build_reenable_pack`` serves the canonical level bytes again with an explicit
``enable=True`` command (``reenable_release_spec``), through the same writer/stage path.

Receipt ids: the drill primitives name their meta commands ``lfx-m10-009.<action>...``; the
LFX-M14-005 publish scan refuses that Factory task marker in a shipped manifest
(FACTORY_EVIDENCE_MARKER), so the hotfix renames only the commands it adds to the neutral
``content-hotfix.<action>.level.<id>.s<sequence>`` before signing.

Immutable hotfix id: ``hotfixId`` = sha256 of HOTFIX_VERSION, game, channel, platform, Engine
bounds, the base release's signed envelope digest, every (path, sha256) pair and every meta
command. Byte-identical input gives the same id, manifest bytes and signature.

Content honesty: level bytes are the drill's synthetic level documents
(``m10_emergency_drill.level_document``), not certified levels. Safe player frontier is
NOT_VERIFIED: the Engine fix for the known-bad fallback (branch
``claude/eng-content-fallback-known-bad``, dc52677) is under QA and not merged, and the
``engine_content_manifest`` mirror (Engine 74202f5) is unchanged, so ``previous_valid`` may
still be a known-bad release after a rollback.

No file, environment, network or key code: the signer is an in-memory object (in this task only
the tests build one, from keys generated at test runtime).
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Iterable, Mapping

import disabled_levels
import engine_content_manifest as ecm
import m10_emergency_drill as drill
import m14_manifest_writer as writer
import m14_ota_replay as ota
import m14_publish_scan as publish_scan

TASK_ID = "LFX-M09-009"
HOTFIX_VERSION = "lfx.m09_009.disable_hotfix_pack.v1"
CONTENT_STATUS = "SYNTHETIC_DRILL_LEVELS_NOT_CERTIFIED"
ENGINE_FALLBACK_FIX = MappingProxyType({
    "branch": "claude/eng-content-fallback-known-bad", "commit": "dc52677",
    "status": "UNDER_QA_NOT_MERGED", "mirrorUpdated": False})
NOT_VERIFIED = (
    "SAFE_PLAYER_FRONTIER", "ENGINE_UNITY_CONSUMES_FACTORY_HOTFIX", "ENG_M24_CERTIFICATION",
    "LFX_M14_CERTIFIED_LEVELS", "R2_CDN_PUBLISH", "PRODUCTION_KEY_CUSTODY_LFX_M14_006",
    "OWNER_APPROVAL", "REDACTED_DRIVE_EVIDENCE", "INDEPENDENT_QA")


def _fail(code: str, detail: str = "") -> None:
    raise ecm.ContentManifestError(code, detail)


def _level_ids(values: Any, code: str) -> tuple[int, ...]:
    ids = tuple(values) if isinstance(values, (tuple, list)) else None
    if (ids is None or len(ids) > drill.MAX_NEIGHBORS or len(set(ids)) != len(ids)
            or any(type(i) is not int or not 1 <= i <= drill.MAX_LEVEL_ID for i in ids)):
        _fail(code)
    return ids


@dataclass(frozen=True)
class Progression:
    """Caller-declared progression: the required level path and, per required level, the
    alternative levels that let a player continue when it is disabled."""
    required: tuple[int, ...]
    alternatives: Mapping[int, tuple[int, ...]]


def progression(required: Iterable[int], alternatives: Mapping[int, Iterable[int]]
                ) -> Progression:
    req = _level_ids(list(required), "PROGRESSION_INVALID")
    if not req or not isinstance(alternatives, Mapping):
        _fail("PROGRESSION_INVALID")
    alts = {}
    for level_id, options in alternatives.items():
        if level_id not in req:
            _fail("PROGRESSION_INVALID", f"alternatives for non-required level {level_id!r}")
        opts = _level_ids(list(options), "PROGRESSION_INVALID")
        if level_id in opts:
            _fail("PROGRESSION_INVALID", f"level {level_id} is its own alternative")
        alts[level_id] = opts
    return Progression(req, MappingProxyType(alts))


def _disabled_in(meta: Iterable[ecm.MetaCommand], level_id: int) -> bool:
    """Same rule as the Engine mirror ``is_level_disabled``, on a not-yet-signed spec."""
    target = drill.neutral_id(level_id)
    return any(m.kind == ecm.META_DISABLED_LEVEL and m.neutral_id == target and not m.enable
               for m in meta)


def check_no_fake_progress(base: ecm.ContentManifest, base_files: Mapping[str, bytes],
                           spec: writer.ReleaseSpec) -> None:
    """The hotfix only removes level objects and only adds disable commands."""
    for path, (kind, data) in spec.files.items():
        if path not in base_files or bytes(data) != base_files[path]:
            _fail("HOTFIX_ADDS_CONTENT_REFUSED", path)
    added = [m for m in spec.meta_commands if m not in base.meta_commands]
    if not added:
        _fail("HOTFIX_META_NOT_DISABLE_ONLY", "no disable command")
    for m in added:
        if m.kind != ecm.META_DISABLED_LEVEL or m.enable is not False:
            _fail("HOTFIX_META_NOT_DISABLE_ONLY", m.source_receipt_id)


def required_next_level_guard(spec: writer.ReleaseSpec, plan: Progression,
                              targets: Iterable[int]) -> tuple[dict[str, Any], ...]:
    """Refuse a disable of a required level that leaves no playable alternative."""
    if not isinstance(plan, Progression):
        _fail("PROGRESSION_INVALID")
    served = {drill.level_id_of_path(p) for p in spec.files} - {None}
    out = []
    for level_id in sorted(targets):
        if level_id not in plan.required:
            out.append({"levelId": level_id, "required": False, "nextRequiredLevelId": None,
                        "playableAlternativeIds": [],
                        "guard": "OPTIONAL_LEVEL_DISABLE_ALLOWED"})
            continue
        position = plan.required.index(level_id)
        nxt = plan.required[position + 1] if position + 1 < len(plan.required) else None
        playable = [a for a in plan.alternatives.get(level_id, ())
                    if a in served and not _disabled_in(spec.meta_commands, a)]
        if not playable:
            _fail("DISABLE_MAKES_REQUIRED_NEXT_LEVEL_UNAVAILABLE", str(level_id))
        out.append({"levelId": level_id, "required": True, "nextRequiredLevelId": nxt,
                    "playableAlternativeIds": playable,
                    "guard": "PLAYABLE_ALTERNATIVE_PRESENT"})
    return tuple(out)


def _neutral_receipts(spec: writer.ReleaseSpec, base: ecm.ContentManifest, action: str
                      ) -> writer.ReleaseSpec:
    """Rename the commands this release adds to neutral receipt ids (no Factory markers)."""
    meta = tuple(m if m in base.meta_commands else dataclasses.replace(
        m, source_receipt_id=f"content-hotfix.{action}.{m.neutral_id}.s{spec.sequence}")
        for m in spec.meta_commands)
    return dataclasses.replace(spec, meta_commands=meta)


def _hotfix_id(spec: writer.ReleaseSpec, base_digest: str) -> str:
    identity = {
        "hotfixVersion": HOTFIX_VERSION, "gameId": spec.game_id, "channel": spec.channel,
        "platform": spec.platform, "minEngine": str(spec.min_engine),
        "maxEngine": str(spec.max_engine), "baseSignedEnvelopeDigest": base_digest,
        "files": sorted((p, hashlib.sha256(bytes(d)).hexdigest())
                        for p, (_, d) in spec.files.items()),
        "meta": sorted([m.game_id, m.kind, m.neutral_id, m.enable]
                       for m in spec.meta_commands),
    }
    return hashlib.sha256(json.dumps(identity, sort_keys=True,
                                     separators=(",", ":")).encode("ascii")).hexdigest()


def _scanned(active: Any) -> publish_scan.ScannedRelease:
    if not isinstance(active, publish_scan.ScannedRelease):
        _fail("HOTFIX_ACTIVE_NOT_SCANNED", "the active release must come from stage_release")
    return active


@dataclass(frozen=True)
class HotfixPack:
    spec: writer.ReleaseSpec
    canonical: bytes
    signature: bytes
    scanned: publish_scan.ScannedRelease
    receipt: Mapping[str, Any]


def _sign_and_stage(spec: writer.ReleaseSpec, signer: writer.InMemorySigner,
                    keys: tuple[ecm.PublicSigningKey, ...], engine: ecm.EngineVersion, now: int
                    ) -> tuple[bytes, bytes, publish_scan.ScannedRelease]:
    canonical, signature = writer.sign(spec, signer, trusted_keys=keys)
    files = {p: bytes(item[1]) for p, item in spec.files.items()}
    scanned = ota.stage_release(canonical, signature, files, list(keys), spec.game_id,
                                spec.platform, spec.channel, engine, now)
    return canonical, signature, scanned


def build_hotfix_pack(game_id: str, active: publish_scan.ScannedRelease,
                      registry: Mapping[int, drill.CanonicalLevel], targets: Iterable[int],
                      owner_review_reference: str, plan: Progression, *, sequence: int,
                      signer: writer.InMemorySigner,
                      trusted_keys: Iterable[ecm.PublicSigningKey],
                      engine: ecm.EngineVersion, now: int,
                      reasons: Mapping[int, str] | None = None) -> HotfixPack:
    """Detect -> owner-referenced proposal -> guards -> sign -> stage (verify + scan).

    ``reasons`` optionally sets the operator's reason code per target (default: the detection
    reason); every target's reason must be one of ``disabled_levels.REASONS``.
    """
    active = _scanned(active)
    base = active.release
    files = dict(active.files)
    if base.manifest.game_id != game_id:
        _fail("HOTFIX_WRONG_GAME", f"{base.manifest.game_id} != {game_id}")
    if base.manifest.channel not in ota.FACTORY_STAGING_CHANNELS:
        _fail("RELEASE_CHANNEL_REFUSED")
    keys = tuple(trusted_keys)
    targets = tuple(targets)
    findings = drill.detect_wrong_levels(base, files, registry)
    if not findings:
        _fail("HOTFIX_NOTHING_DETECTED")
    if reasons is not None:
        if not isinstance(reasons, Mapping) or any(k not in targets for k in reasons):
            _fail("HOTFIX_REASON_CODE_REQUIRED", "reasons must name targets")
        findings = tuple(dataclasses.replace(f, reason=reasons[f.level_id])
                         if f.level_id in reasons else f for f in findings)
    for f in findings:
        if f.level_id in targets and (not isinstance(f.reason, str)
                                      or f.reason not in disabled_levels.REASONS):
            _fail("HOTFIX_REASON_CODE_REQUIRED", str(f.level_id))
    try:
        proposal = drill.plan_disable(base, findings, targets, owner_review_reference)
    except ValueError as exc:
        if isinstance(exc, ecm.ContentManifestError):
            raise
        raise ecm.ContentManifestError("HOTFIX_PROPOSAL_REFUSED", str(exc)[:200]) from exc
    if (proposal["fakeWinOrStarGranted"] or proposal["levelRewardsModified"]
            or proposal["remoteObjectsDeleted"]):
        _fail("HOTFIX_META_NOT_DISABLE_ONLY", "proposal claims progress or deletion")
    draft = drill.disable_release_spec(base, files, findings, proposal,
                                       release_id="hotfix-pending", sequence=sequence,
                                       key_id=signer.key_id, issued_at=now - 3600,
                                       expires_at=now + 30 * 86400)
    draft = _neutral_receipts(draft, base.manifest, "disable")
    check_no_fake_progress(base.manifest, files, draft)
    guard = required_next_level_guard(draft, plan, targets)
    hotfix_id = _hotfix_id(draft, base.signed_envelope_digest)
    spec = dataclasses.replace(draft, release_id=f"hotfix-{hotfix_id[:24]}-s{sequence}")
    canonical, signature, scanned = _sign_and_stage(spec, signer, keys, engine, now)
    release = scanned.release
    drill.verify_disable_effective(release, dict(scanned.files), findings)
    presentations = []
    for item in guard:
        view = drill.evaluate_level(game_id, release, item["levelId"],
                                    plan.alternatives.get(item["levelId"], ()))
        if (not view.disabled or view.can_grant_reward or view.can_forge_completed_state
                or (item["required"]
                    and not set(item["playableAlternativeIds"]) <= set(view.playable_neighbor_ids))):
            _fail("HOTFIX_ENGINE_MIRROR_DISAGREES", str(item["levelId"]))
        presentations.append({"levelId": view.level_id, "disabled": view.disabled,
                              "reasonKey": view.reason_key,
                              "playableNeighborIds": list(view.playable_neighbor_ids),
                              "canGrantReward": view.can_grant_reward,
                              "canForgeCompletedState": view.can_forge_completed_state})
    record = scanned.scan_record
    receipt = {
        "schemaVersion": 1, "taskId": TASK_ID, "hotfixVersion": HOTFIX_VERSION,
        "writerVersion": writer.WRITER_VERSION,
        "engineContractSha": ecm.ENGINE_CONTENT_CONTRACT_SHA,
        "contentStatus": CONTENT_STATUS,
        "gameId": game_id, "platform": spec.platform, "channel": spec.channel,
        "hotfixId": hotfix_id, "releaseId": release.manifest.release_id,
        "sequence": release.manifest.sequence, "keyId": release.manifest.key_id,
        "baseReleaseId": base.manifest.release_id,
        "baseSignedEnvelopeDigest": base.signed_envelope_digest,
        "disabledLevels": [{"levelId": drill.neutral_id(f.level_id), "path": f.path,
                            "rule": f.rule, "reason": f.reason}
                           for f in sorted(findings, key=lambda f: f.level_id)],
        "ownerReviewReferenceUnverified": proposal["ownerReviewReferenceUnverified"],
        "requiredNextLevelGuard": [dict(g) for g in guard],
        "presentation": presentations,
        "noFakeProgress": {"grantsWin": False, "grantsStars": False, "grantsReward": False,
                           "marksLevelCompleted": False, "addsContent": False,
                           "metaCommandsAdded": "META_DISABLED_LEVEL_ENABLE_FALSE_ONLY"},
        "engineBounds": ota.check_engine_bounds(release.manifest, engine)["compatibilityStatus"],
        "canonicalSha256": hashlib.sha256(canonical).hexdigest(),
        "signatureSha256": hashlib.sha256(signature).hexdigest(),
        "signedEnvelopeDigest": release.signed_envelope_digest,
        "bundleSha256": record["bundleSha256"],
        "files": [{"path": e.path, "sha256": e.sha256, "length": e.length}
                  for e in release.manifest.entries],
        "scan": {"attested": record["attested"], "reason": record["reason"]},
        "safeFrontier": {"status": "NOT_VERIFIED",
                         "previousValidMayBeKnownBad": True,
                         "pendingEngineFix": dict(ENGINE_FALLBACK_FIX)},
        "notVerified": list(NOT_VERIFIED),
        "productionAuthorized": False,
    }
    return HotfixPack(spec, canonical, signature, scanned, MappingProxyType(receipt))


def build_reenable_pack(game_id: str, disabled: publish_scan.ScannedRelease,
                        registry: Mapping[int, drill.CanonicalLevel],
                        canonical_levels: Mapping[int, bytes], *, sequence: int,
                        signer: writer.InMemorySigner,
                        trusted_keys: Iterable[ecm.PublicSigningKey],
                        engine: ecm.EngineVersion, now: int) -> HotfixPack:
    """Serve the canonical level bytes again with explicit re-enable commands."""
    disabled = _scanned(disabled)
    base = disabled.release
    if base.manifest.game_id != game_id:
        _fail("HOTFIX_WRONG_GAME", f"{base.manifest.game_id} != {game_id}")
    keys = tuple(trusted_keys)
    draft = drill.reenable_release_spec(base, dict(disabled.files), registry, canonical_levels,
                                        release_id="reenable-pending", sequence=sequence,
                                        key_id=signer.key_id, issued_at=now - 3600,
                                        expires_at=now + 30 * 86400)
    draft = _neutral_receipts(draft, base.manifest, "reenable")
    hotfix_id = _hotfix_id(draft, base.signed_envelope_digest)
    spec = dataclasses.replace(draft, release_id=f"reenable-{hotfix_id[:24]}-s{sequence}")
    canonical, signature, scanned = _sign_and_stage(spec, signer, keys, engine, now)
    drill.verify_reenable_effective(scanned.release, dict(scanned.files), registry,
                                    sorted(canonical_levels))
    receipt = {
        "schemaVersion": 1, "taskId": TASK_ID, "hotfixVersion": HOTFIX_VERSION,
        "action": "REENABLE", "gameId": game_id, "hotfixId": hotfix_id,
        "releaseId": scanned.release.manifest.release_id,
        "sequence": scanned.release.manifest.sequence,
        "reenabledLevels": [drill.neutral_id(i) for i in sorted(canonical_levels)],
        "signatureSha256": hashlib.sha256(signature).hexdigest(),
        "bundleSha256": scanned.scan_record["bundleSha256"],
        "productionAuthorized": False,
    }
    return HotfixPack(spec, canonical, signature, scanned, MappingProxyType(receipt))


def promote_hotfix(state: ecm.ReleaseState, pack: HotfixPack) -> ecm.ActivationPlan:
    """Factory promote path only (registered clean-scan attestation; sequence monotonic)."""
    return ota.factory_promote(state, pack.scanned)


def receipt_json(receipt: Mapping[str, Any]) -> str:
    return json.dumps(dict(receipt), sort_keys=True, separators=(",", ":"))
