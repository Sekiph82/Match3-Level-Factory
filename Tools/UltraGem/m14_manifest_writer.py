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
* Offer metadata is refused: META_OFFER meta commands, and JSON keys that the Engine
  content-envelope mirror (``engine_envelope.is_forbidden_key``) treats as monetization or
  credential keys (offer, offerId, price, sku, purchase, ...). The key check runs on EVERY file
  that is JSON-bearing: declared JSON (KIND_JSON, KIND_ADDRESSABLES_CATALOG or a ``.json``
  path; these must parse as plain UTF-8) or, whatever its kind, bytes that parse as JSON,
  including BOM-prefixed UTF-8/UTF-16/UTF-32 (UTF-16/32 without a BOM is not detected,
  NOT_VERIFIED). Key matching is the Engine mirror's ``str.lower()``-based check; parity with
  C# ``ToLowerInvariant`` for non-ASCII letters (e.g. U+0130) is NOT_VERIFIED. Parsing is strict:
  duplicate object keys (which could hide a key behind a later one), NaN/Infinity and nesting
  deeper than the interpreter allows are refused. Approved offer metadata is an owner decision
  (LFX-M14-002) and is not written here.
* The spec, its files and the signer's public key are snapshotted once; the policy check,
  encoding and signing all use that snapshot. After encoding, the channel and META_OFFER are
  re-checked on the parsed manifest. With ``trusted_keys`` the signer must match the pinned key
  of the same id (modulus and exponent) before anything is signed.

The output is checked fail-closed before it is returned: ``ecm.parse_canonical`` must re-read
the bytes byte-identically and ``ecm.verify_manifest`` must verify the signature against the
signer's public key. NOT_VERIFIED: ENG-M24 certification, the Engine (Unity) consuming a
Factory-signed manifest, production keys and key custody (LFX-M14-006), CDN/R2 publishing.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping, Protocol

import engine_content_manifest as ecm
import engine_envelope

TASK_ID = "LFX-M14-002"
WRITER_VERSION = "lfx.m14_002.manifest_writer.v2"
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


_JSON_KINDS = (ecm.KIND_JSON, ecm.KIND_ADDRESSABLES_CATALOG)


class _DuplicateKey(ValueError):
    pass


def _pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in items:
        if key in obj:
            raise _DuplicateKey(key)
        obj[key] = value
    return obj


def _no_constant(name: str) -> Any:
    raise ValueError(f"non-finite JSON constant {name}")


def loads_strict_payload(data: bytes) -> Any:
    """Strict JSON: UTF-8, no duplicate keys (as engine_envelope.loads_strict), no NaN/Infinity.

    Floats and any key spelling are allowed (payloads are not envelopes). Raises _DuplicateKey
    or ValueError.
    """
    return _loads_text(bytes(data).decode("utf-8", errors="strict"))


def _loads_text(text: str) -> Any:
    try:
        return json.loads(text, object_pairs_hook=_pairs, parse_constant=_no_constant)
    except RecursionError:
        raise ValueError("JSON nesting too deep") from None


