#!/usr/bin/env python3
"""Make Radarr and Sonarr imports play directly on TVs without DTS support (e.g. LG), without transcoding.

For every movie/episode file Radarr or Sonarr imported since CONVERT_SINCE:
  * DTS audio tracks (DTS, DTS-HD MA, DTS:X, ...) are re-encoded to E-AC-3 (DD+);
    video and every other stream are copied untouched.
  * Image subtitles (PGS/VobSub, from discs) are dropped: Plex can only burn them
    into the picture, which means re-encoding the whole video. Text replacements
    come from Bazarr. Set STRIP_IMAGE_SUBS=0 to keep them.
  * Text subtitles (SRT/ASS/WebVTT) in SIDECAR_LANGS (default eng,pol) are extracted
    next to the video as sidecar .srt files, so the TV renders them itself instead of
    Plex burning them in.

The original file is replaced atomically only after the output has been checked.
Afterwards Radarr/Sonarr rescan the item and Plex refreshes the folder.

Usage:
  convert.py            poll Radarr and Sonarr forever (container default)
  convert.py once PATH  process a single file, no Radarr/Plex calls
"""
import datetime
import json
import logging
import os
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

RADARR_URL = os.environ.get("RADARR_URL", "http://radarr:7878/radarr").rstrip("/")
RADARR_API_KEY = os.environ.get("RADARR_API_KEY", "")
SONARR_URL = os.environ.get("SONARR_URL", "http://sonarr:8989/sonarr").rstrip("/")
SONARR_API_KEY = os.environ.get("SONARR_API_KEY", "")
PLEX_URL = os.environ.get("PLEX_URL", "").rstrip("/")
PLEX_TOKEN = os.environ.get("PLEX_TOKEN", "")
CONVERT_SINCE = os.environ.get("CONVERT_SINCE", "")
POLL_SECONDS = int(os.environ.get("POLL_MINUTES", "5")) * 60
WORK_DIR = os.environ.get("WORK_DIR", "/data/.dts-converter")
DRY_RUN = os.environ.get("DRY_RUN", "") == "1"
STRIP_IMAGE_SUBS = os.environ.get("STRIP_IMAGE_SUBS", "1") != "0"
# only these subtitle languages get a sidecar .srt (empty = all); others stay embedded
SIDECAR_LANGS = {l.strip() for l in os.environ.get("SIDECAR_LANGS", "eng,pol").split(",") if l.strip()}
MAX_ATTEMPTS = 2

TEXT_SUBS = {"subrip", "ass", "ssa", "webvtt", "mov_text", "text"}
IMAGE_SUBS = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"}
STATE_FILE = os.path.join(WORK_DIR, "state.json")

log = logging.getLogger("dts-converter")


# --------------------------------------------------------------------------- media


def probe(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format", path],
        check=True, capture_output=True, text=True,
    ).stdout
    return json.loads(out)


def streams_of(info, kind):
    return [s for s in info["streams"] if s.get("codec_type") == kind]


def has_dts(info):
    return any(s.get("codec_name") == "dts" for s in streams_of(info, "audio"))


def image_subs(info):
    if not STRIP_IMAGE_SUBS:
        return []
    return [s for s in streams_of(info, "subtitle") if s.get("codec_name") in IMAGE_SUBS]


def sidecar_name(movie_path, sub, used):
    base = os.path.splitext(movie_path)[0]
    tags = sub.get("tags", {})
    disp = sub.get("disposition", {})
    title = (tags.get("title") or "").lower()
    parts = [tags.get("language") or "und"]
    if disp.get("forced") or "forced" in title:
        parts.append("forced")
    elif disp.get("hearing_impaired") or "sdh" in title:
        parts.append("sdh")
    name = f"{base}.{'.'.join(parts)}.srt"
    n = 2
    while name in used:
        name = f"{base}.{'.'.join(parts)}.{n}.srt"
        n += 1
    used.add(name)
    return name


def missing_sidecars(path, info):
    """Text subtitle streams whose sidecar .srt does not exist yet."""
    used, todo = set(), []
    for sub in streams_of(info, "subtitle"):
        if sub.get("codec_name") not in TEXT_SUBS:
            continue
        if SIDECAR_LANGS and sub.get("tags", {}).get("language", "und") not in SIDECAR_LANGS:
            continue
        target = sidecar_name(path, sub, used)
        if not os.path.exists(target):
            todo.append((sub, target))
    return todo


