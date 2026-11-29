#!/usr/bin/env python3
"""weekly_recap.py - Build a 9:16 weekly recap video from a folder of raw clips.

Pipeline
--------
  1. Plan    : pick one highlight window per clip, with cut points snapped to the
               music beat grid (librosa) and rounded to whole frames (no drift).
  2. Assemble: one ffmpeg filter graph does crop/blur-pad to 1080x1920, frame rate,
               and hard cuts (concat) or 0.2 s crossfades (xfade + acrossfade).
  3. Audio   : two-pass EBU R128 loudnorm. Voice/clip audio -> -14 LUFS, music ->
               -24 LUFS, plus optional sidechain ducking, then a final -14 LUFS /
               -1 dBTP master pass.
  4. Captions: Whisper (faster-whisper, else openai-whisper) with word timestamps
               -> short caption chunks -> .srt (to upload) + .ass (to burn in).
  5. Render  : burn the .ass captions, encode H.264/AAC with +faststart.

Example
-------
  python weekly_recap.py ./clips/week01 -o recap_week01.mp4 \
      --music music.mp3 --voiceover vo.wav --duration 30
"""

from __future__ import annotations

import argparse
import csv
import importlib.util
import json
import logging
import math
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("recap")

VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".m4v", ".webm", ".avi"}
SAMPLE_RATE = 48_000


class RecapError(RuntimeError):
    """A failure the user can fix (bad input, missing tool)."""


# --------------------------------------------------------------------------- #
# Dependency checks
# --------------------------------------------------------------------------- #
def check_dependencies(need_captions: bool, need_beats: bool) -> dict[str, bool]:
    """Fail fast on hard requirements; report which optional features are available."""
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            raise RecapError(
                f"'{tool}' not found on PATH. Install it first: "
                "winget install Gyan.FFmpeg | brew install ffmpeg | sudo apt install ffmpeg"
            )

    filters = run(["ffmpeg", "-hide_banner", "-filters"], capture=True).stdout
    if need_captions and not re.search(r"\sass\s", filters):
        raise RecapError("This ffmpeg build lacks libass (the 'ass' filter), so captions "
                         "can't be burned in. Use a full build (e.g. gyan.dev 'full') or --no-captions.")

    if importlib.util.find_spec("ffmpeg") is None:
        raise RecapError("Python package 'ffmpeg-python' missing: pip install ffmpeg-python")

    has = {
        "librosa": importlib.util.find_spec("librosa") is not None,
        "faster_whisper": importlib.util.find_spec("faster_whisper") is not None,
        "whisper": importlib.util.find_spec("whisper") is not None,
    }
    if need_captions and not (has["faster_whisper"] or has["whisper"]):
        raise RecapError("No Whisper backend: pip install faster-whisper (or openai-whisper), "
                         "or run with --no-captions.")
    if need_beats and not has["librosa"]:
        log.warning("librosa not installed: cuts will follow --bpm (or a fixed grid) "
                    "instead of detected beats. pip install librosa")
    return has


# --------------------------------------------------------------------------- #
# Small ffmpeg helpers
# --------------------------------------------------------------------------- #
def run(cmd: list[str], capture: bool = False, cwd: Path | None = None) -> subprocess.CompletedProcess:
    log.debug("$ %s", " ".join(cmd))
    proc = subprocess.run(cmd, cwd=cwd, text=True, encoding="utf-8", errors="replace",
                          stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                          stderr=subprocess.PIPE)
    if proc.returncode != 0:
        tail = "\n".join(proc.stderr.strip().splitlines()[-15:])
        raise RecapError(f"Command failed ({proc.returncode}): {cmd[0]} ...\n{tail}")
    return proc


@dataclass
class ClipInfo:
    path: Path
    duration: float
    width: int
    height: int
    has_audio: bool


