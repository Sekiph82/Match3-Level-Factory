"""LFX-M10-009: offline R2 wrong-level emergency-response drill (Development/FamilyTest only).

A deterministic, offline rehearsal of the incident "R2 serves the wrong object for a level".
It uses the Factory's Engine mirror (``engine_content_manifest``, Engine pin
``ecm.ENGINE_CONTENT_CONTRACT_SHA``) for every client-side decision and the LFX-M14-002 writer
(``m14_manifest_writer.sign``) for every signed manifest. This module has no file, path,
environment, network or key code: the signer is an in-memory object the caller already holds
(in this task only the tests build one, from RSA keys generated at test runtime in memory).
The Release channel is refused; the drill runs on Development or FamilyTest.

Drill sequence (``run_drill``):

1. Stage. A correctly signed release (r2) serves a known-bad level object: the stale draft of
   a level, below its canonical certified level version. Its signature verifies; signing does
   not catch a wrong object.
2. Detect. DETECTION RULE (``detect_wrong_levels``): every ``levels/level_NNNN.json`` served
   by a verified release must be byte-identical to the canonical certified version recorded
   for level NNNN in the drill's canonical level registry (``canonical_registry``; synthetic
   drill fixtures built by ``run_drill``, not the certified production registry): strict
   JSON, ``gameId`` = the release's game, ``levelId`` = NNNN, ``levelVersion`` = the canonical
   version and sha256 = the canonical sha256. Each deviation is one finding with a stable rule
   code (LEVEL_JSON_UNPARSEABLE -> CRASH_ON_OPEN, otherwise BAD_HASH).
3. Disable. ``plan_disable`` turns the findings into the owner-referenced M09-009 proposal
   (``disabled_levels.propose_disabled_levels``; the owner reference stays UNVERIFIED), then
   ``disable_release_spec`` builds ONE release that both stops serving the bad object and
   carries ``MetaCommand(game, receipt, META_DISABLED_LEVEL, "level.N", False)``: payload and
   disable are signed together under one sequence, so no client sees one without the other.
4. Fall back. A cached client recovers through ``ecm.recover_from_invalid_active`` and
   ``ecm.offline_bootstrap_select``; an online client promotes the disable release and the
   Engine-mirrored ``evaluate_level`` reports the level disabled with only playable neighbours,
   no reward and no forged completion.
5. Re-enable. ``reenable_release_spec`` serves the canonical level bytes again under a higher
   sequence with an explicit ``enable=True`` command.
6. Invariants. Factory/drill checks (``plan_disable``, ``reenable_release_spec``; the Engine
   client would accept such a release if it were signed): a second disable of an
   already-disabled level is refused (DOUBLE_DISABLE_REFUSED) and a re-enable below the
   canonical level version is refused (LEVEL_VERSION_BELOW_CANONICAL). Enforced by the Engine
   mirror (``ecm.promote``): a stale disable replayed after re-enable is refused
   (DOWNGRADE_OR_SEQUENCE_REUSE_REFUSED) and replaying the active release is a no-op.

Scope: releases are signed with ``m14_manifest_writer.sign`` and staged with
``ecm.verify_complete``/``ecm.promote`` directly; the drill does NOT go through the LFX-M14-005
publish scan, ``m14_ota_replay.stage_release`` or ``m14_ota_replay.factory_promote``. The
``evaluate_level``, ``is_level_disabled`` and ``meta_policy_allows`` mirrors are hand-written
from the Engine sources and are not pinned by a parity test.

``run_drill`` returns the structured incident receipt (timeline, versions, hashes, decision).
It is deterministic for a given signing key; with another key (e.g. a new runtime test key)
only the signature-bound ``signedEnvelopeDigest`` values change.
NOT_VERIFIED: a real incident, the Drive incident report, any R2/CDN write or delete, the Engine
(Unity) consuming a Factory-signed disable manifest, ENG-M24 certification, production keys
(LFX-M14-006), owner approval and independent QA.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping

import engine_content_manifest as ecm
import m14_manifest_writer as writer
from disabled_levels import propose_disabled_levels
from emergency_gate import propose_emergency_gate

TASK_ID = "LFX-M10-009"
DRILL_VERSION = "lfx.m10_009.emergency_drill.v1"
DRILL_CHANNELS = writer.WRITABLE_CHANNELS
WORLD_ID = "world.drill"
CHAPTER_ID = "chapter.drill"
MAX_LEVEL_ID = 1_000_000
MAX_NEIGHBORS = 64
_LEVEL_PATH = r"levels/level_([0-9]{4,7})\.json"
DETECTION_RULE = (
    "A verified release's levels/level_NNNN.json must be byte-identical to the canonical "
    "version of level NNNN in the drill's synthetic canonical level registry: strict JSON, "
    "gameId equals the release game, levelId equals NNNN, levelVersion equals the canonical "
    "version and sha256 equals the canonical sha256.")
NOT_VERIFIED = (
    "REAL_INCIDENT", "DRIVE_INCIDENT_REPORT", "R2_CDN_WRITE_OR_DELETE",
    "ENGINE_UNITY_CONSUMES_FACTORY_SIGNED_DISABLE", "ENG_M24_CERTIFICATION",
    "PRODUCTION_KEY_CUSTODY_LFX_M14_006", "OWNER_APPROVAL", "INDEPENDENT_QA")


def _fail(code: str, detail: str = "") -> None:
    raise ecm.ContentManifestError(code, detail)


def _require_int(value: Any, low: int, high: int, code: str) -> int:
    if type(value) is not int or not low <= value <= high:
        _fail(code, repr(value))
    return value


def _require_channel(channel: Any) -> int:
    if type(channel) is not int or channel not in DRILL_CHANNELS:
        _fail("DRILL_CHANNEL_REFUSED", "drill runs on Development/FamilyTest only")
    return channel


def _require_sealed(release: Any) -> ecm.VerifiedRelease:
    if not ecm.is_sealed_release(release):
        _fail("UNVERIFIED_RELEASE_REFUSED")
    return release


# ---------------------------------------------------------------- level identity
def level_path(level_id: int) -> str:
    _require_int(level_id, 1, MAX_LEVEL_ID, "DRILL_LEVEL_ID_INVALID")
    return f"levels/level_{level_id:04d}.json"


def level_id_of_path(path: Any) -> int | None:
    """The level id of a level file path, or None (exact round trip with level_path only)."""
    if not isinstance(path, str):
        return None
    match = re.fullmatch(_LEVEL_PATH, path)
    if match is None:
        return None
    level_id = int(match.group(1))
    if not 1 <= level_id <= MAX_LEVEL_ID or level_path(level_id) != path:
        return None
    return level_id


def neutral_id(level_id: int) -> str:
    """Engine RemoteDisabledLevelPlanner neutral id: "level." + levelId."""
    _require_int(level_id, 1, MAX_LEVEL_ID, "DRILL_LEVEL_ID_INVALID")
    return f"level.{level_id}"


def level_document(game_id: str, level_id: int, version: int, moves: int) -> bytes:
    """Deterministic drill level bytes (synthetic drill content, not a production level)."""
    if game_id not in ecm.GAME_IDS:
        _fail("DRILL_GAME_UNKNOWN", repr(game_id))
    _require_int(level_id, 1, MAX_LEVEL_ID, "DRILL_LEVEL_ID_INVALID")
    _require_int(version, 1, 1_000_000, "DRILL_LEVEL_VERSION_INVALID")
    _require_int(moves, 0, 999, "DRILL_LEVEL_MOVES_INVALID")
    doc = {"schemaVersion": 1, "gameId": game_id, "levelId": level_id, "levelVersion": version,
           "moves": moves, "board": ["AABBC", "CABBA", "BCCAA", "ABCAB", "CCABA"]}
    return json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("ascii")


@dataclass(frozen=True)
class CanonicalLevel:
    level_id: int
    version: int
    sha256: str


def canonical_registry(game_id: str, certified: Mapping[int, bytes]
                       ) -> Mapping[int, CanonicalLevel]:
    """Canonical certified level versions (level id -> version, sha256), read-only."""
    if game_id not in ecm.GAME_IDS:
        _fail("DRILL_GAME_UNKNOWN", repr(game_id))
    if not isinstance(certified, Mapping) or not certified:
        _fail("CANONICAL_REGISTRY_EMPTY")
    registry: dict[int, CanonicalLevel] = {}
    for level_id, data in sorted(certified.items()):
        _require_int(level_id, 1, MAX_LEVEL_ID, "DRILL_LEVEL_ID_INVALID")
        if not isinstance(data, (bytes, bytearray)):
            _fail("CANONICAL_LEVEL_INVALID", str(level_id))
        try:
            doc = writer.loads_strict_payload(bytes(data))
        except (ValueError, RecursionError):
            _fail("CANONICAL_LEVEL_INVALID", str(level_id))
        if (not isinstance(doc, dict) or doc.get("gameId") != game_id
                or type(doc.get("levelId")) is not int or doc["levelId"] != level_id
                or type(doc.get("levelVersion")) is not int or doc["levelVersion"] < 1):
            _fail("CANONICAL_LEVEL_INVALID", str(level_id))
        registry[level_id] = CanonicalLevel(level_id, doc["levelVersion"],
                                            hashlib.sha256(bytes(data)).hexdigest())
    return MappingProxyType(registry)


# ---------------------------------------------------------------- detection
@dataclass(frozen=True)
class Finding:
    level_id: int
    path: str
    rule: str
    reason: str
    served_version: int | None
    served_sha256: str
    canonical_version: int | None
    canonical_sha256: str | None


def _payload(release: ecm.VerifiedRelease, files: Mapping[str, bytes]) -> dict[str, bytes]:
    """The release's own payload bytes (each must match its signed entry)."""
    if not isinstance(files, Mapping):
        _fail("DRILL_PAYLOAD_NOT_RELEASE_BYTES")
    out = {}
    for entry in release.manifest.entries:
        data = files.get(entry.path)
        if (not isinstance(data, (bytes, bytearray))
                or not ecm.matches(bytes(data), entry.length, entry.sha256)):
            _fail("DRILL_PAYLOAD_NOT_RELEASE_BYTES", entry.path)
        out[entry.path] = bytes(data)
    if set(files) != set(out):
        _fail("DRILL_PAYLOAD_NOT_RELEASE_BYTES", "extra files")
    return out


