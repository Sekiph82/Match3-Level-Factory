"""LFX-M14-012: strict Engine C# constant extraction and five-title future-capability gates."""
from __future__ import annotations

import copy
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import engine_csharp_constants as csc  # noqa: E402
import m14_future_capabilities as fc  # noqa: E402
import m14_release_readiness  # noqa: E402
from theme_contract import PROFILES  # noqa: E402


def all_off() -> dict:
    return {p: {name: False for name in fc.OPTIONAL_FEATURES} for p in PROFILES}


def xcode(fn, *args, **kw) -> str:
    try:
        fn(*args, **kw)
    except csc.CSharpExtractionError as exc:
        return exc.code
    raise AssertionError("CSharpExtractionError not raised")


def fcode(fn, *args, **kw) -> str:
    try:
        fn(*args, **kw)
    except fc.FutureCapabilityError as exc:
        return exc.code
    raise AssertionError("FutureCapabilityError not raised")


ENUM = "namespace N { public enum Kind { A = 0, B = 1, C = 2 } }"
ARRAY = 'static class C { private static readonly X Ids = Array.AsReadOnly(new[] { "a", "b" }); }'


class TestExtractorAcceptsTheSupportedShapes(unittest.TestCase):
    def test_enum_with_implicit_and_explicit_values(self):
        toks = csc.tokenize("enum Kind { A, B = 5, C }")
        self.assertEqual(csc.enum_members(toks, "Kind"), [("A", 0), ("B", 5), ("C", 6)])

    def test_string_array_and_trailing_comma(self):
        self.assertEqual(csc.string_array(csc.tokenize(ARRAY), "Ids"), ["a", "b"])
        toks = csc.tokenize('class C { string[] Ids = new[] { "a", }; }')
        self.assertEqual(csc.string_array(toks, "Ids"), ["a"])

    def test_comments_and_unrelated_strings_are_ignored(self):
        src = ('// enum Kind { Z }\n/* enum Kind { Y } */\nclass C { string s = "enum Kind { X }"; }\n'
               + ENUM)
        self.assertEqual(csc.enum_members(csc.tokenize(src), "Kind"),
                         [("A", 0), ("B", 1), ("C", 2)])

    def test_method_parameters_and_sequences(self):
        toks = csc.tokenize("public bool TryAdmit(string a, bool b, out string reason) { }")
        self.assertEqual(csc.method_parameters(toks, "TryAdmit"),
                         [("string", "a"), ("bool", "b"), ("out string", "reason")])
        self.assertEqual(csc.count_sequence(toks, "bool b ,"), 1)
        self.assertEqual(csc.count_sequence(toks, "bool  b,"), 1)  # whitespace-insensitive
        self.assertEqual(csc.count_sequence(toks, "bool c"), 0)


