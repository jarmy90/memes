import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

# Add NVIDIA CUDA 12 DLL directories (e.g., nvidia-cublas-cu12) before importing ctranslate2
_site_nvidia = Path(sys.prefix) / "Lib" / "site-packages" / "nvidia"
if _site_nvidia.exists():
    for _bin_dir in _site_nvidia.glob("*/bin"):
        if _bin_dir.is_dir():
            os.add_dll_directory(str(_bin_dir))
            os.environ["PATH"] = str(_bin_dir) + os.pathsep + os.environ.get("PATH", "")

# CRITICAL: Import ctranslate2 BEFORE faster_whisper to avoid WinError 127 on Windows
import ctranslate2
from faster_whisper import BatchedInferencePipeline, WhisperModel


WORKSPACE_DIR = Path(r"c:\Users\hp\Downloads\TAOUFIX")
TRANSCRIPTS_DIR = WORKSPACE_DIR / "transcripts"
SCRATCH_DIR = Path(
    r"C:\Users\hp\.gemini\antigravity\brain\d623dd02-2c83-4633-be40-422192668753\scratch"
)

INITIAL_PROMPT = (
    "Curso de memecoins en Pump.fun con Taoufik usando la terminal Padre (trade.padre.gg). "
    "Términos frecuentes: market cap, liquidez, volumen, holders, top traders, dev holding, "
    "bundlers, snipers, insiders, fresh wallets, fresh holding, dead cluster, Unrealized PnL, "
    "Realized PnL, Trenches, Migrated, New, Trending, Soon, slippage, stop loss, parciales, "
    "GMGN, Axiom, Solana, SOL, bonding curve, runner, scam, rug, Bubblemaps, ex-LP, mint, "
    "freeze, deployer, XIROT."
)


def format_timestamp(seconds: float) -> str:
    total = max(0, int(seconds))
    hours = total // 3600
    minutes = (total % 3600) // 60
    secs = total % 60
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def extract_wav(video_path: Path, wav_path: Path, test_seconds: int | None = None) -> None:
    cmd = ["ffmpeg", "-y", "-v", "error"]
    if test_seconds is not None:
        cmd.extend(["-t", str(test_seconds)])
    cmd.extend([
        "-i", str(video_path),
        "-vn",
        "-acodec", "pcm_s16le",
        "-ar", "16000",
        "-ac", "1",
        str(wav_path),
    ])
    subprocess.run(cmd, check=True)


