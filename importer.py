"""
importer.py - photo import helpers (needs Pillow for EXIF + thumbnails; the rest of the tool does not).

  name_prefix("Gerald Moyle (NIST)") -> "GMoyle"      (same rule as the Google Sheets tag formula)
  scan_folder(path)                  -> list of image files with EXIF time / GPS / camera / size
  make_thumb(src, dst, height=64)    -> writes <tag>_thumb.png
  grid_labels(lat, lon, ...)         -> ("E", "ENE") camera direction as seen from the towers, in the tower-local grid
"""
import math
import os
import re

try:
    from PIL import Image, ImageOps
    from PIL.ExifTags import TAGS, GPSTAGS
    HAVE_PIL = True
except Exception:                                    # pragma: no cover
    HAVE_PIL = False

IMG_EXT = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".webp", ".bmp", ".heic"}
LAB16 = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]


def name_prefix(name):
    """First initial + last word of the name, parentheticals dropped, only letters/digits kept."""
    n = re.sub(r"\([^)]*\)", " ", name or "")
    words = [re.sub(r"[^A-Za-z0-9]", "", w) for w in n.split()]
    words = [w for w in words if w]
    if not words:
        return ""
    if len(words) == 1:
        return words[0]
    return words[0][0].upper() + words[-1]


def natural_key(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def _rat(v):
    try:
        return float(v)
    except Exception:
        return float(v[0]) / float(v[1]) if v and v[1] else 0.0


def _dms(v, ref):
    d = _rat(v[0]) + _rat(v[1]) / 60 + _rat(v[2]) / 3600
    return -d if ref in ("S", "W") else d


def read_exif(path):
    out = dict(time=None, date=None, lat=None, lon=None, camera="", width=None, height=None)
    if not HAVE_PIL:
        return out
    try:
        with Image.open(path) as im:
            out["width"], out["height"] = im.size
            ex = im.getexif()
            if not ex:
                return out
            named = {TAGS.get(k, k): v for k, v in ex.items()}
            sub = ex.get_ifd(0x8769)                       # Exif sub-IFD holds DateTimeOriginal
            named.update({TAGS.get(k, k): v for k, v in sub.items()})
            dt = str(named.get("DateTimeOriginal") or named.get("DateTimeDigitized") or named.get("DateTime") or "")
            m = re.match(r"(\d{4}):(\d\d):(\d\d)[ T](\d\d:\d\d:\d\d)", dt)
            if m:
                out["date"] = f"{m[1]}-{m[2]}-{m[3]}"
                out["time"] = m[4]
            out["camera"] = " ".join(str(named.get(k, "")).strip() for k in ("Make", "Model") if named.get(k)).strip()
            gps = ex.get_ifd(0x8825)
            g = {GPSTAGS.get(k, k): v for k, v in gps.items()}
            if "GPSLatitude" in g and "GPSLongitude" in g:
                out["lat"] = round(_dms(g["GPSLatitude"], g.get("GPSLatitudeRef", "N")), 6)
                out["lon"] = round(_dms(g["GPSLongitude"], g.get("GPSLongitudeRef", "E")), 6)
    except Exception:
        pass
    return out


def scan_folder(folder):
    files = []
    for name in sorted(os.listdir(folder), key=natural_key):
        p = os.path.join(folder, name)
        if os.path.isfile(p) and os.path.splitext(name)[1].lower() in IMG_EXT:
            files.append(dict(file=name, size=os.path.getsize(p), **read_exif(p)))
    return files


def make_thumb(src, dst, height=64):
    if not HAVE_PIL:
        return False
    try:
        with Image.open(src) as im:
            im = ImageOps.exif_transpose(im).convert("RGB")
            w = max(1, round(im.width * height / im.height))
            im.resize((w, height), Image.LANCZOS).save(dst, "PNG", optimize=True)
        return True
    except Exception:
        return False


def bearing_deg(lat0, lon0, lat1, lon1):
    """Initial compass bearing from point 0 to point 1, in degrees from true north."""
    p1, p2, dl = math.radians(lat0), math.radians(lat1), math.radians(lon1 - lon0)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def grid_labels(lat, lon, wtc_lat, wtc_lon, rotation):
    """Camera direction from the towers, in the tower-local grid (true bearing minus the grid rotation)."""
    if lat is None or lon is None:
        return "", ""
    g = (bearing_deg(wtc_lat, wtc_lon, lat, lon) - rotation) % 360
    return ["N", "E", "S", "W"][round(g / 90) % 4], LAB16[round(g / 22.5) % 16]
