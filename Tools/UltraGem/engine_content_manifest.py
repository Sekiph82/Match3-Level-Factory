"""Engine signed content-manifest mirror (LFX-M14-003): MATCH3-CONTENT-V1, offline only.

Python mirror of the MATCH3_ENGINE signed remote-content contract pinned at Engine commit
ENGINE_CONTENT_CONTRACT_SHA (sources and git blob ids in ENGINE_CONTRACT_SOURCES):

* RemoteContentManifestContracts.cs: RemoteContentSafety, RemoteContentEntry,
  RemoteContentManifest (+ CanonicalBytes, RequireCompatible), RemotePublicSigningKey,
  RemoteManifestVerifier (RSA-SHA256, PKCS#1 v1.5).
* RemoteContentManifestCodec.cs: RemoteManifestCodec.ParseCanonical / ParseVerified.
* RemoteContentReleaseContracts.cs: RemoteContentStager, RemoteReleaseState,
  RemoteReleasePlanner, SignedRemoteMetaCommand.
* RemotePackagedStarterContracts.cs: RemotePackagedStarter, RemoteOfflineBootstrap.

The Engine is authoritative and re-verifies everything. This module lets the Factory reject a
manifest before it is handed to the Engine. It verifies only: it holds no private key and has no
signer, network, R2/CDN or disk-write code. It is not ENG-M24 certified.

Deliberate deviations, all stricter than the Engine (the Factory refuses things the Engine might
accept, never the reverse):

* RSA public keys must use exponent 65537 (Engine: any 3- or 4-byte exponent), a modulus of at
  least 2048 bits (Engine: >= 256 modulus bytes, a leading zero byte would count) and at most
  8192 bits, minimally encoded (no leading zero byte) and odd.
* PKCS#1 v1.5 verification rebuilds the one expected encoding
  00 01 FF..FF 00 || DigestInfo(SHA-256, NULL params) || hash and compares it byte for byte with
  sig^e mod n. It never parses padding. Whether .NET also accepts any other encoding (for example
  a DigestInfo without the NULL parameter) is NOT_VERIFIED; the Factory rejects all of them.
* Exceptions: the Engine throws several exception types; this mirror raises ContentManifestError
  (a ValueError) with a stable ``code``. Only accept/reject outcomes are mirrored, not messages.

NOT_VERIFIED: rule-by-rule parity is a source reading of the pinned C#, exercised against the
Engine's own committed signed Coral_Rescue starter manifests. No Engine test has consumed a
Factory-made manifest yet (needs Unity in the Engine repository). .NET-specific behaviour that a
Python mirror cannot reproduce exactly (enum casts of out-of-range integers, C# exception types,
string.ToUpperInvariant on non-ASCII text) is reduced to the ASCII-only inputs the Engine's token
rules already enforce.
"""
from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Iterable, Mapping

ENGINE_CONTENT_CONTRACT_SHA = "74202f5b37d584067b053d5b1096db3530699342"
ENGINE_CONTRACT_SOURCES = {
    "Packages/com.match3.engine/Runtime/RemoteContentManifestContracts.cs":
        "ba7563c73ecbf178131f29e8732c603e887bffdb",
    "Packages/com.match3.engine/Runtime/RemoteContentManifestCodec.cs":
        "b0b80fb6f892002142f36de284913340002b1c86",
    "Packages/com.match3.engine/Runtime/RemoteContentReleaseContracts.cs":
        "a767872a591c0ceaf84f34e2a0b7a97750cf0400",
    "Packages/com.match3.engine/Runtime/RemotePackagedStarterContracts.cs":
        "ca432dc7439aa8c7339c85283861785865db5232",
    "Packages/com.match3.engine/Runtime/GameProfiles.cs":
        "0d233e749c1af3e966ff7056110e07d03d1c2514",
}

# Engine GameProfileCatalog.KnownIds (GameProfiles.cs).
GAME_IDS = ("Coral_Rescue", "Garage_Legends", "Dino_Islands", "The_Fractured_Realms", "Wonder_Pop")