def probe(path: Path) -> ClipInfo:
    import ffmpeg  # ffmpeg-python

    try:
        meta = ffmpeg.probe(str(path))
    except ffmpeg.Error as exc:
        raise RecapError(f"ffprobe failed on {path.name}: {exc.stderr.decode(errors='replace')[-300:]}")
    vstreams = [s for s in meta["streams"] if s["codec_type"] == "video"]
    if not vstreams:
        raise RecapError(f"{path.name} has no video stream")
    v = vstreams[0]
    duration = float(meta["format"].get("duration") or v.get("duration") or 0)
    return ClipInfo(path, duration, int(v["width"]), int(v["height"]),
                    any(s["codec_type"] == "audio" for s in meta["streams"]))


def media_duration(path: Path) -> float:
    import ffmpeg
    return float(ffmpeg.probe(str(path))["format"]["duration"])


def natural_key(p: Path) -> list:
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", p.name)]


# --------------------------------------------------------------------------- #
# 1. Planning: beats -> cut points -> highlight windows
# --------------------------------------------------------------------------- #
def detect_beats(music: Path | None, bpm: float | None, has_librosa: bool) -> tuple[list[float] | None, float]:
    """Return (beat times relative to the first beat, music start offset in seconds)."""
    if music and has_librosa:
        import librosa
        y, sr = librosa.load(str(music), sr=22_050, mono=True)
        tempo, frames = librosa.beat.beat_track(y=y, sr=sr, units="frames")
        beats = librosa.frames_to_time(frames, sr=sr).tolist()
        if len(beats) >= 4:
            offset = beats[0]
            log.info("Detected %d beats (~%.0f BPM); music starts at first beat (%.2fs)",
                     len(beats), float(tempo if not hasattr(tempo, "__len__") else tempo[0]), offset)
            return [b - offset for b in beats], offset
        log.warning("Beat tracking found too few beats; falling back to a fixed grid")
    if bpm:
        period = 60.0 / bpm
        return [i * period for i in range(2000)], 0.0
    return None, 0.0


def plan_durations(n_clips: int, target: float | None, highlight: float,
                   beats: list[float] | None, fps: int) -> list[float]:
    """Segment durations whose cut points land on beats AND on whole frames."""
    if target is None:
        target = n_clips * highlight
    n = max(1, min(n_clips, round(target / highlight)))
    if n < n_clips:
        log.info("Target %.1fs / %.1fs highlights -> using the first %d of %d clips",
                 target, highlight, n, n_clips)

    ideal_cuts = [(k + 1) * target / n for k in range(n)]
    if beats:
        # Extend the grid past the end of the song so long targets still snap.
        period = (beats[-1] - beats[0]) / max(1, len(beats) - 1)
        grid = list(beats)
        while grid[-1] < target + period:
            grid.append(grid[-1] + period)
        cuts, prev = [], 0.0
        for ideal in ideal_cuts:
            candidates = [g for g in grid if g > prev + 0.4 * highlight]
            snap = min(candidates, key=lambda g: abs(g - ideal))
            cuts.append(snap)
            prev = snap
    else:
        cuts = ideal_cuts

    # Quantise cut *times* (not durations) to frames: rounding error never accumulates.
    frames = [0] + [round(c * fps) for c in cuts]
    return [(b - a) / fps for a, b in zip(frames, frames[1:])]


