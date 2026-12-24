#!/usr/bin/env python3
"""V3 real-microphone smoke test (Windows WinMM; no extra pip dependency).

Records a short PCM clip from a chosen microphone, feeds it through the real
EnergyVAD + SherpaOnnxStreamingASR + StreamingVoicePipeline (audio-timeline
replay) and prints partial/stable/final events. Audio is NOT saved and is
discarded after the run. This is a local wiring/microphone test, not a human
speech-quality acceptance.

Examples:
  python scripts/acceptance/v3_mic_smoke.py --list
  python scripts/acceptance/v3_mic_smoke.py --check --device 0
  python scripts/acceptance/v3_mic_smoke.py --seconds 6 --device 0
  python scripts/acceptance/v3_mic_smoke.py --seconds 6 --device-name "High Definition"
"""
from __future__ import annotations

import argparse
import array
import asyncio
import ctypes
import ctypes.wintypes as wt
import math
import pathlib
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

if sys.platform != "win32":
    print("This WinMM microphone smoke test only runs on Windows.")
    raise SystemExit(2)

winmm = ctypes.WinDLL("winmm")
WAVE_MAPPER = 0xFFFFFFFF
WAVE_FORMAT_PCM = 1
CALLBACK_NULL = 0
WHDR_DONE = 0x00000001


class WAVEFORMATEX(ctypes.Structure):
    _fields_ = [
        ("wFormatTag", wt.WORD), ("nChannels", wt.WORD),
        ("nSamplesPerSec", wt.DWORD), ("nAvgBytesPerSec", wt.DWORD),
        ("nBlockAlign", wt.WORD), ("wBitsPerSample", wt.WORD), ("cbSize", wt.WORD),
    ]


class WAVEHDR(ctypes.Structure):
    _fields_ = [
        ("lpData", ctypes.c_void_p), ("dwBufferLength", wt.DWORD),
        ("dwBytesRecorded", wt.DWORD), ("dwUser", ctypes.c_void_p),
        ("dwFlags", wt.DWORD), ("dwLoops", wt.DWORD),
        ("lpNext", ctypes.c_void_p), ("reserved", ctypes.c_void_p),
    ]


class WAVEINCAPSW(ctypes.Structure):
    _fields_ = [
        ("wMid", wt.WORD), ("wPid", wt.WORD), ("vDriverVersion", wt.UINT),
        ("szPname", wt.WCHAR * 32), ("dwFormats", wt.DWORD),
        ("wChannels", wt.WORD), ("wReserved1", wt.WORD),
    ]


winmm.waveInGetNumDevs.restype = wt.UINT
winmm.waveInGetDevCapsW.argtypes = [wt.UINT, ctypes.POINTER(WAVEINCAPSW), wt.UINT]
winmm.waveInGetDevCapsW.restype = wt.UINT
winmm.waveInOpen.argtypes = [ctypes.POINTER(ctypes.c_void_p), wt.UINT, ctypes.POINTER(WAVEFORMATEX), ctypes.c_void_p, ctypes.c_void_p, wt.DWORD]
winmm.waveInOpen.restype = wt.UINT
winmm.waveInPrepareHeader.argtypes = [ctypes.c_void_p, ctypes.POINTER(WAVEHDR), wt.UINT]
winmm.waveInPrepareHeader.restype = wt.UINT
winmm.waveInUnprepareHeader.argtypes = [ctypes.c_void_p, ctypes.POINTER(WAVEHDR), wt.UINT]
winmm.waveInUnprepareHeader.restype = wt.UINT
winmm.waveInAddBuffer.argtypes = [ctypes.c_void_p, ctypes.POINTER(WAVEHDR), wt.UINT]
winmm.waveInAddBuffer.restype = wt.UINT
winmm.waveInStart.argtypes = [ctypes.c_void_p]
winmm.waveInStart.restype = wt.UINT
winmm.waveInStop.argtypes = [ctypes.c_void_p]
winmm.waveInStop.restype = wt.UINT
winmm.waveInReset.argtypes = [ctypes.c_void_p]
winmm.waveInReset.restype = wt.UINT
winmm.waveInClose.argtypes = [ctypes.c_void_p]
winmm.waveInClose.restype = wt.UINT


