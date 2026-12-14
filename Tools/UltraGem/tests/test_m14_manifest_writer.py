"""LFX-M14-002: MATCH3-CONTENT-V1 manifest writer (m14_manifest_writer.py).

Positive evidence: the writer re-encodes the Engine's own Engine-signed Coral_Rescue starter
manifests byte-identically (vendored at Engine 74202f5, blob-pinned in
test_engine_content_manifest), so the Engine's signatures verify over the writer's bytes.
Factory-signed manifests use RSA keys generated at test runtime, in memory only
(tests/rsa_test_keys.py); no key is read from disk or the environment.
"""
from __future__ import annotations

import ast
import enum
import hashlib
import json
import sys
import unittest
from collections.abc import Mapping
from pathlib import Path
from unittest import mock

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

    def test_factory_key_id_is_absent_from_the_engine_qa_registry(self):
        # Refused by key-id lookup (no pinned key with the Factory key id), not by a signature
        # check; the same-id rogue-key case is in TestRogueKey.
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


class TestJsonBearingFiles(unittest.TestCase):
    """QA B1/B2 on db263af: every JSON-bearing file is checked, with a strict parser."""

    def refused(self, files):
        signer = Signer()
        code = code_of(writer.sign, spec(files=files), signer)
        self.assertEqual(signer.calls, 0)
        return code

    def test_b1_offer_key_in_an_addressables_catalog_is_refused(self):
        catalog = json.dumps({"m_InternalIds": ["a"], "offerId": "starter"}).encode()
        self.assertEqual(self.refused({"aa/catalog.json": (ecm.KIND_ADDRESSABLES_CATALOG,
                                                           catalog)}),
                         "OFFER_OR_COMMERCE_KEY_REFUSED")
        self.assertEqual(self.refused({"aa/catalog.json": (ecm.KIND_ADDRESSABLES_CATALOG,
                                                           b"{not json")}),
                         "WRITER_JSON_INVALID")
        clean = json.dumps({"m_InternalIds": ["a"]}).encode()
        canonical, _ = writer.sign(spec(files={"aa/catalog.json": (
            ecm.KIND_ADDRESSABLES_CATALOG, clean)}), Signer())
        self.assertEqual(ecm.parse_canonical(canonical).entries[0].kind,
                         ecm.KIND_ADDRESSABLES_CATALOG)

    def test_b1_json_bytes_of_any_kind_are_checked(self):
        doc = json.dumps({"price": 3}).encode()
        self.assertEqual(self.refused({"bundles/a.bundle": (ecm.KIND_ADDRESSABLES_BUNDLE, doc)}),
                         "OFFER_OR_COMMERCE_KEY_REFUSED")
        self.assertEqual(self.refused({"levels/a.csv": (ecm.KIND_LEVELS_CSV, b'[{"sku":1}]')}),
                         "OFFER_OR_COMMERCE_KEY_REFUSED")
        canonical, _ = writer.sign(spec(files={"levels/a.csv": (ecm.KIND_LEVELS_CSV,
                                                               b"id,moves\n1,20\n")}), Signer())
        self.assertEqual(ecm.parse_canonical(canonical).entries[0].kind, ecm.KIND_LEVELS_CSV)

    def test_b2_duplicate_keys_cannot_hide_an_offer_key(self):
        hidden = b'{"a":{"offer":1},"a":{}}'
        self.assertEqual(json.loads(hidden), {"a": {}})  # the plain parser hides the key
        for path, kind in (("levels/pack.json", ecm.KIND_JSON),
                           ("aa/catalog.json", ecm.KIND_ADDRESSABLES_CATALOG),
                           ("bundles/a.bundle", ecm.KIND_ADDRESSABLES_BUNDLE)):
            with self.subTest(kind=kind):
                self.assertEqual(self.refused({path: (kind, hidden)}),
                                 "WRITER_JSON_DUPLICATE_KEY")
        self.assertEqual(self.refused({"levels/pack.json": (ecm.KIND_JSON,
                                                            b'{"a":1,"a":1}')}),
                         "WRITER_JSON_DUPLICATE_KEY")

    def test_strict_parser_refuses_nan_and_deep_nesting(self):
        for data in (b'{"a":NaN}', b'{"a":Infinity}', b"[" * 200_000 + b"]" * 200_000):
            with self.subTest(data=data[:12]):
                self.assertEqual(self.refused({"levels/pack.json": (ecm.KIND_JSON, data)}),
                                 "WRITER_JSON_INVALID")
        deep = {"x": 0}
        for _ in range(5000):
            deep = {"n": deep}
        self.assertIsNone(writer._forbidden_json_key(deep))  # iterative walk, no recursion


