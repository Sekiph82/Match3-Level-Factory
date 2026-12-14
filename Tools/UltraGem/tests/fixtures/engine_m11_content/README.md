# Engine signed content-manifest fixtures (vendored, read-only)

Byte-exact copies of the Engine's committed signed starter content
`Assets/StreamingAssets/match3/Coral_Rescue/{platform}/{channel}/` from `Sekiph82/MATCH3_ENGINE` at
commit `74202f5b37d584067b053d5b1096db3530699342` (last change to these files: `9696a46`, ENG-M11 V22).
Copied with `git show 74202f5:<path>`; `.meta` files omitted. `.gitattributes` keeps them byte-exact.
`manifest.sig` is the raw 256-byte RSA-SHA256 PKCS#1 v1.5 signature over `manifest.canonical`.

`pinned_keys.json` holds the two public QA keys (`m11-mobile-qa` for Android/iOS, `m11-qa-public` for
Windows) taken from `Assets/Match3Demo/Runtime/NeutralSignedQaBootstrap.cs` (blob
`1bf2d5515c175097bb516c1115eb012d9fb2ec81`) at the same commit. They are public keys only.

The Engine is authoritative. Do not edit these files; re-vendor from a newer Engine commit and update
this table and `ENGINE_CONTENT_CONTRACT_SHA` in `Tools/UltraGem/engine_content_manifest.py` together.
Used by `Tools/UltraGem/tests/test_engine_content_manifest.py` and `test_m14_ota_replay.py`.

Verify: `git hash-object <file>` here must equal the Engine blob id below (the test does this).

| file | Engine git blob |
|---|---|
| Coral_Rescue/0/0/levels/neutral.json | 0435fa4b0b2a4a7eeb45b238444292e4a2a6701d |
| Coral_Rescue/0/0/manifest.canonical | e4d7b4003a4438b977b0bfe353a62f1fb9e445ed |
| Coral_Rescue/0/0/manifest.sig | 185c4c03f31cbb238cc21759b55560fb1d3d2782 |
| Coral_Rescue/1/0/levels/neutral.json | 0435fa4b0b2a4a7eeb45b238444292e4a2a6701d |
| Coral_Rescue/1/0/manifest.canonical | e302360eff93ecdcd343deaa4d1303cb374078d2 |
| Coral_Rescue/1/0/manifest.sig | caf00eb465de5238a2a42ca75d303f58bc6a2063 |
| Coral_Rescue/2/0/levels/neutral.json | 0435fa4b0b2a4a7eeb45b238444292e4a2a6701d |
| Coral_Rescue/2/0/manifest.canonical | f3bb11a6448bad53b622362a090f783b597b1798 |
| Coral_Rescue/2/0/manifest.sig | ac26d26fda699e7ea0303be3b15c039aec369a43 |
