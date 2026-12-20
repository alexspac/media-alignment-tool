#!/usr/bin/env python3
"""
Clip Alignment Tool - local server (standard library only, no pip installs).

    python server.py                      # uses config.json
    python server.py --config demo/config.json

Serves the browser UI, reads the two CSVs, builds trimmed all-intra proxy videos with
ffmpeg, and records alignments / time brackets. The source CSVs are NEVER modified:
all edits live in work/state.json and are exported to work/*.csv.
"""
import argparse
import csv
import datetime
import hashlib
import json
import math
import mimetypes
import os
import re
import shutil
import urllib.parse
import urllib.request
import io
import subprocess
import sys
import threading
import time
import webbrowser
import glob as _glob
import face_charts
import importer
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

APP = Path(__file__).resolve().parent
def clean_path(p):
    """Windows 'Copy as path' wraps the path in double quotes; tolerate quotes and stray spaces."""
    return (p or "").strip().strip("\"'\u201c\u201d").strip()


def glob_escape(s):
    return _glob.escape(s)


def _norm_mark(m):
    """A candidate mark = a frame of the clip (source seconds) plus, if known, the reference time it was marked against."""
    if isinstance(m, dict):
        return dict(off=float(m["off"]), time=None if m.get("time") is None else float(m["time"]))
    return dict(off=float(m), time=None)


def _parse_marks(s):
    out = []
    for part in s.split("|"):
        part = part.strip()
        if not part:
            continue
        a, _, b = part.partition("@")
        off = parse_frame(a.strip())[1] if a.strip() else (0.0 if b.strip() else None)   # "@08:47:10": a photo's mark has a time only
        if off is not None:
            out.append(dict(off=off, time=parse_time(b.strip()) if b.strip() else None))
    return out


def _fmt_marks(marks):
    return " | ".join(("" if (m["off"] == 0 and m.get("time") is not None) else fmt_tc60(m["off"]))
                      + (("@" + fmt_time(m["time"])) if m.get("time") is not None else "") for m in marks)


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


IMPORT_COLS = ["EXIF Time", "Operator Stated Time", "Import Set", "Candidate Alignment Marks"]
LOCK = threading.RLock()

# Sheet FPS values that are really NTSC rationals
# The only sheet columns a person types or pastes in; every other column is a formula in the master sheet.
SHEET_FILL = ["Start", "End", "Medium", "Operator", "Alignment Notes", "Source(s)", "Start (60 FPS)", "Start Frame", "End Frame", "FPS",
              "Primary Location", "Latitude", "Longitude", "Date Assigned", "Assigned By", "Local Backup"]
_FILL_KEYS = {re.sub(r"[\s_]+", "", n.lower()) for n in SHEET_FILL}
RANGE_CHUNK = 2 << 20          # bytes per answer to an open-ended video range request
FPS_FIX = {29.97: 30000 / 1001, 59.94: 60000 / 1001, 23.976: 24000 / 1001,
           14.98: 15000 / 1001, 119.88: 120000 / 1001, 47.952: 48000 / 1001}

DEFAULT_CONFIG = {
    "media_roots": {},                     # optional per-folder pointers: {"first_folder": "E:\\"} sends *\first_folder\x to <value>\x
    "media_root": "",                      # replaces the leading "*" in "Local Backup" paths
    "aligned_csv": "data/aligned.csv",
    "unaligned_csv": "data/unaligned.csv",
    "log_max_mb": 2,                       # changes.log.jsonl is archived (gzip) past this size
    "log_keep": 5,                         # ...and this many archives are kept
    "aligned_sheet_url": "",               # optional: the Google Sheet tab's address; downloaded over aligned_csv at every start
    "unaligned_sheet_url": "",             # same for the unaligned tab
    "media_dir": "",                       # where photos imported with Import are copied; empty = a "media" folder inside media_root (or beside this script)
    "work_dir": "work",                    # the tool's own state, backups and exports (relative to this script's folder, or a full path)
    "proxy_dir": "proxy_cache",            # the cache folder: video copies, cutter files (relative to this script's folder, or a full path such as "D:\\clip_cache"). "Clear cache" empties it
    "window_in": "08:46:00",
    "window_out": "09:06:00",
    "assigned_by": "",
    "around_radius_s": 30,                 # how wide "around HH:MM:SS" is treated as
    "proxy": {"codec": "h264", "max_height": 720, "keyframe_every": 6,
              "hq_crf": 10, "hq_preset": "slow",                  # the good copy, built behind the quick one: close to the original, slower and bigger
              "fast_crf": 28, "fast_preset": "veryfast",          # the quick first copy
              "deinterlace": False, "fix_pixel_aspect": False, "workers": 2},
    "port": 8765,
    "events_dir": "events",                      # folder with the face-timeline SVG charts
    "wtc_lat": 40.7117, "wtc_lon": -74.0138,   # centre used for bearings (matches the sheet's distance column)
    "aligned_sort": "start",                    # how the master aligned sheet is ordered: "start" (chronological) or "none" (new rows go at the end)
    "grid_rotation": 29,                         # the sheet's N/E/S/W follow the Manhattan street grid, ~29 deg off true north
}


# ----------------------------------------------------------------------------- time helpers
def parse_time(s):
    """'08:44:52.200' -> seconds of day. 'HH:MM:SS:FF' is 60 fps timecode (sheet convention)."""
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2}):(\d{2})(?:\.(\d+)|:(\d+))?\s*", s or "")
    if not m:
        return None
    h, mi, se, frac, fr = m.groups()
    t = int(h) * 3600 + int(mi) * 60 + int(se)
    if frac:
        t += float("0." + frac)
    elif fr:
        t += int(fr) / 60.0
    return t


