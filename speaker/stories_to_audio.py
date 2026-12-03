#!/usr/bin/env python3
"""Convert `===`-delimited Korean stories into MP3, SRT and MP4 files.

By default every story in a source lesson is joined into one MP3/SRT/MP4 file.
Each story is introduced with an ``n번째 이야기`` announcement and stories are
separated by a configurable pause. Use ``--per-story`` for one file per story.

Two TTS engines are supported:
  * edge - Microsoft Edge online TTS via `edge-tts` (default)
  * melo - local MeloTTS via `melo.api.TTS`

Sentence-boundary events are used for SRT files with Edge TTS. MeloTTS has no
boundary events, so each text chunk is synthesized sentence-by-sentence and the
SRT is built from the measured durations of those segments.
"""

from __future__ import annotations

import argparse
import asyncio
import glob
import re
import sys
import tempfile
import wave
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from typing import Iterable, Sequence

import edge_tts
from edge_tts.srt import Subtitle, compose

from hanja_normalizer import (
    HanjaNormalizer,
    contains_hanja,
    default_api_key,
    default_base_url,
    default_model,
    normalize_srt,
)

DEFAULT_ENGINE = "edge"
DEFAULT_VOICE = "ko-KR-SunHiNeural"
DEFAULT_PATTERN = "*.txt"
DEFAULT_STORY_GAP = 1.0
ANNOUNCEMENT_GAP = 0.4
AUDIO_SAMPLE_RATE = 24_000
AUDIO_CHANNELS = 1
AUDIO_SAMPLE_WIDTH = 2
TITLE_RE = re.compile(r"^\s*={3,}\s*(.*?)\s*$")
SIZE_RE = re.compile(r"^\d+x\d+$")
SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?。！？])\s+")


@dataclass(frozen=True)
class Story:
    ordinal: int  # 1-based position inside the source file
    title: str
    body: str
    source: Path


@dataclass(frozen=True)
class ConversionTask:
    source: Path
    stories: tuple[Story, ...]
    mp3: Path
    srt: Path
    mp4: Path


@dataclass
class AudioChunk:
    wav: Path
    cues: list[Subtitle]
    duration: float
    gap_after: float = 0.0


def parse_stories(text: str, source: Path) -> list[Story]:
    """Split a text file into stories delimited by lines starting with `===`."""
    stories: list[Story] = []
    title: str | None = None
    body_lines: list[str] = []

    def flush() -> None:
        if title is None:
            return
        stories.append(
            Story(
                ordinal=len(stories) + 1,
                title=title,
                body="\n".join(body_lines).strip(),
                source=source,
            )
        )

    for line in text.splitlines():
        match = TITLE_RE.match(line)
        if match:
            flush()
            new_title = match.group(1).strip()
            # Accept both `=== Title` and `=== Title ===`.
            if new_title.endswith("==="):
                new_title = new_title[:-3].rstrip()
            title = new_title
            body_lines = []
        elif title is not None:
            body_lines.append(line.rstrip())

    flush()
    return stories


def spoken_text(story: Story, include_title: bool) -> str:
    """Build the text sent to the TTS engine."""
    parts: list[str] = []
    if include_title and story.title:
        parts.append(story.title)
    if story.body:
        parts.append(story.body)
    return "\n\n".join(parts).strip()


def story_announcement(story: Story) -> str:
    """Text spoken before each story in the rendered output."""
    return f"{story.ordinal}번째 이야기"


def speed_to_rate(speed: float) -> str:
    """Convert a multiplier (1.0 = normal) into an edge-tts rate string."""
    if not 0.5 <= speed <= 2.0:
        raise ValueError("--speed must be between 0.5 and 2.0")
    percent = round((speed - 1.0) * 100)
    return f"{percent:+d}%"


def split_for_melo(text: str, max_chars: int) -> list[str]:
    """Split text into sentence-sized segments for per-segment MeloTTS synthesis."""
    if max_chars < 20:
        raise ValueError("--melo-max-chars must be at least 20")
    segments: list[str] = []
    for paragraph in re.split(r"\n+", text):
        for sentence in SENTENCE_SPLIT_RE.split(paragraph):
            sentence = sentence.strip()
            while len(sentence) > max_chars:
                cut = sentence.rfind(" ", 0, max_chars)
                if cut < max_chars // 2:
                    cut = max_chars
                segments.append(sentence[:cut].strip())
                sentence = sentence[cut:].strip()
            if sentence:
                segments.append(sentence)
    return segments


