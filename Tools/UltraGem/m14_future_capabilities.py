"""LFX-M14-012: bind the five-title optional future-capability gates to pinned Engine constants.

``m14_release_readiness`` keeps its own all-disabled check (``_OPTIONAL``); this module adds
what that check lacked: every optional option is tied to an Engine constant read from the
Engine's own C# source, pinned by MATCH3_ENGINE commit and git blob id and vendored byte for
byte in ``tests/fixtures/engine_m14_012``. Constants are read with the strict, fail-closed
``engine_csharp_constants`` extractor; nothing is inferred from names or comments.

Binding statuses:
* ENGINE_CONTRACT: the Engine has a gate for it (capability id and/or LiveOps flag, parsed).
* NOT_BOUND_IN_M14_012: no Engine *enable* contract is bound by M14-012, so the Factory denies
  the option. This does NOT mean the Engine lacks gates: the pinned Engine has commerce and
  privacy DENY gates for these areas, including (not exhaustive) Commerce/AdEligibilityGate.cs,
  Commerce/ChildIapGate.cs, Commerce/KidProfileGate.cs, Commerce/AdFrequencyGate.cs,
  Commerce/RecoveryAdGate.cs, Privacy/ChildProfileRestrictionsGate.cs (SocialInvite,
  BehavioralProfiling, TournamentEntry, SocialRank), Privacy/AgePrivacyMatrixGate.cs and
  LiveOps/ExperimentAssignment.cs. Their files are recorded by git blob id in
  ENGINE_DENY_GATES_NOT_PARSED and in the receipt, but they are not vendored or parsed, and
  M14-012 binds nothing to them.

``wonderPopEngineProhibitionParsed`` is True only where M14-012 parsed an Engine Wonder_Pop
prohibition (the tournament guards) and None everywhere else. None means "not parsed here",
never "the Engine allows it": e.g. AdEligibilityGate, ChildIapGate and RecoveryAdGate refuse
Wonder_Pop, but M14-012 does not parse them.

All options stay disabled in this build. An owner/policy approval record is recorded but is
never treated as verified signoff here, so it never enables anything. Wonder_Pop: competitions
and leaderboards are refused by the Engine itself (WonderPopTournamentProhibited, parsed from
FeatureFlagGate.cs and AsyncTournament.cs); socialInvites, behavioralTargeting, realAds and
realIap are refused by Factory policy (NOT_BOUND_IN_M14_012; ads/monetization/telemetry are
OFF pending separate owner decisions). None of these six is owner-toggleable here. Age bands are
not touched (LFX-M14-004 is owner-reserved).
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Mapping

import engine_csharp_constants as csc
from m14_release_readiness import _OPTIONAL as OPTIONAL_FEATURES
from theme_contract import PROFILES

SCHEMA = "lfx.m14_012.future_capabilities.v1"
ENGINE_REPO = "Sekiph82/MATCH3_ENGINE"
ENGINE_FUTURE_CAPABILITY_SHA = "a21cadc76860f520e58fb65c051ea434fa9e3e6c"
FIXTURE_DIR = Path(__file__).resolve().parent / "tests" / "fixtures" / "engine_m14_012"
_RUNTIME = "Packages/com.match3.engine/Runtime/"
# vendored file name -> (path in the Engine repo, git blob id at ENGINE_FUTURE_CAPABILITY_SHA)
ENGINE_SOURCES: dict[str, tuple[str, str]] = {
    "GameProfiles.cs": (_RUNTIME + "GameProfiles.cs",
                        "0d233e749c1af3e966ff7056110e07d03d1c2514"),
    "FeatureFlagGate.cs": (_RUNTIME + "LiveOps/FeatureFlagGate.cs",
                           "9b5589319bd9bc603ef20232291d01b96a31a5c7"),
    "AlternativeModes.cs": (_RUNTIME + "LiveOps/AlternativeModes.cs",
                            "6d1a4518fdabff9934b8c10efcccaaa1f7fd910d"),
    "AsyncTournament.cs": (_RUNTIME + "LiveOps/AsyncTournament.cs",
                           "e8f449e14d1f8d817563374c2bb6de9cdd6eb32d"),
}
# Checked unchanged between 74202f5 and a21cadc but not vendored: no constant is read from it.
ENGINE_CHECKED_NOT_VENDORED = {
    _RUNTIME + "Identity/ChildAccountGate.cs": "c04d09fd46b0795e4d55e16ef487c78ca53d0392",
}
# Engine deny gates for the NOT_BOUND_IN_M14_012 areas: blob ids checked at a21cadc (identical
# at 74202f5); recorded for honesty only, NOT vendored, NOT parsed, nothing bound to them.
ENGINE_DENY_GATES_NOT_PARSED: dict[str, dict[str, Any]] = {
    # Listed INCLUDING (NOT EXHAUSTIVE). "options" maps a gate to the Factory options whose area
    # it covers; "readingNote" is from reading the source, not from parsing it.
    _RUNTIME + "Commerce/AdEligibilityGate.cs": {
        "blob": "dbc77e2bff5809cd368dbd561dc9378c6bb23337", "options": ["realAds"],
        "readingNote": "refuses Wonder_Pop (WonderPopExcluded) and kid profiles"},
    _RUNTIME + "Commerce/ChildIapGate.cs": {
        "blob": "eb18da97c15a28432e73a2a4f8548047d742d241", "options": ["realIap"],
        "readingNote": "refuses Wonder_Pop (WonderPopIapProhibited) and child profiles"},
    _RUNTIME + "Commerce/KidProfileGate.cs": {
        "blob": "d4f5e8913aa4affdbde61fe316db241eec45bf19", "options": ["realAds", "realIap"],
        "readingNote": "kid profiles never ad-eligible (CheckAdEligibility); the IAP side rests "
                       "only on a doc comment and the KidProfilePolicy.IapProhibited property "
                       "(always true), with no IAP check method in this file"},
    _RUNTIME + "Commerce/AdFrequencyGate.cs": {
        "blob": "4d80ff9eee3c728d6965c8601f8603fc7497d412", "options": ["realAds"],
        "readingNote": "ad session frequency and placement blocklist"},
    _RUNTIME + "Commerce/RecoveryAdGate.cs": {
        "blob": "79b47705e93fdf0e2f1cc8464088277d52bcc7e7", "options": ["realAds"],
        "readingNote": "refuses Wonder_Pop (WonderPopRecoveryProhibited) and kid profiles"},
    _RUNTIME + "Privacy/ChildProfileRestrictionsGate.cs": {
        "blob": "d8b73b6f4fb1f10bb768b6ed709b7d7ff9934b82",
        "options": ["socialInvites", "behavioralTargeting", "competitions", "leaderboards"],
        "readingNote": "child restrictions incl. SocialInvite, BehavioralProfiling, "
                       "TournamentEntry, SocialRank"},
    _RUNTIME + "Privacy/AgePrivacyMatrixGate.cs": {
        "blob": "1ba24c4ebdaeabd9348bcd90635df10efa8a1aef", "options": ["behavioralTargeting"],
        "readingNote": "age/privacy matrix; refuses Wonder_Pop (WonderPopFeatureRestricted) and "
                       "needs policy.AllowBehavioralProfiling (BehavioralProfilingDisabled)"},
    _RUNTIME + "LiveOps/ExperimentAssignment.cs": {
        "blob": "5159c7421c7410f231ffbb125f73a612ea5f0e33", "options": ["behavioralTargeting"],
        "readingNote": "experiment targeting; refuses Wonder_Pop (WonderPopNoTargeting) and child "
                       "profiles (ChildProfileNoTargeting)"},
}
NOT_BOUND = "NOT_BOUND_IN_M14_012"
WONDER_POP = "Wonder_Pop"
WONDER_POP_DENIED = ("competitions", "leaderboards", "socialInvites", "realAds", "realIap",
                     "behavioralTargeting")

# Exact token sequences that must each occur exactly once in the named file. They pin the
# behaviour the bindings rely on; any Engine change to them fails closed.
_GUARDS: dict[str, tuple[tuple[str, str], ...]] = {
    "GameProfiles.cs": (
        ("placeholderConstructorCallCount", "new GameProfile("),
        ("placeholdersPassNoEnabledFeatures",
         'new GameProfile( id, "placeholder." + id.ToLowerInvariant(), ProfileAgeRule.General,'
         ' ProfileContentChannel.Development)).ToArray();'),
        ("enabledFeaturesDefaultNull", "IEnumerable<FeatureFlag> enabled = null"),
    ),
    "FeatureFlagGate.cs": (
        ("wonderPopTournamentGuard",
         "if (isWonderPop && record.Feature == LiveOpsFeature.TournamentMode)"),
        ("wonderPopTournamentReason", 'reason = "WonderPopTournamentProhibited";'),
        ("restrictedFeatures",
         "Feature == LiveOpsFeature.TournamentMode || Feature == LiveOpsFeature.WeeklyPersonalBest"),
        ("killSwitch", "if (!record.IsEnabled)"),
    ),
    "AlternativeModes.cs": (
        ("modeNeedsProfileCapability",
         'if (!profile.IsEnabled(endless ? "endless" : "timed", '
         "EngineCompatibility.MinimumCapability))"),
        ("modeNeedsMatchingFlag",
         "if (flag.Feature != (endless ? LiveOpsFeature.EndlessMode : LiveOpsFeature.TimedMode))"),
        ("modeNeedsFlagGate", "return FeatureFlagGate.CanEnableFlag(profile.Id, flag, policy, out reason);"),
    ),
    "AsyncTournament.cs": (
        ("wonderPopCannotConstructService",
         'if (StringComparer.Ordinal.Equals(gameId, "Wonder_Pop")) '
         'throw new InvalidOperationException("WonderPopTournamentProhibited");'),
        ("tournamentNeedsTournamentFlag",
         'if (tournamentFlag.Feature != LiveOpsFeature.TournamentMode) '
         '{ reason = "WrongFeatureFlag"; return false; }'),
    ),
}
# Explicit leaderboard opt-in: the TryAdmit parameter and its refusal must both be present,
# the refusal exactly once inside the TryAdmit method body.
_LEADERBOARD_OPT_IN_PARAMETER = ("bool", "leaderboardOptIn")
_LEADERBOARD_OPT_IN_REFUSAL = 'if (!leaderboardOptIn) { reason = "OptInRequired"; return false; }'


class FutureCapabilityError(ValueError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def _fail(code: str, detail: str = "") -> None:
    raise FutureCapabilityError(code, detail)


def git_blob_id(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def load_engine_sources(source_dir: Path | str = FIXTURE_DIR) -> dict[str, str]:
    """Read the vendored Engine files; each must match its pinned git blob id byte for byte."""
    texts = {}
    for name, (_, blob) in ENGINE_SOURCES.items():
        path = Path(source_dir) / name
        try:
            data = path.read_bytes()
        except OSError:
            _fail("ENGINE_SOURCE_MISSING", name)
        if git_blob_id(data) != blob:
            _fail("ENGINE_SOURCE_PIN_MISMATCH", name)
        try:
            texts[name] = data.decode("ascii")
        except UnicodeDecodeError:
            _fail("ENGINE_SOURCE_NOT_ASCII", name)
    return texts


def extract_engine_facts(texts: Mapping[str, str]) -> dict[str, Any]:
    """Parse the Engine constants the bindings use. Any missing or ambiguous shape fails closed."""
    if set(texts) != set(ENGINE_SOURCES):
        _fail("ENGINE_SOURCE_SET_MISMATCH")
    try:
        toks = {name: csc.tokenize(text) for name, text in texts.items()}
        profiles = toks["GameProfiles.cs"]
        facts: dict[str, Any] = {
            "capabilityIds": csc.string_array(profiles, "AllIds"),
            "titleIds": csc.string_array(profiles, "KnownIds"),
            "contentChannels": dict(csc.enum_members(profiles, "ProfileContentChannel")),
            "liveOpsFeatures": dict(csc.enum_members(toks["FeatureFlagGate.cs"],
                                                     "LiveOpsFeature")),
            "gameModeKinds": dict(csc.enum_members(toks["AlternativeModes.cs"], "GameModeKind")),
        }
        guards = {}
        for name, checks in _GUARDS.items():
            for key, fragment in checks:
                count = csc.count_sequence(toks[name], fragment)
                if count != 1:
                    _fail("ENGINE_GUARD_NOT_FOUND_EXACTLY_ONCE", f"{name}:{key} count={count}")
                guards[key] = True
        try_admit = csc.method_parameters(toks["AsyncTournament.cs"], "TryAdmit")
        refusal = csc.count_sequence(csc.method_body(toks["AsyncTournament.cs"], "TryAdmit"),
                                     _LEADERBOARD_OPT_IN_REFUSAL)
    except csc.CSharpExtractionError as exc:
        _fail("ENGINE_CONSTANT_EXTRACTION_FAILED", f"{exc.code}: {exc}")
    # Engine title IDs must be exactly the Factory's five profiles (same order).
    if tuple(facts["titleIds"]) != tuple(PROFILES):
        _fail("ENGINE_TITLE_IDS_MISMATCH", repr(facts["titleIds"]))
    facts["guards"] = guards
    facts["leaderboardOptIn"] = {
        "tryAdmitParameter": _LEADERBOARD_OPT_IN_PARAMETER in try_admit,
        "refusalCountInTryAdmitBody": refusal,
    }
    return facts


def _leaderboard_contract(facts: Mapping[str, Any]) -> bool:
    opt_in = facts["leaderboardOptIn"]
    return opt_in["tryAdmitParameter"] is True and opt_in["refusalCountInTryAdmitBody"] == 1


def engine_bindings(facts: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Map each Factory optional option to the Engine constants it is gated by."""

    def need(kind: str, value: str) -> str:
        if value not in facts[kind]:
            _fail("ENGINE_CONSTANT_MISSING", f"{kind}:{value}")
        return value

    tournament = {"liveOpsFlag": need("liveOpsFeatures", "TournamentMode"),
                  "restrictedFlagRequiresConsent": True,
                  "service": "AsyncTournament.TournamentService",
                  "wonderPopEngineProhibitionParsed": True}
    bindings: dict[str, dict[str, Any]] = {
        "timedMode": {"status": "ENGINE_CONTRACT", "capabilityId": need("capabilityIds", "timed"),
                      "liveOpsFlag": need("liveOpsFeatures", "TimedMode"),
                      "gameModes": [need("gameModeKinds", "TimeAttack"),
                                    need("gameModeKinds", "Challenge")],
                      "wonderPopEngineProhibitionParsed": None},
        "endlessMode": {"status": "ENGINE_CONTRACT",
                        "capabilityId": need("capabilityIds", "endless"),
                        "liveOpsFlag": need("liveOpsFeatures", "EndlessMode"),
                        "gameModes": [need("gameModeKinds", "Endless")],
                        "wonderPopEngineProhibitionParsed": None},
        "competitions": {"status": "ENGINE_CONTRACT", **tournament},
    }
    if _leaderboard_contract(facts):
        bindings["leaderboards"] = {
            "status": "ENGINE_CONTRACT", **tournament,
            "optIn": "AsyncTournament.TryAdmit(bool leaderboardOptIn) refuses OptInRequired"}
    else:
        bindings["leaderboards"] = {"status": NOT_BOUND, "wonderPopEngineProhibitionParsed": None}
    for name in ("socialInvites", "behavioralTargeting", "realAds", "realIap"):
        bindings[name] = {"status": NOT_BOUND, "wonderPopEngineProhibitionParsed": None}
    for name, binding in bindings.items():
        binding["engineDenyGatesNotParsed"] = sorted(
            path for path, gate in ENGINE_DENY_GATES_NOT_PARSED.items() if name in gate["options"])
    if set(bindings) != set(OPTIONAL_FEATURES):
        _fail("BINDING_SET_MISMATCH")
    return bindings