def detect_wrong_levels(release: ecm.VerifiedRelease, files: Mapping[str, bytes],
                        registry: Mapping[int, CanonicalLevel]) -> tuple[Finding, ...]:
    """Apply DETECTION_RULE to every level file the verified release serves."""
    release = _require_sealed(release)
    payload = _payload(release, files)
    game = release.manifest.game_id
    findings = []
    for path in sorted(payload):
        level_id = level_id_of_path(path)
        if level_id is None:
            continue
        data = payload[path]
        served_sha = hashlib.sha256(data).hexdigest()
        canon = registry.get(level_id)
        canon_version = canon.version if canon is not None else None
        canon_sha = canon.sha256 if canon is not None else None
        try:
            doc = writer.loads_strict_payload(data)
        except (ValueError, RecursionError):
            findings.append(Finding(level_id, path, "LEVEL_JSON_UNPARSEABLE", "CRASH_ON_OPEN",
                                    None, served_sha, canon_version, canon_sha))
            continue
        version = doc.get("levelVersion") if isinstance(doc, dict) else None
        version = version if type(version) is int else None
        rule = None
        if canon is None:
            rule = "LEVEL_NOT_IN_CANONICAL_REGISTRY"
        elif (not isinstance(doc, dict) or doc.get("gameId") != game
              or type(doc.get("levelId")) is not int or doc["levelId"] != level_id):
            rule = "LEVEL_IDENTITY_MISMATCH"
        elif version is None or version < canon.version:
            rule = "LEVEL_VERSION_BELOW_CANONICAL"
        elif version != canon.version or served_sha != canon.sha256:
            rule = "LEVEL_NOT_CANONICAL_BYTES"
        if rule is not None:
            findings.append(Finding(level_id, path, rule, "BAD_HASH", version, served_sha,
                                    canon_version, canon_sha))
    return tuple(findings)