def fmt_time(t):
    if t is None:
        return ""
    ms = int(round(t * 1000))
    h, r = divmod(ms // 1000, 3600)
    mi, se = divmod(r, 60)
    s = f"{h:02d}:{mi:02d}:{se:02d}"
    return s + (f".{ms % 1000:03d}" if ms % 1000 else "")


def fmt_ms(t):
    ms = int(round(t * 1000))
    h, r = divmod(ms // 1000, 3600)
    mi, se = divmod(r, 60)
    return f"{h:02d}:{mi:02d}:{se:02d}.{ms % 1000:03d}"


def fmt_tc60(t):
    f = int(round((t - math.floor(t)) * 60))
    t = math.floor(t)
    if f >= 60:
        f, t = 0, t + 1
    h, r = divmod(int(t), 3600)
    mi, se = divmod(r, 60)
    return f"{h:02d}:{mi:02d}:{se:02d}:{f:02d}"


def parse_frame(v):
    """Start/End Frame cell -> (frame_number, seconds_into_source). A plain number is a frame index;
    a timecode HH:MM:SS:FF is always counted in 60 fps steps whatever the clip's own fps."""
    v = (v or "").strip()
    if not v:
        return None, None
    try:
        return int(float(v)), None
    except ValueError:
        return None, parse_time(v)


def unc_s(x):
    """An alignment uncertainty as the sheet writes it: whole seconds (1 is '1s'), rounded up so the stated range never shrinks."""
    return f"{int(math.ceil(float(x) - 1e-6))}s"


def whole_frame_cells(r, ix, fps_v):
    """Older rows hold Start/End Frame as timecodes (HH:MM:SS:FF); the sheet wants plain whole frame numbers. Convert in place."""
    if not fps_v:
        return
    for nm in ("Start Frame", "End Frame"):
        i = ix.get(nm)
        if i is None or i >= len(r):
            continue
        fr, sec = parse_frame(r[i])
        if sec is not None:
            r[i] = str(round(sec * FPS_FIX.get(round(fps_v, 3), fps_v)))


WP_RE = re.compile(r"f(\d+)\s+(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)")


def fmt_waypoints(wps):
    """`f1234 40.715540 -74.008310 | f1290 40.715600 -74.008000`: the frame is the source-file frame number (the same numbering as Start Frame / End Frame),
    then latitude and longitude. No commas, so it survives CSV quoting, and the leading letter keeps Sheets from turning it into a date or number."""
    return " | ".join(f"f{int(w['f'])} {float(w['lat']):.6f} {float(w['lon']):.6f}" for w in wps)


def parse_waypoints(text):
    return [dict(f=int(m.group(1)), lat=float(m.group(2)), lon=float(m.group(3))) for m in WP_RE.finditer(text or "")]


def frame_secs(fr, sec, fps):
    """Seconds into the source: a timecode already is seconds; a whole-frame number is divided by the clip's own fps."""
    if sec is not None or fr is None or not fps:
        return sec
    return fr / FPS_FIX.get(round(fps, 3), fps)


def parse_unc(raw, around=30.0):
    """Returns dict(kind, lo, hi, sigma). lo/hi None = open ended."""
    raw = (raw or "").strip()
    if not raw:
        return dict(kind="none", lo=None, hi=None, sigma=None)
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*s", raw, re.I)
    if m:
        return dict(kind="precise", lo=None, hi=None, sigma=float(m.group(1)))
    m = (re.fullmatch(r"between\s+(\S+)\s+(?:and|to)\s+(\S+)", raw, re.I)
         or re.fullmatch(r"(\S+)\s+to\s+(\S+)", raw, re.I))
    if m:
        a, b = parse_time(m.group(1)), parse_time(m.group(2))
        if a is not None and b is not None:
            return dict(kind="between", lo=a, hi=b, sigma=None)
    m = re.fullmatch(r"(after|before|around)\s+(\S+)", raw, re.I)
    if m:
        k, t = m.group(1).lower(), parse_time(m.group(2))
        if t is not None:
            if k == "after":
                return dict(kind=k, lo=t, hi=None, sigma=None)
            if k == "before":
                return dict(kind=k, lo=None, hi=t, sigma=None)
            return dict(kind=k, lo=t - around, hi=t + around, sigma=None, centre=t)
    return dict(kind="unparsed", lo=None, hi=None, sigma=None)


def fmt_unc(kind, lo, hi, centre=None):
    if kind == "between":
        return f"between {fmt_time(lo)} and {fmt_time(hi)}"
    if kind == "after":
        return f"after {fmt_time(lo)}"
    if kind == "before":
        return f"before {fmt_time(hi)}"
    if kind == "around":
        c = centre if centre is not None else (lo + hi) / 2
        return f"around {fmt_time(c)}"
    return ""


TAG_RE = re.compile(r"^(.*?)-(\d+)(?:-(\d+))?(?=_|$)")


TAG_SUFFIX = re.compile(r"_\d\d-\d\d-\d\d(_\d+m\d\ds)?$")       # the part the sheet's tag formula adds: _HH-MM-SS and, for videos, _MMmSSs


def tag_base(tag):
    return TAG_SUFFIX.sub("", tag)


def parse_tag(tag):
    m = TAG_RE.match(tag or "")
    if not m:
        return None, None, None
    a = int(m.group(2))
    b = int(m.group(3)) if m.group(3) else a
    return m.group(1), a, b


# ----------------------------------------------------------------------------- data model
class App:
    def __init__(self, cfg):
        self.cfg = cfg
        self.root = Path(cfg["_base"])
        self.work = self.root / cfg["work_dir"]
        self.proxy_dir = self.root / cfg["proxy_dir"]
        self.work.mkdir(parents=True, exist_ok=True)
        self.proxy_dir.mkdir(parents=True, exist_ok=True)
        self.media_root = cfg.get("media_root", "")
        self.import_dir = Path(cfg["media_dir"]) if cfg.get("media_dir") else Path(self.media_root or self.root) / "media"
        shutil.rmtree(self.work / "staging", ignore_errors=True)
        self.sheet_report = self.refresh_sheets(startup=True)
        for key, ck in (("aligned", "aligned_csv"), ("unaligned", "unaligned_csv")):
            if not (self.root / self.cfg[ck]).exists():
                why = "; ".join(self.sheet_report.get("problems", [])) or f"no {key}_sheet_url is set in config.json"
                raise SystemExit(f"\nNo {key} sheet data: {self.cfg[ck]} does not exist and could not be downloaded ({why}).\n"
                                 f"Set {key}_sheet_url in config.json (and check your connection), or put a CSV export of that tab at {self.cfg[ck]}.")
        self.load_csvs()
        self.load_state()
        self.sync_revised()
        self.reasons = self._load_reasons()
        ev = self.root / cfg.get("events_dir", "events")
        self.events_dir = ev if ev.exists() else APP / "events"
        self.events = face_charts.load_faces(str(self.events_dir))
        self.templates = face_charts.load_templates(str(self.events_dir))
        exd = cfg.get("examples_dir")                      # optional: keep example photos anywhere (so tool updates never touch them)
        self.examples_dir = Path(exd).expanduser() if exd else self.events_dir / "examples"
        self.examples_dir.mkdir(parents=True, exist_ok=True)
        print("event charts:", ", ".join(f"{k} ({len(v['rows'])} rows)" for k, v in self.events.items()) or "none found")
        self.pool = ThreadPoolExecutor(max_workers=int(cfg["proxy"].get("workers", 2)))
        self.pool_now = ThreadPoolExecutor(max_workers=1)       # the target / cutter you are looking at: never queued behind the reference clips
        self.jobs = {}
        self.hqjobs = {}
        self.hq_pool = ThreadPoolExecutor(max_workers=1)      # the good-quality copies: one at a time, never holding up the quick ones
        self.cutjobs = {}
        self.cuthq = {}                  # good-quality copies of target-video previews, by video id
        self.audio_jobs = {}
        self.procs = {}
        self.ff_new = self._ffmpeg_supports_fps_mode()

    # ---- paths
    def resolve(self, p):
        p = (p or "").strip()
        if not p:
            return None
        if p.startswith("*"):
            rest = p[1:]
            first = re.split(r"[\\/]+", rest.lstrip("\\/"), maxsplit=1)[0].lower()
            roots = {k.lower().strip("\\/"): v for k, v in (self.cfg.get("media_roots") or {}).items()}
            if first == "media":                            # photos imported by this tool live in media_dir, wherever that is
                cand = self.import_dir / (re.split(r"[\\/]+", rest.lstrip("\\/"), maxsplit=1) + [""])[1]
                if cand.is_file():
                    return os.path.normpath(str(cand))
            if first in roots:                              # per-folder pointer: it IS that folder, so it replaces "*\\first_folder"
                tail = re.split(r"[\\/]+", rest.lstrip("\\/"), maxsplit=1)
                p = roots[first].rstrip("\\/") + "/" + (tail[1] if len(tail) > 1 else "")
            else:
                p = self.media_root + rest
        if os.sep == "/":
            p = p.replace("\\", "/")
        return os.path.normpath(p)

    # ---- latest sheet
    @staticmethod
    def sheet_csv_url(url):
        """Turn a normal Google Sheets address (or an already-CSV one) into a CSV download address."""
        url = (url or "").strip()
        if not url:
            return ""
        if "/export" in url and "format=csv" in url or "output=csv" in url:
            return url
        m = re.search(r"/spreadsheets/d/(e/)?([A-Za-z0-9_-]+)", url)
        if not m:
            return url                                     # not a Google address: use as given (a local test server, say)
        gid = re.search(r"[#&?]gid=(\d+)", url)
        if m.group(1):                                     # a "published to the web" link
            return f"https://docs.google.com/spreadsheets/d/e/{m.group(2)}/pub?output=csv" + (f"&gid={gid.group(1)}" if gid else "")
        return f"https://docs.google.com/spreadsheets/d/{m.group(2)}/export?format=csv" + (f"&gid={gid.group(1)}" if gid else "")

    def refresh_sheets(self, startup=False, force=False):
        """Download the latest aligned/unaligned sheets (when sheet URLs are configured) over the local CSVs.
        The old files are kept in work/backups/sheet_<time>/.  Never raises: problems come back in the report."""
        rep = dict(configured=False, updated=[], unchanged=[], problems=[], offline=False)
        st = {}                                              # per sheet: where the data now in use came from
        now = datetime.datetime.now().strftime("%H:%M:%S")
        specs = [("aligned", "aligned_sheet_url", "aligned_csv", 1), ("unaligned", "unaligned_sheet_url", "unaligned_csv", 2)]
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        for name, ukey, ckey, hdr_row in specs:
            url = self.sheet_csv_url(self.cfg.get(ukey, ""))
            if not url:
                st[name] = dict(source="local", why="no sheet address in config.json")
                continue
            rep["configured"] = True
            st[name] = dict(source="local", why="")
            n0 = len(rep["problems"])
            dst = self.root / self.cfg[ckey]
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "clip-align-tool"})
                with urllib.request.urlopen(req, timeout=int(self.cfg.get("sheet_timeout_s", 20))) as r:
                    raw = r.read()
                    ctype = r.headers.get("Content-Type", "")
            except Exception as e:
                rep["offline"] = True
                rep["problems"].append(f"{name}: could not download ({e}); using the local copy")
                continue
            text = raw.decode("utf-8-sig", errors="replace")
            if "html" in ctype.lower() or text.lstrip()[:15].lower().startswith(("<!doctype", "<html")):
                rep["problems"].append(f"{name}: Google returned a web page, not a CSV - the sheet is probably private. "
                                       "Use Share > Anyone with the link (Viewer), or File > Share > Publish to the web. Using the local copy")
                continue
            try:
                rows = list(csv.reader(io.StringIO(text, newline="")))
            except Exception as e:
                rep["problems"].append(f"{name}: not readable as CSV ({e}); using the local copy")
                continue
            hdr = [c.strip() for c in rows[hdr_row - 1]] if len(rows) >= hdr_row else []
            if "Reference" not in hdr or "Local Backup" not in hdr:
                rep["problems"].append(f"{name}: no 'Reference' / 'Local Backup' header in row {hdr_row} (is the URL pointing at the right tab?); using the local copy")
                continue
            old = None
            if dst.exists():
                with open(dst, encoding="utf-8-sig", newline="") as f:
                    old = list(csv.reader(f))
                if not force and len(old) > 10 and len(rows) < 0.5 * len(old):
                    rep["problems"].append(f"{name}: downloaded sheet has {len(rows)} rows but the local copy has {len(old)} - refusing to overwrite (wrong tab?). Using the local copy")
                    continue
            if old is not None and old == rows:
                rep["unchanged"].append(name)
                continue
            if dst.exists():
                bd = self.work / "backups" / f"sheet_{stamp}"
                bd.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dst, bd / dst.name)
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
                csv.writer(f).writerows(rows)
            os.replace(tmp, dst)
            rep["updated"].append(dict(sheet=name, rows=len(rows), was=len(old) if old else 0))
        for u in rep["updated"]:
            st[u["sheet"]] = dict(source="sheet", why=f"downloaded {now}, {u['rows']} rows")
        for n in rep["unchanged"]:
            st[n] = dict(source="sheet", why=f"checked {now}, same as the local copy")
        for x in rep["problems"]:
            n = x.split(":", 1)[0]
            if n in st and st[n]["source"] == "local":
                st[n]["why"] = x.split(":", 1)[1].strip()
        self.sheet_status = st
        return rep

    # ---- csv
    def load_csvs(self):
        base = self.root
        ap = base / self.cfg["aligned_csv"]
        up = base / self.cfg["unaligned_csv"]
        with open(ap, encoding="utf-8-sig", newline="") as f:
            arows = list(csv.reader(f))
        with open(up, encoding="utf-8-sig", newline="") as f:
            urows = list(csv.reader(f))
        # first run: keep pristine copies of the inputs
        bk = self.work / "backups"
        bk.mkdir(exist_ok=True)
        for src in (ap, up):
            dst = bk / src.name
            if not dst.exists():
                shutil.copy2(src, dst)

        self.a_header = arows[0]
        self.a_ix = {n: i for i, n in enumerate(self.a_header) if n}
        self.u_title = urows[0]
        self.u_header = list(urows[1])
        self.u_nbase = len(self.u_header)
        for extra_col in IMPORT_COLS:                       # columns the importer adds (kept in the working csv)
            if extra_col not in self.u_header:
                self.u_header.append(extra_col)
        self.u_ix = {n: i for i, n in enumerate(self.u_header) if n}
        self.imp_only = set()               # tags of rows the tool made itself (imported photos / cut videos): they were never on the unaligned sheet, so there is nothing to delete there
        imp = self.work / "imported_rows.json"
        imported = json.loads(imp.read_text(encoding="utf-8")) if imp.exists() else []
        sheet_tags = set()                                  # tags already on either sheet (rows imported by the tool and since pasted into the sheet)
        for r0 in arows[1:]:
            if "Reference" in self.a_ix and self.a_ix["Reference"] < len(r0):
                sheet_tags.add(r0[self.a_ix["Reference"]].strip())
        for r0 in urows[2:]:
            if "Reference" in self.u_ix and self.u_ix["Reference"] < len(r0):
                sheet_tags.add(r0[self.u_ix["Reference"]].strip())
        self.import_now_in_sheet = [row.get("Reference", "") for row in imported if row.get("Reference", "") in sheet_tags]
        imported = [row for row in imported if row.get("Reference", "") not in sheet_tags]
        for row in imported:                                # photos added with the importer
            r = [""] * len(self.u_header)
            for k, v in row.items():
                if k in self.u_ix:
                    r[self.u_ix[k]] = str(v)
            if "Direction" in self.u_ix:                    # faces fill "Direction" and the blank columns after it
                i = self.u_ix["Direction"]
                for face in row.get("_faces", []):
                    if i < len(self.u_header) and (i == self.u_ix["Direction"] or self.u_header[i] == ""):
                        r[i] = face
                        i += 1
            urows.append(r)
            self.imp_only.add(row.get("Reference", ""))
        # details edited in this tool (operator, source, location, lat/lon): written over the row's cells, so everything downstream (views, exports) sees them
        try:
            _ed = {t: v["edit"] for t, v in ((getattr(self, "state", None) or {}).get("targets") or
                   (json.loads((self.work / "state.json").read_text(encoding="utf-8")).get("targets", {}) if (self.work / "state.json").exists() else {})).items() if v.get("edit")}
        except Exception:
            _ed = {}
        if _ed:
            for rows_, ix_, first in ((arows, self.a_ix, 1), (urows, self.u_ix, 2)):
                ri = ix_.get("Reference")
                if ri is None:
                    continue
                for r_ in rows_[first:]:
                    e_ = _ed.get(r_[ri].strip()) if ri < len(r_) else None
                    if not e_:
                        continue
                    for col_, val_ in e_.items():
                        if col_ in ix_:
                            if ix_[col_] >= len(r_):
                                r_.extend([""] * (ix_[col_] + 1 - len(r_)))
                            r_[ix_[col_]] = val_
        around = float(self.cfg.get("around_radius_s", 30))
        g = lambda r, ix, n: (r[ix[n]] if n in ix and ix[n] < len(r) else "").strip()

        norm = {re.sub(r"[\s_]+", "", n.lower()): i for i, n in enumerate(self.a_header) if n}
        gn = lambda r, name: (r[norm[name]].strip() if name in norm and norm[name] < len(r) else "")

        def loc(r, ix, header):
            def fl(n):
                try:
                    return float(g(r, ix, n))
                except ValueError:
                    return None
            faces = []
            if "Direction" in ix:
                i = ix["Direction"]
                while i < len(header) and (i == ix["Direction"] or header[i] == ""):
                    v = r[i].strip() if i < len(r) else ""
                    if v in ("N", "E", "S", "W"):
                        faces.append(v)
                    i += 1
            return dict(lat=fl("Latitude"), lon=fl("Longitude"), d4=g(r, ix, "Direction (4 divisions)"),
                        d16=g(r, ix, "Direction (16 divisions)"), faces=faces,
                        place=g(r, ix, "Primary Location"), src=g(r, ix, "Source(s)"))

        try:
            _st0 = (getattr(self, "state", None) or {}).get("targets") or (json.loads((self.work / "state.json").read_text(encoding="utf-8")).get("targets", {}) if (self.work / "state.json").exists() else {})
        except Exception:
            _st0 = {}
        self.clips = {}
        self.clip_order = []
        self.a_rows = {}
        self.a_rownum = {}
        self.a_nrows = len(arows)
        for rownum, r in enumerate(arows[1:], start=2):        # rownum = the row's number in the sheet (the header is row 1)
            if not any(r):
                continue
            tag = g(r, self.a_ix, "Reference")
            if not tag:
                continue
            try:
                fps_v = float(g(r, self.a_ix, "FPS"))
            except ValueError:
                fps_v = None
            whole_frame_cells(r, self.a_ix, fps_v)
            sf, sf_s = parse_frame(g(r, self.a_ix, "Start Frame"))
            ef, ef_s = parse_frame(g(r, self.a_ix, "End Frame"))
            sf_s, ef_s = frame_secs(sf, sf_s, fps_v), frame_secs(ef, ef_s, fps_v)
            # where the clip sits on the timeline: "globalstart" (exact, 60 fps steps) wins; "Start" (ms) is the fallback.
            # The clip's end is worked out from its frames and fps, never from an end column.
            t_start = parse_time(gn(r, "globalstart"))
            if t_start is None:
                t_start = parse_time(g(r, self.a_ix, "Start"))
            t_end = parse_time(g(r, self.a_ix, "End"))
            unc = parse_unc(g(r, self.a_ix, "Uncertainty"), around)
            path = g(r, self.a_ix, "Local Backup")
            rp = self.resolve(path)
            op, a, b = parse_tag(tag)
            c = dict(tag=tag, operator=g(r, self.a_ix, "Operator"), medium=g(r, self.a_ix, "Medium"), by=g(r, self.a_ix, "Assigned By"),
                     start=t_start, end=t_end,
                     unc_raw=g(r, self.a_ix, "Uncertainty"), unc=unc,
                     fps=fps_v, start_frame=sf, end_frame=ef, start_off=sf_s, end_off=ef_s,
                     path=rp, raw_path=path, exists=bool(rp and os.path.exists(rp)),
                     opkey=op, n0=a, n1=b, **loc(r, self.a_ix, self.a_header))
            c["notes"] = g(r, self.a_ix, "Alignment Notes")
            ov = (_st0.get(tag) or {}).get("range")                   # a sheet clip this tool has cut shorter: the frames now differ from the sheet's
            if ov and ov.get("end_frame") is not None and sf_s is not None and fps_v:
                c["end_frame"], c["end_off"] = ov["end_frame"], frame_secs(ov["end_frame"], None, fps_v)
                if t_start is not None:
                    c["end"] = t_start + (c["end_off"] - sf_s)
            fr = (_st0.get(tag) or {}).get("frames")                  # in/out chosen in this tool for a clip whose sheet row has no frames
            if fr and (c["start_off"] is None or c["end_off"] is None):
                self._set_clip_frames(c, fr)
            self.clips[tag] = c
            self.clip_order.append(tag)
            self.a_rows[tag] = r
            self.a_rownum[tag] = rownum

        self.targets = {}
        self.target_order = []
        self.u_rows = {}
        self.u_removed = []                 # rows still on the unaligned sheet that were removed here: to delete from the sheet
        self.superseded = []
        self.u_dups = []                    # unaligned-sheet rows whose clip is already on the aligned sheet: to delete from the unaligned sheet
        by_path = {}
        for ck in self.clips.values():
            if ck["start"] is not None and ck.get("path"):
                by_path.setdefault(os.path.normcase(os.path.normpath(ck["path"])), []).append(ck)
        rm = self.work / "removed_tags.json"
        removed = set(json.loads(rm.read_text(encoding="utf-8"))) if rm.exists() else set()
        for r in urows[2:]:
            if not any(r):
                continue
            tag = g(r, self.u_ix, "Reference")
            if tag in removed:
                self.u_removed.append(r)
                continue
            if not tag:
                continue
            if tag in self.clips and self.clips[tag]["start"] is not None:
                self.superseded.append(tag); self.u_dups.append(r) if tag not in self.imp_only else None   # now on the aligned sheet with a time: the sheet wins
                continue
            path = g(r, self.u_ix, "Local Backup")
            rp = self.resolve(path)
            op, a, b = parse_tag(tag)
            t = dict(tag=tag, operator=g(r, self.u_ix, "Operator"), medium=g(r, self.u_ix, "Medium"),
                     unc_raw=g(r, self.u_ix, "Uncertainty"),
                     unc=parse_unc(g(r, self.u_ix, "Uncertainty"), around),
                     path=rp, raw_path=path, exists=bool(rp and os.path.exists(rp)), opkey=op, n0=a, n1=b,
                     **loc(r, self.u_ix, self.u_header))
            whole_frame_cells(r, self.u_ix, _num(g(r, self.u_ix, "FPS")))
            sf, sf_s = parse_frame(g(r, self.u_ix, "Start Frame"))
            ef, ef_s = parse_frame(g(r, self.u_ix, "End Frame"))
            _vf = _num(g(r, self.u_ix, "FPS")); sf_s, ef_s = frame_secs(sf, sf_s, _vf), frame_secs(ef, ef_s, _vf)
            t.update(start_off=sf_s, end_off=ef_s, vfps=_num(g(r, self.u_ix, "FPS")),
                     marks=_parse_marks(g(r, self.u_ix, "Candidate Alignment Marks")))
            # the same Local Backup file on the aligned sheet means this row has been aligned. A video file holds many clips, so there the first and last frame must match too.
            if rp and any(ck["medium"] != "Video" if t["medium"] != "Video" else
                          (ck["medium"] == "Video" and ck.get("start_off") is not None and ck.get("end_off") is not None and sf_s is not None and ef_s is not None
                           and abs(ck["start_off"] - sf_s) < 0.01 and abs(ck["end_off"] - ef_s) < 0.01)
                          for ck in by_path.get(os.path.normcase(os.path.normpath(rp)), [])):
                self.superseded.append(tag); self.u_dups.append(r) if tag not in self.imp_only else None
                continue
            t["exif_time"] = g(r, self.u_ix, "EXIF Time")
            t["by"] = g(r, self.u_ix, "Assigned By")
            t["stated_time"] = g(r, self.u_ix, "Operator Stated Time")
            t["import_set"] = g(r, self.u_ix, "Import Set")
            self.targets[tag] = t
            self.target_order.append(tag)
            self.u_rows[tag] = r
        # clips already on the aligned sheet, shown read-only beside their operator's other clips (editable only after an explicit unlock)
        # a clip aligned here that has since been added to the sheet (as base_HH-MM-SS) no longer needs its local entry
        try:
            _st = json.loads((self.work / "state.json").read_text(encoding="utf-8")).get("targets", {}) if (self.work / "state.json").exists() else {}
        except Exception:
            _st = {}
        for tag in list(self.target_order):
            al = (_st.get(tag) or {}).get("aligned")
            pre = f"{tag_base(tag)}_{fmt_time(al['time']).split('.')[0].replace(':', '-')}" if al and al.get("time") is not None else None
            tg = self.targets.get(tag) or {}
            def same_file(a, b):
                return bool(a and b) and (os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b)) or os.path.basename(a).lower() == os.path.basename(b).lower())

            def on_sheet(k):
                ck = self.clips[k]
                if ck["start"] is None or k in self.targets:
                    return False
                if k == pre or k.startswith((pre or "\0") + "_"):                                    # the sheet adds _MMmSSs to a video's tag
                    return True
                if not al:
                    return False
                if tg.get("medium") == "Video" and tg.get("start_off") is not None and tg.get("end_off") is not None:
                    # a video is recognised by its frames (they never change when the start or end time does): same file, same first and last frame
                    return (ck["medium"] == "Video" and (ck["operator"] or "").strip().lower() == (tg.get("operator") or "").strip().lower()
                            and ck["start_off"] is not None and ck["end_off"] is not None and same_file(tg.get("path"), ck.get("path"))
                            and abs(ck["start_off"] - tg["start_off"]) < 0.01 and abs(ck["end_off"] - tg["end_off"]) < 0.01)
                return ((ck["operator"] or "").strip().lower() == (tg.get("operator") or "").strip().lower()      # a photo: same operator, same start
                        and ck["medium"] == tg.get("medium") and abs(ck["start"] - al["time"]) < 1.0)
            if al and al.get("time") is not None and any(on_sheet(k) for k in self.clips):
                self.superseded.append(tag); self.u_dups.append(self.u_rows[tag]) if tag not in self.imp_only else None; self.target_order.remove(tag); self.targets.pop(tag, None)
        self.rtargets = {}
        for tag in self.clip_order:
            c = self.clips[tag]
            if c["start"] is None or tag in self.targets:
                continue
            self.rtargets[tag] = dict(tag=tag, operator=c["operator"], medium=c["medium"], unc_raw=c["unc_raw"], unc=c["unc"],
                                      path=c["path"], exists=c["exists"], opkey=c["opkey"], n0=c["n0"], n1=c["n1"],
                                      lat=c["lat"], lon=c["lon"], d4=c["d4"], d16=c["d16"], faces=c["faces"], place=c["place"], src=c["src"],
                                      start_off=c["start_off"], end_off=c["end_off"], vfps=c["fps"], marks=[],
                                      stated_time="", import_set="")
        _ip = self.work / "imported_rows.json"
        try:
            _added = {r.get("Reference") for r in json.loads(_ip.read_text(encoding="utf-8"))} if _ip.exists() else set()
        except Exception:
            _added = set()
        for tag, t in self.targets.items():
            t["added"] = tag in _added                    # made by this tool: its own thumbnail is the right one (a sheet thumbnail under the same tag may be another photo)
        self.compute_order()
        self.compute_missing()
        for tg_, rt_ in self.rtargets.items():
            rt_["ord"] = self.clips[tg_]["ord"]
            rt_["ord_file"] = self.clips[tg_].get("ord_file")
        self.sync_revised()

    def compute_missing(self):
        """Which of the usual inputs each clip lacks: location, lat/lon, source, operator (Unknown), assigned by, local backup, and for videos frames / fps."""
        for d in (self.targets, self.clips):
            for t in d.values():
                m = []
                if not (t.get("place") or "").strip(): m.append("place")
                if t.get("lat") is None or t.get("lon") is None: m.append("latlon")
                if not (t.get("src") or "").strip(): m.append("source")
                op = (t.get("operator") or "").strip()
                if not op or op.lower().startswith("unknown"): m.append("unknown")
                if not (t.get("by") or "").strip(): m.append("by")
                if not (t.get("raw_path") or "").strip(): m.append("backup")
                if t.get("medium") == "Video":
                    if t.get("start_off") is None or t.get("end_off") is None: m.append("frames")
                    if not (t.get("vfps") or t.get("fps")): m.append("fps")
                t["missing"] = m
        for tag, rt in self.rtargets.items():
            rt["missing"] = (self.clips.get(tag) or {}).get("missing", [])

    def compute_order(self):
        """Where each clip stands in its operator's series. Tag numbers give the first order; but clips cut from the same source file are put
        in the order of their frames (Start Frame) within the places those clips already occupy: the frames are what really happened first."""
        groups = {}
        for seq, x in enumerate(list(self.clips.values()) + list(self.targets.values())):
            x["ord"] = None
            if x.get("opkey") is not None and x.get("n0") is not None:
                groups.setdefault(x["opkey"], []).append((x["n0"], x["n1"] if x["n1"] is not None else x["n0"], seq, x))
        for items in groups.values():
            items.sort(key=lambda q: q[:3])
            order = [q[3] for q in items]
            files = {}
            for i, x in enumerate(order):
                nm = os.path.basename((x.get("path") or x.get("raw_path") or "").replace("\\", "/")).lower()
                x["ord_file"] = nm
                if nm and x.get("start_off") is not None:
                    files.setdefault(nm, []).append(i)       # by file name: the sheet may spell the folder differently
            for slots in files.values():
                members = sorted((order[i] for i in slots), key=lambda x: x["start_off"])
                for i, x in zip(slots, members):
                    order[i] = x
            for rank, x in enumerate(order):
                x["ord"] = rank

    def sync_revised(self):
        """A clip revised here and then updated in the aligned sheet needs no revision any more: its sheet start is the new alignment."""
        st = getattr(self, "state", None)
        if not st:
            return
        for tag in self.rtargets:
            ts = st["targets"].get(tag) or {}
            al, c = ts.get("aligned"), self.clips.get(tag)
            if al and c and c["start"] is not None and abs(c["start"] - al["time"]) < 0.5 and not ts.get("frames") and not ts.get("range"):
                ts.pop("aligned", None); ts.pop("unlocked", None)

    # ---- state
    def load_state(self):
        self.state_path = self.work / "state.json"
        self.state = {"targets": {}, "settings": {}}
        if self.state_path.exists():
            try:
                self.state = json.loads(self.state_path.read_text(encoding="utf-8"))
            except Exception as e:
                print("WARNING: could not read state.json:", e)
        s = self.state.setdefault("settings", {})
        s.setdefault("window_in", self.cfg["window_in"])
        s.setdefault("window_out", self.cfg["window_out"])
        s.setdefault("assigned_by", self.cfg.get("assigned_by", ""))
        self.state.setdefault("targets", {})

    def save_state(self, action, tag, before, after):
        with LOCK:
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.state, indent=1), encoding="utf-8")
            os.replace(tmp, self.state_path)
            self._rotate_log()
            with open(self.work / "changes.log.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(dict(ts=datetime.datetime.now().isoformat(timespec="seconds"),
                                        action=action, tag=tag, before=before, after=after)) + "\n")
            self.schedule_export()

    def _rotate_log(self):
        """Keep changes.log.jsonl small: past log_max_mb (default 2) it becomes changes.log.1.jsonl.gz, older ones shift up, and
        only the newest log_keep (default 5) archives are kept."""
        cur = self.work / "changes.log.jsonl"
        try:
            if not cur.exists() or cur.stat().st_size < float(self.cfg.get("log_max_mb", 2)) * 1024 * 1024:
                return
            import gzip
            keep = max(1, int(self.cfg.get("log_keep", 5)))
            arc = lambda n: self.work / f"changes.log.{n}.jsonl.gz"
            if arc(keep).exists():
                arc(keep).unlink()
            for n in range(keep - 1, 0, -1):
                if arc(n).exists():
                    os.replace(arc(n), arc(n + 1))
            with open(cur, "rb") as src, gzip.open(arc(1), "wb") as dst:
                shutil.copyfileobj(src, dst)
            cur.write_text("", encoding="utf-8")
        except Exception as e:  # noqa
            print("WARNING: could not rotate the change log:", e)

    def tstate(self, tag):
        return self.state["targets"].setdefault(tag, {})

    def _load_reasons(self):
        for p in (self.root / "reasons.json", APP / "reasons.json"):   # project folder first, then program folder
            if p.exists():
                try:
                    return json.loads(p.read_text(encoding="utf-8"))
                except Exception as e:
                    print("WARNING: bad reasons.json:", e)
        return []

    # ---- propagation + views
    def _batch(self, tag):
        """Series order is only compared inside one batch: the aligned sheet, the unaligned sheet, and each upload made in this tool are separate batches
        (a later upload of an operator's photos may well have been taken before the ones already on a sheet)."""
        t = self.targets.get(tag)
        if t is None:
            return "A"
        return ("L", t.get("import_set") or "") if t.get("added") else "U"

    def _sources(self):
        """(operator key, batch) -> [(n0, n1, time, tag)] of everything with a trustworthy time."""
        src = {}
        for c in self.clips.values():
            if c["opkey"] is None or c["start"] is None:
                continue
            if (self.state["targets"].get(c["tag"]) or {}).get("aligned"):
                continue                             # revised in this tool: the new time is added below
            u = c["unc"]
            if u["kind"] in ("none", "precise", "unparsed"):
                t = c["start"]                       # treated as the true start time
            elif u["kind"] in ("between", "after") and u["lo"] is not None:
                t = u["lo"]                          # conservative: earliest it could be
            else:
                continue
            src.setdefault((c["opkey"], "A"), []).append((c["ord"], c["ord"], t, c["tag"]))
            # upper bound for the clips BEFORE this one: when it starts, at the latest (a range counts by its end, an open "after" gives none)
            th = c["start"] if u["kind"] in ("none", "precise", "unparsed") else u["hi"]
            if th is not None:
                src.setdefault((c["opkey"], "A", "hi"), []).append((c["ord"], c["ord"], th, c["tag"]))
        for tag, ts in self.state["targets"].items():
            al = ts.get("aligned")
            tg = self.targets.get(tag) or self.rtargets.get(tag)
            if al and al.get("bound"):
                continue                                  # only bounded by its neighbours: it tells the others nothing new
            if al and tg and tg["opkey"] is not None:
                bt = self._batch(tag)
                src.setdefault((tg["opkey"], bt), []).append((tg["ord"], tg["ord"], al["time"], tag))
                src.setdefault((tg["opkey"], bt, "hi"), []).append((tg["ord"], tg["ord"], al["time"], tag))      # an aligned clip starts at its time: every earlier clip must start before it
        return src

    def target_views(self):
        src = self._sources()
        out = []
        for tag in self.target_order:
            out.append(self.target_view(tag, src))
        for tag in self.rtargets:
            out.append(self.aligned_view(tag))
        return out

    _exif_cache = {}

    def _sheet_exif(self, tag):
        """EXIF time of a clip on the aligned sheet: from its alignment notes if they say so, else read from the photo file."""
        if tag in self._exif_cache:
            return self._exif_cache[tag]
        t = self.rtargets[tag]
        m = re.search(r"EXIF time of (\d\d:\d\d:\d\d)", self.clips[tag].get("notes") or "")
        val = m.group(1) if m else ""
        if not val and t["medium"] != "Video" and t["exists"] and importer.HAVE_PIL:
            val = importer.read_exif(t["path"]).get("time") or ""
        self._exif_cache[tag] = val
        return val

    def aligned_view(self, tag):
        v = self._aligned_view(tag)
        return v

    def _aligned_view(self, tag):
        """A clip that is already on the aligned sheet, in the same shape as a target view. Read-only until unlocked."""
        t, c = self.rtargets[tag], self.clips[tag]
        ts = self.state["targets"].get(tag, {})
        rev = ts.get("aligned")
        m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*s?\s*", c["unc_raw"] or "")
        unc0 = float(m.group(1)) if m else 0.0
        sheet = dict(time=c["start"], unc=unc0, refs=[], notes=c.get("notes") or "", date="", by="")
        al = rev or sheet
        return dict(tag=tag, operator=t["operator"], medium=t["medium"], status="aligned", sheet="aligned",
                    readonly=not ts.get("unlocked"), revised=bool(rev), sheet_aligned=sheet,
                    orig_unc=t["unc_raw"], unc=t["unc_raw"], kind="none", lo=None, hi=None,
                    prop_lo=None, prop_from=None, ignore_prop=False,
                    lat=t["lat"], lon=t["lon"], d4=t["d4"], d16=t["d16"], faces=t["faces"],
                    eff_lo=al["time"] - al["unc"], eff_hi=al["time"] + al["unc"], conflict=False,
                    bracket=None, aligned=al, exists=t["exists"], path=t["path"], n0=t["n0"], ord=t.get("ord"), ord_file=t.get("ord_file"), added=t.get("added", False), missing=t.get("missing", []), place=t.get("place", ""), src=t.get("src", ""), opkey=t["opkey"],
                    ext=os.path.splitext(t["path"] or "")[1].lower(), start_off=t.get("start_off"), end_off=t.get("end_off"),
                    vfps=t.get("vfps"), marks=[_norm_mark(m) for m in (self.state["targets"].get(tag) or {}).get("marks", [])], exif_time=self._sheet_exif(tag), stated_time="", import_set="",
                    waypoints=self.waypoints_of(tag), by=(rev or {}).get("by") or c.get("by") or "")

    def target_view(self, tag, src=None):
        v = self._target_view(tag, src)
        return v

    def _target_view(self, tag, src=None):
        if tag in self.rtargets:
            return self._aligned_view(tag)
        src = src if src is not None else self._sources()
        t = self.targets[tag]
        ts = self.state["targets"].get(tag, {})
        orig = t["unc"]
        lo, hi, kind, centre = orig["lo"], orig["hi"], orig["kind"], orig.get("centre")
        br = ts.get("bracket")
        if br:
            lo, hi, kind, centre = br.get("lo"), br.get("hi"), br["kind"], br.get("centre")
        cur_str = fmt_unc(kind, lo, hi, centre) if kind in ("between", "after", "before", "around") else t["unc_raw"]
        # chronological propagation
        plo, pfrom, lows = None, None, []
        if t["opkey"] is not None and t.get("ord") is not None:
            for (a, b, tm, stag) in src.get((t["opkey"], self._batch(tag)), []):
                if stag != tag and b is not None and b < t["ord"]:
                    lows.append((tm, stag))
                    if plo is None or tm > plo:
                        plo, pfrom = tm, stag
        phi, pto, highs = None, None, []
        if t["opkey"] is not None and t.get("ord") is not None:
            for (a, b, tm, stag) in src.get((t["opkey"], self._batch(tag), "hi"), []):
                if stag != tag and a is not None and a > t["ord"]:
                    highs.append((tm, stag))
                    if phi is None or tm < phi:
                        phi, pto = tm, stag
        ignored = bool(ts.get("ignore_prop"))
        elo, ehi = lo, hi
        if plo is not None and not ignored and (elo is None or plo > elo):
            elo = plo
        if phi is not None and not ignored and (ehi is None or phi < ehi):
            ehi = phi
        eff_st, clash, clash_from = None, False, []
        if br and not ignored and (plo is not None or phi is not None):
            # a time block set by hand beats the broad uncertainty it was set after. The clips either side narrow it, each bound on its own:
            # a bound that would leave nothing of the block is dropped (and named), the other still applies.
            INF = float("inf")
            segs = [[a, b] for a, b in ((br.get("events") or {}).get("stretches") or [])] or [[lo if lo is not None else -INF, hi if hi is not None else INF]]
            kept = []
            for a, b in segs:
                a2 = a
                for tm, stag in sorted(lows, reverse=True):          # latest earlier clip first; one that would push the start past the block is dropped
                    if tm < b:
                        a2 = max(a, tm)
                        break
                for tm, stag in lows:
                    if tm >= b and stag not in clash_from:
                        clash_from.append(stag)
                b2 = b
                for tm, stag in sorted(highs):                       # earliest later clip first; one that would end the block before it starts is dropped
                    if tm > a2:
                        b2 = min(b, tm)
                        break
                for tm, stag in highs:
                    if tm <= a2 and stag not in clash_from:
                        clash_from.append(stag)
                if b2 > a2:
                    kept.append([a2, b2])
            clash = bool(clash_from)
            if kept:
                eff_st = [[a if a > -INF else None, b if b < INF else None] for a, b in kept]      # JSON has no infinity
                elo = kept[0][0] if kept[0][0] > -INF else None
                ehi = kept[-1][1] if kept[-1][1] < INF else None
            else:
                elo, ehi = lo, hi
        elif br and ignored:
            elo, ehi = lo, hi
        al = ts.get("aligned")
        if al:
            elo, ehi = al["time"] - al["unc"], al["time"] + al["unc"]
        status = "aligned" if al else ("bracketed" if br else "unaligned")
        return dict(tag=tag, operator=t["operator"], medium=t["medium"], status=status,
                    orig_unc=t["unc_raw"], unc=cur_str, kind=kind, lo=lo, hi=hi,
                    prop_lo=plo, prop_from=pfrom, prop_hi=phi, prop_to=pto, ignore_prop=ignored,
                    lat=t["lat"], lon=t["lon"], d4=t["d4"], d16=t["d16"], faces=t["faces"],
                    eff_lo=elo, eff_hi=ehi, eff_stretches=eff_st, prop_clash=clash, prop_clash_from=clash_from,
                    conflict=(elo is not None and ehi is not None and elo > ehi),
                    bracket=br, aligned=al, exists=t["exists"], path=t["path"], n0=t["n0"], ord=t.get("ord"), ord_file=t.get("ord_file"), added=t.get("added", False), missing=t.get("missing", []), place=t.get("place", ""), src=t.get("src", ""), opkey=t["opkey"],
                    ext=os.path.splitext(t["path"] or "")[1].lower(), start_off=t.get("start_off"), end_off=t.get("end_off"), vfps=t.get("vfps"), marks=[_norm_mark(m) for m in ts.get("marks", t.get("marks", []))],
                    exif_time=t.get("exif_time", ""), stated_time=t.get("stated_time", ""), import_set=t.get("import_set", ""), batch=json.dumps(self._batch(tag)),
                    waypoints=self.waypoints_of(tag), by=(al or {}).get("by") or t.get("by") or "")

    # ---- re-importing into the sheet: where every clip will sit, and notes that point at other clips
    def final_layout(self, views):
        """Simulates the master aligned sheet once every new / revised clip has been added.
        Returns (rows, mode): rows = [(tag as it will read in the sheet, start seconds or None, kind)] in sheet order (the first entry is row 2),
        kind = old / revised / new / blank. Blank sheet rows keep their place. If the sheet is not in chronological order (or aligned_sort is "none")
        new rows simply go at the end and nothing moves."""
        revised = {t: (self.state["targets"].get(t) or {}).get("aligned") for t in self.rtargets}
        revised = {t: al for t, al in revised.items() if al}
        by_row = {n: t for t, n in self.a_rownum.items()}
        rows = []
        for n in range(2, self.a_nrows + 1):
            t = by_row.get(n)
            if t is None:
                rows.append((None, None, "blank")); continue
            if t in revised:
                continue                                          # the revised row is moved to its new place below
            rows.append((t, self.clips[t]["start"], "old"))
        starts = [r[1] for r in rows if r[2] == "old"]
        chrono = self.cfg.get("aligned_sort", "start") == "start" and None not in starts and all(a <= b for a, b in zip(starts, starts[1:]))
        adds = []
        for t, al in revised.items():
            adds.append((self.new_ref(t, al["time"]), al["time"], "revised"))
        for t in self.target_order:
            al = views[t]["aligned"]
            if al:
                adds.append((self.new_ref(t, al["time"]), al["time"], "new"))
        adds.sort(key=lambda x: (x[1], x[0]))
        for a in adds:
            if not chrono:
                rows.append(a); continue
            pos = 0
            for i, r in enumerate(rows):
                if r[2] != "blank" and r[1] <= a[1]:
                    pos = i + 1                                   # after the last row that starts at or before this one
            rows.insert(pos, a)
        return rows, ("chronological" if chrono else "appended at the end")

    @staticmethod
    def col_letter(i):
        s = ""
        i += 1
        while i:
            i, r = divmod(i - 1, 26)
            s = chr(65 + r) + s
        return s

    def new_ref(self, tag, tm):
        """The tag the sheet will show for an aligned clip: Operator-NNN_HH-MM-SS, and for a video _MMmSSs (its length) after that."""
        return f"{tag_base(tag)}_{fmt_time(tm).split('.')[0].replace(':', '-')}" + self.dur_suffix(tag)

    def dur_suffix(self, tag):
        t = self.targets.get(tag) or self.rtargets.get(tag)
        if not t or t.get("medium") != "Video":
            return ""
        d = None
        if tag in self.rtargets:
            c = self.clips.get(tag)
            if c and c.get("end") is not None and c.get("start") is not None:
                d = c["end"] - c["start"]
        elif t.get("start_off") is not None and t.get("end_off") is not None:
            d = t["end_off"] - t["start_off"] + (1 / t["vfps"] if t.get("vfps") else 0)
        if d is None:
            return ""
        n = int(round(d))
        return f"_{n // 60:02d}m{n % 60:02d}s"

    def sheet_notes(self, rows, texts):
        """texts: {key: note text}. Returns ({key: note as the sheet cell should read}, {placeholder: (tag, row)}, {placeholder: [keys that use it]}).
        Any clip tag in a note becomes $TAG$ and the note becomes a formula string, so that a find-and-replace of $TAG$ by "&K57&" in the sheet
        turns it into a live cell reference."""
        full = {}
        for i, (tag, _, kind) in enumerate(rows):
            if tag:
                full[tag] = i + 2
        names = {}
        for tag in full:
            names[tag] = tag
            base = tag_base(tag)
            names.setdefault(re.sub(r"_\d+m\d\ds$", "", tag), tag)       # ... or without its _MMmSSs part
            names.setdefault(base, tag)                          # a note may name a clip without its _HH-MM-SS part
        pat = re.compile(r"(?<![A-Za-z0-9_-])(" + "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True)) + r")(?![A-Za-z0-9-])") if names else None
        out, used, users = {}, {}, {}
        for key, txt in texts.items():
            if not txt or pat is None:
                out[key] = txt; continue
            hit = []
            def sub(m, key=key, hit=hit):
                ph = m.group(1)
                tag = names[ph]
                if tag == key:
                    return ph                                    # a note never points at its own row
                hit.append(ph); used[ph] = (tag, full[tag]); users.setdefault(ph, []).append(key)
                return "$" + ph + "$"
            body = pat.sub(sub, txt)
            out[key] = '="' + body.replace('"', '""') + '"' if hit else txt
        return out, used, users

    # ---- export
    # ---- exports: written in the background a moment after the last change, and atomically (never a half-written file)
    def _wopen(self, name):
        import contextlib

        @contextlib.contextmanager
        def cm():
            dst = self.work / name
            tmp = dst.with_suffix(".csv.tmp")
            with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
                yield f
            os.replace(tmp, dst)
        return cm()

    def schedule_export(self, delay=0.8):
        """Several quick changes (marks, nudges, a batch) cost one export, not one each."""
        with LOCK:
            t = getattr(self, "_exp_timer", None)
            if t:
                t.cancel()
            self._exp_timer = threading.Timer(delay, self.flush_export)
            self._exp_timer.daemon = True
            self._exp_timer.start()

    def flush_export(self):
        with LOCK:
            t = getattr(self, "_exp_timer", None)
            if t:
                t.cancel()
                self._exp_timer = None
            try:
                self.export_csvs()
            except Exception as e:  # noqa
                print("WARNING: could not write the export files:", e)

    def export_csvs(self):
        views = {v["tag"]: v for v in self.target_views()}
        s = self.state["settings"]
        self.sync_thumbs(views)
        today = datetime.date.today().isoformat()
        layout, layout_mode = self.final_layout(views)
        texts = {}
        for tag in self.target_order:
            al = views[tag]["aligned"]
            if al:
                texts[self.new_ref(tag, al["time"])] = al.get("notes", "")
        for tag in self.rtargets:
            al = (self.state["targets"].get(tag) or {}).get("aligned")
            if al:
                texts[self.new_ref(tag, al["time"])] = al.get("notes", "")
        notes_out, used, users = self.sheet_notes(layout, texts)
        final_row = {t: i + 2 for i, (t, _st, _kind) in enumerate(layout)}        # reference -> row it ends up in once everything is in the sheet
        ncol = len(self.u_header)
        iu, inotes = self.u_ix["Uncertainty"], self.u_ix["Alignment Notes"]
        # clips that came from the unaligned sheet and have been aligned here: the rows to delete from it (once the new rows are in the aligned sheet)
        ip_ = self.work / "imported_rows.json"
        added = {r.get("Reference") for r in json.loads(ip_.read_text(encoding="utf-8"))} if ip_.exists() else set()
        keep = [i for i, n in enumerate(self.u_header) if i < self.u_nbase and n]
        with self._wopen("unaligned_rows_to_remove.csv") as f:
            w = csv.writer(f)
            w.writerow([self.u_header[i] for i in keep])
            for tag in self.target_order:
                if tag in added or not views[tag]["aligned"]:
                    continue
                r = list(self.u_rows[tag]) + [""] * (ncol - len(self.u_rows[tag]))
                w.writerow([r[i] for i in keep])
            for ur in [*self.u_dups, *self.u_removed]:                      # rows whose clip is already on the aligned sheet, and rows deleted here with Remove: all still on the unaligned sheet until you delete them there
                r = list(ur) + [""] * (ncol - len(ur))
                w.writerow([r[i] for i in keep])
        with self._wopen("new_unaligned_rows.csv") as f:
            w = csv.writer(f)
            w.writerow([self.u_header[i] for i in keep])
            for tag in self.target_order:
                v = views[tag]
                if tag not in added or v["aligned"]:
                    continue
                r = list(self.u_rows[tag]) + [""] * (ncol - len(self.u_rows[tag]))
                if v["bracket"]:
                    r[iu] = v["unc"]
                if "waypoints" in (self.state["targets"].get(tag) or {}) and "Waypoints" in self.u_ix:
                    r[self.u_ix["Waypoints"]] = fmt_waypoints(v["waypoints"])
                if "Candidate Alignment Marks" in self.u_ix and v.get("marks") and self.u_ix["Candidate Alignment Marks"] < self.u_nbase:
                    r[self.u_ix["Candidate Alignment Marks"]] = _fmt_marks(v["marks"])
                w.writerow([r[i] for i in keep])
        # aligned-sheet layout, ready to paste into the master sheet. Uncertainty goes where the sheet keeps it, among the other columns.
        out_cols = list(SHEET_FILL)
        if "Uncertainty" in self.a_ix:
            k = next((j for j, n in enumerate(out_cols) if n in self.a_ix and self.a_ix[n] > self.a_ix["Uncertainty"]), len(out_cols))
            out_cols.insert(k, "Uncertainty")

        if "Waypoints" in self.a_ix:                  # the path goes where the sheet keeps it
            k = next((j for j, n in enumerate(out_cols) if n in self.a_ix and self.a_ix[n] > self.a_ix["Waypoints"]), len(out_cols))
            out_cols.insert(k, "Waypoints")

        def unc_text(al):
            b = al.get("bound")
            if b and b.get("lo") is not None and b.get("hi") is not None:      # bound-only alignment: not a point, a range
                return f"between {fmt_time(b['lo']).split('.')[0]} and {fmt_time(b['hi']).split('.')[0]}"
            return unc_s(al['unc'])
        with self._wopen("newly_aligned.csv") as f:
            w = csv.writer(f)
            w.writerow(out_cols)
            blanks_u = [i for i, n in enumerate(self.u_header) if not n]
            for tag in self.target_order:
                v = views[tag]
                al = v["aligned"]
                if not al:
                    continue
                ur = self.u_rows[tag]
                ur = list(ur) + [""] * (ncol - len(ur))
                row = [""] * len(self.a_header)
                bi = 0
                for i, n in enumerate(self.a_header):
                    if n and n in self.u_ix and n not in ("Uncertainty", "Alignment Notes", "Reference"):
                        row[i] = ur[self.u_ix[n]]
                    elif not n and bi < len(blanks_u):
                        row[i] = ur[blanks_u[bi]]
                        bi += 1
                tm = al["time"]
                setv = lambda name, val: row.__setitem__(self.a_ix[name], val) if name in self.a_ix else None
                setv("Start", fmt_ms(tm))
                tg = self.targets[tag]
                if tg["medium"] == "Video" and tg.get("start_off") is not None and tg.get("end_off") is not None:
                    setv("End", fmt_ms(tm + (tg["end_off"] - tg["start_off"]) + (1 / tg["vfps"] if tg.get("vfps") else 0)))
                setv("Start (60 FPS)", fmt_tc60(tm))
                setv("Uncertainty", unc_text(al))
                if "waypoints" in (self.state["targets"].get(tag) or {}):
                    setv("Waypoints", fmt_waypoints(v["waypoints"]))
                setv("Reference", self.new_ref(tag, tm))
                setv("Alignment Notes", notes_out.get(self.new_ref(tag, tm), al.get("notes", "")))
                setv("Date Assigned", al.get("date", today))
                setv("Assigned By", al.get("by", s.get("assigned_by", "")))
                w.writerow([row[self.a_ix[n]] if n in self.a_ix else "" for n in out_cols])
        # clips that were already on the aligned sheet and have been unlocked + changed: the ORIGINAL aligned row with the new values,
        # to overwrite that row in the master sheet (never appended, or the clip would appear twice)
        with self._wopen("revised_aligned_rows.csv") as f:
            w = csv.writer(f)
            w.writerow(["Operator (find the row by this)", "Start on sheet (find the row by this)", "Reference on sheet (find the row by this)"] + out_cols)
            for tag in self.rtargets:
                al = (self.state["targets"].get(tag) or {}).get("aligned")
                fr = (self.state["targets"].get(tag) or {}).get("frames")
                if not al and not fr and not (self.state["targets"].get(tag) or {}).get("edit") and "waypoints" not in (self.state["targets"].get(tag) or {}):
                    continue
                c = self.clips[tag]
                keep_unc = not al
                if not al:                                                  # only the in/out was filled in: keep the sheet's own alignment
                    al = dict(time=c["start"], unc=0, notes=c.get("notes") or "", date=(self.a_rows[tag][self.a_ix["Date Assigned"]] if "Date Assigned" in self.a_ix and self.a_ix["Date Assigned"] < len(self.a_rows[tag]) else today), by=c.get("by") or "")
                row = list(self.a_rows[tag]) + [""] * (len(self.a_header) - len(self.a_rows[tag]))
                tm = al["time"]
                def setv(name, val, row=row):
                    if name in self.a_ix:
                        row[self.a_ix[name]] = val
                setv("Start", fmt_ms(tm))
                if c.get("end") is not None and c.get("start") is not None:
                    setv("End", fmt_ms(c["end"] + (tm - c["start"])))
                setv("Start (60 FPS)", fmt_tc60(tm))
                if "waypoints" in (self.state["targets"].get(tag) or {}):
                    setv("Waypoints", fmt_waypoints(self.state["targets"][tag]["waypoints"]))
                if not keep_unc:
                    setv("Uncertainty", unc_text(al))
                rg = (self.state["targets"].get(tag) or {}).get("range")
                if rg and rg.get("end_frame") is not None:
                    setv("End Frame", str(rg["end_frame"]))                       # cut shorter here
                if fr:                                                         # in/out chosen here for a row that had none
                    setv("Start Frame", str(fr["start_frame"])); setv("End Frame", str(fr["end_frame"])); setv("FPS", f"{fr['fps']:g}")
                setv("Reference", self.new_ref(tag, tm))
                setv("Alignment Notes", notes_out.get(self.new_ref(tag, tm), al.get("notes", "")))
                setv("Date Assigned", al.get("date", today))
                setv("Assigned By", al.get("by", s.get("assigned_by", "")))
                nr = self.new_ref(tag, tm)
                w.writerow([c["operator"], fmt_ms(c["start"]), tag]            # the row numbers are deliberately not given: look the clip up in the sheet yourself
                           + [row[self.a_ix[n]] if n in self.a_ix else "" for n in out_cols])
        # find-and-replace list: notes contain $TAG$ placeholders; each is replaced by the tag text itself. The other columns are only there to find the right entry.
        span = {}
        for t, ts in self.state["targets"].items():
            al_ = ts.get("aligned")
            if not al_ or not (t in self.targets or t in self.rtargets):
                continue
            tm, c, tg = al_["time"], self.clips.get(t), self.targets.get(t)
            if c and c.get("start") is not None and c.get("end") is not None:
                end = c["end"] + (tm - c["start"])
            elif tg and tg["medium"] == "Video" and tg.get("start_off") is not None and tg.get("end_off") is not None:
                end = tm + (tg["end_off"] - tg["start_off"]) + (1 / tg["vfps"] if tg.get("vfps") else 0)
            else:
                end = None
            span[self.new_ref(t, tm)] = (tm, end)
        for t, c in self.clips.items():                                      # clips already on the sheet, named in notes
            if c.get("start") is not None:
                span.setdefault(t, (c["start"], c.get("end")))
        with self._wopen("sheet_replacements.csv") as f:
            w = csv.writer(f)
            w.writerow(["Find", "Replace with", "Operator", "Start", "End", "Length"])
            for ph in sorted(used, key=lambda k: (used[k][1], k)):
                tag = used[ph][0]
                st, en = span.get(tag, (None, None))
                oc = self.clips.get(tag) or self.targets.get(tag) or {}
                w.writerow(["$" + ph + "$", tag, oc.get("operator", ""), fmt_ms(st) if st is not None else "",
                            fmt_ms(en) if en is not None else "", f"{en - st:.2f}s" if en is not None and st is not None else ""])
        for old in ("sheet_row_plan.csv", "unaligned_working.csv"):          # no longer produced
            try: (self.work / old).unlink()
            except OSError: pass

    RESULT_FILES = [
        ("newly_aligned.csv", "New rows for the aligned sheet: only the columns you fill in, in sheet order."),
        ("revised_aligned_rows.csv", "Clips already on the aligned sheet that you changed. Find each in the sheet by its operator, start time and reference, then overwrite that row (never add it)."),
        ("new_unaligned_rows.csv", "Clips you added (photos or cut videos) that are still not aligned: new rows for the UNALIGNED sheet, in its own columns."),
        ("unaligned_rows_to_remove.csv", "Rows to delete from the UNALIGNED sheet: clips you have aligned, and clips you removed here."),
        ("sheet_replacements.csv", "Find and replace list: turns each $TAG$ in the notes into the clip's tag. Operator, start, end and length help you check it is the right entry."),
    ]

    def result_files(self):
        self.flush_export()
        out = []
        for name, why in self.RESULT_FILES:
            f = self.work / name
            if f.exists():
                try:
                    n = max(0, sum(1 for _ in open(f, encoding="utf-8-sig", errors="replace")) - 1)
                except OSError:
                    n = None
                st = f.stat()
                out.append(dict(name=name, why=why, rows=n, size=st.st_size, modified=datetime.datetime.fromtimestamp(st.st_mtime).isoformat(sep=" ", timespec="seconds")))
        return dict(folder=str(self.work.resolve()), files=out)

    def open_result(self, name=None):
        """Open the results folder (or one result file) in the operating system's own file manager / default program."""
        target = self.work.resolve()
        if name:
            if name not in {n for n, _ in self.RESULT_FILES}:
                raise ValueError("Not a results file")
            target = target / name
            if not target.exists():
                raise ValueError(name + " has not been written yet")
        try:
            if sys.platform.startswith("win"):
                os.startfile(str(target))                                   # noqa
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(target)])
            else:
                subprocess.Popen(["xdg-open", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return dict(ok=True, path=str(target))
        except Exception as e:  # noqa
            return dict(ok=False, path=str(target), error=str(e))

    # ---- api actions
    def set_bracket(self, tag, kind, lo, hi, events=None):
        with LOCK:
            ts = self.tstate(tag)
            before = ts.get("bracket")
            lo = parse_time(lo) if isinstance(lo, str) else lo
            hi = parse_time(hi) if isinstance(hi, str) else hi
            br = dict(kind=kind, lo=lo, hi=hi)
            if kind == "around":
                c = lo if lo is not None else hi
                r = float(self.cfg.get("around_radius_s", 30))
                br = dict(kind=kind, lo=c - r, hi=c + r, centre=c)
            if kind == "after":
                br["hi"] = None
            if kind == "before":
                br["lo"] = None
            if events:
                br["events"] = events                      # the answers this bracket was derived from
            ts["bracket"] = br
            self.save_state("bracket", tag, before, br)

    def set_bracket_many(self, tags, kind, lo, hi, events=None):
        with LOCK:
            lo = parse_time(lo) if isinstance(lo, str) else lo
            hi = parse_time(hi) if isinstance(hi, str) else hi
            for tag in tags:
                if tag not in self.targets:
                    continue
                br = dict(kind=kind, lo=lo, hi=hi)
                if kind == "around":
                    c = lo if lo is not None else hi
                    r = float(self.cfg.get("around_radius_s", 30))
                    br = dict(kind=kind, lo=c - r, hi=c + r, centre=c)
                if kind == "after":
                    br["hi"] = None
                if kind == "before":
                    br["lo"] = None
                if events:
                    br["events"] = events
                self.tstate(tag)["bracket"] = br
            self.save_state("bracket-batch", ",".join(tags[:3]) + ("..." if len(tags) > 3 else ""), None, dict(count=len(tags), kind=kind))

    def clear_bracket(self, tag):
        with LOCK:
            ts = self.tstate(tag)
            before = ts.pop("bracket", None)
            self.save_state("clear_bracket", tag, before, None)

    def set_ignore(self, tag, ignore):
        with LOCK:
            ts = self.tstate(tag)
            before = ts.get("ignore_prop", False)
            ts["ignore_prop"] = bool(ignore)
            self.save_state("ignore_prop", tag, before, bool(ignore))

    def set_unlock(self, tag, on):
        with LOCK:
            if tag not in self.rtargets:
                raise ValueError("Only clips from the aligned sheet can be unlocked")
            ts = self.tstate(tag)
            before = bool(ts.get("unlocked"))
            ts["unlocked"] = bool(on)
            self.save_state("unlock" if on else "relock", tag, before, bool(on))

    def target_info(self, tag):
        """Everything known about a clip that the main window doesn't show: where the file is, its frames and fps, and the other cells of its sheet row."""
        if tag in self.targets:
            t, hdr, row, sheet = self.targets[tag], self.u_header, self.u_rows[tag], "unaligned sheet (targets)"
        elif tag in self.rtargets:
            t, hdr, row, sheet = self.rtargets[tag], self.a_header, self.a_rows[tag], "aligned sheet (read-only)"
        else:
            raise ValueError("Unknown clip " + tag)
        ts = self.state["targets"].get(tag, {})
        groups = []
        path = t["path"] or ""
        raw = ""
        for i, n in enumerate(hdr):
            if n == "Local Backup" and i < len(row):
                raw = row[i].strip()
        f = [("Sheet cell (Local Backup)", raw or "(empty)"), ("Resolved path", path or "(none)"), ("Found on disk", "yes" if t["exists"] else "NO - check media_root in config.json")]
        if t["exists"]:
            try:
                st = os.stat(path)
                f.append(("File size", f"{st.st_size / 1e6:.2f} MB"))
                f.append(("File modified", datetime.datetime.fromtimestamp(st.st_mtime).isoformat(sep=" ", timespec="seconds")))
            except OSError:
                pass
            if t["medium"] != "Video" and importer.HAVE_PIL:
                try:
                    from PIL import Image
                    with Image.open(path) as im:
                        f.append(("Pixels", f"{im.width} x {im.height} ({im.format})"))
                except Exception:
                    pass
        groups.append(("File", f))
        c = [("Medium", t["medium"] or "(empty)"), ("Operator", t["operator"] or "(empty)"), ("Tag", tag)]
        so, eo = t.get("start_off"), t.get("end_off")
        if t["medium"] == "Video":
            c.append(("Start frame (source)", fmt_tc60(so) + f"  ({so:.3f} s into the source file)" if so is not None else "(empty)"))
            c.append(("End frame (source)", fmt_tc60(eo) + f"  ({eo:.3f} s into the source file)" if eo is not None else "(empty)"))
            if so is not None and eo is not None:
                c.append(("Clip length", f"{eo - so:.3f} s"))
            c.append(("FPS", f"{t['vfps']:g}" if t.get("vfps") else "(empty)"))
        for k in ("exif_time", "stated_time", "import_set"):
            if t.get(k):
                c.append(({"exif_time": "EXIF time", "stated_time": "Operator stated time", "import_set": "Import set"}[k], t[k]))
        groups.append(("Clip", c))
        lc = []
        if t.get("lat") is not None and t.get("lon") is not None:
            lc.append(("Position", f"{t['lat']:.6f}, {t['lon']:.6f}"))
        if t.get("faces"):
            lc.append(("Faces seen", " ".join(t["faces"])))
        if t.get("d4") or t.get("d16"):
            lc.append(("Direction", f"{t.get('d4', '')} / {t.get('d16', '')}"))
        if lc:
            groups.append(("Location", lc))
        st_rows = []
        v = self.target_view(tag)
        st_rows.append(("Status", v["status"] + (" (read-only)" if v.get("readonly") else "")))
        st_rows.append(("Original uncertainty", t["unc_raw"] or "(empty)"))
        if v["bracket"]:
            st_rows.append(("Time block now", v["unc"]))
        if v["aligned"]:
            al = v["aligned"]
            st_rows.append(("Aligned to", f"{fmt_time(al['time']).split('.')[0]}, uncertainty {unc_s(al['unc'])}" + (f"  (revised from the sheet)" if v.get("revised") else "")))
            if al.get("refs"):
                st_rows.append(("References used", ", ".join(al["refs"])))
            if al.get("notes"):
                st_rows.append(("Alignment notes", al["notes"]))
            if al.get("match"):
                st_rows.append(("Match", f"source {fmt_tc60(al['match']['off'])} = {fmt_time(al['match']['time']).split('.')[0]}"))
            if al.get("date") or al.get("by"):
                st_rows.append(("Assigned", f"{al.get('date', '')} {al.get('by', '')}".strip()))
        if v.get("marks"):
            st_rows.append(("Candidate marks", str(len(v["marks"]))))
        groups.append(("In this tool", st_rows))
        cells = []
        seen = set()
        faces_done = False
        for i, n in enumerate(hdr):
            val = row[i].strip() if i < len(row) else ""
            if not val:
                continue
            if re.sub(r"[\s_]+", "", (n or "").lower()) not in _FILL_KEYS:
                continue                      # formula columns are not the person's to fill in
            if n in seen:
                n = f"{n} ({i + 1})"
            seen.add(n)
            cells.append((n, val))
        if t["medium"] == "Video":                         # the clip's frame range is always listed, even when the sheet cells are blank or in another form
            for nm, off in (("Start Frame", so), ("End Frame", eo)):
                if off is not None and nm not in seen:
                    cells.append((nm + " (from the clip)", fmt_tc60(off)))
        groups.append(("Sheet cells to fill in (" + sheet + ")", cells))
        return dict(tag=tag, sheet=sheet, groups=[dict(title=g, rows=r) for g, r in groups])

    def unlock_info(self, tag):
        """Everything the person should know before revising a clip that is already on the aligned sheet."""
        if tag not in self.rtargets:
            raise ValueError("Only clips from the aligned sheet can be unlocked")
        c, t = self.clips[tag], self.rtargets[tag]
        base = tag_base(tag)
        later = [x for x, v in self.targets.items() if t["opkey"] is not None and v["opkey"] == t["opkey"]
                 and v.get("ord") is not None and t.get("ord") is not None and v["ord"] > t["ord"] and not (self.state["targets"].get(x) or {}).get("aligned")]
        later_a = [x for x, v in self.rtargets.items() if x != tag and t["opkey"] is not None and v["opkey"] == t["opkey"]
                   and v.get("ord") is not None and t.get("ord") is not None and v["ord"] > t["ord"]]
        dep = []                                              # clips whose alignment notes cite this clip
        for x, r in self.a_rows.items():
            if x != tag and base in (self.clips[x].get("notes") or ""):
                dep.append(x)
        for x, ts in self.state["targets"].items():
            al = ts.get("aligned")
            if x != tag and al and (base in (al.get("notes") or "") or tag in (al.get("refs") or [])):
                dep.append(x)
        return dict(tag=tag, base=base, operator=t["operator"], sheet_time=fmt_time(c["start"]).split(".")[0], sheet_unc=c["unc_raw"],
                    later_unaligned=len(later), later_aligned=len(later_a), dependents=sorted(set(dep))[:30],
                    revised=bool((self.state["targets"].get(tag) or {}).get("aligned")),
                    out_file=str(self.work / "revised_aligned_rows.csv"))

    def set_aligned(self, tag, time_s, unc, refs, notes, match=None, bound=None):
        with LOCK:
            if tag in self.rtargets and not self.tstate(tag).get("unlocked"):
                raise ValueError(tag + " is on the aligned sheet and locked - unlock it first")
            ts = self.tstate(tag)
            before = ts.get("aligned")
            al = dict(time=float(time_s), unc=float(unc), refs=list(refs), notes=notes,
                      date=datetime.date.today().isoformat(), by=self.state["settings"].get("assigned_by", ""))
            if tag in self.rtargets:
                al["revises"] = dict(time=self.clips[tag]["start"], unc=self.clips[tag]["unc_raw"])
            if match:                                  # video: this clip frame (source seconds) sat at this master time
                al["match"] = dict(off=float(match["off"]), time=float(match["time"]))
            if bound:                                  # nothing to align by: only known to lie between two aligned clips of the set
                al["bound"] = dict(lo=float(bound["lo"]), hi=float(bound["hi"]), lo_tag=bound.get("lo_tag", ""), hi_tag=bound.get("hi_tag", ""))
            ts["aligned"] = al
            self.save_state("align", tag, before, al)

    def unalign(self, tag):
        with LOCK:
            ts = self.tstate(tag)
            before = ts.pop("aligned", None)
            self.save_state("unalign", tag, before, None)

    def set_settings(self, d):
        with LOCK:
            s = self.state["settings"]
            before = dict(s)
            for k in ("window_in", "window_out", "assigned_by"):
                if k in d:
                    s[k] = d[k]
            self.save_state("settings", "", before, dict(s))


    # ------------------------------------------------------------------ photo import
    @property
    def thumb_dir(self):
        d = Path(self.cfg.get("thumb_dir") or (self.root / "thumbs"))
        d.mkdir(parents=True, exist_ok=True)
        return d

    def used_numbers(self, prefix):
        """Every number taken for this tag prefix: clips of both sheets, hidden / removed rows that are still on the sheet, and photo files in media/."""
        rx = re.compile(re.escape(prefix) + r"-(\d+)(?![0-9])", re.I)
        names = [*self.clips, *self.targets, *self.rtargets, *(r[self.u_ix["Reference"]] for r in self.u_removed if self.u_ix.get("Reference", 10**6) < len(r))]
        media = self.import_dir
        if media.is_dir():
            names += [f.name for f in media.glob(glob_escape(prefix) + "-*")]
        out = set()
        for n in names:
            m = rx.match(n or "")
            if m:
                out.add(int(m.group(1)))
        return out

    def next_number(self, prefix):
        """Highest number already used for this operator prefix anywhere the tool can see, plus one."""
        return max(self.used_numbers(prefix), default=0) + 1

    def stage_file(self, sid, name, data):
        sid = re.sub(r"[^A-Za-z0-9]", "", sid)[:24]
        if not sid:
            raise ValueError("bad session id")
        d = self.work / "staging" / sid
        d.mkdir(parents=True, exist_ok=True)
        base = re.sub(r"[\\/:*?\"<>|]+", "_", Path(name).name) or "photo"
        p = d / base
        i = 1
        while p.exists():
            p = d / f"{Path(base).stem}_{i}{Path(base).suffix}"
            i += 1
        p.write_bytes(data)

    def native_pick(self, mode):
        """Opens the operating system's own file dialog on the machine running the tool (needs tkinter, which ships with Python on Windows).
        The chosen path travels back as UTF-8 bytes, so names with accents or symbols survive Windows' legacy console encoding."""
        exts = " ".join("*" + e for e in sorted(self.VIDEO_EXT))
        code = ("import sys\ntry:\n    import tkinter as tk\n    from tkinter import filedialog\n    r = tk.Tk(); r.withdraw()\nexcept Exception:\n    sys.exit(3)\n"
                "try:\n    r.attributes('-topmost', True)\nexcept Exception:\n    pass\n"
                f"p = filedialog.askopenfilename(parent=r, title='Choose a video', filetypes=[('Video files', '{exts}'), ('All files', '*.*')])\n"
                "try:\n    r.destroy()\nexcept Exception:\n    pass\n"
                "sys.stdout.buffer.write((p or '').encode('utf-8'))\nsys.stdout.buffer.flush()\n")
        kw = dict(creationflags=0x08000000) if os.name == "nt" else {}
        try:
            r = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=1800, **kw)
        except Exception as e:
            raise ValueError("native dialog unavailable: " + str(e))
        if r.returncode == 3:
            raise ValueError("native dialog unavailable")          # no tkinter here: the page falls back to its own browser
        if r.returncode != 0:
            err = (r.stderr or b"").decode("utf-8", "replace").strip().splitlines()
            return dict(path="", error="The file dialog failed: " + (err[-1] if err else "unknown error") + " - type or paste the path instead.")
        return dict(path=r.stdout.decode("utf-8", "replace").strip())

    def rotate_photo(self, tag):
        """Turns a photo 90 degrees clockwise and rewrites the file (EXIF kept, orientation flag cleared). The first original is kept in work/originals."""
        t = self.targets.get(tag) or self.rtargets.get(tag)
        if not t:
            raise ValueError("Unknown clip " + tag)
        if t["medium"] == "Video":
            raise ValueError("Only photos can be rotated")
        if not importer.HAVE_PIL:
            raise ValueError("Pillow is not installed (pip install pillow) - needed to rotate photos")
        path = t["path"]
        if not path or not os.path.isfile(path):
            raise ValueError("Photo file not found")
        from PIL import Image, ImageOps
        with LOCK:
            od = self.work / "originals"
            od.mkdir(exist_ok=True)
            bk = od / Path(path).name
            if not bk.exists():
                shutil.copy2(path, bk)
            ext = os.path.splitext(path)[1].lower()
            tmp = path + ".rot" + ext
            with Image.open(path) as im:
                icc = im.info.get("icc_profile")
                im = ImageOps.exif_transpose(im)
                ex = im.getexif()
                out = im.rotate(-90, expand=True)
                if ext in (".jpg", ".jpeg"):
                    if out.mode not in ("RGB", "L"):
                        out = out.convert("RGB")
                    kw = dict(quality=95, subsampling=0)
                    if len(ex):
                        kw["exif"] = ex.tobytes()
                    if icc:
                        kw["icc_profile"] = icc
                    out.save(tmp, "JPEG", **kw)
                elif ext == ".png":
                    out.save(tmp, "PNG", optimize=True)
                else:
                    out.save(tmp, quality=95)
            os.replace(tmp, path)
            base = tag_base(tag)
            pat = re.compile("^" + re.escape(base) + r"(_\d\d-\d\d-\d\d(_\d+m\d\ds)?)?_thumb\.png$")
            for f in self.thumb_dir.iterdir():
                if pat.match(f.name):
                    importer.make_thumb(path, str(f))
            self.save_state("rotate", tag, None, "90 clockwise")

    def import_scan(self, d):
        if d.get("stage"):
            sid = re.sub(r"[^A-Za-z0-9]", "", d["stage"])[:24]
            d = dict(d, folder=str(self.work / "staging" / sid))
        folder = clean_path(d.get("folder"))
        if not folder or not os.path.isdir(folder):
            raise ValueError("Folder not found: " + folder)
        if not importer.HAVE_PIL:
            raise ValueError("Pillow is not installed (pip install pillow) - needed to read EXIF and make thumbnails")
        self.import_root = os.path.realpath(folder)
        files = importer.scan_folder(folder)
        op = d.get("operator", "")
        prefix = importer.name_prefix(op)
        return dict(files=files, prefix=prefix, next=self.next_number(prefix) if prefix else 1,
                    existing=sum(1 for t in self.targets.values() if t["operator"].strip().lower() == op.strip().lower()))

    def import_thumb_path(self, name):
        root = getattr(self, "import_root", None)
        if not root:
            return None
        p = os.path.realpath(os.path.join(root, Path(name).name))
        return p if p.startswith(root) and os.path.isfile(p) else None

    def import_commit(self, d):
        root = getattr(self, "import_root", None)
        if not root:
            raise ValueError("Scan a folder first")
        prefix, op = d["prefix"].strip(), d["operator"].strip()
        if not prefix or not op:
            raise ValueError("Operator and tag prefix are required")
        items = d["items"]
        media_dir = self.import_dir
        media_dir.mkdir(parents=True, exist_ok=True)
        g = self.cfg
        rows, tags = [], []
        with LOCK:
            n = n_asked = int(d.get("start") or 1)
            used = set(self.targets) | set(self.clips) | set(self.rtargets)
            taken_n = self.used_numbers(prefix)            # tags and photo files alike: never reuse a number, never overwrite a photo of another sheet or tab
            while any((n + i) in taken_n or f"{prefix}-{n + i:03d}" in used for i in range(len(items))):
                n += 1                                      # the asked-for start is taken: use the first free run instead of stopping
            moved = n - n_asked
            for it in items:
                src = os.path.realpath(os.path.join(root, Path(it["file"]).name))
                if not src.startswith(root) or not os.path.isfile(src):
                    raise ValueError("Missing file: " + it["file"])
                tag = f"{prefix}-{n:03d}"
                if tag in used:
                    raise ValueError(f"Tag {tag} already exists - change the start number")
                used.add(tag)
                ext = os.path.splitext(src)[1].lower()
                shutil.copy2(src, media_dir / (tag + ext))
                importer.make_thumb(src, self.thumb_dir / f"{tag}_thumb.png")
                lat, lon = it.get("lat"), it.get("lon")
                d4, d16 = importer.grid_labels(lat, lon, g["wtc_lat"], g["wtc_lon"], g["grid_rotation"])
                rows.append({
                    "Uncertainty": it.get("unc") or d.get("unc", ""), "Medium": "Photo", "Operator": op, "Reference": tag,
                    "Source(s)": d.get("source", ""), "Primary Location": d.get("location", ""),
                    "Latitude": "" if lat is None else lat, "Longitude": "" if lon is None else lon,
                    "_faces": d.get("faces") or [], "Direction (4 divisions)": d4, "Direction (16 divisions)": d16,
                    "Local Backup": "*\\media\\" + tag + ext,
                    "EXIF Time": it.get("exif_time") or "", "Operator Stated Time": it.get("stated") or "",
                    "Import Set": d.get("set_name") or os.path.basename(root)})
                tags.append(tag)
                n += 1
            path = self.work / "imported_rows.json"
            prev = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
            path.write_text(json.dumps(prev + rows, indent=1), encoding="utf-8")
            self.load_csvs()
            self.save_state("import", ",".join(tags[:3]) + ("..." if len(tags) > 3 else ""), None, dict(count=len(tags)))
            if str(root).startswith(os.path.realpath(str(self.work / "staging"))):
                shutil.rmtree(root, ignore_errors=True)
                self.import_root = None
        return tags, moved

    def local_thumb(self, tag):
        """A 64 px thumbnail of the photo file this tag really points at (cached in work/, keyed by the file's size and time, so a replaced photo gets a new one)."""
        item = self.targets.get(tag) or self.rtargets.get(tag) or self.ref_clip(tag)
        if not item or item.get("medium") == "Video" or not item.get("path") or not os.path.isfile(item["path"]) or not importer.HAVE_PIL:
            return None
        stt = os.stat(item["path"])
        d = self.work / "thumb_cache"
        d.mkdir(parents=True, exist_ok=True)
        out = d / (re.sub(r"[^A-Za-z0-9_.-]", "_", tag) + f"_{stt.st_mtime_ns:x}_{stt.st_size:x}.png")
        if not out.exists():
            for old in d.glob(re.sub(r"[^A-Za-z0-9_.-]", "_", tag) + "_*.png"):
                old.unlink(missing_ok=True)
            if not importer.make_thumb(item["path"], out):
                return None
        return out

    def sync_thumbs(self, views):
        """Aligned tags gain a _HH-MM-SS suffix; keep a thumbnail under the new name too."""
        for v in views.values():
            al = v["aligned"]
            if not al:
                continue
            src = self.thumb_dir / f"{v['tag']}_thumb.png"
            new = f"{v['tag']}_{fmt_time(al['time']).split('.')[0].replace(':', '-')}_thumb.png"
            if src.exists() and not (self.thumb_dir / new).exists():
                shutil.copy2(src, self.thumb_dir / new)


    def waypoints_of(self, tag):
        """The path of a video clip: what was set here, else whatever its sheet row already holds in the Waypoints column."""
        ts = self.state["targets"].get(tag) or {}
        if "waypoints" in ts:
            return ts["waypoints"]
        on_sheet = tag in self.rtargets
        rows, ix = (self.a_rows, self.a_ix) if on_sheet else (self.u_rows, self.u_ix)
        row = rows.get(tag)
        if row is None or "Waypoints" not in ix or ix["Waypoints"] >= len(row):
            return []
        return parse_waypoints(row[ix["Waypoints"]])

    def set_waypoints(self, tag, wps):
        with LOCK:
            t = self.targets.get(tag) or self.rtargets.get(tag)
            if not t:
                raise ValueError("Unknown clip")
            if t.get("medium") != "Video":
                raise ValueError("Waypoints are for videos only")
            if tag in self.rtargets and not self.tstate(tag).get("unlocked"):
                raise ValueError("That clip is on the aligned sheet: unlock it first, then edit its waypoints")
            clean = {}
            for w in wps:
                try:
                    f, la, lo = int(w["f"]), float(w["lat"]), float(w["lon"])
                except (KeyError, TypeError, ValueError):
                    raise ValueError("Each waypoint needs a frame, a latitude and a longitude")
                if not (-90 <= la <= 90 and -180 <= lo <= 180):
                    raise ValueError("Latitude / longitude out of range")
                clean[f] = dict(f=f, lat=round(la, 6), lon=round(lo, 6))          # one place per frame
            ts = self.tstate(tag)
            before = ts.get("waypoints")
            ts["waypoints"] = [clean[k] for k in sorted(clean)]
            self.save_state("waypoints", tag, before, ts["waypoints"])

    def set_marks(self, tag, marks):
        with LOCK:
            ts = self.tstate(tag)
            before = ts.get("marks")
            ts["marks"] = sorted((_norm_mark(m) for m in marks), key=lambda m: m["off"])
            self.save_state("marks", tag, before, ts["marks"])


    # ------------------------------------------------------------------ remove / batch / browse
    def remove_target(self, tag):
        """Delete a target from the pool: its state, its row (imported rows are dropped, original-sheet rows are hidden),
        and the copies this tool made (imported photo + thumbnails). Original CSVs and source videos are never touched."""
        with LOCK:
            if tag not in self.targets:
                raise ValueError("Unknown target " + tag)
            t = self.targets[tag]
            before = self.state["targets"].pop(tag, None)
            ip = self.work / "imported_rows.json"
            was_imported = False
            if ip.exists():
                rows = json.loads(ip.read_text(encoding="utf-8"))
                keep = [r for r in rows if r.get("Reference") != tag]
                was_imported = len(keep) != len(rows)
                if was_imported:
                    ip.write_text(json.dumps(keep, indent=1), encoding="utf-8")
            if was_imported:
                mdir = self.import_dir
                if t["medium"] != "Video":
                    for p in mdir.glob(glob_escape(tag) + ".*"):
                        p.unlink(missing_ok=True)
                for p in self.thumb_dir.glob(glob_escape(tag) + "*_thumb.png"):
                    p.unlink(missing_ok=True)
            else:
                rm = self.work / "removed_tags.json"
                cur = json.loads(rm.read_text(encoding="utf-8")) if rm.exists() else []
                rm.write_text(json.dumps(sorted(set(cur) | {tag})), encoding="utf-8")
            self.load_csvs()
            self.save_state("remove", tag, before, None)

    def set_aligned_many(self, items):
        with LOCK:
            today = datetime.date.today().isoformat()
            by = self.state["settings"].get("assigned_by", "")
            for it in items:
                if it["tag"] not in self.targets:
                    continue                           # (clips on the aligned sheet are never changed in a batch)
                self.tstate(it["tag"])["aligned"] = dict(time=float(it["time"]), unc=float(it["unc"]), refs=list(it.get("refs", [])),
                                                         notes=it.get("notes", ""), date=today, by=by)
            self.save_state("align-batch", ",".join(i["tag"] for i in items[:3]) + ("..." if len(items) > 3 else ""), None, dict(count=len(items)))

    VIDEO_EXT = {".mp4", ".m4v", ".mov", ".avi", ".mpg", ".mpeg", ".mkv", ".webm", ".wmv", ".mts", ".m2ts", ".ts", ".flv", ".3gp", ".mxf", ".vob", ".ogv"}

    def fs_list(self, path, mode):
        path = clean_path(path)
        if not path:
            path = str(Path(self.media_root).resolve()) if self.media_root and os.path.isdir(self.media_root) else str(Path.home())
        if os.name == "nt" and path in ("\\", "/", "This PC"):
            drives = [f"{c}:\\" for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" if os.path.exists(f"{c}:\\")]
            return dict(path="This PC", parent=None, entries=[dict(name=d, dir=True) for d in drives], sep="\\")
        if os.path.isfile(path):
            path = os.path.dirname(path)
        if not os.path.isdir(path):
            raise ValueError("Folder not found: " + path)
        path = os.path.abspath(path)
        parent = os.path.dirname(path)
        if parent == path:
            parent = "This PC" if os.name == "nt" else None
        entries, nimg = [], 0
        try:
            names = sorted(os.listdir(path), key=lambda s: s.lower())
        except PermissionError:
            raise ValueError("No permission to read " + path)
        for n in names:
            if n.startswith("."):
                continue
            p = os.path.join(path, n)
            try:
                if os.path.isdir(p):
                    entries.append(dict(name=n, dir=True))
                else:
                    ext = os.path.splitext(n)[1].lower()
                    if ext in importer.IMG_EXT:
                        nimg += 1
                    if mode == "video" and ext in self.VIDEO_EXT:
                        entries.append(dict(name=n, dir=False, size=os.path.getsize(p)))
            except OSError:
                continue
        return dict(path=path, parent=parent, entries=entries, images=nimg, sep=os.sep)

    def target_preview(self, tag):
        t = self.targets.get(tag) or self.rtargets.get(tag)        # clips from the aligned sheet are targets too (read-only)
        if not t or not t["path"] or not os.path.isfile(t["path"]):
            raise ValueError("file not found")
        return self.video_open(dict(path=t["path"], height=int(self.cfg["proxy"]["max_height"]), cuts=False))

    # ------------------------------------------------------------------ video cutter
    def video_open(self, d):
        res = self._video_open(d)
        res["existing"], res["defaults"] = self._existing_cuts(res["path"])
        res["unset"] = self._unset
        return res

    def _existing_cuts(self, path):
        """Clips already cut from this source video (so a second pass can add the cuts that were missed), plus the details to pre-fill."""
        norm = lambda q: os.path.normcase(os.path.normpath(q or ""))
        me = norm(path)
        out = []
        ip = self.work / "imported_rows.json"
        imported_tags = {r.get("Reference") for r in json.loads(ip.read_text(encoding="utf-8"))} if ip.exists() else set()
        with LOCK:
            for pool in (self.targets, self.rtargets):
                for tag, t in pool.items():
                    if t.get("medium") == "Video" and t.get("path") and norm(t["path"]) == me and t.get("start_off") is not None and t.get("end_off") is not None:
                        aligned = bool((self.state["targets"].get(tag) or {}).get("aligned")) or pool is self.rtargets
                        sheet_ok = pool is self.rtargets and t.get("vfps") and self.clips.get(tag, {}).get("fps")
                        out.append(dict(tag=tag, operator=t["operator"], **{"in": t["start_off"], "out": t["end_off"]}, aligned=aligned, editable=tag in imported_tags or bool(sheet_ok),
                                        n0=t.get("n0") or 0, unc=t.get("unc_raw", ""), lat=t.get("lat"), lon=t.get("lon"), faces=t.get("faces") or [],
                                        place=t.get("place", ""), src=t.get("src", "")))
            out.sort(key=lambda x: x["in"])
            unset = [dict(tag=tag, operator=t["operator"]) for tag, t in self.rtargets.items()
                     if t.get("medium") == "Video" and t.get("path") and norm(t["path"]) == me and (t.get("start_off") is None or t.get("end_off") is None)]
            defaults = None
            if out:
                last = max(out, key=lambda x: x["n0"])
                defaults = dict(operator=last["operator"], prefix=last["tag"].rsplit("-", 1)[0], unc=last["unc"], lat=last["lat"], lon=last["lon"], faces=last["faces"], source=last.get("src", ""), location=last.get("place", ""))      # the address and source come along with the coordinates
                ip = self.work / "imported_rows.json"
                if ip.exists():
                    tags = {x["tag"] for x in out}
                    for r in json.loads(ip.read_text(encoding="utf-8")):
                        if r.get("Reference") in tags:
                            defaults["source"], defaults["location"] = r.get("Source(s)", "") or defaults["source"], r.get("Primary Location", "") or defaults["location"]
        self._unset = unset
        return out, defaults

    # ---- correcting cuts after the fact: only clips this tool cut itself (rows in work/imported_rows.json) can be split or merged
    def _imported_rows(self):
        ip = self.work / "imported_rows.json"
        return ip, (json.loads(ip.read_text(encoding="utf-8")) if ip.exists() else [])

    def _editable_clip(self, tag, rows):
        """(row, is_sheet): the row this clip is cut from. Clips the tool cut itself are rows in imported_rows.json; clips that are on the aligned
        sheet are cut too - the sheet's own row is revised (shorter) and the rest becomes a new clip with its time carried over."""
        row = next((r for r in rows if r.get("Reference") == tag), None)
        if row is not None and row.get("Medium") == "Video":
            return row, False
        if tag in self.rtargets and self.rtargets[tag].get("medium") == "Video":
            r = self.a_rows[tag]
            row = {n: (r[i] if i < len(r) else "") for n, i in self.a_ix.items()}
            ov = (self.state["targets"].get(tag) or {}).get("range")
            if ov and ov.get("end_frame") is not None:
                row["End Frame"] = str(ov["end_frame"])
            if not row.get("FPS") or not row.get("Start Frame") or not row.get("End Frame"):
                raise ValueError(f"{tag} has no FPS / Start Frame / End Frame on the sheet, so it cannot be cut here")
            return row, True
        if tag not in self.targets:
            raise ValueError(f"{tag} is not a clip in the pool")
        raise ValueError(f"{tag} is not a video clip that can be cut")

    def _row_range(self, row):
        f = _num(row.get("FPS"))
        a, b = parse_frame(row["Start Frame"]), parse_frame(row["End Frame"])
        return frame_secs(a[0], a[1], f), frame_secs(b[0], b[1], f)

    def _marks_of(self, tag, row):
        ts = self.state["targets"].get(tag) or {}
        return [_norm_mark(m) for m in ts["marks"]] if "marks" in ts else _parse_marks(row.get("Candidate Alignment Marks", ""))

    def _put_marks(self, tag, row, marks):
        marks = sorted(marks, key=lambda m: m["off"])
        row["Candidate Alignment Marks"] = _fmt_marks(marks)
        if "marks" in (self.state["targets"].get(tag) or {}):
            self.tstate(tag)["marks"] = marks

    def _sheet_alignment(self, tag):
        """The alignment a clip has now: this tool's (revised or own) one, else what the aligned sheet says."""
        al = (self.state["targets"].get(tag) or {}).get("aligned")
        if al:
            return json.loads(json.dumps(al))
        c = self.clips.get(tag)
        if c and c.get("start") is not None:
            m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*s?\s*", c.get("unc_raw") or "")
            return dict(time=c["start"], unc=float(m.group(1)) if m else 0.0, refs=[], notes=c.get("notes") or "", date="", by=c.get("by") or "")
        return None

    @staticmethod
    def _set_clip_frames(c, fr):
        f = float(fr["fps"])
        c["fps"], c["start_frame"], c["end_frame"] = f, fr["start_frame"], fr["end_frame"]
        c["start_off"], c["end_off"] = frame_secs(fr["start_frame"], None, f), frame_secs(fr["end_frame"], None, f)
        if c.get("start") is not None:
            c["end"] = c["start"] + (c["end_off"] - c["start_off"])

    def video_setframes(self, d):
        """An aligned-sheet video clip whose row has no Start/End Frame: choose its in and out in the cutter. The values go to
        revised_aligned_rows.csv (the sheet itself is never written)."""
        tag = d["tag"]
        with LOCK:
            c, t = self.clips.get(tag), self.rtargets.get(tag)
            if not t or t.get("medium") != "Video":
                raise ValueError(f"{tag} is not a video clip on the aligned sheet")
            f = float(d["fps"]); a, b = int(d["a"]), int(d["b"])
            if b < a:
                raise ValueError("The out point is before the in point")
            ts = self.tstate(tag)
            before = ts.get("frames")
            ts["frames"] = dict(start_frame=a, end_frame=b, fps=f)
            self._set_clip_frames(c, ts["frames"])
            t.update(start_off=c["start_off"], end_off=c["end_off"], vfps=f)
        self.save_state("frames", tag, before, ts["frames"])

    EDIT_COLS = {"operator": "Operator", "source": "Source(s)", "place": "Primary Location", "lat": "Latitude", "lon": "Longitude", "unc": "Uncertainty"}

    def edit_details(self, d):
        """Change operator / source / location / lat / lon of one clip, or of every editable clip of its operator. Stored as an overlay in the state
        (the input CSVs are never touched) and written over the row cells on every load. Sheet clips need unlocking first."""
        tag = d["tag"]; scope = d.get("scope", "one")
        fields = {self.EDIT_COLS[k]: str(v).strip() for k, v in (d.get("fields") or {}).items() if k in self.EDIT_COLS and v is not None}
        if not fields:
            raise ValueError("Nothing to change")
        for k in ("Latitude", "Longitude"):
            if fields.get(k):
                try: float(fields[k])
                except ValueError: raise ValueError(f"{k} must be a number")
        if fields.get("Operator", "x") == "":
            raise ValueError("The operator name cannot be empty")
        with LOCK:
            src = self.targets.get(tag) or self.rtargets.get(tag)
            if not src:
                raise ValueError("Unknown clip")
            op = (src.get("operator") or "").strip().lower()
            tags = [tag]
            if scope == "operator":
                tags = [t for t, v in list(self.targets.items()) + list(self.rtargets.items()) if (v.get("operator") or "").strip().lower() == op]
            done, skipped = [], []
            for t in dict.fromkeys(tags):
                if t in self.rtargets and not self.tstate(t).get("unlocked"):
                    skipped.append(t); continue
                ts = self.tstate(t)
                before = ts.get("edit")
                fl = {k: v for k, v in fields.items() if not (k == "Uncertainty" and t in self.rtargets)}    # on the sheet that column holds the alignment's own uncertainty
                if not fl:
                    skipped.append(t); continue
                ts["edit"] = dict(before or {}, **fl)
                done.append(t)
                self.save_state("edit", t, before, ts["edit"])
            if not done:
                raise ValueError("That clip is on the aligned sheet: unlock it first (Unlock to edit...), then edit its details")
            self.load_csvs()
        return dict(done=len(done), skipped=len(skipped))

    def video_split(self, d):
        """Split a clip this tool cut: the first part keeps its tag and ends on frame `at`; the rest becomes a new clip (next free tag)."""
        tag, at = d["tag"], float(d["at"])
        with LOCK:
            ip, rows = self._imported_rows()
            row, is_sheet = self._editable_clip(tag, rows)
            f = float(row["FPS"])
            a, b = self._row_range(row)
            i0, i1, ic = round(a * f), round(b * f), round(at * f)
            if not (i0 <= ic < i1):
                raise ValueError("The cut has to fall inside the clip, before its last frame")
            pre = parse_tag(tag)[0] or tag.rsplit("-", 1)[0]               # sheet tags carry a _HH-MM-SS suffix: the series name is the part before the number
            hi = max([0] + [parse_tag(t)[2] or 0 for t in list(self.targets) + list(self.clips) if (parse_tag(t)[0] or "").lower() == pre.lower()])
            new = f"{pre}-{hi + 1:03d}"
            marks = self._marks_of(tag, row)
            cut_s = ic / f
            m1 = [m for m in marks if m["off"] <= cut_s + 0.5 / f]
            m2 = [m for m in marks if m["off"] > cut_s + 0.5 / f]
            keys = ("Uncertainty", "Medium", "Operator", "Source(s)", "Primary Location", "FPS", "Latitude", "Longitude", "Local Backup",
                    "Direction (4 divisions)", "Direction (16 divisions)", "Import Set", "_faces")
            r2 = {k: row[k] for k in keys if k in row}; r2["Reference"] = new
            if "_faces" not in r2:
                r2["_faces"] = list(self.targets.get(tag, {}).get("faces") or self.rtargets.get(tag, {}).get("faces") or [])
            r2["Start Frame"] = str(ic + 1); r2["End Frame"] = str(i1)             # whole frames, as the sheet writes them
            shift = (ic + 1 - i0) / f
            al = self._sheet_alignment(tag)                                          # the new part keeps its time: the same moment, further into the clip
            if is_sheet:
                self.tstate(tag)["range"] = dict(end_frame=ic)                       # the sheet row cannot change here: it is revised (shorter) in revised_aligned_rows.csv
                if al and "aligned" not in self.state["targets"][tag]:
                    self.state["targets"][tag]["aligned"] = json.loads(json.dumps(al))
                r2["Candidate Alignment Marks"] = _fmt_marks(sorted(m2, key=lambda m: m["off"]))
                self.tstate(tag)["marks"] = m1
                rows.append(r2)
            else:
                row["End Frame"] = str(ic)
                self._put_marks(tag, row, m1); r2["Candidate Alignment Marks"] = _fmt_marks(sorted(m2, key=lambda m: m["off"]))
                rows.insert(rows.index(row) + 1, r2)
            ip.write_text(json.dumps(rows, indent=1), encoding="utf-8")
            old = self.state["targets"].get(tag) or {}
            if al:
                na = dict(al); na["time"] = al["time"] + shift; na.pop("match", None)
                self.tstate(new)["aligned"] = na
            if old:                                              # the new part keeps the same time block / ignore flags; the alignment itself was refused above
                ns = self.state["targets"].setdefault(new, {})
                ns.update({k: json.loads(json.dumps(v)) for k, v in old.items() if k in ("bracket", "ignore_prop")})
                if "marks" in old:
                    ns["marks"] = [dict(m) for m in sorted(m2, key=lambda m: m["off"])]
            path = self.resolve(row.get("Local Backup", "")) or self.clips.get(tag, {}).get("path") or self.targets.get(tag, {}).get("path")
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *(["-ss", f"{(ic + 1) / f:.4f}"] if ic + 1 > 0 else []), "-i", path, "-frames:v", "1",
                            "-vf", "scale=-2:64", str(self.thumb_dir / f"{new}_thumb.png")], capture_output=True)
            self.load_csvs()
            self.save_state("split", tag, None, dict(new=new, at=ic))
        return new

    def video_merge(self, d):
        """Remove the cut between two neighbouring clips this tool cut: the first keeps its tag and takes over the second's end; the second is dropped."""
        ta, tb = d["tags"]
        with LOCK:
            ip, rows = self._imported_rows()
            (ra, sa), (rb, sb) = self._editable_clip(ta, rows), self._editable_clip(tb, rows)
            if ra.get("Local Backup") != rb.get("Local Backup") or ra["FPS"] != rb["FPS"]:
                raise ValueError("Those two clips come from different videos")
            f = float(ra["FPS"])
            a0, a1 = self._row_range(ra); b0, b1 = self._row_range(rb)
            if b0 < a0:
                ta, tb, ra, rb, sa, sb, a0, a1, b0, b1 = tb, ta, rb, ra, sb, sa, b0, b1, a0, a1
            if sb:
                raise ValueError(f"{tb} is on the aligned sheet and cannot be absorbed into the clip before it - merge it the other way round (the earlier clip must be the sheet one)")
            if b0 - a1 > 1.5 / f:
                raise ValueError("Those clips are not next to each other")
            marks = self._marks_of(ta, ra) + self._marks_of(tb, rb)
            ra["End Frame"] = rb["End Frame"] if b1 > a1 else ra["End Frame"]
            if sa:
                self.tstate(ta)["range"] = dict(end_frame=round(max(a1, b1) * f))
                al = self._sheet_alignment(ta)
                if al and "aligned" not in self.state["targets"][ta]:
                    self.state["targets"][ta]["aligned"] = al
                self.tstate(ta)["marks"] = sorted(marks, key=lambda m: m["off"])
            else:
                self._put_marks(ta, ra, marks)
            if not (self.state["targets"].get(ta) or {}).get("aligned"):           # an aligned later part passes its time to the merged clip
                alb = self._sheet_alignment(tb)
                if alb:
                    alb["time"] -= (b0 - a0); alb.pop("match", None); self.tstate(ta)["aligned"] = alb
            if "marks" not in (self.state["targets"].get(ta) or {}) and any("marks" in (self.state["targets"].get(t) or {}) for t in (tb,)):
                self.tstate(ta)["marks"] = marks
            ip.write_text(json.dumps(rows, indent=1), encoding="utf-8")
            self.load_csvs()
            self.remove_target(tb)
        return ta

    def _video_open(self, d):
        path = clean_path(d.get("path"))
        if not path or not os.path.isfile(path):
            raise ValueError("File not found: " + path)
        st = os.stat(path)
        height = int(d.get("height") or 360)
        vid = hashlib.sha1(f"{path}:{st.st_size}:{int(st.st_mtime)}:{height}".encode()).hexdigest()[:12]
        with LOCK:
            v = self.cutjobs.get(vid)
            if v and "cancelled" in (v["proxy"]["status"], v["cuts"]["status"]):
                v = self.cutjobs.pop(vid)          # it was cancelled: opening it again starts over
                v = None
            if v:
                return dict(id=vid, **v["info"])
        # Counting the frames reads the whole original file (minutes for hours of video). It runs OUTSIDE the app lock, otherwise every other
        # request (proxy status polls, other clips) would wait behind it, and it is cached per file so it happens once.
        fkey = hashlib.sha1(f"{path}:{st.st_size}:{int(st.st_mtime)}".encode()).hexdigest()[:12]
        icache = self.proxy_dir / f"cutinfo_{fkey}.json"
        info = None
        if icache.exists():
            try:
                info = json.loads(icache.read_text())
            except (OSError, ValueError):
                info = None
        if info is None:
            pr = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets", "-show_entries",
                                 "stream=width,height,r_frame_rate,nb_read_packets,sample_aspect_ratio:format=duration",
                                 "-of", "json", path], capture_output=True, text=True)
            j = json.loads(pr.stdout or "{}")
            if not j.get("streams"):
                raise ValueError("No video stream found in " + os.path.basename(path))
            sv = j["streams"][0]
            a, b = sv["r_frame_rate"].split("/")
            fps = FPS_FIX.get(round(float(a) / float(b), 3), float(a) / float(b))
            frames = int(sv.get("nb_read_packets") or round(float(j["format"]["duration"]) * fps))
            try:
                fdur = float(j["format"]["duration"])
            except (KeyError, TypeError, ValueError):
                fdur = None
            info = dict(path=path, name=os.path.basename(path), fps=fps, frames=frames, duration=frames / fps,
                        w=sv["width"], h=sv["height"], fdur=fdur)
            try:
                icache.write_text(json.dumps(info))
            except OSError:
                pass
        with LOCK:
            v = self.cutjobs.get(vid)
            if v and "cancelled" in (v["proxy"]["status"], v["cuts"]["status"]):
                v = self.cutjobs.pop(vid)          # it was cancelled: opening it again starts over
                v = None
            if v:
                return dict(id=vid, **v["info"])
            fps, frames = info["fps"], info["frames"]
            px = dict(self.cfg["proxy"], max_height=height, crf=max(int(self.cfg["proxy"].get("fast_crf", 28)), 30), gop=1, preset="veryfast", quick=True)      # the cutter preview: every frame a keyframe, small
            ext = "webm" if px["codec"] == "vp9" else "mp4"
            out = self.proxy_dir / f"cut_{vid}.{ext}"
            meta = out.with_suffix(".json")
            job = dict(key=vid, status="queued", pct=0, meta=None, error=None)
            if out.exists() and meta.exists():
                job.update(status="done", pct=100, meta=json.loads(meta.read_text()))
            else:
                job.update(t0=time.time(), kind="cutter preview", name=os.path.basename(path))
                for k, o in self.cutjobs.items():        # a new video wins: stop encoding / scanning the ones you left behind
                    if o["proxy"]["status"] in ("queued", "running"):
                        self.cancel_job(o["proxy"])
                    if o["cuts"]["status"] in ("queued", "running"):
                        self.cancel_job(o["cuts"])
                threading.Thread(target=self._encode, args=(job, dict(path=path, tag="cut"),
                                 dict(ss=0.0, n=frames, S2=0.0, fps=fps, src0=0), out, meta, px), daemon=True).start()
            cuts = dict(status="queued", pct=0, times=[], thr=float(d.get("thr") or 0.35), t0=time.time(), kind="cut detection", name=os.path.basename(path))
            self.cutjobs[vid] = dict(info=info, proxy=job, cuts=cuts, height=height)
            if d.get("cuts", True):
                threading.Thread(target=self._detect_cuts, args=(vid, path, cuts, frames / fps), daemon=True).start()
            else:
                cuts.update(status="done", pct=100)
            return dict(id=vid, **info)

    def _detect_cuts(self, vid, path, cuts, dur):
        """Candidate cuts only (hints): frames where the picture changes a lot. The user decides which are real."""
        cache = self.proxy_dir / f"cuts_{vid}_{cuts['thr']:g}.json"
        if cache.exists():
            cuts.update(status="done", pct=100, times=json.loads(cache.read_text()))
            return
        if cuts.get("cancelled"):
            cuts["status"] = "cancelled"
            return
        cuts["status"] = "running"
        cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "info", "-progress", "pipe:1", "-nostats", "-i", path, "-an", "-sn", "-dn",
               "-vf", f"scale=320:-2,select='gt(scene,{cuts['thr']})',showinfo", "-f", "null", "-"]
        times = []
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.procs[id(cuts)] = p

            def read_err():
                for line in p.stderr:
                    m = re.search(r"pts_time:([0-9.]+)", line)
                    if m and "showinfo" in line:
                        times.append(float(m.group(1)))
            th = threading.Thread(target=read_err, daemon=True); th.start()
            for line in p.stdout:
                if line.startswith("out_time_us="):
                    try:
                        cuts["pct"] = min(99, int(100 * int(line.split("=")[1]) / 1e6 / max(dur, 1)))
                    except ValueError:
                        pass
                cuts["times"] = list(times)
            p.wait(); th.join(timeout=5)
            self.procs.pop(id(cuts), None)
            if cuts.get("cancelled"):
                cuts["status"] = "cancelled"
                return
            cuts["times"] = sorted(set(round(t, 4) for t in times))
            cache.write_text(json.dumps(cuts["times"]))
            cuts["status"], cuts["pct"] = "done", 100
        except Exception as e:  # noqa
            cuts["status"], cuts["error"] = "error", str(e)

    def video_status(self, vid, hq=False):
        v = self.cutjobs.get(vid)
        if not v:
            raise ValueError("unknown video")
        view = self._job_view(v["proxy"])
        if hq:                                   # a target video: once the quick copy plays, build the good one behind it (still one keyframe per frame, so stepping stays exact)
            if v["proxy"]["status"] == "done":
                self._start_cut_hq(vid, v)
            h = self.cuthq.get(vid)
            if h:
                view.update(hq=h["status"], hq_pct=h.get("pct", 0), hq_meta=h["meta"] if h["status"] == "done" else None)
        return dict(proxy=view, cuts=dict(v["cuts"]))

    def _start_cut_hq(self, vid, v):
        base = self.cfg["proxy"]
        info = v["info"]
        px = dict(base, max_height=v["height"], crf=int(base.get("hq_crf", 10)), preset=base.get("hq_preset", "slow"), gop=1, quick=False)
        ext = "webm" if base["codec"] == "vp9" else "mp4"
        out = self.proxy_dir / f"cuthq_{vid}_{px['crf']}_{px['preset']}.{ext}"
        meta = out.with_suffix(".json")
        with LOCK:
            h = self.cuthq.get(vid)
            if h and h["status"] in ("queued", "running", "done", "error"):
                return
            if out.exists() and meta.exists():
                self.cuthq[vid] = dict(key=vid, status="done", pct=100, meta=json.loads(meta.read_text()))
                return
            h = self.cuthq[vid] = dict(key=vid, status="queued", pct=0, meta=None, error=None, t0=time.time(), kind="target-hq", name=info["name"])
            plan = dict(ss=0.0, n=info["frames"], S2=0.0, fps=info["fps"], src0=0)
            h["future"] = self.hq_pool.submit(self._encode, h, dict(path=info["path"], tag="cut"), plan, out, meta, px)

    def video_commit(self, d):
        v = self.cutjobs.get(d["id"])
        if not v:
            raise ValueError("Open the video first")
        info = v["info"]
        prefix, op = d["prefix"].strip(), d["operator"].strip()
        segs = d["segments"]
        if not prefix or not op or not segs:
            raise ValueError("Operator, tag prefix and at least one segment are required")
        path = info["path"]
        mr = os.path.normpath(self.media_root or str(self.root))
        rel = os.path.relpath(path, mr) if os.path.splitdrive(path)[0] == os.path.splitdrive(mr)[0] else path
        local = ("*\\" + rel.replace("/", "\\")) if not rel.startswith("..") and not os.path.isabs(rel) else path
        rows, tags = [], []
        with LOCK:
            n = int(d.get("start") or 1)
            used = set(self.targets) | set(self.clips) | set(self.rtargets)
            taken_n = self.used_numbers(prefix)
            while any((n + i) in taken_n or f"{prefix}-{n + i:03d}" in used for i in range(len(segs))):
                n += 1                                      # the asked-for start is taken: use the first free run
            for sg in sorted(segs, key=lambda x: x["in"]):
                tag = f"{prefix}-{n:03d}"
                if tag in used:
                    raise ValueError(f"Tag {tag} already exists - change the start number")
                used.add(tag)
                f = info["fps"]
                i0, i1 = round(sg["in"] * f), round(sg["out"] * f)
                lat, lon = d.get("lat"), d.get("lon")
                d4, d16 = importer.grid_labels(lat, lon, self.cfg["wtc_lat"], self.cfg["wtc_lon"], self.cfg["grid_rotation"])
                rows.append({
                    "Uncertainty": sg.get("unc") or d.get("unc", ""), "Medium": "Video", "Operator": op, "Reference": tag,
                    "Source(s)": d.get("source", ""), "Primary Location": d.get("location", ""),
                    "Start Frame": str(i0), "End Frame": str(i1), "FPS": f"{f:g}",
                    "Latitude": "" if lat is None else lat, "Longitude": "" if lon is None else lon,
                    "_faces": d.get("faces") or [], "Direction (4 divisions)": d4, "Direction (16 divisions)": d16,
                    "Local Backup": local, "Import Set": d.get("set_name") or info["name"],
                    "Candidate Alignment Marks": " | ".join(fmt_tc60(m) for m in sorted(sg.get("marks") or []))})
                ff = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *(["-ss", f"{i0 / f:.4f}"] if i0 > 0 else []), "-i", path, "-frames:v", "1",
                                     "-vf", "scale=-2:64", str(self.thumb_dir / f"{tag}_thumb.png")], capture_output=True)
                tags.append(tag)
                n += 1
            ip = self.work / "imported_rows.json"
            prev = json.loads(ip.read_text(encoding="utf-8")) if ip.exists() else []
            ip.write_text(json.dumps(prev + rows, indent=1), encoding="utf-8")
            self.load_csvs()
            self.save_state("import", ",".join(tags[:3]) + ("..." if len(tags) > 3 else ""), None, dict(count=len(tags)))
        return tags

    # ------------------------------------------------------------------ proxies
    def _ffmpeg_supports_fps_mode(self):
        missing = [x for x in ("ffmpeg", "ffprobe") if not shutil.which(x)]
        if missing:
            print(f"\nWARNING: {' and '.join(missing)} not found on PATH, so videos cannot be prepared (photos still work).\n"
                  "Install FFmpeg, add its bin folder to PATH, open a NEW terminal, check that 'ffmpeg -version' works there, and start the tool again.\n")
            return True
        try:
            out = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True).stdout
            m = re.search(r"ffmpeg version\D*(\d+)\.(\d+)", out)
            if m:
                return (int(m.group(1)), int(m.group(2))) >= (5, 1)
        except FileNotFoundError:
            print("WARNING: ffmpeg not found on PATH - video proxies will not work.")
        return True

    def win(self):
        s = self.state["settings"]
        return parse_time(s["window_in"]), parse_time(s["window_out"])

    def plan(self, c):
        f = c["fps"]
        if not f:
            f = self._probe_fps(c["path"])
        f = FPS_FIX.get(round(f, 3), f)
        S, E = c["start"], c["end"]
        # position in the source file, in seconds (frame numbers use the real fps, timecodes are 60 fps steps)
        sf_s = c["start_off"] if c["start_off"] is not None else (c["start_frame"] or 0) / f
        ef_s = c["end_off"] if c["end_off"] is not None else (c["end_frame"] / f if c["end_frame"] is not None else None)
        if ef_s is not None:
            total = int(round((ef_s - sf_s) * f)) + 1
        elif E is not None:
            total = int(round((E - S) * f))
        else:
            total = None
        # The global window is only the default timeline view; it never trims a clip.
        skip = 0
        S2 = S
        n = total
        return dict(fps=f, skip=skip, S2=S2, n=n, ss=sf_s + skip / f, src0=int(round(sf_s * f)) + skip)

    @staticmethod
    def _probe_fps(path):
        try:
            out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                  "stream=r_frame_rate", "-of", "csv=p=0", path],
                                 capture_output=True, text=True).stdout.strip()
            a, b = out.split("/")
            return float(a) / float(b)
        except Exception:
            return 30.0

    def proxy_key(self, c, plan, px=None):
        px = px or self.cfg["proxy"]
        try:
            st = os.stat(c["path"])
            sig = f"{st.st_size}:{int(st.st_mtime)}"
        except OSError:
            sig = "?"
        raw = json.dumps([c["tag"], c["path"], sig, plan["skip"], plan["n"], px, "ss-fix-3"], sort_keys=True)
        return hashlib.sha1(raw.encode()).hexdigest()[:12]

    def local_refs(self):
        """Targets aligned here but not yet on the sheet, offered as reference clips (video: a span at its aligned time; photo: a still)."""
        out = {}
        for tag, ts in self.state["targets"].items():
            al = ts.get("aligned"); t = self.targets.get(tag)
            if not al or al.get("time") is None or not t or tag in self.superseded or tag in self.clips:
                continue
            so, eo = t.get("start_off"), t.get("end_off")
            f = t.get("vfps")
            end = None
            if t["medium"] == "Video":
                f = f or (self._probe_fps(t["path"]) if t["exists"] else None)
                if so is not None and eo is not None:
                    end = al["time"] + (eo - so) + (1 / f if f else 0)
                elif t["exists"]:
                    d = self._duration(t["path"])
                    end = al["time"] + d if d else None
            out[tag] = dict(tag=tag, operator=t["operator"], medium=t["medium"], start=al["time"], end=end, unc_raw="aligned here (not on the sheet yet)",
                            fps=f, exists=t["exists"], path=t["path"], start_off=so, end_off=eo, start_frame=None, end_frame=None,
                            lat=t.get("lat"), lon=t.get("lon"), d4=t.get("d4"), d16=t.get("d16"), faces=t.get("faces"), local=True)
        return out

    def ref_clip(self, tag):
        return self.clips.get(tag) or self.local_refs().get(tag)

    @staticmethod
    def _duration(path):
        try:
            return float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                                        capture_output=True, text=True, timeout=20).stdout.strip())
        except Exception:
            return None

    def ensure_proxy(self, tag, retry=False):
        c = self.ref_clip(tag)
        if not c:
            return dict(status="error", error="unknown tag")
        if c["medium"] != "Video":
            return dict(status="done", meta=dict(kind="image", url=f"/media?tag={tag}"))
        if not c["exists"]:
            return dict(status="missing", error="source file not found: " + str(c["path"]))
        if c["start"] is None:
            return dict(status="error", error="clip has no Start time")
        plan = self.plan(c)
        if plan["n"] is None or plan["n"] <= 0:
            return dict(status="outside", error="clip has no frames to encode")
        pxf, keyf, outf, metaf = self._paths(tag, c, plan, False)
        pxh, keyh, outh, metah = self._paths(tag, c, plan, True)
        key, out, meta = keyf, outf, metaf
        with LOCK:
            job = self.jobs.get(tag)
            if job and job.get("hq") and job["key"] == keyh and job["status"] == "done":
                return self._job_view(job)
            if not job and outh.exists() and metah.exists():       # the good copy is already there (e.g. after a restart): serve it, tidy the quick one away
                for f in (outf, metaf, outf.with_name(outf.stem + "_snd" + outf.suffix)):
                    try: f.unlink()
                    except OSError: pass
                job = self.jobs[tag] = dict(key=keyh, status="done", pct=100, meta=json.loads(metah.read_text()), tag=tag, hq=True, out=str(outh))
                return self._job_view(job)
            if job and job["status"] in ("cancelled", "error") and key == job["key"] and not retry:
                return self._job_view(job)             # stays cancelled / failed (showing why) until the user asks again; it used to start over every poll, so a failing encode looked like "waiting" for ever
            if job and job["key"] == key and job["status"] in ("queued", "running", "done"):
                self._start_hq(tag, c, plan)
                return self._job_view(job)
            if job and job["status"] in ("queued", "running"):
                self.cancel_job(job)                   # the clip changed (new range, sheet reload...): the old encode is obsolete, do not leave it running unseen
            h = self.hqjobs.get(tag)
            if h and h["status"] in ("queued", "running") and h["key"] != keyh:
                self.cancel_job(h)
            if out.exists() and meta.exists():
                job = dict(key=key, status="done", pct=100, meta=json.loads(meta.read_text()), tag=tag, out=str(out))
                self.jobs[tag] = job
                self._start_hq(tag, c, plan)
            else:
                job = dict(key=key, status="queued", pct=0, meta=None, tag=tag, error=None, t0=time.time(), kind="reference", name=tag, out=str(out))
                job["future"] = self.pool.submit(self._quick_then_good, job, c, plan, out, meta, pxf, tag)
                self.jobs[tag] = job
            return self._job_view(job)

    def _paths(self, tag, c, plan, hq):
        """Settings, cache key and file names of the quick copy (hq False) or the good-quality copy (hq True) of a reference."""
        base = dict(self.cfg["proxy"])
        gop = int(base.get("keyframe_every", 6))
        px = (dict(base, crf=int(base.get("hq_crf", 10)), preset=base.get("hq_preset", "slow"), gop=gop) if hq
              else dict(base, crf=int(base.get("fast_crf", 28)), preset=base.get("fast_preset", "veryfast"), gop=gop))
        key = self.proxy_key(c, plan, px)
        ext = "webm" if base["codec"] == "vp9" else "mp4"
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", tag)[:60]
        out = self.proxy_dir / f"{safe}_{key}.{ext}"
        return px, key, out, out.with_suffix(".json")

    def _quick_then_good(self, job, c, plan, out, meta, px, tag):
        self._encode(job, c, plan, out, meta, px=px)
        if job["status"] == "done":
            self._start_hq(tag, c, plan)

    def _start_hq(self, tag, c, plan):
        px, key, out, meta = self._paths(tag, c, plan, True)
        with LOCK:
            h = self.hqjobs.get(tag)
            if h and h["key"] == key and h["status"] in ("queued", "running", "done", "error", "cancelled"):
                return
            if out.exists() and meta.exists():
                self.hqjobs[tag] = dict(key=key, status="done", pct=100, meta=json.loads(meta.read_text()), tag=tag, out=str(out))
                return
            h = self.hqjobs[tag] = dict(key=key, status="queued", pct=0, meta=None, tag=tag, error=None, t0=time.time(), kind="reference-hq", name=tag, out=str(out))
            h["future"] = self.hq_pool.submit(self._encode, h, c, plan, out, meta, px)

    def drop_quick(self, tag):
        """The page has switched to the good-quality copy: delete the quick one (and its sound copy)."""
        with LOCK:
            h, job = self.hqjobs.get(tag), self.jobs.get(tag)
            if not h or h["status"] != "done" or not job or job.get("hq") or not job.get("out"):
                return
            o = Path(job["out"])
            for f in (o, o.with_suffix(".json"), o.with_name(o.stem + "_snd" + o.suffix)):
                try: f.unlink()
                except OSError: pass
            self.jobs[tag] = dict(key=h["key"], status="done", pct=100, meta=h["meta"], tag=tag, hq=True, out=h["out"])

    def audio_copy(self, tag, role, src):
        """The playable copy has no sound (it is encoded without). On request, make a copy of it that does: the picture is copied as is
        (fast), the sound is taken from the original file for the same stretch. Returns status + url; done in the background."""
        name = Path(src.split("?")[0]).name
        base = self.proxy_dir / name
        item = (self.ref_clip(tag) if role != "target" else (self.targets.get(tag) or self.rtargets.get(tag))) or {}
        if not item.get("path") or not os.path.isfile(item["path"]) or not base.is_file():
            return dict(status="error", error="the file is not available")
        ss = 0.0
        if role != "target":
            job = self.jobs.get(tag) or {}
            m = job.get("meta") or {}
            if m.get("src_frame0") is not None and m.get("src_fps"):
                ss = m["src_frame0"] / m["src_fps"]
        out = base.with_name(base.stem + "_snd" + base.suffix)
        with LOCK:
            j = self.audio_jobs.get(out.name)
            if out.exists() and not (j and j["status"] == "running"):
                return dict(status="done", url=f"/proxy/{out.name}")
            if j and j["status"] in ("running", "error") and j.get("src") == str(base):
                return dict(status=j["status"], error=j.get("error"), url=None)
            j = self.audio_jobs[out.name] = dict(status="running", src=str(base), error=None)

        def run():
            try:
                pr = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_name", "-of", "csv=p=0", item["path"]],
                                    capture_output=True, text=True)
                if not pr.stdout.strip():
                    raise RuntimeError("This video has no sound track")
                part = str(out) + ".part"
                ca = ["-c:a", "libopus", "-b:a", "96k"] if base.suffix == ".webm" else ["-c:a", "aac", "-b:a", "96k"]
                cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-i", str(base), *(["-ss", f"{ss:.6f}"] if ss > 0 else []), "-i", item["path"],
                       "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", *ca, "-shortest", "-f", "webm" if base.suffix == ".webm" else "mp4",
                       *([] if base.suffix == ".webm" else ["-movflags", "+faststart"]), part]
                r = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
                if r.returncode != 0:
                    raise RuntimeError((r.stderr or "ffmpeg failed").strip()[-300:])
                os.replace(part, out)
                j["status"] = "done"
            except Exception as e:  # noqa
                j["status"], j["error"] = "error", str(e)
        threading.Thread(target=run, daemon=True).start()
        return dict(status="running")

    def cancel_job(self, job):
        job["cancelled"] = True
        fut = job.get("future")
        if fut is not None and fut.cancel():
            job["status"] = "cancelled"
        pr = job.get("proc") or self.procs.get(id(job))
        if pr is not None and pr.poll() is None:
            try:
                pr.kill()
            except OSError:
                pass
        if job["status"] == "queued":
            job["status"] = "cancelled"

    def queue_items(self):
        items = []
        def add(iid, job, extra=""):
            if job["status"] in ("queued", "running"):
                items.append(dict(id=iid, kind=job.get("kind", "job"), name=job.get("name", ""), status=job["status"], pct=job.get("pct", 0),
                                  seconds=int(time.time() - job.get("t0", time.time())), extra=extra))
        with LOCK:
            for t, j in self.jobs.items():
                add("ref:" + t, j)
            for v, o in self.cutjobs.items():
                add("prev:" + v, o["proxy"]); add("cuts:" + v, o["cuts"])
        return items

    def queue_cancel(self, iid=None):
        n = 0
        with LOCK:
            for t, j in self.jobs.items():
                if iid in (None, "ref:" + t) and j["status"] in ("queued", "running"):
                    self.cancel_job(j); n += 1
            for v, o in self.cutjobs.items():
                for nm, j in (("prev:", o["proxy"]), ("cuts:", o["cuts"])):
                    if iid in (None, nm + v) and j["status"] in ("queued", "running"):
                        self.cancel_job(j); n += 1
        return dict(cancelled=n, items=self.queue_items())

    def _job_view(self, job):
        h = None if job.get("hq") else self.hqjobs.get(job.get("tag"))
        return dict(status=job["status"], pct=job.get("pct", 0), meta=job.get("meta"), error=job.get("error"), seconds=int(time.time() - job["t0"]) if job.get("t0") else None,
                    hq=(h["status"] if h else None), hq_pct=(h.get("pct", 0) if h else None), hq_meta=(h.get("meta") if h and h["status"] == "done" else None))

    def _encode(self, job, c, plan, out, meta, px=None):
        px = px or self.cfg["proxy"]
        if job.get("cancelled"):
            job["status"] = "cancelled"
            return
        job["status"] = "running"
        # The picture is left as it is by default: no deinterlacing, no pixel-aspect stretch, and the height cap only acts on clips taller than max_height.
        vf = []
        if px.get("deinterlace", False):
            vf.append("yadif=0:-1:1")
        if px.get("fix_pixel_aspect", False):
            vf.append("scale='trunc(iw*sar/2)*2':ih,setsar=1")           # bake pixel aspect ratio in
        if px.get("max_height"):
            mh = int(px["max_height"])
            vf.append(f"scale=-2:'if(gt(ih,{mh}),{mh},ih)':flags=lanczos")
        vf.append("setpts=N/FRAME_RATE/TB")                           # frame n sits at n/fps from 0: odd AVIs (no packet timestamps, B-frame delay) otherwise start late
        if px["codec"] == "vp9":
            if px.get("quick"):
                codec = ["-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", "-b:v", "0", "-crf", str(max(px["crf"], 30)),
                         "-g", str(px["gop"]), "-pix_fmt", "yuv420p"]
            else:                                                      # the good copy (also the cutter preview, whose crf is raised by its caller)
                codec = ["-c:v", "libvpx-vp9", "-deadline", "good", "-cpu-used", "2", "-row-mt", "1", "-b:v", "0", "-crf", str(px["crf"]),
                         "-g", str(px["gop"]), "-pix_fmt", "yuv420p"]
            fmt = "webm"
        else:
            codec = ["-c:v", "libx264", "-preset", str(px.get("preset", "medium")), "-crf", str(px["crf"]), "-g", str(px["gop"]),
                     "-keyint_min", str(px["gop"]), "-sc_threshold", "0", "-pix_fmt", "yuv420p",
                     "-movflags", "+faststart"]
            fmt = "mp4"
        vs = ["-fps_mode", "passthrough"] if self.ff_new else ["-vsync", "0"]
        part = str(out) + ".part"
        # Never put "-ss 0" before -i: on some AVIs (B-frames, no packet timestamps) it lands on the SECOND keyframe and drops the first ~4 s.
        # "accurate_seek": true in the proxy settings seeks after -i instead (decodes from the start: slower, but exact on such files).
        ss_arg = [] if plan["ss"] < 0.001 else ["-ss", f"{plan['ss']:.6f}"]
        ss_in, ss_out = ([], ss_arg) if px.get("accurate_seek") else (ss_arg, [])
        cmd = ["ffmpeg", "-hide_banner", "-y", "-loglevel", "error", "-progress", "pipe:1", "-nostats",
               *ss_in, "-i", c["path"], *ss_out, "-frames:v", str(plan["n"]),
               "-an", "-sn", "-dn", "-vf", ",".join(vf), *vs, *codec, "-f", fmt, part]
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace")
            job["proc"] = p
            tail = []

            def drain():       # stderr MUST be read while ffmpeg runs: a damaged file that logs a lot fills the pipe and ffmpeg then blocks for ever at 0%
                for line in p.stderr:
                    tail.append(line)
                    del tail[:-30]
            th = threading.Thread(target=drain, daemon=True); th.start()
            for line in p.stdout:
                if line.startswith("frame="):
                    try:
                        job["pct"] = min(99, int(100 * int(line.split("=")[1]) / plan["n"]))
                    except (ValueError, ZeroDivisionError):
                        pass
            rc = p.wait(); th.join(timeout=5)
            if job.get("cancelled"):
                job["status"], job["error"] = "cancelled", "cancelled"
                try:
                    os.remove(part)
                except OSError:
                    pass
                return
            if rc != 0:
                raise RuntimeError("".join(tail).strip()[-400:] or "ffmpeg failed")
            os.replace(part, out)
            pr = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
                                 "-show_entries", "stream=width,height,r_frame_rate,nb_read_packets",
                                 "-of", "json", str(out)], capture_output=True, text=True)
            st = json.loads(pr.stdout)["streams"][0]
            a, b = st["r_frame_rate"].split("/")
            fps = float(a) / float(b)
            frames = int(st["nb_read_packets"])
            m = dict(kind="video", url=f"/proxy/{out.name}", fps=fps, w=st["width"], h=st["height"],
                     frames=frames, t0=plan["S2"], duration=frames / fps, src_fps=plan["fps"],
                     src_frame0=plan["src0"])
            meta.write_text(json.dumps(m))
            job["meta"], job["pct"], job["status"] = m, 100, "done"
        except Exception as e:  # noqa
            msg = ("FFmpeg was not found: install it and add it to PATH (see the README Quick start), then restart this tool. Check with: ffmpeg -version"
                   if isinstance(e, FileNotFoundError) else str(e))
            job["status"], job["error"] = ("cancelled", "cancelled") if job.get("cancelled") else ("error", msg)
            try:
                os.remove(part)
            except OSError:
                pass

    def clear_cache(self):
        busy = {j["key"] for j in [*self.jobs.values(), *self.hqjobs.values(), *self.cuthq.values()] if j["status"] in ("queued", "running")}
        n = size = 0
        for p in self.proxy_dir.iterdir():
            if p.is_file() and not any(k in p.name for k in busy):
                size += p.stat().st_size
                p.unlink()
                n += 1
        self.jobs = {t: j for t, j in self.jobs.items() if j["status"] in ("queued", "running")}
        self.hqjobs = {t: j for t, j in self.hqjobs.items() if j["status"] in ("queued", "running")}
        self.cuthq = {t: j for t, j in self.cuthq.items() if j["status"] in ("queued", "running")}
        return dict(removed=n, bytes=size)


