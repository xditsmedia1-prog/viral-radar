"""Core intelligence engine for Viral Radar Studio.

Supports two-way workflows without blocking or stalling:
1. Tracked Creators & Benchmarks: pull/track IG & YT handles/URLs + bulk import.
2. Niche Search Radar: wide multi-angle discovery, pre-filtered Shorts/Reels,
   Empirical Bayes outlier shrinkage, Wilson engagement rates & IG cross-links.
Plus live metric refresh, hook scoring, formula classification, and local MP4/pacing backfill.
"""
from __future__ import annotations

import concurrent.futures
import json
import math
import os
import re
import statistics
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from typing import Any

ROOT = os.path.dirname(os.path.abspath(__file__))
VENV_SCRIPTS = os.path.join(ROOT, ".venv", "Scripts")
PY = os.path.join(VENV_SCRIPTS, "python.exe")
YTDLP = os.path.join(VENV_SCRIPTS, "yt-dlp.exe")
REPOS = os.path.join(ROOT, "repos")
WORKSPACE = os.path.join(ROOT, "workspace")
RADAR_DIR = os.path.join(WORKSPACE, "radar")
IG_DIR = os.path.join(WORKSPACE, "instagram")
ANALYZER_DIR = os.path.join(WORKSPACE, "analyzer")
DB_PATH = os.path.join(IG_DIR, "creators_db.json")
IG_SKILLS = os.path.join(REPOS, "instagram-agent-skill", "skills")

DB_LOCK = threading.Lock()

UA_BROWSER = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

GENERIC_TAGS = frozenset({
    "shorts", "ytshorts", "youtubeshorts", "reels", "reel",
    "viral", "trending", "fyp", "foryou", "foryoupage",
    "explore", "explorepage", "shortvideo", "shortsvideo",
    "video", "youtube", "instagram",
})

_DM_FUNNEL_RE = re.compile(
    r"(?:\bcomment\s+[\"'\u201c\u201d]?[A-Za-z0-9_-]{2,24}[\"'\u201c\u201d]?\b"
    r"|\bcomment\b.{0,35}\b(?:to get|for free|for the|i'?ll send|i will send|dm you|link)\b"
    r"|\bdm\s+(?:me|us|for|[\"'\u201c\u201d]?[A-Za-z0-9_-]{2,20}[\"'\u201c\u201d]?)\b"
    r"|\bkeyword\s+dm\b|\bdm\s+trigger\b)",
    re.I,
)
_PACING_HOOK_RE = re.compile(r'-\s*Words in the first 3 seconds[^:]*:\s*"([^"]*)"')
_MEDIAN_N_RE = re.compile(r"\((\d+)\s+shorts?\s+median\)", re.I)

_YT_ID_RE = re.compile(
    r"(?:youtube\.com/(?:shorts/|watch\?.*?v=|embed/)|youtu\.be/)([A-Za-z0-9_-]{11})"
)
_IG_CODE_RE = re.compile(
    r"instagram\.com/(?:[^/]+/)?(?:reel|reels|p)/([A-Za-z0-9_-]+)", re.I
)
_IG_PROFILE_RE = re.compile(
    r"instagram\.com/([A-Za-z0-9._]+)/?(?:\?.*)?$", re.I
)
_YT_HANDLE_URL_RE = re.compile(
    r"youtube\.com/(@[A-Za-z0-9._-]+|channel/[A-Za-z0-9_-]+|c/[A-Za-z0-9._-]+)", re.I
)
_IG_IGNORE_SEGMENTS = {
    "p", "reel", "reels", "explore", "accounts", "stories", "tv", "direct", "about", "legal"
}


def get_subprocess_env() -> dict[str, str]:
    """Return environment with isolated .venv Scripts on PATH and UTF-8 stdio."""
    env = os.environ.copy()
    cur_path = env.get("PATH", "")
    if VENV_SCRIPTS.lower() not in cur_path.lower():
        env["PATH"] = VENV_SCRIPTS + os.pathsep + cur_path
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    return env


def now_stamp() -> str:
    return time.strftime("%Y-%m-%d %H:%M")


def load_hooks_helper():
    hook_dir = os.path.join(IG_SKILLS, "ig-reel")
    swipe_dir = os.path.join(IG_SKILLS, "ig-viral")
    for p in (hook_dir, swipe_dir):
        if p not in sys.path:
            sys.path.insert(0, p)
    from hookscore import run as score_hook
    from swipe import classify, load_formulas

    formulas = load_formulas(os.path.join(hook_dir, "hooks.json"))
    return score_hook, formulas, classify


def detect_platform(item: dict[str, Any]) -> str:
    explicit = (item.get("platform") or "").strip().lower()
    if explicit in ("instagram", "youtube", "both"):
        return explicit
    rurl = (item.get("reel_url") or "").lower()
    purl = (item.get("profile_url") or "").lower()
    has_ig = "instagram.com" in rurl or "instagram.com" in purl or bool(item.get("ig_handle"))
    has_yt = "youtube.com" in rurl or "youtu.be" in rurl or "youtube.com" in purl
    if has_ig and has_yt:
        return "both"
    if has_yt:
        return "youtube"
    return "instagram"


def extract_yt_id(url: str) -> str:
    m = _YT_ID_RE.search(url or "")
    return m.group(1) if m else ""


def extract_ig_code(url: str) -> str:
    m = _IG_CODE_RE.search(url or "")
    return m.group(1) if m else ""