# ---------------------------------------------------------------- Engine-mirrored client view
def is_level_disabled(manifest: ecm.ContentManifest, level_id: int) -> bool:
    """Mirror of RemoteDisabledLevelPlanner.IsDisabled (Engine 74202f5)."""
    target = neutral_id(level_id)
    return any(m.kind == ecm.META_DISABLED_LEVEL and m.neutral_id == target and not m.enable
               for m in manifest.meta_commands)


@dataclass(frozen=True)
class LevelPresentation:
    level_id: int
    disabled: bool
    reason_key: str | None
    playable_neighbor_ids: tuple[int, ...]
    can_grant_reward: bool = False
    can_forge_completed_state: bool = False


def evaluate_level(game_id: str, release: ecm.VerifiedRelease, level_id: int,
                   authoritative_unlocked_neighbors: Iterable[int]) -> LevelPresentation:
    """Mirror of RemoteDisabledLevelPlanner.Evaluate: UI-only, never grants or completes."""
    release = _require_sealed(release)
    if game_id != release.manifest.game_id:
        _fail("FOREIGN_DISABLED_LEVEL_MANIFEST")
    _require_int(level_id, 1, MAX_LEVEL_ID, "DRILL_LEVEL_ID_INVALID")
    if authoritative_unlocked_neighbors is None:
        _fail("UNTRUSTED_NEIGHBOR_CANDIDATES")
    neighbors = []
    for n in authoritative_unlocked_neighbors:
        neighbors.append(n)
        if len(neighbors) > MAX_NEIGHBORS:
            break
    if (len(neighbors) > MAX_NEIGHBORS
            or any(type(n) is not int or not 1 <= n <= MAX_LEVEL_ID or n == level_id
                   for n in neighbors)
            or len(set(neighbors)) != len(neighbors)):
        _fail("UNTRUSTED_NEIGHBOR_CANDIDATES")
    disabled = is_level_disabled(release.manifest, level_id)
    return LevelPresentation(level_id, disabled, "level.remote_disabled" if disabled else None,
                             tuple(n for n in neighbors
                                   if not is_level_disabled(release.manifest, n)))