def wav_duration(path: Path) -> float:
    with wave.open(str(path), "rb") as wav_file:
        return wav_file.getnframes() / wav_file.getframerate()


def build_cues_from_segments(
    segments: Sequence[str], durations: Sequence[float]
) -> list[Subtitle]:
    """Build cues from sequential segments with measured durations."""
    cues: list[Subtitle] = []
    start = 0.0
    for index, (segment, duration) in enumerate(zip(segments, durations), 1):
        end = start + max(duration, 0.01)
        cues.append(
            Subtitle(
                index=index,
                start=timedelta(seconds=start),
                end=timedelta(seconds=end),
                content=segment,
            )
        )
        start = end
    return cues


def build_srt_from_segments(segments: Sequence[str], durations: Sequence[float]) -> str:
    """Build an SRT from sequential segments with measured durations."""
    return compose(build_cues_from_segments(segments, durations))


def offset_cues(cues: Sequence[Subtitle], offset: float) -> list[Subtitle]:
    """Shift cue timings by a number of seconds."""
    shift = timedelta(seconds=offset)
    return [replace(cue, start=cue.start + shift, end=cue.end + shift) for cue in cues]


def reindex_cues(cues: Sequence[Subtitle]) -> list[Subtitle]:
    """Renumber cues sequentially after combining multiple audio chunks."""
    return [replace(cue, index=index) for index, cue in enumerate(cues, 1)]


def source_stem(source: Path) -> str:
    stem = source.stem
    if stem.endswith(".stories"):
        stem = stem[: -len(".stories")]
    return stem


def output_paths(
    source: Path, output_dir: Path, story: Story, *, flat: bool
) -> tuple[Path, Path, Path]:
    """Return the MP3, SRT and MP4 paths for one story."""
    stem = source_stem(source)
    directory = output_dir if flat else output_dir / stem
    base = f"{stem}_story_{story.ordinal:03d}"
    return (
        directory / f"{base}.mp3",
        directory / f"{base}.srt",
        directory / f"{base}.mp4",
    )


def lesson_output_paths(
    source: Path, output_dir: Path, *, flat: bool
) -> tuple[Path, Path, Path]:
    """Return the MP3, SRT and MP4 paths for one whole lesson."""
    stem = source_stem(source)
    directory = output_dir if flat else output_dir / stem
    return (
        directory / f"{stem}.mp3",
        directory / f"{stem}.srt",
        directory / f"{stem}.mp4",
    )


def read_text(path: Path, encoding: str) -> str:
    """Read a source file, trying a few common encodings as a fallback."""
    encodings = dict.fromkeys([encoding, "utf-8-sig", "cp949"])
    last_error: UnicodeDecodeError | None = None
    for enc in encodings:
        try:
            return path.read_text(encoding=enc)
        except UnicodeDecodeError as exc:
            last_error = exc
    raise UnicodeDecodeError(
        "unknown", b"", 0, 1, f"could not decode {path} with {', '.join(encodings)}"
    ) from last_error


def expand_inputs(inputs: Sequence[str], pattern: str) -> list[Path]:
    """Resolve files, directories and glob patterns into a sorted file list."""
    found: set[Path] = set()
    for item in inputs:
        path = Path(item)
        if path.is_dir():
            found.update(p for p in path.glob(pattern) if p.is_file())
        elif path.is_file():
            found.add(path)
        else:
            found.update(
                Path(match)
                for match in glob.glob(item, recursive=True)
                if Path(match).is_file()
            )
    return sorted(found, key=lambda p: str(p).casefold())


def adjusted_cues(submaker: edge_tts.SubMaker) -> list[Subtitle]:
    """Return non-overlapping, chronologically ordered cues."""
    cues = sorted(submaker.cues, key=lambda cue: (cue.start, cue.end, cue.index))
    adjusted = []
    for index, cue in enumerate(cues):
        end = cue.end
        if index + 1 < len(cues):
            end = min(end, cues[index + 1].start)
        adjusted.append(replace(cue, end=end))
    return adjusted


