"""LFX-M13-008: remote-publishing dry run (staging only; Development/FamilyTest).

Rehearses publishing signed content versions end to end through the Factory's real production
path, offline, against an IN-MEMORY REMOTE STAND-IN (``InMemoryRemoteStandIn``). It is not R2,
not a CDN and not a network client; nothing is written to disk, no credential is used and no
key is loaded. The signer is an in-memory object the caller holds (in this task only the tests
build one, from RSA keys generated at test runtime in memory).

Path per version (``publish_dry_run``):

1. ``m14_manifest_writer.sign`` (LFX-M14-002) encodes and signs the MATCH3-CONTENT-V1
   manifest; Release is refused.
2. ``m14_ota_replay.stage_release`` (LFX-M14-003/005) verifies signature, key, compatibility
   and payload hashes, then ``m14_publish_scan.scan_and_attest`` leak-scans the exact
   CONTENT_ZIP bundle and issues a registered clean-scan attestation.
3. ``m14_ota_replay.factory_promote`` refuses anything without that attestation, then applies
   the Engine-mirror planner (``ecm.promote``: no-update / downgrade-or-sequence-reuse refusal).
4. Only an applied promotion is published: the stand-in stores exactly the scanned bundle bytes
   (immutable per version) and moves the partition pointer.
5. Rollback: the operator marks the newest version invalid; ``ecm.recover_from_invalid_active``
   restores the previous valid version and the pointer follows.
6. OTA replay: ``m14_ota_replay.replay_engine_staging`` re-runs the client side from the
   packaged starter over the bundles FETCHED from the stand-in (hash-checked against the publish
   receipt), including the rollback; its final state must equal the publisher's.

Engine contract: offline mirrors only - ``engine_content_manifest`` (MATCH3-CONTENT-V1 signed
manifest, release planner and offline bootstrap) mirrors Engine ``ecm.ENGINE_CONTENT_CONTRACT_SHA``
and ``engine_envelope`` (content-metadata forbidden keys, used by the writer) mirrors Engine
``engine_envelope.ENGINE_CONTRACT_SHA``. ENG-M24 certification and owner production approval
stay BLOCKED; the production configuration is recorded as BLOCKED, never filled in.

Engine fallback gap (recorded, the mirror is NOT changed; Engine-owned fix, see LFX-M10-009):
``promote`` keeps the prior active release as ``previous_valid`` whether or not it is known
good, and after ``recover_from_invalid_active`` the client stays on the restored release until a
version with sequence >= highest_sequence + 1 arrives. The rollback receipt reports both;
``rollbackTargetKnownBad`` only echoes the caller's ``known_bad_release_ids`` (caller-asserted,
nothing here checks it), as ``rollbackTargetKnownBadSource`` says.

Mirror pins vs Engine main: the mirrors pin Engine 74202f5 (content manifest) and 5f5aaac
(envelope) while Engine main was 3ccc1e3 at the LFX-M13-008 independent QA, which saw no drift
in promote, recover, canonical bytes or forbidden keys. The receipt records this as a review-time
observation (``ENGINE_MAIN_AT_QA_REVIEW``), not as a live check.
"""
from __future__ import annotations

import hashlib
import io
import json
import lzma
import zipfile
import zlib
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Iterable, Mapping

import engine_content_manifest as ecm
import engine_envelope
import m14_manifest_writer as writer
import m14_ota_replay as ota
import m14_publish_scan as publish_scan

TASK_ID = "LFX-M13-008"
ENGINE_MAIN_AT_QA_REVIEW = "3ccc1e3af72a6a4e241cb931f67641be57a5e52e"
MIRROR_DRIFT_AT_QA_REVIEW = "NONE_OBSERVED_PROMOTE_RECOVER_CANONICAL_BYTES_FORBIDDEN_KEYS"
DRY_RUN_VERSION = "lfx.m13_008.publish_dry_run.v1"
STAND_IN_KIND = "IN_MEMORY_REMOTE_STAND_IN_NOT_R2_NOT_CDN"
DRY_RUN_CHANNELS = ota.FACTORY_STAGING_CHANNELS
NOT_VERIFIED = (
    "R2_CDN_WRITE", "NETWORK_PUBLISH", "PRODUCTION_CREDENTIALS", "ENG_M24_CERTIFICATION",
    "OWNER_PRODUCTION_APPROVAL", "PRODUCTION_KEY_CUSTODY_LFX_M14_006",
    "ENGINE_UNITY_CONSUMES_FACTORY_PUBLISHED_BUNDLE", "REDACTED_DRIVE_RECEIPTS",
    "INDEPENDENT_QA")
