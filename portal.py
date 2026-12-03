"""Isolated local web portal server for H:\\viral radar.

Serves a minimalist White/Black interactive Map & Studio UI and bridges:
- Two-Way Discovery: Way 1 Competitors Workflow + Way 2 Niche Search Workflow
- Creators & Reels Intelligence DB (with Outlier, Hook, Fit scoring & Playable Reels)
- Stage 1: Niche Radar & Untapped Content Gaps (last30days)
- Stage 2: IG Outliers, Hook Scorer, 26 Formulas, Beats & AI-Slop (instagram-agent-skill)
- Stage 3: Frame-by-frame Reel/Short Shot, Cut & Whisper Analyzer (analyzer-skill)
"""
import argparse
import json
import mimetypes
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import studio_engine as eng

ROOT = eng.ROOT
PY = eng.PY
REPOS = eng.REPOS
WORKSPACE = eng.WORKSPACE
RADAR_DIR = eng.RADAR_DIR
IG_DIR = eng.IG_DIR
ANALYZER_DIR = eng.ANALYZER_DIR
PORTAL_DIR = os.path.join(ROOT, "portal")
DB_PATH = eng.DB_PATH

LAST30_PY = os.path.join(REPOS, "last30days-skill", "skills", "last30days", "scripts", "last30days.py")
IG_SKILLS = eng.IG_SKILLS
ANALYZER_PS1 = os.path.join(ROOT, "run_analyzer.ps1")

for d in (RADAR_DIR, IG_DIR, ANALYZER_DIR, PORTAL_DIR):
    os.makedirs(d, exist_ok=True)

JOBS: dict[str, dict] = {}
JOB_PROCS: dict[str, subprocess.Popen] = {}
JOBS_LOCK = threading.Lock()


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def slugify(text: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", text.strip().lower()).strip("-")
    return (s[:48] or "radar-run") + "-" + time.strftime("%Y%m%d-%H%M%S")


def safe_join(base: str, rel: str):
    rel_clean = rel.lstrip("/\\")
    full = os.path.abspath(os.path.join(base, rel_clean))
    base_abs = os.path.abspath(base)
    if full == base_abs or full.startswith(base_abs + os.sep):
        return full
    return None


def _append_job_log(jid: str, line: str) -> None:
    with JOBS_LOCK:
        job = JOBS.get(jid)
        if not job:
            return
        job["logs"] += line
        if len(job["logs"]) > 60000:
            job["logs"] = job["logs"][-50000:]
        job["updated_at"] = time.time()


def _kill_proc_tree(proc: subprocess.Popen | None) -> None:
    """Terminate a process and all child processes cleanly (using taskkill /F /T on Windows)."""
    if not proc or proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                text=True,
                timeout=5,
            )
            return
        except Exception:
            pass
    try:
        proc.kill()
    except Exception:
        pass


def start_job(
    kind: str,
    label: str,
    cmd: list[str],
    cwd: str = ROOT,
    timeout_sec: int = 120,
    cleanup_paths: list[str] | None = None,
) -> str:
    jid = uuid.uuid4().hex[:10]
    with JOBS_LOCK:
        JOBS[jid] = {
            "id": jid,
            "kind": kind,
            "label": label,
            "status": "running",
            "exit_code": None,
            "started": time.strftime("%H:%M:%S"),
            "updated_at": time.time(),
            "logs": f"$ {' '.join(cmd)}\n",
            "result": None,
        }

    def runner():
        proc = None
        timed_out = threading.Event()
        timer = None
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                env=eng.get_subprocess_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            with JOBS_LOCK:
                JOB_PROCS[jid] = proc

            def _kill_timeout():
                timed_out.set()
                _kill_proc_tree(proc)

            timer = threading.Timer(timeout_sec, _kill_timeout)
            timer.daemon = True
            timer.start()

            if proc.stdout:
                for line in proc.stdout:
                    _append_job_log(jid, line)
            code = proc.wait()
            with JOBS_LOCK:
                job = JOBS.get(jid)
                if job and job["status"] == "running":
                    if timed_out.is_set():
                        job["logs"] += f"\nTimed out after {timeout_sec}s and stopped safely.\n"
                        job["exit_code"] = -2
                        job["status"] = "error"
                    else:
                        job["exit_code"] = code
                        job["status"] = "done" if code == 0 else "error"
                    job["updated_at"] = time.time()
        except Exception as exc:
            with JOBS_LOCK:
                job = JOBS.get(jid)
                if job and job["status"] == "running":
                    job["logs"] += f"\nERROR: {exc}\n"
                    job["exit_code"] = -1
                    job["status"] = "error"
                    job["updated_at"] = time.time()
        finally:
            if timer:
                timer.cancel()
            with JOBS_LOCK:
                JOB_PROCS.pop(jid, None)
            for p in cleanup_paths or []:
                try:
                    if p and os.path.isfile(p):
                        os.remove(p)
                except OSError:
                    pass

    threading.Thread(target=runner, daemon=True).start()
    return jid