def audio_energy_profile(path: Path, hop: float = 0.1) -> list[float]:
    """RMS loudness of the clip's audio every `hop` seconds (empty list if no audio)."""
    import numpy as np

    proc = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-vn", "-ac", "1",
                           "-ar", "8000", "-f", "s16le", "-"], stdout=subprocess.PIPE)
    if proc.returncode != 0 or not proc.stdout:
        return []
    pcm = np.frombuffer(proc.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    win = int(8000 * hop)
    usable = len(pcm) // win * win
    if usable == 0:
        return []
    return np.sqrt((pcm[:usable].reshape(-1, win) ** 2).mean(axis=1)).tolist()


def choose_highlight_start(clip_duration: float, seg_len: float,
                           energy: list[float], hop: float = 0.1) -> float:
    """Pick where the highlight window starts inside a clip.

    clip_duration : length of the source clip (s)
    seg_len       : how long the window must be (s), already beat/frame-snapped
    energy        : RMS loudness every `hop` seconds (see audio_energy_profile);
                    empty if the clip has no audio
    Returns a start time in [0, clip_duration - seg_len].

    TODO(Bradley): this default takes the window from the middle of the clip.
    Swap in your own "best moment" rule here (5-10 lines). Options:
      * loudest window: slide a seg_len window over `energy`, pick the max sum
        (good for reactions/crowd noise, bad for quiet B-roll)
      * middle, nudged toward the peak by up to +/-1 s (safer, still smart)
      * skip the first ~0.5 s (people often fumble the start of a recording)
    """
    latest = max(0.0, clip_duration - seg_len)
    return min(latest, max(0.0, (clip_duration - seg_len) / 2))


@dataclass
class Segment:
    clip: ClipInfo
    start: float
    duration: float  # on-screen time, excluding any crossfade overlap


def load_timestamps(csv_path: Path, folder: Path) -> list[tuple[Path, float, float | None]]:
    """CSV columns: file,start[,duration]  (header row optional)."""
    rows = []
    with csv_path.open(newline="", encoding="utf-8-sig") as fh:
        for row in csv.reader(fh):
            if not row or row[0].strip().lower() in ("file", "#") or row[0].startswith("#"):
                continue
            p = Path(row[0].strip())
            p = p if p.is_absolute() else folder / p
            if not p.exists():
                raise RecapError(f"Timestamp file references missing clip: {p}")
            dur = float(row[2]) if len(row) > 2 and row[2].strip() else None
            rows.append((p, float(row[1]), dur))
    if not rows:
        raise RecapError(f"No usable rows in {csv_path}")
    return rows


def build_plan(args, clips: list[ClipInfo], beats: list[float] | None) -> list[Segment]:
    if args.timestamps:
        rows = load_timestamps(args.timestamps, args.input_dir)
        by_path = {c.path.resolve(): c for c in clips}
        durs = plan_durations(len(rows), args.duration, args.highlight, beats, args.fps)
        segs = []
        for (p, start, dur), planned in zip(rows, durs):
            clip = by_path.get(p.resolve()) or probe(p)
            segs.append(Segment(clip, start, dur or planned))
        return segs

    durs = plan_durations(len(clips), args.duration, args.highlight, beats, args.fps)
    segs = []
    for clip, dur in zip(clips, durs):
        if clip.duration < dur:
            log.warning("%s is only %.2fs (needs %.2fs); last frame will be held",
                        clip.path.name, clip.duration, dur)
        energy = audio_energy_profile(clip.path) if clip.has_audio else []
        start = choose_highlight_start(clip.duration, dur, energy)
        segs.append(Segment(clip, start, dur))
    return segs


# --------------------------------------------------------------------------- #
# 2. Assembly: one filter graph, 9:16, cuts or crossfades
# --------------------------------------------------------------------------- #
def fit_filter(i: int, mode: str, w: int, h: int) -> str:
    """Video chain for input i, ending in a label [f{i}] at exactly w x h."""
    if mode == "crop":  # fill the frame, crop the sides (16:9 keeps the centre ~32%)
        return (f"[{i}:v]scale={w}:{h}:force_original_aspect_ratio=increase,"
                f"crop={w}:{h}[f{i}]")
    # "blur": full 16:9 frame centred over a blurred, zoomed copy of itself
    return (f"[{i}:v]split=2[bg{i}][fg{i}];"
            f"[bg{i}]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},"
            f"boxblur=25:2,eq=brightness=-0.08[bgb{i}];"
            f"[fg{i}]scale={w}:{h}:force_original_aspect_ratio=decrease[fgs{i}];"
            f"[bgb{i}][fgs{i}]overlay=(W-w)/2:(H-h)/2[f{i}]")


def assemble(segs: list[Segment], out_video: Path, out_audio: Path, args) -> float:
    w, h, fps = args.width, args.height, args.fps
    fade = args.fade if args.transition == "fade" and len(segs) > 1 else 0.0
    inputs, graph = [], []

    for i, seg in enumerate(segs):
        # Every segment except the last carries `fade` extra seconds that the next
        # clip fades over, so each new clip becomes visible exactly on its beat.
        span = seg.duration + (fade if i < len(segs) - 1 else 0.0)
        inputs += ["-ss", f"{seg.start:.3f}", "-t", f"{span + 0.5:.3f}", "-i", str(seg.clip.path)]
        graph.append(fit_filter(i, args.fit, w, h))
        graph.append(f"[f{i}]setsar=1,fps={fps},format=yuv420p,"
                     f"tpad=stop_mode=clone:stop_duration={span:.3f},"
                     f"trim=duration={span:.3f},setpts=PTS-STARTPTS[v{i}]")
        if seg.clip.has_audio:
            graph.append(f"[{i}:a]aresample={SAMPLE_RATE},"
                         f"aformat=sample_fmts=fltp:channel_layouts=stereo,"
                         f"apad,atrim=duration={span:.3f},asetpts=PTS-STARTPTS[a{i}]")
        else:
            graph.append(f"anullsrc=r={SAMPLE_RATE}:cl=stereo,atrim=duration={span:.3f},"
                         f"aformat=sample_fmts=fltp:channel_layouts=stereo[a{i}]")

    if fade == 0.0:
        labels = "".join(f"[v{i}][a{i}]" for i in range(len(segs)))
        graph.append(f"{labels}concat=n={len(segs)}:v=1:a=1[vout][aout]")
    else:
        vprev, aprev, offset = "v0", "a0", 0.0
        for i in range(1, len(segs)):
            offset += segs[i - 1].duration  # the beat where clip i takes over
            vo, ao = ("vout", "aout") if i == len(segs) - 1 else (f"vx{i}", f"ax{i}")
            graph.append(f"[{vprev}][v{i}]xfade=transition=fade:duration={fade}:"
                         f"offset={offset:.3f}[{vo}]")
            graph.append(f"[{aprev}][a{i}]acrossfade=d={fade}[{ao}]")
            vprev, aprev = vo, ao

    total = sum(s.duration for s in segs)
    run(["ffmpeg", "-y", "-hide_banner", *inputs,
         "-filter_complex", ";".join(graph),
         "-map", "[vout]", "-c:v", "libx264", "-preset", "fast", "-crf", "14", "-an",
         "-t", f"{total:.3f}", str(out_video),
         "-map", "[aout]", "-c:a", "pcm_s16le", "-ar", str(SAMPLE_RATE),
         "-t", f"{total:.3f}", str(out_audio)])
    return total


# --------------------------------------------------------------------------- #
# 3. Audio: two-pass loudnorm, ducking, master
# --------------------------------------------------------------------------- #
def loudnorm_2pass(src: Path, dst: Path, lufs: float, tp: float = -1.5, lra: float = 11) -> bool:
    """Normalise src to `lufs` integrated loudness. Returns False if src is silent."""
    base = f"loudnorm=I={lufs}:TP={tp}:LRA={lra}"
    err = run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(src),
               "-af", base + ":print_format=json", "-f", "null", "-"]).stderr
    match = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", err, re.S)
    if not match:
        raise RecapError(f"Could not read loudnorm stats for {src.name}")
    m = json.loads(match.group(0))
    if m["input_i"] in ("-inf", "inf") or float(m["input_i"]) < -70:
        log.warning("%s is silent; skipping normalisation", src.name)
        shutil.copyfile(src, dst)
        return False
    af = (f"{base}:measured_I={m['input_i']}:measured_TP={m['input_tp']}:"
          f"measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}:"
          f"offset={m['target_offset']}:linear=true")
    run(["ffmpeg", "-y", "-hide_banner", "-i", str(src), "-af", af,
         "-ar", str(SAMPLE_RATE), "-ac", "2", str(dst)])
    log.info("  %s: %.1f LUFS -> %.1f LUFS", src.name, float(m["input_i"]), lufs)
    return True


