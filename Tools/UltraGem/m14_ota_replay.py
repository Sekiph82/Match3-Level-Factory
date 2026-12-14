"""LFX-M14-003: Offline staging manifest validation — OTA replay.

Two layers:

* Engine-bound (2026-12-14): ``stage_release``, ``check_engine_bounds`` and
  ``replay_engine_staging`` use ``engine_content_manifest``, the Python mirror of the
  Engine's signed MATCH3-CONTENT-V1 manifest contract pinned at Engine commit
  ``ENGINE_CONTENT_CONTRACT_SHA`` (RSA-SHA256 verification, staged-file rehash,
  promote / no-update / downgrade refusal / last-known-good rollback, offline starter).
  Factory scope: Development and FamilyTest channels only; Release is refused. Verify-only:
  no signer, private key, network, R2/CDN or disk write. LFX-M14-005: ``stage_release`` also
  leak-scans the exact bundle the Factory would publish and returns a ``ScannedRelease``;
  ``factory_promote`` (the Factory promote path, used by the replay) refuses anything without
  a valid clean-scan attestation. ``ecm.promote`` (Engine mirror) does not check scans.
* Legacy prototype (2026-11-10): ``legacy_validate_manifest``, ``legacy_apply_update``,
  ``legacy_check_rollback``, ``legacy_check_engine_schema_min`` and
  ``legacy_replay_staging_sequence`` keep the earlier Factory-invented JSON manifest. That format
  is NOT the Engine wire contract and must not be used as Engine evidence; every legacy receipt
  carries ``wireFormat = LEGACY_FACTORY_JSON_NOT_ENGINE``. The old unprefixed names remain as
  deprecated aliases that emit DeprecationWarning.

PROTOTYPE_ONLY / IMPLEMENTED_PARTIAL. ENG-M24 certification, Engine consumption of a
Factory-made manifest (Unity, Engine repository), Drive evidence and independent QA are
NOT_VERIFIED; no official milestone PASS or release authorization.

Claims preserved across update: each loaded manifest keeps an immutable list
of previously observed claim IDs from the caller. No server idempotency or
grant execution is performed here.
"""
from __future__ import annotations

import hashlib
import json
import re
import warnings
from dataclasses import dataclass
from typing import Any

import engine_content_manifest as ecm
import m14_publish_scan as publish_scan
from theme_contract import PROFILES

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_PROFILE_SET = frozenset(PROFILES)

# Minimum schema version the Factory understands (PROTOTYPE_ONLY).
_FACTORY_SCHEMA_MIN = 1
# Maximum schema version the Factory understands (PROTOTYPE_ONLY).
_FACTORY_SCHEMA_MAX = 1