def build_srt(submaker: edge_tts.SubMaker) -> str:
    """Compose an SRT with non-overlapping, chronologically ordered cues."""
    return compose(adjusted_cues(submaker))


def get_ffmpeg_exe() -> str:
    try:
        import imageio_ffmpeg
    except ImportError as exc:
        raise RuntimeError(
            "MP3/MP4 output requires imageio-ffmpeg (pip install imageio-ffmpeg)"
        ) from exc
    return imageio_ffmpeg.get_ffmpeg_exe()


def load_melo_model(device: str) -> object:
    """Load the MeloTTS model once per process."""
    try:
        from melo.api import TTS
    except ImportError as exc:
        raise RuntimeError(
            "MeloTTS is not installed. Install it with:\n"
            "  pip install git+https://github.com/myshell-ai/MeloTTS.git"
        ) from exc
    return TTS(language="KR", device=device)


def resolve_melo_speaker(model: object, requested: str) -> int:
    speaker_ids = model.hps.data.spk2id  # type: ignore[attr-defined]
    if requested in speaker_ids:
        return speaker_ids[requested]
    available = ", ".join(map(str, speaker_ids))
    if len(speaker_ids) == 1:
        return next(iter(speaker_ids.values()))
    raise ValueError(
        f"unknown MeloTTS speaker {requested!r}; available: {available}"
    )


async def list_voices(*, korean_only: bool) -> None:
    voices = await edge_tts.list_voices()
    rows = []
    for voice in voices:
        locale = voice.get("Locale", "")
        if korean_only and not locale.lower().startswith("ko-kr"):
            continue
        personalities = voice.get("VoiceTag", {}).get("VoicePersonalities", [])
        rows.append(
            (
                voice["ShortName"],
                voice.get("Gender", ""),
                locale,
                ", ".join(personalities),
            )
        )
    for name, gender, locale, personalities in sorted(rows):
        print(f"{name:<42} {gender:<7} {locale:<8} {personalities}")
    if not rows:
        print("No matching voices found.")