def list_devices() -> list[tuple[int, str, int]]:
    out = []
    n = int(winmm.waveInGetNumDevs())
    for i in range(n):
        caps = WAVEINCAPSW()
        if winmm.waveInGetDevCapsW(i, ctypes.byref(caps), ctypes.sizeof(caps)) == 0:
            out.append((i, str(caps.szPname), int(caps.wChannels)))
    return out


def choose_device(arg_device: int | None, arg_name: str | None, devices: list[tuple[int, str, int]]) -> int:
    if arg_device is not None:
        if not any(d[0] == arg_device for d in devices):
            raise SystemExit(f"microphone index {arg_device} does not exist (use --list)")
        return arg_device
    if arg_name:
        matches = [d for d in devices if arg_name.casefold() in d[1].casefold()]
        if not matches:
            raise SystemExit(f"no microphone name contains {arg_name!r} (use --list)")
        return matches[0][0]
    # Prefer a physical HD/Realtek/USB/array mic over virtual cable devices.
    for d in devices:
        name = d[1].casefold()
        if any(k in name for k in ("high definition", "realtek", "usb", "array", "麦克风")) and not any(k in name for k in ("todesk", "virtual", "cable", "steam", "vb-audio")):
            return d[0]
    return devices[0][0] if devices else WAVE_MAPPER


