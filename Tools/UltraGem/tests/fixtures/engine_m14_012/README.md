# Engine sources for LFX-M14-012 (vendored byte for byte)

Source: `Sekiph82/MATCH3_ENGINE` commit `a21cadc76860f520e58fb65c051ea434fa9e3e6c`
(Engine `main` when this was vendored, 2026-12-14). Copied with `git show <sha>:<path>`; the
`.gitattributes` here (`* -text`) keeps the LF bytes so the git blob ids still match.

| File | Engine path | git blob id |
| --- | --- | --- |
| `GameProfiles.cs` | `Packages/com.match3.engine/Runtime/GameProfiles.cs` | `0d233e749c1af3e966ff7056110e07d03d1c2514` |
| `FeatureFlagGate.cs` | `Packages/com.match3.engine/Runtime/LiveOps/FeatureFlagGate.cs` | `9b5589319bd9bc603ef20232291d01b96a31a5c7` |
| `AlternativeModes.cs` | `Packages/com.match3.engine/Runtime/LiveOps/AlternativeModes.cs` | `6d1a4518fdabff9934b8c10efcccaaa1f7fd910d` |
| `AsyncTournament.cs` | `Packages/com.match3.engine/Runtime/LiveOps/AsyncTournament.cs` | `e8f449e14d1f8d817563374c2bb6de9cdd6eb32d` |

Checked but not vendored (no constant is read from it):
`Packages/com.match3.engine/Runtime/Identity/ChildAccountGate.cs` blob
`c04d09fd46b0795e4d55e16ef487c78ca53d0392`.

All five blob ids are identical at Engine `74202f5` (the LFX-M14-003 pin) and `a21cadc`.
`m14_future_capabilities.load_engine_sources` refuses any file whose blob id differs;
`test_engine_checkout_matches_the_pin` re-checks them against an Engine checkout when
`LFX_ENGINE_REPO` is set.

Constants are read by `Tools/UltraGem/engine_csharp_constants.py`, a strict extractor that is
not a C# parser: it fails closed on anything outside the supported shapes.

These files are Engine source, used here as test and evidence input only. They are not
compiled, not run, and not shipped by the Factory.
