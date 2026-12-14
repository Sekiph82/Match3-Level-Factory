"""LFX-M14-003: Engine MATCH3-CONTENT-V1 signed manifest mirror (engine_content_manifest.py).

Positive evidence: the Engine's own committed, Engine-signed Coral_Rescue starter manifests
(vendored byte-exact, pinned by git blob id at Engine 74202f5) verify with the Engine's pinned
public QA keys. Factory-made manifests are signed with RSA keys generated at test runtime
(tests/rsa_test_keys.py, memory only).
"""
from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import engine_content_manifest as ecm  # noqa: E402
import rsa_test_keys  # noqa: E402
from theme_contract import PROFILES  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "engine_m11_content"
NOW = 1_800_000_000
ENGINE = ecm.EngineVersion(1, 0, 0)
DEV, FAMILY, RELEASE = ecm.CHANNEL_DEVELOPMENT, ecm.CHANNEL_FAMILY_TEST, ecm.CHANNEL_RELEASE
ANDROID, IOS, WINDOWS = ecm.PLATFORM_ANDROID, ecm.PLATFORM_IOS, ecm.PLATFORM_WINDOWS

# Engine git blob ids at 74202f5 (git ls-tree 74202f5 Assets/StreamingAssets/match3/Coral_Rescue).
FIXTURE_BLOBS = {
    "Coral_Rescue/0/0/levels/neutral.json": "0435fa4b0b2a4a7eeb45b238444292e4a2a6701d",
    "Coral_Rescue/0/0/manifest.canonical": "e4d7b4003a4438b977b0bfe353a62f1fb9e445ed",
    "Coral_Rescue/0/0/manifest.sig": "185c4c03f31cbb238cc21759b55560fb1d3d2782",
    "Coral_Rescue/1/0/levels/neutral.json": "0435fa4b0b2a4a7eeb45b238444292e4a2a6701d",
    "Coral_Rescue/1/0/manifest.canonical": "e302360eff93ecdcd343deaa4d1303cb374078d2",
    "Coral_Rescue/1/0/manifest.sig": "caf00eb465de5238a2a42ca75d303f58bc6a2063",
    "Coral_Rescue/2/0/levels/neutral.json": "0435fa4b0b2a4a7eeb45b238444292e4a2a6701d",
    "Coral_Rescue/2/0/manifest.canonical": "f3bb11a6448bad53b622362a090f783b597b1798",
    "Coral_Rescue/2/0/manifest.sig": "ac26d26fda699e7ea0303be3b15c039aec369a43",
}
KEYS_SOURCE_BLOB = "1bf2d5515c175097bb516c1115eb012d9fb2ec81"