def audio_args(info):
    args = []
    for i, s in enumerate(streams_of(info, "audio")):
        if s.get("codec_name") != "dts":
            continue
        channels = min(int(s.get("channels") or 6), 6)
        layout = {1: "1.0", 2: "2.0", 6: "5.1"}.get(channels, f"{channels}ch")
        lang = s.get("tags", {}).get("language", "und")
        args += [
            f"-c:a:{i}", "eac3",
            f"-b:a:{i}", "1024k" if channels > 2 else "256k",
            f"-ac:a:{i}", str(channels),
            f"-metadata:s:a:{i}", f"title=DD+ {layout} (from {s.get('profile') or 'DTS'})",
            f"-metadata:s:a:{i}", f"language={lang}",
        ]
    return args


def run_ffmpeg(args):
    cmd = ["nice", "-n", "10", "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y", *args]
    subprocess.run(cmd, check=True)


def remux(path, info):
    """Write a copy without DTS audio and image subtitles to WORK_DIR, verify it, then
    atomically replace the original."""
    os.makedirs(WORK_DIR, exist_ok=True)
    src_stat = os.stat(path)
    need = src_stat.st_size * 1.05 + 20 * 1024**3
    free = shutil.disk_usage(WORK_DIR).free
    if free < need:
        raise RuntimeError(f"not enough free space ({free / 1e9:.0f} GB free, need {need / 1e9:.0f} GB)")

    drop = {s["index"] for s in image_subs(info)}
    keep_subs = [s for s in streams_of(info, "subtitle") if s["index"] not in drop]
    sub_maps = [arg for s in keep_subs for arg in ("-map", f"0:{s['index']}")]
    tmp = os.path.join(WORK_DIR, "converting.mkv")
    started = time.monotonic()
    try:
        run_ffmpeg([
            "-i", path,
            "-map", "0:v", "-map", "0:a", *sub_maps, "-map", "0:t?",
            "-map_metadata", "0", "-map_chapters", "0",
            "-c", "copy", *audio_args(info),
            "-max_muxing_queue_size", "4096",
            tmp,
        ])
        out = probe(tmp)
        expected = {"video": len(streams_of(info, "video")), "audio": len(streams_of(info, "audio")),
                    "subtitle": len(keep_subs)}
        for kind, n in expected.items():
            if len(streams_of(out, kind)) != n:
                raise RuntimeError(f"{kind} stream count {len(streams_of(out, kind))}, expected {n}")
        if has_dts(out):
            raise RuntimeError("output still contains DTS")
        if drop and any(s.get("codec_name") in IMAGE_SUBS for s in streams_of(out, "subtitle")):
            raise RuntimeError("output still contains image subtitles")
        d_in, d_out = float(info["format"]["duration"]), float(out["format"]["duration"])
        if abs(d_in - d_out) > 2:
            raise RuntimeError(f"duration changed: {d_in:.1f}s -> {d_out:.1f}s")
        now = os.stat(path)
        if (now.st_size, now.st_mtime) != (src_stat.st_size, src_stat.st_mtime):
            raise RuntimeError("source changed during conversion")
        shutil.copymode(path, tmp)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    log.info("remuxed in %.0f min (dts=%s, image subs dropped=%d): %s",
             (time.monotonic() - started) / 60, has_dts(info), len(drop), path)


def extract_subs(path, todo):
    """Write all sidecars in one read of the file, via .part files so an interrupted run
    never leaves a half-written sidecar behind."""
    args = ["-i", path]
    for sub, target in todo:
        args += ["-map", f"0:{sub['index']}", "-c:s", "srt", "-f", "srt", target + ".part"]
    try:
        run_ffmpeg(args)
        for _, target in todo:
            os.replace(target + ".part", target)
            log.info("extracted subtitle %s", os.path.basename(target))
    finally:
        for _, target in todo:
            if os.path.exists(target + ".part"):
                os.remove(target + ".part")


def process_file(path):
    """Returns True when the file was changed."""
    info = probe(path)
    dts, images, subs = has_dts(info), image_subs(info), missing_sidecars(path, info)
    if not (dts or images or subs):
        return False
    log.info("%s: dts=%s, image subs to drop=%d, sidecars to extract=%d%s",
             path, dts, len(images), len(subs), " (dry run)" if DRY_RUN else "")
    if DRY_RUN:
        return False
    if dts or images:
        remux(path, info)
        # dropping streams renumbers the rest, so take subtitle indices from the new file
        subs = missing_sidecars(path, probe(path))
    if subs:
        extract_subs(path, subs)
    return True


# --------------------------------------------------------------------------- services