async def run_ffmpeg(command: list[str], *, what: str) -> None:
    process = await asyncio.create_subprocess_exec(
        *command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    if process.returncode != 0:
        detail = stderr.decode("utf-8", errors="replace").strip() or stdout.decode(
            "utf-8", errors="replace"
        ).strip()
        raise RuntimeError(f"{what}: {detail[:400]}")


async def decode_to_wav(src: Path, dst: Path, ffmpeg_exe: str) -> float:
    """Decode any TTS audio to the canonical mono 24 kHz WAV used for merging."""
    await run_ffmpeg(
        [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(src),
            "-vn",
            "-c:a",
            "pcm_s16le",
            "-ac",
            str(AUDIO_CHANNELS),
            "-ar",
            str(AUDIO_SAMPLE_RATE),
            "-f",
            "wav",
            str(dst),
        ],
        what=f"ffmpeg failed to decode {src.name} to WAV",
    )
    if not dst.is_file() or dst.stat().st_size == 0:
        raise RuntimeError(f"ffmpeg produced no WAV data for {src.name}")
    return wav_duration(dst)


def write_combined_wav(chunks: Sequence[AudioChunk], out: Path) -> None:
    """Concatenate canonical WAV chunks, inserting each chunk's trailing gap."""
    with wave.open(str(out), "wb") as output:
        output.setnchannels(AUDIO_CHANNELS)
        output.setsampwidth(AUDIO_SAMPLE_WIDTH)
        output.setframerate(AUDIO_SAMPLE_RATE)

        for chunk in chunks:
            with wave.open(str(chunk.wav), "rb") as source:
                if (
                    source.getnchannels() != AUDIO_CHANNELS
                    or source.getsampwidth() != AUDIO_SAMPLE_WIDTH
                    or source.getframerate() != AUDIO_SAMPLE_RATE
                ):
                    raise RuntimeError(f"unexpected WAV format in {chunk.wav.name}")
                while True:
                    frames = source.readframes(65536)
                    if not frames:
                        break
                    output.writeframes(frames)

            if chunk.gap_after > 0:
                gap_frames = int(round(chunk.gap_after * AUDIO_SAMPLE_RATE))
                silence = b"\x00" * gap_frames * AUDIO_SAMPLE_WIDTH * AUDIO_CHANNELS
                output.writeframes(silence)


def cues_for_chunk(
    cues: Sequence[Subtitle], text: str, duration: float
) -> list[Subtitle]:
    """Clamp cue times to the measured chunk duration, with a text fallback."""
    duration = max(duration, 0.01)
    if not cues:
        return [Subtitle(1, timedelta(0), timedelta(seconds=duration), text)]

    result: list[Subtitle] = []
    for cue in cues:
        start = min(max(cue.start.total_seconds(), 0.0), duration)
        end = min(max(cue.end.total_seconds(), start + 0.01), duration)
        if start < duration:
            result.append(
                replace(
                    cue,
                    start=timedelta(seconds=start),
                    end=timedelta(seconds=end),
                )
            )
    return result or [Subtitle(1, timedelta(0), timedelta(seconds=duration), text)]


async def generate_video(
    mp3: Path,
    mp4: Path,
    ffmpeg_exe: str,
    *,
    size: str,
    fps: int,
    quiet: bool,
) -> None:
    """Wrap the MP3 in an MP4 with a static black video track."""
    mp4_tmp = mp4.with_name(mp4.name + ".part")
    command = [
        ffmpeg_exe,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"color=c=black:s={size}:r={fps}",
        "-i",
        str(mp3),
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "30",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-shortest",
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        str(mp4_tmp),
    ]
    await run_ffmpeg(command, what="ffmpeg failed to create MP4")
    mp4_tmp.replace(mp4)
    if not quiet:
        print(f"VIDEO  {mp4.name}")


async def synthesize_edge_audio(
    text: str, mp3_tmp: Path, *, voice: str, rate: str
) -> list[Subtitle]:
    """Synthesize with Edge TTS; return the cue list for this chunk."""
    communicate = edge_tts.Communicate(
        text, voice, rate=rate, boundary="SentenceBoundary"
    )
    submaker = edge_tts.SubMaker()
    with mp3_tmp.open("wb") as audio_file:
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                audio_file.write(chunk["data"])
            elif chunk["type"] == "SentenceBoundary":
                submaker.feed(chunk)
    if mp3_tmp.stat().st_size == 0:
        raise RuntimeError("the service returned no audio data")
    return adjusted_cues(submaker)


async def synthesize_edge(
    text: str, mp3_tmp: Path, *, voice: str, rate: str
) -> str:
    """Synthesize with Edge TTS; return the SRT content."""
    return compose(await synthesize_edge_audio(text, mp3_tmp, voice=voice, rate=rate))


async def synthesize_melo_audio(
    text: str,
    mp3_tmp: Path,
    *,
    model: object,
    speaker_id: int,
    speed: float,
    max_chars: int,
    ffmpeg_exe: str,
) -> list[Subtitle]:
    """Synthesize segment-by-segment with MeloTTS; return chunk cues."""
    segments = split_for_melo(text, max_chars)
    if not segments:
        raise RuntimeError("no text segments to synthesize")

    with tempfile.TemporaryDirectory(dir=mp3_tmp.parent) as tmp_name:
        workdir = Path(tmp_name)
        wav_paths: list[Path] = []
        durations: list[float] = []
        for index, segment in enumerate(segments):
            wav_path = workdir / f"{index:04d}.wav"
            await asyncio.to_thread(
                model.tts_to_file,  # type: ignore[attr-defined]
                segment,
                speaker_id,
                str(wav_path),
                speed=speed,
            )
            if not wav_path.is_file():
                raise RuntimeError(f"MeloTTS produced no audio for segment {index + 1}")
            wav_paths.append(wav_path)
            durations.append(wav_duration(wav_path))

        concat_list = workdir / "concat.txt"
        concat_list.write_text(
            "".join(f"file '{path.as_posix()}'\n" for path in wav_paths),
            encoding="utf-8",
        )
        await run_ffmpeg(
            [
                ffmpeg_exe,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_list),
                "-c:a",
                "libmp3lame",
                "-q:a",
                "2",
                "-f",
                "mp3",
                str(mp3_tmp),
            ],
            what="ffmpeg failed to encode MeloTTS output to MP3",
        )

    if mp3_tmp.stat().st_size == 0:
        raise RuntimeError("MeloTTS produced an empty MP3")
    return build_cues_from_segments(segments, durations)


