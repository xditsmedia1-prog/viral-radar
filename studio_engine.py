"""Core intelligence engine for Viral Radar Studio.

Supports two-way workflows without blocking or stalling:
1. Competitors Workflow: pull/track IG & YT competitor handles/URLs + bulk import.
2. Niche Search Workflow: discover live niche creators, Shorts/Reels, medians & IG cross-links.
Plus live metric refresh, hook scoring, formula classification, and local MP4 linking.
"""
from __future__ import annotations

import concurrent.futures
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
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
    views = int(out.get("views") or 0)
    median = int(out.get("median_views") or 0)
    followers = int(out.get("followers") or 0)
    baseline = median or followers or 1
    outlier = round(views / baseline, 2) if views and baseline else 0.0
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
    eng_rate = (
        round(((int(out.get("comments") or 0) + int(out.get("reposts") or 0)) / views) * 100, 2)
        if views > 0
        else 0.0
    )
    if videos is None or analyses is None:
        videos, analyses = scan_local_media()
    local_vid, an_name = resolve_item_media(out, videos, analyses)
    yt_id = extract_yt_id(out.get("reel_url") or "")
    ig_code = extract_ig_code(out.get("reel_url") or "")
    playable_kind = "local" if local_vid else ("youtube" if yt_id else ("instagram" if ig_code else "none"))

    out["outlier"] = outlier
    out["hook_score"] = hook_score
    out["hook_verdict"] = hook_verdict
    out["hook_checks"] = hook_checks
    out["hook_weakest"] = weakest
    out["hook_flags"] = flags
    out["formula_id"] = fid
    out["formula"] = fname
    out["engagement_pct"] = eng_rate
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


