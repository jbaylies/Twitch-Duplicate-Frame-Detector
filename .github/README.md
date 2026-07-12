# Twitch-Duplicate-Frame-Detector

A tool that analyzes a Twitch livestream for duplicate frames and reports the
framerate and number of duplicate frames per second. Uses **streamlink** to
resolve the stream URL, **ffprobe** for metadata, and **ffmpeg**'s mpdecimate
filter for accurate duplicate-frame detection even with lossy video codecs.

---

## How to run with [uv](https://docs.astral.sh/uv/)

### Prerequisites

First, install **uv** if you don't have it yet:

https://docs.astral.sh/uv/getting-started/installation/

Then make sure `ffmpeg` and `ffprobe` are on your system:

- **macOS:** `brew install ffmpeg`
- **Linux (Debian/Ubuntu):** `sudo apt install ffmpeg`
- **Windows:** `winget install ffmpeg` (or download from
  [ffmpeg.org](https://ffmpeg.org))

### One-shot (no project setup)

Run directly — `uv` will create a temporary environment with the required
Python package:

```bash
uv run --with streamlink twitch_dupe_detect.py https://www.twitch.tv/channel
```

### Persistent project environment

If you plan to run the tool regularly, create a local virtual environment
once:

```bash
uv venv
source .venv/bin/activate       # macOS / Linux
# or: .venv\Scripts\activate    # Windows
uv pip install streamlink
```

Then run without `--with`:

```bash
uv run twitch_dupe_detect.py https://www.twitch.tv/channel
```

### Common examples

```bash
# Analyse 15 seconds of a stream (default is 10)
uv run --with streamlink twitch_dupe_detect.py https://www.twitch.tv/channel --duration 15

# Request a specific quality
uv run --with streamlink twitch_dupe_detect.py https://www.twitch.tv/channel --quality 1080p60

# Disable internal scaling (analyse at full resolution)
uv run --with streamlink twitch_dupe_detect.py https://www.twitch.tv/channel --no-scaling
```
---

*vibecoded with [Buffy](https://freebuff.com) — the AI coding assistant powering [Freebuff](https://freebuff.com).*