def meta_policy_allows(game_id: str, command: ecm.MetaCommand, release: ecm.VerifiedRelease,
                       *, age_eligible: bool, commerce_approved: bool) -> bool:
    """Mirror of RemoteMetaPolicy.Allow (Engine 74202f5); refuses unsigned/unbound commands."""
    release = _require_sealed(release)
    if (not isinstance(command, ecm.MetaCommand) or game_id != command.game_id
            or release.manifest.game_id != game_id or command not in release.manifest.meta_commands):
        _fail("META_UNSIGNED_UNBOUND_OR_CROSS_TITLE")
    if command.kind == ecm.META_OFFER:
        return game_id != "Wonder_Pop" and age_eligible and commerce_approved
    if command.kind == ecm.META_EVENT:
        return game_id != "Wonder_Pop" or age_eligible
    return True


# ---------------------------------------------------------------- disable / re-enable planning
def plan_disable(active: ecm.VerifiedRelease, findings: Iterable[Finding],
                 target_level_ids: Iterable[int], owner_review_reference: str
                 ) -> dict[str, Any]:
    """Owner-referenced disable proposal; every target must be a detected, enabled level."""
    active = _require_sealed(active)
    findings = tuple(findings)
    targets = tuple(target_level_ids)
    if (not findings or not targets or any(not isinstance(f, Finding) for f in findings)
            or any(type(t) is not int for t in targets) or len(set(targets)) != len(targets)):
        _fail("DISABLE_REQUEST_INVALID")
    detected = {f.level_id: f for f in findings}
    if any(t not in detected for t in targets):
        _fail("DISABLE_TARGET_NOT_DETECTED", repr(sorted(set(targets) - set(detected))))
    if set(detected) - set(targets):
        _fail("DISABLE_INCOMPLETE", repr(sorted(set(detected) - set(targets))))
    if any(is_level_disabled(active.manifest, t) for t in targets):
        _fail("DOUBLE_DISABLE_REFUSED")
    return propose_disabled_levels(
        game_id=active.manifest.game_id, manifest_sha256=active.signed_envelope_digest,
        affected=[{"worldId": WORLD_ID, "chapterId": CHAPTER_ID, "levelId": neutral_id(t),
                   "reason": detected[t].reason} for t in sorted(targets)],
        owner_review_reference=owner_review_reference)


def _receipt_id(action: str, level_id: int, sequence: int) -> str:
    return f"lfx-m10-009.{action}.level.{level_id}.s{sequence}"


def _spec(base: ecm.ContentManifest, files: Mapping[str, tuple[int, bytes]],
          meta: Iterable[ecm.MetaCommand], release_id: str, sequence: int, key_id: str,
          issued_at: int, expires_at: int) -> writer.ReleaseSpec:
    _require_channel(base.channel)
    if type(sequence) is not int or sequence <= base.sequence:
        _fail("DRILL_SEQUENCE_NOT_MONOTONIC")
    return writer.ReleaseSpec(base.game_id, base.platform, base.channel, release_id, sequence,
                              key_id, base.min_engine, base.max_engine, issued_at, expires_at,
                              MappingProxyType(dict(files)), tuple(meta))


def disable_release_spec(staged: ecm.VerifiedRelease, staged_files: Mapping[str, bytes],
                         findings: Iterable[Finding], proposal: Mapping[str, Any], *,
                         release_id: str, sequence: int, key_id: str, issued_at: int,
                         expires_at: int) -> writer.ReleaseSpec:
    """ONE release: stop serving every proposed bad object AND disable it (atomic)."""
    staged = _require_sealed(staged)
    payload = _payload(staged, staged_files)
    findings = tuple(findings)
    if (not isinstance(proposal, Mapping)
            or proposal.get("resultStatus") != "DISABLED_LEVEL_PROPOSAL_ONLY"
            or proposal.get("gameId") != staged.manifest.game_id
            or proposal.get("pinnedManifestSha256") != staged.signed_envelope_digest):
        _fail("DISABLE_PROPOSAL_NOT_FOR_STAGED_RELEASE")
    proposed = [item.get("levelId") for item in proposal.get("disabledLevels", ())]
    by_neutral = {neutral_id(f.level_id): f for f in findings if isinstance(f, Finding)}
    if not proposed or sorted(proposed) != sorted(by_neutral):
        _fail("DISABLE_PROPOSAL_FINDINGS_MISMATCH")
    bad_paths = {f.path for f in by_neutral.values()}
    kinds = {e.path: e.kind for e in staged.manifest.entries}
    files = {p: (kinds[p], data) for p, data in payload.items() if p not in bad_paths}
    targets = {f.level_id for f in by_neutral.values()}
    meta = [m for m in staged.manifest.meta_commands
            if not (m.kind == ecm.META_DISABLED_LEVEL
                    and m.neutral_id in {neutral_id(t) for t in targets})]
    meta += [ecm.MetaCommand(staged.manifest.game_id, _receipt_id("disable", t, sequence),
                             ecm.META_DISABLED_LEVEL, neutral_id(t), False)
             for t in sorted(targets)]
    return _spec(staged.manifest, files, meta, release_id, sequence, key_id, issued_at,
                 expires_at)