def record_pcm(device_index: int, seconds: float) -> tuple[bytes, int, int]:
    """Record mono/stereo PCM16 via WinMM and return (pcm, rate, channels)."""
    formats = [(16000, 1), (44100, 1), (48000, 1), (48000, 2), (44100, 2)]
    last = None
    for rate, channels in formats:
        fmt = WAVEFORMATEX(
            WAVE_FORMAT_PCM, channels, rate, rate * channels * 2, channels * 2, 16, 0
        )
        handle = ctypes.c_void_p()
        rc = winmm.waveInOpen(ctypes.byref(handle), device_index, ctypes.byref(fmt), None, None, CALLBACK_NULL)
        if rc != 0:
            last = f"waveInOpen rc={rc} rate={rate} ch={channels}"
            continue
        try:
            nbytes = int(rate * channels * 2 * seconds)
            buf = ctypes.create_string_buffer(nbytes)
            hdr = WAVEHDR()
            hdr.lpData = ctypes.cast(buf, ctypes.c_void_p)
            hdr.dwBufferLength = nbytes
            hdr.dwBytesRecorded = 0
            rc = winmm.waveInPrepareHeader(handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
            if rc != 0:
                last = f"waveInPrepareHeader rc={rc}"
                continue
            rc = winmm.waveInAddBuffer(handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
            if rc != 0:
                last = f"waveInAddBuffer rc={rc}"
                winmm.waveInUnprepareHeader(handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
                continue
            rc = winmm.waveInStart(handle)
            if rc != 0:
                last = f"waveInStart rc={rc}"
                winmm.waveInUnprepareHeader(handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
                continue
            time.sleep(seconds + 0.15)
            winmm.waveInStop(handle)
            winmm.waveInReset(handle)
            got = int(hdr.dwBytesRecorded) or nbytes
            raw = bytes(buf.raw[:got])
            winmm.waveInUnprepareHeader(handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
            return raw, rate, channels
        finally:
            winmm.waveInClose(handle)
    raise SystemExit("could not open the microphone: " + (last or "unknown error"))


def to_mono_16k(pcm: bytes, rate: int, channels: int) -> bytes:
    from freefall.audio.sources import resample

    if channels > 1:
        arr = array.array("h")
        arr.frombytes(pcm[: len(pcm) // (2 * channels) * 2 * channels])
        mono = array.array("h", (sum(arr[i:i + channels]) // channels for i in range(0, len(arr), channels)))
        pcm = mono.tobytes()
    if rate != 16000:
        pcm = resample(pcm, rate, 16000)
    return pcm


def rms_dbfs(pcm: bytes) -> float:
    arr = array.array("h")
    arr.frombytes(pcm[: len(pcm) // 2 * 2])
    if not arr:
        return -120.0
    acc = sum(v * v for v in arr) / len(arr)
    return 20 * math.log10(max(1e-9, math.sqrt(acc) / 32768.0))


async def transcribe(pcm: bytes, *, partial_ms: int, stable_ms: int) -> list:
    try:
        from freefall.audio.streaming import (
            SherpaOnnxStreamingASR, StreamingVoicePipeline, SpeechEventBus,
            discover_sherpa_model, feed_wav_replay, local_asr_capabilities,
        )
        from freefall.audio.vad import EnergyVAD
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(f"V3 streaming modules unavailable: {type(exc).__name__}: {exc}") from exc
    caps = local_asr_capabilities()
    if not caps.get("local_streaming_adapter"):
        raise SystemExit("sherpa-onnx streaming adapter/model is not available. Check D:\\tools\\sherpa-onnx and run from D:\\aivela\\.venv.")
    asr = SherpaOnnxStreamingASR(num_threads=2)
    bus = SpeechEventBus(maxlen=64)
    pipeline = StreamingVoicePipeline(
        asr, session_id="mic-smoke", generation=1, rate=16000,
        partial_interval_ms=partial_ms, stable_after_ms=stable_ms,
        vad=EnergyVAD(rate=16000, start_ms=90, hangover_ms=650, noise_escape_ms=900),
        bus=bus,
    )
    pipeline.start()
    events = await feed_wav_replay(pipeline, pcm, 16000, tail_silence_s=0.9)
    return events


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true", help="list recording devices and exit")
    ap.add_argument("--device", type=int, default=None)
    ap.add_argument("--device-name", default=None)
    ap.add_argument("--seconds", type=float, default=6.0)
    ap.add_argument("--check", action="store_true", help="record a short clip and report level only (no ASR)")
    ap.add_argument("--partial-ms", type=int, default=300)
    ap.add_argument("--stable-ms", type=int, default=600)
    args = ap.parse_args()
    devices = list_devices()
    print("Recording devices:")
    for idx, name, ch in devices:
        print(f"  [{idx}] {name} ({ch} ch)")
    if args.list:
        return 0
    if not devices:
        print("No microphone detected by Windows WinMM.")
        return 1
    idx = choose_device(args.device, args.device_name, devices)
    name = next(d[1] for d in devices if d[0] == idx)
    seconds = max(1.0, min(30.0, args.seconds))
    if args.check:
        pcm, rate, ch = record_pcm(idx, 1.0)
        mono = to_mono_16k(pcm, rate, ch)
        print(f"Using [{idx}] {name}: opened OK, captured {len(pcm)} bytes at {rate} Hz/{ch} ch, level {rms_dbfs(mono):.1f} dBFS (discarded)")
        return 0
    print(f"\nUsing [{idx}] {name}")
    print(f"Recording {seconds:.1f} seconds... speak clearly now (中文或 English).")
    sys.stdout.flush()
    pcm, rate, ch = record_pcm(idx, seconds)
    mono = to_mono_16k(pcm, rate, ch)
    level = rms_dbfs(mono)
    print(f"Recorded {len(mono) / 32000:.2f}s mono@16k, level {level:.1f} dBFS (audio kept in memory only)")
    if level < -55.0:
        print("WARNING: signal is very quiet near silence. Check Windows input device/volume and try another --device index.")
    events = asyncio.run(transcribe(mono, partial_ms=args.partial_ms, stable_ms=args.stable_ms))
    finals = [e for e in events if e.kind == "final"]
    print("\nSpeech events:")
    for e in events:
        if e.kind in ("partial", "stable", "final", "speech_started", "speech_ended", "error"):
            print(f"  {e.kind:13s} seq={e.seq} t={e.start_ms}ms..{e.end_ms}ms {e.text!r}" + (f" payload={e.payload}" if e.payload else ""))
    if not finals:
        print("\nNo final transcript. Possible causes: mic muted/too far, wrong device (ToDesk virtual mic), or speech too short (<0.5s).")
        return 2
    print("\nFINAL:")
    for f in finals:
        print(" ", f.text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