def start_fn_job(kind: str, label: str, fn) -> str:
    jid = uuid.uuid4().hex[:10]
    with JOBS_LOCK:
        JOBS[jid] = {
            "id": jid,
            "kind": kind,
            "label": label,
            "status": "running",
            "exit_code": None,
            "started": time.strftime("%H:%M:%S"),
            "updated_at": time.time(),
            "logs": f"[start] {label}\n",
            "result": None,
        }

    def progress(msg: str) -> None:
        _append_job_log(jid, f"• {msg}\n")

    def runner():
        try:
            res = fn(progress)
            with JOBS_LOCK:
                job = JOBS.get(jid)
                if job and job["status"] == "running":
                    job["result"] = res
                    job["exit_code"] = 0
                    job["status"] = "done"
                    job["logs"] += "[done] Complete.\n"
                    job["updated_at"] = time.time()
        except Exception as exc:
            with JOBS_LOCK:
                job = JOBS.get(jid)
                if job and job["status"] == "running":
                    job["exit_code"] = 1
                    job["status"] = "error"
                    job["logs"] += f"\nERROR: {exc}\n"
                    job["updated_at"] = time.time()

    threading.Thread(target=runner, daemon=True).start()
    return jid


def cancel_job(jid: str) -> bool:
    with JOBS_LOCK:
        job = JOBS.get(jid)
        if not job:
            return False
        proc = JOB_PROCS.get(jid)
        if job["status"] == "running":
            job["status"] = "cancelled"
            job["exit_code"] = -3
            job["logs"] += "\n[cancelled by user]\n"
            job["updated_at"] = time.time()
    if proc:
        _kill_proc_tree(proc)
    return True