def reenable_release_spec(disabled: ecm.VerifiedRelease, disabled_files: Mapping[str, bytes],
                          registry: Mapping[int, CanonicalLevel],
                          canonical_levels: Mapping[int, bytes], *, release_id: str,
                          sequence: int, key_id: str, issued_at: int, expires_at: int
                          ) -> writer.ReleaseSpec:
    """Serve the canonical certified level bytes again and explicitly re-enable the level."""
    disabled = _require_sealed(disabled)
    payload = _payload(disabled, disabled_files)
    if not isinstance(canonical_levels, Mapping) or not canonical_levels:
        _fail("REENABLE_REQUEST_INVALID")
    game = disabled.manifest.game_id
    kinds = {e.path: e.kind for e in disabled.manifest.entries}
    files = {p: (kinds[p], data) for p, data in payload.items()}
    targets = sorted(canonical_levels)
    for level_id in targets:
        _require_int(level_id, 1, MAX_LEVEL_ID, "DRILL_LEVEL_ID_INVALID")
        if not is_level_disabled(disabled.manifest, level_id):
            _fail("REENABLE_TARGET_NOT_DISABLED", str(level_id))
        canon = registry.get(level_id)
        data = canonical_levels[level_id]
        if canon is None or not isinstance(data, (bytes, bytearray)):
            _fail("REENABLE_NOT_CANONICAL_BYTES", str(level_id))
        data = bytes(data)
        try:
            doc = writer.loads_strict_payload(data)
        except (ValueError, RecursionError):
            _fail("REENABLE_NOT_CANONICAL_BYTES", str(level_id))
        version = doc.get("levelVersion") if isinstance(doc, dict) else None
        if type(version) is not int or version < canon.version:
            _fail("LEVEL_VERSION_BELOW_CANONICAL", str(level_id))
        if version != canon.version or hashlib.sha256(data).hexdigest() != canon.sha256:
            _fail("REENABLE_NOT_CANONICAL_BYTES", str(level_id))
        files[level_path(level_id)] = (ecm.KIND_JSON, data)
    neutrals = {neutral_id(t) for t in targets}
    meta = [m for m in disabled.manifest.meta_commands
            if not (m.kind == ecm.META_DISABLED_LEVEL and m.neutral_id in neutrals)]
    meta += [ecm.MetaCommand(game, _receipt_id("reenable", t, sequence),
                             ecm.META_DISABLED_LEVEL, neutral_id(t), True) for t in targets]
    return _spec(disabled.manifest, files, meta, release_id, sequence, key_id, issued_at,
                 expires_at)


def verify_disable_effective(release: ecm.VerifiedRelease, files: Mapping[str, bytes],
                             findings: Iterable[Finding]) -> None:
    """Every detected level is disabled and its bad object is no longer served."""
    release = _require_sealed(release)
    payload = _payload(release, files)
    findings = tuple(findings)
    if not findings:
        _fail("DISABLE_DOES_NOT_COVER_DETECTED_LEVEL", "no findings")
    for f in findings:
        if f.path in payload or not is_level_disabled(release.manifest, f.level_id):
            _fail("DISABLE_DOES_NOT_COVER_DETECTED_LEVEL", str(f.level_id))


def verify_reenable_effective(release: ecm.VerifiedRelease, files: Mapping[str, bytes],
                              registry: Mapping[int, CanonicalLevel],
                              level_ids: Iterable[int]) -> None:
    """Every re-enabled level is enabled and serves its canonical bytes; nothing is detected."""
    release = _require_sealed(release)
    payload = _payload(release, files)
    if detect_wrong_levels(release, payload, registry):
        _fail("REENABLE_RELEASE_STILL_SERVES_WRONG_LEVEL")
    for level_id in level_ids:
        if (is_level_disabled(release.manifest, level_id)
                or level_path(level_id) not in payload):
            _fail("REENABLE_NOT_EFFECTIVE", str(level_id))