class TestChannelAndSnapshot(unittest.TestCase):
    def test_channel_values_other_than_dev_or_family_test_are_refused(self):
        class Channel(enum.IntEnum):
            DEV = 0
        for channel in ("0", "1", Channel.DEV, 3, -1, 2 ** 70, None, 0.0, RELEASE, True):
            with self.subTest(channel=repr(channel)):
                signer = Signer()
                self.assertEqual(code_of(writer.sign, spec(channel=channel), signer),
                                 "RELEASE_CHANNEL_REFUSED")
                self.assertEqual(signer.calls, 0)

    def test_channel_and_offer_are_rechecked_on_the_encoded_manifest(self):
        offer = ecm.MetaCommand("Coral_Rescue", "rcpt-1", ecm.META_OFFER, "pack", True)
        with mock.patch.object(writer, "_check_policy", lambda s: None):
            self.assertEqual(code_of(writer.encode, spec(channel=RELEASE)),
                             "RELEASE_CHANNEL_REFUSED")
            self.assertEqual(code_of(writer.encode, spec(meta=(offer,))),
                             "OFFER_METADATA_REFUSED")

    def test_spec_files_are_read_once_and_the_snapshot_is_signed(self):
        clean = json.dumps({"levels": [1]}).encode()
        offer = json.dumps({"levels": [1], "offerId": "x"}).encode()

        class Shifty(Mapping):
            """Clean on the first read, an offer key on every later read (TOCTOU)."""
            reads = 0

            def __getitem__(self, key):
                return dict(self.items())[key]

            def __iter__(self):
                return iter(["levels/pack.json"])

            def __len__(self):
                return 1

            def items(self):
                Shifty.reads += 1
                data = clean if Shifty.reads == 1 else offer
                return [("levels/pack.json", (ecm.KIND_JSON, data))]
        canonical, _ = writer.sign(spec(files=Shifty()), Signer())
        self.assertEqual(Shifty.reads, 1)
        self.assertEqual(ecm.parse_canonical(canonical).entries[0].sha256,
                         hashlib.sha256(clean).hexdigest())


class TestRogueKey(unittest.TestCase):
    """Same key id as a pinned key, different modulus: refused."""

    def setUp(self):
        self.engine_keys = list(pinned_keys().values())
        self.rogue = Signer(key_id="m11-mobile-qa", label="rogue")

    def test_writer_refuses_a_signer_that_does_not_match_the_pinned_key(self):
        s = spec(key_id="m11-mobile-qa")
        self.assertEqual(code_of(writer.sign, s, self.rogue, trusted_keys=self.engine_keys),
                         "WRITER_SIGNER_NOT_PINNED")
        self.assertEqual(self.rogue.calls, 0)
        genuine = Signer()
        canonical, signature = writer.sign(spec(), genuine, trusted_keys=[genuine.public()])
        self.assertTrue(canonical and signature)
        self.assertEqual(code_of(writer.sign, spec(), Signer(), trusted_keys=[]),
                         "WRITER_SIGNER_NOT_PINNED")

    def test_rogue_signed_manifest_is_refused_by_the_pinned_registry(self):
        s = spec(key_id="m11-mobile-qa")
        canonical, signature = writer.sign(s, self.rogue)  # no registry given: self-consistent
        manifest = ecm.parse_canonical(canonical)
        self.assertEqual(code_of(ecm.verify_manifest, manifest, signature, self.engine_keys,
                                 "Coral_Rescue", ecm.PLATFORM_ANDROID, DEV, ENGINE, NOW),
                         "SIGNATURE_VERIFICATION_FAILED")
        files = {p: b for p, (_, b) in s.files.items()}
        state = ecm.ReleaseState("Coral_Rescue", ecm.PLATFORM_ANDROID, DEV)
        self.assertEqual(code_of(ecm.offline_bootstrap_select, state,
                                 (canonical, signature, files), self.engine_keys, ENGINE, NOW),
                         "SIGNATURE_VERIFICATION_FAILED")


