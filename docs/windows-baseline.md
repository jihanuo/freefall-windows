# Windows baseline (F0) — 2026-12-19

The reference record for the public Windows line. Every later change compares
against this: same machine class, same commands, same known failures. The
minimal traces are the pytest progress logs next to this file, one per
product path; they contain no screen content, no user data and no keys.

## Machine and versions

| Item | Value |
|---|---|
| OS | Microsoft Windows 11 专业版 (10.0.26300, x64) |
| CPU / RAM | AMD Ryzen 7 5700X 8-Core / 31.9 GB |
| GPU / displays | NVIDIA Quadro P620 + ToDesk Virtual Display Adapter |
| Python | 3.12.13 (project `.venv`, dependencies pinned in `pyproject.toml`) |
| Rust | 1.98.1 (x86_64-pc-windows-msvc), `--locked` |
| Repo baseline | `jihanuo/freefall-windows` `dev` = `main` = `b04696382cfbc68164f34131794c000589c437a7` |
| Model | offline fakes only (`fake:scripted`, `fake:fixture`, `fake` decider); no cloud model was called |
| OpenCode | not part of this baseline (the public client has no OpenCode dependency) |

## Commands

```powershell
python -m pytest -q -p no:cacheprovider <group>      # one per path, below
cargo test --locked --manifest-path clients/Cargo.toml `
  -p freefall-app -p freefall-client-core -p freefall-protocol -p freefall-windows
```

## Minimal traces per path

Each log is the unedited `-q` progress output of the listed test files
(one `.` per passed test, `s` per skip). 864 passed, 7 skipped, 0 failed.

| Path | Tests | Files | Result |
|---|---|---|---|
| Native text | 29 | `test_cli_task_input.py`, `test_commands.py`, `test_cli_task_history.py`, `test_task_queries.py` | all pass (`native_text.log`) |
| Push-to-talk | 53 | `test_issue264_ptt.py`, `test_ptt_overlay_fits.py`, `test_windows_microphone.py`, `test_windows_input.py` | all pass (`push_to_talk.log`) |
| Live | 116 | `test_live.py`, `test_live_duplex.py`, `test_live_burst.py`, `test_live_act_limit.py`, `test_live_agent_refs.py`, `test_live_late_disconnect_1374.py` | all pass (`live.log`) |
| Dry-run | 300 + 7 skipped | `test_gate_fast_path.py`, `test_gate_preview.py`, `test_cli_stops_on_refusal.py`, `test_stop_before_send.py`, `test_confirm_typeahead.py` | all pass (`dry_run.log`) |
| Background | 225 | `test_background_open_note.py`, `test_background_recovery.py`, `test_issue86_background_done.py`, `test_windows_policy.py` | all pass (`background.log`) |
| Drive | 66 | `test_drive_draw_and_turns.py`, `test_drive_signature_and_stroke_limit.py`, `test_windows_drive_type_pacing.py`, `test_gestures.py` | all pass (`drive.log`) |
| Guide | 75 | `test_guide.py`, `test_routines.py`, `test_routine_steps.py` | all pass (`guide.log`) |

Rust: see `rust.log` for the cargo output of the command above.

## Known failures on this machine (pre-existing, unrelated to the client paths above)

The full Python suite (`python -m pytest -q tests`) fails on 4–6 tests,
depending on the run:

| Test | Why it fails here | Not a regression because |
|---|---|---|
| `tests/bench/everyday_requests/test_everyday_requests.py::test_everyday_request_first_try[...]` and `::test_first_try_score` | The everyday-requests bench scores real macOS apps (Safari, Mail, Calculator); the cases vary with the installed fixtures | macOS-only bench; skipped by design in the Windows CI job |
| `tests/test_acting_lock.py::test_another_process_holds_it_until_it_dies` | spawns a helper process and reads its output; the helper's console text is decoded as UTF-8 and this machine's `cmd.exe` emits GBK | Windows console-code-page issue in the test harness, not in the lock |
| `tests/test_windows_msi_installer.py::test_the_launcher_stops_when_the_client_fails_and_never_says_ready` | same GBK console decode in the launcher test | same as above |

No test in the seven paths above fails on this machine.

## What a later change must do

1. Re-run the same groups on the same machine and diff against these logs.
2. Record any new failure with its path, the SHA under test, and whether it
   is a product failure or a harness/locale failure.
3. Never "fix" a baseline by deleting a test; update this file instead, with
   the reason.