# ---------------------------------------------------------------- the drill
def _release_hashes(canonical: bytes, signature: bytes) -> dict[str, Any]:
    m = ecm.parse_canonical(canonical)
    return {"releaseId": m.release_id, "sequence": m.sequence, "keyId": m.key_id,
            "canonicalSha256": hashlib.sha256(canonical).hexdigest(),
            "signedEnvelopeDigest": ecm.sha256_hex(canonical + signature),
            "disabledLevelIds": sorted(int(c.neutral_id.split(".", 1)[1])
                                       for c in m.meta_commands
                                       if c.kind == ecm.META_DISABLED_LEVEL and not c.enable),
            "enabledLevelIds": sorted(int(c.neutral_id.split(".", 1)[1])
                                      for c in m.meta_commands
                                      if c.kind == ecm.META_DISABLED_LEVEL and c.enable)}


def _refusal(action: Callable[..., Any], *args: Any, **kwargs: Any) -> str:
    """The stable refusal code of an action the drill requires to be refused."""
    try:
        action(*args, **kwargs)
    except ecm.ContentManifestError as exc:
        return exc.code
    _fail("DRILL_INVARIANT_NOT_REFUSED", getattr(action, "__name__", "action"))
    return ""  # unreachable


def _state_view(state: ecm.ReleaseState) -> dict[str, Any]:
    return {"active": state.active.manifest.release_id if state.active else None,
            "previousValid": (state.previous_valid.manifest.release_id
                              if state.previous_valid else None),
            "highestSequence": state.highest_sequence}


@dataclass(frozen=True)
class DrillOutcome:
    receipt: Mapping[str, Any]
    releases: Mapping[str, tuple[bytes, bytes, Mapping[str, bytes]]]
    registry: Mapping[int, CanonicalLevel]
    findings: tuple[Finding, ...]