# LEGACY PROTOTYPE marker; the Engine-bound layer below records the real pin.
LEGACY_WIRE_FORMAT = "LEGACY_FACTORY_JSON_NOT_ENGINE"
# Engine schema version expected; replaced when ENG-M24 is accepted.
_ENGINE_SCHEMA_VERSION = "BLOCKED_ENG_M24"


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise ValueError(msg)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def legacy_validate_manifest(manifest: Any) -> dict[str, Any]:
    """LEGACY PROTOTYPE, NOT the Engine wire format: Factory-invented JSON manifest (2026-11-10). Use stage_release / replay_engine_staging for Engine MATCH3-CONTENT-V1 manifests.

    Validate a staging manifest and return a receipt.

    Parameters
    ----------
    manifest:
        A dict (or JSON-parsed object) with the staging manifest fields.

    Returns
    -------
    dict with status, profileId, version and any corruption findings.
    Raises ValueError for missing/invalid fields.
    """
    _require(isinstance(manifest, dict), "manifest must be a dict")

    profile_id = manifest.get("profileId")
    _require(isinstance(profile_id, str) and profile_id in _PROFILE_SET,
             f"profileId must be one of {sorted(_PROFILE_SET)!r}")

    version = manifest.get("version")
    _require(isinstance(version, int) and version >= 1,
             "version must be a positive integer")

    level_pack_sha = manifest.get("levelPackSha256")
    _require(isinstance(level_pack_sha, str) and bool(_SHA256.match(level_pack_sha)),
             "levelPackSha256 must be a 64-hex-char string")

    schema_ver = manifest.get("schemaVersion")
    _require(isinstance(schema_ver, int) and
             _FACTORY_SCHEMA_MIN <= schema_ver <= _FACTORY_SCHEMA_MAX,
             f"schemaVersion must be int in [{_FACTORY_SCHEMA_MIN},{_FACTORY_SCHEMA_MAX}]")

    engine_min = manifest.get("engineSchemaVersionMin")
    _require(isinstance(engine_min, int) and engine_min >= 1,
             "engineSchemaVersionMin must be a positive integer")

    # Integrity check: if integrityDigest is present, verify it covers the
    # canonical key set (profileId, version, levelPackSha256, schemaVersion).
    integrity_status = "NOT_PROVIDED"
    if "integrityDigest" in manifest:
        canonical = json.dumps(
            {k: manifest[k] for k in
             ("profileId", "version", "levelPackSha256", "schemaVersion")},
            sort_keys=True, separators=(",", ":"))
        expected = _sha256_bytes(canonical.encode())
        if manifest["integrityDigest"] == expected:
            integrity_status = "VALID"
        else:
            integrity_status = "CORRUPTED"

    claims: list[str] = []
    if "claimIds" in manifest:
        raw_claims = manifest["claimIds"]
        _require(isinstance(raw_claims, list),
                 "claimIds must be a list")
        for cid in raw_claims:
            _require(isinstance(cid, str) and cid,
                     "each claimId must be a non-empty string")
        claims = list(raw_claims)

    return {
        "status": "VALID" if integrity_status != "CORRUPTED" else "CORRUPTED",
        "profileId": profile_id,
        "version": version,
        "integrityStatus": integrity_status,
        "claimsPreserved": claims,
        "engineSchemaVersionMin": engine_min,
        "engineStatus": _ENGINE_SCHEMA_VERSION,
        "prototype": True,
        "wireFormat": LEGACY_WIRE_FORMAT,
        "productionAuthorized": False,
    }


def legacy_apply_update(old_manifest: dict[str, Any],
                 new_manifest: dict[str, Any]) -> dict[str, Any]:
    """LEGACY PROTOTYPE, NOT the Engine wire format: Factory-invented JSON manifest (2026-11-10). Use stage_release / replay_engine_staging for Engine MATCH3-CONTENT-V1 manifests.

    Simulate applying an OTA manifest update.

    Rules:
    - New version must be strictly greater than old version.
    - profileId must match.
    - Previous manifest SHA is recorded for rollback.
    - Claims from the old manifest are merged (preserved) into the new receipt.

    Returns a receipt dict or raises ValueError.
    """
    old_receipt = legacy_validate_manifest(old_manifest)
    new_receipt = legacy_validate_manifest(new_manifest)

    _require(old_receipt["profileId"] == new_receipt["profileId"],
             "profileId mismatch between old and new manifest")
    _require(new_manifest["version"] > old_manifest["version"],
             "new manifest version must be strictly greater than old version")
    _require(old_receipt["status"] != "CORRUPTED",
             "cannot update from a CORRUPTED manifest")
    _require(new_receipt["status"] != "CORRUPTED",
             "cannot apply a CORRUPTED new manifest")

    # Record rollback pointer (SHA256 of canonical old manifest JSON).
    old_canonical = json.dumps(old_manifest, sort_keys=True,
                               separators=(",", ":"))
    rollback_sha = _sha256_bytes(old_canonical.encode())

    # Merge claims: union of old + new claim IDs.
    all_claims = sorted(set(old_receipt["claimsPreserved"]) |
                        set(new_receipt["claimsPreserved"]))

    return {
        "status": "UPDATE_APPLIED",
        "profileId": new_receipt["profileId"],
        "oldVersion": old_manifest["version"],
        "newVersion": new_manifest["version"],
        "rollbackManifestSha256": rollback_sha,
        "claimsPreserved": all_claims,
        "engineSchemaVersionMin": new_manifest["engineSchemaVersionMin"],
        "engineStatus": _ENGINE_SCHEMA_VERSION,
        "prototype": True,
        "wireFormat": LEGACY_WIRE_FORMAT,
        "productionAuthorized": False,
    }