async def synthesize_melo(
    text: str,
    mp3_tmp: Path,
    *,
    model: object,
    speaker_id: int,
    speed: float,
    max_chars: int,
    ffmpeg_exe: str,
) -> str:
    """Synthesize with MeloTTS; return the SRT content."""
    return compose(
        await synthesize_melo_audio(
            text,
            mp3_tmp,
            model=model,
            speaker_id=speaker_id,
            speed=speed,
            max_chars=max_chars,
            ffmpeg_exe=ffmpeg_exe,
        )
    )


async def synthesize_chunk_to_wav(
    text: str,
    workdir: Path,
    basename: str,
    *,
    engine: str,
    voice: str,
    rate: str,
    speed: float,
    melo_model: object | None,
    melo_speaker_id: int | None,
    melo_max_chars: int,
    melo_lock: asyncio.Lock,
    ffmpeg_exe: str,
) -> AudioChunk:
    """Synthesize one text chunk and decode it to the canonical merge format."""
    mp3 = workdir / f"{basename}.mp3"
    if engine == "edge":
        cues = await synthesize_edge_audio(text, mp3, voice=voice, rate=rate)
    else:
        async with melo_lock:
            cues = await synthesize_melo_audio(
                text,
                mp3,
                model=melo_model,
                speaker_id=melo_speaker_id,  # type: ignore[arg-type]
                speed=speed,
                max_chars=melo_max_chars,
                ffmpeg_exe=ffmpeg_exe,
            )

    wav = workdir / f"{basename}.wav"
    duration = await decode_to_wav(mp3, wav, ffmpeg_exe)
    return AudioChunk(
        wav=wav,
        cues=cues_for_chunk(cues, text, duration),
        duration=duration,
    )