def run_drill(game_id: str, platform: int, channel: int, signer: writer.InMemorySigner,
              trusted_keys: Iterable[ecm.PublicSigningKey], *, engine: ecm.EngineVersion,
              now: int, owner_review_reference: str, bad_level_id: int = 4) -> DrillOutcome:
    """Run steps 1-6 offline and return the incident receipt plus the signed releases."""
    _require_channel(channel)
    if game_id not in ecm.GAME_IDS:
        _fail("DRILL_GAME_UNKNOWN", repr(game_id))
    _require_int(now, 4 * 3600, 2 ** 62, "DRILL_CLOCK_INVALID")
    _require_int(bad_level_id, 2, 999, "DRILL_LEVEL_ID_INVALID")
    keys = tuple(trusted_keys)
    key_id = signer.key_id
    expires = now + 30 * 86400
    base_ids = [i for i in range(1, bad_level_id)]
    certified = {i: level_document(game_id, i, 1, 20 + i) for i in base_ids}
    certified[bad_level_id] = level_document(game_id, bad_level_id, 2, 24)  # canonical v2
    stale_draft = level_document(game_id, bad_level_id, 1, 0)  # wrong object served by R2
    registry = canonical_registry(game_id, certified)
    prefix = f"{game_id.lower()}-c{channel}-p{platform}-m10drill"
    releases: dict[str, tuple[bytes, bytes, Mapping[str, bytes]]] = {}
    timeline: list[dict[str, Any]] = []

    def issue(spec: writer.ReleaseSpec) -> tuple[ecm.VerifiedRelease, dict[str, bytes]]:
        canonical, signature = writer.sign(spec, signer, trusted_keys=keys)
        files = {p: bytes(item[1]) for p, item in spec.files.items()}
        manifest = ecm.parse_canonical(canonical)
        verified = ecm.verify_complete(manifest, signature, keys, game_id, platform, channel,
                                       engine, now, files)
        releases[manifest.release_id] = (canonical, signature, MappingProxyType(dict(files)))
        return verified, files

    def log(step: int, name: str, at: int, **detail: Any) -> None:
        timeline.append({"step": step, "event": name, "at": at, **detail})

    # Baseline r1: levels below the incident level, all canonical (also the packaged starter).
    r1_spec = writer.ReleaseSpec(
        game_id, platform, channel, f"{prefix}-r1", 1, key_id, engine, engine, now - 4 * 3600,
        expires, {level_path(i): (ecm.KIND_JSON, certified[i]) for i in base_ids})
    r1, r1_files = issue(r1_spec)
    starter = releases[r1.manifest.release_id]
    client_online = ecm.promote(ecm.ReleaseState(game_id, platform, channel), r1).result
    client_cached = client_online
    log(0, "BASELINE_ACTIVE", now - 4 * 3600, releaseId=r1.manifest.release_id,
        findings=len(detect_wrong_levels(r1, r1_files, registry)))

    # 1. Stage the known-bad level: r2 adds the incident level but serves the stale draft.
    r2_files_in = {level_path(i): (ecm.KIND_JSON, certified[i]) for i in base_ids}
    r2_files_in[level_path(bad_level_id)] = (ecm.KIND_JSON, stale_draft)
    r2, r2_files = issue(writer.ReleaseSpec(
        game_id, platform, channel, f"{prefix}-r2", 2, key_id, engine, engine,
        now - 3 * 3600, expires, r2_files_in))
    client_online = ecm.promote(client_online, r2).result
    client_cached = ecm.promote(client_cached, r2).result
    log(1, "KNOWN_BAD_LEVEL_STAGED", now - 3 * 3600, releaseId=r2.manifest.release_id,
        signatureVerified=True, clientsWithBadActive=2)

    # 2. Detect.
    findings = detect_wrong_levels(r2, r2_files, registry)
    if [f.level_id for f in findings] != [bad_level_id]:
        _fail("DRILL_DETECTION_FAILED")
    log(2, "WRONG_LEVEL_DETECTED", now - 3 * 3600 + 600, releaseId=r2.manifest.release_id,
        levelId=bad_level_id, rule=findings[0].rule, reason=findings[0].reason)

    # 3. Disable: owner-referenced proposal + one signed release (payload + META_DISABLED_LEVEL).
    proposal = plan_disable(r2, findings, (bad_level_id,), owner_review_reference)
    r3_spec = disable_release_spec(r2, r2_files, findings, proposal,
                                   release_id=f"{prefix}-r3", sequence=3, key_id=key_id,
                                   issued_at=now - 2 * 3600, expires_at=expires)
    r3, r3_files = issue(r3_spec)
    verify_disable_effective(r3, r3_files, findings)
    r3_again = writer.sign(r3_spec, signer, trusted_keys=keys)
    disable_deterministic = r3_again == releases[r3.manifest.release_id][:2]
    log(3, "SIGNED_DISABLE_ISSUED", now - 2 * 3600, releaseId=r3.manifest.release_id,
        metaKind="META_DISABLED_LEVEL", neutralId=neutral_id(bad_level_id),
        atomicPayloadAndDisable=True, reissueByteIdentical=disable_deterministic)

    # 4. Fall back.
    recovered = ecm.recover_from_invalid_active(client_cached, r2.manifest.release_id)
    cached_choice = ecm.offline_bootstrap_select(recovered.result, starter, keys, engine, now)
    fresh_choice = ecm.offline_bootstrap_select(ecm.ReleaseState(game_id, platform, channel),
                                                starter, keys, engine, now)
    cached_files = releases[cached_choice.manifest.release_id][2]
    fresh_files = releases[fresh_choice.manifest.release_id][2]
    if (detect_wrong_levels(cached_choice, cached_files, registry)
            or detect_wrong_levels(fresh_choice, fresh_files, registry)
            or level_path(bad_level_id) in cached_files):
        _fail("DRILL_FALLBACK_STILL_SERVES_WRONG_LEVEL")
    disable_plan = ecm.promote(client_online, r3)
    client_online = disable_plan.result
    neighbors = (bad_level_id - 1, bad_level_id + 1)
    view = evaluate_level(game_id, client_online.active, bad_level_id, neighbors)
    if not view.disabled or view.can_grant_reward or view.can_forge_completed_state:
        _fail("DRILL_DISABLE_NOT_PRESENTED")
    cached_online = ecm.promote(recovered.result, r3)
    log(4, "CLIENT_FALLBACK", now - 2 * 3600 + 300,
        cachedClient={"recoverStatus": recovered.status_key,
                      "offlineSelected": cached_choice.manifest.release_id,
                      "state": _state_view(recovered.result),
                      "laterPromoteDisable": cached_online.status_key},
        freshInstallOfflineSelected=fresh_choice.manifest.release_id,
        onlineClient={"promoteStatus": disable_plan.status_key,
                      "state": _state_view(client_online),
                      "levelDisabled": view.disabled, "reasonKey": view.reason_key,
                      "playableNeighborIds": list(view.playable_neighbor_ids),
                      "canGrantReward": view.can_grant_reward,
                      "canForgeCompletedState": view.can_forge_completed_state})

    # 5. Re-enable with the canonical level version.
    gate = propose_emergency_gate(
        game_id=game_id, content_kind="LEVEL", content_id=neutral_id(bad_level_id),
        requested_enabled=True,
        reason="Canonical certified level version restored after wrong-level drill",
        current_manifest_sha256=r3.signed_envelope_digest,
        owner_review_reference=owner_review_reference)
    r4_spec = reenable_release_spec(r3, r3_files, registry,
                                    {bad_level_id: certified[bad_level_id]},
                                    release_id=f"{prefix}-r4", sequence=4, key_id=key_id,
                                    issued_at=now - 3600, expires_at=expires)
    r4, r4_files = issue(r4_spec)
    verify_reenable_effective(r4, r4_files, registry, (bad_level_id,))
    reenable_plan = ecm.promote(client_online, r4)
    client_online = reenable_plan.result
    view_after = evaluate_level(game_id, client_online.active, bad_level_id, neighbors)
    if view_after.disabled:
        _fail("DRILL_REENABLE_NOT_PRESENTED")
    log(5, "CANONICAL_LEVEL_REENABLED", now - 3600, releaseId=r4.manifest.release_id,
        levelVersion=registry[bad_level_id].version, promoteStatus=reenable_plan.status_key,
        levelDisabled=view_after.disabled)

    # 6. Invariants.
    replay = ecm.promote(client_online, r4)
    if replay.applied or replay.status_key != "patch.no_update" or replay.result != client_online:
        _fail("DRILL_REPLAY_NOT_IDEMPOTENT")
    invariants = {
        "doubleDisableRefused": _refusal(plan_disable, r3, findings, (bad_level_id,),
                                         owner_review_reference),
        "reenableBelowCanonicalRefused": _refusal(
            reenable_release_spec, r3, r3_files, registry, {bad_level_id: stale_draft},
            release_id=f"{prefix}-r4x", sequence=5, key_id=key_id, issued_at=now - 3600,
            expires_at=expires),
        "staleDisableReplayRefused": _refusal(ecm.promote, client_online, r3),
        "staleBadReleaseReplayRefused": _refusal(ecm.promote, client_online, r2),
        "activeReplayStatus": replay.status_key,
        "activeReplayApplied": replay.applied,
    }
    log(6, "INVARIANTS_CHECKED", now - 3600 + 300, **invariants)

    receipt = {
        "schemaVersion": 1,
        "taskId": TASK_ID,
        "drillVersion": DRILL_VERSION,
        "writerVersion": writer.WRITER_VERSION,
        "engineContractSha": ecm.ENGINE_CONTENT_CONTRACT_SHA,
        "mode": "OFFLINE_DETERMINISTIC_DRILL",
        "gameId": game_id, "platform": platform, "channel": channel,
        "incident": {"kind": "R2_WRONG_LEVEL_OBJECT", "levelId": bad_level_id,
                     "neutralId": neutral_id(bad_level_id), "detectionRule": DETECTION_RULE,
                     "findingRule": findings[0].rule, "disableReason": findings[0].reason},
        "timeline": timeline,
        "versions": {
            "canonicalLevel": {"levelId": bad_level_id,
                               "levelVersion": registry[bad_level_id].version,
                               "sha256": registry[bad_level_id].sha256},
            "stagedBadLevel": {"levelId": bad_level_id,
                               "levelVersion": findings[0].served_version,
                               "sha256": findings[0].served_sha256},
            "releaseSequences": {rid: ecm.parse_canonical(c).sequence
                                 for rid, (c, _s, _f) in sorted(releases.items())},
        },
        "hashes": {rid: _release_hashes(c, s) for rid, (c, s, _f) in sorted(releases.items())},
        "decision": {
            "action": "DISABLE_THEN_REENABLE_WITH_CANONICAL_VERSION",
            "disableReleaseId": r3.manifest.release_id,
            "reenableReleaseId": r4.manifest.release_id,
            "disableProposalStatus": proposal["resultStatus"],
            "reenableGateStatus": gate["resultStatus"],
            "fallback": "RECOVER_TO_LAST_KNOWN_GOOD_THEN_SIGNED_DISABLE",
        },
        "ownerApproval": {"reference": proposal["ownerReviewReferenceUnverified"],
                          "status": "UNVERIFIED"},
        "playerSaveModified": False,
        "rewardsGranted": False,
        "remoteObjectsWrittenOrDeleted": False,
        "productionKeysStatus": "BLOCKED_LFX_M14_006",
        "releaseChannelWritable": False,
        "notVerified": list(NOT_VERIFIED),
        "productionAuthorized": False,
    }
    return DrillOutcome(MappingProxyType(receipt), MappingProxyType(releases), registry,
                        findings)


def receipt_json(receipt: Mapping[str, Any]) -> str:
    """Deterministic JSON text of an incident receipt."""
    return json.dumps(dict(receipt), sort_keys=True, separators=(",", ":"))