def clean_stop_scroll_words(words: list[str] | tuple[str, ...] | None, limit: int = 6) -> list[str]:
    """Strip generic social tags (#shorts, #ytshorts, #viral, etc.) and deduplicate."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in words or []:
        tok = str(raw or "").strip().lstrip("#").strip()
        if not tok:
            continue
        low = tok.lower()
        if low in GENERIC_TAGS or low in seen:
            continue
        seen.add(low)
        out.append(tok)
        if len(out) >= limit:
            break
    return out


def compute_eb_baseline(median: int | float, sample_n: int | None) -> tuple[float, int, str]:
    """Empirical Bayes log-space shrinkage baseline toward prior (m=5, mu=2500) with 500 floor."""
    n = max(0, int(sample_n or 0))
    med_clamped = max(float(median or 0), 50.0)
    b_hat = max(
        500.0,
        math.exp((n * math.log(1.0 + med_clamped) + 5.0 * math.log(2501.0)) / (n + 5.0)) - 1.0,
    )
    if n < 5:
        conf = "low_sample"
    elif n < 12:
        conf = "medium"
    else:
        conf = "high"
    return round(b_hat, 1), n, conf


def wilson_lower_bound_pct(count: int, total: int, z: float = 1.96) -> float:
    """95% Wilson score lower bound percentage for engagement rate stability."""
    n = int(total or 0)
    k = int(count or 0)
    if n <= 0 or k <= 0:
        return 0.0
    p = min(1.0, max(0.0, k / n))
    z2 = z * z
    denom = 1.0 + z2 / n
    center = p + z2 / (2.0 * n)
    margin = z * math.sqrt((p * (1.0 - p)) / n + z2 / (4.0 * n * n))
    lower = max(0.0, (center - margin) / denom)
    return round(lower * 100.0, 2)


def detect_dm_funnel(item: dict[str, Any], extra_text: str = "") -> bool:
    """Detect keyword-comment or DM-funnel CTAs in hook, description, doing, or tags."""
    parts = [
        str(item.get("hook") or ""),
        str(extra_text or ""),
        str(item.get("doing") or ""),
        " ".join(str(w) for w in (item.get("stop_scroll_words") or [])),
    ]
    blob = " | ".join(parts)
    return bool(_DM_FUNNEL_RE.search(blob))


def classify_creator_category(
    followers: int,
    views: int,
    outlier: float,
    current_category: str = "",
    workflow: str = "",
    likes: int = 0,
    comments: int = 0,
    platform: str = "",
) -> str:
    """Strict Breakout (<10K) classification with Low Traction & Format fallback."""
    if workflow == "baseline" or current_category == "My Brand (@xditsmedia)":
        return "My Brand (@xditsmedia)"
    ig_hidden_views = (platform == "instagram" and views == 0 and (likes >= 100 or comments >= 20))
    if followers < 10000:
        if views >= 2500 and outlier >= 2.5:
            return "Breakout (<10K)"
        if views < 2500 and not ig_hidden_views:
            return "Low Traction"
        return "Format & Positioning"
    if views < 2500 and not ig_hidden_views:
        return "Low Traction"
    if current_category == "Format & Positioning":
        return "Format & Positioning"
    if outlier >= 2.5 or current_category == "Viral Benchmark":
        return "Viral Benchmark"
    return "Format & Positioning"


def compute_fit_score(
    followers: int,
    outlier: float,
    hook_score: float,
    eng_pct: float,
    category: str,
    *,
    views: int = 2500,
    like_rate_pct: float = 0.0,
    comment_rate_pct: float = 0.0,
) -> int:
    """Score creator/reel value; micro-creator bonus applies ONLY for strict Breakout (<10K)."""
    score = 48.0
    is_breakout = (followers < 10000 and views >= 2500 and outlier >= 2.5)
    if is_breakout:
        score += 18.0
    elif 10000 <= followers < 50000 and views >= 2500 and outlier >= 2.5:
        score += 10.0

    if category == "Low Traction" or (views > 0 and views < 2500):
        score -= 14.0

    if outlier >= 10:
        score += 20.0
    elif outlier >= 3:
        score += 14.0
    elif outlier >= 2.5:
        score += 10.0
    elif outlier >= 1.5:
        score += 5.0

    score += min(12.0, hook_score * 0.14)
    eng_signal = max(eng_pct, comment_rate_pct + like_rate_pct * 0.25)
    score += min(6.0, eng_signal * 1.6)
    if category == "Format & Positioning" and views >= 2500:
        score += 4.0
    return max(10, min(99, int(round(score))))


def build_dynamic_diagnostics(
    *,
    views: int,
    duration: int,
    outlier: float,
    like_rate_pct: float,
    comment_rate_pct: float,
    sample_confidence: str,
    sample_n: int,
    is_dm_funnel: bool,
    hook_weakest: str = "",
    category: str = "",
) -> tuple[str, str]:
    """Generate diagnostic lacking & pitch_angle strings from real metrics rather than boilerplate."""
    dur = int(duration or 0)
    if dur <= 0:
        dur_note = "Duration unknown — attach/fetch MP4 to measure cut cadence"
        pitch_dur = "Attach MP4 and dissect 0-3s cuts in Video Lab"
    elif dur < 15:
        dur_note = f"Short loop ({dur}s <15s) — relies on instant visual payoff and replay loop"
        pitch_dur = "Adapt tight <15s loop structure with an immediate frame-1 visual reveal"
    elif dur <= 45:
        dur_note = f"Tight value window ({dur}s, 15-45s) — optimal single-concept retention band"
        pitch_dur = "Mirror this 15-45s beat pacing; keep 1 clear visual reset every 3-4s"
    elif dur <= 60:
        dur_note = f"Mid-length ({dur}s, 46-60s) — requires pattern interrupts every 3-4s to prevent mid-roll drop"
        pitch_dur = "Trim setup beats under 45s or inject B-roll/UI callouts at the 15s and 30s marks"
    else:
        dur_note = f"Retention risk ({dur}s >60s) — extended runtime risks early swipe-away unless pacing escalates"
        pitch_dur = "Condense the core payoff into a <45s cut or frontload the proof earlier"

    gaps: list[str] = [dur_note]
    if is_dm_funnel:
        gaps.append(
            f"DM-keyword funnel active ({comment_rate_pct}% Wilson comment rate) — high comment count reflects CTA bait, not pure organic discussion."
        )
    elif views >= 2500:
        if comment_rate_pct >= 0.4:
            gaps.append(f"Strong organic conversation ({comment_rate_pct}% Wilson comment rate).")
        elif comment_rate_pct < 0.08:
            gaps.append(f"Low comment density ({comment_rate_pct}% Wilson comment rate) — lacks polarizing claim or viewer prompt.")
        if like_rate_pct >= 4.0:
            gaps.append(f"High appreciation ({like_rate_pct}% Wilson like rate).")
        elif like_rate_pct < 1.5:
            gaps.append(f"Passive view ratio ({like_rate_pct}% Wilson like rate) — sharpen payoff.")

    if views > 0 and views < 2500:
        gaps.append(f"Low traction ({views:,} views) — hook/packaging did not clear initial feed push.")
    elif sample_confidence == "low_sample":
        gaps.append(f"Low sample confidence ({sample_n} shorts) — Empirical Bayes baseline shrinkage applied.")

    pitch_parts: list[str] = [pitch_dur]
    if hook_weakest:
        pitch_parts.append(f"Strengthen hook {hook_weakest.lower()} in the first 3 seconds.")
    if is_dm_funnel:
        pitch_parts.append("Preview the deliverable visually on frame 1 before the keyword CTA.")
    elif category == "Breakout (<10K)" and outlier >= 3.0:
        pitch_parts.append("Validated sub-10K breakout topic — strong candidate to dissect and replicate.")

    return " ".join(gaps), " ".join(pitch_parts)


def scan_local_media() -> tuple[dict[str, str], dict[str, str]]:
    """Map video tokens (id/shortcode/base) -> local file and analysis directory."""
    videos: dict[str, str] = {}
    analyses: dict[str, str] = {}
    if not os.path.isdir(ANALYZER_DIR):
        return videos, analyses
    for entry in os.listdir(ANALYZER_DIR):
        full = os.path.join(ANALYZER_DIR, entry)
        if os.path.isfile(full) and entry.lower().endswith((".mp4", ".mov", ".webm", ".m4v")):
            stem = os.path.splitext(entry)[0]
            videos[entry.lower()] = entry
            videos[stem.lower()] = entry
            for tok in re.split(r"[^A-Za-z0-9_-]+", stem):
                if len(tok) >= 6:
                    videos[tok.lower()] = entry
        elif os.path.isdir(full) and entry.endswith("-analysis"):
            stem = entry[: -len("-analysis")]
            analyses[stem.lower()] = entry
            for tok in re.split(r"[^A-Za-z0-9_-]+", stem):
                if len(tok) >= 6:
                    analyses[tok.lower()] = entry
    return videos, analyses


def extract_spoken_hook_from_analysis(analysis_name: str) -> str:
    """Read opening 3-second spoken hook from workspace/analyzer/<name>/pacing.md."""
    if not analysis_name:
        return ""
    p_path = os.path.join(ANALYZER_DIR, analysis_name, "pacing.md")
    if not os.path.isfile(p_path):
        return ""
    try:
        txt = open(p_path, encoding="utf-8", errors="replace").read()
        m = _PACING_HOOK_RE.search(txt)
        return m.group(1).strip() if m else ""
    except OSError:
        return ""


def resolve_item_media(item: dict[str, Any], videos: dict[str, str], analyses: dict[str, str]) -> tuple[str, str]:
    local_vid = (item.get("local_video") or "").strip()
    if local_vid and not os.path.isfile(os.path.join(ANALYZER_DIR, local_vid)):
        local_vid = ""

    candidates = []
    yt_id = extract_yt_id(item.get("reel_url") or "")
    ig_code = extract_ig_code(item.get("reel_url") or "")
    if yt_id:
        candidates.append(yt_id.lower())
    if ig_code:
        candidates.append(ig_code.lower())
    if item.get("id"):
        candidates.append(str(item["id"]).lower())
    if local_vid:
        candidates.append(os.path.splitext(local_vid)[0].lower())

    if not local_vid:
        for c in candidates:
            if c in videos:
                local_vid = videos[c]
                break
    an_name = (item.get("analysis_name") or "").strip()
    if an_name and not os.path.isdir(os.path.join(ANALYZER_DIR, an_name)):
        an_name = ""
    if not an_name:
        for c in candidates:
            if c in analyses:
                an_name = analyses[c]
                break
    return local_vid, an_name


def _infer_sample_n(item: dict[str, Any]) -> int:
    if item.get("sample_n") is not None:
        try:
            return max(0, int(item["sample_n"]))
        except (TypeError, ValueError):
            pass
    m = _MEDIAN_N_RE.search(str(item.get("refresh_note") or ""))
    if m:
        return int(m.group(1))
    if int(item.get("median_views") or 0) > 0:
        return 12
    return 0


def normalize_item_defaults(item: dict[str, Any]) -> dict[str, Any]:
    out = dict(item)
    cat = (out.get("category") or "").strip()
    if cat == "Outreach (<10K)":
        cat = "Breakout (<10K)"
    elif cat == "High-Ticket Agency":
        cat = "Format & Positioning"
    out["category"] = cat or "Viral Benchmark"
    if not out.get("workflow"):
        if cat == "My Brand (@xditsmedia)":
            out["workflow"] = "baseline"
        else:
            out["workflow"] = "competitor"
    out["platform"] = detect_platform(out)
    out.setdefault("search_query", "")
    out.setdefault("ig_handle", "")
    out.setdefault("ig_url", "")
    out.setdefault("thumbnail_url", "")
    out.setdefault("duration", 0)
    out.setdefault("likes", 0)
    out.setdefault("last_refreshed", "")
    out.setdefault("refresh_status", "cached")
    out.setdefault("refresh_note", "")
    out.setdefault("hook_source", "title_fallback" if out["platform"] == "youtube" else "manual")
    out["stop_scroll_words"] = clean_stop_scroll_words(out.get("stop_scroll_words") or [])
    yt_id = extract_yt_id(out.get("reel_url") or "")
    if yt_id and not out["thumbnail_url"]:
        out["thumbnail_url"] = f"https://i.ytimg.com/vi/{yt_id}/hqdefault.jpg"
    return out


def load_db() -> list[dict[str, Any]]:
    with DB_LOCK:
        if not os.path.isfile(DB_PATH):
            return []
        with open(DB_PATH, encoding="utf-8") as fh:
            raw = json.load(fh)
        return [normalize_item_defaults(x) for x in raw]


def sync_tsv_from_db(items: list[dict[str, Any]]) -> None:
    lines = ["account\tfollowers\tmedian\tviews\thook"]
    for it in items:
        h = (it.get("hook") or "").replace("\t", " ").replace("\n", " ")
        lines.append(
            f"{it.get('handle','')}\t{it.get('followers',0)}\t{it.get('median_views',0)}\t{it.get('views',0)}\t{h}"
        )
    os.makedirs(IG_DIR, exist_ok=True)
    tmp_path = os.path.join(IG_DIR, f"captured.{uuid.uuid4().hex[:6]}.tmp")
    with open(tmp_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    os.replace(tmp_path, os.path.join(IG_DIR, "captured.tsv"))


def save_db(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    clean = [normalize_item_defaults(x) for x in items]
    with DB_LOCK:
        os.makedirs(IG_DIR, exist_ok=True)
        tmp_path = os.path.join(IG_DIR, f"creators_db.{uuid.uuid4().hex[:6]}.tmp")
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(clean, fh, indent=2, ensure_ascii=False)
        os.replace(tmp_path, DB_PATH)
        sync_tsv_from_db(clean)
    return clean


def enrich_creator_item(
    item: dict[str, Any],
    score_hook,
    formulas,
    classify,
    videos: dict[str, str] | None = None,
    analyses: dict[str, str] | None = None,
) -> dict[str, Any]:
    out = normalize_item_defaults(item)
    if videos is None or analyses is None:
        videos, analyses = scan_local_media()
    local_vid, an_name = resolve_item_media(out, videos, analyses)

    spoken_hook = extract_spoken_hook_from_analysis(an_name) if an_name else ""
    if spoken_hook:
        if out.get("hook") and out.get("hook") != spoken_hook:
            out.setdefault("caption_title", out.get("hook"))
        out["hook"] = spoken_hook
        out["hook_source"] = "spoken_3s"

    views = int(out.get("views") or 0)
    median = int(out.get("median_views") or 0)
    followers = int(out.get("followers") or 0)
    likes = int(out.get("likes") or 0)
    comments = int(out.get("comments") or 0)
    reposts = int(out.get("reposts") or 0)
    duration = int(out.get("duration") or 0)

    n_val = _infer_sample_n(out)
    b_hat, n_val, sample_confidence = compute_eb_baseline(median, n_val)
    outlier = round(views / b_hat, 2) if views > 0 and b_hat > 0 else 0.0

    hook_txt = (out.get("hook") or "").strip()
    if hook_txt:
        results, overall, verdict, flags = score_hook(hook_txt)
        hook_checks = {
            k: {"score": round(v[0], 1), "detail": v[1]} for k, v in results.items()
        }
        weakest = min(results.keys(), key=lambda k: results[k][0]) if results else ""
        hook_score = round(overall, 1)
        hook_verdict = verdict
    else:
        hook_checks = {}
        weakest = ""
        hook_score = 0.0
        hook_verdict = "—"
        flags = []
    fid, fname = classify(hook_txt, formulas) if hook_txt else (None, "unclassified")

    like_rate_pct = wilson_lower_bound_pct(likes, views)
    comment_rate_pct = wilson_lower_bound_pct(comments, views)
    eng_rate = (
        round(((comments + reposts) / views) * 100, 2)
        if views > 0
        else 0.0
    )
    is_dm_funnel = detect_dm_funnel(out, extra_text=str(out.get("caption_title") or ""))

    strict_cat = classify_creator_category(
        followers,
        views,
        outlier,
        current_category=out["category"],
        workflow=out["workflow"],
        likes=likes,
        comments=comments,
        platform=out["platform"],
    )
    out["category"] = strict_cat
    if out["workflow"] != "baseline":
        out["fit_score"] = compute_fit_score(
            followers,
            outlier,
            hook_score,
            eng_rate,
            strict_cat,
            views=views,
            like_rate_pct=like_rate_pct,
            comment_rate_pct=comment_rate_pct,
        )

    out["stop_scroll_words"] = clean_stop_scroll_words(out.get("stop_scroll_words") or [])
    yt_id = extract_yt_id(out.get("reel_url") or "")
    ig_code = extract_ig_code(out.get("reel_url") or "")
    playable_kind = "local" if local_vid else ("youtube" if yt_id else ("instagram" if ig_code else "none"))

    if out["workflow"] == "niche" or strict_cat == "Low Traction":
        dyn_lack, dyn_pitch = build_dynamic_diagnostics(
            views=views,
            duration=duration,
            outlier=outlier,
            like_rate_pct=like_rate_pct,
            comment_rate_pct=comment_rate_pct,
            sample_confidence=sample_confidence,
            sample_n=n_val,
            is_dm_funnel=is_dm_funnel,
            hook_weakest=weakest,
            category=strict_cat,
        )
        if not out.get("lacking") or out["lacking"].startswith("Under 10K account breaking out") or out["lacking"].startswith("Study opening 3s"):
            out["lacking"] = dyn_lack
        if not out.get("pitch_angle") or out["pitch_angle"].startswith("Dissect shot cuts, WPM"):
            out["pitch_angle"] = dyn_pitch

    out["sample_n"] = n_val
    out["sample_confidence"] = sample_confidence
    out["baseline_views"] = b_hat
    out["outlier"] = outlier
    out["hook_score"] = hook_score
    out["hook_verdict"] = hook_verdict
    out["hook_checks"] = hook_checks
    out["hook_weakest"] = weakest
    out["hook_flags"] = flags
    out["formula_id"] = fid
    out["formula"] = fname
    out["engagement_pct"] = eng_rate
    out["like_rate_pct"] = like_rate_pct
    out["comment_rate_pct"] = comment_rate_pct
    out["is_dm_funnel"] = is_dm_funnel
    out["local_video"] = local_vid
    out["analysis_name"] = an_name
    out["yt_id"] = yt_id
    out["ig_code"] = ig_code
    out["playable_kind"] = playable_kind
    return out


def clean_hook_text(title: str) -> str:
    txt = re.sub(r"#\w+", "", title or "")
    txt = re.sub(r"https?://\S+", "", txt)
    txt = re.sub(r"\s+", " ", txt).strip(" |-•:\t\r\n")
    return txt[:180]


def extract_ig_from_text(text: str) -> str:
    if not text:
        return ""
    for m in re.finditer(r"instagram\.com(?:%2F|/)([A-Za-z0-9._]+)", text, re.I):
        h = m.group(1).strip(".")
        if h.lower() not in _IG_IGNORE_SEGMENTS and len(h) >= 2:
            return h
    for m in re.finditer(r"(?:instagram|insta|\big\b)\s*[:\-–]?\s*@([A-Za-z0-9._]{2,30})", text, re.I):
        return m.group(1).strip(".")
    return ""


def lookup_yt_about_ig(handle_or_url: str, timeout: float = 6.0) -> str:
    if not handle_or_url:
        return ""
    if handle_or_url.startswith("http"):
        base = handle_or_url.rstrip("/")
    else:
        h = handle_or_url if handle_or_url.startswith("@") else "@" + handle_or_url
        base = f"https://www.youtube.com/{h}"
    url = base if base.endswith("/about") else base + "/about"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA_BROWSER, "Accept-Language": "en-US,en;q=0.9"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            html = resp.read(300000).decode("utf-8", "replace")
        return extract_ig_from_text(html)
    except Exception:
        return ""


def run_ytdlp_json(args: list[str], timeout: float = 14.0) -> dict[str, Any] | None:
    if not os.path.isfile(YTDLP):
        return None
    try:
        r = subprocess.run(
            [YTDLP, "--no-warnings", "-J", *args],
            env=get_subprocess_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if r.returncode != 0 or not r.stdout.strip():
            return None
        return json.loads(r.stdout)
    except Exception:
        return None


def fetch_yt_video_detail(url_or_id: str, timeout: float = 14.0) -> dict[str, Any] | None:
    url = url_or_id if url_or_id.startswith("http") else f"https://www.youtube.com/shorts/{url_or_id}"
    return run_ytdlp_json(["--skip-download", url], timeout=timeout)


def fetch_yt_channel_shorts(handle_or_url: str, limit: int = 15, timeout: float = 14.0) -> dict[str, Any]:
    """Return channel follower count, 15-short median views, and top short entries."""
    if handle_or_url.startswith("http"):
        base = re.sub(r"/(shorts|videos|featured|streams|about)/?$", "", handle_or_url.rstrip("/"))
    else:
        h = handle_or_url if handle_or_url.startswith("@") else "@" + handle_or_url
        base = f"https://www.youtube.com/{h}"

    data = run_ytdlp_json(["--flat-playlist", "--playlist-end", str(limit), f"{base}/shorts"], timeout=timeout)
    if not data or not data.get("entries"):
        data = run_ytdlp_json(["--flat-playlist", "--playlist-end", str(limit), f"{base}/videos"], timeout=timeout)
    if not data:
        return {"ok": False, "entries": [], "median": 0, "followers": 0, "channel": "", "handle": ""}
    entries = [e for e in (data.get("entries") or []) if isinstance(e, dict)]
    views = [int(e.get("view_count") or 0) for e in entries if e.get("view_count") is not None]
    med = int(statistics.median(views)) if views else 0
    flw = int(data.get("channel_follower_count") or 0)
    ch_handle = data.get("uploader_id") or data.get("channel_id") or ""
    if not ch_handle and base.startswith("https://www.youtube.com/@"):
        ch_handle = "@" + base.split("@", 1)[1].split("/")[0]
    return {
        "ok": True,
        "entries": entries,
        "median": med,
        "followers": flw,
        "channel": data.get("channel") or data.get("uploader") or ch_handle,
        "handle": ch_handle,
        "channel_url": base,
    }


def _parse_yt_view_text(text: str) -> int | None:
    """Parse view count from YouTube accessibilityText, e.g. '118 thousand views' -> 118000."""
    m = re.search(r"([\d,.]+)\s*(thousand|million|billion|[kmb])?\s+views?\b", text or "", re.I)
    if not m:
        return None
    try:
        num = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    unit = (m.group(2) or "").lower()
    mult = {
        "thousand": 1_000,
        "k": 1_000,
        "million": 1_000_000,
        "m": 1_000_000,
        "billion": 1_000_000_000,
        "b": 1_000_000_000,
    }.get(unit, 1)
    return int(round(num * mult))


def expand_niche_queries(query: str, region: str = "global") -> list[str]:
    """Expand a niche query across multiple angles and optional India/Hinglish variants."""
    q = " ".join((query or "").split()).strip()
    if not q:
        return []
    angles = [
        f"{q} shorts",
        f"{q} mistakes shorts",
        f"{q} strategy shorts",
        f"{q} case study shorts",
    ]
    if str(region or "global").lower() == "india":
        angles.extend([
            f"{q} india shorts",
            f"{q} hindi shorts",
            f"{q} india strategy shorts",
        ])
    deduped: list[str] = []
    seen: set[str] = set()
    for a in angles:
        k = a.lower()
        if k not in seen:
            seen.add(k)
            deduped.append(a)
    return deduped


def _fetch_html_shorts_candidates(angle_query: str, timeout: float = 10.0) -> list[tuple[str, int | None]]:
    """Extract (video_id, approx_views) pairs from YouTube search HTML."""
    u = "https://www.youtube.com/results?" + urllib.parse.urlencode({"search_query": angle_query})
    try:
        req = urllib.request.Request(u, headers={"User-Agent": UA_BROWSER, "Accept-Language": "en-US,en;q=0.9"})
        html = urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "replace")
    except Exception:
        return []

    out: list[tuple[str, int | None]] = []
    seen: set[str] = set()
    # Parse shortsLockupViewModel accessibilityText -> views when present
    for m in re.finditer(
        r'"entityId"\s*:\s*"shorts-shelf-item-([A-Za-z0-9_-]{11})"\s*,\s*"accessibilityText"\s*:\s*"([^"]*)"',
        html,
    ):
        vid = m.group(1)
        if vid in seen:
            continue
        seen.add(vid)
        out.append((vid, _parse_yt_view_text(m.group(2))))

    for vid in re.findall(r"/shorts/([A-Za-z0-9_-]{11})", html):
        if vid not in seen:
            seen.add(vid)
            out.append((vid, None))
    return out


def _fetch_flat_ytsearch_candidates(angle_query: str, count: int = 12, timeout: float = 14.0) -> list[dict[str, Any]]:
    """Run cheap yt-dlp --flat-playlist search for an expanded angle."""
    d = run_ytdlp_json(["--flat-playlist", f"ytsearch{count}:{angle_query}"], timeout=timeout)
    return [e for e in ((d or {}).get("entries") or []) if isinstance(e, dict) and e.get("id")]


def discover_yt_shorts_candidates(
    query: str,
    limit: int = 12,
    region: str = "global",
    min_views: int = 2500,
    timeout: float = 12.0,
) -> list[str]:
    """Wide multi-angle candidate discovery with cheap pre-filtering by min_views & duration <= 120s."""
    angles = expand_niche_queries(query, region=region)
    if not angles:
        return []

    scores: dict[str, int] = {}
    dropped: set[str] = set()

    def _record_candidate(vid: str, views: int | None, dur: int | float | None) -> None:
        if not vid or vid in dropped:
            return
        if dur is not None and float(dur) > 120:
            dropped.add(vid)
            scores.pop(vid, None)
            return
        if views is not None and int(views) < int(min_views):
            dropped.add(vid)
            scores.pop(vid, None)
            return
        v_score = int(views) if views is not None else max(int(min_views), 1)
        if vid not in scores or v_score > scores[vid]:
            scores[vid] = v_score

    flat_per_angle = max(10, min(18, limit + 4))
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        html_futs = [ex.submit(_fetch_html_shorts_candidates, a, timeout) for a in angles[:4]]
        flat_futs = [ex.submit(_fetch_flat_ytsearch_candidates, a, flat_per_angle, timeout + 2.0) for a in angles]
        all_futs = html_futs + flat_futs
        done, _ = concurrent.futures.wait(all_futs, timeout=22.0)
        for fut in html_futs:
            if fut in done:
                try:
                    for vid, approx_v in fut.result():
                        _record_candidate(vid, approx_v, None)
                except Exception:
                    pass
        for fut in flat_futs:
            if fut in done:
                try:
                    for e in fut.result():
                        _record_candidate(
                            str(e.get("id") or ""),
                            e.get("view_count"),
                            e.get("duration"),
                        )
                except Exception:
                    pass

    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    cap = max(limit * 3, 24)
    return [vid for vid, _ in ranked[:cap]]


def search_yt_shorts_ids(query: str, limit: int = 12, timeout: float = 12.0) -> list[str]:
    """Backward-compatible wrapper around wide Shorts candidate discovery."""
    return discover_yt_shorts_candidates(query, limit=limit, region="global", min_views=0, timeout=timeout)


def build_yt_creator_record(
    detail: dict[str, Any],
    ch_stats: dict[str, Any],
    *,
    workflow: str,
    search_query: str = "",
    category: str | None = None,
    niche: str = "",
    score_hook=None,
    formulas=None,
    classify=None,
    ig_handle: str = "",
    notes_override: str = "",
) -> dict[str, Any]:
    vid = detail.get("id") or ""
    handle = detail.get("uploader_id") or ch_stats.get("handle") or detail.get("channel") or "@creator"
    if not str(handle).startswith("@") and " " not in str(handle):
        handle = "@" + str(handle)
    name = detail.get("channel") or detail.get("uploader") or handle
    followers = int(detail.get("channel_follower_count") or ch_stats.get("followers") or 0)
    median_views = int(ch_stats.get("median") or 0)
    sample_n = len(ch_stats.get("entries") or [])
    views = int(detail.get("view_count") or 0)
    comments = int(detail.get("comment_count") or 0)
    likes = int(detail.get("like_count") or 0)
    dur = int(round(detail.get("duration") or 0))
    hook = clean_hook_text(detail.get("title") or "")
    desc = detail.get("description") or ""
    if not ig_handle:
        ig_handle = extract_ig_from_text(desc)
    ig_url = f"https://www.instagram.com/{ig_handle}/" if ig_handle else ""

    b_hat, sample_n, sample_confidence = compute_eb_baseline(median_views, sample_n)
    outlier = round(views / b_hat, 2) if views > 0 and b_hat > 0 else 0.0
    like_rate_pct = wilson_lower_bound_pct(likes, views)
    comment_rate_pct = wilson_lower_bound_pct(comments, views)
    eng_pct = round((comments / views) * 100, 2) if views > 0 else 0.0

    resolved_cat = classify_creator_category(
        followers,
        views,
        outlier,
        current_category=category or "",
        workflow=workflow,
        likes=likes,
        comments=comments,
        platform="both" if ig_handle else "youtube",
    )

    h_score = 0.0
    weakest = ""
    if score_hook and hook:
        res_checks, overall, _, _ = score_hook(hook)
        h_score = round(overall, 1)
        if res_checks:
            weakest = min(res_checks.keys(), key=lambda k: res_checks[k][0])

    fit = compute_fit_score(
        followers,
        outlier,
        h_score,
        eng_pct,
        resolved_cat,
        views=views,
        like_rate_pct=like_rate_pct,
        comment_rate_pct=comment_rate_pct,
    )
    raw_tags = re.findall(r"#([A-Za-z0-9_]+)", detail.get("title") or "")
    tags = clean_stop_scroll_words(raw_tags, limit=6)
    if not tags:
        tags = clean_stop_scroll_words(
            [w for w in re.findall(r"[A-Za-z0-9$%₹]+", hook) if len(w) >= 4],
            limit=4,
        )

    niche_lbl = niche.strip() or (search_query.strip().title() if search_query else "Short-Form Video")
    doing = f"YouTube Short ({dur}s) pulling {views:,} views ({outlier}x vs {int(round(b_hat)):,} EB baseline; raw {median_views:,} median over {sample_n} shorts)."
    if ig_handle:
        doing += f" Cross-linked Instagram: @{ig_handle}."

    is_dm_funnel = detect_dm_funnel({"hook": hook, "doing": doing, "stop_scroll_words": tags}, extra_text=desc)
    dyn_lack, dyn_pitch = build_dynamic_diagnostics(
        views=views,
        duration=dur,
        outlier=outlier,
        like_rate_pct=like_rate_pct,
        comment_rate_pct=comment_rate_pct,
        sample_confidence=sample_confidence,
        sample_n=sample_n,
        is_dm_funnel=is_dm_funnel,
        hook_weakest=weakest,
        category=resolved_cat,
    )
    lacking = notes_override or dyn_lack
    pitch = dyn_pitch

    return {
        "id": f"yt-{vid}" if vid else uuid.uuid4().hex[:8],
        "handle": handle,
        "name": name,
        "category": resolved_cat,
        "niche": niche_lbl,
        "workflow": workflow,
        "search_query": search_query,
        "platform": "both" if ig_handle else "youtube",
        "followers": followers,
        "median_views": median_views,
        "sample_n": sample_n,
        "sample_confidence": sample_confidence,
        "baseline_views": b_hat,
        "views": views,
        "comments": comments,
        "reposts": 0,
        "likes": likes,
        "like_rate_pct": like_rate_pct,
        "comment_rate_pct": comment_rate_pct,
        "is_dm_funnel": is_dm_funnel,
        "duration": dur,
        "fit_score": fit,
        "profile_url": detail.get("channel_url") or detail.get("uploader_url") or f"https://www.youtube.com/{handle}",
        "reel_url": f"https://www.youtube.com/shorts/{vid}" if vid else (detail.get("webpage_url") or ""),
        "ig_handle": ig_handle,
        "ig_url": ig_url,
        "thumbnail_url": detail.get("thumbnail") or (f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg" if vid else ""),
        "format": f"YouTube Short ({dur}s)",
        "hook": hook,
        "hook_source": "title_fallback",
        "stop_scroll_words": tags,
        "doing": doing,
        "lacking": lacking,
        "pitch_angle": pitch,
        "last_refreshed": now_stamp(),
        "refresh_status": "live",
        "refresh_note": f"Live YT Shorts ({sample_n} shorts median)",
    }


def _probe_media_duration(fpath: str) -> int:
    """Return integer video duration in seconds via ffprobe/ffmpeg if available."""
    if not fpath or not os.path.isfile(fpath):
        return 0
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", fpath],
            env=get_subprocess_env(),
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8.0,
        )
        val = (r.stdout or "").strip()
        if val:
            return int(round(float(val)))
    except Exception:
        pass
    return 0


def _parse_ig_probe(probe: dict[str, Any], fallback_handle: str = "@ig_creator") -> dict[str, Any]:
    """Extract clean IG @username (never raw numeric IDs when channel exists), stats & hook."""
    ch = str(probe.get("channel") or "").strip().lstrip("@")
    up = str(probe.get("uploader") or "").strip()
    uid = str(probe.get("uploader_id") or "").strip().lstrip("@")
    fb = (fallback_handle or "@ig_creator").strip().lstrip("@")

    uname = ""
    for cand in (ch, uid, fb):
        if cand and not cand.isdigit() and " " not in cand and cand != "ig_creator":
            uname = cand
            break
    if not uname:
        uname = ch or uid or fb or "ig_creator"
    handle = "@" + uname

    desc = (probe.get("description") or "").strip()
    title = (probe.get("title") or "").strip()
    if title and not title.lower().startswith("video by "):
        raw_hook = title
    else:
        first_line = next((ln.strip() for ln in desc.splitlines() if ln.strip()), "")
        raw_hook = first_line or title
    hook = clean_hook_text(raw_hook)
    tags = clean_stop_scroll_words(re.findall(r"#([A-Za-z0-9_]+)", desc), limit=6)
    dur = int(round(probe.get("duration") or 0))
    if not dur:
        for fmt in probe.get("formats") or []:
            if isinstance(fmt, dict) and fmt.get("duration"):
                dur = int(round(float(fmt["duration"])))
                break

    return {
        "handle": handle,
        "ig_handle": uname,
        "name": up or ch or handle,
        "views": int(probe.get("view_count") or 0),
        "likes": int(probe.get("like_count") or 0),
        "comments": int(probe.get("comment_count") or 0),
        "duration": dur,
        "thumbnail": probe.get("thumbnail") or "",
        "hook": hook,
        "description": desc,
        "tags": tags,
        "profile_url": f"https://www.instagram.com/{uname}/",
    }


def _try_ig_ytdlp_probe(url: str, timeout: float = 16.0) -> tuple[dict[str, Any] | None, str]:
    if not os.path.isfile(YTDLP):
        return None, "yt-dlp not installed"
    try:
        r = subprocess.run(
            [YTDLP, "--dump-single-json", "--skip-download", "--no-warnings", url],
            env=get_subprocess_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if r.returncode == 0 and r.stdout.strip():
            return json.loads(r.stdout), "live"
        err = (r.stderr or r.stdout or "").strip()
        if "login" in err.lower() or "rate-limit" in err.lower() or "429" in err.lower():
            return None, "rate_limited"
        return None, err.splitlines()[-1][:140] if err else "unavailable"
    except subprocess.TimeoutExpired:
        return None, "timeout"
    except Exception as exc:
        return None, str(exc)[:120]


def run_niche_search(
    niche: str,
    limit: int = 12,
    replace_existing: bool = True,
    region: str = "global",
    min_views: int = 2500,
    progress_cb=None,
) -> dict[str, Any]:
    """Way 2: Wide multi-angle niche search with pre-filtering, EB medians & IG cross-links."""
    query = " ".join((niche or "").split())
    if not query:
        raise ValueError("Niche query is required")
    region_norm = "india" if str(region or "").strip().lower() == "india" else "global"
    min_v = max(0, int(min_views if min_views is not None else 2500))

    if progress_cb:
        progress_cb(
            f"Expanding wide search for '{query}' (region={region_norm}, min_views={min_v:,})..."
        )
    cand_ids = discover_yt_shorts_candidates(
        query, limit=limit, region=region_norm, min_views=min_v, timeout=12.0
    )
    if not cand_ids:
        raise RuntimeError(
            f"No Shorts clearing {min_v:,} views found for '{query}'. Try lowering Min Views or broadening keywords."
        )

    if progress_cb:
        progress_cb(
            f"Pre-filtered to {len(cand_ids)} candidates. Fetching full stats, hooks & verifying >= {min_v:,} views..."
        )

    details: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        futs = {ex.submit(fetch_yt_video_detail, vid, 14.0): vid for vid in cand_ids}
        done, _ = concurrent.futures.wait(futs.keys(), timeout=32.0)
        for fut in done:
            try:
                d = fut.result()
                if not d or not d.get("id"):
                    continue
                v_cnt = int(d.get("view_count") or 0)
                dur = float(d.get("duration") or 0)
                if v_cnt < min_v or dur > 120:
                    continue
                details.append(d)
            except Exception:
                pass

    if not details:
        raise RuntimeError(
            f"No Shorts cleared min_views >= {min_v:,} for '{query}'. Lower Min Views or try another angle."
        )

    # Keep best-viewed Short per creator channel, blending breakout micro (<10K) & viral benchmarks
    by_channel: dict[str, dict[str, Any]] = {}
    for d in details:
        ch_key = (d.get("uploader_id") or d.get("channel_id") or d.get("channel") or d.get("id") or "").lower()
        prev = by_channel.get(ch_key)
        if not prev or int(d.get("view_count") or 0) > int(prev.get("view_count") or 0):
            by_channel[ch_key] = d
    all_cands = list(by_channel.values())
    small_cands = sorted(
        [d for d in all_cands if 0 < int(d.get("channel_follower_count") or 0) < 10000],
        key=lambda d: int(d.get("view_count") or 0),
        reverse=True,
    )
    big_cands = sorted(
        [d for d in all_cands if d not in small_cands],
        key=lambda d: int(d.get("view_count") or 0),
        reverse=True,
    )
    half = max(1, limit // 2)
    picked = small_cands[:half] + big_cands[: max(0, limit - len(small_cands[:half]))]
    if len(picked) < limit:
        rest = [d for d in sorted(all_cands, key=lambda d: int(d.get("view_count") or 0), reverse=True) if d not in picked]
        picked.extend(rest[: limit - len(picked)])

    if progress_cb:
        progress_cb(f"Computing 15-short EB channel baselines & Instagram links for {len(picked)} creators...")

    handles = [d.get("uploader_id") or d.get("channel_url") or "" for d in picked]
    medians: dict[str, dict[str, Any]] = {}
    ig_links: dict[str, str] = {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        med_futs = {
            ex.submit(fetch_yt_channel_shorts, h, 15, 13.0): h
            for h in handles if h
        }
        ig_futs = {
            ex.submit(lookup_yt_about_ig, h, 6.0): h
            for h in handles if h
        }
        done_m, _ = concurrent.futures.wait(med_futs.keys(), timeout=22.0)
        for f in done_m:
            h = med_futs[f]
            try:
                medians[h] = f.result()
            except Exception:
                pass
        done_i, _ = concurrent.futures.wait(ig_futs.keys(), timeout=12.0)
        for f in done_i:
            h = ig_futs[f]
            try:
                ig_links[h] = f.result()
            except Exception:
                pass

    score_hook, formulas, classify = load_hooks_helper()
    new_items: list[dict[str, Any]] = []
    for d in picked:
        h = d.get("uploader_id") or d.get("channel_url") or ""
        ch_stats = medians.get(h, {"entries": [], "median": 0, "followers": 0})
        ig_h = ig_links.get(h, "") or extract_ig_from_text(d.get("description") or "")
        rec = build_yt_creator_record(
            d,
            ch_stats,
            workflow="niche",
            search_query=query,
            niche=query.title(),
            score_hook=score_hook,
            formulas=formulas,
            classify=classify,
            ig_handle=ig_h,
        )
        new_items.append(rec)

    new_items.sort(key=lambda x: x.get("fit_score", 0), reverse=True)

    existing = load_db()
    q_low = query.lower()
    if replace_existing:
        kept = [
            x for x in existing
            if not (x.get("workflow") == "niche" and (x.get("search_query") or "").lower() == q_low)
        ]
    else:
        existing_ids = {x.get("id") for x in existing}
        kept = existing
        new_items = [x for x in new_items if x.get("id") not in existing_ids]

    merged = new_items + kept
    save_db(merged)
    videos, analyses = scan_local_media()
    enriched = [enrich_creator_item(x, score_hook, formulas, classify, videos, analyses) for x in new_items]
    return {
        "query": query,
        "region": region_norm,
        "min_views": min_v,
        "count": len(enriched),
        "items": enriched,
        "ig_crosslinked": sum(1 for x in enriched if x.get("ig_handle")),
    }


def pull_competitor(
    target: str,
    *,
    category: str = "Breakout (<10K)",
    niche: str = "",
    hook_override: str = "",
    notes: str = "",
    followers_override: int = 0,
    median_override: int = 0,
    views_override: int = 0,
    progress_cb=None,
) -> dict[str, Any]:
    """Way 1: Track/pull a creator handle, YouTube Short/Channel, or Instagram Reel/Profile."""
    raw = (target or "").strip()
    if not raw:
        raise ValueError("Enter a creator @handle, Instagram URL, or YouTube URL")

    score_hook, formulas, classify = load_hooks_helper()
    existing = load_db()
    workflow = "baseline" if category == "My Brand (@xditsmedia)" else "competitor"
    created: list[dict[str, Any]] = []

    yt_vid = extract_yt_id(raw)
    ig_code = extract_ig_code(raw)
    is_ig_url = "instagram.com" in raw.lower()
    is_yt_url = "youtube.com" in raw.lower() or "youtu.be" in raw.lower()

    if yt_vid:
        if progress_cb:
            progress_cb(f"Fetching YouTube video {yt_vid}...")
        detail = fetch_yt_video_detail(raw, timeout=14.0)
        if not detail:
            raise RuntimeError(f"Could not fetch public YouTube video: {raw}")
        h = detail.get("uploader_id") or detail.get("channel_url") or ""
        ch_stats = fetch_yt_channel_shorts(h, 15, timeout=14.0) if h else {"entries": [], "median": 0, "followers": 0}
        ig_h = extract_ig_from_text(detail.get("description") or "") or lookup_yt_about_ig(h, 6.0)
        rec = build_yt_creator_record(
            detail, ch_stats, workflow=workflow, search_query=raw,
            category=category, niche=niche, score_hook=score_hook, formulas=formulas, classify=classify,
            ig_handle=ig_h, notes_override=notes,
        )
        if hook_override:
            rec["hook"] = hook_override
            rec["hook_source"] = "manual"
        created.append(rec)

    elif is_ig_url and ig_code:
        if progress_cb:
            progress_cb(f"Probing Instagram Reel {ig_code} (bounded 16s)...")
        m_handle = re.search(r"instagram\.com/([^/]+)/(?:reel|reels|p)/", raw, re.I)
        handle_guess = m_handle.group(1) if m_handle and m_handle.group(1).lower() not in _IG_IGNORE_SEGMENTS else ""
        handle = f"@{handle_guess}" if handle_guess else "@ig_creator"
        probe, status = _try_ig_ytdlp_probe(raw, timeout=16.0)
        if probe:
            parsed = _parse_ig_probe(probe, handle)
            views = views_override or parsed["views"]
            comments = parsed["comments"]
            likes = parsed["likes"]
            uploader = parsed["handle"]
            hook = hook_override or parsed["hook"]
            stat_summary = f"{views:,} views" if views else f"{likes:,} likes · {comments:,} comments (views hidden by IG)"
            is_dm = detect_dm_funnel(
                {"hook": hook, "doing": stat_summary, "stop_scroll_words": parsed["tags"]},
                extra_text=parsed.get("description", ""),
            )
            rec = {
                "id": f"ig-{ig_code}",
                "handle": uploader,
                "name": parsed["name"],
                "category": category,
                "niche": niche or "Instagram Research",
                "workflow": workflow,
                "search_query": raw,
                "platform": "instagram",
                "followers": followers_override,
                "median_views": median_override,
                "sample_n": 0,
                "views": views,
                "comments": comments,
                "reposts": 0,
                "likes": likes,
                "is_dm_funnel": is_dm,
                "duration": parsed["duration"],
                "fit_score": 85,
                "profile_url": parsed["profile_url"],
                "reel_url": raw.split("?")[0],
                "ig_handle": parsed["ig_handle"],
                "ig_url": parsed["profile_url"],
                "thumbnail_url": parsed["thumbnail"],
                "format": "Instagram Reel",
                "hook": hook,
                "hook_source": "manual" if hook_override else "title_fallback",
                "stop_scroll_words": parsed["tags"],
                "doing": f"Live IG Reel pulled ({stat_summary}).",
                "lacking": notes or "Ready for hook audit or MP4 cut dissection.",
                "pitch_angle": "Drop/fetch MP4 to inspect 3s cuts & pacing in Dissector.",
                "last_refreshed": now_stamp(),
                "refresh_status": "live",
                "refresh_note": "Live IG metadata pulled",
            }
        else:
            rec = {
                "id": f"ig-{ig_code}",
                "handle": handle,
                "name": f"{handle} ({ig_code})",
                "category": category,
                "niche": niche or "Instagram Research",
                "workflow": workflow,
                "search_query": raw,
                "platform": "instagram",
                "followers": followers_override,
                "median_views": median_override,
                "sample_n": 0,
                "views": views_override,
                "comments": 0,
                "reposts": 0,
                "fit_score": 68,
                "profile_url": f"https://www.instagram.com/{handle.lstrip('@')}/" if handle_guess else "",
                "reel_url": raw.split("?")[0],
                "ig_handle": handle_guess,
                "ig_url": f"https://www.instagram.com/{handle_guess}/" if handle_guess else "",
                "format": "Instagram Reel",
                "hook": hook_override or f"Instagram Reel {ig_code} (add hook or drop MP4)",
                "hook_source": "manual" if hook_override else "title_fallback",
                "stop_scroll_words": [],
                "doing": "Tracked in Research Studio.",
                "lacking": notes or "IG blocked anonymous scrape — attach saved .mp4 to play & auto-transcribe hook, or edit stats.",
                "pitch_angle": "Open IG Reel Mini-Window or drop .mp4 into the Reel Player to analyze shots & WPM.",
                "last_refreshed": now_stamp(),
                "refresh_status": status,
                "refresh_note": "IG anonymous rate-limit; drop MP4 or open mini-window",
            }
        created.append(rec)

    else:
        clean_handle = raw
        ig_profile_url = ""
        if is_ig_url:
            m = _IG_PROFILE_RE.search(raw)
            clean_handle = "@" + m.group(1) if m else raw
            ig_profile_url = raw.split("?")[0]
        elif not is_yt_url and not raw.startswith("@"):
            clean_handle = "@" + raw.lstrip("@")

        if progress_cb:
            progress_cb(f"Checking YouTube Shorts for creator {clean_handle}...")
        ch_stats = fetch_yt_channel_shorts(clean_handle, 15, timeout=14.0) if not is_ig_url else {"ok": False}

        if not ch_stats.get("ok") and is_ig_url:
            bare = clean_handle.lstrip("@")
            ch_stats = fetch_yt_channel_shorts("@" + bare, 15, timeout=10.0)

        if ch_stats.get("ok") and ch_stats.get("entries"):
            entries = sorted(ch_stats["entries"], key=lambda e: int(e.get("view_count") or 0), reverse=True)
            top_e = entries[0]
            vid = top_e.get("id") or ""
            detail = fetch_yt_video_detail(vid, timeout=12.0) if vid else None
            if detail:
                ig_h = clean_handle.lstrip("@") if is_ig_url else lookup_yt_about_ig(clean_handle, 6.0)
                rec = build_yt_creator_record(
                    detail, ch_stats, workflow=workflow, search_query=raw,
                    category=category, niche=niche, score_hook=score_hook, formulas=formulas, classify=classify,
                    ig_handle=ig_h, notes_override=notes,
                )
                if ig_profile_url:
                    rec["ig_url"] = ig_profile_url
                    rec["platform"] = "both"
                created.append(rec)

        if not created:
            bare = clean_handle.lstrip("@").strip("/")
            rec = {
                "id": f"comp-{re.sub(r'[^a-z0-9]+', '-', bare.lower()).strip('-')[:24]}-{uuid.uuid4().hex[:4]}",
                "handle": f"@{bare}",
                "name": f"@{bare}",
                "category": category,
                "niche": niche or "Instagram Research",
                "workflow": workflow,
                "search_query": raw,
                "platform": "instagram",
                "followers": followers_override,
                "median_views": median_override,
                "sample_n": 0,
                "views": views_override,
                "comments": 0,
                "reposts": 0,
                "fit_score": 68,
                "profile_url": ig_profile_url or f"https://www.instagram.com/{bare}/",
                "reel_url": ig_profile_url or f"https://www.instagram.com/{bare}/reels/",
                "ig_handle": bare,
                "ig_url": ig_profile_url or f"https://www.instagram.com/{bare}/",
                "format": "Instagram Profile / Creator",
                "hook": hook_override or f"@{bare} tracked creator — paste Reel URL or drop MP4",
                "hook_source": "manual" if hook_override else "title_fallback",
                "stop_scroll_words": [],
                "doing": "Tracked in Research Studio.",
                "lacking": notes or "No public YouTube Shorts found under this handle; paste an IG Reel URL or drop a Reel .mp4.",
                "pitch_angle": "Open profile in IG mini-window, capture median & outlier Reel, or drop .mp4 for cut analysis.",
                "last_refreshed": now_stamp(),
                "refresh_status": "local_only",
                "refresh_note": "IG profile tracked (attach Reel URL/MP4 for playback)",
            }
            created.append(rec)

    created_ids = {x["id"] for x in created}
    kept = [x for x in existing if x.get("id") not in created_ids]
    save_db(created + kept)
    videos, analyses = scan_local_media()
    enriched = [enrich_creator_item(x, score_hook, formulas, classify, videos, analyses) for x in created]
    return {"items": enriched, "count": len(enriched)}


def import_competitors_bulk(
    raw_text: str,
    category: str = "Breakout (<10K)",
    niche: str = "",
    progress_cb=None,
) -> dict[str, Any]:
    """Import TSV rows (account\\tfollowers\\tmedian\\tviews\\thook) or URL/handle lines."""
    lines = [l.strip() for l in (raw_text or "").splitlines() if l.strip() and not l.lstrip().startswith("#")]
    if not lines:
        raise ValueError("Paste at least one handle, Reel/Shorts URL, or TSV row")

    created_all: list[dict[str, Any]] = []
    if "\t" in lines[0]:
        if progress_cb:
            progress_cb(f"Parsing {len(lines)} TSV rows...")
        head = [c.strip().lower() for c in lines[0].split("\t")]
        has_header = "views" in head or "account" in head or "handle" in head
        cols = head if has_header else ["account", "followers", "median", "views", "hook", "reel_url"]
        body = lines[1:] if has_header else lines
        existing = load_db()
        score_hook, formulas, classify = load_hooks_helper()
        for line in body:
            cells = [c.strip() for c in line.split("\t")]
            row = {cols[i]: cells[i] if i < len(cells) else "" for i in range(len(cols))}
            handle = row.get("account") or row.get("handle") or "@creator"
            if not handle.startswith("@"):
                handle = "@" + handle
            flw = int(re.sub(r"[^\d]", "", row.get("followers", "")) or 0)
            med = int(re.sub(r"[^\d]", "", row.get("median", "")) or 0)
            views = int(re.sub(r"[^\d]", "", row.get("views", "")) or 0)
            hook = row.get("hook") or ""
            rurl = row.get("reel_url") or row.get("url") or f"https://www.instagram.com/{handle.lstrip('@')}/reels/"
            ig_c = extract_ig_code(rurl)
            yt_i = extract_yt_id(rurl)
            cid = f"ig-{ig_c}" if ig_c else (f"yt-{yt_i}" if yt_i else f"tsv-{uuid.uuid4().hex[:6]}")
            b_hat, sn, _ = compute_eb_baseline(med, 12 if med > 0 else 0)
            out_r = round(views / b_hat, 2) if views > 0 else 0.0
            resolved_cat = classify_creator_category(flw, views, out_r, current_category=category)
            rec = {
                "id": cid,
                "handle": handle,
                "name": handle,
                "category": resolved_cat,
                "niche": niche or "Imported Competitor",
                "workflow": "baseline" if category == "My Brand (@xditsmedia)" else "competitor",
                "search_query": "bulk-tsv-import",
                "platform": "youtube" if yt_i else "instagram",
                "followers": flw,
                "median_views": med,
                "sample_n": sn,
                "views": views,
                "comments": 0,
                "reposts": 0,
                "fit_score": compute_fit_score(flw, out_r, 60, 0, resolved_cat, views=views),
                "profile_url": f"https://www.instagram.com/{handle.lstrip('@')}/",
                "reel_url": rurl,
                "hook": hook,
                "hook_source": "manual" if hook else "title_fallback",
                "format": "Short-Form Reel",
                "stop_scroll_words": [],
                "doing": "Imported from TSV swipe sheet.",
                "lacking": "",
                "pitch_angle": "",
                "last_refreshed": now_stamp(),
                "refresh_status": "cached",
                "refresh_note": "Imported from TSV",
            }
            created_all.append(rec)
        cids = {x["id"] for x in created_all}
        save_db(created_all + [x for x in existing if x.get("id") not in cids])
        videos, analyses = scan_local_media()
        return {
            "count": len(created_all),
            "items": [enrich_creator_item(x, score_hook, formulas, classify, videos, analyses) for x in created_all],
        }

    targets = lines[:15]
    for i, ln in enumerate(targets, 1):
        if progress_cb:
            progress_cb(f"[{i}/{len(targets)}] Importing {ln[:60]}...")
        try:
            res = pull_competitor(ln, category=category, niche=niche)
            created_all.extend(res.get("items") or [])
        except Exception as exc:
            if progress_cb:
                progress_cb(f"Skipped {ln[:40]}: {exc}")
            continue
    return {"count": len(created_all), "items": created_all}


def refresh_creators(
    *,
    scope: str = "all",
    creator_id: str = "",
    search_query: str = "",
    force_ig: bool = False,
    progress_cb=None,
) -> dict[str, Any]:
    """Refresh live YT metrics, local MP4 links, pacing hooks, and EB scores without hanging."""
    items = load_db()
    videos, analyses = scan_local_media()
    target_indices: list[int] = []

    for idx, it in enumerate(items):
        if creator_id:
            if it.get("id") == creator_id:
                target_indices.append(idx)
        elif scope == "competitor":
            if it.get("workflow") in ("competitor", "baseline"):
                target_indices.append(idx)
        elif scope == "niche":
            if it.get("workflow") == "niche" and (
                not search_query or (it.get("search_query") or "").lower() == search_query.lower()
            ):
                target_indices.append(idx)
        else:
            target_indices.append(idx)

    if progress_cb:
        progress_cb(f"Refreshing {len(target_indices)} creators (linking MP4s & querying live metrics)...")

    yt_video_targets: list[tuple[int, str, str]] = []
    ig_probe_targets: list[tuple[int, str]] = []

    for idx in target_indices:
        it = items[idx]
        lv, an = resolve_item_media(it, videos, analyses)
        if lv:
            it["local_video"] = lv
        if an:
            it["analysis_name"] = an
            spoken = extract_spoken_hook_from_analysis(an)
            if spoken:
                it["hook"] = spoken
                it["hook_source"] = "spoken_3s"

        rurl = it.get("reel_url") or ""
        yt_id = extract_yt_id(rurl)
        ig_code = extract_ig_code(rurl)
        if yt_id:
            yt_video_targets.append((idx, yt_id, it.get("handle") or ""))
        elif ig_code and (force_ig or creator_id):
            ig_probe_targets.append((idx, rurl))
        else:
            it["last_refreshed"] = now_stamp()
            if lv:
                it["refresh_status"] = "local_mp4"
                it["refresh_note"] = f"Local MP4 ready ({lv})"
            elif ig_code:
                it["refresh_status"] = it.get("refresh_status") or "cached"
                it["refresh_note"] = it.get("refresh_note") or "Cached IG metrics (fetch/drop MP4 to play)"

    live_ok = 0
    rate_limited = 0

    if yt_video_targets:
        def _refresh_one_yt(entry):
            idx, yt_id, handle = entry
            d = fetch_yt_video_detail(yt_id, timeout=12.0)
            ch_h = (d or {}).get("uploader_id") or handle
            ch = fetch_yt_channel_shorts(ch_h, 15, timeout=12.0) if ch_h else {"ok": False}
            return idx, d, ch

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            futs = [ex.submit(_refresh_one_yt, t) for t in yt_video_targets]
            done, _ = concurrent.futures.wait(futs, timeout=28.0)
            for f in done:
                try:
                    idx, d, ch = f.result()
                except Exception:
                    continue
                it = items[idx]
                if d:
                    it["views"] = int(d.get("view_count") or it.get("views") or 0)
                    it["comments"] = int(d.get("comment_count") or it.get("comments") or 0)
                    it["likes"] = int(d.get("like_count") or it.get("likes") or 0)
                    if d.get("channel_follower_count"):
                        it["followers"] = int(d["channel_follower_count"])
                    if d.get("thumbnail"):
                        it["thumbnail_url"] = d["thumbnail"]
                    if d.get("duration"):
                        it["duration"] = int(round(d["duration"]))
                    it["last_refreshed"] = now_stamp()
                    it["refresh_status"] = "live"
                    it["refresh_note"] = "Live YT metrics refreshed"
                    live_ok += 1
                if ch and ch.get("ok"):
                    if ch.get("median"):
                        it["median_views"] = int(ch["median"])
                    entries_n = len(ch.get("entries") or [])
                    it["sample_n"] = entries_n
                    if ch.get("followers") and not it.get("followers"):
                        it["followers"] = int(ch["followers"])
                    it["refresh_note"] = f"Live YT ({entries_n} shorts median)"

    if ig_probe_targets:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            futs = {ex.submit(_try_ig_ytdlp_probe, rurl, 16.0): idx for idx, rurl in ig_probe_targets}
            done, _ = concurrent.futures.wait(futs.keys(), timeout=22.0)
            for f in done:
                idx = futs[f]
                it = items[idx]
                try:
                    probe, st = f.result()
                except Exception:
                    probe, st = None, "error"
                it["last_refreshed"] = now_stamp()
                if probe:
                    parsed = _parse_ig_probe(probe, it.get("handle") or "@ig_creator")
                    if str(it.get("handle") or "").lstrip("@").isdigit() or it.get("handle") == "@ig_creator":
                        it["handle"] = parsed["handle"]
                        it["name"] = parsed["name"]
                        it["profile_url"] = parsed["profile_url"]
                        it["ig_handle"] = parsed["ig_handle"]
                        it["ig_url"] = parsed["profile_url"]
                    if parsed["views"]:
                        it["views"] = parsed["views"]
                    if parsed["comments"]:
                        it["comments"] = parsed["comments"]
                    if parsed["likes"]:
                        it["likes"] = parsed["likes"]
                    if parsed["duration"] and not it.get("duration"):
                        it["duration"] = parsed["duration"]
                    if parsed["thumbnail"] and not it.get("thumbnail_url"):
                        it["thumbnail_url"] = parsed["thumbnail"]
                    cur_hook = (it.get("hook") or "").strip()
                    if parsed["hook"] and it.get("hook_source") != "spoken_3s" and (
                        not cur_hook or cur_hook.lower().startswith("video by ") or cur_hook.startswith("Instagram Reel ")
                    ):
                        it["hook"] = parsed["hook"]
                        it["hook_source"] = "title_fallback"
                    if parsed["tags"]:
                        it["stop_scroll_words"] = clean_stop_scroll_words(parsed["tags"])
                    it["refresh_status"] = "live"
                    it["refresh_note"] = "Live IG metadata refreshed"
                    live_ok += 1
                else:
                    it["refresh_status"] = st
                    if st == "rate_limited":
                        rate_limited += 1
                        it["refresh_note"] = "IG anonymous rate-limit; cached stats kept"
                    else:
                        it["refresh_note"] = f"IG probe: {st}; cached stats kept"

    for idx in target_indices:
        it = items[idx]
        if not it.get("duration") and it.get("local_video"):
            d_sec = _probe_media_duration(os.path.join(ANALYZER_DIR, it["local_video"]))
            if d_sec:
                it["duration"] = d_sec

    save_db(items)
    score_hook, formulas, classify = load_hooks_helper()
    enriched = [enrich_creator_item(x, score_hook, formulas, classify, videos, analyses) for x in items]
    return {
        "total_targeted": len(target_indices),
        "live_refreshed": live_ok,
        "ig_rate_limited": rate_limited,
        "local_videos_linked": sum(1 for x in enriched if x.get("local_video")),
        "items": enriched,
    }


def fetch_video_for_creator(creator_id: str) -> dict[str, Any]:
    """Download a creator's Reel/Short MP4 into workspace/analyzer/ for local playback & dissection."""
    items = load_db()
    target = next((x for x in items if x.get("id") == creator_id), None)
    if not target:
        raise ValueError("Creator not found")
    rurl = (target.get("reel_url") or "").strip()
    if not rurl:
        raise ValueError("This creator has no Reel/Short URL")
    if not os.path.isfile(YTDLP):
        raise RuntimeError("yt-dlp.exe not found in .venv")

    os.makedirs(ANALYZER_DIR, exist_ok=True)
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", creator_id)[:40]
    tpl = os.path.join(ANALYZER_DIR, f"{safe_id}-%(id)s.%(ext)s")
    r = subprocess.run(
        [
            YTDLP, "--no-playlist", "--write-info-json",
            "-f", "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b",
            "--merge-output-format", "mp4", "-o", tpl,
            "--print", "after_move:filepath", "--no-simulate", "--no-warnings", rurl,
        ],
        env=get_subprocess_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=45,
    )
    fpath = (r.stdout.strip().splitlines() or [""])[-1].strip()
    if r.returncode != 0 or not fpath or not os.path.isfile(fpath):
        err = (r.stderr or r.stdout or "").strip()
        if "login" in err.lower() or "rate-limit" in err.lower() or "429" in err.lower():
            raise RuntimeError(
                "Instagram blocked anonymous MP4 download (login/rate-limit). "
                "Drop a saved .mp4 into the Reel Window or click 'Open IG Mini-Window'."
            )
        last_line = err.splitlines()[-1] if err else "Download failed"
        raise RuntimeError(last_line)

    info_path = os.path.splitext(fpath)[0] + ".info.json"
    if os.path.isfile(info_path):
        try:
            with open(info_path, encoding="utf-8") as fh:
                probe = json.load(fh)
            if target.get("platform") == "instagram" or "instagram.com" in rurl.lower():
                parsed = _parse_ig_probe(probe, target.get("handle") or "@ig_creator")
                if str(target.get("handle") or "").lstrip("@").isdigit() or target.get("handle") == "@ig_creator":
                    target["handle"] = parsed["handle"]
                    target["name"] = parsed["name"]
                    target["profile_url"] = parsed["profile_url"]
                    target["ig_handle"] = parsed["ig_handle"]
                    target["ig_url"] = parsed["profile_url"]
                if parsed["views"]:
                    target["views"] = parsed["views"]
                if parsed["likes"]:
                    target["likes"] = parsed["likes"]
                if parsed["comments"]:
                    target["comments"] = parsed["comments"]
                cur_hook = (target.get("hook") or "").strip()
                if parsed["hook"] and target.get("hook_source") != "spoken_3s" and (
                    not cur_hook or cur_hook.lower().startswith("video by ") or cur_hook.startswith("Instagram Reel ")
                ):
                    target["hook"] = parsed["hook"]
                    target["hook_source"] = "title_fallback"
                if parsed["tags"] and not target.get("stop_scroll_words"):
                    target["stop_scroll_words"] = parsed["tags"]
        except Exception:
            pass
        try:
            os.remove(info_path)
        except OSError:
            pass

    d_sec = _probe_media_duration(fpath)
    if d_sec:
        target["duration"] = d_sec

    fname = os.path.basename(fpath)
    target["local_video"] = fname
    target["last_refreshed"] = now_stamp()
    target["refresh_status"] = "local_mp4"
    target["refresh_note"] = f"Downloaded MP4 ({fname})"
    save_db(items)
    return {"local_video": fname, "video_url": f"/media/analyzer/{urllib.parse.quote(fname)}"}


