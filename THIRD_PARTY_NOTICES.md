# Third-party notices

## Cua Driver 0.82.1 (external structured driver, V2)

- Project: <https://github.com/trycua/cua/tree/main/libs/cua-driver>
- Release tag: `cua-driver-rs-v0.82.1` (Windows x86_64 binary asset
  `cua-driver-rs-0.82.1-windows-x86_64-binary.zip`, SHA-256
  `3ce6a9f4efb1c27e9dedda8d80755b294a1d8bcad2e854b58eda574f8c176b82`)
- License: MIT for the core driver, as stated upstream and in the V2 guide.
  Optional visual/perception extensions and the Cua cloud/sandbox are not
  used, not included, and not covered by this notice.
- Status: external runtime dependency only. No Cua binary or source is
  redistributed in this repository or in the current release package. The
  runtime locates `cua-driver.exe` from `FREEFALL_CUA_DRIVER_BIN` /
  `AIVELA_CUA_DRIVER_BIN`, `PATH` or the documented local folders; V2 is
  opt-in (`FREEFALL_COMPUTER_USE=structured`) and the default remains the
  legacy path.
- Machine-readable record (artifact hashes, runtime verification, update
  policy): `third_party/manifest.json`. Acceptance evidence:
  `docs/v2/v2-driver-contract.json`, `docs/v2/v2-wp0-results.json`.