# Engine enums (integer values are part of the canonical bytes).
PLATFORM_ANDROID, PLATFORM_IOS, PLATFORM_WINDOWS = 0, 1, 2
PLATFORMS = (PLATFORM_ANDROID, PLATFORM_IOS, PLATFORM_WINDOWS)
CHANNEL_DEVELOPMENT, CHANNEL_FAMILY_TEST, CHANNEL_RELEASE = 0, 1, 2
CHANNELS = (CHANNEL_DEVELOPMENT, CHANNEL_FAMILY_TEST, CHANNEL_RELEASE)
KIND_JSON, KIND_LEVELS_CSV, KIND_ADDRESSABLES_CATALOG, KIND_ADDRESSABLES_BUNDLE = 0, 1, 2, 3
CONTENT_KINDS = (KIND_JSON, KIND_LEVELS_CSV, KIND_ADDRESSABLES_CATALOG, KIND_ADDRESSABLES_BUNDLE)
META_DISABLED_LEVEL, META_EVENT, META_ALBUM, META_OFFER = 0, 1, 2, 3
META_KINDS = (META_DISABLED_LEVEL, META_EVENT, META_ALBUM, META_OFFER)

MAGIC = "MATCH3-CONTENT-V1"
SCHEMA = 1
FILE_BYTE_LIMIT = 16 * 1024 * 1024
PACKAGE_BYTE_LIMIT = 64 * 1024 * 1024
MAXIMUM_CANONICAL_BYTES = 128 * 1024
MAX_ENTRIES = 256
MAX_META = 128
MAX_TRUSTED_KEYS = 16
MAX_WINDOW_SECONDS = 366 * 24 * 3600
_INT32_MAX = 2**31 - 1
_INT64_MAX = 2**63 - 1

# Factory-only RSA policy (stricter than the Engine, see module docstring).
RSA_PUBLIC_EXPONENT = 65537
RSA_MIN_MODULUS_BITS = 2048
RSA_MAX_MODULUS_BITS = 8192
# DER DigestInfo prefix for SHA-256 with NULL parameters (RFC 8017 section 9.2, note 1).
SHA256_DIGEST_INFO_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")

_TOKEN_CHARS = re.compile(r"[A-Za-z0-9._-]+\Z")
_DIGITS = re.compile(r"[0-9]+\Z")
_SHA256_HEX = re.compile(r"[0-9a-f]{64}\Z")