def http(method, url, headers=None, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    if data:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def radarr(method, path, body=None):
    raw = http(method, f"{RADARR_URL}/api/v3/{path}", {"X-Api-Key": RADARR_API_KEY}, body)
    return json.loads(raw) if raw else None


def sonarr(method, path, body=None):
    raw = http(method, f"{SONARR_URL}/api/v3/{path}", {"X-Api-Key": SONARR_API_KEY}, body)
    return json.loads(raw) if raw else None


def plex_refresh(folder):
    if not (PLEX_URL and PLEX_TOKEN):
        return
    token = urllib.parse.urlencode({"X-Plex-Token": PLEX_TOKEN})
    root = ET.fromstring(http("GET", f"{PLEX_URL}/library/sections?{token}"))
    for section in root.iter("Directory"):
        for loc in section.iter("Location"):
            if (folder + "/").startswith(loc.get("path").rstrip("/") + "/"):
                q = urllib.parse.urlencode({"path": folder, "X-Plex-Token": PLEX_TOKEN})
                http("GET", f"{PLEX_URL}/library/sections/{section.get('key')}/refresh?{q}")
                log.info("plex refresh requested for %s", folder)
                return


def movie_candidates(since):
    """Movie files imported since `since` that Radarr reports with DTS audio or text/image subtitles."""
    for movie in radarr("GET", "movie"):
        mf = movie.get("movieFile")
        if not mf or mf.get("dateAdded", "") < since:
            continue
        mi = mf.get("mediaInfo") or {}
        codecs = [mi.get("audioCodec") or ""] + [a.get("codec") or "" for a in mi.get("audioStreams") or []]
        sub_formats = {s.get("format") for s in mi.get("subtitleStreams") or []}
        subs = sub_formats & TEXT_SUBS or (STRIP_IMAGE_SUBS and sub_formats & IMAGE_SUBS)
        if any("DTS" in c for c in codecs) or subs:
            rescan = {"name": "RescanMovie", "movieId": movie["id"]}
            yield mf["dateAdded"], os.path.join(movie["path"], mf["relativePath"]), radarr, rescan


def episode_candidates(since):
    """Episode files imported since `since`. Sonarr doesn't report per-track codecs, so every file
    is probed once; the result is remembered in the state file."""
    if not SONARR_API_KEY:
        return
    for series in sonarr("GET", "series"):
        if not series.get("statistics", {}).get("episodeFileCount"):
            continue
        rescan = {"name": "RescanSeries", "seriesId": series["id"]}
        for ef in sonarr("GET", f"episodefile?seriesId={series['id']}"):
            if ef.get("dateAdded", "") >= since:
                yield ef["dateAdded"], ef["path"], sonarr, rescan


def candidates(since):
    """Newest first, so fresh imports are handled before an old-library backfill."""
    found = list(movie_candidates(since)) + list(episode_candidates(since))
    return sorted(found, key=lambda c: c[0], reverse=True)


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    os.makedirs(WORK_DIR, exist_ok=True)
    with open(STATE_FILE + ".tmp", "w") as f:
        json.dump(state, f, indent=1)
    os.replace(STATE_FILE + ".tmp", STATE_FILE)


def poll_once(state):
    """Returns True after changing a file, so the caller re-polls at once and new imports
    don't wait behind a long backfill."""
    for _, path, arr, rescan in candidates(CONVERT_SINCE):
        if not os.path.exists(path):
            continue
        st = os.stat(path)
        key = f"{path}|{st.st_size}|{int(st.st_mtime)}"
        entry = state.get(key, {})
        if entry.get("done") or entry.get("attempts", 0) >= MAX_ATTEMPTS:
            continue
        try:
            changed = process_file(path)
            if DRY_RUN:
                continue  # don't mark as done, or the real run would skip it
            state[key] = {"done": True}
            if changed:
                save_state(state)
                arr("POST", "command", rescan)
                plex_refresh(os.path.dirname(path))
                return True
        except Exception as exc:  # keep polling other files
            entry["attempts"] = entry.get("attempts", 0) + 1
            entry["error"] = str(exc)
            state[key] = entry
            log.error("failed (%d/%d) %s: %s", entry["attempts"], MAX_ATTEMPTS, path, exc)
        save_state(state)
    return False


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    if len(sys.argv) == 3 and sys.argv[1] == "once":
        process_file(sys.argv[2])
        return
    if not (RADARR_API_KEY and CONVERT_SINCE):
        sys.exit("RADARR_API_KEY and CONVERT_SINCE must be set")
    datetime.date.fromisoformat(CONVERT_SINCE[:10])  # fail fast on a bad date
    log.info("watching Radarr%s imports since %s, every %ds%s", " and Sonarr" if SONARR_API_KEY else "",
             CONVERT_SINCE, POLL_SECONDS, " (dry run)" if DRY_RUN else "")
    state = load_state()
    while True:
        try:
            if poll_once(state):
                continue
        except Exception as exc:
            log.error("poll failed: %s", exc)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
