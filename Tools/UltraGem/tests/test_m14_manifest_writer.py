"""LFX-M14-002: MATCH3-CONTENT-V1 manifest writer (m14_manifest_writer.py).

Positive evidence: the writer re-encodes the Engine's own Engine-signed Coral_Rescue starter
manifests byte-identically (vendored at Engine 74202f5, blob-pinned in
test_engine_content_manifest), so the Engine's signatures verify over the writer's bytes.
Factory-signed manifests use RSA keys generated at test runtime, in memory only
(tests/rsa_test_keys.py); no key is read from disk or the environment.
"""
from __future__ import annotations

import ast
import hashlib
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import engine_content_manifest as ecm  # noqa: E402
import m14_manifest_writer as writer  # noqa: E402
from test_engine_content_manifest import (  # noqa: E402
    ENGINE, NOW, code_of, engine_starter, pinned_keys, public_key, runtime_key)

DEV, FAMILY, RELEASE = ecm.CHANNEL_DEVELOPMENT, ecm.CHANNEL_FAMILY_TEST, ecm.CHANNEL_RELEASE


class Signer:
    """Test signer around a runtime in-memory key; counts signing calls."""

    def __init__(self, key_id: str = "lfx-writer-test", label: str = "writer"):
        self.key_id = key_id
        self._key = runtime_key(label)
        self.calls = 0

    @property
    def modulus(self) -> bytes:
        return self._key.modulus

    @property
    def exponent(self) -> bytes:
        return self._key.exponent

    def sign_encoded(self, em: bytes) -> bytes:
        self.calls += 1
        return self._key.sign_encoded(em)

    def public(self) -> ecm.PublicSigningKey:
        return public_key(self._key, self.key_id)


def spec(game="Coral_Rescue", platform=ecm.PLATFORM_ANDROID, channel=DEV, sequence=1,
         files=None, meta=(), key_id="lfx-writer-test") -> writer.ReleaseSpec:
    files = files or {"levels/pack.json": (ecm.KIND_JSON, json.dumps(
        {"levels": [1, 2, 3], "game": game}).encode())}
    return writer.ReleaseSpec(game, platform, channel, f"{game.lower()}-w{sequence}", sequence,
                              key_id, ecm.EngineVersion(1, 0, 0), ecm.EngineVersion(1, 1, 0),
                              NOW - 3600, NOW + 30 * 86400, files, tuple(meta))


def spec_from_engine(canonical: bytes, files: dict[str, bytes]) -> writer.ReleaseSpec:
    m = ecm.parse_canonical(canonical)
    return writer.ReleaseSpec(m.game_id, m.platform, m.channel, m.release_id, m.sequence,
                              m.key_id, m.min_engine, m.max_engine, m.issued_at, m.expires_at,
                              {e.path: (e.kind, files[e.path]) for e in m.entries},
                              m.meta_commands)


class TestEngineStarterReencode(unittest.TestCase):
    def test_engine_signed_coral_starters_reencode_byte_identically(self):
        keys = list(pinned_keys().values())
        for platform in ecm.PLATFORMS:
            with self.subTest(platform=platform):
                canonical, signature, files = engine_starter(platform)
                encoded = writer.encode(spec_from_engine(canonical, files))
                self.assertEqual(encoded, canonical)
                self.assertEqual(hashlib.sha256(encoded).digest(),
                                 hashlib.sha256(canonical).digest())
                manifest = ecm.parse_canonical(encoded)
                ecm.verify_manifest(manifest, signature, keys, "Coral_Rescue", platform,
                                    manifest.channel, ENGINE, NOW)
                state = ecm.ReleaseState("Coral_Rescue", platform, manifest.channel)
                selected = ecm.offline_bootstrap_select(state, (encoded, signature, files),
                                                        keys, ENGINE, NOW)
                self.assertEqual(selected.manifest.release_id, manifest.release_id)

    def test_engine_starter_cannot_be_resigned_on_release_channel(self):
        canonical, _, files = engine_starter(ecm.PLATFORM_ANDROID)
        m = ecm.parse_canonical(canonical)
        release_spec = writer.ReleaseSpec(m.game_id, m.platform, RELEASE, m.release_id,
                                          m.sequence, m.key_id, m.min_engine, m.max_engine,
                                          m.issued_at, m.expires_at,
                                          {e.path: (e.kind, files[e.path]) for e in m.entries})
        self.assertEqual(code_of(writer.encode, release_spec), "RELEASE_CHANNEL_REFUSED")