def build_audio(clip_audio: Path, total: float, music_offset: float, work: Path, args) -> tuple[Path, Path]:
    """Return (final mixed track, normalised voice track used for captions)."""
    log.info("Audio: normalising")
    raw_voice = work / "voice_raw.wav"
    if args.voiceover:
        run(["ffmpeg", "-y", "-hide_banner", "-i", str(args.voiceover), "-af", "apad",
             "-t", f"{total:.3f}", "-ar", str(SAMPLE_RATE), "-ac", "2", str(raw_voice)])
        if media_duration(args.voiceover) > total + 0.5:
            log.warning("Voiceover is longer than the %.1fs video and will be cut off", total)
    else:
        shutil.copyfile(clip_audio, raw_voice)
    voice = work / "voice_norm.wav"
    loudnorm_2pass(raw_voice, voice, args.voice_lufs)

    if not args.music:
        mix = work / "mix.wav"
        shutil.copyfile(voice, mix)
        return mix, voice

    raw_music = work / "music_raw.wav"
    fade_out = min(1.5, total / 4)
    run(["ffmpeg", "-y", "-hide_banner", "-stream_loop", "-1", "-ss", f"{music_offset:.3f}",
         "-i", str(args.music), "-t", f"{total:.3f}",
         "-af", f"afade=t=out:st={total - fade_out:.3f}:d={fade_out:.3f}",
         "-ar", str(SAMPLE_RATE), "-ac", "2", str(raw_music)])
    music = work / "music_norm.wav"
    loudnorm_2pass(raw_music, music, args.music_lufs)

    # Music already sits 10 LU under the voice. Optional sidechain adds a few dB
    # of dip only while someone is actually talking.
    if args.no_duck:
        graph = "[0:a][1:a]amix=inputs=2:normalize=0:duration=first,alimiter=limit=0.89[out]"
    else:
        graph = ("[0:a]asplit=2[v][sc];"
                 "[1:a][sc]sidechaincompress=threshold=0.03:ratio=4:attack=15:release=350[m];"
                 "[v][m]amix=inputs=2:normalize=0:duration=first,alimiter=limit=0.89[out]")
    premix = work / "premix.wav"
    run(["ffmpeg", "-y", "-hide_banner", "-i", str(voice), "-i", str(music),
         "-filter_complex", graph, "-map", "[out]", "-ar", str(SAMPLE_RATE), str(premix)])

    log.info("Audio: mastering mix")
    mix = work / "mix.wav"
    loudnorm_2pass(premix, mix, args.voice_lufs, tp=-1.0)
    return mix, voice