async def synthesize(
    task: ConversionTask,
    *,
    engine: str,
    voice: str,
    rate: str,
    speed: float,
    include_title: bool,
    overwrite: bool,
    normalizer: HanjaNormalizer | None,
    melo_model: object | None,
    melo_speaker_id: int | None,
    melo_max_chars: int,
    melo_lock: asyncio.Lock,
    video: bool,
    ffmpeg_exe: str | None,
    video_size: str,
    video_fps: int,
    story_gap: float,
    semaphore: asyncio.Semaphore,
    quiet: bool,
) -> bool:
    """Render one combined lesson or one per-story file."""
    async with semaphore:
        entries: list[tuple[Story, str]] = []
        for story in task.stories:
            text = spoken_text(story, include_title)
            if not text:
                print(
                    f"WARNING: empty story skipped: {story.source} #{story.ordinal}",
                    file=sys.stderr,
                )
                continue
            entries.append((story, text))
        if not entries:
            print(
                f"WARNING: no non-empty stories in {task.source}",
                file=sys.stderr,
            )
            return False

        need_audio = overwrite or not (task.mp3.is_file() and task.srt.is_file())
        need_video = video and (overwrite or not task.mp4.is_file())
        if not need_audio and not need_video:
            if not quiet:
                print(f"SKIP   {task.mp3.name}")
            return True

        task.mp3.parent.mkdir(parents=True, exist_ok=True)
        mp3_tmp = None
        srt_tmp = None

        try:
            if need_audio:
                normalized: list[tuple[Story, str]] = []
                for story, text in entries:
                    if normalizer is not None and contains_hanja(text):
                        text, cached = await normalizer.normalize(text)
                        if not quiet:
                            label = "CACHE" if cached else "LLM  "
                            print(f"{label}  {story.source.name} #{story.ordinal}")
                    normalized.append((story, text))

                ffmpeg = ffmpeg_exe or get_ffmpeg_exe()
                mp3_tmp = task.mp3.with_name(task.mp3.name + ".part")
                srt_tmp = task.srt.with_name(task.srt.name + ".part")

                with tempfile.TemporaryDirectory(dir=task.mp3.parent) as tmp_name:
                    workdir = Path(tmp_name)
                    chunks: list[AudioChunk] = []
                    for index, (story, text) in enumerate(normalized):
                        announcement = story_announcement(story)
                        announcement_chunk = await synthesize_chunk_to_wav(
                            announcement,
                            workdir,
                            f"{index:04d}_announcement",
                            engine=engine,
                            voice=voice,
                            rate=rate,
                            speed=speed,
                            melo_model=melo_model,
                            melo_speaker_id=melo_speaker_id,
                            melo_max_chars=melo_max_chars,
                            melo_lock=melo_lock,
                            ffmpeg_exe=ffmpeg,
                        )
                        announcement_chunk.cues = [
                            Subtitle(
                                1,
                                timedelta(0),
                                timedelta(seconds=announcement_chunk.duration),
                                announcement,
                            )
                        ]
                        announcement_chunk.gap_after = ANNOUNCEMENT_GAP
                        chunks.append(announcement_chunk)

                        story_chunk = await synthesize_chunk_to_wav(
                            text,
                            workdir,
                            f"{index:04d}_story",
                            engine=engine,
                            voice=voice,
                            rate=rate,
                            speed=speed,
                            melo_model=melo_model,
                            melo_speaker_id=melo_speaker_id,
                            melo_max_chars=melo_max_chars,
                            melo_lock=melo_lock,
                            ffmpeg_exe=ffmpeg,
                        )
                        story_chunk.gap_after = (
                            story_gap if index + 1 < len(normalized) else 0.0
                        )
                        chunks.append(story_chunk)

                    combined_wav = workdir / "combined.wav"
                    write_combined_wav(chunks, combined_wav)
                    await run_ffmpeg(
                        [
                            ffmpeg,
                            "-y",
                            "-hide_banner",
                            "-loglevel",
                            "error",
                            "-i",
                            str(combined_wav),
                            "-c:a",
                            "libmp3lame",
                            "-q:a",
                            "2",
                            "-f",
                            "mp3",
                            str(mp3_tmp),
                        ],
                        what="ffmpeg failed to encode combined audio to MP3",
                    )

                    combined_cues: list[Subtitle] = []
                    offset = 0.0
                    for chunk in chunks:
                        combined_cues.extend(offset_cues(chunk.cues, offset))
                        offset += chunk.duration + chunk.gap_after

                # Subtitles are always Hangul-only, even when the TTS input was
                # not passed through the optional LLM normalizer.
                srt_content = normalize_srt(compose(reindex_cues(combined_cues)))
                srt_tmp.write_text(srt_content, encoding="utf-8-sig")
                mp3_tmp.replace(task.mp3)
                srt_tmp.replace(task.srt)
                if not quiet:
                    print(f"WRITE  {task.mp3.name} + {task.srt.name}")

            if need_video:
                if not task.mp3.is_file():
                    raise RuntimeError("cannot make MP4 without an MP3")
                await generate_video(
                    task.mp3,
                    task.mp4,
                    ffmpeg_exe or get_ffmpeg_exe(),
                    size=video_size,
                    fps=video_fps,
                    quiet=quiet,
                )
            return True
        except Exception as exc:  # keep going even if one output fails
            if mp3_tmp is not None:
                mp3_tmp.unlink(missing_ok=True)
            if srt_tmp is not None:
                srt_tmp.unlink(missing_ok=True)
            label = (
                f"{task.source} story {task.stories[0].ordinal}"
                if len(task.stories) == 1
                else f"{task.source} ({len(task.stories)} stories)"
            )
            print(f"ERROR  {label}: {exc}", file=sys.stderr)
            return False


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Convert ===-delimited stories into one MP3, SRT and MP4 file per "
            "lesson by default, or one file per story with --per-story."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "inputs",
        nargs="*",
        default=["texts"],
        help="input .txt file(s), directory(ies), or glob pattern(s)",
    )
    parser.add_argument(
        "--engine",
        choices=["edge", "melo"],
        default=DEFAULT_ENGINE,
        help="TTS engine: Edge online or local MeloTTS",
    )
    parser.add_argument(
        "-o", "--output-dir", type=Path, default=Path("output"), help="output directory"
    )
    parser.add_argument(
        "--pattern", default=DEFAULT_PATTERN, help="glob used when an input is a directory"
    )
    parser.add_argument(
        "--voice",
        default=None,
        help="Edge TTS voice (default ko-KR-SunHiNeural); ignored by MeloTTS",
    )
    speed_group = parser.add_mutually_exclusive_group()
    speed_group.add_argument(
        "--speed",
        type=float,
        default=1.0,
        help="speaking speed multiplier (1.0 = normal, 1.2 = 20%% faster)",
    )
    speed_group.add_argument(
        "--rate",
        help="raw Edge rate, e.g. +10%% or -20%% (Edge engine only)",
    )
    parser.add_argument(
        "--encoding", default="utf-8-sig", help="preferred input text encoding"
    )
    parser.add_argument(
        "--include-title", action="store_true", help="also speak the story title"
    )
    parser.add_argument(
        "--flat", action="store_true", help="put all outputs directly in --output-dir"
    )
    parser.add_argument(
        "--overwrite", action="store_true", help="reconvert outputs that already exist"
    )
    parser.add_argument(
        "--jobs", type=int, default=4, help="number of concurrent TTS/LLM requests"
    )
    parser.add_argument(
        "--limit",
        type=int,
        help=(
            "convert at most this many lessons, or stories with --per-story "
            "(useful for tests)"
        ),
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="list planned outputs without TTS calls"
    )
    parser.add_argument("--quiet", action="store_true", help="suppress progress lines")

    combined_group = parser.add_argument_group("combined lesson output")
    combined_group.add_argument(
        "--per-story",
        "--split-stories",
        dest="per_story",
        action="store_true",
        help="write one MP3/SRT/MP4 per story instead of one per lesson",
    )
    combined_group.add_argument(
        "--story-gap",
        type=float,
        default=DEFAULT_STORY_GAP,
        help="seconds of silence between stories in a combined lesson",
    )

    video_group = parser.add_argument_group("MP4 video")
    video_group.add_argument(
        "--no-video",
        action="store_true",
        help="skip MP4 generation (MP3 + SRT only)",
    )
    video_group.add_argument(
        "--video-size", default="1280x720", help="black-frame video resolution"
    )
    video_group.add_argument(
        "--video-fps", type=int, default=1, help="black-frame frame rate"
    )

    melo_group = parser.add_argument_group("MeloTTS engine")
    melo_group.add_argument(
        "--melo-speaker",
        default="KR",
        help="MeloTTS speaker key from model.hps.data.spk2id",
    )
    melo_group.add_argument(
        "--melo-device", default="cpu", help="device passed to melo.api.TTS"
    )
    melo_group.add_argument(
        "--melo-max-chars",
        type=int,
        default=180,
        help="maximum characters per MeloTTS segment",
    )

    llm_group = parser.add_argument_group("LLM Hanja -> Hangul normalization")
    llm_group.add_argument(
        "--llm-normalize",
        action="store_true",
        help="normalize Hanja to natural Korean before TTS",
    )
    llm_group.add_argument(
        "--llm-model",
        default=default_model(),
        help="OpenAI-compatible chat model (Qwen by default)",
    )
    llm_group.add_argument(
        "--llm-base-url",
        default=default_base_url(),
        help="OpenAI-compatible API base URL",
    )
    llm_group.add_argument(
        "--llm-api-key",
        default=None,
        help="API key (prefer DASHSCOPE_API_KEY / OPENAI_API_KEY env var)",
    )
    llm_group.add_argument(
        "--llm-cache-dir",
        type=Path,
        default=None,
        help="cache dir for normalized text (default: <output-dir>/.llm_cache)",
    )
    llm_group.add_argument(
        "--llm-timeout", type=float, default=60.0, help="LLM request timeout in seconds"
    )

    parser.add_argument(
        "--list-voices",
        action="store_true",
        help="list available Edge Korean voices and exit",
    )
    parser.add_argument(
        "--all-voices",
        action="store_true",
        help="with --list-voices, show all locales instead of Korean only",
    )
    return parser