class TestRoundTrip(unittest.TestCase):
    def test_five_profiles_two_channels_three_platforms_round_trip(self):
        signer = Signer()
        for game in ecm.GAME_IDS:
            for channel in writer.WRITABLE_CHANNELS:
                for platform in ecm.PLATFORMS:
                    with self.subTest(game=game, channel=channel, platform=platform):
                        s = spec(game, platform, channel)
                        canonical, signature = writer.sign(s, signer)
                        manifest = ecm.parse_canonical(canonical)
                        ecm.verify_manifest(manifest, signature, [signer.public()], game,
                                            platform, channel, ENGINE, NOW)
                        files = {p: bytes(b) for p, (_, b) in s.files.items()}
                        state = ecm.ReleaseState(game, platform, channel)
                        selected = ecm.offline_bootstrap_select(
                            state, (canonical, signature, files), [signer.public()], ENGINE,
                            NOW)
                        self.assertEqual(selected.manifest.release_id, f"{game.lower()}-w1")
                        self.assertEqual(selected.signed_envelope_digest,
                                         ecm.sha256_hex(canonical + signature))

    def test_signature_is_deterministic_and_bound_to_the_bytes(self):
        signer = Signer()
        a = writer.sign(spec(), signer)
        self.assertEqual(a, writer.sign(spec(), signer))
        _, signature = a
        other, _ = writer.sign(spec(sequence=2), signer)
        manifest = ecm.parse_canonical(other)
        self.assertEqual(code_of(ecm.verify_manifest, manifest, signature, [signer.public()],
                                 "Coral_Rescue", ecm.PLATFORM_ANDROID, DEV, ENGINE, NOW),
                         "SIGNATURE_VERIFICATION_FAILED")

    def test_factory_signed_manifest_is_not_trusted_by_engine_qa_keys(self):
        canonical, signature = writer.sign(spec(), Signer())
        self.assertEqual(code_of(ecm.verify_manifest, ecm.parse_canonical(canonical), signature,
                                 list(pinned_keys().values()), "Coral_Rescue",
                                 ecm.PLATFORM_ANDROID, DEV, ENGINE, NOW),
                         "SIGNING_KEY_MISSING_EXPIRED_OR_REVOKED")