class TestExtractorAbuseFixturesFailClosed(unittest.TestCase):
    """Condition 3 abuse fixtures: each one must fail closed with a stable code."""

    def test_commented_out_declaration_is_not_found(self):
        self.assertEqual(xcode(csc.enum_members, csc.tokenize("// enum Kind { A }"), "Kind"),
                         "ENUM_NOT_FOUND")
        self.assertEqual(xcode(csc.enum_members, csc.tokenize("/* enum Kind { A } */"), "Kind"),
                         "ENUM_NOT_FOUND")
        self.assertEqual(xcode(csc.tokenize, "/* enum Kind { A }"), "UNTERMINATED_COMMENT")

    def test_declaration_inside_a_string_is_not_found(self):
        toks = csc.tokenize('class C { string s = "enum Kind { A }"; }')
        self.assertEqual(xcode(csc.enum_members, toks, "Kind"), "ENUM_NOT_FOUND")
        self.assertEqual(xcode(csc.tokenize, 'string s = "enum Kind { A }'), "UNTERMINATED_STRING")
        self.assertEqual(xcode(csc.tokenize, 'string s = @"x";'), "UNSUPPORTED_LEXEME")
        self.assertEqual(xcode(csc.tokenize, 'string s = $"{x}";'), "UNSUPPORTED_LEXEME")

    def test_duplicate_enum_declaration(self):
        self.assertEqual(xcode(csc.enum_members, csc.tokenize(ENUM + ENUM), "Kind"),
                         "ENUM_DUPLICATE")
        self.assertEqual(xcode(csc.string_array, csc.tokenize(ARRAY + ARRAY), "Ids"),
                         "ARRAY_FIELD_DUPLICATE")

    def test_duplicate_members_values_and_items(self):
        self.assertEqual(xcode(csc.enum_members, csc.tokenize("enum Kind { A, A }"), "Kind"),
                         "ENUM_DUPLICATE_MEMBER")
        self.assertEqual(xcode(csc.enum_members, csc.tokenize("enum Kind { A = 1, B = 1 }"),
                               "Kind"), "ENUM_DUPLICATE_VALUE")
        self.assertEqual(xcode(csc.enum_members, csc.tokenize("enum Kind { A = 1, B = 0, C }"),
                               "Kind"), "ENUM_DUPLICATE_VALUE")  # implicit C = 1
        toks = csc.tokenize('class C { X Ids = new[] { "a", "a" }; }')
        self.assertEqual(xcode(csc.string_array, toks, "Ids"), "ARRAY_DUPLICATE_ITEM")

    def test_duplicate_enum_in_nested_class(self):
        src = "class Outer { enum Kind { A } class Inner { enum Kind { B } } }"
        self.assertEqual(xcode(csc.enum_members, csc.tokenize(src), "Kind"), "ENUM_DUPLICATE")

    def test_brace_char_literal_is_a_char_token_not_a_brace(self):
        toks = csc.tokenize("class C { char open = '{'; char close = '}'; } enum Kind { A, B }")
        self.assertEqual([t.text for t in toks if t.kind == "CHAR"], ["{", "}"])
        self.assertEqual(csc.enum_members(toks, "Kind"), [("A", 0), ("B", 1)])
        toks = csc.tokenize("enum Kind { A, '{' }")
        self.assertEqual(xcode(csc.enum_members, toks, "Kind"), "ENUM_MEMBER_SHAPE")
        toks = csc.tokenize("bool M(bool b) { if (c == '}') { x(); } return b; } void N() { }")
        self.assertEqual([t.text for t in csc.method_body(toks, "M")][-3:], ["return", "b", ";"])

    def test_method_body_shapes(self):
        toks = csc.tokenize("bool M(int a) => a > 0;")
        self.assertEqual(xcode(csc.method_body, toks, "M"), "METHOD_BODY_SHAPE")
        toks = csc.tokenize("bool M(int a) { if (a) { return true; }")
        self.assertEqual(xcode(csc.method_body, toks, "M"), "METHOD_BODY_UNTERMINATED")
        toks = csc.tokenize("bool M(int a) { } bool M(int b) { }")
        self.assertEqual(xcode(csc.method_body, toks, "M"), "METHOD_DUPLICATE")

    def test_nested_brace(self):
        self.assertEqual(xcode(csc.enum_members, csc.tokenize("enum Kind { A, { B } }"), "Kind"),
                         "ENUM_MEMBER_SHAPE")
        toks = csc.tokenize('class C { X Ids = new[] { "a", { "b" } }; }')
        self.assertEqual(xcode(csc.string_array, toks, "Ids"), "ARRAY_ITEM_NOT_STRING_LITERAL")

    def test_preprocessor_directive(self):
        self.assertEqual(xcode(csc.tokenize, "#if DEBUG\nenum Kind { A }\n#endif"),
                         "PREPROCESSOR_DIRECTIVE")
        self.assertEqual(xcode(csc.tokenize, "enum Kind {\n#if X\n A,\n#endif\n B }"),
                         "PREPROCESSOR_DIRECTIVE")

    def test_attribute(self):
        toks = csc.tokenize("[Flags] public enum Kind { A = 1, B = 2 }")
        self.assertEqual(xcode(csc.enum_members, toks, "Kind"), "ENUM_ATTRIBUTE")
        toks = csc.tokenize("enum Kind { [Obsolete] A, B }")
        self.assertEqual(xcode(csc.enum_members, toks, "Kind"), "ENUM_MEMBER_SHAPE")
        toks = csc.tokenize("bool TryAdmit([In] string a) { }")
        self.assertEqual(xcode(csc.method_parameters, toks, "TryAdmit"), "METHOD_PARAMETER_SHAPE")

    def test_expression_value(self):
        for body in ("A = 1 << 2", "A = B | C", "A = 0x10", "A = -1", "A = (1)", "A = 1 + 1",
                     "A = 2147483648", "A = 01", "A = 1u", "A = Other.Value"):
            toks = csc.tokenize("enum Kind { %s }" % body)
            self.assertEqual(xcode(csc.enum_members, toks, "Kind"),
                             "ENUM_VALUE_NOT_DECIMAL_LITERAL", body)
        for item in ('"a" + "b"', 'Prefix + "b"', 'nameof(X)', "'c'", '"a".ToString()'):
            toks = csc.tokenize('class C { X Ids = new[] { %s }; }' % item)
            self.assertEqual(xcode(csc.string_array, toks, "Ids"),
                             "ARRAY_ITEM_NOT_STRING_LITERAL", item)
        toks = csc.tokenize("bool TryAdmit(bool b = true) { }")
        self.assertEqual(xcode(csc.method_parameters, toks, "TryAdmit"), "METHOD_PARAMETER_SHAPE")

    def test_other_shapes_fail_closed(self):
        self.assertEqual(xcode(csc.enum_members, csc.tokenize("enum Kind : byte { A }"), "Kind"),
                         "ENUM_SHAPE")
        self.assertEqual(xcode(csc.enum_members, csc.tokenize("enum Kind { }"), "Kind"),
                         "ENUM_EMPTY")
        self.assertEqual(xcode(csc.enum_members, csc.tokenize("enum Kind { A"), "Kind"),
                         "ENUM_UNTERMINATED")
        self.assertEqual(xcode(csc.string_array, csc.tokenize("X Ids = new[] { };"), "Ids"),
                         "ARRAY_EMPTY")
        self.assertEqual(xcode(csc.string_array, csc.tokenize('X Ids = Make("a");'), "Ids"),
                         "ARRAY_SHAPE")
        self.assertEqual(xcode(csc.tokenize, "int x = 1; \u00e9"), "UNKNOWN_CHARACTER")
        self.assertEqual(xcode(csc.tokenize, 'string s = "\\q";'), "UNSUPPORTED_ESCAPE")
        self.assertEqual(xcode(csc.tokenize, 'string s = """raw""";'), "UNSUPPORTED_LEXEME")
        self.assertEqual(xcode(csc.method_parameters, csc.tokenize("x.TryAdmit(a, b);"),
                               "TryAdmit"), "METHOD_NOT_FOUND")