def git_blob_id(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def pinned_keys() -> dict[str, ecm.PublicSigningKey]:
    doc = json.loads((FIXTURES / "pinned_keys.json").read_text(encoding="utf-8"))
    return {k["keyId"]: ecm.PublicSigningKey(k["keyId"], base64.b64decode(k["modulusBase64"]),
                                             bytes.fromhex(k["exponentHex"]), k["notBefore"],
                                             k["notAfter"])
            for k in doc["keys"]}


def engine_starter(platform: int) -> tuple[bytes, bytes, dict[str, bytes]]:
    base = FIXTURES / "Coral_Rescue" / str(platform) / "0"
    return ((base / "manifest.canonical").read_bytes(), (base / "manifest.sig").read_bytes(),
            {"levels/neutral.json": (base / "levels" / "neutral.json").read_bytes()})


def runtime_key(label: str = "signer", bits: int = 2048, e: int = 65537) -> rsa_test_keys.RuntimeRsaKey:
    return rsa_test_keys.cached_key(label, bits, e)


def public_key(key: rsa_test_keys.RuntimeRsaKey, key_id: str, revoked: bool = False,
               not_before: int = NOW - 10_000, not_after: int = NOW + 10_000_000
               ) -> ecm.PublicSigningKey:
    return ecm.PublicSigningKey(key_id, key.modulus, key.exponent, not_before, not_after, revoked)


def build(game: str = "Coral_Rescue", platform: int = ANDROID, channel: int = DEV,
          release: str = "lfx-r1", sequence: int = 1, key_id: str = "lfx-test",
          files: dict[str, tuple[int, bytes]] | None = None, min_v: str = "1.0.0",
          max_v: str = "1.1.0", issued: int = NOW - 3600, expires: int = NOW + 30 * 86400,
          meta: tuple = ()) -> tuple[ecm.ContentManifest, bytes, dict[str, bytes]]:
    files = files or {"levels/pack.json": (ecm.KIND_JSON, b'{"levels":[1,2,3]}')}
    entries = [ecm.ContentEntry(p, k, len(b), hashlib.sha256(b).hexdigest())
               for p, (k, b) in files.items()]
    v = lambda s: ecm.EngineVersion(*map(int, s.split(".")))  # noqa: E731
    manifest = ecm.ContentManifest(game, platform, channel, release, key_id, v(min_v), v(max_v),
                                   issued, expires, tuple(entries), 1, sequence, tuple(meta))
    return manifest, manifest.canonical_bytes(), {p: b for p, (_, b) in files.items()}


def sign(canonical: bytes, label: str = "signer") -> bytes:
    return rsa_test_keys.sign_pkcs1_v15_sha256(runtime_key(label), canonical)


def code_of(callable_, *args, **kwargs) -> str:
    try:
        callable_(*args, **kwargs)
    except ecm.ContentManifestError as exc:
        return exc.code
    raise AssertionError("expected ContentManifestError")


class TestPinsAndProvenance(unittest.TestCase):
    def test_vendored_fixtures_are_engine_blob_identical(self):
        found = {str(p.relative_to(FIXTURES)).replace("\\", "/")
                 for p in FIXTURES.joinpath("Coral_Rescue").rglob("*") if p.is_file()}
        self.assertEqual(found, set(FIXTURE_BLOBS))
        for rel, blob in FIXTURE_BLOBS.items():
            self.assertEqual(git_blob_id((FIXTURES / rel).read_bytes()), blob, rel)

    def test_contract_pin_and_source_blobs_are_recorded(self):
        self.assertRegex(ecm.ENGINE_CONTENT_CONTRACT_SHA, r"^[0-9a-f]{40}$")
        self.assertTrue(ecm.ENGINE_CONTENT_CONTRACT_SHA.startswith("74202f5"))
        self.assertEqual(len(ecm.ENGINE_CONTRACT_SOURCES), 5)
        for path, blob in ecm.ENGINE_CONTRACT_SOURCES.items():
            self.assertTrue(path.startswith("Packages/com.match3.engine/Runtime/"))
            self.assertRegex(blob, r"^[0-9a-f]{40}$")
        doc = json.loads((FIXTURES / "pinned_keys.json").read_text(encoding="utf-8"))
        self.assertEqual(doc["engineCommit"], ecm.ENGINE_CONTENT_CONTRACT_SHA)
        self.assertEqual(doc["sourceBlob"], KEYS_SOURCE_BLOB)

    def test_engine_game_ids_match_factory_profiles(self):
        self.assertEqual(tuple(ecm.GAME_IDS), tuple(PROFILES))

    def test_pins_against_local_engine_checkout_when_available(self):
        repo = os.environ.get("LFX_ENGINE_REPO")
        if not repo:
            self.skipTest("LFX_ENGINE_REPO not set; Engine checkout cross-check is optional")
        sha = ecm.ENGINE_CONTENT_CONTRACT_SHA

        def blob(path: str) -> str:
            return subprocess.run(["git", "-C", repo, "rev-parse", f"{sha}:{path}"],
                                  capture_output=True, text=True, check=True).stdout.strip()
        for path, expected in ecm.ENGINE_CONTRACT_SOURCES.items():
            self.assertEqual(blob(path), expected, path)
        for rel, expected in FIXTURE_BLOBS.items():
            self.assertEqual(blob("Assets/StreamingAssets/match3/" + rel), expected, rel)
        source_path = "Assets/Match3Demo/Runtime/NeutralSignedQaBootstrap.cs"
        self.assertEqual(blob(source_path), KEYS_SOURCE_BLOB)
        text = subprocess.run(["git", "-C", repo, "show", f"{sha}:{source_path}"],
                              capture_output=True, check=True).stdout.decode("utf-8")
        mobile = re.search(r'MobilePublicModulus\s*=\s*"([A-Za-z0-9+/=]+)"', text).group(1)
        windows = re.search(r': "([A-Za-z0-9+/=]{300,})"\);', text).group(1)
        keys = pinned_keys()
        self.assertEqual(keys["m11-mobile-qa"].modulus, base64.b64decode(mobile))
        self.assertEqual(keys["m11-qa-public"].modulus, base64.b64decode(windows))


class TestRealEngineSignedStarters(unittest.TestCase):
    """The Engine's own signed manifests must verify through the Python mirror."""

    def test_all_three_engine_starters_parse_reencode_and_verify(self):
        keys = list(pinned_keys().values())
        for platform in PLATFORM_LIST:
            with self.subTest(platform=platform):
                canonical, sig, files = engine_starter(platform)
                manifest = ecm.parse_canonical(canonical)
                self.assertEqual(manifest.canonical_bytes(), canonical)
                self.assertEqual((manifest.game_id, manifest.platform, manifest.channel),
                                 ("Coral_Rescue", platform, DEV))
                release = ecm.verify_packaged_starter(canonical, sig, files, keys,
                                                      "Coral_Rescue", platform, DEV, ENGINE, NOW)
                self.assertEqual(release.file_digests["levels/neutral.json"],
                                 hashlib.sha256(files["levels/neutral.json"]).hexdigest())
                self.assertEqual(release.signed_envelope_digest,
                                 hashlib.sha256(canonical + sig).hexdigest())

    def test_raw_rsa_verification_of_engine_vectors(self):
        keys = pinned_keys()
        for platform, key_id in ((0, "m11-mobile-qa"), (1, "m11-mobile-qa"), (2, "m11-qa-public")):
            canonical, sig, _ = engine_starter(platform)
            self.assertTrue(ecm.rsa_pkcs1_v15_sha256_verify(keys[key_id].modulus, 65537,
                                                            canonical, sig))
            other = "m11-qa-public" if key_id == "m11-mobile-qa" else "m11-mobile-qa"
            self.assertFalse(ecm.rsa_pkcs1_v15_sha256_verify(keys[other].modulus, 65537,
                                                             canonical, sig))

    def test_tampered_engine_signature_or_manifest_is_rejected(self):
        keys = list(pinned_keys().values())
        canonical, sig, files = engine_starter(ANDROID)
        for index in (0, 128, 255):
            bad = bytearray(sig)
            bad[index] ^= 0x01
            self.assertEqual(code_of(ecm.verify_packaged_starter, canonical, bytes(bad), files,
                                     keys, "Coral_Rescue", ANDROID, DEV, ENGINE, NOW),
                             "SIGNATURE_VERIFICATION_FAILED")
        tampered = canonical.replace(b"\n34\n", b"\n35\n")
        self.assertNotEqual(tampered, canonical)
        self.assertEqual(code_of(ecm.verify_packaged_starter, tampered, sig, files, keys,
                                 "Coral_Rescue", ANDROID, DEV, ENGINE, NOW),
                         "SIGNATURE_VERIFICATION_FAILED")
        self.assertEqual(code_of(ecm.verify_packaged_starter, canonical, sig[:-1], files, keys,
                                 "Coral_Rescue", ANDROID, DEV, ENGINE, NOW),
                         "INVALID_STARTER_ENVELOPE")  # Engine starter bound: 256..1024 bytes
        manifest = ecm.parse_canonical(canonical)
        for bad_sig in (sig[:-1], sig + b"\0"):
            self.assertEqual(code_of(ecm.verify_manifest, manifest, bad_sig, keys, "Coral_Rescue",
                                     ANDROID, DEV, ENGINE, NOW), "SIGNATURE_VERIFICATION_FAILED")

    def test_engine_starter_context_rejections(self):
        keys = pinned_keys()
        canonical, sig, files = engine_starter(ANDROID)

        def run(keys_=None, game="Coral_Rescue", platform=ANDROID, channel=DEV, files_=None,
                engine=ENGINE, now=NOW):
            return code_of(ecm.verify_packaged_starter, canonical, sig,
                           files if files_ is None else files_,
                           list((keys_ or keys).values()), game, platform, channel, engine, now)
        incompatible = "INCOMPATIBLE_GAME_PLATFORM_CHANNEL_VERSION_OR_TIME"
        self.assertEqual(run(game="Wonder_Pop"), incompatible)
        self.assertEqual(run(platform=IOS), incompatible)
        self.assertEqual(run(channel=FAMILY), incompatible)
        self.assertEqual(run(engine=ecm.EngineVersion(1, 2, 0)), incompatible)
        self.assertEqual(run(engine=ecm.EngineVersion(2, 0, 0)), incompatible)
        self.assertEqual(run(now=1792329183 - 1), incompatible)
        self.assertEqual(run(now=1823868783), incompatible)
        revoked = dict(keys)
        k = keys["m11-mobile-qa"]
        revoked["m11-mobile-qa"] = ecm.PublicSigningKey(k.key_id, k.modulus, k.exponent,
                                                         k.not_before, k.not_after, True)
        self.assertEqual(run(keys_=revoked), "SIGNING_KEY_MISSING_EXPIRED_OR_REVOKED")
        self.assertEqual(run(keys_={"m11-qa-public": keys["m11-qa-public"]}),
                         "SIGNING_KEY_MISSING_EXPIRED_OR_REVOKED")
        swapped = {"m11-mobile-qa": ecm.PublicSigningKey(
            "m11-mobile-qa", keys["m11-qa-public"].modulus, b"\x01\x00\x01", 0, 2_000_000_000)}
        self.assertEqual(run(keys_=swapped), "SIGNATURE_VERIFICATION_FAILED")
        self.assertEqual(run(files_={"levels/neutral.json": b'{"neutral":"qa-starter","level":2}'}),
                         "MISSING_OR_CORRUPTED_STAGED_PAYLOAD")
        self.assertEqual(run(files_={**files, "levels/extra.json": b"{}"}),
                         "STARTER_PAYLOAD_SET_NOT_SIGNED_DECLARATION")
        release = ecm.verify_packaged_starter(canonical, sig, files, list(keys.values()),
                                              "Coral_Rescue", ANDROID, DEV,
                                              ecm.EngineVersion(1, 1, 0), NOW)
        self.assertEqual(release.manifest.max_engine, ecm.EngineVersion(1, 1, 0))


PLATFORM_LIST = (ANDROID, IOS, WINDOWS)


class TestStrictRsaVerification(unittest.TestCase):
    def test_roundtrip_with_runtime_key(self):
        key = runtime_key()
        message = b"factory-manifest"
        sig = rsa_test_keys.sign_pkcs1_v15_sha256(key, message)
        self.assertTrue(ecm.rsa_pkcs1_v15_sha256_verify(key.modulus, 65537, message, sig))
        self.assertFalse(ecm.rsa_pkcs1_v15_sha256_verify(key.modulus, 65537, b"other", sig))
        self.assertEqual(len(sig), 256)

    def test_signature_length_must_equal_modulus_length(self):
        key = runtime_key()
        sig = rsa_test_keys.sign_pkcs1_v15_sha256(key, b"m")
        self.assertFalse(ecm.rsa_pkcs1_v15_sha256_verify(key.modulus, 65537, b"m", sig[1:]))
        self.assertFalse(ecm.rsa_pkcs1_v15_sha256_verify(key.modulus, 65537, b"m", b"\0" + sig))
        self.assertFalse(ecm.rsa_pkcs1_v15_sha256_verify(key.modulus, 65537, b"m", b""))

    def test_signature_not_less_than_modulus_is_rejected(self):
        key = runtime_key()
        k = key.k
        self.assertFalse(ecm.rsa_pkcs1_v15_sha256_verify(key.modulus, 65537, b"m", key.modulus))
        self.assertFalse(ecm.rsa_pkcs1_v15_sha256_verify(key.modulus, 65537, b"m", b"\xff" * k))
        # s + n is congruent to a valid s, so only the s >= n rule rejects it.
        for i in range(200):
            message = b"m%d" % i
            s = int.from_bytes(rsa_test_keys.sign_pkcs1_v15_sha256(key, message), "big")
            if s + key.n < 256 ** k:
                alias = (s + key.n).to_bytes(k, "big")
                self.assertEqual(pow(int.from_bytes(alias, "big"), 65537, key.n),
                                 pow(s, 65537, key.n))
                self.assertFalse(ecm.rsa_pkcs1_v15_sha256_verify(key.modulus, 65537, message,
                                                                 alias))
                break
        else:
            self.fail("no s + n alias found that fits in k bytes")

    def test_exponent_other_than_65537_is_rejected(self):
        key3 = runtime_key("e3", 2048, 3)
        sig = rsa_test_keys.sign_pkcs1_v15_sha256(key3, b"m")
        self.assertEqual(pow(int.from_bytes(sig, "big"), 3, key3.n).to_bytes(256, "big"),
                         rsa_test_keys.emsa_pkcs1_v15_sha256(b"m", 256))  # the signature is valid
        self.assertFalse(ecm.rsa_pkcs1_v15_sha256_verify(key3.modulus, 3, b"m", sig))
        self.assertEqual(code_of(ecm.PublicSigningKey, "k3", key3.modulus, b"\x00\x00\x03", 0, 9),
                         "RSA_EXPONENT_REJECTED")
        key = runtime_key()
        self.assertEqual(code_of(ecm.PublicSigningKey, "k", key.modulus, b"\x01\x00\x00\x01", 0, 9),
                         "RSA_EXPONENT_REJECTED")
        self.assertEqual(code_of(ecm.PublicSigningKey, "k", key.modulus, b"\x01\x00", 0, 9),
                         "INVALID_PINNED_KEY")
        ok = ecm.PublicSigningKey("k", key.modulus, b"\x00\x01\x00\x01", 0, 9)  # 4-byte 65537
        self.assertEqual(int.from_bytes(ok.exponent, "big"), 65537)

    def test_modulus_under_2048_bits_is_rejected(self):
        small = runtime_key("1024", 1024)
        sig = rsa_test_keys.sign_pkcs1_v15_sha256(small, b"m")
        self.assertFalse(ecm.rsa_pkcs1_v15_sha256_verify(small.modulus, 65537, b"m", sig))
        self.assertEqual(code_of(ecm.PublicSigningKey, "s", small.modulus, small.exponent, 0, 9),
                         "INVALID_PINNED_KEY")  # Engine rule: < 256 modulus bytes
        short = runtime_key("2044", 2044)  # 256 bytes (passes the Engine byte rule) but 2044 bits
        self.assertEqual(len(short.modulus), 256)
        sig = rsa_test_keys.sign_pkcs1_v15_sha256(short, b"m")
        self.assertFalse(ecm.rsa_pkcs1_v15_sha256_verify(short.modulus, 65537, b"m", sig))
        self.assertEqual(code_of(ecm.PublicSigningKey, "s", short.modulus, short.exponent, 0, 9),
                         "RSA_MODULUS_REJECTED")
        key = runtime_key()
        self.assertEqual(code_of(ecm.PublicSigningKey, "z", b"\0" + key.modulus, key.exponent,
                                 0, 9), "RSA_MODULUS_REJECTED")

    def test_bleichenbacher_low_exponent_forgery_is_rejected(self):
        key3 = runtime_key("e3", 2048, 3)
        k = key3.k
        message = b"forged manifest"
        digest = hashlib.sha256(message).digest()
        prefix = (b"\x00\x01" + b"\xff" * 8 + b"\x00" + ecm.SHA256_DIGEST_INFO_PREFIX + digest)
        garbage_bits = 8 * (k - len(prefix))
        target = int.from_bytes(prefix, "big") << garbage_bits
        s = _icbrt(target + (1 << garbage_bits) - 1)
        if s ** 3 < target:
            s += 1
        forged = s.to_bytes(k, "big")
        em = pow(s, 3, key3.n).to_bytes(k, "big")
        self.assertTrue(em.startswith(prefix))            # the forgery is real ...
        self.assertTrue(_sloppy_parse_verify(em, digest))  # ... and fools a padding parser
        self.assertNotEqual(em, ecm.expected_pkcs1_v15_sha256(message, k))
        self.assertFalse(ecm.rsa_pkcs1_v15_sha256_verify(key3.modulus, 3, message, forged))
        self.assertFalse(ecm.rsa_pkcs1_v15_sha256_verify(key3.modulus, 65537, message, forged))

    def test_alternative_encodings_are_rejected(self):
        key = runtime_key()
        k = key.k
        message = b"m"
        digest = hashlib.sha256(message).digest()
        no_null = bytes.fromhex("302f300b0609608648016503040201") + b"\x04\x20" + digest
        sha1_like = bytes.fromhex("3021300906052b0e03021a05000414") + digest[:20]
        for t in (no_null, sha1_like, ecm.SHA256_DIGEST_INFO_PREFIX + digest[:-1] + b"\0"):
            em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
            self.assertFalse(ecm.rsa_pkcs1_v15_sha256_verify(key.modulus, 65537, message,
                                                             key.sign_encoded(em)))
        good = rsa_test_keys.emsa_pkcs1_v15_sha256(message, k)
        block_type_2 = b"\x00\x02" + good[2:]
        self.assertFalse(ecm.rsa_pkcs1_v15_sha256_verify(key.modulus, 65537, message,
                                                         key.sign_encoded(block_type_2)))

    def test_garbage_inputs_never_raise(self):
        key = runtime_key()
        for args in ((None, 65537, b"m", b"x"), (key.modulus, "65537", b"m", b"x"),
                     (key.modulus, 65537, None, b"\1" * 256), (key.modulus, 65537, b"m", None),
                     (b"", 65537, b"m", b""), (b"\0" + key.modulus, 65537, b"m", b"\1" * 257)):
            self.assertFalse(ecm.rsa_pkcs1_v15_sha256_verify(*args))


def _icbrt(n: int) -> int:
    x = 1 << ((n.bit_length() + 2) // 3)
    while True:
        y = (2 * x + n // (x * x)) // 3
        if y >= x:
            break
        x = y
    while x ** 3 > n:
        x -= 1
    while (x + 1) ** 3 <= n:
        x += 1
    return x


def _sloppy_parse_verify(em: bytes, digest: bytes) -> bool:
    """A deliberately WRONG padding parser (the class of bug the strict compare prevents)."""
    if em[:2] != b"\x00\x01":
        return False
    i = 2
    while i < len(em) and em[i] == 0xFF:
        i += 1
    if em[i] != 0:
        return False
    body = em[i + 1:]
    return body[:19] == ecm.SHA256_DIGEST_INFO_PREFIX and body[19:51] == digest


class TestCanonicalCodec(unittest.TestCase):
    def setUp(self):
        self.manifest, self.canonical, _ = build(files={
            "levels/b.json": (ecm.KIND_JSON, b"{}"), "levels/a.csv": (ecm.KIND_LEVELS_CSV, b"1,2"),
            "cat/catalog.json": (ecm.KIND_ADDRESSABLES_CATALOG, b"[]"),
            "bundles/x.bundle": (ecm.KIND_ADDRESSABLES_BUNDLE, b"UnityFS")},
            meta=(ecm.MetaCommand("Coral_Rescue", "rcpt-2", ecm.META_EVENT, "ev1", True),
                  ecm.MetaCommand("Coral_Rescue", "rcpt-1", ecm.META_DISABLED_LEVEL, "lv9", False)))

    def lines(self) -> list[str]:
        return self.canonical.decode("ascii").split("\n")[:-1]

    def encode(self, lines: list[str]) -> bytes:
        return ("\n".join(lines) + "\n").encode("ascii")

    def test_roundtrip_is_byte_identical_and_sorted(self):
        parsed = ecm.parse_canonical(self.canonical)
        self.assertEqual(parsed, self.manifest)
        self.assertEqual(parsed.canonical_bytes(), self.canonical)
        self.assertEqual([e.path for e in parsed.entries], sorted(e.path for e in parsed.entries))
        self.assertEqual([m.source_receipt_id for m in parsed.meta_commands], ["rcpt-1", "rcpt-2"])
        self.assertEqual(self.lines()[0], "MATCH3-CONTENT-V1")
        self.assertEqual(self.manifest.partition_key, "Coral_Rescue/0/0")

    def test_noncanonical_forms_are_rejected(self):
        lines = self.lines()
        cases = {
            "leading zero": (2, "01"),
            "unsorted entries": None,
            "negative": (2, "-1"),
            "int32 overflow": (2, "2147483648"),
            "plus sign": (6, "+1"),
            "unicode digit": (2, "١"),
            "whitespace": (12, " 4"),
        }
        for name, change in cases.items():
            with self.subTest(name):
                mutated = list(lines)
                if change is None:
                    i = 13
                    mutated[i:i + 4], mutated[i + 4:i + 8] = mutated[i + 4:i + 8], mutated[i:i + 4]
                else:
                    mutated[change[0]] = change[1]
                data = "\n".join(mutated).encode("utf-8") + b"\n"
                self.assertRaises(ecm.ContentManifestError, ecm.parse_canonical, data)
        self.assertEqual(code_of(ecm.parse_canonical, self.encode(lines[:1] + ["01"] + lines[2:])),
                         "NOT_CANONICAL_SIGNED_FORM")

    def test_framing_rejections(self):
        c = self.canonical
        expectations = [
            (c[:-1], "MANIFEST_MUST_END_IN_NEWLINE"),
            (c.replace(b"\n", b"\r\n"), "INVALID_MAGIC_OR_FIELDS"),
            (c + b"\n", "MALFORMED_META_COUNT"),
            (b"MATCH3-CONTENT-V2" + c[17:], "INVALID_MAGIC_OR_FIELDS"),
            (b"\xef\xbb\xbf" + c, "INVALID_MAGIC_OR_FIELDS"),
            (c[:30] + b"\xff" + c[31:], "INVALID_MANIFEST_UTF8"),
            (b"MATCH3-CONTENT-V1\n1\n", "INVALID_MANIFEST_BYTE_LENGTH"),
            (c + b"x" * (ecm.MAXIMUM_CANONICAL_BYTES), "INVALID_MANIFEST_BYTE_LENGTH"),
            (("MATCH3-CONTENT-V1\n" * 13).encode(), "INVALID_MAGIC_OR_FIELDS"),
            (("MATCH3-CONTENT-V1\n" * 14).encode(), "NONCANONICAL_INTEGER"),
        ]
        for data, expected in expectations:
            with self.subTest(data=data[:40]):
                self.assertEqual(code_of(ecm.parse_canonical, data), expected)
        self.assertEqual(code_of(ecm.parse_canonical, "text"), "MANIFEST_NOT_BYTES")

    def test_count_and_bit_rejections(self):
        lines = self.lines()
        mutated = list(lines)
        mutated[12] = "0"
        self.assertEqual(code_of(ecm.parse_canonical, self.encode(mutated)), "INVALID_ENTRY_COUNT")
        mutated[12] = "257"
        self.assertEqual(code_of(ecm.parse_canonical, self.encode(mutated)), "INVALID_ENTRY_COUNT")
        mutated = list(lines)
        mutated[12 + 1 + 16] = "3"
        self.assertEqual(code_of(ecm.parse_canonical, self.encode(mutated)), "MALFORMED_META_COUNT")
        mutated = list(lines)
        mutated[-1] = "2"
        self.assertEqual(code_of(ecm.parse_canonical, self.encode(mutated)), "INVALID_META_BIT")
        self.assertEqual(code_of(ecm.parse_canonical, self.encode(lines[:-1])),
                         "MALFORMED_META_COUNT")


class TestManifestRules(unittest.TestCase):
    def test_engine_enum_and_identity_rules(self):
        self.assertEqual(code_of(build, platform=3), "UNKNOWN_PLATFORM_OR_CHANNEL")
        self.assertEqual(code_of(build, channel=3), "UNKNOWN_PLATFORM_OR_CHANNEL")
        self.assertEqual(code_of(build, game="Unknown_Game"), "UNKNOWN_GAME")
        self.assertEqual(code_of(build, release="bad id"), "UNSAFE_RELEASE_OR_KEY_ID")
        self.assertEqual(code_of(build, key_id="k" * 97), "UNSAFE_RELEASE_OR_KEY_ID")
        self.assertEqual(code_of(build, sequence=0), "SEQUENCE_OUT_OF_RANGE")
        build(release="r" * 96, key_id="A-z_0.9")
        m, c, _ = build(channel=RELEASE)  # the Engine contract has Release; the Factory refuses it
        self.assertEqual(ecm.parse_canonical(c).channel, RELEASE)

    def test_schema_engine_bounds_and_time_window(self):
        self.assertEqual(code_of(ecm.ContentManifest, "Coral_Rescue", 0, 0, "r", "k",
                                 ecm.EngineVersion(1, 0, 0), ecm.EngineVersion(1, 0, 0), 0, 1,
                                 build()[0].entries, 2), "UNSUPPORTED_SCHEMA")
        self.assertEqual(code_of(build, min_v="2.0.0", max_v="2.0.0"), "INVALID_ENGINE_BOUNDS")
        self.assertEqual(code_of(build, min_v="0.9.0"), "INVALID_ENGINE_BOUNDS")
        self.assertEqual(code_of(build, min_v="1.2.0", max_v="1.1.0"), "INVALID_ENGINE_BOUNDS")
        self.assertEqual(code_of(build, issued=10, expires=10), "INVALID_TIME_BOUNDS")
        self.assertEqual(code_of(build, issued=0, expires=366 * 86400 + 1), "INVALID_TIME_BOUNDS")
        build(issued=0, expires=366 * 86400)
        self.assertEqual(code_of(build, issued=-1), "INVALID_TIME_BOUNDS")

    def test_path_rules_mirror_engine(self):
        bad = ["../x.json", "a/../x.json", "./x.json", "/x.json", "x.json/", "a//x.json",
               "a\\x.json", "C:x.json", "a%2ex.json", "a./x.json", "con.json", "CON.json",
               "a/nul.txt.json", "LPT1.json", "com9.json", "a b.json", "é.json",
               "x" * 90 + "/" + "y" * 85 + ".json", "x" * 92 + ".json", "seg" + "s" * 94 + "/x.json"]
        for path in bad:
            with self.subTest(path=path):
                self.assertFalse(ecm.is_safe_path(path))
                self.assertEqual(code_of(build, files={path: (ecm.KIND_JSON, b"{}")}),
                                 "UNSAFE_PATH_OR_KIND")
        for path in ("com0.json", "lpt.json", "a.b/c.json", "x" * 90 + "/" + "y" * 84 + ".json",
                     "x" * 91 + ".json", "consoles.json"):
            with self.subTest(path=path):
                self.assertTrue(ecm.is_safe_path(path))
        # Kind/extension binding, including the Engine's no-dot edge (whole path = extension).
        self.assertTrue(ecm.allowed_kind_path(ecm.KIND_JSON, "json"))
        self.assertTrue(ecm.allowed_kind_path(ecm.KIND_ADDRESSABLES_CATALOG, "c.json"))
        self.assertFalse(ecm.allowed_kind_path(ecm.KIND_LEVELS_CSV, "a.json"))
        self.assertFalse(ecm.allowed_kind_path(ecm.KIND_ADDRESSABLES_BUNDLE, "a.JSON"))
        self.assertFalse(ecm.allowed_kind_path(4, "a.json"))
        self.assertFalse(ecm.allowed_kind_path(True, "a.json"))

    def test_entry_and_package_limits(self):
        self.assertEqual(code_of(ecm.ContentEntry, "a.json", 0, 0, "0" * 64),
                         "ENTRY_LENGTH_OUT_OF_RANGE")
        self.assertEqual(code_of(ecm.ContentEntry, "a.json", 0, ecm.FILE_BYTE_LIMIT + 1, "0" * 64),
                         "ENTRY_LENGTH_OUT_OF_RANGE")
        self.assertEqual(code_of(ecm.ContentEntry, "a.json", 0, 1, "A" * 64),
                         "ENTRY_SHA256_NOT_LOWER_HEX")
        big = tuple(ecm.ContentEntry(f"f{i}.json", 0, ecm.FILE_BYTE_LIMIT, "0" * 64)
                    for i in range(5))
        v = ecm.EngineVersion(1, 0, 0)
        self.assertEqual(code_of(ecm.ContentManifest, "Coral_Rescue", 0, 0, "r", "k", v, v, 0, 9,
                                 big), "PACKAGE_BYTE_BUDGET_EXCEEDED")
        dup = (ecm.ContentEntry("A.json", 0, 1, "0" * 64), ecm.ContentEntry("a.json", 0, 1, "0" * 64))
        self.assertEqual(code_of(ecm.ContentManifest, "Coral_Rescue", 0, 0, "r", "k", v, v, 0, 9,
                                 dup), "EMPTY_DUPLICATE_OR_OVERSIZED_ENTRIES")
        self.assertEqual(code_of(ecm.ContentManifest, "Coral_Rescue", 0, 0, "r", "k", v, v, 0, 9,
                                 ()), "EMPTY_DUPLICATE_OR_OVERSIZED_ENTRIES")
        many = tuple(ecm.ContentEntry(f"f{i}.json", 0, 1, "0" * 64) for i in range(257))
        self.assertEqual(code_of(ecm.ContentManifest, "Coral_Rescue", 0, 0, "r", "k", v, v, 0, 9,
                                 many), "EMPTY_DUPLICATE_OR_OVERSIZED_ENTRIES")
        ecm.ContentManifest("Coral_Rescue", 0, 0, "r", "k", v, v, 0, 9, many[:256])

    def test_meta_command_rules(self):
        M = ecm.MetaCommand
        self.assertEqual(code_of(build, meta=(M("Wonder_Pop", "r1", 0, "n", True),)),
                         "INVALID_META_DECLARATIONS")
        self.assertEqual(code_of(build, meta=(M("Coral_Rescue", "r1", 0, "n", True),
                                              M("Coral_Rescue", "r1", 1, "n", True))),
                         "INVALID_META_DECLARATIONS")
        self.assertEqual(code_of(build, meta=(M("Coral_Rescue", "r1", 0, "n", True),
                                              M("Coral_Rescue", "r2", 0, "n", False))),
                         "INVALID_META_DECLARATIONS")
        self.assertEqual(code_of(M, "Coral_Rescue", "r" * 121, 0, "n", True), "UNSAFE_META_COMMAND")
        self.assertEqual(code_of(M, "Coral_Rescue", "r", 4, "n", True), "UNSAFE_META_COMMAND")
        M("Coral_Rescue", "r" * 120, ecm.META_OFFER, "n", True)


class TestStagerPlannerAndBootstrap(unittest.TestCase):
    def setUp(self):
        self.keys = [public_key(runtime_key(), "lfx-test")]

    def staged(self, sequence: int, body: bytes = b'{"v":1}', **kw):
        manifest, canonical, files = build(release=f"lfx-r{sequence}", sequence=sequence,
                                           files={"levels/pack.json": (ecm.KIND_JSON, body)}, **kw)
        sig = sign(canonical)
        return ecm.verify_complete(manifest, sig, self.keys, "Coral_Rescue", ANDROID, DEV, ENGINE,
                                   NOW, files), canonical, sig, files

    def test_stager_rehashes_every_file(self):
        manifest, canonical, files = build(files={"levels/pack.json": (0, b"{}"),
                                                  "levels/l.csv": (1, b"a,b")})
        sig = sign(canonical)
        run = lambda f: code_of(ecm.verify_complete, manifest, sig, self.keys,  # noqa: E731
                                "Coral_Rescue", ANDROID, DEV, ENGINE, NOW, f)
        self.assertEqual(run({"levels/pack.json": b"{}"}), "INCOMPLETE_EXTRA_OR_UNSAFE_STAGED_PATHS")
        self.assertEqual(run({**files, "x.json": b"{}"}), "INCOMPLETE_EXTRA_OR_UNSAFE_STAGED_PATHS")
        self.assertEqual(run({"levels/pack.json": b"{}", "../l.csv": b"a,b"}),
                         "INCOMPLETE_EXTRA_OR_UNSAFE_STAGED_PATHS")
        self.assertEqual(run({"levels/pack.json": b"[]", "levels/l.csv": b"a,b"}),
                         "MISSING_OR_CORRUPTED_STAGED_PAYLOAD")
        self.assertEqual(run({"levels/pack.json": b"{} ", "levels/l.csv": b"a,b"}),
                         "MISSING_OR_CORRUPTED_STAGED_PAYLOAD")
        release = ecm.verify_complete(manifest, sig, self.keys, "Coral_Rescue", ANDROID, DEV,
                                      ENGINE, NOW, files)
        self.assertTrue(ecm.can_skip_download(manifest.entries[0], files[manifest.entries[0].path]))
        self.assertFalse(ecm.can_skip_download(manifest.entries[0], b"x"))
        self.assertEqual(len(release.file_digests), 2)

    def test_executable_and_non_json_payloads_are_refused(self):
        for body, kind, path, expected in ((b"MZ\x90", 3, "b.bundle", "EXECUTABLE_PAYLOAD"),
                                           (b"\x7fELF", 3, "b.bundle", "EXECUTABLE_PAYLOAD"),
                                           (b"#!/bin/sh", 1, "l.csv", "EXECUTABLE_PAYLOAD"),
                                           (b"  x", 0, "a.json", "EXPECTED_JSON_PAYLOAD"),
                                           (b" \t\r\n", 2, "c.json", "EXPECTED_JSON_PAYLOAD")):
            manifest, canonical, files = build(files={path: (kind, body)})
            self.assertEqual(code_of(ecm.verify_complete, manifest, sign(canonical), self.keys,
                                     "Coral_Rescue", ANDROID, DEV, ENGINE, NOW, files), expected)

    def test_trust_registry_bounds(self):
        manifest, canonical, files = build()
        sig = sign(canonical)
        many = [public_key(runtime_key(), f"k{i}") for i in range(17)]
        self.assertEqual(code_of(ecm.verify_manifest, manifest, sig, many, "Coral_Rescue",
                                 ANDROID, DEV, ENGINE, NOW), "INVALID_TRUST_REGISTRY")
        dup = [public_key(runtime_key(), "lfx-test"), public_key(runtime_key(), "lfx-test")]
        self.assertEqual(code_of(ecm.verify_manifest, manifest, sig, dup, "Coral_Rescue",
                                 ANDROID, DEV, ENGINE, NOW), "INVALID_TRUST_REGISTRY")
        self.assertEqual(code_of(ecm.verify_manifest, manifest, b"", self.keys, "Coral_Rescue",
                                 ANDROID, DEV, ENGINE, NOW), "SIGNATURE_MISSING")
        not_yet = [public_key(runtime_key(), "lfx-test", not_before=NOW + 1, not_after=NOW + 9)]
        self.assertEqual(code_of(ecm.verify_manifest, manifest, sig, not_yet, "Coral_Rescue",
                                 ANDROID, DEV, ENGINE, NOW), "SIGNING_KEY_MISSING_EXPIRED_OR_REVOKED")
        rogue = [public_key(runtime_key("rogue"), "lfx-test")]
        self.assertEqual(code_of(ecm.verify_manifest, manifest, sig, rogue, "Coral_Rescue",
                                 ANDROID, DEV, ENGINE, NOW), "SIGNATURE_VERIFICATION_FAILED")

    def test_promote_no_update_downgrade_and_partition(self):
        r1, *_ = self.staged(1)
        r2, *_ = self.staged(2, b'{"v":2}')
        state = ecm.ReleaseState("Coral_Rescue", ANDROID, DEV)
        plan = ecm.promote(state, r1)
        self.assertEqual((plan.applied, plan.status_key), (True, "patch.verified_ready"))
        plan = ecm.promote(plan.result, r2)
        state = plan.result
        self.assertEqual((state.active, state.previous_valid, state.highest_sequence), (r2, r1, 2))
        same = ecm.promote(state, r2)
        self.assertEqual((same.applied, same.status_key, same.result), (False, "patch.no_update",
                                                                        state))
        self.assertEqual(code_of(ecm.promote, state, r1), "DOWNGRADE_OR_SEQUENCE_REUSE_REFUSED")
        r2b, *_ = self.staged(2, b'{"v":"2b"}')
        self.assertEqual(code_of(ecm.promote, state, r2b), "DOWNGRADE_OR_SEQUENCE_REUSE_REFUSED")
        foreign = ecm.ReleaseState("Coral_Rescue", IOS, DEV)
        self.assertEqual(code_of(ecm.promote, foreign, r1), "FOREIGN_RELEASE_PARTITION")

    def test_rollback_restores_last_known_good_and_keeps_high_water(self):
        r1, *_ = self.staged(1)
        r2, *_ = self.staged(2, b'{"v":2}')
        state = ecm.promote(ecm.promote(ecm.ReleaseState("Coral_Rescue", ANDROID, DEV), r1).result,
                            r2).result
        self.assertEqual(code_of(ecm.recover_from_invalid_active, state, "lfx-r1"),
                         "ROLLBACK_NEEDS_IDENTIFIED_INVALID_ACTIVE_AND_PRIOR_RELEASE")
        plan = ecm.recover_from_invalid_active(state, "lfx-r2")
        self.assertEqual(plan.status_key, "patch.restored_last_known_good")
        self.assertEqual((plan.result.active, plan.result.previous_valid,
                          plan.result.highest_sequence), (r1, None, 2))
        self.assertEqual(code_of(ecm.recover_from_invalid_active, plan.result, "lfx-r1"),
                         "ROLLBACK_NEEDS_IDENTIFIED_INVALID_ACTIVE_AND_PRIOR_RELEASE")
        self.assertEqual(code_of(ecm.promote, plan.result, r2),
                         "DOWNGRADE_OR_SEQUENCE_REUSE_REFUSED")

    def test_release_state_invariants_and_offline_selection(self):
        r1, *_ = self.staged(1)
        r2, *_ = self.staged(2, b'{"v":2}')
        self.assertEqual(code_of(ecm.ReleaseState, "Coral_Rescue", ANDROID, DEV, r2, None, 1),
                         "ACTIVE_FOREIGN_OR_NEWER_THAN_HIGH_WATER")
        self.assertEqual(code_of(ecm.ReleaseState, "Coral_Rescue", IOS, DEV, r1, None, 1),
                         "ACTIVE_FOREIGN_OR_NEWER_THAN_HIGH_WATER")
        self.assertEqual(code_of(ecm.ReleaseState, "Coral_Rescue", ANDROID, DEV, None, r2, 1),
                         "FALLBACK_FOREIGN_OR_NEWER_THAN_HIGH_WATER")
        self.assertEqual(code_of(ecm.ReleaseState, "Nope", ANDROID, DEV),
                         "INVALID_RELEASE_STATE_NAMESPACE")
        empty = ecm.ReleaseState("Coral_Rescue", ANDROID, DEV)
        self.assertEqual(ecm.select_offline(empty, r1), r1)
        self.assertEqual(code_of(ecm.select_offline, empty, None),
                         "NO_VERIFIED_OFFLINE_STARTER_OR_LAST_KNOWN_GOOD")
        self.assertEqual(code_of(ecm.select_offline, ecm.ReleaseState("Coral_Rescue", IOS, DEV),
                                 r1), "NO_VERIFIED_OFFLINE_STARTER_OR_LAST_KNOWN_GOOD")
        both = ecm.ReleaseState("Coral_Rescue", ANDROID, DEV, r2, r1, 2)
        self.assertEqual(ecm.select_offline(both, None), r2)
        self.assertEqual(ecm.select_offline(ecm.ReleaseState("Coral_Rescue", ANDROID, DEV, None,
                                                             r1, 2), None), r1)

    def test_offline_bootstrap_reverifies_and_falls_back(self):
        r1, *_ = self.staged(1)
        r2, *_ = self.staged(2, b'{"v":2}')
        state = ecm.ReleaseState("Coral_Rescue", ANDROID, DEV, r2, r1, 2)
        self.assertEqual(ecm.offline_bootstrap_select(state, None, self.keys, ENGINE, NOW), r2)
        revoked = [public_key(runtime_key(), "lfx-test", revoked=True)]
        starter = engine_starter(ANDROID)
        chosen = ecm.offline_bootstrap_select(state, starter,
                                              revoked + [pinned_keys()["m11-mobile-qa"]],
                                              ENGINE, NOW)
        self.assertEqual(chosen.manifest.release_id, "m11-mobile-neutral-v1")
        self.assertEqual(code_of(ecm.offline_bootstrap_select, state, None, revoked, ENGINE, NOW),
                         "NO_USABLE_SIGNED_CONTENT_OR_STARTER")
        # Time moves on: the active release expired, the older one is still valid (Engine
        # RemoteOfflineBootstrap re-verifies on every launch).
        short, *_ = self.staged(3, b'{"v":3}', expires=NOW + 60)
        long_lived, *_ = self.staged(2, b'{"v":2}', expires=NOW + 10 * 86400)
        mixed = ecm.ReleaseState("Coral_Rescue", ANDROID, DEV, short, long_lived, 3)
        self.assertEqual(ecm.offline_bootstrap_select(mixed, None, self.keys, ENGINE, NOW), short)
        self.assertEqual(ecm.offline_bootstrap_select(mixed, None, self.keys, ENGINE, NOW + 60),
                         long_lived)


class TestConstructorBoundsAndSealedReleases(unittest.TestCase):
    INT32_MAX, INT64_MAX = 2**31 - 1, 2**63 - 1

    def setUp(self):
        self.keys = [public_key(runtime_key(), "lfx-test")]
        manifest, canonical, files = build()
        self.release = ecm.verify_complete(manifest, sign(canonical), self.keys, "Coral_Rescue",
                                           ANDROID, DEV, ENGINE, NOW, files)

    def test_engine_version_int32_bounds(self):
        ecm.EngineVersion(self.INT32_MAX, 0, self.INT32_MAX)
        for parts in ((self.INT32_MAX + 1, 0, 0), (1, self.INT32_MAX + 1, 0), (1, 0, 2**40),
                      (-1, 0, 0), (True, 0, 0), (1.0, 0, 0)):
            self.assertEqual(code_of(ecm.EngineVersion, *parts), "INVALID_ENGINE_VERSION")
        lines = build()[1].decode().split("\n")
        lines[9] = "1.0.2147483648"
        self.assertEqual(code_of(ecm.parse_canonical, "\n".join(lines).encode()),
                         "NONCANONICAL_INTEGER")

    def test_manifest_int64_and_int32_bounds(self):
        m, c, _ = build(sequence=self.INT64_MAX)
        self.assertEqual(ecm.parse_canonical(c).sequence, self.INT64_MAX)
        self.assertEqual(code_of(build, sequence=self.INT64_MAX + 1), "SEQUENCE_OUT_OF_RANGE")
        self.assertEqual(code_of(build, sequence=True), "SEQUENCE_OUT_OF_RANGE")
        build(issued=self.INT64_MAX - 10, expires=self.INT64_MAX)
        self.assertEqual(code_of(build, issued=self.INT64_MAX - 10, expires=self.INT64_MAX + 1),
                         "INVALID_TIME_BOUNDS")
        self.assertEqual(code_of(build, issued=False, expires=10), "INVALID_TIME_BOUNDS")
        self.assertEqual(code_of(build, platform=True), "UNKNOWN_PLATFORM_OR_CHANNEL")
        self.assertEqual(code_of(build, channel=False), "UNKNOWN_PLATFORM_OR_CHANNEL")
        v = ecm.EngineVersion(1, 0, 0)
        self.assertEqual(code_of(ecm.ContentManifest, "Coral_Rescue", 0, 0, "r", "k", v, v, 0, 9,
                                 build()[0].entries, True), "UNSUPPORTED_SCHEMA")
        self.assertEqual(code_of(ecm.ContentManifest, "Coral_Rescue", 0, 0, "r", "k", v, v, 0, 9,
                                 build()[0].entries, 2**32 + 1), "UNSUPPORTED_SCHEMA")

    def test_release_state_rejects_bool_and_out_of_range_namespace(self):
        for args in ((True, DEV, 0), (ANDROID, False, 0), (ANDROID, DEV, True),
                     (ANDROID, DEV, self.INT64_MAX + 1), (ANDROID, DEV, -1), (1.0, DEV, 0)):
            with self.subTest(args=args):
                platform, channel, highest = args
                self.assertEqual(code_of(ecm.ReleaseState, "Coral_Rescue", platform, channel,
                                         highest_sequence=highest),
                                 "INVALID_RELEASE_STATE_NAMESPACE")
        ecm.ReleaseState("Coral_Rescue", ANDROID, DEV, None, None, self.INT64_MAX)
        manifest = ecm.parse_canonical(build(platform=IOS)[1])
        self.assertEqual(code_of(manifest.require_compatible, "Coral_Rescue", True, DEV, ENGINE,
                                 NOW), "INCOMPATIBLE_GAME_PLATFORM_CHANNEL_VERSION_OR_TIME")
        manifest.require_compatible("Coral_Rescue", IOS, DEV, ENGINE, NOW)

    def test_verified_release_cannot_be_built_outside_verification(self):
        r = self.release
        self.assertTrue(ecm.is_sealed_release(r))
        self.assertEqual(code_of(ecm.VerifiedRelease, r.manifest, r.signature,
                                 r.signed_envelope_digest, dict(r.file_digests)),
                         "UNVERIFIED_RELEASE_REFUSED")
        self.assertEqual(code_of(ecm.VerifiedRelease, r.manifest, r.signature,
                                 r.signed_envelope_digest, dict(r.file_digests),
                                 r.verified_by, _seal=object()),
                         "UNVERIFIED_RELEASE_REFUSED")
        self.assertEqual(code_of(dataclasses.replace, r, signature=b"\0" * 256),
                         "UNVERIFIED_RELEASE_REFUSED")
        self.assertEqual(code_of(dataclasses.replace, r, file_digests={"x.json": "0" * 64}),
                         "UNVERIFIED_RELEASE_REFUSED")
        other, other_c, _ = build(sequence=2, release="lfx-r2")
        self.assertEqual(code_of(dataclasses.replace, r, manifest=other),
                         "UNVERIFIED_RELEASE_REFUSED")
        with self.assertRaises(TypeError):
            r.file_digests["levels/pack.json"] = "0" * 64

    def test_promote_and_state_refuse_tampered_releases(self):
        state = ecm.ReleaseState("Coral_Rescue", ANDROID, DEV)
        self.assertTrue(ecm.promote(state, self.release).applied)
        manifest2, canonical2, files2 = build(sequence=2, release="lfx-r2",
                                              files={"levels/pack.json": (0, b'{"v":2}')})
        forged = ecm.verify_complete(manifest2, sign(canonical2), self.keys, "Coral_Rescue",
                                     ANDROID, DEV, ENGINE, NOW, files2)
        object.__setattr__(forged, "signature", b"\0" * 256)  # simulated storage tampering
        self.assertFalse(ecm.is_sealed_release(forged))
        self.assertEqual(code_of(ecm.promote, state, forged), "UNVERIFIED_RELEASE_REFUSED")
        self.assertEqual(code_of(ecm.ReleaseState, "Coral_Rescue", ANDROID, DEV, forged, None, 2),
                         "UNVERIFIED_RELEASE_REFUSED")
        self.assertEqual(code_of(ecm.ReleaseState, "Coral_Rescue", ANDROID, DEV, None, forged, 2),
                         "UNVERIFIED_RELEASE_REFUSED")
        self.assertEqual(code_of(ecm.promote, state, "not a release"),
                         "UNVERIFIED_RELEASE_REFUSED")

    def test_consistent_digest_with_bad_signature_is_caught_by_rsa_recheck(self):
        manifest2, canonical2, files2 = build(sequence=2, release="lfx-r2",
                                              files={"levels/pack.json": (0, b'{"v":2}')})
        release = ecm.verify_complete(manifest2, sign(canonical2), self.keys, "Coral_Rescue",
                                      ANDROID, DEV, ENGINE, NOW, files2)
        bad = bytearray(release.signature)
        bad[100] ^= 0x01
        object.__setattr__(release, "signature", bytes(bad))
        object.__setattr__(release, "signed_envelope_digest",
                           hashlib.sha256(canonical2 + bytes(bad)).hexdigest())
        self.assertFalse(ecm.is_sealed_release(release))
        state = ecm.ReleaseState("Coral_Rescue", ANDROID, DEV)
        self.assertEqual(code_of(ecm.promote, state, release), "UNVERIFIED_RELEASE_REFUSED")
        swapped = ecm.verify_complete(manifest2, sign(canonical2), self.keys, "Coral_Rescue",
                                      ANDROID, DEV, ENGINE, NOW, files2)
        object.__setattr__(swapped, "verified_by", public_key(runtime_key("rogue"), "lfx-test"))
        self.assertEqual(code_of(ecm.promote, state, swapped), "UNVERIFIED_RELEASE_REFUSED")

    def test_seal_is_a_misuse_guard_not_a_trust_boundary(self):
        # Documented limitation: code that reaches the private seal can mint a release signed
        # by a key of its choosing, and promote() accepts it. The pinned-key re-verification in
        # offline_bootstrap_select is what rejects it.
        rogue = runtime_key("rogue")
        rogue_pub = public_key(rogue, "lfx-test")
        manifest2, canonical2, files2 = build(sequence=2, release="lfx-r2")
        sig = rsa_test_keys.sign_pkcs1_v15_sha256(rogue, canonical2)
        forged = ecm.VerifiedRelease(manifest2, sig, hashlib.sha256(canonical2 + sig).hexdigest(),
                                     {e.path: e.sha256 for e in manifest2.entries}, rogue_pub,
                                     _seal=ecm._SEAL)
        self.assertTrue(ecm.is_sealed_release(forged))
        state = ecm.promote(ecm.ReleaseState("Coral_Rescue", ANDROID, DEV), forged).result
        self.assertEqual(code_of(ecm.offline_bootstrap_select, state, None, self.keys, ENGINE,
                                 NOW), "NO_USABLE_SIGNED_CONTENT_OR_STARTER")
        # The rejection is the signature, not an unrelated rule: same key id, valid window and
        # bounds, but the RSA check under the pinned key fails.
        self.assertEqual(forged.manifest.key_id, self.keys[0].key_id)
        self.assertEqual(code_of(ecm.verify_manifest, forged.manifest, forged.signature,
                                 self.keys, "Coral_Rescue", ANDROID, DEV, ENGINE, NOW),
                         "SIGNATURE_VERIFICATION_FAILED")
        self.assertTrue(ecm.rsa_pkcs1_v15_sha256_verify(rogue.modulus, 65537, canonical2, sig))
        self.assertFalse(ecm.rsa_pkcs1_v15_sha256_verify(self.keys[0].modulus, 65537,
                                                         canonical2, sig))

    def test_rewriting_every_sealed_field_with_a_rogue_key_passes_the_guard(self):
        # Documented limitation (QA nit a): rewrite manifest, signature, digests and
        # verified_by together on a genuinely sealed release; only the bootstrap catches it.
        rogue = runtime_key("rogue")
        rogue_pub = public_key(rogue, "lfx-test")
        manifest2, canonical2, _ = build(sequence=2, release="lfx-r2")
        sig = rsa_test_keys.sign_pkcs1_v15_sha256(rogue, canonical2)
        tampered = self.release
        for name, value in (("manifest", manifest2), ("signature", sig),
                            ("signed_envelope_digest",
                             hashlib.sha256(canonical2 + sig).hexdigest()),
                            ("file_digests", {e.path: e.sha256 for e in manifest2.entries}),
                            ("verified_by", rogue_pub)):
            object.__setattr__(tampered, name, value)
        self.assertTrue(ecm.is_sealed_release(tampered))
        state = ecm.promote(ecm.ReleaseState("Coral_Rescue", ANDROID, DEV), tampered).result
        self.assertEqual(code_of(ecm.offline_bootstrap_select, state, None, self.keys, ENGINE,
                                 NOW), "NO_USABLE_SIGNED_CONTENT_OR_STARTER")
        self.assertEqual(code_of(ecm.verify_manifest, tampered.manifest, tampered.signature,
                                 self.keys, "Coral_Rescue", ANDROID, DEV, ENGINE, NOW),
                         "SIGNATURE_VERIFICATION_FAILED")


if __name__ == "__main__":
    unittest.main()