def _approval_index(owner_approvals: Any) -> set[tuple[str, str]]:
    if owner_approvals is None:
        return set()
    if not isinstance(owner_approvals, (list, tuple)):
        _fail("INVALID_OWNER_APPROVALS")
    index = set()
    for record in owner_approvals:
        if (not isinstance(record, dict) or set(record) != {"profileId", "option", "reference"}
                or record["profileId"] not in PROFILES
                or record["option"] not in OPTIONAL_FEATURES
                or not isinstance(record["reference"], str)
                or not 5 <= len(record["reference"].strip()) <= 256
                or any(ord(c) < 32 for c in record["reference"])):
            _fail("INVALID_OWNER_APPROVAL_RECORD")
        index.add((record["profileId"], record["option"]))
    return index


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def assess_future_capabilities(optional_features: Mapping[str, Mapping[str, bool]], *,
                               owner_approvals: Any = None,
                               source_dir: Path | str = FIXTURE_DIR) -> dict[str, Any]:
    """Versioned five-title receipt; raises unless every option is explicitly disabled."""
    facts = extract_engine_facts(load_engine_sources(source_dir))
    bindings = engine_bindings(facts)
    approvals = _approval_index(owner_approvals)
    if not isinstance(optional_features, dict) or set(optional_features) != set(PROFILES):
        _fail("FIVE_TITLES_REQUIRED")
    titles = []
    for profile in PROFILES:
        options = optional_features[profile]
        if not isinstance(options, dict) or set(options) != set(OPTIONAL_FEATURES):
            _fail("UNKNOWN_OR_MISSING_OPTION", profile)
        rows = []
        for name in OPTIONAL_FEATURES:
            value = options[name]
            if type(value) is not bool:
                _fail("OPTION_NOT_BOOL", f"{profile}.{name}")
            binding = bindings[name]
            wonder_pop_denied = profile == WONDER_POP and name in WONDER_POP_DENIED
            if value:
                if wonder_pop_denied:
                    _fail("WONDER_POP_OPTION_PROHIBITED", f"{name} (not owner-toggleable)")
                if binding["status"] == NOT_BOUND:
                    _fail(NOT_BOUND, f"{profile}.{name}")
                _fail("OWNER_POLICY_SIGNOFF_NOT_VERIFIED", f"{profile}.{name}")
            if wonder_pop_denied:
                decision = "DENIED"
                reason = ("ENGINE_WONDER_POP_TOURNAMENT_PROHIBITED"
                          if binding["wonderPopEngineProhibitionParsed"] is True
                          else "FACTORY_POLICY_DENIED_NOT_BOUND_IN_M14_012")
            elif binding["status"] == NOT_BOUND:
                decision, reason = "DENIED", "FACTORY_POLICY_DENIED_NOT_BOUND_IN_M14_012"
            else:
                decision, reason = "DISABLED", "OWNER_POLICY_SIGNOFF_NOT_VERIFIED"
            rows.append({"option": name, "enabled": False, "engineStatus": binding["status"],
                         "decision": decision, "reason": reason,
                         "ownerApprovalRecordPresent": (profile, name) in approvals,
                         "ownerApprovalTreatedAsVerified": False})
        titles.append({"profileId": profile, "options": rows})
    parsed = {k: facts[k] for k in ("capabilityIds", "titleIds", "contentChannels",
                                    "liveOpsFeatures", "gameModeKinds", "guards",
                                    "leaderboardOptIn")}
    receipt = {
        "schema": SCHEMA,
        "taskId": "LFX-M14-012",
        "engine": {
            "repo": ENGINE_REPO, "sha": ENGINE_FUTURE_CAPABILITY_SHA,
            "sources": [{"path": path, "blob": blob} for path, blob in ENGINE_SOURCES.values()],
            "checkedNotVendored": [{"path": p, "blob": b}
                                   for p, b in ENGINE_CHECKED_NOT_VENDORED.items()],
            "denyGatesNotParsed": [{"path": p, "blob": g["blob"], "options": g["options"],
                                    "readingNote": g["readingNote"]}
                                   for p, g in ENGINE_DENY_GATES_NOT_PARSED.items()],
            "denyGatesNotParsedIsExhaustive": False,
            "parsedConstants": parsed,
            "parsedConstantsSha256": hashlib.sha256(_canonical(parsed)).hexdigest(),
        },
        "optionNames": list(OPTIONAL_FEATURES),
        "bindings": bindings,
        "titles": titles,
        "allOptionsDisabled": True,
        "ageBandsModified": False,
        "runtimeFeatureFlagsModified": False,
        "status": "IMPLEMENTED_PARTIAL",
        "notVerified": ["ownerPolicySignoffPerTitle", "redactedDriveEvidence",
                        "independentQa", "engineM24Certification"],
        "productionAuthorized": False,
        "officialMilestonePass": False,
    }
    receipt["receiptSha256"] = hashlib.sha256(_canonical(receipt)).hexdigest()
    return receipt