def attach_video_for_creator(creator_id: str, filename: str, raw_bytes: bytes) -> dict[str, Any]:
    """Save an uploaded MP4 directly onto a creator for in-window playback & analysis."""
    items = load_db()
    target = next((x for x in items if x.get("id") == creator_id), None)
    if not target:
        raise ValueError("Creator not found")
    os.makedirs(ANALYZER_DIR, exist_ok=True)
    safe_cid = re.sub(r"[^A-Za-z0-9_-]", "_", creator_id)[:28]
    base = re.sub(r"[^a-zA-Z0-9._-]", "_", os.path.basename(filename or "reel.mp4"))
    if not base.lower().endswith((".mp4", ".mov", ".webm", ".m4v")):
        base += ".mp4"
    fname = f"{safe_cid}-{base}"
    dest = os.path.join(ANALYZER_DIR, fname)
    with open(dest, "wb") as fh:
        fh.write(raw_bytes)
    d_sec = _probe_media_duration(dest)
    if d_sec:
        target["duration"] = d_sec
    target["local_video"] = fname
    target["last_refreshed"] = now_stamp()
    target["refresh_status"] = "local_mp4"
    target["refresh_note"] = f"Attached local MP4 ({fname})"
    save_db(items)
    return {"local_video": fname, "video_url": f"/media/analyzer/{urllib.parse.quote(fname)}"}