# Longest first: the UTF-32-LE BOM starts with the UTF-16-LE BOM.
_BOMS = ((b"\xff\xfe\x00\x00", "utf-32-le"), (b"\x00\x00\xfe\xff", "utf-32-be"),
         (b"\xef\xbb\xbf", "utf-8"), (b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be"))


def _bom_text(data: bytes) -> str | None:
    """Text of BOM-prefixed bytes (BOM removed), or None. UTF-16/32 without a BOM is not
    detected (NOT_VERIFIED)."""
    for bom, codec in _BOMS:
        if data.startswith(bom):
            try:
                return data[len(bom):].decode(codec, errors="strict")
            except UnicodeDecodeError:
                return None
    return None


def _forbidden_json_key(root: Any) -> str | None:
    stack = [root]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for key in sorted(node):
                if not isinstance(key, str) or engine_envelope.is_forbidden_key(key):
                    return str(key)
                stack.append(node[key])
        elif isinstance(node, list):
            stack.extend(node)
    return None


def _check_file(path: str, kind: Any, data: bytes) -> None:
    declared_json = kind in _JSON_KINDS or (isinstance(path, str)
                                            and path.lower().endswith(".json"))
    try:
        doc = loads_strict_payload(data)
    except _DuplicateKey as exc:  # JSON-shaped with a hidden key: refuse whatever the kind
        _fail("WRITER_JSON_DUPLICATE_KEY", f"{path}: {exc}")
    except (UnicodeDecodeError, ValueError):
        if declared_json:  # declared JSON must be plain UTF-8 without a BOM
            _fail("WRITER_JSON_INVALID", repr(path))
        # Undeclared bytes: a BOM-prefixed UTF-8/16/32 JSON document is still JSON-bearing.
        text = _bom_text(bytes(data))
        if text is None:
            return  # not JSON at all (CSV, bundle bytes): no keys to check
        try:
            doc = _loads_text(text)
        except _DuplicateKey as exc:
            _fail("WRITER_JSON_DUPLICATE_KEY", f"{path}: {exc}")
        except ValueError:
            return
    key = _forbidden_json_key(doc)
    if key is not None:
        _fail("OFFER_OR_COMMERCE_KEY_REFUSED", f"{path}: {key}")


def _check_channel_and_meta(channel: Any, meta: tuple) -> None:
    if type(channel) is not int or channel not in WRITABLE_CHANNELS:
        _fail("RELEASE_CHANNEL_REFUSED", "writer signs Development/FamilyTest only")
    if any(isinstance(m, ecm.MetaCommand) and m.kind == ecm.META_OFFER for m in meta):
        _fail("OFFER_METADATA_REFUSED", "META_OFFER is owner-reserved (LFX-M14-002)")


def snapshot(spec: ReleaseSpec) -> ReleaseSpec:
    """Copy the spec once (files become immutable bytes) so later mutation cannot change what
    is checked, encoded and signed."""
    if not isinstance(spec, ReleaseSpec):
        _fail("WRITER_SPEC_INVALID")
    if not isinstance(spec.files, Mapping):
        _fail("WRITER_FILES_MISSING")
    files: dict[str, tuple[Any, bytes]] = {}
    for path, item in list(spec.files.items()):
        if (not isinstance(item, tuple) or len(item) != 2
                or not isinstance(item[1], (bytes, bytearray))):
            _fail("WRITER_FILE_INVALID", repr(path))
        files[path] = (item[0], bytes(item[1]))
    if not files:
        _fail("WRITER_FILES_MISSING")
    return ReleaseSpec(spec.game_id, spec.platform, spec.channel, spec.release_id,
                       spec.sequence, spec.key_id, spec.min_engine, spec.max_engine,
                       spec.issued_at, spec.expires_at, MappingProxyType(files),
                       tuple(spec.meta_commands or ()))


def _check_policy(spec: ReleaseSpec) -> None:
    _check_channel_and_meta(spec.channel, tuple(spec.meta_commands))
    for path, (kind, data) in spec.files.items():
        _check_file(path, kind, data)


def build_manifest(spec: ReleaseSpec) -> ecm.ContentManifest:
    """Snapshot, policy check, then the Engine-shaped manifest (all ecm field rules apply)."""
    spec = snapshot(spec)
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
    parsed = ecm.parse_canonical(canonical)
    if parsed.canonical_bytes() != canonical:
        _fail("WRITER_NOT_CANONICAL")
    _check_channel_and_meta(parsed.channel, parsed.meta_commands)  # re-check what is signed
    return canonical


def _public_key(signer: InMemorySigner, not_before: int, not_after: int) -> ecm.PublicSigningKey:
    try:
        return ecm.PublicSigningKey(signer.key_id, bytes(signer.modulus),
                                    bytes(signer.exponent), not_before, not_after)
    except ecm.ContentManifestError:
        raise
    except Exception as exc:  # noqa: BLE001 - a malformed signer never signs
        raise ecm.ContentManifestError("WRITER_SIGNER_INVALID", type(exc).__name__) from exc


def _materialize_trusted(trusted_keys: Any) -> tuple[ecm.PublicSigningKey, ...] | None:
    """Read ``trusted_keys`` (any iterable, including a generator) exactly once, bounded."""
    if trusted_keys is None:
        return None
    if isinstance(trusted_keys, (ecm.PublicSigningKey, str, bytes, Mapping)):
        _fail("WRITER_TRUST_REGISTRY_INVALID")
    try:
        iterator = iter(trusted_keys)
    except TypeError:
        _fail("WRITER_TRUST_REGISTRY_INVALID")
    keys = []
    for key in iterator:
        keys.append(key)
        if len(keys) > ecm.MAX_TRUSTED_KEYS:
            _fail("WRITER_TRUST_REGISTRY_INVALID", "too many keys")
    return tuple(keys)


def sign(spec: ReleaseSpec, signer: InMemorySigner, *,
         trusted_keys: Any = None) -> tuple[bytes, bytes]:
    """Encode and sign one release; returns (canonical, signature), verified before return.

    The signer's key id must equal the spec's key id. When ``trusted_keys`` (the pinned trust
    registry; any iterable, read exactly once and bounded by ``ecm.MAX_TRUSTED_KEYS``) is given, the signer's modulus and exponent must equal the pinned key with that
    id, else WRITER_SIGNER_NOT_PINNED before signing, and the result is also verified against
    the registry. The signature is always checked with ``ecm.verify_manifest`` against the
    signer's public key at ``issued_at`` for the spec's own game/platform/channel and min
    Engine version.
    """
    trusted = _materialize_trusted(trusted_keys)
    canonical = encode(snapshot(spec))
    manifest = ecm.parse_canonical(canonical)
    if getattr(signer, "key_id", None) != manifest.key_id:
        _fail("WRITER_KEY_ID_MISMATCH")
    public = _public_key(signer, manifest.issued_at, manifest.expires_at)
    pinned = None
    if trusted is not None:
        pinned = [k for k in trusted if isinstance(k, ecm.PublicSigningKey)
                  and k.key_id == public.key_id]
        if (len(pinned) != 1 or pinned[0].modulus != public.modulus
                or pinned[0].exponent != public.exponent):
            _fail("WRITER_SIGNER_NOT_PINNED", public.key_id)
    em = ecm.expected_pkcs1_v15_sha256(canonical, len(public.modulus))
    try:
        signature = bytes(signer.sign_encoded(em))
    except Exception as exc:  # noqa: BLE001
        raise ecm.ContentManifestError("WRITER_SIGNING_FAILED", type(exc).__name__) from exc
    ecm.verify_manifest(manifest, signature, [public], manifest.game_id, manifest.platform,
                        manifest.channel, manifest.min_engine, manifest.issued_at)
    if pinned is not None:
        ecm.verify_manifest(manifest, signature, list(trusted), manifest.game_id,
                            manifest.platform, manifest.channel, manifest.min_engine,
                            manifest.issued_at)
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