# --------------------------------------------------------------------------- #
# 4. Captions: Whisper -> word chunks -> .srt + .ass
# --------------------------------------------------------------------------- #
def transcribe_words(audio: Path, model_name: str, language: str | None,
                     has: dict[str, bool]) -> list[tuple[float, float, str]]:
    log.info("Captions: transcribing with Whisper '%s' (first run downloads the model)", model_name)
    words: list[tuple[float, float, str]] = []
    if has["faster_whisper"]:
        from faster_whisper import WhisperModel
        model = WhisperModel(model_name, device="auto", compute_type="default")
        segments, _ = model.transcribe(str(audio), language=language,
                                       word_timestamps=True, vad_filter=True)
        for seg in segments:
            words += [(w.start, w.end, w.word.strip()) for w in (seg.words or [])]
    else:
        import whisper
        model = whisper.load_model(model_name)
        result = model.transcribe(str(audio), language=language, word_timestamps=True)
        for seg in result["segments"]:
            words += [(w["start"], w["end"], w["word"].strip()) for w in seg.get("words", [])]
    return [w for w in words if w[2]]


def chunk_words(words, max_words: int, max_gap: float = 0.6, max_len: float = 1.8):
    """Group words into short punchy captions (Shorts/Reels style)."""
    chunks, cur = [], []
    for w in words:
        if cur and (len(cur) >= max_words or w[0] - cur[-1][1] > max_gap
                    or w[1] - cur[0][0] > max_len or cur[-1][2][-1:] in ".?!"):
            chunks.append(cur)
            cur = []
        cur.append(w)
    if cur:
        chunks.append(cur)
    return [(c[0][0], c[-1][1], " ".join(x[2] for x in c)) for c in chunks]