# ----------------------------------------------------------------------------- http
MIME = {".mp4": "video/mp4", ".webm": "video/webm", ".js": "text/javascript", ".css": "text/css",
        ".html": "text/html; charset=utf-8", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}


class Handler(BaseHTTPRequestHandler):
    app = None
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    # -- helpers
    def _json(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def _thumb(self, path, height=72):
        import io
        try:
            from PIL import Image, ImageOps
            with Image.open(path) as im:
                im = ImageOps.exif_transpose(im).convert("RGB")
                im.thumbnail((height * 3, height))
                buf = io.BytesIO(); im.save(buf, "JPEG", quality=80)
            data = buf.getvalue()
        except Exception:
            return self._json({"error": "cannot read image"}, 415)
        self.send_response(200); self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data))); self.send_header("Cache-Control", "max-age=300")
        self.end_headers(); self.wfile.write(data)

    def _file(self, path, ctype=None, cache=True, validate=False):
        """validate=True: the browser re-checks (ETag from modified time + size) every time instead of trusting a cached copy, so a photo or thumbnail
        that was replaced or deleted and re-imported under the same tag never shows the old picture."""
        try:
            stt = os.stat(path); size = stt.st_size
        except OSError:
            return self._json({"error": "not found"}, 404)
        etag = f'W/"{stt.st_mtime_ns:x}-{size:x}"'
        if validate and not self.headers.get("Range") and self.headers.get("If-None-Match") == etag:
            self.send_response(304); self.send_header("ETag", etag); self.send_header("Cache-Control", "no-cache"); self.end_headers()
            return
        ctype = ctype or MIME.get(Path(path).suffix.lower()) or mimetypes.guess_type(path)[0] or "application/octet-stream"
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range")
        if rng:
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
            if m:
                a, b = m.groups()
                if a == "" and b:
                    start = max(0, size - int(b))
                elif a:
                    start = int(a)
                    end = min(int(b), size - 1) if b else size - 1
                    if not b and ctype.startswith(("video/", "audio/")):
                        # An open-ended range ("from here to the end") keeps a connection busy for as long as the browser sits on it.
                        # Many reference videos doing that use up the browser's ~6 connections per host and every later seek / load queues forever.
                        end = min(end, start + RANGE_CHUNK - 1)
                code = 206
        if start > end or start >= size:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if validate:
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
        else:
            self.send_header("Cache-Control", "max-age=3600" if cache else "no-store")
        self.end_headers()
        try:
            with open(path, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    buf = f.read(min(1 << 16, left))
                    if not buf:
                        break
                    self.wfile.write(buf)
                    left -= len(buf)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    # -- routes
    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        app = self.app
        p = unquote(u.path)
        if p == "/":
            return self._file(APP / "static" / "index.html", cache=False)
        if p.startswith("/static/"):
            f = (APP / "static" / p[8:]).resolve()
            if APP / "static" in f.parents and f.is_file():
                return self._file(f, cache=False)
            return self._json({"error": "not found"}, 404)
        if p.startswith("/proxy/"):
            f = (app.proxy_dir / Path(p[7:]).name)
            return self._file(f)
        if p == "/media":
            tag = q.get("tag", "")
            item = app.ref_clip(tag) if q.get("role") != "target" else (app.targets.get(tag) or app.rtargets.get(tag))
            if not item or not item["path"] or not os.path.exists(item["path"]):
                return self._json({"error": "file not found"}, 404)
            return self._file(item["path"], validate=True)
        if p == "/api/results":
            return self._json(app.result_files())
        if p == "/api/init":
            s = app.state["settings"]
            clips = [dict(tag=c["tag"], operator=c["operator"], medium=c["medium"], start=c["start"], end=c["end"],
                          unc=c["unc_raw"], fps=c["fps"], exists=c["exists"],
                          lat=c["lat"], lon=c["lon"], d4=c["d4"], d16=c["d16"], faces=c["faces"], local=bool(c.get("local"))) for c in
                     [*(app.clips[t] for t in app.clip_order), *app.local_refs().values()]]
            geo = dict(lat=app.cfg["wtc_lat"], lon=app.cfg["wtc_lon"], rot=app.cfg["grid_rotation"])
            return self._json(dict(geo=geo, settings=s, clips=clips, refview=app.state.get("refview", {}), targets=app.target_views(), reasons=app.reasons,
                                   title=app.u_title[0][:300] if app.u_title else "", sheet_status=getattr(app, "sheet_status", {})))
        if p == "/api/events":
            faces = {}
            app.events = face_charts.load_faces(str(app.events_dir))        # re-read every time, so charts.csv/settings.csv changes show after a page reload
            for f, d in app.events.items():
                tpl = app.templates.get(f)
                rows = d["rows"]
                if tpl:                                          # states are worked out over the circled rows when a template exists
                    circ = re.findall(r'data-row="([A-Z]\d+)"', tpl)
                    rows = [r for r in d["rows"] if r in circ] or d["rows"]
                fs = face_charts.face_states(d, rows)
                lanes = {r: sorted([e["t0"], e["t1"], e["state"]] for e in d["events"].get(r, []) if e["state"] in ("smoke", "fire")) for r in d["rows"]}
                faces[f] = dict(rows=fs["rows"], windows=fs["windows"], impacts=d.get("impacts"), template=tpl, lanes=lanes, laneRows=d["rows"], ignored=d.get("ignore") or [], moments=d.get("moments") or [], nodata={r: v for r, v in (d.get("nodata") or {}).items() if v})
            ex = {}
            exdir = app.examples_dir
            if exdir.is_dir():
                for fp in sorted(exdir.iterdir()):
                    m = re.fullmatch(r"(?:wtc1-)?(north|east|south|west)_(\d+)(?:_(\d\d)-(\d\d)-(\d\d))?(?:_.*)?\.(png|jpe?g|webp)", fp.name, re.I)
                    if m:       # several photos may share a state id (it recurs later in the chart): the time in the name says which occurrence each one is for
                        t = int(m[3]) * 3600 + int(m[4]) * 60 + int(m[5]) if m[3] else None
                        ex.setdefault(m[1].lower(), {}).setdefault(int(m[2]), []).append(dict(url="/events/examples/" + urllib.parse.quote(fp.name), t=t))
            return self._json(dict(faces=faces, examples=ex))
        if p.startswith("/events/examples/"):
            f = app.examples_dir / Path(p).name
            return self._file(f, validate=True) if f.is_file() else self._json({"error": "not found"}, 404)
        if p.startswith("/events/"):
            f = (app.events_dir / Path(p[8:]).name)
            if f.suffix.lower() == ".svg" and f.is_file():
                return self._file(f)
            return self._json({"error": "not found"}, 404)
        if p == "/api/fs/list":
            try:
                return self._json(app.fs_list(q.get("path", ""), q.get("mode", "video")))
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
        if p == "/api/target/preview":
            try:
                return self._json(app.target_preview(q.get("tag", "")))
            except ValueError as e:
                return self._json({"error": str(e)}, 404)
        if p == "/api/video/status":
            try:
                return self._json(app.video_status(q.get("id", ""), hq=bool(q.get("hq"))))
            except ValueError as e:
                return self._json({"error": str(e)}, 404)
        if p == "/api/import/thumb":
            f = app.import_thumb_path(q.get("file", ""))
            if not f:
                return self._json({"error": "not found"}, 404)
            return self._thumb(f)
        if p == "/thumbs":
            f = app.thumb_dir / Path(q.get("name", "")).name
            return self._file(f, validate=True) if f.is_file() else self._json({"error": "not found"}, 404)
        if p == "/thumb":                      # a thumbnail made from the photo file itself, so it can never be another photo's picture
            f = app.local_thumb(q.get("tag", ""))
            return self._file(f, validate=True) if f else self._json({"error": "not found"}, 404)
        if p == "/api/import/next":
            return self._json(dict(next=app.next_number(q.get("prefix", "").strip()) if q.get("prefix", "").strip() else 1))
        if p == "/api/target/info":
            try:
                return self._json(app.target_info(q.get("tag", "")))
            except Exception as e:  # noqa
                return self._json({"error": str(e)}, 400)
        if p == "/api/unlock/info":
            try:
                return self._json(app.unlock_info(q.get("tag", "")))
            except Exception as e:  # noqa
                return self._json({"error": str(e)}, 400)
        if p == "/api/targets":
            return self._json(dict(targets=app.target_views()))
        if p == "/api/proxy/status":
            tags = [t for t in q.get("tags", "").split("|") if t]
            return self._json({t: app.ensure_proxy(t, retry=bool(q.get("retry"))) for t in tags})
        if p == "/api/queue":
            return self._json(dict(items=app.queue_items()))
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        app = self.app
        p = urlparse(self.path).path
        if p == "/api/import/upload":              # raw file body: photos chosen in the browser's own file dialog
            q = {k: x[0] for k, x in parse_qs(urlparse(self.path).query).items()}
            n = int(self.headers.get("Content-Length") or 0)
            data = self.rfile.read(n) if n else b""
            try:
                app.stage_file(q.get("sid", ""), q.get("name", "photo"), data)
                return self._json(dict(ok=True))
            except Exception as e:  # noqa
                return self._json({"error": str(e)}, 400)
        d = self._body()
        try:
            if p == "/api/bracket":
                app.set_bracket(d["tag"], d["kind"], d.get("lo"), d.get("hi"), d.get("events"))
            elif p == "/api/bracket/clear":
                app.clear_bracket(d["tag"])
            elif p == "/api/ignore":
                app.set_ignore(d["tag"], d["ignore"])
            elif p == "/api/align":
                app.set_aligned(d["tag"], d["time"], d["unc"], d.get("refs", []), d.get("notes", ""), d.get("match"), d.get("bound"))
            elif p == "/api/unalign":
                app.unalign(d["tag"])
            elif p == "/api/unlock":
                app.set_unlock(d["tag"], d.get("on", True))
            elif p == "/api/settings":
                app.set_settings(d)
                return self._json(dict(ok=True, settings=app.state["settings"], targets=app.target_views()))
            elif p == "/api/import/scan":
                return self._json(app.import_scan(d))
            elif p == "/api/bracket/batch":
                app.set_bracket_many(d["tags"], d["kind"], d.get("lo"), d.get("hi"), d.get("events"))
            elif p == "/api/fs/native":
                return self._json(app.native_pick(d.get("mode", "video")))
            elif p == "/api/sheet/update":
                with LOCK:
                    rep = app.refresh_sheets(force=bool(d.get("force")))
                    if not app.cfg.get("aligned_sheet_url") and not app.cfg.get("unaligned_sheet_url"):
                        rep["problems"].append("No sheet address set: add aligned_sheet_url / unaligned_sheet_url to config.json (or export the sheets to the CSV paths yourself and press this again).")
                    app.load_csvs()
                    app.flush_export()
                    rep["status"] = app.sheet_status
                    rep["superseded"] = list(app.superseded)
                    rep["imported_now_in_sheet"] = list(app.import_now_in_sheet)
                return self._json(rep)
            elif p == "/api/rotate":
                app.rotate_photo(d["tag"])
            elif p == "/api/align/batch":
                app.set_aligned_many(d["items"])
            elif p == "/api/remove":
                app.remove_target(d["tag"])
            elif p == "/api/marks":
                app.set_marks(d["tag"], d.get("marks", []))
            elif p == "/api/waypoints":
                app.set_waypoints(d["tag"], d.get("waypoints", []))
            elif p == "/api/queue/cancel":
                return self._json(app.queue_cancel(d.get("id")))
            elif p == "/api/video/open":
                return self._json(app.video_open(d))
            elif p == "/api/video/split":
                new = app.video_split(d)
                ex, df = app._existing_cuts((app.targets.get(d["tag"]) or app.rtargets[d["tag"]])["path"])
                return self._json(dict(ok=True, new=new, existing=ex, defaults=df, targets=app.target_views()))
            elif p == "/api/proxy/drop":                   # the page now plays the good copy: the quick one can go
                app.drop_quick(d.get("tag", ""))
                return self._json(dict(ok=True))
            elif p == "/api/audio":
                return self._json(app.audio_copy(d.get("tag", ""), d.get("role", "ref"), d.get("src", "")))
            elif p == "/api/refview":                     # brightness / contrast for one reference clip (view only); defaults remove the entry
                tag = d["tag"]; b, c = round(float(d.get("b", 1)), 2), round(float(d.get("c", 1)), 2)
                with LOCK:
                    rv = app.state.setdefault("refview", {})
                    before = rv.get(tag)
                    if b == 1 and c == 1: rv.pop(tag, None)
                    else: rv[tag] = dict(b=b, c=c)
                    app.save_state("refview", tag, before, rv.get(tag))
                return self._json(dict(ok=True))
            elif p == "/api/target/edit":
                r = app.edit_details(d)
                return self._json(dict(ok=True, **r, targets=app.target_views()))
            elif p == "/api/video/setframes":
                app.video_setframes(d)
                return self._json(dict(ok=True, targets=app.target_views()))
            elif p == "/api/video/merge":
                keep = app.video_merge(d)
                ex, df = app._existing_cuts((app.targets.get(keep) or app.rtargets[keep])["path"])
                return self._json(dict(ok=True, keep=keep, existing=ex, defaults=df, targets=app.target_views()))
            elif p == "/api/video/commit":
                tags = app.video_commit(d)
                return self._json(dict(ok=True, tags=tags, targets=app.target_views()))
            elif p == "/api/import/commit":
                tags, moved = app.import_commit(d)
                return self._json(dict(ok=True, tags=tags, moved=moved, targets=app.target_views()))
            elif p == "/api/results/open":
                return self._json(app.open_result(d.get("name")))
            elif p == "/api/cache/clear":
                return self._json(app.clear_cache())
            else:
                return self._json({"error": "not found"}, 404)
            return self._json(dict(ok=True, targets=app.target_views()))
        except Exception as e:  # noqa
            import traceback; traceback.print_exc()       # shown in the console window: a plain message is not enough to find a bug
            return self._json({"error": str(e)}, 400)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(APP / "config.json"))
    ap.add_argument("--media-root")
    ap.add_argument("--port", type=int)
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    cpath = Path(a.config).resolve()
    if cpath.exists():
        user = json.loads(cpath.read_text(encoding="utf-8"))
        px = user.pop("proxy", {})
        cfg.update(user)
        cfg["proxy"].update(px)
    cfg["_base"] = str(cpath.parent if cpath.exists() else APP)
    if a.media_root:
        cfg["media_root"] = a.media_root
    if a.port:
        cfg["port"] = a.port
    app = App(cfg)
    rp = app.sheet_report
    for u in rp["updated"]:
        print(f"sheet: downloaded {u['sheet']} ({u['rows']} rows, was {u['was']})")
    for n in rp["unchanged"]:
        print(f"sheet: {n} unchanged")
    for x in rp["problems"]:
        print("sheet WARNING:", x)
    if app.superseded:
        print(f"sheet: {len(app.superseded)} clip(s) now on the aligned sheet, hidden from the unaligned list")
    Handler.app = app
    srv = ThreadingHTTPServer(("127.0.0.1", cfg["port"]), Handler)
    srv.daemon_threads = True
    url = f"http://127.0.0.1:{cfg['port']}/"
    print(f"{len(app.clips)} reference clips, {len(app.targets)} targets loaded. Open {url}")
    if not a.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if getattr(app, "_exp_timer", None):
            app.flush_export()                            # a change made in the last moment still reaches the files


if __name__ == "__main__":
    main()
