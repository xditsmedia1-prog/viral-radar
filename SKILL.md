---
name: viral-radar-cluster
description: >-
  Isolated 4-stage Creator Intelligence & Viral Content Pipeline stored strictly
  in H:\viral radar (not installed in global/default skills). Combines:
  (1) last30days-skill for niche trend & untapped content gap discovery,
  (2) instagram-agent-skill for IG outlier ranking, 26 hook formulas, beat timing,
  profile audits, and AI-slop humanizing, and
  (3) analyzer-skill for frame-by-frame Reel/Short cut detection, WPM, pacing,
  script remakes, and automated rough cuts.
---

# Viral Radar Cluster (Isolated Project Skill)

**Isolation rule:** Everything in this cluster lives strictly inside `H:\viral radar\`.
Never write outputs, voice profiles, swipe files, or skills into global default directories (`~/.claude/`, `~/.agents/`, `~/.gemini/antigravity/skills/`, or `~/Movies/Analyzer/`).

## Paths & Environment (Windows)
- **Cluster Root:** `H:\viral radar`
- **Python (Isolated Venv, Python 3.12):** `H:\viral radar\.venv\Scripts\python.exe`
- **Local Web Studio & Map UI:** `H:\viral radar\launch_portal.ps1` (`portal.py` + `portal\index.html`, runs at `http://127.0.0.1:8765`)
- **Stage 1 Repo (`last30days-skill`):** `H:\viral radar\repos\last30days-skill` (`run_radar.ps1`)
- **Stage 2 Repo (`instagram-agent-skill`):** `H:\viral radar\repos\instagram-agent-skill\skills`
- **Stage 3 Repo (`analyzer-skill`):** `H:\viral radar\repos\analyzer-skill\skills\analyzer` (`run_analyzer.ps1`)
- **Isolated Workspace Outputs:**
  - Niche Radar & Gap Reports: `H:\viral radar\workspace\radar\`
  - IG Creator Map DB (`creators_db.json`), Swipe (`captured.tsv`, `swipe.md`), Voice (`voice.md`): `H:\viral radar\workspace\instagram\`
  - Downloaded Reels, Contact Sheets & Rough Cuts: `H:\viral radar\workspace\analyzer\`

---

## How the 4-Stage Pipeline Works Together

```text
[1. RADAR & GAPS]  last30days.py  --> Finds rising niche topics & low-competition content gaps
         |
         v
[2. IG OUTLIERS]   ig-viral/swipe.py  --> Finds Reels beating creator medians (3x+ outliers)
         |
         v
[3. DEEP DISSECT]  analyzer (fetch -> transcribe -> shots)  --> Extracts cuts, WPM, 3s hook & contact sheets
         |
         v
[4. SCRIPT & CUT]  ig-reel (hooks + beats) -> ig-human -> rough_cut.py  --> Final script & edited cut
```

---

## Stage 1 — Niche Trend Radar & Content Gap Finder (`last30days-skill`)

Use when asked to discover what's exploding in a niche, what audiences are asking across Reddit/YouTube/X/HN/web, and **where creators aren't making content yet (underserved gaps)**.

1. Read `H:\viral radar\repos\last30days-skill\skills\last30days\SKILL.md` for full flags/modes.
2. Run discovery or topic search with the isolated Python 3.12 interpreter:
   ```powershell
   & "H:\viral radar\.venv\Scripts\python.exe" "H:\viral radar\repos\last30days-skill\skills\last30days\scripts\last30days.py" "<topic or question>"
   ```
3. Save synthesized findings & content gap angles to `H:\viral radar\workspace\radar\<topic-slug>.md`.
   - **Content Gap Rule:** Compare high-engagement pain points / questions in Reddit/YouTube comments against existing short-form saturation to highlight **high-demand, low-supply** video topics.

---

## Stage 2 — IG Outlier Swipe, Profile Audit & Script Engine (`instagram-agent-skill`)

Sub-skills live in `H:\viral radar\repos\instagram-agent-skill\skills\`:
- `ig-viral` (`swipe.py`) — Ranks collected Reels by **outlier multiple** (`views / account median`) and maps winning hook formulas (`hooks.json`).
- `ig-audit` & `ig-profile` (`rubric.json`) — Scores IG profile / bio / pinned posts out of 100.
- `ig-reel` (`hookscore.py`, `beats.py`, `hooks.json`) — Generates 3 distinct hooks, scores them (`>=50`), builds timed beat sheets (`beats.py`), and checks pacing.
- `ig-human` (`detect.py`, `humanize.py`, `slop.json`) — Strips AI slop, em-dashes, and robotic phrasing.
- `ig-caption` (`caption.py`), `ig-carousel`, `ig-plan`, `ig-repurpose`, `ig-story`, `ig-dm`, `ig-comment`, `ig-reply`.

**Important:** Store `voice.md`, `swipe.md`, and `log.md` inside `H:\viral radar\workspace\instagram\` (pass explicit `--out` paths there rather than `~/.claude/instagram/`).

Key commands:
```powershell
$PY = "H:\viral radar\.venv\Scripts\python.exe"
$IG = "H:\viral radar\repos\instagram-agent-skill\skills"

