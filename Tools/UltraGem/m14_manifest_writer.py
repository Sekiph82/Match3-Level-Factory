"""LFX-M14-002: MATCH3-CONTENT-V1 manifest writer (encode + sign), Development/FamilyTest only.

Builds the Engine's canonical signed-manifest bytes (``engine_content_manifest`` mirror of
RemoteContentManifest.CanonicalBytes, Engine pin ``ecm.ENGINE_CONTENT_CONTRACT_SHA``) from a
release spec, signs them with RSASSA-PKCS1-v1_5 SHA-256 through an IN-MEMORY signer object and
then re-verifies its own output with the Factory's verifier before returning it.

Key policy (LFX-M14-006 production keys stay BLOCKED):

* This module never creates, loads, stores or logs a private key. It has no file, path,
  environment, network or key-import code; the signer is an object the caller already holds in
  memory (``InMemorySigner``: ``key_id``, ``modulus``, ``exponent``, ``sign_encoded(em)``).
  In this task only the tests construct one, from keys generated at test runtime in memory
  (tests/rsa_test_keys.py).
* The Release channel is refused; only Development and FamilyTest are written.
* Offer metadata is refused: META_OFFER meta commands, and JSON payload keys that the Engine
  content-envelope mirror (``engine_envelope.is_forbidden_key``) treats as monetization or
  credential keys (offer, offerId, price, sku, purchase, ...). Approved offer metadata is an
  owner decision (LFX-M14-002) and is not written here.

The output is checked fail-closed before it is returned: ``ecm.parse_canonical`` must re-read
the bytes byte-identically and ``ecm.verify_manifest`` must verify the signature against the
signer's public key. NOT_VERIFIED: ENG-M24 certification, the Engine (Unity) consuming a
Factory-signed manifest, production keys and key custody (LFX-M14-006), CDN/R2 publishing.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Mapping, Protocol

import engine_content_manifest as ecm
import engine_envelope

TASK_ID = "LFX-M14-002"
WRITER_VERSION = "lfx.m14_002.manifest_writer.v1"
WRITABLE_CHANNELS = (ecm.CHANNEL_DEVELOPMENT, ecm.CHANNEL_FAMILY_TEST)


class InMemorySigner(Protocol):
    """An RSA signing key the caller holds in memory (never read from disk or env here)."""

    key_id: str

    @property
    def modulus(self) -> bytes: ...

    @property
    def exponent(self) -> bytes: ...

    def sign_encoded(self, em: bytes) -> bytes: ...


@dataclass(frozen=True)
class ReleaseSpec:
    game_id: str
    platform: int
    channel: int
    release_id: str
    sequence: int
    key_id: str
    min_engine: ecm.EngineVersion
    max_engine: ecm.EngineVersion
    issued_at: int
    expires_at: int
    files: Mapping[str, tuple[int, bytes]]
    meta_commands: tuple[ecm.MetaCommand, ...] = ()


def _fail(code: str, detail: str = "") -> None:
    raise ecm.ContentManifestError(code, detail)


def _forbidden_json_key(node: Any) -> str | None:
    if isinstance(node, dict):
        for key in sorted(node):
            if not isinstance(key, str) or engine_envelope.is_forbidden_key(key):
                return str(key)
            found = _forbidden_json_key(node[key])
            if found is not None:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _forbidden_json_key(value)
            if found is not None:
                return found
    return None


def _check_policy(spec: ReleaseSpec) -> None:
    if not isinstance(spec, ReleaseSpec):
        _fail("WRITER_SPEC_INVALID")
    if type(spec.channel) is not int or spec.channel not in WRITABLE_CHANNELS:
        _fail("RELEASE_CHANNEL_REFUSED", "writer signs Development/FamilyTest only")
    meta = tuple(spec.meta_commands or ())
    if any(isinstance(m, ecm.MetaCommand) and m.kind == ecm.META_OFFER for m in meta):
        _fail("OFFER_METADATA_REFUSED", "META_OFFER is owner-reserved (LFX-M14-002)")
    if not isinstance(spec.files, Mapping) or not spec.files:
        _fail("WRITER_FILES_MISSING")
    for path, item in spec.files.items():
        if (not isinstance(item, tuple) or len(item) != 2
                or not isinstance(item[1], (bytes, bytearray))):
            _fail("WRITER_FILE_INVALID", repr(path))
        kind, data = item
        if kind == ecm.KIND_JSON:
            try:
                doc = json.loads(bytes(data).decode("utf-8", errors="strict"))
            except (UnicodeDecodeError, ValueError):
                _fail("WRITER_JSON_INVALID", repr(path))
            key = _forbidden_json_key(doc)
            if key is not None:
                _fail("OFFER_OR_COMMERCE_KEY_REFUSED", f"{path}: {key}")


def build_manifest(spec: ReleaseSpec) -> ecm.ContentManifest:
    """Policy check, then the Engine-shaped manifest (all ecm field rules apply)."""
    _check_policy(spec)
    entries = []
    for path, (kind, data) in spec.files.items():
        data = bytes(data)
        if type(kind) is int:
            ecm.require_non_executable(data, kind)
        entries.append(ecm.ContentEntry(path, kind, len(data), hashlib.sha256(data).hexdigest()))
    return ecm.ContentManifest(spec.game_id, spec.platform, spec.channel, spec.release_id,
                               spec.key_id, spec.min_engine, spec.max_engine, spec.issued_at,
                               spec.expires_at, tuple(entries), ecm.SCHEMA, spec.sequence,
                               tuple(spec.meta_commands or ()))


def encode(spec: ReleaseSpec) -> bytes:
    """Canonical MATCH3-CONTENT-V1 bytes; re-parsed byte-identically before return."""
    canonical = build_manifest(spec).canonical_bytes()
    if ecm.parse_canonical(canonical).canonical_bytes() != canonical:
        _fail("WRITER_NOT_CANONICAL")
    return canonical


def _public_key(signer: InMemorySigner, not_before: int, not_after: int) -> ecm.PublicSigningKey:
    try:
        return ecm.PublicSigningKey(signer.key_id, bytes(signer.modulus),
                                    bytes(signer.exponent), not_before, not_after)
    except ecm.ContentManifestError:
        raise
    except Exception as exc:  # noqa: BLE001 - a malformed signer never signs
        raise ecm.ContentManifestError("WRITER_SIGNER_INVALID", type(exc).__name__) from exc


def sign(spec: ReleaseSpec, signer: InMemorySigner) -> tuple[bytes, bytes]:
    """Encode and sign one release; returns (canonical, signature), verified before return.

    The signer's key id must equal the spec's key id. The signature is checked with
    ``ecm.verify_manifest`` against the signer's public key at ``issued_at`` for the spec's own
    game/platform/channel and min Engine version.
    """
    canonical = encode(spec)
    manifest = ecm.parse_canonical(canonical)
    if getattr(signer, "key_id", None) != manifest.key_id:
        _fail("WRITER_KEY_ID_MISMATCH")
    public = _public_key(signer, manifest.issued_at, manifest.expires_at)
    em = ecm.expected_pkcs1_v15_sha256(canonical, len(public.modulus))
    try:
        signature = bytes(signer.sign_encoded(em))
    except Exception as exc:  # noqa: BLE001
        raise ecm.ContentManifestError("WRITER_SIGNING_FAILED", type(exc).__name__) from exc
    ecm.verify_manifest(manifest, signature, [public], manifest.game_id, manifest.platform,
                        manifest.channel, manifest.min_engine, manifest.issued_at)
    return canonical, signature


def receipt(spec: ReleaseSpec, canonical: bytes, signature: bytes) -> dict[str, Any]:
    """Redacted writer receipt: hashes and ids only, no key material, no payload bytes."""
    manifest = ecm.parse_canonical(canonical)
    return {
        "taskId": TASK_ID,
        "writerVersion": WRITER_VERSION,
        "engineContractSha": ecm.ENGINE_CONTENT_CONTRACT_SHA,
        "gameId": manifest.game_id,
        "platform": manifest.platform,
        "channel": manifest.channel,
        "releaseId": manifest.release_id,
        "sequence": manifest.sequence,
        "keyId": manifest.key_id,
        "canonicalSha256": hashlib.sha256(canonical).hexdigest(),
        "signedEnvelopeDigest": ecm.sha256_hex(canonical + signature),
        "entries": [{"path": e.path, "kind": e.kind, "length": e.length, "sha256": e.sha256}
                    for e in manifest.entries],
        "productionKeysStatus": "BLOCKED_LFX_M14_006",
        "releaseChannelWritable": False,
        "offerMetadataWritten": False,
        "notVerified": ["ENG_M24_CERTIFICATION", "ENGINE_UNITY_CONSUMES_FACTORY_SIGNED_MANIFEST",
                        "PRODUCTION_KEY_CUSTODY", "CDN_R2_PUBLISH", "INDEPENDENT_QA"],
        "productionAuthorized": False,
    }