async def run(args: argparse.Namespace) -> int:
    if args.list_voices:
        await list_voices(korean_only=not args.all_voices)
        return 0

    if args.jobs < 1:
        raise ValueError("--jobs must be at least 1")
    if args.rate is not None and re.fullmatch(r"[+-]\d+%", args.rate) is None:
        raise ValueError("--rate must look like +10% or -20%")
    if args.engine == "melo" and args.rate is not None:
        raise ValueError("--rate is only supported with --engine edge")
    if args.engine == "melo" and args.voice is not None:
        print(
            "WARNING: --voice applies only to Edge TTS; use --melo-speaker with MeloTTS.",
            file=sys.stderr,
        )
    if not SIZE_RE.fullmatch(args.video_size):
        raise ValueError("--video-size must look like 1280x720")
    if args.video_fps < 1:
        raise ValueError("--video-fps must be at least 1")
    if args.story_gap < 0:
        raise ValueError("--story-gap must be zero or greater")
    if args.limit is not None and args.limit < 1:
        raise ValueError("--limit must be at least 1")
    rate = args.rate if args.rate is not None else speed_to_rate(args.speed)
    voice = args.voice or DEFAULT_VOICE

    files = expand_inputs(args.inputs, args.pattern)
    if not files:
        print("No input files found.", file=sys.stderr)
        return 2

    tasks: list[ConversionTask] = []
    for path in files:
        stories = parse_stories(read_text(path, args.encoding), path)
        if not stories:
            print(f"WARNING: no === titles found in {path}", file=sys.stderr)
            continue
        if not args.quiet:
            print(f"INPUT  {path} ({len(stories)} stories)")

        if args.per_story:
            for story in stories:
                mp3, srt, mp4 = output_paths(
                    path, args.output_dir, story, flat=args.flat
                )
                tasks.append(
                    ConversionTask(path, (story,), mp3, srt, mp4)
                )
                if args.limit is not None and len(tasks) >= args.limit:
                    break
        else:
            mp3, srt, mp4 = lesson_output_paths(
                path, args.output_dir, flat=args.flat
            )
            tasks.append(ConversionTask(path, tuple(stories), mp3, srt, mp4))

        if args.limit is not None and len(tasks) >= args.limit:
            break

    if args.dry_run:
        for task in tasks:
            outputs = f"{task.mp3}, {task.srt}"
            if not args.no_video:
                outputs += f", {task.mp4}"
            if args.per_story:
                detail = f"story {task.stories[0].ordinal}"
            else:
                detail = f"{len(task.stories)} stories"
            print(f"{task.source} [{detail}] -> {outputs}")
        print(f"Planned {len(tasks)} output(s).")
        return 0

    if not tasks:
        print("Nothing to convert.", file=sys.stderr)
        return 2

    ffmpeg_exe: str | None = None
    if not args.no_video or args.engine == "melo" or not args.per_story:
        ffmpeg_exe = get_ffmpeg_exe()

    melo_model: object | None = None
    melo_speaker_id: int | None = None
    if args.engine == "melo":
        melo_model = load_melo_model(args.melo_device)
        melo_speaker_id = resolve_melo_speaker(melo_model, args.melo_speaker)
        if not args.quiet:
            print(f"ENGINE MeloTTS (speaker {args.melo_speaker!r}, {args.melo_device})")

    normalizer: HanjaNormalizer | None = None
    if args.llm_normalize:
        normalizer = HanjaNormalizer(
            model=args.llm_model,
            base_url=args.llm_base_url,
            api_key=args.llm_api_key or default_api_key(),
            cache_dir=args.llm_cache_dir or args.output_dir / ".llm_cache",
            timeout=args.llm_timeout,
        )

    semaphore = asyncio.Semaphore(args.jobs)
    melo_lock = asyncio.Lock()
    try:
        results = await asyncio.gather(
            *(
                synthesize(
                    task,
                    engine=args.engine,
                    voice=voice,
                    rate=rate,
                    speed=args.speed,
                    include_title=args.include_title,
                    overwrite=args.overwrite,
                    normalizer=normalizer,
                    melo_model=melo_model,
                    melo_speaker_id=melo_speaker_id,
                    melo_max_chars=args.melo_max_chars,
                    melo_lock=melo_lock,
                    video=not args.no_video,
                    ffmpeg_exe=ffmpeg_exe,
                    video_size=args.video_size,
                    video_fps=args.video_fps,
                    story_gap=args.story_gap,
                    semaphore=semaphore,
                    quiet=args.quiet,
                )
                for task in tasks
            )
        )
    finally:
        if normalizer is not None:
            await normalizer.close()

    failed = results.count(False)
    print(
        f"Done: {len(tasks) - failed} OK, {failed} failed. Output: {args.output_dir}"
    )
    if normalizer is not None:
        print(
            f"LLM: {normalizer.api_calls} request(s), "
            f"{normalizer.cache_hits} cache hit(s)."
        )
    return 1 if failed else 0


def main(argv: Iterable[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return asyncio.run(run(args))
    except (ValueError, LookupError, OSError, UnicodeError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