class ContentManifestError(ValueError):
    """Fail-closed rejection with a stable machine-readable code."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


def _fail(code: str, message: str = "") -> None:
    raise ContentManifestError(code, message)


# ---------------------------------------------------------------- RemoteContentSafety mirror
def is_safe_token(value: object, max_length: int = 96) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= max_length
            and _TOKEN_CHARS.match(value) is not None)


def _is_device_path_segment(segment: str) -> bool:
    stem = segment.split(".")[0].upper()
    if stem in ("CON", "PRN", "AUX", "NUL"):
        return True
    return (len(stem) == 4 and (stem.startswith("COM") or stem.startswith("LPT"))
            and "1" <= stem[3] <= "9")


def is_safe_path(path: object) -> bool:
    if (not isinstance(path, str) or not path or len(path) > 180
            or path.startswith("/") or path.endswith("/")
            or "\\" in path or ":" in path or "%" in path or "//" in path):
        return False
    return all(s not in (".", "..") and is_safe_token(s, 96) and not s.endswith(".")
               and not _is_device_path_segment(s) for s in path.split("/"))


def allowed_kind_path(kind: object, path: object) -> bool:
    if type(kind) is not int or kind not in CONTENT_KINDS or not is_safe_path(path):
        return False
    # Mirrors path.Substring(path.LastIndexOf('.') + 1): no dot -> the whole path.
    extension = path[path.rfind(".") + 1:]
    if kind in (KIND_JSON, KIND_ADDRESSABLES_CATALOG):
        return extension == "json"
    if kind == KIND_LEVELS_CSV:
        return extension == "csv"
    return extension == "bundle"


def is_sha256_hex(value: object) -> bool:
    return isinstance(value, str) and _SHA256_HEX.match(value) is not None


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def matches(data: object, length: int, digest: str) -> bool:
    return (isinstance(data, (bytes, bytearray)) and len(data) == length
            and is_sha256_hex(digest) and sha256_hex(bytes(data)) == digest)


def require_non_executable(data: bytes, kind: int) -> None:
    if not data:
        _fail("EMPTY_PAYLOAD")
    if (data[:2] == b"MZ" or data[:4] == b"\x7fELF" or data[:2] == b"#!"):
        _fail("EXECUTABLE_PAYLOAD")
    if kind in (KIND_JSON, KIND_ADDRESSABLES_CATALOG):
        first = next((b for b in data if b not in (9, 10, 13, 32)), 0)
        if first not in (0x7B, 0x5B):
            _fail("EXPECTED_JSON_PAYLOAD")


# ---------------------------------------------------------------- value types
@dataclass(frozen=True, order=False)
class EngineVersion:
    major: int
    minor: int
    patch: int

    def __post_init__(self) -> None:
        # C# EngineVersion segments are Int32 (codec: int.TryParse).
        for part in (self.major, self.minor, self.patch):
            if type(part) is not int or not 0 <= part <= _INT32_MAX:
                _fail("INVALID_ENGINE_VERSION")

    def key(self) -> tuple[int, int, int]:
        return (self.major, self.minor, self.patch)

    def __str__(self) -> str:
        return f"{self.major}.{self.minor}.{self.patch}"


ENGINE_API = EngineVersion(1, 0, 0)  # EngineCompatibility.Api


@dataclass(frozen=True)
class ContentEntry:
    path: str
    kind: int
    length: int
    sha256: str

    def __post_init__(self) -> None:
        if not allowed_kind_path(self.kind, self.path):
            _fail("UNSAFE_PATH_OR_KIND", repr(self.path))
        if type(self.length) is not int or not 1 <= self.length <= FILE_BYTE_LIMIT:
            _fail("ENTRY_LENGTH_OUT_OF_RANGE")
        if not is_sha256_hex(self.sha256):
            _fail("ENTRY_SHA256_NOT_LOWER_HEX")


@dataclass(frozen=True)
class MetaCommand:
    game_id: str
    source_receipt_id: str
    kind: int
    neutral_id: str
    enable: bool

    def __post_init__(self) -> None:
        if (self.game_id not in GAME_IDS or not is_safe_token(self.source_receipt_id, 120)
                or not is_safe_token(self.neutral_id)
                or type(self.kind) is not int or self.kind not in META_KINDS
                or type(self.enable) is not bool):
            _fail("UNSAFE_META_COMMAND")


@dataclass(frozen=True)
class ContentManifest:
    game_id: str
    platform: int
    channel: int
    release_id: str
    key_id: str
    min_engine: EngineVersion
    max_engine: EngineVersion
    issued_at: int
    expires_at: int
    entries: tuple[ContentEntry, ...]
    schema: int = SCHEMA
    sequence: int = 1
    meta_commands: tuple[MetaCommand, ...] = ()

    def __post_init__(self) -> None:
        # C# field widths: Sequence/IssuedAt/ExpiresAt are Int64, Schema/enums are Int32.
        if type(self.sequence) is not int or not 1 <= self.sequence <= _INT64_MAX:
            _fail("SEQUENCE_OUT_OF_RANGE")
        if type(self.schema) is not int or self.schema != SCHEMA:
            _fail("UNSUPPORTED_SCHEMA")
        if self.game_id not in GAME_IDS:
            _fail("UNKNOWN_GAME")
        if (type(self.platform) is not int or self.platform not in PLATFORMS
                or type(self.channel) is not int or self.channel not in CHANNELS):
            _fail("UNKNOWN_PLATFORM_OR_CHANNEL")
        if not is_safe_token(self.release_id) or not is_safe_token(self.key_id):
            _fail("UNSAFE_RELEASE_OR_KEY_ID")
        if (not isinstance(self.min_engine, EngineVersion)
                or not isinstance(self.max_engine, EngineVersion)
                or self.min_engine.major != ENGINE_API.major
                or self.max_engine.major != ENGINE_API.major
                or self.min_engine.key() > self.max_engine.key()):
            _fail("INVALID_ENGINE_BOUNDS")
        if (type(self.issued_at) is not int or type(self.expires_at) is not int
                or self.issued_at < 0 or self.expires_at > _INT64_MAX
                or self.expires_at <= self.issued_at
                or self.expires_at - self.issued_at > MAX_WINDOW_SECONDS):
            _fail("INVALID_TIME_BOUNDS")
        entries = tuple(self.entries) if self.entries is not None else None
        if entries is None:
            _fail("ENTRIES_MISSING")
        if (not 1 <= len(entries) <= MAX_ENTRIES
                or any(not isinstance(e, ContentEntry) for e in entries)
                or len({e.path.lower() for e in entries}) != len(entries)):
            _fail("EMPTY_DUPLICATE_OR_OVERSIZED_ENTRIES")
        if sum(e.length for e in entries) > PACKAGE_BYTE_LIMIT:
            _fail("PACKAGE_BYTE_BUDGET_EXCEEDED")
        meta = tuple(self.meta_commands or ())
        if (len(meta) > MAX_META or any(not isinstance(m, MetaCommand) or m.game_id != self.game_id
                                        for m in meta)
                or len({(m.kind, m.neutral_id) for m in meta}) != len(meta)
                or len({m.source_receipt_id for m in meta}) != len(meta)):
            _fail("INVALID_META_DECLARATIONS")
        object.__setattr__(self, "entries", tuple(sorted(entries, key=lambda e: e.path)))
        object.__setattr__(self, "meta_commands",
                           tuple(sorted(meta, key=lambda m: m.source_receipt_id)))

    def canonical_bytes(self) -> bytes:
        lines = [MAGIC, str(self.schema), self.game_id, str(self.platform), str(self.channel),
                 self.release_id, str(self.sequence), self.key_id, str(self.min_engine),
                 str(self.max_engine), str(self.issued_at), str(self.expires_at),
                 str(len(self.entries))]
        for e in self.entries:
            lines += [e.path, str(e.kind), str(e.length), e.sha256]
        lines.append(str(len(self.meta_commands)))
        for m in self.meta_commands:
            lines += [m.game_id, m.source_receipt_id, str(m.kind), m.neutral_id,
                      "1" if m.enable else "0"]
        return ("\n".join(lines) + "\n").encode("utf-8")

    @property
    def partition_key(self) -> str:
        return f"{self.game_id}/{self.platform}/{self.channel}"

    def require_compatible(self, expected_game_id: str, platform: int, channel: int,
                           runtime_version: EngineVersion, now: int) -> None:
        if not isinstance(runtime_version, EngineVersion) or type(now) is not int:
            _fail("INVALID_RUNTIME_VERSION_OR_CLOCK")
        if type(platform) is not int or type(channel) is not int:
            _fail("INCOMPATIBLE_GAME_PLATFORM_CHANNEL_VERSION_OR_TIME")
        if (expected_game_id != self.game_id or platform != self.platform
                or channel != self.channel
                or runtime_version.key() < self.min_engine.key()
                or runtime_version.key() > self.max_engine.key()
                or now < self.issued_at or now >= self.expires_at):
            _fail("INCOMPATIBLE_GAME_PLATFORM_CHANNEL_VERSION_OR_TIME")


# ---------------------------------------------------------------- RemoteManifestCodec mirror
def _integer(raw: str) -> int:
    if not raw or _DIGITS.match(raw) is None or int(raw) > _INT32_MAX:
        _fail("NONCANONICAL_INTEGER", repr(raw))
    return int(raw)


def _nonnegative_long(raw: str) -> int:
    if not raw or _DIGITS.match(raw) is None or int(raw) > _INT64_MAX:
        _fail("NONCANONICAL_LONG", repr(raw))
    return int(raw)


def _positive_long(raw: str) -> int:
    value = _nonnegative_long(raw)
    if value == 0:
        _fail("EXPECTED_POSITIVE_INTEGER")
    return value


def _version(raw: str) -> EngineVersion:
    parts = raw.split(".")
    if len(parts) != 3:
        _fail("INVALID_ENGINE_SEMVER")
    return EngineVersion(_integer(parts[0]), _integer(parts[1]), _integer(parts[2]))


def parse_canonical(encoded: bytes) -> ContentManifest:
    """Mirror of RemoteManifestCodec.ParseCanonical: strict, bounded, re-encoded byte-equal."""
    if not isinstance(encoded, (bytes, bytearray)):
        _fail("MANIFEST_NOT_BYTES")
    encoded = bytes(encoded)
    if len(encoded) < 24 or len(encoded) > MAXIMUM_CANONICAL_BYTES:
        _fail("INVALID_MANIFEST_BYTE_LENGTH")
    try:
        source = encoded.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        _fail("INVALID_MANIFEST_UTF8")
    if not source or source[-1] != "\n":
        _fail("MANIFEST_MUST_END_IN_NEWLINE")
    rows = source.split("\n")
    data = rows[:-1]
    if len(data) < 14 or data[0] != MAGIC:
        _fail("INVALID_MAGIC_OR_FIELDS")
    i = 1

    def take() -> str:
        nonlocal i
        value = data[i]
        i += 1
        return value

    schema = _integer(take())
    game = take()
    platform = _integer(take())
    channel = _integer(take())
    release = take()
    sequence = _positive_long(take())
    key = take()
    min_v = _version(take())
    max_v = _version(take())
    issued = _nonnegative_long(take())
    expires = _nonnegative_long(take())
    entry_count = _integer(take())
    if entry_count < 1 or entry_count > MAX_ENTRIES or len(data) - i < entry_count * 4 + 1:
        _fail("INVALID_ENTRY_COUNT")
    entries = []
    for _ in range(entry_count):
        path = take()
        kind = _integer(take())
        size = _positive_long(take())
        digest = take()
        entries.append(ContentEntry(path, kind, size, digest))
    meta_count = _integer(take())
    if meta_count > MAX_META or len(data) != i + meta_count * 5:
        _fail("MALFORMED_META_COUNT")
    meta = []
    for _ in range(meta_count):
        meta_game = take()
        receipt = take()
        kind = _integer(take())
        neutral = take()
        flag = take()
        if flag not in ("0", "1"):
            _fail("INVALID_META_BIT")
        meta.append(MetaCommand(meta_game, receipt, kind, neutral, flag == "1"))
    manifest = ContentManifest(game, platform, channel, release, key, min_v, max_v, issued,
                               expires, tuple(entries), schema, sequence, tuple(meta))
    if manifest.canonical_bytes() != encoded:
        _fail("NOT_CANONICAL_SIGNED_FORM")
    return manifest


# ---------------------------------------------------------------- keys and RSA verification
@dataclass(frozen=True)
class PublicSigningKey:
    key_id: str
    modulus: bytes
    exponent: bytes
    not_before: int
    not_after: int
    revoked: bool = False

    def __post_init__(self) -> None:
        # Engine RemotePublicSigningKey rules.
        if (not is_safe_token(self.key_id) or not isinstance(self.modulus, bytes)
                or len(self.modulus) < 256 or not isinstance(self.exponent, bytes)
                or not 3 <= len(self.exponent) <= 4
                or type(self.not_before) is not int or type(self.not_after) is not int
                or self.not_before < 0 or self.not_after <= self.not_before
                or type(self.revoked) is not bool):
            _fail("INVALID_PINNED_KEY")
        # Factory-only stricter RSA policy.
        n = int.from_bytes(self.modulus, "big")
        if (self.modulus[0] == 0 or n.bit_length() < RSA_MIN_MODULUS_BITS
                or n.bit_length() > RSA_MAX_MODULUS_BITS or n % 2 == 0):
            _fail("RSA_MODULUS_REJECTED")
        if int.from_bytes(self.exponent, "big") != RSA_PUBLIC_EXPONENT:
            _fail("RSA_EXPONENT_REJECTED")


def expected_pkcs1_v15_sha256(message: bytes, k: int) -> bytes:
    """The single EMSA-PKCS1-v1_5 encoding (RFC 8017 9.2) of SHA-256(message) for k bytes."""
    t = SHA256_DIGEST_INFO_PREFIX + hashlib.sha256(message).digest()
    if k < len(t) + 11:
        _fail("RSA_MODULUS_TOO_SHORT_FOR_ENCODING")
    return b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t


def rsa_pkcs1_v15_sha256_verify(modulus: bytes, exponent: int, message: bytes,
                                signature: bytes) -> bool:
    """Strict RSASSA-PKCS1-v1_5 SHA-256 verification; never raises, never parses padding."""
    try:
        if not isinstance(modulus, bytes) or not modulus or modulus[0] == 0:
            return False
        if type(exponent) is not int or exponent != RSA_PUBLIC_EXPONENT:
            return False
        n = int.from_bytes(modulus, "big")
        if n.bit_length() < RSA_MIN_MODULUS_BITS or n.bit_length() > RSA_MAX_MODULUS_BITS:
            return False
        k = len(modulus)
        if not isinstance(signature, (bytes, bytearray)) or len(signature) != k:
            return False
        s = int.from_bytes(signature, "big")
        if s >= n:
            return False
        em = pow(s, exponent, n).to_bytes(k, "big")
        return hmac.compare_digest(em, expected_pkcs1_v15_sha256(bytes(message), k))
    except Exception:  # fail closed, mirrors Engine catching CryptographicException
        return False


def verify_manifest(manifest: ContentManifest, signature: bytes,
                    trusted_keys: Iterable[PublicSigningKey], expected_game_id: str,
                    platform: int, channel: int, runtime_version: EngineVersion,
                    now: int) -> None:
    """Mirror of RemoteManifestVerifier.Verify (raises ContentManifestError on rejection)."""
    _verify_manifest_key(manifest, signature, trusted_keys, expected_game_id, platform, channel,
                         runtime_version, now)


def _verify_manifest_key(manifest: ContentManifest, signature: bytes,
                         trusted_keys: Iterable[PublicSigningKey], expected_game_id: str,
                         platform: int, channel: int, runtime_version: EngineVersion,
                         now: int) -> PublicSigningKey:
    """verify_manifest body; returns the pinned key that verified the signature."""
    if not isinstance(manifest, ContentManifest):
        _fail("MANIFEST_MISSING")
    if not isinstance(signature, (bytes, bytearray)) or len(signature) == 0:
        _fail("SIGNATURE_MISSING")
    if trusted_keys is None:
        _fail("TRUST_REGISTRY_MISSING")
    keys = []
    for key in trusted_keys:
        keys.append(key)
        if len(keys) > MAX_TRUSTED_KEYS:
            break
    if (len(keys) > MAX_TRUSTED_KEYS or any(not isinstance(k, PublicSigningKey) for k in keys)
            or len({k.key_id for k in keys}) != len(keys)):
        _fail("INVALID_TRUST_REGISTRY")
    manifest.require_compatible(expected_game_id, platform, channel, runtime_version, now)
    key = next((k for k in keys if k.key_id == manifest.key_id), None)
    if key is None or key.revoked or now < key.not_before or now >= key.not_after:
        _fail("SIGNING_KEY_MISSING_EXPIRED_OR_REVOKED")
    if len(signature) != len(key.modulus):
        _fail("SIGNATURE_VERIFICATION_FAILED", "length")
    if not rsa_pkcs1_v15_sha256_verify(key.modulus, int.from_bytes(key.exponent, "big"),
                                       manifest.canonical_bytes(), bytes(signature)):
        _fail("SIGNATURE_VERIFICATION_FAILED")
    return key


def parse_verified(encoded: bytes, signature: bytes, trusted_keys: Iterable[PublicSigningKey],
                   game_id: str, platform: int, channel: int, engine: EngineVersion,
                   now: int) -> ContentManifest:
    manifest = parse_canonical(encoded)
    verify_manifest(manifest, signature, trusted_keys, game_id, platform, channel, engine, now)
    return manifest


# ---------------------------------------------------------------- stager and planner mirror
_SEAL = object()  # misuse guard only; see VerifiedRelease


@dataclass(frozen=True)
class VerifiedRelease:
    """A release that passed verify_complete (Engine: internal RemoteVerifiedRelease ctor).

    MISUSE GUARD, NOT A SECURITY BOUNDARY. The module-private ``_SEAL`` stops accidental
    construction or mutation by well-behaved in-process code: direct construction,
    ``dataclasses.replace`` with changed fields and ``object.__setattr__`` tampering are
    refused because promote() and ReleaseState re-check, on every use, that
    (1) the seal is present, (2) the envelope digest and file digests match the manifest and
    signature, and (3) the RSA signature verifies against ``verified_by``, the pinned key that
    verified it at staging time. ``verified_by`` is stored inside the release, so these checks
    only prove the release is internally consistent, not that it is trusted. Rewriting a sealed
    release's manifest, signature, envelope digest, file digests and ``verified_by`` together,
    with a rogue key, passes is_sealed_release(), promote() and ReleaseState; code that can
    reach ``ecm._SEAL`` or ``release._seal`` can likewise mint such a release (a test
    demonstrates this). The re-check does not consult the trust registry, revocation or time.
    The only check here that catches such a release is offline_bootstrap_select, which
    re-verifies the signature against the caller's pinned keys at launch, as the Engine's
    RemoteOfflineBootstrap does (verify_complete with pinned keys guards staging).
    """
    manifest: ContentManifest
    signature: bytes
    signed_envelope_digest: str
    file_digests: Mapping[str, str]
    verified_by: PublicSigningKey | None = None
    _seal: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not is_sealed_release(self):
            _fail("UNVERIFIED_RELEASE_REFUSED")
        object.__setattr__(self, "file_digests", MappingProxyType(dict(self.file_digests)))


def is_sealed_release(release: object) -> bool:
    """Misuse guard: seal present, digests consistent, signature verifies under verified_by.

    Not an attacker boundary (see VerifiedRelease); no trust-registry, revocation or time check.
    """
    try:
        if not (isinstance(release, VerifiedRelease) and release._seal is _SEAL
                and isinstance(release.manifest, ContentManifest)
                and isinstance(release.signature, bytes)
                and isinstance(release.verified_by, PublicSigningKey)
                and release.verified_by.key_id == release.manifest.key_id):
            return False
        canonical = release.manifest.canonical_bytes()
        return (release.signed_envelope_digest == sha256_hex(canonical + release.signature)
                and dict(release.file_digests)
                == {e.path: e.sha256 for e in release.manifest.entries}
                and rsa_pkcs1_v15_sha256_verify(
                    release.verified_by.modulus,
                    int.from_bytes(release.verified_by.exponent, "big"),
                    canonical, release.signature))
    except Exception:
        return False


def _verified_release(manifest: ContentManifest, signature: bytes,
                      key: PublicSigningKey) -> VerifiedRelease:
    return VerifiedRelease(manifest, bytes(signature),
                           sha256_hex(manifest.canonical_bytes() + bytes(signature)),
                           {e.path: e.sha256 for e in manifest.entries}, key, _SEAL)


def verify_complete(manifest: ContentManifest, signature: bytes,
                    trusted_keys: Iterable[PublicSigningKey], game_id: str, platform: int,
                    channel: int, engine: EngineVersion, now: int,
                    candidate_bytes: Mapping[str, bytes]) -> VerifiedRelease:
    """Mirror of RemoteContentStager.VerifyComplete: verify, then rehash every staged file."""
    if candidate_bytes is None:
        _fail("CANDIDATE_BYTES_MISSING")
    keys = list(trusted_keys) if trusted_keys is not None else None
    key = _verify_manifest_key(manifest, signature, keys, game_id, platform, channel, engine,
                               now)
    if (len(candidate_bytes) != len(manifest.entries)
            or any(not is_safe_path(p) for p in candidate_bytes)):
        _fail("INCOMPLETE_EXTRA_OR_UNSAFE_STAGED_PATHS")
    for entry in manifest.entries:
        data = candidate_bytes.get(entry.path)
        if data is None or not matches(data, entry.length, entry.sha256):
            _fail("MISSING_OR_CORRUPTED_STAGED_PAYLOAD", entry.path)
        require_non_executable(bytes(data), entry.kind)
    return _verified_release(manifest, signature, key)


def can_skip_download(expected: ContentEntry, cached: bytes) -> bool:
    return matches(cached, expected.length, expected.sha256)


def _same_partition(m: ContentManifest, game: str, platform: int, channel: int) -> bool:
    return m.game_id == game and m.platform == platform and m.channel == channel


@dataclass(frozen=True)
class ReleaseState:
    game_id: str
    platform: int
    channel: int
    active: VerifiedRelease | None = None
    previous_valid: VerifiedRelease | None = None
    highest_sequence: int = 0

    def __post_init__(self) -> None:
        if (self.game_id not in GAME_IDS
                or type(self.platform) is not int or self.platform not in PLATFORMS
                or type(self.channel) is not int or self.channel not in CHANNELS
                or type(self.highest_sequence) is not int
                or not 0 <= self.highest_sequence <= _INT64_MAX):
            _fail("INVALID_RELEASE_STATE_NAMESPACE")
        for release, code in ((self.active, "ACTIVE_FOREIGN_OR_NEWER_THAN_HIGH_WATER"),
                              (self.previous_valid, "FALLBACK_FOREIGN_OR_NEWER_THAN_HIGH_WATER")):
            if release is not None and not is_sealed_release(release):
                _fail("UNVERIFIED_RELEASE_REFUSED")
            if release is not None and (
                    not _same_partition(release.manifest, self.game_id, self.platform,
                                        self.channel)
                    or release.manifest.sequence > self.highest_sequence):
                _fail(code)


@dataclass(frozen=True)
class ActivationPlan:
    result: ReleaseState
    applied: bool
    status_key: str


def promote(state: ReleaseState, verified: VerifiedRelease) -> ActivationPlan:
    """Mirror of RemoteReleasePlanner.Promote."""
    if state is None or verified is None:
        _fail("PROMOTE_ARGUMENT_MISSING")
    if not is_sealed_release(verified):
        _fail("UNVERIFIED_RELEASE_REFUSED")
    manifest = verified.manifest
    if not _same_partition(manifest, state.game_id, state.platform, state.channel):
        _fail("FOREIGN_RELEASE_PARTITION")
    if (state.active is not None and manifest.sequence == state.active.manifest.sequence
            and verified.signed_envelope_digest == state.active.signed_envelope_digest):
        return ActivationPlan(state, False, "patch.no_update")
    if manifest.sequence <= state.highest_sequence:
        _fail("DOWNGRADE_OR_SEQUENCE_REUSE_REFUSED")
    return ActivationPlan(ReleaseState(state.game_id, state.platform, state.channel, verified,
                                       state.active, manifest.sequence),
                          True, "patch.verified_ready")


def recover_from_invalid_active(state: ReleaseState, corrupted_release_id: str) -> ActivationPlan:
    """Mirror of RemoteReleasePlanner.RecoverFromInvalidActive."""
    if state is None:
        _fail("STATE_MISSING")
    if (state.active is None or state.previous_valid is None
            or state.active.manifest.release_id != corrupted_release_id):
        _fail("ROLLBACK_NEEDS_IDENTIFIED_INVALID_ACTIVE_AND_PRIOR_RELEASE")
    return ActivationPlan(ReleaseState(state.game_id, state.platform, state.channel,
                                       state.previous_valid, None, state.highest_sequence),
                          True, "patch.restored_last_known_good")


def select_offline(state: ReleaseState, verified_starter: VerifiedRelease | None) -> VerifiedRelease:
    """Mirror of RemoteReleasePlanner.SelectOffline."""
    if state is None:
        _fail("STATE_MISSING")
    if state.active is not None:
        return state.active
    if state.previous_valid is not None:
        return state.previous_valid
    if verified_starter is not None and _same_partition(verified_starter.manifest, state.game_id,
                                                        state.platform, state.channel):
        return verified_starter
    _fail("NO_VERIFIED_OFFLINE_STARTER_OR_LAST_KNOWN_GOOD")


# ---------------------------------------------------------------- packaged starter mirror
def verify_packaged_starter(canonical: bytes, signature: bytes, files: Mapping[str, bytes],
                            trusted_keys: Iterable[PublicSigningKey], game_id: str,
                            platform: int, channel: int, engine: EngineVersion,
                            now: int) -> VerifiedRelease:
    """Mirror of RemotePackagedStarter constructor bounds + VerifyForOffline."""
    if canonical is None or signature is None or files is None:
        _fail("STARTER_INPUT_MISSING")
    if (not 1 <= len(canonical) <= MAXIMUM_CANONICAL_BYTES or not 256 <= len(signature) <= 1024
            or not 1 <= len(files) <= MAX_ENTRIES):
        _fail("INVALID_STARTER_ENVELOPE")
    total = 0
    for path, data in files.items():
        if (not is_safe_path(path) or not isinstance(data, (bytes, bytearray))
                or not 1 <= len(data) <= FILE_BYTE_LIMIT):
            _fail("UNSAFE_STARTER_ENTRY", repr(path))
        total += len(data)
        if total > PACKAGE_BYTE_LIMIT:
            _fail("STARTER_BYTE_BUDGET_EXCEEDED")
    if trusted_keys is None:
        _fail("TRUST_REGISTRY_MISSING")
    keys = list(trusted_keys)
    manifest = parse_verified(canonical, signature, keys, game_id, platform, channel, engine, now)
    if (len(manifest.entries) != len(files)
            or set(files) - {e.path for e in manifest.entries}):
        _fail("STARTER_PAYLOAD_SET_NOT_SIGNED_DECLARATION")
    return verify_complete(manifest, signature, keys, game_id, platform, channel, engine, now,
                           files)


def offline_bootstrap_select(state: ReleaseState, starter: tuple[bytes, bytes, Mapping[str, bytes]] | None,
                             trusted_keys: Iterable[PublicSigningKey], engine: EngineVersion,
                             now: int) -> VerifiedRelease:
    """Mirror of RemoteOfflineBootstrap.Select: re-verify active, then previous, then starter."""
    if state is None or trusted_keys is None:
        _fail("BOOTSTRAP_ARGUMENT_MISSING")
    keys = []
    for key in trusted_keys:
        keys.append(key)
        if len(keys) > MAX_TRUSTED_KEYS:
            break
    if len(keys) > MAX_TRUSTED_KEYS or any(k is None for k in keys):
        _fail("INVALID_TRUST_REGISTRY")
    for candidate in (state.active, state.previous_valid):
        if candidate is None:
            continue
        try:
            verify_manifest(candidate.manifest, candidate.signature, keys, state.game_id,
                            state.platform, state.channel, engine, now)
            return candidate
        except ContentManifestError:
            continue
    if starter is None:
        _fail("NO_USABLE_SIGNED_CONTENT_OR_STARTER")
    canonical, signature, files = starter
    return verify_packaged_starter(canonical, signature, files, keys, state.game_id,
                                   state.platform, state.channel, engine, now)