class TestEncodingsAndMutation(unittest.TestCase):
    """QA round-2 nits on d92f1ed: N1 encodings/spellings, N4 trusted_keys iterables."""

    def refused(self, files, **kw):
        signer = Signer()
        code = code_of(writer.sign, spec(files=files), signer, **kw)
        self.assertEqual(signer.calls, 0)
        return code

    def test_n1_bom_and_utf16_json_are_refused_whatever_the_kind(self):
        doc = '{"offerId":"x"}'
        variants = {
            "utf-8 BOM": b"\xef\xbb\xbf" + doc.encode("utf-8"),
            "utf-16": doc.encode("utf-16"),
            "utf-16-le BOM": b"\xff\xfe" + doc.encode("utf-16-le"),
            "utf-16-be BOM": b"\xfe\xff" + doc.encode("utf-16-be"),
            "utf-32": doc.encode("utf-32"),
            "utf-32-le BOM": b"\xff\xfe\x00\x00" + doc.encode("utf-32-le"),
            "utf-32-be BOM": b"\x00\x00\xfe\xff" + doc.encode("utf-32-be"),
        }
        for name, data in variants.items():
            with self.subTest(name=name, kind="json"):
                self.assertIn(self.refused({"levels/pack.json": (ecm.KIND_JSON, data)}),
                              {"WRITER_JSON_INVALID", "OFFER_OR_COMMERCE_KEY_REFUSED"})
            with self.subTest(name=name, kind="bundle"):
                self.assertEqual(self.refused({"bundles/a.bundle": (
                    ecm.KIND_ADDRESSABLES_BUNDLE, data)}), "OFFER_OR_COMMERCE_KEY_REFUSED")
        clean_bom = b"\xef\xbb\xbf" + b'{"levels":[1]}'
        self.assertEqual(self.refused({"levels/pack.json": (ecm.KIND_JSON, clean_bom)}),
                         "WRITER_JSON_INVALID")  # declared JSON must be plain UTF-8

    def test_n1_whitespace_escaped_and_upper_case_keys_are_refused(self):
        for data in (b' \r\n\t{"offerId":1}\n ', b'{"\\u006ffferId":1}',
                     b'{"\\u004F\\u0046FERID":1}', b'{"OFFERID":1}', b'{"Offer_Id":1}',
                     b'[{"x":[{"PRICE":1}]}]'):
            with self.subTest(data=data):
                self.assertEqual(self.refused({"levels/pack.json": (ecm.KIND_JSON, data)}),
                                 "OFFER_OR_COMMERCE_KEY_REFUSED")
                self.assertEqual(self.refused({"bundles/a.bundle": (
                    ecm.KIND_ADDRESSABLES_BUNDLE, data)}), "OFFER_OR_COMMERCE_KEY_REFUSED")

    def test_n1_bytearray_mutated_after_submission_does_not_change_what_is_signed(self):
        clean = b'{"levels":[1,2]}'
        data = bytearray(clean)

        class Mutating(Signer):
            def sign_encoded(self, em):
                data[:] = b'{"offerId":"x"}'  # mutate while signing
                return super().sign_encoded(em)
        signer = Mutating()
        canonical, signature = writer.sign(spec(files={"levels/pack.json": (ecm.KIND_JSON,
                                                                           data)}), signer)
        self.assertEqual(bytes(data), b'{"offerId":"x"}')
        manifest = ecm.parse_canonical(canonical)
        self.assertEqual(manifest.entries[0].sha256, hashlib.sha256(clean).hexdigest())
        self.assertEqual(manifest.entries[0].length, len(clean))
        ecm.verify_manifest(manifest, signature, [signer.public()], "Coral_Rescue",
                            ecm.PLATFORM_ANDROID, DEV, ENGINE, NOW)
        # The mutated bytes no longer match the signed declaration.
        self.assertEqual(code_of(ecm.verify_complete, manifest, signature, [signer.public()],
                                 "Coral_Rescue", ecm.PLATFORM_ANDROID, DEV, ENGINE, NOW,
                                 {"levels/pack.json": bytes(data)}),
                         "MISSING_OR_CORRUPTED_STAGED_PAYLOAD")

    def test_n4_trusted_keys_may_be_any_iterable(self):
        signer = Signer()
        for name, make in (("generator", lambda: (k for k in [signer.public()])),
                           ("iterator", lambda: iter([signer.public()])),
                           ("tuple", lambda: (signer.public(),))):
            with self.subTest(name=name):
                canonical, signature = writer.sign(spec(), signer, trusted_keys=make())
                self.assertTrue(canonical and signature)
        rogue = Signer(label="rogue")
        self.assertEqual(code_of(writer.sign, spec(), rogue,
                                 trusted_keys=(k for k in [signer.public()])),
                         "WRITER_SIGNER_NOT_PINNED")
        self.assertEqual(rogue.calls, 0)
        self.assertEqual(code_of(writer.sign, spec(), signer, trusted_keys=signer.public()),
                         "WRITER_TRUST_REGISTRY_INVALID")
        many = (signer.public() for _ in range(ecm.MAX_TRUSTED_KEYS + 1))
        self.assertEqual(code_of(writer.sign, spec(), signer, trusted_keys=many),
                         "WRITER_TRUST_REGISTRY_INVALID")

    def test_nb3_more_than_max_trusted_keys_is_refused_before_signing(self):
        """Only the > MAX_TRUSTED_KEYS bound can refuse this registry: ids are distinct and
        the signer is pinned exactly once, so no other check fires before signing."""
        signer = Signer()
        pub = signer.public()

        def registry(size):
            others = [ecm.PublicSigningKey(f"lfx-other-{i}", pub.modulus, pub.exponent,
                                           pub.not_before, pub.not_after)
                      for i in range(size - 1)]
            return (k for k in [pub, *others])
        canonical, signature = writer.sign(spec(), signer,
                                           trusted_keys=registry(ecm.MAX_TRUSTED_KEYS))
        self.assertTrue(canonical and signature)  # exactly MAX_TRUSTED_KEYS is accepted
        calls = signer.calls
        self.assertEqual(code_of(writer.sign, spec(), signer,
                                 trusted_keys=registry(ecm.MAX_TRUSTED_KEYS + 1)),
                         "WRITER_TRUST_REGISTRY_INVALID")
        self.assertEqual(signer.calls, calls)


class TestKeyPolicy(unittest.TestCase):
    def test_writer_has_no_key_loading_file_env_or_network_code(self):
        source = Path(writer.__file__).read_text(encoding="ascii")
        tree = ast.parse(source)
        imported = {alias.name.split(".")[0] for node in ast.walk(tree)
                    if isinstance(node, (ast.Import, ast.ImportFrom))
                    for alias in (node.names if isinstance(node, ast.Import)
                                  else [ast.alias(node.module or "")])}
        self.assertEqual(imported - {"__future__", "hashlib", "json", "dataclasses", "types",
                                     "typing", "engine_content_manifest", "engine_envelope"},
                         set())
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | \
            {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        for banned in ("open", "environ", "getenv", "Path", "read_bytes", "read_text",
                       "load_pem_private_key", "urlopen", "socket", "subprocess", "print",
                       "__import__", "eval", "exec", "compile", "importlib", "builtins",
                       "globals", "getattr_static", "vars", "locals"):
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