def legacy_check_rollback(current_manifest: dict[str, Any],
                   previous_manifest: dict[str, Any]) -> dict[str, Any]:
    """LEGACY PROTOTYPE, NOT the Engine wire format: Factory-invented JSON manifest (2026-11-10). Use stage_release / replay_engine_staging for Engine MATCH3-CONTENT-V1 manifests.

    Verify that previous_manifest is a valid rollback target.

    Returns a receipt confirming rollback eligibility or raises ValueError.
    The previous manifest must have a lower version and matching profileId.
    """
    cur_receipt = legacy_validate_manifest(current_manifest)
    prev_receipt = legacy_validate_manifest(previous_manifest)

    _require(cur_receipt["profileId"] == prev_receipt["profileId"],
             "profileId mismatch in rollback check")
    _require(previous_manifest["version"] < current_manifest["version"],
             "rollback target must have a lower version than current")
    _require(prev_receipt["status"] != "CORRUPTED",
             "rollback target manifest is CORRUPTED — rollback unsafe")

    # Claims from current manifest must still be preserved after rollback.
    merged_claims = sorted(set(cur_receipt["claimsPreserved"]) |
                           set(prev_receipt["claimsPreserved"]))

    return {
        "status": "ROLLBACK_ELIGIBLE",
        "profileId": cur_receipt["profileId"],
        "currentVersion": current_manifest["version"],
        "rollbackVersion": previous_manifest["version"],
        "claimsPreserved": merged_claims,
        "engineSchemaVersionMin": previous_manifest["engineSchemaVersionMin"],
        "engineStatus": _ENGINE_SCHEMA_VERSION,
        "prototype": True,
        "wireFormat": LEGACY_WIRE_FORMAT,
        "productionAuthorized": False,
    }


def legacy_check_engine_schema_min(manifest: dict[str, Any],
                               installed_version: int) -> dict[str, Any]:
    """LEGACY PROTOTYPE, NOT the Engine wire format: Factory-invented JSON manifest (2026-11-10). Use stage_release / replay_engine_staging for Engine MATCH3-CONTENT-V1 manifests.

    Check whether a manifest's engineSchemaVersionMin is satisfied.

    Parameters
    ----------
    manifest:
        Staging manifest dict.
    installed_version:
        The engine schema version currently installed (simulated; real
        value requires ENG-M24).

    Returns a receipt with compatibilityStatus COMPATIBLE or INCOMPATIBLE.
    Raises ValueError for invalid inputs.
    """
    receipt = legacy_validate_manifest(manifest)
    _require(isinstance(installed_version, int) and installed_version >= 1,
             "installed_version must be a positive integer")

    compatible = installed_version >= receipt["engineSchemaVersionMin"]
    return {
        "status": "ENGINE_COMPAT_CHECK",
        "profileId": receipt["profileId"],
        "manifestVersion": manifest["version"],
        "requiredEngineSchemaVersionMin": receipt["engineSchemaVersionMin"],
        "installedEngineSchemaVersion": installed_version,
        "compatibilityStatus": "COMPATIBLE" if compatible else "INCOMPATIBLE",
        "engineStatus": _ENGINE_SCHEMA_VERSION,
        "prototype": True,
        "wireFormat": LEGACY_WIRE_FORMAT,
        "productionAuthorized": False,
    }


def legacy_replay_staging_sequence(sequence: list[dict[str, Any]]) -> dict[str, Any]:
    """LEGACY PROTOTYPE, NOT the Engine wire format: Factory-invented JSON manifest (2026-11-10). Use stage_release / replay_engine_staging for Engine MATCH3-CONTENT-V1 manifests.

    Replay a sequence of manifest updates for a single profile.

    Validates each step in order: load, then apply each subsequent update.
    Returns a summary receipt. Raises ValueError on the first invalid step.

    Parameters
    ----------
    sequence:
        Ordered list of manifest dicts (oldest first). Must have at least 2.
    """
    _require(isinstance(sequence, list) and len(sequence) >= 2,
             "sequence must be a list of at least 2 manifests")

    receipts: list[dict[str, Any]] = []
    current = sequence[0]
    receipts.append(legacy_validate_manifest(current))

    for nxt in sequence[1:]:
        step = legacy_apply_update(current, nxt)
        receipts.append(step)
        current = nxt

    # Final validation of the last manifest.
    final = legacy_validate_manifest(current)
    all_claims = sorted({c for r in receipts for c in r.get("claimsPreserved", [])})

    return {
        "status": "SEQUENCE_REPLAYED",
        "profileId": final["profileId"],
        "steps": len(sequence),
        "finalVersion": current["version"],
        "claimsPreserved": all_claims,
        "engineStatus": _ENGINE_SCHEMA_VERSION,
        "prototype": True,
        "wireFormat": LEGACY_WIRE_FORMAT,
        "productionAuthorized": False,
        "officialMilestonePass": False,
    }

