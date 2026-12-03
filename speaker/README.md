# Korean stories → MP3 + SRT + MP4

`stories_to_audio.py` reads text files whose stories start with a line beginning
with `===`. By default it combines every story in a lesson into **one MP3, one
SRT and one MP4 file**, announces each story with `n번째 이야기`, and inserts a
pause between stories. Use `--per-story` to produce one file per story instead.
The tool can use Microsoft Edge's online TTS
([edge-tts](https://github.com/rany2/edge-tts)) or local
[MeloTTS](https://github.com/myshell-ai/MeloTTS), selectable with `--engine`.
Generated SRT cue text is always converted from Hanja to Hangul; an optional LLM
step can also normalize the mixed Hanja/Korean text to natural Hangul before
synthesis.

## Install

```powershell
python -m pip install -r requirements.txt
```

An internet connection is required for the Edge engine; MeloTTS runs locally
after its model weights are downloaded. MP3/MP4 generation uses the bundled
`imageio-ffmpeg` binary, so no system ffmpeg install is needed.

MeloTTS is optional and is deliberately **not** in `requirements.txt` because
it pulls in PyTorch and the PyPI sdist is broken on some platforms. Install it
from GitHub only if you want `--engine melo`:

```powershell
python -m pip install "git+https://github.com/myshell-ai/MeloTTS.git"
```

On Windows with Python 3.12, this install can fail while building pinned
dependencies:

- `fugashi`: `mecab.h: No such file or directory` — install MeCab headers (often
  expected in `C:\mecab`) or use a Python version with a prebuilt wheel.
- `tokenizers`: `can't find Rust compiler` — install Rust via
  [rustup](https://rustup.rs/) so the pinned version can build from source.

If you do not need a native Windows install, WSL/Linux is usually the easier
route for MeloTTS.

## Usage

```powershell
# One combined MP3/SRT/MP4 per lesson, female Korean voice, 10% faster
python stories_to_audio.py texts/lesson001.stories.txt --voice ko-KR-SunHiNeural --speed 1.1

# All lessons, nested output folders, 4 parallel requests
python stories_to_audio.py texts --pattern "*.stories.txt" --output-dir output --jobs 4

# 1.5 seconds of silence between stories (the default is 1.0 second)
python stories_to_audio.py texts --story-gap 1.5

# Old behavior: separate MP3/SRT/MP4 for every story
python stories_to_audio.py texts --per-story

# Normalize Hanja -> Hangul with Qwen via DashScope
$env:DASHSCOPE_API_KEY = "sk-..."
python stories_to_audio.py texts --llm-normalize --llm-model qwen-plus

# Same, but with a local Ollama Qwen model (no API key)
python stories_to_audio.py texts --llm-normalize `
  --llm-base-url http://localhost:11434/v1 `
  --llm-model qwen2.5:7b --llm-api-key ollama

# Local MeloTTS instead of Edge TTS
python stories_to_audio.py texts --engine melo --melo-speaker KR

# MP3 + SRT only
python stories_to_audio.py texts --no-video

# See available Korean voices / preview outputs
python stories_to_audio.py --list-voices
python stories_to_audio.py texts --limit 3 --dry-run
```

Main options:

| Option | Meaning |
| --- | --- |
| `--engine edge|melo` | TTS engine (default `edge`) |
| `--voice NAME` | Edge TTS voice (default `ko-KR-SunHiNeural`); ignored by MeloTTS |
| `--speed 1.2` | Speed multiplier for both engines; `1.0` normal, `0.8` slower (range 0.5–2.0) |
| `--rate '+10%'` | Raw Edge rate instead of `--speed` (Edge engine only) |
| `-o, --output-dir DIR` | Destination root (default `output`) |
| `--pattern GLOB` | Glob used for directory inputs (default `*.txt`) |
| `--include-title` | Also speak the `===` title (off by default) |
| `--flat` | Write all files directly into the output dir instead of per-source folders |
| `--per-story`, `--split-stories` | Write one MP3/SRT/MP4 per story instead of one per lesson |
| `--story-gap SECONDS` | Silence between stories in a combined file (default 1.0) |
| `--overwrite` | Reconvert outputs that already exist (skipped by default) |
| `--jobs N` | Concurrent requests (default 4; lower this if the service rate-limits) |
| `--limit N` | Convert at most N lessons, or N stories with `--per-story` |
| `--dry-run`, `--quiet` | Planning / quieter output |
| `--no-video` | Skip MP4 creation (MP3 + SRT only) |
| `--video-size WxH`, `--video-fps N` | Black-frame video settings (default `1280x720`, 1 fps) |
| `--melo-speaker KEY` | MeloTTS speaker key (default `KR`) |
| `--melo-device DEVICE` | Device for MeloTTS (default `cpu`; use `cuda` if available) |
| `--melo-max-chars N` | Max characters per MeloTTS segment (default 180) |
| `--llm-normalize` | Enable LLM Hanja→Hangul preprocessing |
| `--llm-model NAME` | OpenAI-compatible model (default `qwen-plus`, or `$QWEN_MODEL`) |
| `--llm-base-url URL` | API base URL (default DashScope, or `$OPENAI_BASE_URL`) |
| `--llm-api-key KEY` | API key; prefer `$DASHSCOPE_API_KEY` / `$OPENAI_API_KEY` |
| `--llm-cache-dir DIR` | Where normalized text is cached (default `<output-dir>/.llm_cache`) |
| `--llm-timeout N` | LLM request timeout in seconds (default 60) |

Available Korean voices at the time of writing:

- `ko-KR-SunHiNeural` (female)
- `ko-KR-InJoonNeural` (male)
- `ko-KR-HyunsuMultilingualNeural` (male)

Run `--list-voices` for the current list (Edge engine only).

## TTS engines

| | `--engine edge` (default) | `--engine melo` |
| --- | --- | --- |
| Where it runs | Online, no API key | Local, after model download |
| Voice selection | `--voice` / `--list-voices` | `--melo-speaker` |
| Speed | `--speed` or `--rate` | `--speed` only |
| SRT source | Edge `SentenceBoundary` events | MeloTTS has no boundary events, so the text is split into sentences and synthesized segment-by-segment; cue timings come from measured WAV durations |
| Concurrency | `--jobs` parallel requests | `--jobs` tasks, but MeloTTS itself is serialized with a lock (the model is not thread-safe) |

Both engines support the same combined/per-story MP3 + SRT + MP4 layouts, and
both can be combined with `--llm-normalize`.

## Output layout

By default, `texts/lesson001.stories.txt` produces one combined file set:

```
output/
  lesson001/
    lesson001.mp3
    lesson001.srt
    lesson001.mp4
  .llm_cache/            # only with --llm-normalize
    <sha256>.txt
```

The combined audio starts with `1번째 이야기`, then story 1, then
`--story-gap` seconds of silence, then `2번째 이야기`, and so on. Announcement
text and story text both appear in the SRT with matching timings.

With `--per-story`, the old layout is used instead:

```
output/
  lesson001/
    lesson001_story_001.mp3
    lesson001_story_001.srt
    lesson001_story_001.mp4
    lesson001_story_002.mp3
    ...
```

Each per-story file also starts with its own `n번째 이야기` announcement. The
ordinal is always zero-padded to three digits. An output is skipped only when
*all* requested files already exist; if just the MP4 is missing, only the video
is regenerated. Partial files are written with a `.part` suffix and renamed only
after success.

## Hanja → Hangul normalization

The sample stories mix Hanja into Korean (`四寸`, `二년`, `𠂤`). Generated SRT
cue text is **always normalized locally** with the `hanja` package, so subtitle
files contain Hangul only. Mixed forms such as `四寸` become `사촌`, and the rare
`𠂤` in the sample corpus has an explicit `퇴` reading override. SRT indices,
timestamps and line breaks are preserved.

With `--llm-normalize`, each story containing Hanja is additionally sent to an
OpenAI-compatible chat endpoint (Qwen by default) with a strict prompt: replace
Hanja with natural Korean spelling, preserve punctuation/line breaks, and output
only the text. If Hanja remains, the tool retries once with a follow-up request.
The converted text is what gets spoken; the SRT is normalized locally again as
a final guard, so it stays Hanja-free even if the LLM response slips.

Results are cached by SHA-256 of (prompt version, model, original text), so a
story is never billed twice. The summary line reports API calls vs. cache hits.
LLM normalization only runs for stories that actually contain Hanja.

## MP4 video

Every MP3 is wrapped in an H.264 MP4 with a static black 1280×720 frame at 1 fps;
the audio is re-encoded to AAC for broad player compatibility. Video length is
trimmed to the audio with ffmpeg's `-shortest`. Use `--video-size`/`--video-fps`
to change the frame settings, or `--no-video` to disable MP4 output entirely.

## Notes on the sample texts

The `===` title is not spoken by default; use `--include-title` if you want it
narrated. The ordinal announcement (`n번째 이야기`) is always spoken before each
story and is included in the SRT.

## Answers to your questions

### 1. Are there other free Korean TTS engines?

Yes, with different trade-offs:

- **[MeloTTS](https://github.com/myshell-ai/MeloTTS)** (MIT): local, runs on CPU,
  has a dedicated [Korean model](https://huggingface.co/myshell-ai/MeloTTS-Korean)
  and a `speed` parameter. Voice quality is decent but below cloud neural voices.
- **[Piper](https://github.com/rhasspy/piper)** (MIT): very fast local TTS;
  Korean models exist in the [voice repository](https://huggingface.co/rhasspy/piper-voices)
  and [sample page](https://rhasspy.github.io/piper-samples/), though English
  coverage is much broader.
- **[Coqui XTTS-v2](https://huggingface.co/coqui/XTTS-v2)**: local multilingual
  model with voice cloning and Korean support. Check the CPML model license
  carefully for commercial use.
- **Cloud free tiers**: e.g. Azure Speech offers a free monthly quota with
  Korean neural voices and full SSML support. Not "free forever/unlimited", but
  convenient when you need markup.

Edge TTS remains the easiest no-key, free option and gives the most natural
Korean voices of the free choices; this tool supports it via `--engine edge` and
MeloTTS via `--engine melo`.

### 2. Does Edge TTS support audio markup for more expressive reading?

**Not custom SSML.** The official
[edge-tts README](https://github.com/rany2/edge-tts) states: *"Custom SSML isn't
supported, because the service only accepts the SSML that Microsoft Edge itself
generates."* The Python package XML-escapes your text before embedding it in
its own SSML, so tags like `<break>`, `<prosody>`, `<emphasis>` or Azure's
`<mstts:express-as style="sad">` will not work.

What you *can* control: voice choice, overall rate (`--speed`/`--rate`), volume
and pitch in the library, plus punctuation/paragraph breaks in the text. For
real per-sentence styles and pauses you need an engine with SSML support, such
as Azure Speech (which supports `<break>`, `<prosody>`, `<emphasis>`,
`<mstts:express-as>`, etc. — see the
[Azure SSML reference](https://learn.microsoft.com/en-us/azure/ai-services/speech-service/speech-synthesis-markup-structure)).

### 3. Can an LLM such as Qwen build up such a markup?

Yes — but the useful output depends on the engine:

- **For Edge TTS**: have Qwen produce a *plain-text performance script*:
  cleaner punctuation, short sentences, explicit dialogue breaks, and Hanja→Hangul
  normalization. Edge TTS will reflect those cues in pacing and intonation, but
  it will ignore XML tags.
- **For an SSML-capable engine**: have Qwen emit SSML with `<prosody>`, `<break>`,
  `<emphasis>` and `<mstts:express-as style="...">`. Give it a strict schema
  (allowed tags, allowed styles per voice, no raw `&`/`<`/`>`), validate the XML,
  and keep a plain-text version for subtitle alignment.

A practical hybrid is: Qwen prepares an expressive plain-text version for this
tool, and optionally a parallel SSML version if you later switch to Azure TTS.
The `--llm-normalize` option implements the Hanja→Hangul part of that idea.