class TestRefusals(unittest.TestCase):
    def refused(self, s, signer=None):
        signer = signer or Signer()
        code = code_of(writer.sign, s, signer)
        self.assertEqual(signer.calls, 0, "refused before signing")
        return code

    def test_release_channel_is_refused(self):
        for platform in ecm.PLATFORMS:
            self.assertEqual(self.refused(spec(channel=RELEASE, platform=platform)),
                             "RELEASE_CHANNEL_REFUSED")
        self.assertEqual(self.refused(spec(channel=True)), "RELEASE_CHANNEL_REFUSED")

    def test_offer_meta_command_is_refused(self):
        offer = ecm.MetaCommand("Coral_Rescue", "rcpt-1", ecm.META_OFFER, "starter-pack", True)
        self.assertEqual(self.refused(spec(meta=(offer,))), "OFFER_METADATA_REFUSED")
        event = ecm.MetaCommand("Coral_Rescue", "rcpt-2", ecm.META_EVENT, "spring-event", True)
        canonical, _ = writer.sign(spec(meta=(event,)), Signer())
        self.assertEqual(ecm.parse_canonical(canonical).meta_commands[0].kind, ecm.META_EVENT)

    def test_offer_and_commerce_json_keys_are_refused(self):
        for doc in ({"offerId": "x"}, {"levels": [{"offer": 1}]}, {"price": 3},
                    {"meta": {"storeSku": "a"}}, {"purchaseFlow": True}):
            with self.subTest(doc=doc):
                files = {"levels/pack.json": (ecm.KIND_JSON, json.dumps(doc).encode())}
                self.assertEqual(self.refused(spec(files=files)),
                                 "OFFER_OR_COMMERCE_KEY_REFUSED")

    def test_invalid_inputs_are_refused(self):
        self.assertEqual(self.refused(spec(files={"levels/pack.json": (ecm.KIND_JSON, b"{")})),
                         "WRITER_JSON_INVALID")
        self.assertEqual(self.refused(spec(files={"levels/pack.json": (ecm.KIND_JSON, "{}")})),
                         "WRITER_FILE_INVALID")
        self.assertEqual(self.refused(spec(files={"../x.json": (ecm.KIND_JSON, b"{}")})),
                         "UNSAFE_PATH_OR_KIND")
        self.assertEqual(self.refused(spec(files={"bin/a.bundle": (
            ecm.KIND_ADDRESSABLES_BUNDLE, b"MZ\x90\x00")})), "EXECUTABLE_PAYLOAD")
        self.assertEqual(self.refused(spec(game="Unknown")), "UNKNOWN_GAME")
        self.assertEqual(self.refused(spec(key_id="other-key")), "WRITER_KEY_ID_MISMATCH")

    def test_bad_signers_never_produce_output(self):
        class Wrong(Signer):
            def sign_encoded(self, em):
                self.calls += 1
                return bytes(len(em))

        class Broken(Signer):
            def sign_encoded(self, em):
                raise RuntimeError("hsm offline")

        class SmallExponent(Signer):
            @property
            def exponent(self):
                return b"\x00\x00\x03"
        self.assertEqual(code_of(writer.sign, spec(), Wrong()), "SIGNATURE_VERIFICATION_FAILED")
        self.assertEqual(code_of(writer.sign, spec(), Broken()), "WRITER_SIGNING_FAILED")
        self.assertEqual(code_of(writer.sign, spec(), SmallExponent()), "RSA_EXPONENT_REJECTED")


class TestKeyPolicy(unittest.TestCase):
    def test_writer_has_no_key_loading_file_env_or_network_code(self):
        source = Path(writer.__file__).read_text(encoding="ascii")
        tree = ast.parse(source)
        imported = {alias.name.split(".")[0] for node in ast.walk(tree)
                    if isinstance(node, (ast.Import, ast.ImportFrom))
                    for alias in (node.names if isinstance(node, ast.Import)
                                  else [ast.alias(node.module or "")])}
        self.assertEqual(imported - {"__future__", "hashlib", "json", "dataclasses", "typing",
                                     "engine_content_manifest", "engine_envelope"}, set())
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | \
            {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        for banned in ("open", "environ", "getenv", "Path", "read_bytes", "read_text",
                       "load_pem_private_key", "urlopen", "socket", "subprocess", "print"):
            self.assertNotIn(banned, names)
        self.assertNotIn(b"-" * 5 + b"BEGIN", Path(writer.__file__).read_bytes())

    def test_receipt_holds_no_key_material(self):
        signer = Signer()
        s = spec()
        canonical, signature = writer.sign(s, signer)
        doc = writer.receipt(s, canonical, signature)
        text = json.dumps(doc)
        self.assertNotIn(signer.modulus.hex()[:32], text)
        self.assertNotIn(str(signer._key.d)[:32], text)
        self.assertEqual(doc["productionKeysStatus"], "BLOCKED_LFX_M14_006")
        self.assertIs(doc["productionAuthorized"], False)
        self.assertIs(doc["offerMetadataWritten"], False)
        self.assertEqual(doc["canonicalSha256"], hashlib.sha256(canonical).hexdigest())


if __name__ == "__main__":
    unittest.main()