# Deprecated names of the legacy prototype. They warn, then delegate. The name
# check_engine_compatibility is easy to confuse with the Engine-bound check_engine_bounds.
def _deprecated(new_fn, old_name: str):
    def wrapper(*args, **kwargs):
        warnings.warn(f"{old_name} is the LEGACY prototype (not the Engine wire format); "
                      f"use {new_fn.__name__} or the Engine-bound layer",
                      DeprecationWarning, stacklevel=2)
        return new_fn(*args, **kwargs)
    wrapper.__name__ = old_name
    wrapper.__doc__ = f"DEPRECATED alias of {new_fn.__name__} (legacy prototype)."
    return wrapper


validate_manifest = _deprecated(legacy_validate_manifest, "validate_manifest")
apply_update = _deprecated(legacy_apply_update, "apply_update")
check_rollback = _deprecated(legacy_check_rollback, "check_rollback")
check_engine_compatibility = _deprecated(legacy_check_engine_schema_min,
                                         "check_engine_compatibility")
replay_staging_sequence = _deprecated(legacy_replay_staging_sequence, "replay_staging_sequence")


# --------------------------------------------------------------------------------------------
# Engine-bound staging replay (MATCH3-CONTENT-V1 mirror)
# --------------------------------------------------------------------------------------------
FACTORY_STAGING_CHANNELS = (ecm.CHANNEL_DEVELOPMENT, ecm.CHANNEL_FAMILY_TEST)
ENGINE_CERTIFICATION_STATUS = "BLOCKED_ENG_M24"
ENGINE_BOUND_NOT_VERIFIED = (
    "ENG-M24 certification of the Engine contract",
    "Engine (Unity, MATCH3_ENGINE) consuming a Factory-made manifest",
    "redacted Drive evidence",
    "independent QA",
)
_CLAIM_ID = re.compile(r"[A-Za-z0-9._-]{1,120}\Z")


def require_staging_channel(channel: int) -> None:
    """Factory policy: only Development and FamilyTest; the Release channel is refused."""
    if type(channel) is not int or channel not in FACTORY_STAGING_CHANNELS:
        raise ecm.ContentManifestError("RELEASE_CHANNEL_REFUSED",
                                       "Factory stages Development/FamilyTest only")


def stage_release(canonical: bytes, signature: bytes, files: dict[str, bytes],
                  trusted_keys: list[ecm.PublicSigningKey], game_id: str, platform: int,
                  channel: int, engine: ecm.EngineVersion, now: int, *,
                  scan_records: list[dict[str, Any]] | None = None,
                  scanner: Any = None) -> publish_scan.ScannedRelease:
    """Parse, verify (signature, key, compatibility), rehash, then leak-scan one release.

    LFX-M14-005: after the bytes are verified against the signed manifest, the exact bundle
    the Factory would publish is scanned (m14_publish_scan); anything but a positively
    affirmed clean scan raises PublishScanRefused (a ContentManifestError); a clean scan that
    cannot be attested (for example one by an injected scanner) raises ScanAttestationRefused.
    The final scan record is appended to ``scan_records`` when given. Returns the registered
    ``ScannedRelease`` (verified release + scan attestation) that ``factory_promote`` requires.
    """
    require_staging_channel(channel)
    manifest = ecm.parse_verified(canonical, signature, trusted_keys, game_id, platform,
                                  channel, engine, now)
    release = ecm.verify_complete(manifest, signature, trusted_keys, game_id, platform,
                                  channel, engine, now, files)
    return publish_scan.scan_and_attest(release, canonical, signature, files,
                                        scan_records=scan_records, scanner=scanner)


def factory_promote(state: ecm.ReleaseState,
                    scanned: publish_scan.ScannedRelease) -> ecm.ActivationPlan:
    """Factory promote path: requires a valid clean-scan attestation, then ``ecm.promote``.

    Raises ScanAttestationRefused (code SCAN_ATTESTATION_REFUSED, a ContentManifestError) for a
    bare VerifiedRelease, an unsealed or directly constructed object, any copy of a genuine
    attestation (copies are not registered, so a genuine one cannot be re-pointed at another
    release with a forged record), a registered one changed in place, an injected-scanner scan,
    or an attestation whose scanned bytes differ from the release. Misuse guard, not a security
    boundary: code reaching m14_publish_scan's private seal and registry can still forge one.
    """
    return ecm.promote(state, publish_scan.require_scan_attestation(scanned))