STAGE_CONFIG = MappingProxyType({
    "environment": "STAGING_DRY_RUN",
    "channels": ("DEVELOPMENT", "FAMILY_TEST"),
    "remote": STAND_IN_KIND,
    "signingKeys": "RUNTIME_IN_MEMORY_TEST_KEYS",
    "network": False,
})
PRODUCTION_CONFIG = MappingProxyType({
    "environment": "PRODUCTION",
    "status": "BLOCKED",
    "blockedBy": ("OWNER_PRODUCTION_APPROVAL", "ENG_M24", "LFX_M14_006_PRODUCTION_KEYS"),
    "channels": ("RELEASE",),
    "remote": "NOT_CONFIGURED",
    "signingKeys": "NOT_CONFIGURED",
})


def _fail(code: str, detail: str = "") -> None:
    raise ecm.ContentManifestError(code, detail)


def _require_channel(channel: Any) -> int:
    if type(channel) is not int or channel not in DRY_RUN_CHANNELS:
        _fail("RELEASE_CHANNEL_REFUSED", "dry run publishes Development/FamilyTest only")
    return channel


# ---------------------------------------------------------------- in-memory remote stand-in
@dataclass(frozen=True)
class RemoteObject:
    key: str
    bundle: bytes
    bundle_sha256: str


class InMemoryRemoteStandIn:
    """IN-MEMORY STAND-IN for a remote content store. Not R2, not a CDN, no network or disk.

    Objects are immutable per version key: re-putting identical bytes is a no-op, different
    bytes under an existing key are refused. Each partition has one pointer (the published
    current version). ``fetch`` returns a bundle only when its sha256 matches the hash the
    caller expects (the publish receipt).
    """

    kind = STAND_IN_KIND

    def __init__(self) -> None:
        self._objects: dict[str, RemoteObject] = {}
        self._pointers: dict[tuple[str, int, int], str] = {}
        self.log: list[dict[str, Any]] = []

    @staticmethod
    def object_key(manifest: ecm.ContentManifest) -> str:
        return (f"stand-in/{manifest.game_id}/p{manifest.platform}/c{manifest.channel}/"
                f"s{manifest.sequence:010d}/{manifest.release_id}.content.zip")

    def put(self, key: str, bundle: bytes) -> str:
        if not isinstance(key, str) or not isinstance(bundle, (bytes, bytearray)):
            _fail("REMOTE_PUT_INVALID")
        bundle = bytes(bundle)
        digest = hashlib.sha256(bundle).hexdigest()
        existing = self._objects.get(key)
        if existing is not None:
            if existing.bundle_sha256 != digest:
                _fail("REMOTE_VERSION_IMMUTABLE", key)
            self.log.append({"op": "PUT", "key": key, "result": "IDENTICAL_NO_OP"})
            return "IDENTICAL_NO_OP"
        self._objects[key] = RemoteObject(key, bundle, digest)
        self.log.append({"op": "PUT", "key": key, "result": "STORED", "sha256": digest})
        return "STORED"

    def set_pointer(self, partition: tuple[str, int, int], key: str) -> None:
        if key not in self._objects:
            _fail("REMOTE_POINTER_TO_MISSING_OBJECT", key)
        self._pointers[partition] = key
        self.log.append({"op": "POINTER", "partition": list(partition), "key": key})

    def pointer(self, partition: tuple[str, int, int]) -> str | None:
        return self._pointers.get(partition)

    def fetch(self, key: str, expected_sha256: str) -> bytes:
        obj = self._objects.get(key)
        if obj is None:
            _fail("REMOTE_OBJECT_MISSING", key)
        if hashlib.sha256(obj.bundle).hexdigest() != expected_sha256:
            _fail("REMOTE_OBJECT_HASH_MISMATCH", key)
        return obj.bundle

    def keys(self) -> tuple[str, ...]:
        return tuple(sorted(self._objects))