def run_sync(cmd: list[str], stdin_text: str | None = None, timeout: int = 30):
    r = subprocess.run(
        cmd,
        env=eng.get_subprocess_env(),
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return r.returncode, r.stdout, r.stderr


def parse_pacing_summary(pacing_md: str) -> dict:
    info = {}
    patterns = {
        "length": r"-\s*Length:\s*([^\n]+)",
        "shots": r"-\s*Shots:\s*([^\n]+)",
        "extremes": r"-\s*Shortest shot\s*([^\n]+)",
        "cuts_first_3s": r"-\s*Cuts in the first 3 seconds:\s*([^\n]+)",
        "talking": r"-\s*Talking:\s*([^\n]+)",
        "hook_words": r"-\s*Words in the first 3 seconds[^:]*:\s*\"([^\"]*)\"",
    }
    for k, pat in patterns.items():
        m = re.search(pat, pacing_md)
        if m:
            info[k] = m.group(1).strip()
    return info


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def send_json(self, data, status: int = 200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.end_headers()
        self.wfile.write(body)

    def read_json_body(self) -> dict:
        n = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(n).decode("utf-8", errors="replace") if n else "{}"
        return json.loads(raw or "{}")

    def _safe_run(self, fn):
        try:
            fn()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            import traceback
            traceback.print_exc()
            try:
                self.send_json({"error": str(exc)}, 500)
            except Exception:
                pass

    def _serve_file_with_range(self, fp: str, ctype: str):
        size = os.path.getsize(fp)
        rng = self.headers.get("Range")
        start = 0
        end = size - 1
        status = 200

        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng.strip())
            if m:
                if m.group(1):
                    start = int(m.group(1))
                if m.group(2):
                    end = min(size - 1, int(m.group(2)))
                if not m.group(1) and m.group(2):
                    start = max(0, size - int(m.group(2)))
                    end = size - 1
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                status = 206

        length = max(0, end - start + 1)
        self.send_response(status)
        self.send_header("Content-Type", ctype or "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

        with open(fp, "rb") as fh:
            fh.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fh.read(min(65536, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def do_GET(self):
        self._safe_run(self._do_GET)

    def _do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/" or path == "/index.html":
            idx = os.path.join(PORTAL_DIR, "index.html")
            data = open(idx, "rb").read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/status":
            radar_files = [f for f in os.listdir(RADAR_DIR) if f.endswith((".md", ".txt"))]
            analyses = [
                d for d in os.listdir(ANALYZER_DIR)
                if d.endswith("-analysis") and os.path.isdir(os.path.join(ANALYZER_DIR, d))
            ]
            creators = eng.load_db()
            docs_dir = os.path.join(os.path.expanduser("~"), "Documents")
            pdfs = []
            if os.path.isdir(docs_dir):
                for name in ("Xdits_Media_Audit_Trends_and_Skills.pdf",):
                    p = os.path.join(docs_dir, name)
                    if os.path.isfile(p):
                        pdfs.append({"name": name, "path": p, "size_kb": round(os.path.getsize(p) / 1024, 1)})
            self.send_json({
                "root": ROOT,
                "python_ok": os.path.isfile(PY),
                "ffmpeg_ok": shutil.which("ffmpeg") is not None,
                "ytdlp_ok": os.path.isfile(eng.YTDLP),
                "radar_count": len(radar_files),
                "analysis_count": len(analyses),
                "creator_count": len(creators),
                "pdfs": pdfs,
            })
            return

        if path == "/api/creators":
            raw = eng.load_db()
            score_hook, formulas, classify = eng.load_hooks_helper()
            videos, analyses = eng.scan_local_media()
            enriched = [eng.enrich_creator_item(x, score_hook, formulas, classify, videos, analyses) for x in raw]
            niches = sorted(
                {x.get("search_query", "") for x in enriched if x.get("workflow") == "niche" and x.get("search_query")},
                key=str.lower,
            )
            self.send_json({
                "items": enriched,
                "niche_queries": niches,
                "counts": {
                    "all": len(enriched),
                    "competitor": sum(1 for x in enriched if x.get("workflow") in ("competitor", "baseline")),
                    "niche": sum(1 for x in enriched if x.get("workflow") == "niche"),
                },
            })
            return

        if path == "/api/jobs":
            with JOBS_LOCK:
                items = list(JOBS.values())[::-1][:25]
            self.send_json({"jobs": items})
            return

        if path.startswith("/api/jobs/"):
            jid = path.split("/")[-1]
            with JOBS_LOCK:
                job = JOBS.get(jid)
            if not job:
                self.send_json({"error": "Job not found"}, 404)
                return
            self.send_json(job)
            return

        if path == "/api/radar/list":
            items = []
            for f in sorted(os.listdir(RADAR_DIR), reverse=True):
                fp = os.path.join(RADAR_DIR, f)
                if os.path.isfile(fp) and f.endswith((".md", ".txt", ".json")):
                    st = os.stat(fp)
                    items.append({
                        "name": f,
                        "size_kb": round(st.st_size / 1024, 1),
                        "modified": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)),
                    })
            self.send_json({"files": items})
            return

        if path == "/api/radar/read":
            name = qs.get("file", [""])[0]
            fp = safe_join(RADAR_DIR, name)
            if not fp or not os.path.isfile(fp):
                self.send_json({"error": "File not found"}, 404)
                return
            self.send_json({"name": name, "content": open(fp, encoding="utf-8", errors="replace").read()})
            return

        if path == "/api/ig/init":
            raw = eng.load_db()
            if raw:
                eng.sync_tsv_from_db(raw)
            tsv_path = os.path.join(IG_DIR, "captured.tsv")
            hooks_data = json.load(open(os.path.join(IG_SKILLS, "ig-reel", "hooks.json"), encoding="utf-8"))
            swipe_md_path = os.path.join(IG_DIR, "swipe.md")
            voice_path = os.path.join(IG_DIR, "voice.md")
            self.send_json({
                "captured_tsv": open(tsv_path, encoding="utf-8", errors="replace").read() if os.path.isfile(tsv_path) else "",
                "swipe_md": open(swipe_md_path, encoding="utf-8", errors="replace").read() if os.path.isfile(swipe_md_path) else "",
                "voice_md": open(voice_path, encoding="utf-8", errors="replace").read() if os.path.isfile(voice_path) else "",
                "hooks_rules": hooks_data.get("rules", []),
                "hooks": hooks_data.get("hooks", []),
            })
            return

        if path == "/api/analyzer/list":
            items = []
            for d in sorted(os.listdir(ANALYZER_DIR), reverse=True):
                full = os.path.join(ANALYZER_DIR, d)
                if d.endswith("-analysis") and os.path.isdir(full):
                    vjson = os.path.join(full, "video.json")
                    meta = {}
                    if os.path.isfile(vjson):
                        try:
                            meta = json.load(open(vjson, encoding="utf-8"))
                        except Exception:
                            pass
                    sjson = os.path.join(full, "shots.json")
                    shots_count = 0
                    if os.path.isfile(sjson):
                        try:
                            shots_count = len(json.load(open(sjson, encoding="utf-8")))
                        except Exception:
                            pass
                    items.append({
                        "name": d,
                        "duration": round(meta.get("duration", 0), 1),
                        "width": meta.get("width"),
                        "height": meta.get("height"),
                        "shots_count": shots_count,
                        "has_breakdown": os.path.isfile(os.path.join(full, "breakdown.md")),
                        "has_remake": os.path.isfile(os.path.join(full, "remake.md")),
                    })
            self.send_json({"analyses": items})
            return

        if path == "/api/analyzer/read":
            name = qs.get("name", [""])[0]
            wd = safe_join(ANALYZER_DIR, name)
            if not wd or not os.path.isdir(wd):
                self.send_json({"error": "Analysis not found"}, 404)
                return

            def read_opt(fn):
                p = os.path.join(wd, fn)
                return open(p, encoding="utf-8", errors="replace").read() if os.path.isfile(p) else ""

            pacing_md = read_opt("pacing.md")
            shots = []
            sjson = os.path.join(wd, "shots.json")
            if os.path.isfile(sjson):
                shots = json.load(open(sjson, encoding="utf-8"))
            video_meta = {}
            vjson = os.path.join(wd, "video.json")
            if os.path.isfile(vjson):
                video_meta = json.load(open(vjson, encoding="utf-8"))
            sheets = sorted([f for f in os.listdir(wd) if f.startswith("sheet-") and f.endswith(".jpg")])
            stem = name[:-len("-analysis")] if name.endswith("-analysis") else name
            video_file = ""
            for ext in (".mp4", ".mov", ".webm", ".m4v"):
                cand = stem + ext
                if os.path.isfile(os.path.join(ANALYZER_DIR, cand)):
                    video_file = cand
                    break
            self.send_json({
                "name": name,
                "video": video_meta,
                "video_file": video_file,
                "pacing_summary": parse_pacing_summary(pacing_md),
                "pacing_md": pacing_md,
                "transcript_md": read_opt("transcript.md"),
                "breakdown_md": read_opt("breakdown.md"),
                "remake_md": read_opt("remake.md"),
                "sheets": sheets,
                "shots": shots,
            })
            return

        if path.startswith("/media/analyzer/"):
            rel = urllib.parse.unquote(path[len("/media/analyzer/"):])
            fp = safe_join(ANALYZER_DIR, rel)
            if not fp or not os.path.isfile(fp):
                self.send_error(404)
                return
            ctype, _ = mimetypes.guess_type(fp)
            if fp.lower().endswith(".mp4"):
                ctype = "video/mp4"
            elif fp.lower().endswith(".webm"):
                ctype = "video/webm"
            self._serve_file_with_range(fp, ctype or "application/octet-stream")
            return

        if path == "/api/skill-docs":
            skill_md = open(os.path.join(ROOT, "SKILL.md"), encoding="utf-8", errors="replace").read()
            self.send_json({"skill_md": skill_md})
            return

        if path == "/api/pdf":
            name = qs.get("name", [""])[0]
            if name not in ("Xdits_Media_Audit_Trends_and_Skills.pdf",):
                self.send_error(404)
                return
            fp = os.path.join(os.path.expanduser("~"), "Documents", name)
            if not os.path.isfile(fp):
                self.send_error(404)
                return
            data = open(fp, "rb").read()
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        self.send_error(404)

    def do_POST(self):
        self._safe_run(self._do_POST)

    def _do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/api/analyzer/upload":
            filename = urllib.parse.unquote(self.headers.get("X-Filename", "uploaded_reel.mp4"))
            filename = re.sub(r"[^a-zA-Z0-9._-]", "_", os.path.basename(filename)) or "uploaded_reel.mp4"
            n = int(self.headers.get("Content-Length", "0") or "0")
            if n <= 0 or n > 250 * 1024 * 1024:
                self.send_json({"error": "Invalid file size (max 250 MB)"}, 400)
                return
            dest = safe_join(ANALYZER_DIR, filename)
            if not dest:
                self.send_json({"error": "Invalid filename"}, 400)
                return
            with open(dest, "wb") as fh:
                fh.write(self.rfile.read(n))
            model = qs.get("model", ["small"])[0]
            threshold = qs.get("threshold", ["0.28"])[0]
            lang = qs.get("language", [""])[0]
            cmd = ["powershell", "-ExecutionPolicy", "Bypass", "-File", ANALYZER_PS1, dest, "-Model", model, "-Threshold", threshold]
            if lang:
                cmd += ["-Language", lang]
            jid = start_job("analyzer", f"Analyze upload: {filename}", cmd, cwd=ROOT, timeout_sec=240)
            self.send_json({"job_id": jid, "path": dest})
            return

        if path == "/api/creators/attach-video":
            cid = qs.get("id", [""])[0]
            filename = urllib.parse.unquote(self.headers.get("X-Filename", "reel.mp4"))
            n = int(self.headers.get("Content-Length", "0") or "0")
            if not cid or n <= 0 or n > 250 * 1024 * 1024:
                self.send_json({"error": "Creator id and valid video file (max 250 MB) required"}, 400)
                return
            raw_bytes = self.rfile.read(n)
            res = eng.attach_video_for_creator(cid, filename, raw_bytes)
            self.send_json(res)
            return

        if path.startswith("/api/jobs/") and path.endswith("/cancel"):
            parts = path.strip("/").split("/")
            jid = parts[2] if len(parts) >= 4 else ""
            ok = cancel_job(jid)
            self.send_json({"ok": ok})
            return

        body = self.read_json_body()

        if path == "/api/workflow/niche":
            niche = (body.get("niche") or "").strip()
            limit = max(4, min(24, int(body.get("limit") or 12)))
            replace = bool(body.get("replace", True))
            region = (body.get("region") or "global").strip().lower()
            if region not in ("global", "india"):
                region = "global"
            min_views_raw = body.get("min_views")
            min_views = max(0, int(min_views_raw if min_views_raw is not None else 2500))
            if not niche:
                self.send_json({"error": "Niche query is required"}, 400)
                return
            jid = start_fn_job(
                "niche",
                f"Niche search: {niche}",
                lambda cb: eng.run_niche_search(
                    niche,
                    limit=limit,
                    replace_existing=replace,
                    region=region,
                    min_views=min_views,
                    progress_cb=cb,
                ),
            )
            self.send_json({"job_id": jid, "niche": niche, "region": region, "min_views": min_views})
            return

        if path == "/api/workflow/competitor":
            target = (body.get("target") or "").strip()
            category = (body.get("category") or "Breakout (<10K)").strip()
            niche = (body.get("niche") or "").strip()
            hook = (body.get("hook") or "").strip()
            notes = (body.get("notes") or "").strip()
            if not target:
                self.send_json({"error": "Enter a creator @handle, YT URL, or IG Reel URL"}, 400)
                return
            jid = start_fn_job(
                "competitor",
                f"Creator pull: {target}",
                lambda cb: eng.pull_competitor(
                    target,
                    category=category,
                    niche=niche,
                    hook_override=hook,
                    notes=notes,
                    followers_override=int(body.get("followers") or 0),
                    median_override=int(body.get("median_views") or 0),
                    views_override=int(body.get("views") or 0),
                    progress_cb=cb,
                ),
            )
            self.send_json({"job_id": jid})
            return

        if path == "/api/workflow/import":
            raw_text = body.get("text") or ""
            if not raw_text.strip():
                self.send_json({"error": "Paste at least one handle, Reel/Shorts URL, or TSV row"}, 400)
                return
            category = (body.get("category") or "Breakout (<10K)").strip()
            niche = (body.get("niche") or "").strip()
            jid = start_fn_job(
                "import",
                f"Bulk import ({category})",
                lambda cb: eng.import_competitors_bulk(raw_text, category=category, niche=niche, progress_cb=cb),
            )
            self.send_json({"job_id": jid})
            return

        if path == "/api/creators/refresh":
            scope = (body.get("scope") or "all").strip()
            cid = (body.get("id") or "").strip()
            sq = (body.get("search_query") or "").strip()
            force_ig = bool(body.get("force_ig", False))
            if cid:
                res = eng.refresh_creators(scope="all", creator_id=cid, force_ig=True)
                self.send_json(res)
                return
            jid = start_fn_job(
                "refresh",
                f"Refresh {scope}" + (f" ({sq})" if sq else ""),
                lambda cb: eng.refresh_creators(scope=scope, search_query=sq, force_ig=force_ig, progress_cb=cb),
            )
            self.send_json({"job_id": jid})
            return

        if path == "/api/creators/fetch-video":
            cid = (body.get("id") or "").strip()
            if not cid:
                self.send_json({"error": "Creator id is required"}, 400)
                return
            try:
                res = eng.fetch_video_for_creator(cid)
                self.send_json(res)
            except Exception as exc:
                self.send_json({"error": str(exc)}, 400)
            return

        if path == "/api/creators/clear-niche":
            sq = (body.get("search_query") or "").strip().lower()
            items = eng.load_db()
            if sq:
                kept = [x for x in items if not (x.get("workflow") == "niche" and (x.get("search_query") or "").lower() == sq)]
            else:
                kept = [x for x in items if x.get("workflow") != "niche"]
            eng.save_db(kept)
            self.send_json({"ok": True, "remaining": len(kept)})
            return

        if path == "/api/creators/add":
            raw = eng.load_db()
            cat = (body.get("category") or "Viral Benchmark").strip()
            wf = (body.get("workflow") or ("baseline" if cat == "My Brand (@xditsmedia)" else "competitor")).strip()
            item = {
                "id": uuid.uuid4().hex[:8],
                "handle": (body.get("handle") or "@custom").strip(),
                "name": (body.get("name") or body.get("handle") or "Custom Creator").strip(),
                "category": cat,
                "niche": (body.get("niche") or "Custom").strip(),
                "workflow": wf,
                "search_query": (body.get("search_query") or "").strip(),
                "followers": int(body.get("followers") or 0),
                "median_views": int(body.get("median_views") or 0),
                "views": int(body.get("views") or 0),
                "comments": int(body.get("comments") or 0),
                "reposts": int(body.get("reposts") or 0),
                "fit_score": int(body.get("fit_score") or 80),
                "profile_url": (body.get("profile_url") or "").strip(),
                "reel_url": (body.get("reel_url") or "").strip(),
                "format": (body.get("format") or "Short-Form Reel").strip(),
                "hook": (body.get("hook") or "").strip(),
                "stop_scroll_words": [w.strip() for w in (body.get("stop_scroll_words") or "").split(",") if w.strip()],
                "doing": (body.get("doing") or "").strip(),
                "lacking": (body.get("lacking") or "").strip(),
                "pitch_angle": (body.get("pitch_angle") or "").strip(),
                "last_refreshed": eng.now_stamp(),
                "refresh_status": "manual",
                "refresh_note": "Added manually",
            }
            raw.insert(0, item)
            eng.save_db(raw)
            score_hook, formulas, classify = eng.load_hooks_helper()
            videos, analyses = eng.scan_local_media()
            self.send_json({"item": eng.enrich_creator_item(item, score_hook, formulas, classify, videos, analyses)})
            return

        if path == "/api/creators/delete":
            cid = body.get("id")
            raw = eng.load_db()
            raw = [x for x in raw if x.get("id") != cid]
            eng.save_db(raw)
            self.send_json({"ok": True})
            return

        if path == "/api/radar/run":
            topic = (body.get("topic") or "").strip()
            mode = body.get("mode", "standard")
            reg = body.get("register", "creator")
            sources = body.get("sources", "creator_fast")
            if not topic:
                self.send_json({"error": "Topic is required"}, 400)
                return
            out_file = os.path.join(RADAR_DIR, slugify(topic) + ".md")
            cleanup_paths: list[str] = []
            cmd = [PY, LAST30_PY, topic, "--emit", "md", "--register", reg, "--output", out_file]
            if mode == "discover":
                cmd = [PY, LAST30_PY, "--discover", topic, "--emit", "md", "--output", out_file]
            else:
                if sources == "youtube_only":
                    cmd += ["--search", "youtube"]
                else:
                    if sources == "creator_fast":
                        cmd += ["--search", "youtube,hackernews,github"]
                    # Quote multi-word topics for HN/GitHub via external --plan so YouTube stays unquoted
                    # and non-tech niches don't match single-word HN threads.
                    if " " in topic and '"' not in topic:
                        import tempfile
                        quoted = f'"{topic}"'
                        tech_sources = ["hackernews", "github"]
                        all_sources = ["youtube", "hackernews", "github"] if sources == "creator_fast" else ["youtube", "hackernews", "github", "reddit"]
                        plan = {
                            "intent": "concept",
                            "freshness_mode": "balanced_recent",
                            "cluster_mode": "none",
                            "subqueries": [
                                {
                                    "label": "yt-primary",
                                    "search_query": topic,
                                    "ranking_query": topic,
                                    "sources": ["youtube"],
                                    "weight": 1.0,
                                },
                                {
                                    "label": "community-quoted",
                                    "search_query": quoted,
                                    "ranking_query": topic,
                                    "sources": [s for s in all_sources if s != "youtube"] or tech_sources,
                                    "weight": 0.4,
                                },
                            ],
                            "source_weights": {s: (1.0 if s == "youtube" else 0.4) for s in all_sources},
                        }
                        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
                            json.dump(plan, tf)
                            plan_file = tf.name
                        cleanup_paths.append(plan_file)
                        cmd += ["--plan", plan_file]
                if mode == "quick":
                    cmd.append("--quick")
                elif mode == "deep":
                    cmd.append("--deep")
            jid = start_job("radar", f"Radar: {topic}", cmd, cwd=REPOS, timeout_sec=90, cleanup_paths=cleanup_paths)
            self.send_json({"job_id": jid, "output_file": os.path.basename(out_file)})
            return

        if path == "/api/ig/swipe":
            tsv = body.get("tsv", "")
            tsv_path = os.path.join(IG_DIR, "captured.tsv")
            with open(tsv_path, "w", encoding="utf-8") as fh:
                fh.write(tsv.strip() + "\n")
            swipe_script = os.path.join(IG_SKILLS, "ig-viral", "swipe.py")
            swipe_md = os.path.join(IG_DIR, "swipe.md")
            run_sync([PY, swipe_script, tsv_path, "--out", swipe_md])
            rc, out, err = run_sync([PY, swipe_script, tsv_path, "--json"])
            if rc != 0:
                self.send_json({"error": err or out}, 400)
                return
            md_txt = open(swipe_md, encoding="utf-8", errors="replace").read() if os.path.isfile(swipe_md) else ""
            self.send_json({"result": json.loads(out), "swipe_md": md_txt})
            return

        if path == "/api/ig/hooks":
            hooks_text = (body.get("hooks") or "").strip()
            if not hooks_text:
                self.send_json({"error": "Enter at least one hook line"}, 400)
                return
            hs_script = os.path.join(IG_SKILLS, "ig-reel", "hookscore.py")
            rc, out, err = run_sync([PY, hs_script, "-", "--json"], stdin_text=hooks_text)
            if rc != 0:
                self.send_json({"error": err or out}, 400)
                return
            parsed_out = json.loads(out)
            if isinstance(parsed_out, dict):
                parsed_out = [parsed_out]
            self.send_json({"results": parsed_out})
            return

        if path == "/api/ig/script":
            script_text = (body.get("script") or "").strip()
            target = str(body.get("target") or 30)
            wpm = str(body.get("wpm") or 165)
            if not script_text:
                self.send_json({"error": "Script text is required"}, 400)
                return
            beats_script = os.path.join(IG_SKILLS, "ig-reel", "beats.py")
            detect_script = os.path.join(IG_SKILLS, "ig-human", "detect.py")
            rc1, out1, err1 = run_sync([PY, beats_script, "-", "--target", target, "--wpm", wpm, "--json"], stdin_text=script_text)
            rc2, out2, err2 = run_sync([PY, detect_script, "-", "--json"], stdin_text=script_text)
            self.send_json({
                "beats": json.loads(out1) if rc1 == 0 else {"error": err1 or out1},
                "human": json.loads(out2) if rc2 == 0 else {"error": err2 or out2},
            })
            return

        if path == "/api/ig/voice":
            voice_md = body.get("voice_md", "")
            with open(os.path.join(IG_DIR, "voice.md"), "w", encoding="utf-8") as fh:
                fh.write(voice_md)
            self.send_json({"ok": True})
            return

        if path == "/api/analyzer/run":
            source = (body.get("source") or "").strip()
            model = body.get("model", "small")
            threshold = str(body.get("threshold") or "0.28")
            lang = (body.get("language") or "").strip()
            if not source:
                self.send_json({"error": "Reel URL or local video path is required"}, 400)
                return
            if not re.match(r"https?://", source) and not os.path.exists(source):
                cand = safe_join(ANALYZER_DIR, source)
                if cand and os.path.isfile(cand):
                    source = cand
            cmd = [
                "powershell", "-ExecutionPolicy", "Bypass", "-File", ANALYZER_PS1,
                source, "-Model", model, "-Threshold", threshold,
            ]
            if lang:
                cmd += ["-Language", lang]
            jid = start_job("analyzer", f"Analyze: {source[:45]}", cmd, cwd=ROOT, timeout_sec=240)
            self.send_json({"job_id": jid})
            return

        if path == "/api/analyzer/save-doc":
            name = body.get("name", "")
            doc_type = body.get("doc_type", "")
            content = body.get("content", "")
            if doc_type not in ("breakdown.md", "remake.md"):
                self.send_json({"error": "Invalid document type"}, 400)
                return
            wd = safe_join(ANALYZER_DIR, name)
            if not wd or not os.path.isdir(wd):
                self.send_json({"error": "Analysis folder not found"}, 404)
                return
            with open(os.path.join(wd, doc_type), "w", encoding="utf-8") as fh:
                fh.write(content)
            self.send_json({"ok": True})
            return

        self.send_error(404)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--open", action="store_true")
    args = ap.parse_args()
    for p in (args.port, args.port + 1, args.port + 2, 0):
        try:
            srv = ReusableThreadingHTTPServer(("127.0.0.1", p), Handler)
            url = f"http://127.0.0.1:{srv.server_port}"
            print(f"Viral Radar Portal running at {url}", flush=True)
            if args.open:
                import webbrowser
                webbrowser.open(url)
            srv.serve_forever()
            return
        except OSError:
            continue
    raise SystemExit("Could not bind a local port")


if __name__ == "__main__":
    main()