def check_engine_bounds(manifest: ecm.ContentManifest,
                        runtime_version: ecm.EngineVersion) -> dict[str, Any]:
    """ENGINE-BOUND: min/max Engine version bounds of a signed MATCH3-CONTENT-V1 manifest.

    Not to be confused with the legacy ``legacy_check_engine_schema_min`` (old name
    ``check_engine_compatibility``), which reads an integer from the legacy JSON prototype.
    """
    _require(isinstance(manifest, ecm.ContentManifest), "manifest must be a ContentManifest")
    _require(isinstance(runtime_version, ecm.EngineVersion),
             "runtime_version must be an EngineVersion")
    compatible = manifest.min_engine.key() <= runtime_version.key() <= manifest.max_engine.key()
    return {
        "status": "ENGINE_COMPAT_CHECK",
        "gameId": manifest.game_id,
        "releaseId": manifest.release_id,
        "minEngine": str(manifest.min_engine),
        "maxEngine": str(manifest.max_engine),
        "runtimeEngine": str(runtime_version),
        "compatibilityStatus": "COMPATIBLE" if compatible else "INCOMPATIBLE",
        "engineContractSha": ecm.ENGINE_CONTENT_CONTRACT_SHA,
        "engineCertification": ENGINE_CERTIFICATION_STATUS,
    }


def _release_info(release: ecm.VerifiedRelease | None) -> dict[str, Any] | None:
    if release is None:
        return None
    return {"releaseId": release.manifest.release_id, "sequence": release.manifest.sequence,
            "signedEnvelopeDigest": release.signed_envelope_digest}


@dataclass(frozen=True)
class ClaimLedger:
    """Player claim IDs held by the client outside content state (Factory-side invariant).

    The Engine release planner has no claim state; this ledger is threaded through every
    content transition of ``replay_engine_staging`` and compared with the original after
    each step, so a transition that drops, adds or rewrites a claim fails the replay closed.
    """
    claim_ids: tuple[str, ...]
    digest: str


def claim_ledger(claim_ids: list[str]) -> ClaimLedger:
    _require(isinstance(claim_ids, list) and all(isinstance(c, str) and _CLAIM_ID.match(c)
                                                 for c in claim_ids)
             and len(set(claim_ids)) == len(claim_ids), "claim_ids must be unique safe tokens")
    ordered = tuple(sorted(claim_ids))
    return ClaimLedger(ordered, _sha256_bytes("\n".join(ordered).encode("ascii")))


def _require_claims_intact(original: ClaimLedger, current: ClaimLedger, step: str) -> None:
    if (not isinstance(current, ClaimLedger) or current != original
            or claim_ledger(list(current.claim_ids)).digest != original.digest):
        raise ValueError(f"claims changed during content replay at step {step}")


def _update_step(state: ecm.ReleaseState, claims: ClaimLedger,
                 scanned: publish_scan.ScannedRelease) -> tuple[ecm.ActivationPlan, ClaimLedger]:
    """Promote one scanned release. Content activation never touches player claims."""
    return factory_promote(state, scanned), claims


def _rollback_step(state: ecm.ReleaseState, claims: ClaimLedger, release_id: str
                   ) -> tuple[ecm.ActivationPlan, ClaimLedger]:
    """Restore last-known-good content. Claims earned on the rolled-back release are kept."""
    return ecm.recover_from_invalid_active(state, release_id), claims