def unpack_bundle(bundle: bytes) -> tuple[bytes, bytes, dict[str, bytes]]:
    """Read a CONTENT_ZIP (``m14_publish_scan.bundle_bytes`` layout) back into its parts.

    Any archive or member that cannot be read (bad zip, corrupt deflate or LZMA data, truncated stream,
    encrypted or unsupported member, ...) is refused as ``REMOTE_BUNDLE_UNREADABLE`` with the
    exception type as detail; it never escapes as a raw zipfile/zlib/EOF error.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
            names = archive.namelist()
            if (len(names) < 3 or names[0] != publish_scan.MANIFEST_MEMBER
                    or names[1] != publish_scan.SIGNATURE_MEMBER or len(set(names)) != len(names)):
                _fail("REMOTE_BUNDLE_LAYOUT_INVALID")
            canonical = archive.read(names[0])
            signature = archive.read(names[1])
            files = {name: archive.read(name) for name in names[2:]}
    except (zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, lzma.LZMAError, EOFError, OSError,
            RuntimeError, KeyError, ValueError, OverflowError) as exc:
        if isinstance(exc, ecm.ContentManifestError):
            raise
        raise ecm.ContentManifestError(
            "REMOTE_BUNDLE_UNREADABLE", f"{type(exc).__module__}.{type(exc).__name__}") from exc
    if publish_scan.bundle_bytes(canonical, signature, files) != bytes(bundle):
        _fail("REMOTE_BUNDLE_NOT_CANONICAL")
    return canonical, signature, files


# ---------------------------------------------------------------- publisher
def content_document(game_id: str, version: int) -> bytes:
    """Deterministic synthetic dry-run content (not production levels)."""
    if game_id not in ecm.GAME_IDS or type(version) is not int or not 1 <= version <= 999:
        _fail("DRY_RUN_CONTENT_INVALID")
    doc = {"schemaVersion": 1, "gameId": game_id, "contentVersion": version,
           "levels": [{"levelId": i, "moves": 18 + version + i} for i in range(1, 4)]}
    return json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("ascii")


@dataclass
class Publisher:
    """Factory-side publisher for one partition: state + stand-in + receipts."""
    game_id: str
    platform: int
    channel: int
    signer: writer.InMemorySigner
    trusted_keys: tuple[ecm.PublicSigningKey, ...]
    engine: ecm.EngineVersion
    now: int
    remote: InMemoryRemoteStandIn

    def __post_init__(self) -> None:
        _require_channel(self.channel)
        if self.game_id not in ecm.GAME_IDS:
            _fail("DRY_RUN_GAME_UNKNOWN", repr(self.game_id))
        self.trusted_keys = tuple(self.trusted_keys)
        self.state = ecm.ReleaseState(self.game_id, self.platform, self.channel)
        self.versions: list[dict[str, Any]] = []
        self.published: dict[str, dict[str, Any]] = {}

    @property
    def partition(self) -> tuple[str, int, int]:
        return (self.game_id, self.platform, self.channel)

    def spec(self, sequence: int, files: Mapping[str, bytes], release_id: str | None = None
             ) -> writer.ReleaseSpec:
        rid = release_id or f"{self.game_id.lower()}-c{self.channel}-p{self.platform}-pub{sequence}"
        return writer.ReleaseSpec(
            self.game_id, self.platform, self.channel, rid, sequence, self.signer.key_id,
            self.engine, self.engine, self.now - 3600, self.now + 30 * 86400,
            {p: (ecm.KIND_JSON, bytes(b)) for p, b in files.items()})

    def publish(self, spec: writer.ReleaseSpec) -> dict[str, Any]:
        """Writer -> stage_release (verify + publish scan) -> factory_promote -> stand-in."""
        canonical, signature = writer.sign(spec, self.signer, trusted_keys=self.trusted_keys)
        files = {p: bytes(item[1]) for p, item in spec.files.items()}
        records: list[dict[str, Any]] = []
        scanned = ota.stage_release(canonical, signature, files, list(self.trusted_keys),
                                    self.game_id, self.platform, self.channel, self.engine,
                                    self.now, scan_records=records)
        return self.promote_and_publish(scanned, canonical, signature)

    def promote_and_publish(self, scanned: publish_scan.ScannedRelease, canonical: bytes,
                            signature: bytes) -> dict[str, Any]:
        plan = ota.factory_promote(self.state, scanned)
        release = scanned.release
        record = scanned.scan_record
        receipt = {
            "releaseId": release.manifest.release_id,
            "sequence": release.manifest.sequence,
            "keyId": release.manifest.key_id,
            "canonicalSha256": hashlib.sha256(canonical).hexdigest(),
            "signatureSha256": hashlib.sha256(signature).hexdigest(),
            "signedEnvelopeDigest": release.signed_envelope_digest,
            "bundleSha256": record["bundleSha256"],
            "bundleBytes": record["bundleBytes"],
            "files": record["files"],
            "scan": {"scannerVersion": record["scannerVersion"],
                     "scannerSourceSha256": record["scannerSourceSha256"],
                     "attested": record["attested"], "reason": record["reason"]},
            "engineBounds": ota.check_engine_bounds(release.manifest, self.engine)[
                "compatibilityStatus"],
            "promoteStatus": plan.status_key,
            "promoteApplied": plan.applied,
        }
        if plan.applied:
            bundle = publish_scan.bundle_bytes(canonical, signature, dict(scanned.files))
            if hashlib.sha256(bundle).hexdigest() != record["bundleSha256"]:
                _fail("REMOTE_PUBLISH_NOT_SCANNED_BYTES")
            key = self.remote.object_key(release.manifest)
            receipt["remoteKey"] = key
            receipt["remotePut"] = self.remote.put(key, bundle)
            self.remote.set_pointer(self.partition, key)
            self.state = plan.result
            self.published[release.manifest.release_id] = receipt
        self.versions.append(receipt)
        return receipt

    def rollback(self, invalid_release_id: str,
                 known_bad_release_ids: Iterable[str] = ()) -> dict[str, Any]:
        """Operator-identified invalid newest version -> restore previous valid version."""
        known_bad = frozenset(known_bad_release_ids)
        before = self.state
        target = before.previous_valid.manifest.release_id if before.previous_valid else None
        plan = ecm.recover_from_invalid_active(before, invalid_release_id)
        self.state = plan.result
        restored = self.state.active.manifest.release_id
        self.remote.set_pointer(self.partition, self.published[restored]["remoteKey"])
        return {
            "invalidReleaseId": invalid_release_id,
            "status": plan.status_key,
            "restoredReleaseId": restored,
            "restoredBundleSha256": self.published[restored]["bundleSha256"],
            "remotePointer": self.remote.pointer(self.partition),
            "stateAfter": {"active": restored, "previousValid": None,
                           "highestSequence": self.state.highest_sequence},
            "nextAcceptedSequenceMin": self.state.highest_sequence + 1,
            "engineFallbackGap": {
                "source": "LFX-M10-009 finding; Engine-owned fix; mirror not changed",
                "previousValidAtRollback": target,
                "previousValidIsCheckedKnownGood": False,
                "rollbackTargetKnownBad": target in known_bad,
                "rollbackTargetKnownBadSource": "CALLER_ASSERTED_NOT_CHECKED",
                "clientStaysOnRestoredUntilSequence": self.state.highest_sequence + 1,
            },
        }

    def fetch_for_client(self, release_id: str) -> tuple[bytes, bytes, dict[str, bytes]]:
        receipt = self.published.get(release_id)
        if receipt is None:
            _fail("REMOTE_VERSION_NOT_PUBLISHED", release_id)
        return unpack_bundle(self.remote.fetch(receipt["remoteKey"], receipt["bundleSha256"]))


# ---------------------------------------------------------------- the dry run
@dataclass(frozen=True)
class DryRunOutcome:
    receipt: Mapping[str, Any]
    publisher: Publisher


def publish_dry_run(game_id: str, platform: int, channel: int,
                    signer: writer.InMemorySigner,
                    trusted_keys: Iterable[ecm.PublicSigningKey], *,
                    engine: ecm.EngineVersion, now: int,
                    claim_ids: Iterable[str] = ("claim.dry-run.1",)) -> DryRunOutcome:
    """Publish v1..v3, roll back v3, replay the client from the stand-in; return receipts."""
    _require_channel(channel)
    remote = InMemoryRemoteStandIn()
    pub = Publisher(game_id, platform, channel, signer, tuple(trusted_keys), engine, now, remote)
    path = "levels/content.json"
    for version in (1, 2, 3):
        pub.publish(pub.spec(version, {path: content_document(game_id, version)}))
    ids = [v["releaseId"] for v in pub.versions]
    replay_republish = pub.publish(pub.spec(3, {path: content_document(game_id, 3)}))
    if replay_republish["promoteStatus"] != "patch.no_update" or replay_republish[
            "promoteApplied"]:
        _fail("DRY_RUN_REPUBLISH_NOT_IDEMPOTENT")
    rollback = pub.rollback(ids[2])
    starter = pub.fetch_for_client(ids[0])
    updates = [pub.fetch_for_client(rid) for rid in ids[1:]]
    replay = ota.replay_engine_staging(game_id, platform, channel, list(pub.trusted_keys),
                                       engine, now, starter, updates, list(claim_ids),
                                       rollback_release_id=ids[2])
    if (replay["active"]["releaseId"] != pub.state.active.manifest.release_id
            or replay["highestSequence"] != pub.state.highest_sequence
            or replay["scanStatus"]["stagedBundlesAllAffirmedClean"] is not True):
        _fail("DRY_RUN_CLIENT_REPLAY_DIVERGED")
    receipt = {
        "schemaVersion": 1,
        "taskId": TASK_ID,
        "dryRunVersion": DRY_RUN_VERSION,
        "mode": "STAGING_DRY_RUN_OFFLINE",
        "gameId": game_id, "platform": platform, "channel": channel,
        "path": ["m14_manifest_writer.sign", "m14_ota_replay.stage_release",
                 "m14_publish_scan.scan_and_attest", "m14_ota_replay.factory_promote",
                 STAND_IN_KIND, "m14_ota_replay.replay_engine_staging"],
        "remote": {"kind": STAND_IN_KIND, "objects": list(remote.keys()),
                   "pointer": remote.pointer(pub.partition), "log": list(remote.log)},
        "versions": pub.versions,
        "rollback": rollback,
        "clientReplay": {"steps": replay["steps"], "active": replay["active"],
                         "previousValid": replay["previousValid"],
                         "highestSequence": replay["highestSequence"],
                         "offlineSelection": replay["offlineSelection"],
                         "claimsDigest": replay["claimsDigest"],
                         "stagedBundlesAllAffirmedClean":
                             replay["scanStatus"]["stagedBundlesAllAffirmedClean"]},
        "engineContract": {
            "contentManifestMirrorEngineSha": ecm.ENGINE_CONTENT_CONTRACT_SHA,
            "contentEnvelopeMirrorEngineSha": engine_envelope.ENGINE_CONTRACT_SHA,
            "mirrorsArePinsNotEngineMain": True,
            "engineMainAtQaReview": ENGINE_MAIN_AT_QA_REVIEW,
            "mirrorDriftAtQaReview": MIRROR_DRIFT_AT_QA_REVIEW,
            "runtimeEngine": str(engine),
            "certification": "BLOCKED_ENG_M24",
            "kind": "OFFLINE_PYTHON_MIRRORS_NOT_ENGINE_RUNTIME"},
        "stageConfig": dict(STAGE_CONFIG),
        "productionConfig": dict(PRODUCTION_CONFIG),
        "ownerProductionApproval": "BLOCKED",
        "notVerified": list(NOT_VERIFIED),
        "productionAuthorized": False,
    }
    return DryRunOutcome(MappingProxyType(receipt), pub)


def receipt_json(receipt: Mapping[str, Any]) -> str:
    return json.dumps(dict(receipt), sort_keys=True, separators=(",", ":"))