def search_yt_shorts_ids(query: str, limit: int = 12, timeout: float = 12.0) -> list[str]:
    """Discover YouTube Shorts IDs fast via YouTube HTML + ytsearch fallback."""
    ids: list[str] = []
    q_clean = query.strip()
    for suffix in (" #shorts", " shorts", ""):
        if len(ids) >= limit:
            break
        u = "https://www.youtube.com/results?" + urllib.parse.urlencode({"search_query": q_clean + suffix})
        try:
            req = urllib.request.Request(u, headers={"User-Agent": UA_BROWSER, "Accept-Language": "en-US,en;q=0.9"})
            html = urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "replace")
            for vid in re.findall(r"/shorts/([A-Za-z0-9_-]{11})", html):
                if vid not in ids:
                    ids.append(vid)
                    if len(ids) >= limit * 2:
                        break
        except Exception:
            continue

    if len(ids) < max(4, limit // 2):
        d = run_ytdlp_json(["--flat-playlist", f"ytsearch{limit + 6}:{q_clean} shorts"], timeout=timeout)
        for e in (d or {}).get("entries") or []:
            vid = e.get("id")
            dur = e.get("duration") or 0
            if vid and (not dur or dur <= 120) and vid not in ids:
                ids.append(vid)
    return ids[: limit * 2]


def compute_fit_score(followers: int, outlier: float, hook_score: float, eng_pct: float, category: str) -> int:
    score = 52.0
    if followers and followers < 10000:
        score += 18.0
    elif followers and followers < 50000:
        score += 12.0
    if outlier >= 10:
        score += 20.0
    elif outlier >= 3:
        score += 14.0
    elif outlier >= 1.5:
        score += 7.0
    score += min(12.0, hook_score * 0.14)
    score += min(6.0, eng_pct * 2.0)
    if category == "Format & Positioning":
        score += 4.0
    return max(10, min(99, int(round(score))))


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
    views = int(detail.get("view_count") or 0)
    comments = int(detail.get("comment_count") or 0)
    likes = int(detail.get("like_count") or 0)
    dur = int(round(detail.get("duration") or 0))
    hook = clean_hook_text(detail.get("title") or "")
    desc = detail.get("description") or ""
    if not ig_handle:
        ig_handle = extract_ig_from_text(desc)
    ig_url = f"https://www.instagram.com/{ig_handle}/" if ig_handle else ""

    baseline = median_views or followers or 1
    outlier = round(views / baseline, 2) if views and baseline else 0.0
    eng_pct = round((comments / views) * 100, 2) if views > 0 else 0.0

    if not category:
        if followers and followers < 10000:
            category = "Breakout (<10K)"
        else:
            category = "Viral Benchmark"

    h_score = 0.0
    if score_hook and hook:
        _, overall, _, _ = score_hook(hook)
        h_score = round(overall, 1)

    fit = compute_fit_score(followers, outlier, h_score, eng_pct, category)
    tags = re.findall(r"#([A-Za-z0-9_]+)", detail.get("title") or "")[:4]
    words = tags or [w for w in re.findall(r"[A-Za-z0-9$%₹]+", hook) if len(w) >= 4][:4]

    niche_lbl = niche.strip() or (search_query.strip().title() if search_query else "Short-Form Video")
    doing = f"YouTube Short ({dur}s) pulling {views:,} views ({outlier}x vs {median_views:,} median across recent shorts)."
    if ig_handle:
        doing += f" Cross-linked Instagram: @{ig_handle}."
    lacking = notes_override or (
        "Under 10K account breaking out on high-demand topic — study opening visual hook, cut cadence & low-supply gap."
        if followers and followers < 10000
        else "Study opening 3s visual hook, pacing, and packaging formula."
    )
    pitch = "Dissect shot cuts, WPM & opening 3s hook in Video Lab to adapt format."

    return {
        "id": f"yt-{vid}" if vid else uuid.uuid4().hex[:8],
        "handle": handle,
        "name": name,
        "category": category,
        "niche": niche_lbl,
        "workflow": workflow,
        "search_query": search_query,
        "platform": "both" if ig_handle else "youtube",
        "followers": followers,
        "median_views": median_views,
        "views": views,
        "comments": comments,
        "reposts": 0,
        "likes": likes,
        "duration": dur,
        "fit_score": fit,
        "profile_url": detail.get("channel_url") or detail.get("uploader_url") or f"https://www.youtube.com/{handle}",
        "reel_url": f"https://www.youtube.com/shorts/{vid}" if vid else (detail.get("webpage_url") or ""),
        "ig_handle": ig_handle,
        "ig_url": ig_url,
        "thumbnail_url": detail.get("thumbnail") or (f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg" if vid else ""),
        "format": f"YouTube Short ({dur}s)",
        "hook": hook,
        "stop_scroll_words": words,
        "doing": doing,
        "lacking": lacking,
        "pitch_angle": pitch,
        "last_refreshed": now_stamp(),
        "refresh_status": "live",
        "refresh_note": f"Live YT Shorts ({len(ch_stats.get('entries') or [])} shorts median)",
    }


def _try_ig_ytdlp_probe(url: str, timeout: float = 8.0) -> tuple[dict[str, Any] | None, str]:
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
    progress_cb=None,
) -> dict[str, Any]:
    """Way 2: Discover live creators & Shorts/Reels for a typed niche."""
    query = " ".join((niche or "").split())
    if not query:
        raise ValueError("Niche query is required")

    if progress_cb:
        progress_cb(f"Searching YouTube Shorts for niche: {query} ...")
    cand_ids = search_yt_shorts_ids(query, limit=limit)
    if not cand_ids:
        raise RuntimeError(f"No Shorts found for niche '{query}'. Try broader keywords.")

    if progress_cb:
        progress_cb(f"Found {len(cand_ids)} Shorts candidates. Fetching views, followers & hooks...")

    details: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        futs = {ex.submit(fetch_yt_video_detail, vid, 14.0): vid for vid in cand_ids}
        done, _ = concurrent.futures.wait(futs.keys(), timeout=28.0)
        for fut in done:
            try:
                d = fut.result()
                if d and d.get("id"):
                    details.append(d)
            except Exception:
                pass

    # Keep best-viewed Short per creator channel up to `limit`
    by_channel: dict[str, dict[str, Any]] = {}
    for d in details:
        ch_key = (d.get("uploader_id") or d.get("channel_id") or d.get("channel") or d.get("id") or "").lower()
        prev = by_channel.get(ch_key)
        if not prev or int(d.get("view_count") or 0) > int(prev.get("view_count") or 0):
            by_channel[ch_key] = d
    picked = list(by_channel.values())[:limit]

    if progress_cb:
        progress_cb(f"Computing 15-short channel medians & Instagram links for {len(picked)} creators...")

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
        created.append(rec)

    elif is_ig_url and ig_code:
        if progress_cb:
            progress_cb(f"Probing Instagram Reel {ig_code} (bounded 8s)...")
        m_handle = re.search(r"instagram\.com/([^/]+)/(?:reel|reels|p)/", raw, re.I)
        handle_guess = m_handle.group(1) if m_handle and m_handle.group(1).lower() not in _IG_IGNORE_SEGMENTS else ""
        handle = f"@{handle_guess}" if handle_guess else "@ig_creator"
        probe, status = _try_ig_ytdlp_probe(raw, timeout=8.0)
        if probe:
            views = views_override or int(probe.get("view_count") or 0)
            comments = int(probe.get("comment_count") or 0)
            likes = int(probe.get("like_count") or 0)
            uploader = probe.get("uploader_id") or probe.get("uploader") or handle
            if not str(uploader).startswith("@"):
                uploader = "@" + str(uploader)
            hook = hook_override or clean_hook_text(probe.get("title") or probe.get("description") or "")
            rec = {
                "id": f"ig-{ig_code}",
                "handle": uploader,
                "name": probe.get("channel") or probe.get("uploader") or uploader,
                "category": category,
                "niche": niche or "Instagram Research",
                "workflow": workflow,
                "search_query": raw,
                "platform": "instagram",
                "followers": followers_override,
                "median_views": median_override,
                "views": views,
                "comments": comments,
                "reposts": 0,
                "likes": likes,
                "duration": int(round(probe.get("duration") or 0)),
                "fit_score": 85,
                "profile_url": f"https://www.instagram.com/{uploader.lstrip('@')}/",
                "reel_url": raw.split("?")[0],
                "ig_handle": uploader.lstrip("@"),
                "ig_url": f"https://www.instagram.com/{uploader.lstrip('@')}/",
                "thumbnail_url": probe.get("thumbnail") or "",
                "format": "Instagram Reel",
                "hook": hook,
                "stop_scroll_words": [],
                "doing": f"Live IG Reel pulled ({views:,} views).",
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
                "views": views_override,
                "comments": 0,
                "reposts": 0,
                "fit_score": 82,
                "profile_url": f"https://www.instagram.com/{handle.lstrip('@')}/" if handle_guess else "",
                "reel_url": raw.split("?")[0],
                "ig_handle": handle_guess,
                "ig_url": f"https://www.instagram.com/{handle_guess}/" if handle_guess else "",
                "format": "Instagram Reel",
                "hook": hook_override or f"Instagram Reel {ig_code} (add hook or drop MP4)",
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
        # Handle or channel URL (YouTube channel / IG profile / bare @handle)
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

        # If IG profile URL or bare @handle wasn't found on YT, also check bare YT @handle once when not IG-only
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
            # Store IG-only creator cleanly without hanging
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
                "views": views_override,
                "comments": 0,
                "reposts": 0,
                "fit_score": 82,
                "profile_url": ig_profile_url or f"https://www.instagram.com/{bare}/",
                "reel_url": ig_profile_url or f"https://www.instagram.com/{bare}/reels/",
                "ig_handle": bare,
                "ig_url": ig_profile_url or f"https://www.instagram.com/{bare}/",
                "format": "Instagram Profile / Creator",
                "hook": hook_override or f"@{bare} tracked creator — paste Reel URL or drop MP4",
                "stop_scroll_words": [],
                "doing": "Tracked in Research Studio.",
                "lacking": notes or "No public YouTube Shorts found under this handle; paste an IG Reel URL or drop a Reel .mp4.",
                "pitch_angle": "Open profile in IG mini-window, capture median & outlier Reel, or drop .mp4 for cut analysis.",
                "last_refreshed": now_stamp(),
                "refresh_status": "local_only",
                "refresh_note": "IG profile tracked (attach Reel URL/MP4 for playback)",
            }
            created.append(rec)

    # Upsert by id
    created_ids = {x["id"] for x in created}
    kept = [x for x in existing if x.get("id") not in created_ids]
    save_db(created + kept)
    videos, analyses = scan_local_media()
    enriched = [enrich_creator_item(x, score_hook, formulas, classify, videos, analyses) for x in created]
    return {"items": enriched, "count": len(enriched)}


def import_competitors_bulk(raw_text: str, category: str = "Breakout (<10K)", niche: str = "") -> dict[str, Any]:
    """Import TSV rows (account\\tfollowers\\tmedian\\tviews\\thook) or URL/handle lines."""
    lines = [l.strip() for l in (raw_text or "").splitlines() if l.strip() and not l.lstrip().startswith("#")]
    if not lines:
        raise ValueError("Paste at least one handle, Reel/Shorts URL, or TSV row")

    created_all: list[dict[str, Any]] = []
    # Check TSV header or multi-column tab lines
    if "\t" in lines[0]:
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
            rec = {
                "id": cid,
                "handle": handle,
                "name": handle,
                "category": category,
                "niche": niche or "Imported Competitor",
                "workflow": "baseline" if category == "My Brand (@xditsmedia)" else "competitor",
                "search_query": "bulk-tsv-import",
                "platform": "youtube" if yt_i else "instagram",
                "followers": flw,
                "median_views": med,
                "views": views,
                "comments": 0,
                "reposts": 0,
                "fit_score": compute_fit_score(flw, round(views / (med or flw or 1), 2) if views else 0, 60, 0, category),
                "profile_url": f"https://www.instagram.com/{handle.lstrip('@')}/",
                "reel_url": rurl,
                "hook": hook,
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

    # Otherwise treat each line as a handle or URL
    for ln in lines[:15]:
        try:
            res = pull_competitor(ln, category=category, niche=niche)
            created_all.extend(res.get("items") or [])
        except Exception:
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
    """Refresh live YT metrics, local MP4 links, and hook scores without ever hanging."""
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

    # Parallel bounded YouTube refresh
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
                    if ch.get("followers") and not it.get("followers"):
                        it["followers"] = int(ch["followers"])
                    it["refresh_note"] = f"Live YT ({len(ch.get('entries') or [])} shorts median)"

    # Bounded IG probe (only when single item or explicitly requested)
    if ig_probe_targets:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            futs = {ex.submit(_try_ig_ytdlp_probe, rurl, 8.0): idx for idx, rurl in ig_probe_targets}
            done, _ = concurrent.futures.wait(futs.keys(), timeout=15.0)
            for f in done:
                idx = futs[f]
                it = items[idx]
                try:
                    probe, st = f.result()
                except Exception:
                    probe, st = None, "error"
                it["last_refreshed"] = now_stamp()
                if probe:
                    if probe.get("view_count"):
                        it["views"] = int(probe["view_count"])
                    if probe.get("comment_count"):
                        it["comments"] = int(probe["comment_count"])
                    if probe.get("like_count"):
                        it["likes"] = int(probe["like_count"])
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
            YTDLP, "--no-playlist", "-f", "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b",
            "--merge-output-format", "mp4", "-o", tpl,
            "--print", "after_move:filepath", "--no-simulate", "--no-warnings", rurl,
        ],
        env=get_subprocess_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=35,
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
    target["local_video"] = fname
    target["last_refreshed"] = now_stamp()
    target["refresh_status"] = "local_mp4"
    target["refresh_note"] = f"Attached local MP4 ({fname})"
    save_db(items)
    return {"local_video": fname, "video_url": f"/media/analyzer/{urllib.parse.quote(fname)}"}