def replay_engine_staging(game_id: str, platform: int, channel: int,
                          trusted_keys: list[ecm.PublicSigningKey],
                          engine: ecm.EngineVersion, now: int,
                          starter: tuple[bytes, bytes, dict[str, bytes]],
                          updates: list[tuple[bytes, bytes, dict[str, bytes]]],
                          claim_ids: list[str],
                          rollback_release_id: str | None = None, *,
                          scanner: Any = None) -> dict[str, Any]:
    """Replay offline starter -> updates -> optional rollback for one partition.

    A rejected update never changes the release state (last-known-good stays active). The
    claim ledger is passed through every transition and compared with the original after
    each step (``claimsDigest`` per step); any change raises ValueError.
    Raises ContentManifestError when the starter itself cannot be verified.
    """
    require_staging_channel(channel)
    original_claims = claim_ledger(claim_ids)
    _require(isinstance(updates, list), "updates must be a list")
    claims = original_claims
    state = ecm.ReleaseState(game_id, platform, channel)
    starter_release = ecm.offline_bootstrap_select(state, starter, trusted_keys, engine, now)
    bundles: list[dict[str, Any]] = []
    steps: list[dict[str, Any]] = [{"step": "offline_starter", "result": "VERIFIED",
                                    **_release_info(starter_release),
                                    "claimsDigest": claims.digest}]
    for index, (canonical, signature, files) in enumerate(updates):
        step: dict[str, Any] = {"step": f"update_{index + 1}"}
        records: list[dict[str, Any]] = []
        try:
            scanned = stage_release(canonical, signature, files, trusted_keys, game_id,
                                    platform, channel, engine, now, scan_records=records,
                                    scanner=scanner)
            plan, claims = _update_step(state, claims, scanned)
        except ecm.ContentManifestError as exc:
            step.update(result="REJECTED", code=exc.code)
        else:
            state = plan.result
            step.update(result=plan.status_key, applied=plan.applied,
                        **_release_info(scanned.release))
        _require_claims_intact(original_claims, claims, step["step"])
        step["claimsDigest"] = claims.digest
        steps.append(step)
        if records:
            bundle = {"step": step["step"], **records[0], "stepResult": step["result"]}
            if step["result"] == "REJECTED":
                # Final outcome: a refused step never reads clean, whatever the scan said.
                bundle.update(clean=False, rejectedCode=step.get("code"))
        else:
            bundle = {"step": step["step"], "clean": False, "exitCode": None,
                      "reason": "NOT_SCANNED_REJECTED_BEFORE_SCAN",
                      "rejectedCode": step.get("code"), "stepResult": step["result"]}
        bundles.append(bundle)
    if rollback_release_id is not None:
        step = {"step": "rollback"}
        try:
            plan, claims = _rollback_step(state, claims, rollback_release_id)
        except ecm.ContentManifestError as exc:
            step.update(result="REJECTED", code=exc.code)
        else:
            state = plan.result
            step.update(result=plan.status_key, applied=plan.applied)
        _require_claims_intact(original_claims, claims, "rollback")
        step["claimsDigest"] = claims.digest
        steps.append(step)
    offline = ecm.select_offline(state, starter_release)
    staged_steps = {s["step"] for s in steps if s["result"] != "REJECTED"}
    staged = [b for b in bundles if b["step"] in staged_steps]
    injected = scanner is not None
    return {
        "status": "ENGINE_STAGING_REPLAYED",
        "gameId": game_id,
        "platform": platform,
        "channel": channel,
        "runtimeEngine": str(engine),
        "steps": steps,
        "active": _release_info(state.active),
        "previousValid": _release_info(state.previous_valid),
        "highestSequence": state.highest_sequence,
        "offlineSelection": _release_info(offline),
        "claimsPreserved": list(claims.claim_ids),
        "claimsDigest": claims.digest,
        "scanStatus": {
            "taskId": "LFX-M14-005",
            "scannerInjected": injected,
            "scannerVersion": None if injected else publish_scan.rbs.SCANNER_VERSION,
            "scannerSourceSha256": None if injected else publish_scan.SCANNER_SOURCE_SHA256,
            "bundles": bundles,
            "stagedBundleCount": len(staged),
            # None (not all([]) == True) when no bundle was staged.
            "stagedBundlesAllAffirmedClean": (all(b["clean"] is True for b in staged)
                                              if staged else None),
            "offlineStarter": "NOT_SCANNED_ENGINE_PACKAGED_STARTER",
            "notVerified": ["REAL_APK_AAB_IPA_SCAN", "UNITYFS_DECOMPRESSION", "CDN_R2_PUBLISH",
                            "REDACTED_DRIVE_EVIDENCE", "INDEPENDENT_QA"],
        },
        "engineContractSha": ecm.ENGINE_CONTENT_CONTRACT_SHA,
        "engineCertification": ENGINE_CERTIFICATION_STATUS,
        "notVerified": list(ENGINE_BOUND_NOT_VERIFIED),
        "productionAuthorized": False,
        "officialMilestonePass": False,
    }