# Rank outliers from TSV
& $PY "$IG\ig-viral\swipe.py" "H:\viral radar\workspace\instagram\captured.tsv" --out "H:\viral radar\workspace\instagram\swipe.md"

# Score hooks & time beats
& $PY "$IG\ig-reel\hookscore.py" --hook "Your hook line here"
& $PY "$IG\ig-reel\beats.py" "H:\viral radar\workspace\instagram\script.txt" --target 30

# Check & strip AI slop
& $PY "$IG\ig-human\detect.py" "H:\viral radar\workspace\instagram\script.txt"
```

---

## Stage 3 — Frame-by-Frame Video, Cut & Pacing Analyzer (`analyzer-skill`)

Scripts live in `H:\viral radar\repos\analyzer-skill\skills\analyzer\scripts\`. Always pass `--out` / workdir inside `H:\viral radar\workspace\analyzer\` so nothing writes to `C:\Users\Win11\Movies\Analyzer\`.

One-command Windows wrapper:
```powershell
powershell -ExecutionPolicy Bypass -File "H:\viral radar\run_analyzer.ps1" "<reel-url-or-local-mp4>"
```
Or run steps manually:
```powershell
$PY = "H:\viral radar\.venv\Scripts\python.exe"
$AN = "H:\viral radar\repos\analyzer-skill\skills\analyzer\scripts"
$OUT = "H:\viral radar\workspace\analyzer"

# 1. Fetch public video (or resolve local file) into $OUT
$VIDEO = (& $PY "$AN\fetch.py" "<link-or-file>" --out "$OUT" | Select-Object -Last 1)
$WORKDIR = [System.IO.Path]::ChangeExtension($VIDEO, $null).TrimEnd('.') + "-analysis"

# 2. Transcribe word-by-word & detect all shot cuts / contact sheets
& $PY "$AN\transcribe.py" "$VIDEO" "$WORKDIR"
& $PY "$AN\shots.py" "$VIDEO" "$WORKDIR"
```
Outputs inside `$WORKDIR`:
- `transcript.md` & `words.json` (word-level timestamps)
- `pacing.md` & `shots.json` (total shots, median shot length, **cuts in first 3s**, **WPM**, shot-by-shot spoken table)
- `sheet-1.jpg` (contact sheet overview) and `shots\NN.jpg` (720px frames for visual inspection of text/zooms/B-roll)

---

## Stage 4 — Remake & Automated Rough Cut

1. Use **Stage 1** gap topic + **Stage 2** winning hook formula (`hookscore.py` + `ig-human`) + **Stage 3** exact beat pacing (`words.py` / `pacing.md`) to write `<workdir>\remake.md` with shot plan & on-screen text timings.
2. Once raw footage is recorded, transcribe and auto-cut tight 9:16 face-centered rough cut:
   ```powershell
   & $PY "$AN\transcribe.py" "<raw-footage.mp4>" "<footage-workdir>"
   # Create keep.json with chosen best takes, then:
   & $PY "$AN\rough_cut.py" "<raw-footage.mp4>" "<footage-workdir>"
   ```