def get_audio_duration(wav_path: Path) -> float:
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(wav_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return float(res.stdout.strip())


def transcribe_file(
    video_path: Path,
    out_path: Path,
    model: WhisperModel,
    batched: BatchedInferencePipeline | None,
    test_seconds: int | None = None,
) -> None:
    SCRATCH_DIR.mkdir(parents=True, exist_ok=True)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    wav_path = SCRATCH_DIR / f"{video_path.stem}.wav"
    tmp_out = out_path.with_suffix(".txt.tmp")

    print(f"\n=== Processing {video_path.name} ({video_path.stat().st_size / (1024*1024):.1f} MB) ===", flush=True)
    t0 = time.time()
    try:
        print(f"Extracting audio to {wav_path}...", flush=True)
        extract_wav(video_path, wav_path, test_seconds=test_seconds)
        audio_dur = get_audio_duration(wav_path)
        print(f"Audio extracted ({audio_dur/60:.2f} min). Starting transcription...", flush=True)

        common_kwargs = {
            "language": "es",
            "beam_size": 5,
            "vad_filter": True,
            "vad_parameters": {"min_silence_duration_ms": 500},
            "condition_on_previous_text": False,
            "initial_prompt": INITIAL_PROMPT,
        }

        def write_segments(seg_iter) -> int:
            count = 0
            next_mark = 300.0  # every 5 minutes
            with tmp_out.open("w", encoding="utf-8") as f:
                for seg in seg_iter:
                    text = seg.text.strip()
                    if not text:
                        continue
                    f.write(f"[{format_timestamp(seg.start)}] {text}\n")
                    count += 1
                    if seg.end >= next_mark:
                        elapsed = time.time() - t0
                        print(
                            f"  [{video_path.name}] Progress: {format_timestamp(seg.end)} / {format_timestamp(audio_dur)} "
                            f"(elapsed {elapsed:.1f}s, {count} segments)",
                            flush=True,
                        )
                        while seg.end >= next_mark:
                            next_mark += 300.0
            return count

        seg_count = 0
        if batched is not None:
            try:
                seg_iter, info = batched.transcribe(str(wav_path), batch_size=4, **common_kwargs)
                print(f"  Detected language: {info.language} (prob={info.language_probability:.2f})", flush=True)
                seg_count = write_segments(seg_iter)
            except Exception as exc:
                print(
                    f"[WARN] BatchedInferencePipeline failed ({exc}); falling back to standard model.transcribe",
                    flush=True,
                )
                seg_iter, info = model.transcribe(str(wav_path), **common_kwargs)
                print(f"  Detected language: {info.language} (prob={info.language_probability:.2f})", flush=True)
                seg_count = write_segments(seg_iter)
        else:
            seg_iter, info = model.transcribe(str(wav_path), **common_kwargs)
            print(f"  Detected language: {info.language} (prob={info.language_probability:.2f})", flush=True)
            seg_count = write_segments(seg_iter)

        tmp_out.replace(out_path)
        elapsed = time.time() - t0
        speed_x = audio_dur / elapsed if elapsed > 0 else 0.0
        print(
            f"=== Finished {video_path.name}: {seg_count} segments -> {out_path} | "
            f"Audio {audio_dur:.1f}s in {elapsed:.1f}s ({speed_x:.2f}x realtime) ===",
            flush=True,
        )
    finally:
        if wav_path.exists():
            wav_path.unlink()
        if tmp_out.exists():
            tmp_out.unlink()


def main() -> int:
    parser = argparse.ArgumentParser(description="Transcribe coaching .mp4 videos using faster-whisper on GPU.")
    parser.add_argument("--test-seconds", type=int, default=None, help="Run smoke test on first N seconds of smallest video.")
    parser.add_argument("--model", type=str, default="turbo", help="Whisper model name (default: turbo).")
    parser.add_argument("--device", type=str, default="cuda", help="Device (default: cuda).")
    parser.add_argument("--compute-type", type=str, default="int8", help="Compute type (default: int8).")
    parser.add_argument("--force", action="store_true", help="Re-transcribe even if output .txt exists.")
    args = parser.parse_args()

    videos = sorted(WORKSPACE_DIR.glob("*.mp4"), key=lambda p: p.stat().st_size)
    if not videos:
        print(f"No .mp4 files found in {WORKSPACE_DIR}", file=sys.stderr)
        return 1

    print(f"ctranslate2={ctranslate2.__version__}, cuda_devices={ctranslate2.get_cuda_device_count()}", flush=True)
    print(f"Loading model '{args.model}' on device='{args.device}' compute_type='{args.compute_type}'...", flush=True)
    t_load = time.time()
    model = WhisperModel(args.model, device=args.device, compute_type=args.compute_type)
    batched = BatchedInferencePipeline(model=model)
    print(f"Model loaded in {time.time() - t_load:.1f}s.", flush=True)

    if args.test_seconds is not None:
        target = videos[0]
        test_out = SCRATCH_DIR / f"smoke_test_{target.stem}.txt"
        transcribe_file(target, test_out, model, batched, test_seconds=args.test_seconds)
        print(f"\nSmoke test output preview ({test_out}):", flush=True)
        print(test_out.read_text(encoding="utf-8"), flush=True)
        return 0

    TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
    for vid in videos:
        out_path = TRANSCRIPTS_DIR / f"{vid.stem}.txt"
        if not args.force and out_path.exists() and out_path.stat().st_size > 500:
            print(f"[SKIP] {out_path.name} already exists ({out_path.stat().st_size} bytes).", flush=True)
            continue
        transcribe_file(vid, out_path, model, batched, test_seconds=None)

    print("\nAll videos processed.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