class TestEngineSourcesArePinned(unittest.TestCase):
    def test_pinned_sha_and_blob_ids(self):
        self.assertEqual(fc.ENGINE_FUTURE_CAPABILITY_SHA, "a21cadc76860f520e58fb65c051ea434fa9e3e6c")
        for name, (_, blob) in fc.ENGINE_SOURCES.items():
            data = (fc.FIXTURE_DIR / name).read_bytes()
            self.assertEqual(fc.git_blob_id(data), blob, name)
            self.assertNotIn(b"\r\n", data, name)  # vendored with LF exactly as in the Engine

    def tampered_dir(self, name: str, old: bytes, new: bytes) -> str:
        tmp = tempfile.mkdtemp(prefix="lfx_m14_012_")
        self.addCleanup(shutil.rmtree, tmp, True)
        for f in fc.ENGINE_SOURCES:
            shutil.copyfile(fc.FIXTURE_DIR / f, Path(tmp) / f)
        path = Path(tmp) / name
        data = path.read_bytes()
        self.assertEqual(data.count(old), 1)
        path.write_bytes(data.replace(old, new))
        return tmp

    def test_tampered_vendored_file_fails_the_blob_pin(self):
        tmp = self.tampered_dir("GameProfiles.cs", b"ProfileContentChannel.Development))",
                                b"ProfileContentChannel.Development, all))")
        self.assertEqual(fcode(fc.load_engine_sources, tmp), "ENGINE_SOURCE_PIN_MISMATCH")
        self.assertEqual(fcode(fc.assess_future_capabilities, all_off(), source_dir=tmp),
                         "ENGINE_SOURCE_PIN_MISMATCH")

    def test_missing_vendored_file(self):
        tmp = self.tampered_dir("FeatureFlagGate.cs", b"TournamentMode\n", b"TournamentMode\n")
        os.remove(Path(tmp) / "AsyncTournament.cs")
        self.assertEqual(fcode(fc.load_engine_sources, tmp), "ENGINE_SOURCE_MISSING")

    @unittest.skipUnless(os.environ.get("LFX_ENGINE_REPO"), "LFX_ENGINE_REPO not set")
    def test_engine_checkout_matches_the_pin(self):
        repo = os.environ["LFX_ENGINE_REPO"]
        for path, blob in [*fc.ENGINE_SOURCES.values(),
                           *fc.ENGINE_CHECKED_NOT_VENDORED.items(),
                           *((p, g["blob"]) for p, g in fc.ENGINE_DENY_GATES_NOT_PARSED.items())]:
            out = subprocess.run(["git", "-C", repo, "rev-parse",
                                  f"{fc.ENGINE_FUTURE_CAPABILITY_SHA}:{path}"],
                                 capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(out, blob, path)
            # the same files are unchanged since the M14-003 pin (74202f5)
            old = subprocess.run(["git", "-C", repo, "rev-parse", f"74202f5:{path}"],
                                 capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(old, blob, path)


class TestParsedEngineFacts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.texts = fc.load_engine_sources()
        cls.facts = fc.extract_engine_facts(cls.texts)

    def test_constants_read_from_engine_source(self):
        f = self.facts
        self.assertEqual(f["titleIds"], list(PROFILES))
        self.assertEqual(f["capabilityIds"][:2], ["timed", "endless"])
        self.assertEqual(len(f["capabilityIds"]), 13)
        self.assertEqual(f["contentChannels"], {"Development": 0, "FamilyTest": 1, "Release": 2})
        self.assertEqual(f["liveOpsFeatures"], {"TimedMode": 0, "EndlessMode": 1,
                                                "WeeklyPersonalBest": 2, "SeasonalEvent": 3,
                                                "CatchUpReward": 4, "TournamentMode": 5})
        self.assertEqual(f["gameModeKinds"], {"Classic": 0, "TimeAttack": 1, "Endless": 2,
                                              "Challenge": 3})
        self.assertEqual(f["leaderboardOptIn"], {"tryAdmitParameter": True,
                                                 "refusalCountInTryAdmitBody": 1})
        self.assertTrue(all(f["guards"].values()))
        self.assertIn("placeholdersPassNoEnabledFeatures", f["guards"])

    def edited(self, name: str, old: str, new: str) -> dict:
        texts = dict(self.texts)
        self.assertEqual(texts[name].count(old), 1, old)
        texts[name] = texts[name].replace(old, new)
        return texts

    def test_engine_title_ids_must_equal_the_factory_profiles(self):
        texts = self.edited("GameProfiles.cs", '"The_Fractured_Realms", "Wonder_Pop"',
                            '"The_Fractured_Realms", "Wonder_Pop_2"')
        self.assertEqual(fcode(fc.extract_engine_facts, texts), "ENGINE_TITLE_IDS_MISMATCH")
        texts = self.edited("GameProfiles.cs", '"Coral_Rescue", "Garage_Legends"',
                            '"Garage_Legends", "Coral_Rescue"')
        self.assertEqual(fcode(fc.extract_engine_facts, texts), "ENGINE_TITLE_IDS_MISMATCH")

    def test_placeholder_enabling_a_feature_fails_closed(self):
        texts = self.edited("GameProfiles.cs", "ProfileContentChannel.Development))",
                            "ProfileContentChannel.Development, AllOn))")
        self.assertEqual(fcode(fc.extract_engine_facts, texts),
                         "ENGINE_GUARD_NOT_FOUND_EXACTLY_ONCE")

    def test_wonder_pop_guard_removed_fails_closed(self):
        texts = self.edited("FeatureFlagGate.cs", "isWonderPop && record.Feature",
                            "false && record.Feature")
        self.assertEqual(fcode(fc.extract_engine_facts, texts),
                         "ENGINE_GUARD_NOT_FOUND_EXACTLY_ONCE")

    def test_missing_constant_fails_closed(self):
        texts = self.edited("FeatureFlagGate.cs", "TournamentMode\n", "Tournaments\n")
        self.assertEqual(fcode(fc.engine_bindings, fc.extract_engine_facts(texts)),
                         "ENGINE_CONSTANT_MISSING")
        texts = self.edited("GameProfiles.cs", '"timed", "endless"', '"timed", "endless2"')
        self.assertEqual(fcode(fc.engine_bindings, fc.extract_engine_facts(texts)),
                         "ENGINE_CONSTANT_MISSING")

    def test_extraction_failure_is_wrapped(self):
        texts = self.edited("AlternativeModes.cs", "Classic = 0,", "Classic = 0, Classic = 4,")
        self.assertEqual(fcode(fc.extract_engine_facts, texts),
                         "ENGINE_CONSTANT_EXTRACTION_FAILED")

    def test_leaderboards_without_explicit_opt_in_are_not_bound(self):
        texts = self.edited("AsyncTournament.cs", "bool leaderboardOptIn,", "bool optIn,")
        texts["AsyncTournament.cs"] = texts["AsyncTournament.cs"].replace(
            "if (!leaderboardOptIn)", "if (!optIn)")
        bindings = fc.engine_bindings(fc.extract_engine_facts(texts))
        self.assertEqual(bindings["leaderboards"]["status"], "NOT_BOUND_IN_M14_012")
        texts = self.edited("AsyncTournament.cs", 'reason = "OptInRequired"; return false;',
                            "return false;")
        bindings = fc.engine_bindings(fc.extract_engine_facts(texts))
        self.assertEqual(bindings["leaderboards"]["status"], "NOT_BOUND_IN_M14_012")

    def test_leaderboard_refusal_must_be_inside_the_try_admit_body(self):
        # Move the refusal out of TryAdmit into a new method: the file still contains it once,
        # but the scoped check no longer counts it.
        refusal = 'if (!leaderboardOptIn) { reason = "OptInRequired"; return false; }'
        texts = self.edited("AsyncTournament.cs", refusal, "")
        marker = "public bool TryAdmit("
        self.assertEqual(texts["AsyncTournament.cs"].count(marker), 1)
        texts["AsyncTournament.cs"] = texts["AsyncTournament.cs"].replace(
            marker, "private static bool Unused(bool leaderboardOptIn, out string reason) { "
            + refusal + " reason = null; return true; }\n        " + marker)
        self.assertEqual(texts["AsyncTournament.cs"].count(refusal), 1)
        facts = fc.extract_engine_facts(texts)
        self.assertEqual(facts["leaderboardOptIn"], {"tryAdmitParameter": True,
                                                     "refusalCountInTryAdmitBody": 0})
        self.assertEqual(fc.engine_bindings(facts)["leaderboards"]["status"],
                         "NOT_BOUND_IN_M14_012")

    def test_bindings(self):
        b = fc.engine_bindings(self.facts)
        self.assertEqual(b["timedMode"]["capabilityId"], "timed")
        self.assertEqual(b["timedMode"]["liveOpsFlag"], "TimedMode")
        self.assertEqual(b["timedMode"]["gameModes"], ["TimeAttack", "Challenge"])
        self.assertEqual(b["endlessMode"]["capabilityId"], "endless")
        self.assertEqual(b["endlessMode"]["liveOpsFlag"], "EndlessMode")
        self.assertEqual(b["competitions"]["liveOpsFlag"], "TournamentMode")
        self.assertEqual(b["leaderboards"]["status"], "ENGINE_CONTRACT")
        self.assertIs(b["leaderboards"]["wonderPopEngineProhibitionParsed"], True)
        self.assertIs(b["competitions"]["wonderPopEngineProhibitionParsed"], True)
        self.assertIsNone(b["timedMode"]["wonderPopEngineProhibitionParsed"])
        self.assertIsNone(b["endlessMode"]["wonderPopEngineProhibitionParsed"])
        gates = {"realAds": ["Commerce/AdEligibilityGate.cs", "Commerce/AdFrequencyGate.cs",
                             "Commerce/KidProfileGate.cs", "Commerce/RecoveryAdGate.cs"],
                 "realIap": ["Commerce/ChildIapGate.cs", "Commerce/KidProfileGate.cs"],
                 "socialInvites": ["Privacy/ChildProfileRestrictionsGate.cs"],
                 "behavioralTargeting": ["LiveOps/ExperimentAssignment.cs",
                                         "Privacy/AgePrivacyMatrixGate.cs",
                                         "Privacy/ChildProfileRestrictionsGate.cs"]}
        for name, files in gates.items():
            self.assertEqual(b[name], {
                "status": "NOT_BOUND_IN_M14_012", "wonderPopEngineProhibitionParsed": None,
                "engineDenyGatesNotParsed": [fc._RUNTIME + f for f in files]})
        for name in ("competitions", "leaderboards"):  # TournamentEntry, SocialRank
            self.assertEqual(b[name]["engineDenyGatesNotParsed"],
                             [fc._RUNTIME + "Privacy/ChildProfileRestrictionsGate.cs"])
        self.assertEqual(b["timedMode"]["engineDenyGatesNotParsed"], [])

    def test_unbound_leaderboards_do_not_claim_a_parsed_prohibition(self):
        texts = self.edited("AsyncTournament.cs", 'reason = "OptInRequired"; return false;',
                            "return false;")
        b = fc.engine_bindings(fc.extract_engine_facts(texts))
        self.assertIsNone(b["leaderboards"]["wonderPopEngineProhibitionParsed"])


class TestFiveTitleReceipt(unittest.TestCase):
    def test_positive_fixture(self):
        r = fc.assess_future_capabilities(all_off())
        self.assertEqual(r["schema"], "lfx.m14_012.future_capabilities.v1")
        self.assertEqual(r["engine"]["sha"], fc.ENGINE_FUTURE_CAPABILITY_SHA)
        self.assertEqual([t["profileId"] for t in r["titles"]], list(PROFILES))
        self.assertEqual(r["optionNames"], list(m14_release_readiness._OPTIONAL))
        for title in r["titles"]:
            self.assertEqual([o["option"] for o in title["options"]], list(fc.OPTIONAL_FEATURES))
            self.assertTrue(all(o["enabled"] is False for o in title["options"]))
        self.assertFalse(r["productionAuthorized"])
        self.assertFalse(r["officialMilestonePass"])
        self.assertFalse(r["ageBandsModified"])
        self.assertEqual(r["status"], "IMPLEMENTED_PARTIAL")
        self.assertIn("ownerPolicySignoffPerTitle", r["notVerified"])
        self.assertEqual(len(r["engine"]["parsedConstantsSha256"]), 64)
        self.assertEqual({g["path"]: g["blob"] for g in r["engine"]["denyGatesNotParsed"]},
                         {p: g["blob"] for p, g in fc.ENGINE_DENY_GATES_NOT_PARSED.items()})
        self.assertNotIn("NO_ENGINE_CONTRACT", repr(r))
        self.assertIs(r["engine"]["denyGatesNotParsedIsExhaustive"], False)
        self.assertEqual(fc.assess_future_capabilities(all_off()), r)  # deterministic

    def test_no_receipt_field_claims_the_engine_allows_wonder_pop_anything(self):
        # B3: a Wonder_Pop field may say "prohibition parsed" (True) or "not parsed here" (None);
        # it may never be False, and no key or value may speak of allowing/permitting Wonder_Pop.
        r = fc.assess_future_capabilities(all_off(), owner_approvals=[
            {"profileId": "Wonder_Pop", "option": n, "reference": "owner-doc-123"}
            for n in fc.WONDER_POP_DENIED])
        seen = []

        def walk(node, path):
            if isinstance(node, dict):
                for key, value in node.items():
                    low = key.lower()
                    self.assertFalse(any(w in low for w in ("allow", "permit", "eligib")),
                                     path + "/" + key)
                    if re.search(r"wonder[\s_-]?pop", key, re.IGNORECASE):
                        seen.append(path + "/" + key)
                        self.assertTrue(value is True or value is None,
                                        f"{path}/{key}={value!r}")
                    walk(value, path + "/" + key)
            elif isinstance(node, list):
                for i, value in enumerate(node):
                    walk(value, f"{path}[{i}]")
            elif isinstance(node, str):
                low = node.lower()
                self.assertFalse("wonder" in low and any(
                    w in low for w in ("allowed", "permitted", "eligible")), path)

        walk(r, "")
        # one per binding, plus the three parsed tournament guards (all True)
        self.assertEqual(sum(s.endswith("/wonderPopEngineProhibitionParsed") for s in seen),
                         len(fc.OPTIONAL_FEATURES))
        self.assertEqual(len(seen), len(fc.OPTIONAL_FEATURES) + 3)
        wp = next(t for t in r["titles"] if t["profileId"] == "Wonder_Pop")
        self.assertTrue(all(o["decision"] in ("DENIED", "DISABLED") and o["enabled"] is False
                            for o in wp["options"]))

    def row(self, receipt, profile, option):
        title = next(t for t in receipt["titles"] if t["profileId"] == profile)
        return next(o for o in title["options"] if o["option"] == option)

    def test_statuses(self):
        r = fc.assess_future_capabilities(all_off())
        self.assertEqual(self.row(r, "Coral_Rescue", "timedMode")["decision"], "DISABLED")
        self.assertEqual(self.row(r, "Coral_Rescue", "timedMode")["reason"],
                         "OWNER_POLICY_SIGNOFF_NOT_VERIFIED")
        self.assertEqual(self.row(r, "Coral_Rescue", "realAds")["reason"],
                         "FACTORY_POLICY_DENIED_NOT_BOUND_IN_M14_012")
        self.assertEqual(self.row(r, "Coral_Rescue", "realAds")["engineStatus"],
                         "NOT_BOUND_IN_M14_012")
        self.assertEqual(self.row(r, "Wonder_Pop", "competitions")["reason"],
                         "ENGINE_WONDER_POP_TOURNAMENT_PROHIBITED")
        self.assertEqual(self.row(r, "Wonder_Pop", "leaderboards")["reason"],
                         "ENGINE_WONDER_POP_TOURNAMENT_PROHIBITED")
        self.assertEqual(self.row(r, "Wonder_Pop", "realIap")["reason"],
                         "FACTORY_POLICY_DENIED_NOT_BOUND_IN_M14_012")
        self.assertEqual(self.row(r, "Wonder_Pop", "timedMode")["decision"], "DISABLED")

    def test_any_enabled_option_is_refused(self):
        for profile in PROFILES:
            for name in fc.OPTIONAL_FEATURES:
                options = all_off()
                options[profile][name] = True
                with self.subTest(profile=profile, option=name):
                    self.assertIn(fcode(fc.assess_future_capabilities, options),
                                  {"OWNER_POLICY_SIGNOFF_NOT_VERIFIED", "NOT_BOUND_IN_M14_012",
                                   "WONDER_POP_OPTION_PROHIBITED"})

    def test_wonder_pop_denied_even_with_owner_approval_record(self):
        approvals = [{"profileId": "Wonder_Pop", "option": name, "reference": "owner-doc-123"}
                     for name in fc.WONDER_POP_DENIED]
        r = fc.assess_future_capabilities(all_off(), owner_approvals=approvals)
        for name in fc.WONDER_POP_DENIED:
            row = self.row(r, "Wonder_Pop", name)
            self.assertEqual(row["decision"], "DENIED")
            self.assertTrue(row["ownerApprovalRecordPresent"])
            self.assertFalse(row["ownerApprovalTreatedAsVerified"])
            options = all_off()
            options["Wonder_Pop"][name] = True
            self.assertEqual(fcode(fc.assess_future_capabilities, options,
                                   owner_approvals=approvals), "WONDER_POP_OPTION_PROHIBITED")

    def test_owner_approval_record_never_enables_other_titles(self):
        approvals = [{"profileId": "Coral_Rescue", "option": "timedMode",
                      "reference": "owner-doc-123"}]
        options = all_off()
        options["Coral_Rescue"]["timedMode"] = True
        self.assertEqual(fcode(fc.assess_future_capabilities, options, owner_approvals=approvals),
                         "OWNER_POLICY_SIGNOFF_NOT_VERIFIED")

    def test_negative_inputs(self):
        options = all_off()
        del options["Wonder_Pop"]
        self.assertEqual(fcode(fc.assess_future_capabilities, options), "FIVE_TITLES_REQUIRED")
        options = all_off()
        options["Dino_Islands"]["extraOption"] = False
        self.assertEqual(fcode(fc.assess_future_capabilities, options),
                         "UNKNOWN_OR_MISSING_OPTION")
        options = all_off()
        options["Dino_Islands"]["realAds"] = 0
        self.assertEqual(fcode(fc.assess_future_capabilities, options), "OPTION_NOT_BOOL")
        for bad in ({"profileId": "X", "option": "realAds", "reference": "owner-doc"},
                    {"profileId": "Wonder_Pop", "option": "realAds"},
                    {"profileId": "Wonder_Pop", "option": "realAds", "reference": "x"},
                    {"profileId": "Wonder_Pop", "option": "ageBand", "reference": "owner-doc"}):
            self.assertEqual(fcode(fc.assess_future_capabilities, all_off(),
                                   owner_approvals=[bad]), "INVALID_OWNER_APPROVAL_RECORD")
        self.assertEqual(fcode(fc.assess_future_capabilities, all_off(), owner_approvals="yes"),
                         "INVALID_OWNER_APPROVALS")

    def test_existing_release_readiness_names_are_reused(self):
        self.assertIs(fc.OPTIONAL_FEATURES, m14_release_readiness._OPTIONAL)
        r = fc.assess_future_capabilities(copy.deepcopy(all_off()))
        self.assertEqual(set(r["bindings"]), set(m14_release_readiness._OPTIONAL))


if __name__ == "__main__":
    unittest.main()