def _ts(t: float, sep: str, cs: bool) -> str:
    t = max(0.0, t)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    if cs:  # ASS: H:MM:SS.cc
        return f"{int(h)}:{int(m):02d}:{s:05.2f}"
    return f"{int(h):02d}:{int(m):02d}:{int(s):02d}{sep}{int(round((s % 1) * 1000)) % 1000:03d}"


def write_captions(chunks, srt: Path, ass: Path, args) -> None:
    with srt.open("w", encoding="utf-8") as fh:
        for i, (a, b, text) in enumerate(chunks, 1):
            fh.write(f"{i}\n{_ts(a, ',', False)} --> {_ts(b, ',', False)}\n{text}\n\n")

    # ASS with PlayRes = real frame size, so font size and margins are true pixels.
    # Alignment 2 = bottom-centre; MarginV 30% of height lands text in the
    # lower-middle third and clear of the TikTok/Reels/Shorts UI.
    margin_v = int(args.height * 0.30)
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {args.width}
PlayResY: {args.height}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Recap,{args.font},{args.font_size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,{args.outline},2,2,80,80,{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    with ass.open("w", encoding="utf-8") as fh:
        fh.write(header)
        for a, b, text in chunks:
            text = text.upper() if args.uppercase else text
            text = text.replace("{", "(").replace("}", ")").replace("\n", " ")
            fh.write(f"Dialogue: 0,{_ts(a, '.', True)},{_ts(b, '.', True)},Recap,,0,0,0,,{text}\n")


# --------------------------------------------------------------------------- #
# 5. Final render
# --------------------------------------------------------------------------- #
def render(video: Path, audio: Path, ass: Path | None, out: Path, work: Path) -> None:
    log.info("Render: encoding %s", out.name)
    vf = ["-vf", f"ass={ass.name}"] if ass else []  # relative name: no Windows ':' escaping hell
    run(["ffmpeg", "-y", "-hide_banner", "-i", str(video.resolve()), "-i", str(audio.resolve()),
         "-map", "0:v", "-map", "1:a", *vf,
         "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-profile:v", "high",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
         "-movflags", "+faststart", "-shortest", str(out.resolve())], cwd=work)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Assemble a 9:16 weekly recap from raw clips.",
                                formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument("input_dir", type=Path, help="Folder of raw clips")
    p.add_argument("-o", "--output", type=Path, default=Path("weekly_recap.mp4"))
    p.add_argument("-d", "--duration", type=float, help="Target length in seconds (default: clips x highlight)")
    p.add_argument("--highlight", type=float, default=2.5, help="Seconds taken from each clip")
    p.add_argument("--timestamps", type=Path, help="CSV of file,start[,duration] to override auto-picking")
    p.add_argument("--music", type=Path, help="Background music track")
    p.add_argument("--voiceover", type=Path, help="Separate VO track (default: use the clips' own audio)")
    p.add_argument("--bpm", type=float, help="Beat grid to use if librosa is unavailable")
    p.add_argument("--transition", choices=["cut", "fade"], default="cut")
    p.add_argument("--fade", type=float, default=0.2, help="Crossfade length when --transition fade")
    p.add_argument("--fit", choices=["crop", "blur"], default="crop",
                   help="16:9 sources: crop to fill, or blur-pad to keep the whole frame")
    p.add_argument("--width", type=int, default=1080)
    p.add_argument("--height", type=int, default=1920)
    p.add_argument("--fps", type=int, default=30)
    p.add_argument("--voice-lufs", type=float, default=-14.0)
    p.add_argument("--music-lufs", type=float, default=-24.0)
    p.add_argument("--no-duck", action="store_true", help="Disable sidechain ducking (static -24 LUFS bed only)")
    p.add_argument("--no-captions", action="store_true")
    p.add_argument("--whisper-model", default="small", help="tiny/base/small/medium/large-v3")
    p.add_argument("--language", help="Force language code, e.g. en (default: auto-detect)")
    p.add_argument("--font", default="Arial", help="Installed font name, e.g. Anton, Montserrat ExtraBold")
    p.add_argument("--font-size", type=int, default=84)
    p.add_argument("--outline", type=int, default=6, help="Black stroke width in px")
    p.add_argument("--max-words", type=int, default=3, help="Words per caption chunk")
    p.add_argument("--uppercase", action="store_true")
    p.add_argument("--dry-run", action="store_true", help="Print the cut plan and exit")
    p.add_argument("--keep-temp", action="store_true")
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(levelname)-7s %(message)s")
    try:
        if not args.input_dir.is_dir():
            raise RecapError(f"Input folder not found: {args.input_dir}")
        for opt in ("music", "voiceover", "timestamps"):
            path = getattr(args, opt)
            if path and not path.is_file():
                raise RecapError(f"--{opt} file not found: {path}")
        if args.transition == "fade" and not 0 < args.fade < args.highlight / 2:
            raise RecapError("--fade must be > 0 and shorter than half of --highlight")

        has = check_dependencies(need_captions=not args.no_captions, need_beats=bool(args.music))

        files = sorted((f for f in args.input_dir.iterdir() if f.suffix.lower() in VIDEO_EXTS),
                       key=natural_key)
        if not files:
            raise RecapError(f"No video files ({', '.join(sorted(VIDEO_EXTS))}) in {args.input_dir}")
        clips = [probe(f) for f in files]
        log.info("Found %d clips in %s", len(clips), args.input_dir)

        beats, music_offset = detect_beats(args.music, args.bpm, has["librosa"])
        segs = build_plan(args, clips, beats)
        t = 0.0
        for s in segs:
            log.info("  %6.2fs  %-32s from %6.2fs for %.2fs", t, s.clip.path.name[:32], s.start, s.duration)
            t += s.duration
        log.info("Planned length: %.2fs", t)
        if args.dry_run:
            return 0

        work = Path(tempfile.mkdtemp(prefix="recap_"))
        try:
            log.info("Assemble: %d segments, %s, fit=%s", len(segs), args.transition, args.fit)
            video, clip_audio = work / "assembled.mp4", work / "clip_audio.wav"
            total = assemble(segs, video, clip_audio, args)

            mix, voice = build_audio(clip_audio, total, music_offset, work, args)

            ass = None
            if not args.no_captions:
                words = transcribe_words(voice, args.whisper_model, args.language, has)
                if words:
                    chunks = chunk_words(words, args.max_words)
                    srt = args.output.with_suffix(".srt")
                    ass = work / "captions.ass"
                    write_captions(chunks, srt, ass, args)
                    log.info("Captions: %d chunks -> %s", len(chunks), srt)
                else:
                    log.warning("Whisper heard no speech; rendering without captions")

            args.output.parent.mkdir(parents=True, exist_ok=True)
            render(video, mix, ass, args.output, work)
        finally:
            if args.keep_temp:
                log.info("Temp files kept in %s", work)
            else:
                shutil.rmtree(work, ignore_errors=True)

        log.info("Done: %s (%.1fs, %dx%d)", args.output, total, args.width, args.height)
        return 0
    except RecapError as exc:
        log.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        log.error("Interrupted")
        return 130


if __name__ == "__main__":
    sys.exit(main())
