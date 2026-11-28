# Viral Radar Studio

Isolated 4-stage Creator Intelligence & Viral Content Studio combining:

- **Way 1 — Competitors Workflow**: Track and benchmark Instagram & YouTube competitors against your baseline (`@xditsmedia`), bulk-import handles/URLs/TSV rows, and refresh live metrics.
- **Way 2 — Niche Search Workflow**: Search any niche to discover live creators & Shorts/Reels, compute 15-short channel medians and outlier multiples, surface cross-linked Instagram handles, and run `last30days` Niche Gap Radar briefs.
- **Playable In-Window Reel Player**: Watch local MP4s (HTTP `206` byte-range streaming), embedded YouTube Shorts, or attach/open Instagram Reels directly inside the Studio.
- **Hook, Script & Shot Analyzer**: Hook scoring across 5 heuristics, 26 hook formulas, beat timing, AI-slop detection, Whisper transcription, and frame-by-frame cut detection (`ffmpeg` + `OpenCV`).

## Quick Start (Windows)

1. Ensure Python 3.12 (`.\.venv\Scripts\python.exe`), `yt-dlp`, and `ffmpeg` are available.
2. Clone with submodules:
   ```powershell
   git clone --recurse-submodules https://github.com/xditsmedia1-prog/viral-radar.git
   ```
3. Launch the Studio UI:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\launch_portal.ps1
   ```
   Opens `http://127.0.0.1:8765`.
