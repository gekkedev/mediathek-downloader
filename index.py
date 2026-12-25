import concurrent.futures
import ard
from contextlib import contextmanager
from threading import Event, Lock
import gzip
import json
import os
import queue
import re
import shutil
import subprocess
import tkinter as tk
import sys
import tempfile
from functools import lru_cache
from html.parser import HTMLParser
from pathlib import Path
from tkinter import messagebox, ttk
from time import monotonic
from urllib.parse import unquote, urljoin, urlparse
from urllib.request import Request, urlopen

OUTPUT = Path.cwd()
QUEUE_FILE = OUTPUT / ".mediathek-downloader-queue.json"
API = "https://mediathekviewweb.de/api/query"
PAGE_SIZE = 50
CHANNELS = ("ARD", "ZDF", "ARTE", "3sat", "KiKA", "phoenix", "ORF", "SRF",
            "BR", "hr", "MDR", "NDR", "rbb", "SR", "SWR", "WDR", "DW")
QUALITIES = ("Best", "1080p", "720p", "480p")
ZDF_PAGES = (
    "https://www.zdf.de/filme",
    "https://www.zdf.de/serien",
    "https://www.zdf.de/weihnachten-filme-serien-102",
    "https://www.zdf.de/james-bond-filme-collection-100",
)
EVENTS = queue.Queue()
POOL = concurrent.futures.ThreadPoolExecutor(max_workers=2)


def search(query, broadcaster, offset, category):
    queries = []
    if broadcaster:
        queries.append({"fields": ["channel"], "query": broadcaster})
    if query:
        queries.append({"fields": ["title", "topic", "description"], "query": query})
    payload = {
        "queries": queries,
        "sortBy": "timestamp",
        "sortOrder": "desc",
        "future": False,
        "offset": offset,
        "size": PAGE_SIZE,
    }
    if not query and category == "Films":
        payload["duration_min"] = 65 * 60
    request = Request(API, json.dumps(payload).encode(),
                      {"Content-Type": "text/plain"})
    with urlopen(request, timeout=25) as response:
        return json.load(response)["result"]["results"]


class ZDFLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.entries = {}
        self.card = None
        self.title_parts = None
        self.card_text = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if self.card is not None:
            if tag == "abbr" and attrs.get("title") == "Untertitel":
                self.card["has_subtitles"] = True
            if tag == "h3":
                self.title_parts = []
        if tag != "a":
            return
        href = attrs.get("href") or ""
        url = urlparse(urljoin("https://www.zdf.de", href))
        if url.scheme != "https" or url.netloc != "www.zdf.de":
            return
        path = url.path.rstrip("/")
        movie = re.search(r"/([^/]+)-movie-[0-9]+$", path)
        episode = re.fullmatch(r"/video/(?:serien|shows)/([^/]+)/([^/]+)-[0-9]+", path)
        if not movie and not episode:
            return
        slug = (movie.group(1) if movie else episode.group(2))
        if re.search(r"(?:^|-)(?:trailer|teaser|vorschau|making-of)(?:-|$)", slug):
            return
        title = unquote(slug).replace("---", " – ").replace("-", " ").strip().title()
        site = f"https://www.zdf.de{path}"
        row = self.entries.setdefault(site, {
            "title": title, "channel": "ZDF", "url_website": site,
            "catalog_type": "Film" if movie else "Show",
            "topic": episode.group(1).replace("-", " ") if episode else "",
        })
        if attrs.get("data-testid") == "teaser-tile":
            self.card = row
            self.card_text = []

    def handle_data(self, data):
        if self.card is not None:
            self.card_text.append(data)
        if self.title_parts is not None:
            self.title_parts.append(data)

    def handle_endtag(self, tag):
        if self.card is None:
            return
        if tag == "h3" and self.title_parts is not None:
            title = "".join(self.title_parts).strip()
            if title:
                self.card["title"] = title
            self.title_parts = None
        if tag == "a":
            duration = re.search(r"(\d+)\s*Min\.", " ".join(self.card_text))
            if duration:
                self.card["duration"] = int(duration.group(1)) * 60
                self.card.setdefault("has_subtitles", False)
            self.card = None
            self.title_parts = None


def zdf_page(url):
    parser = ZDFLinks()
    with urlopen(url, timeout=12) as response:
        parser.feed(response.read().decode("utf-8"))
    return list(parser.entries.values())


@lru_cache(maxsize=8)
def cached_zdf_page(url, hour):
    return zdf_page(url)


def zdf_title_url(term):
    normalized = term.casefold().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue")
    slug = "-".join(re.findall(r"[a-z0-9]+", normalized))
    if slug and len(slug) <= 150:
        return f"https://www.zdf.de/filme/{slug}-movie-100"


def zdf_catalog(term):
    from time import time

    requested = urlparse(term)
    is_url = requested.scheme == "https" and requested.netloc == "www.zdf.de"
    pages = (requested._replace(query="", fragment="").geturl(),) if is_url else ZDF_PAGES
    matches, errors = {}, []
    words = re.findall(r"\w+", term.casefold())
    for url in pages:
        try:
            entries = cached_zdf_page(url, int(time() // 3600))
        except (OSError, ValueError) as error:
            errors.append(str(error))
            continue
        for item in entries:
            text = f'{item["title"]} {item["topic"]}'.casefold()
            if is_url or all(word in text for word in words):
                matches[item["url_website"]] = item
    if is_url and not matches and not errors:
        parser = ZDFLinks()
        parser.handle_starttag("a", [("href", pages[0])])
        matches.update(parser.entries)
    # ZDF's curated pages omit some films. Only accept a guessed title URL
    # when ZDF actually links to that film on the returned page.
    if not is_url and "://" not in term:
        candidate = zdf_title_url(term)
        if candidate and candidate not in matches:
            try:
                for item in cached_zdf_page(candidate, int(time() // 3600)):
                    if item["url_website"] == candidate:
                        matches[candidate] = item
                        break
            except (OSError, ValueError):
                pass  # Most partial titles have no dedicated page.
    return list(matches.values()), errors


def classify(item):
    if item.get("catalog_type"):
        return item["catalog_type"]
    title = item.get("title", "")
    topic = item.get("topic", "")
    description = item.get("description", "")
    if re.search(r"\b(?:trailer|teaser|making.of|interview)\b", title, re.I):
        return "Other"
    if re.search(r"\b(?:staffel\s+\d+|folge\s+\d+|s\d+\s*/?\s*e\d+|episode\s+\d+)\b",
                 f"{title} {topic}", re.I) or re.search(
                     r"/(?:serien|shows)/", item.get("url_website") or ""):
        return "Show"
    cinema = bool(re.search(
        r"\b(?:kinofilm|kinohit|kinoerfolg|kinostart|kinopremiere|"
        r"blockbuster|in den kinos)\b",
        f"{title} {topic} {description}", re.I,
    ))
    if re.search(r"/filme/|-movie-[0-9]+", item.get("url_website") or ""):
        return "Film"
    if (item.get("duration") or 0) >= 65 * 60 and (
        cinema or re.search(r"spielfilm|fernsehfilm|filme|kino|krimi|tatort|polizeiruf",
                            topic, re.I)
    ):
        return "Film"
    return "Other"


class DownloadStopped(Exception):
    pass


class DownloadControl:
    def __init__(self):
        self.stopped = Event()
        self.lock = Lock()
        self.process = None

    def check(self):
        if self.stopped.is_set():
            raise DownloadStopped()

    def stop(self):
        with self.lock:
            self.stopped.set()
            if self.process is not None and self.process.poll() is None:
                try:
                    self.process.terminate()
                except ProcessLookupError:
                    pass

    @contextmanager
    def popen(self, command, **options):
        if getattr(sys, "frozen", False):
            if sys.platform == "win32":
                options["creationflags"] = subprocess.CREATE_NO_WINDOW
                options.setdefault("stdin", subprocess.DEVNULL)
            elif sys.platform.startswith("linux"):
                env = os.environ.copy()
                original_library_path = env.pop("LD_LIBRARY_PATH_ORIG", None)
                if original_library_path is None:
                    env.pop("LD_LIBRARY_PATH", None)
                else:
                    env["LD_LIBRARY_PATH"] = original_library_path
                options["env"] = env
        with self.lock:
            self.check()
            process = subprocess.Popen(command, **options)
            self.process = process
        try:
            with process:
                yield process
        finally:
            with self.lock:
                self.process = None

    def run(self, command, timeout=None, **options):
        with self.popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options) as process:
            try:
                stdout, stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                raise
            self.check()
            return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def fetch(url, destination, progress=None, control=None):
    if urlparse(url).scheme not in {"https", "http"}:
        raise ValueError("Unsupported media URL")
    temp = destination.with_name(destination.name + ".part")
    try:
        if control:
            control.check()
        with urlopen(url, timeout=15) as source, temp.open("wb") as target:
            if progress is None and not control:
                shutil.copyfileobj(source, target, length=1024 * 1024)
            else:
                length = source.headers.get("Content-Length", "")
                total = int(length) if length.isdigit() else 0
                copied = 0
                last_update = 0
                read = getattr(source, "read1", source.read)
                while chunk := read(1024 * 1024):
                    if control:
                        control.check()
                    target.write(chunk)
                    copied += len(chunk)
                    now = monotonic()
                    if progress and now - last_update >= 0.2:
                        label = f"{copied / (1024 * 1024):.0f} MiB downloaded"
                        progress(min(100, 100 * copied / total) if total else None, label)
                        last_update = now
                if total and copied != total:
                    raise OSError("The video transfer ended early")
                if progress:
                    progress(100, "Video downloaded")
        if control:
            control.check()
        temp.replace(destination)
    finally:
        temp.unlink(missing_ok=True)


def zdf_format_options(quality):
    if quality == "Best":
        return ["--format-sort", "res"]
    height = int(quality[:-1])
    return ["--format-sort", "res", "--format",
            f"bv*[height<={height}]+ba/b[height<={height}]"]


def fits_quality(url, quality, control):
    if quality == "Best":
        return True
    ffprobe = media_tool("ffprobe")
    if not ffprobe:
        raise RuntimeError("FFprobe is required to select the quality of indexed downloads")
    result = control.run(
        [ffprobe, "-v", "error", "-rw_timeout", "12000000", "-select_streams", "v:0",
         "-show_entries", "stream=height", "-of", "csv=p=0", url],
        text=True, timeout=20,
    )
    heights = [int(line.strip()) for line in result.stdout.splitlines()
               if line.strip().isdigit()]
    return result.returncode == 0 and bool(heights) and heights[0] <= int(quality[:-1])


def media_tool(name):
    if not getattr(sys, "frozen", False):
        return shutil.which(name)
    suffix = ".exe" if sys.platform == "win32" else ""
    executable = Path(__file__).with_name("media-tools") / (name + suffix)
    if sys.platform != "win32":
        # PyInstaller extracts data files without their executable bit.
        executable.chmod(0o700)
    return str(executable)


def yt_dlp_command():
    if not getattr(sys, "frozen", False):
        return [sys.executable, "-m", "yt_dlp"]
    ffmpeg_folder = str(Path(media_tool("ffmpeg")).parent)
    media_tool("ffprobe")
    return [media_tool("yt-dlp"), "--ffmpeg-location", ffmpeg_folder]


def download_zdf_page(url, base, subtitles, progress, control, quality):
    with tempfile.TemporaryDirectory(prefix=".mediathek-downloader-", dir=OUTPUT) as folder:
        folder = Path(folder)
        command = [
            *yt_dlp_command(), "--ignore-config", "--no-playlist",
            "--playlist-items", "1", "--no-mtime", "--newline", "--no-colors",
            "--progress", "--progress-delta", "0.3",
            "--progress-template", "download:Mediathek Downloader progress %(progress._percent_str)s",
            "--progress-template", "postprocess:Mediathek Downloader processing",
            "--output", str(folder / "video.%(ext)s"),
            *zdf_format_options(quality),
        ]
        if subtitles:
            command += ["--write-subs", "--sub-langs", "deu,de,de-DE,en,eng",
                        "--sub-format", "vtt/srt/best"]
        from collections import deque

        messages = deque(maxlen=6)
        with control.popen(command + ["--", url], stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                              errors="replace") as process:
            for line in process.stdout:
                match = re.match(r"Mediathek Downloader progress\s+([0-9.]+)%", line)
                if match:
                    progress(float(match.group(1)), "Downloading current stream")
                elif line.startswith("Mediathek Downloader processing"):
                    progress(None, "Processing video")
                elif line.startswith("ERROR:"):
                    messages.append(line.strip())
            returncode = process.wait()
        control.check()
        videos = [file for file in folder.iterdir()
                  if file.stem == "video" and file.suffix in {".mp4", ".mkv", ".webm"}]
        if returncode or not videos:
            raise RuntimeError(messages[-1] if messages else "No playable video found")
        video = base.with_name(base.name + videos[0].suffix)
        videos[0].rename(video)
        tracks = sorted(
            (file for file in folder.iterdir()
             if file.suffix in {".vtt", ".srt", ".xml", ".ttml"}),
            key=lambda file: (file.name.split(".")[1] not in {"deu", "de", "de-DE"},
                              file.name),
        )
        if subtitles and tracks:
            subtitle = base.with_name(base.name + tracks[0].suffix)
            try:
                tracks[0].rename(subtitle)
            except OSError:
                return "Saved"
            return "Saved with subtitles"
        return "Saved"


def resolve_zdf_stream(url, subtitles, control, quality):
    command = [
        *yt_dlp_command(), "--ignore-config", "--no-playlist",
        "--playlist-items", "1", "--no-warnings", "--dump-json",
        *zdf_format_options(quality),
    ]
    if subtitles:
        command += ["--write-subs", "--sub-langs", "deu,de,de-DE,en,eng",
                    "--sub-format", "vtt/srt/best"]
    result = control.run(command + ["--", url], text=True, encoding="utf-8",
                         errors="replace", timeout=120)
    if result.returncode or not result.stdout.strip():
        raise RuntimeError(result.stderr.strip() or "No playable video found")
    return json.loads(result.stdout.splitlines()[0])


class StreamDownloadError(RuntimeError):
    pass


def stream_preview(ffmpeg, inputs, base, duration, progress, control):
    preview = base.with_name(base.name + ".preview.mkv")
    final = base.with_name(base.name + ".mp4")
    command = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-n",
               "-progress", "pipe:1", "-nostats"]
    for source in inputs:
        url = source["url"]
        if urlparse(url).scheme in {"http", "https"}:
            command += ["-rw_timeout", "20000000"]
            headers = source.get("http_headers") or {}
            if headers:
                block = "".join(f"{key}: {value}\r\n" for key, value in headers.items())
                command += ["-headers", block]
        command += ["-i", url]
    video_input = next((i for i, source in enumerate(inputs)
                        if source.get("vcodec") not in {None, "none"}), 0)
    audio_input = next((i for i, source in enumerate(inputs)
                        if source.get("acodec") not in {None, "none"}), 0)
    command += ["-map", f"{video_input}:v:0", "-map", f"{audio_input}:a:0?",
                "-c", "copy", "-flush_packets", "1", "-cluster_time_limit", "1000",
                "-f", "matroska", str(preview)]
    try:
        with tempfile.TemporaryFile() as errors:
            with control.popen(command, stdout=subprocess.PIPE, stderr=errors,
                                  text=True, encoding="utf-8", errors="replace") as process:
                for line in process.stdout:
                    if not line.startswith("out_time_us="):
                        continue
                    elapsed = line.partition("=")[2].strip()
                    if not elapsed.lstrip("-").isdigit():
                        continue
                    elapsed = max(0, int(elapsed) / 1_000_000)
                    percent = min(99.9, elapsed * 100 / duration) if duration else None
                    progress(percent, "Writing playable video")
                result = process.wait()
            control.check()
            if result or not preview.is_file() or not preview.stat().st_size:
                errors.seek(0)
                details = errors.read().decode("utf-8", errors="replace").strip().splitlines()
                raise StreamDownloadError(details[-1] if details else "No video data received")
    except (OSError, RuntimeError, DownloadStopped):
        try:
            preview.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    progress(None, "Finalizing MP4")
    with tempfile.TemporaryDirectory(prefix=".mediathek-remux-", dir=base.parent) as folder:
        temporary = Path(folder) / "video.mp4"
        try:
            result = control.run(
                [ffmpeg, "-nostdin", "-v", "error", "-n", "-i", str(preview),
                 "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
                 "-movflags", "+faststart", str(temporary)],
            )
        except DownloadStopped:
            result = None
        if result is not None and result.returncode == 0:
            try:
                temporary.rename(final)
            except OSError:
                # The completed MKV is still available if publishing the MP4 fails.
                pass
            else:
                try:
                    preview.unlink()
                except OSError:
                    # The completed MP4 is available even if cleanup fails.
                    pass
                return final

    progress(100, "Saved as MKV")
    fallback = base.with_name(base.name + ".mkv")
    try:
        preview.rename(fallback)
    except OSError:
        return preview
    return fallback


def download(item, subtitles, progress, control, quality):
    title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", item["title"])
    stem = title[:140].strip(" .") or "Video"
    if re.fullmatch(r"(?i:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])",
                    stem.split(".", 1)[0].rstrip()):
        stem = "_" + stem
    base = OUTPUT / stem
    suffix = 2
    extensions = (".mp4", ".mkv", ".preview.mkv", ".webm", ".srt", ".vtt", ".ttml", ".xml")
    while any(base.with_name(base.name + ext).exists() for ext in extensions):
        base = OUTPUT / f"{stem} ({suffix})"
        suffix += 1
    ffmpeg = media_tool("ffmpeg")
    subtitle_url = item.get("url_subtitle")
    subtitle_format = None
    if item.get("catalog_type") and not ffmpeg:
        return download_zdf_page(item["url_website"], base, subtitles, progress, control, quality)

    def download_official():
        nonlocal subtitle_url, subtitle_format
        progress(None, "Looking up available streams")
        info = resolve_zdf_stream(item["url_website"], subtitles, control, quality)
        selected = info.get("requested_downloads") or [info]
        media = selected[0].get("requested_formats") or selected
        tracks = info.get("requested_subtitles") or {}
        languages = ("deu", "de", "de-DE", "en", "eng")
        track = next((tracks[language] for language in languages if tracks.get(language)), None)
        if track and track.get("url"):
            subtitle_url = track["url"]
            subtitle_format = track.get("ext")
        return stream_preview(ffmpeg, media, base, info.get("duration"),
                              progress, control)

    use_official = bool(item.get("catalog_type"))
    if not use_official:
        errors = []
        for field in ("url_video_hd", "url_video", "url_video_low"):
            url = item.get(field)
            if not url:
                continue
            try:
                control.check()
                progress(None, "Connecting" if quality == "Best" else f"Checking {quality} limit")
                if not fits_quality(url, quality, control):
                    errors.append(f"No verified video at {quality} or lower")
                    continue
                if ffmpeg:
                    video = stream_preview(ffmpeg, [{"url": url}], base, item.get("duration"),
                                           progress, control)
                else:
                    if urlparse(url).path.lower().endswith((".m3u8", ".mpd")):
                        continue
                    video = base.with_name(base.name + ".mp4")
                    fetch(url, video, progress, control)
                break
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
                control.check()
                errors.append(str(error))
        else:
            control.check()
            website = urlparse(item.get("url_website") or "")
            if (ffmpeg and website.hostname == "www.zdf.de" and "/filme/" in website.path
                    and not item["title"].endswith(")")):
                use_official = True
            else:
                raise RuntimeError(errors[-1] if errors else "No direct video available")

    if use_official:
        try:
            video = download_official()
        except StreamDownloadError:
            control.check()
            progress(None, "Retrying with yt-dlp")
            return download_zdf_page(item["url_website"], base, subtitles, progress, control, quality)

    if subtitles and subtitle_url:
        progress(None, "Downloading subtitles")
        url = subtitle_url
        extension = f".{subtitle_format}" if subtitle_format else Path(urlparse(url).path).suffix.lower()
        base = video.with_suffix("")
        if extension not in {".srt", ".vtt", ".xml", ".ttml"}:
            extension = ".ttml"
        subtitle = base.with_name(base.name + extension)
        try:
            fetch(url, subtitle, control=control)
            ffmpeg = media_tool("ffmpeg")
            if ffmpeg and extension != ".srt":
                srt = base.with_name(base.name + ".srt")
                try:
                    result = control.run(
                        [ffmpeg, "-nostdin", "-v", "error", "-n",
                         "-i", str(subtitle), str(srt)]
                    )
                except DownloadStopped:
                    srt.unlink(missing_ok=True)
                else:
                    if result.returncode == 0:
                        subtitle.unlink()
                    else:
                        srt.unlink(missing_ok=True)
            return "Saved with subtitles"
        except (DownloadStopped, OSError, ValueError):
            return "Saved"
    return "Saved"


def submit(kind, work):
    future = POOL.submit(work)
    future.add_done_callback(lambda completed: EVENTS.put((kind, completed)))


def reset_windows_dll_search():
    if getattr(sys, "frozen", False) and sys.platform == "win32":
        import ctypes

        # Child tools use their own DLLs and the system DLL search path.
        ctypes.windll.kernel32.SetDllDirectoryW(None)


if getattr(sys, "frozen", False) and sys.platform == "darwin":
    # Restore the original Mach-O bytes before any download workers can launch yt-dlp.
    yt_dlp_executable = Path(__file__).with_name("media-tools") / "yt-dlp"
    with gzip.open(yt_dlp_executable.with_suffix(".gz"), "rb") as source, yt_dlp_executable.open("wb") as executable:
        shutil.copyfileobj(source, executable)


if __name__ == "__main__" and sys.argv[1:] == ["--check-media-tools"]:
    reset_windows_dll_search()
    control = DownloadControl()
    checks = (
        ("ffmpeg protocols", [media_tool("ffmpeg"), "-protocols"]),
        ("ffmpeg build configuration", [media_tool("ffmpeg"), "-buildconf"]),
        ("ffprobe", [media_tool("ffprobe"), "-version"]),
        ("yt-dlp", [*yt_dlp_command(), "--ignore-config", "--version"]),
    )
    failed = False
    for tool, command in checks:
        try:
            result = control.run(command, encoding="utf-8", errors="replace", timeout=30)
        except (OSError, subprocess.TimeoutExpired) as error:
            print(f"{tool}: {error}", file=sys.stderr)
            failed = True
            continue
        if result.returncode:
            print(f"{tool}: exited with status {result.returncode}", file=sys.stderr)
            for output in (result.stdout, result.stderr):
                if output.strip():
                    print(output.rstrip(), file=sys.stderr)
            failed = True
        elif tool == "ffmpeg protocols" and "https" not in result.stdout.split():
            print(f"ffmpeg: HTTPS protocol missing\n{result.stdout.rstrip()}", file=sys.stderr)
            failed = True
        elif tool == "ffmpeg build configuration" and "--enable-zlib" not in (
            result.stdout + result.stderr
        ).split():
            print("ffmpeg: zlib support for gzip-compressed playlists is missing", file=sys.stderr)
            failed = True
    sys.exit(int(failed))


root = tk.Tk()
root.title("Mediathek Downloader")
app_icon = tk.PhotoImage(file=Path(__file__).with_name("icon.png"))
root.iconphoto(True, app_icon.subsample(20), app_icon.subsample(40), app_icon.subsample(80))
root.geometry("1160x660")
root.minsize(820, 460)
query = tk.StringVar()
source = tk.StringVar(value="All")
view = tk.StringVar(value="All")
with_subtitles = tk.BooleanVar(value=True)
quality_choice = tk.StringVar(value="Best")
notice = tk.StringVar(value="Loading the library…")
results = []
jobs = {}
offsets = {}
current_query = ""
searching = False
pending_reset = False
running = False
pause_requested = False
active = None
active_control = None

toolbar = ttk.Frame(root, padding=10)
toolbar.pack(fill="x")
entry = ttk.Entry(toolbar, textvariable=query, width=35)
entry.pack(side="left", fill="x", expand=True)
source_picker = ttk.Combobox(toolbar, textvariable=source, state="readonly",
                             values=("All", *CHANNELS), width=13)
source_picker.pack(side="left", padx=5)

panes = ttk.Panedwindow(root, orient="horizontal")
panes.pack(fill="both", expand=True, padx=10)
left, right = ttk.Frame(panes), ttk.Frame(panes)
panes.add(left, weight=3)
panes.add(right, weight=2)
filters = ttk.Frame(left)
filters.pack(fill="x", pady=(0, 6))
ttk.Label(right, text="Download queue").pack(anchor="w", pady=(0, 6))


def table(parent, columns):
    frame = ttk.Frame(parent)
    frame.pack(fill="both", expand=True)
    tree = ttk.Treeview(frame, columns=[name for name, _ in columns],
                        show="headings", selectmode="extended")
    scroll = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
    def update_scroll(first, last):
        scroll.set(first, last)
        if parent is left:
            load_on_scroll(first, last)

    tree.configure(yscrollcommand=update_scroll)
    scroll.pack(side="right", fill="y")
    tree.pack(side="left", fill="both", expand=True)
    for name, width in columns:
        tree.heading(name, text=name)
        tree.column(name, width=width, minwidth=40, stretch=name in {"Title", "Status"})
    return tree


found = table(left, [("Title", 270), ("Source", 60), ("Min", 45),
                     ("Type", 55), ("Subs", 50)])
queued = table(right, [("Title", 170), ("Subs", 45), ("Quality", 64), ("Status", 120)])
progress_text = tk.StringVar(value="No active download")
ttk.Label(right, textvariable=progress_text).pack(anchor="w", pady=(8, 2))
progress_bar = ttk.Progressbar(right, mode="determinate", maximum=100)
progress_bar.pack(fill="x")
search_actions, job_actions = ttk.Frame(left), ttk.Frame(right)
search_actions.pack(fill="x", pady=8)
job_actions.pack(fill="x", pady=8)
library_status = ttk.Frame(root)
library_status.pack(fill="x")
ttk.Label(library_status, text=f"Save folder: {OUTPUT}", padding=(10, 4)).pack(side="left")
ttk.Label(library_status, textvariable=notice, padding=(10, 4)).pack(side="left")


def show_results(append=False):
    if not append:
        found.delete(*found.get_children())
    for index, item in enumerate(results):
        kind = classify(item)
        if view.get() == "Films" and kind != "Film":
            continue
        if view.get() == "Shows" and kind != "Show":
            continue
        if found.exists(str(index)):
            continue
        duration = item.get("duration") or 0
        found.insert("", "end", iid=str(index), values=(
            item["title"], item["channel"], duration // 60 if duration else "—",
            kind, subtitle_availability(item),
        ))


def search_page(reset=True):
    global searching, current_query, pending_reset
    if searching:
        pending_reset |= reset
        return
    selected_source = source.get()
    broadcaster = None if selected_source == "All" else selected_source
    if reset:
        current_query = query.get().strip()
        offsets.clear()
        if not current_query.startswith(("https://www.zdf.de/", ard.PREFIX)):
            offsets[broadcaster] = 0
        results.clear()
        show_results()
    include_zdf = reset and broadcaster in (None, "ZDF") and not current_query.startswith(ard.PREFIX)
    include_ard = reset and (broadcaster in (None, "ARD", "NDR") or current_query.startswith(ard.PREFIX))
    if not offsets and not include_zdf and not include_ard:
        notice.set("No more titles.")
        return
    searching = True
    notice.set(f"Searching for {current_query}…" if current_query else "Loading the library…")
    pages = dict(offsets)
    term = current_query
    category = view.get()

    def load():
        output = {}
        for channel, offset in pages.items():
            try:
                output[channel] = search(term, channel, offset, category)
            except Exception as error:
                output[channel] = str(error)
        catalog, errors = zdf_catalog(term) if include_zdf else ([], [])
        if include_ard:
            try:
                catalog = ard.catalog(term, broadcaster) + catalog
            except (OSError, ValueError, KeyError) as error:
                errors.append(f"ARD: {error}")
        return output, catalog, errors

    submit("search", load)


def catalog_key(item):
    address = urlparse(item.get("url_website") or "")
    if address.hostname in {"www.zdf.de", "zdf.de"}:
        movie = re.search(r"/([^/]+-movie-[0-9]+)(?:/|$)", address.path)
        if movie:
            return "zdf:" + movie.group(1)
    return item.get("id") or item.get("url_website") or (item["channel"], item["title"])


def load_on_scroll(first, last):
    if float(first) > 0 and float(last) >= 0.98 and offsets and not searching:
        root.after_idle(lambda: search_page(False))


def save_queue():
    rows = []
    for key in queued.get_children():
        item, subtitles, quality = jobs[key]
        status = "Waiting" if key == active else queued.set(key, "Status")
        rows.append({"item": item, "subtitles": subtitles, "quality": quality, "status": status})
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False,
                                         dir=OUTPUT, prefix=f"{QUEUE_FILE.stem}-") as stream:
            temp = Path(stream.name)
            json.dump({"version": 1, "jobs": rows}, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        temp.replace(QUEUE_FILE)
    except OSError as error:
        messagebox.showerror("Mediathek Downloader", f"Queue could not be saved: {error}")
        return False
    finally:
        if temp is not None:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass
    return True


def subtitle_availability(item):
    available = item.get("has_subtitles")
    if item.get("url_subtitle") or available is True:
        return "Yes"
    if available is False or not item.get("catalog_type"):
        return "No"
    return "?"


def refresh_waiting_subtitles(search_results):
    changed = False
    for result in search_results:
        key = str(catalog_key(result))
        if key not in jobs or queued.set(key, "Status") != "Waiting":
            continue
        if queued.set(key, "Subs") != "?":
            continue
        availability = subtitle_availability(result)
        if availability == "?":
            continue
        item, _, quality = jobs[key]
        subtitles = availability == "Yes"
        item = {**item, "has_subtitles": subtitles}
        if result.get("url_subtitle"):
            item["url_subtitle"] = result["url_subtitle"]
        jobs[key] = (item, subtitles, quality)
        queued.set(key, "Subs", availability)
        changed = True
    if changed:
        save_queue()


def insert_job(item, subtitles, status, quality="Best"):
    key = str(catalog_key(item))
    if key not in jobs:
        subs = subtitle_availability(item) if subtitles else "No"
        subtitles = subs != "No"
        jobs[key] = (item, subtitles, quality)
        queued.insert("", "end", iid=key, values=(
            item["title"], "Yes" if status == "Saved with subtitles" else subs, quality, status,
        ))


def restore_queue():
    try:
        with QUEUE_FILE.open(encoding="utf-8") as stream:
            state = json.load(stream)
    except FileNotFoundError:
        return
    if state["version"] != 1:
        raise ValueError("Unsupported queue file version")
    for row in state["jobs"]:
        status = ard.failure_status(row["status"])
        if status.startswith("Saved with subtitles"):
            status = "Saved with subtitles"
        elif status.startswith(("Saved", "Video saved")):
            status = "Saved"
        quality = row.get("quality", "Best")
        insert_job(row["item"], row["subtitles"], status, quality if quality in QUALITIES else "Best")


def update_progress(percent, label):
    if percent is None:
        if str(progress_bar["mode"]) != "indeterminate":
            progress_bar.configure(mode="indeterminate")
            progress_bar.start(70)
        progress_text.set(label)
    else:
        progress_bar.stop()
        progress_bar.configure(mode="determinate", value=max(0, min(100, percent)))
        progress_text.set(f"{label} · {percent:.0f}%")


def add_selected():
    for index in found.selection():
        insert_job(results[int(index)], with_subtitles.get(), "Waiting", quality_choice.get())
    save_queue()
    if running:
        next_download()
    update_queue_buttons()


def remove_selected():
    for key in queued.selection():
        if key != active:
            queued.delete(key)
            del jobs[key]
    save_queue()
    update_queue_buttons()


def retryable(key):
    return key != active and queued.set(key, "Status").startswith(("Failed", "Saved"))


def can_start_queue():
    return not running and active is None and any(
        status == "Waiting" or status.startswith("Failed")
        for status in (queued.set(key, "Status") for key in queued.get_children())
    )


def update_queue_buttons(*_):
    global pause_requested
    ready = can_start_queue()
    if active is None and not ready:
        pause_requested = False
    pending = pause_requested and active is not None
    start_button.configure(text="Resume" if pause_requested else "Start",
                           state="normal" if pending or ready else "disabled")
    pause_button.configure(text="Pause pending" if pending else
                           "Paused" if pause_requested else "Pause after current",
                           state="normal" if running and active is not None else "disabled")
    pause_status.configure(text="Queue will pause after this download." if pending else
                           "Queue paused." if pause_requested else "")
    can_stop = active_control is not None and not active_control.stopped.is_set()
    stop_button.configure(state="normal" if can_stop else "disabled")
    selection = queued.selection()
    apply_quality_button.configure(state="normal" if selection else "disabled")
    can_remove = any(key != active for key in selection)
    remove_button.configure(state="normal" if can_remove else "disabled")
    retry_button.configure(state="normal" if any(map(retryable, selection)) else "disabled")
    clear_saved_button.configure(state="normal" if any(
        queued.set(key, "Status").startswith("Saved") for key in queued.get_children()
    ) else "disabled")


def retry_selected():
    for key in queued.selection():
        if retryable(key):
            queued.set(key, "Status", "Waiting")
    save_queue()
    update_queue_buttons()
    if running:
        next_download()


def clear_saved():
    for key in queued.get_children():
        if queued.set(key, "Status").startswith("Saved"):
            queued.delete(key)
            del jobs[key]
    save_queue()
    update_queue_buttons()


def set_selected_quality():
    quality = quality_choice.get()
    for key in queued.selection():
        status = queued.set(key, "Status")
        if status == "Waiting" or status.startswith("Failed"):
            item, subtitles, _ = jobs[key]
            jobs[key] = (item, subtitles, quality)
            queued.set(key, "Quality", quality)
    save_queue()


def next_download():
    global active, running, active_control
    if active is not None or not running:
        return
    for key in queued.get_children():
        if queued.set(key, "Status") == "Waiting":
            if not save_queue():
                running = False
                return
            active = key
            control = active_control = DownloadControl()
            queued.set(key, "Status", "Downloading…")
            item, subtitles, quality = jobs[key]
            update_progress(None, "Connecting")

            def report(percent, label):
                EVENTS.put(("progress", (key, percent, label)))

            submit("download", lambda: download(item, subtitles, report, control, quality))
            return
    running = False


def start_queue():
    global running, pause_requested
    if pause_requested and active is not None:
        pause_requested = False
        running = True
        update_queue_buttons()
        return
    if not can_start_queue():
        return
    for key in queued.get_children():
        if key != active and queued.set(key, "Status").startswith("Failed"):
            queued.set(key, "Status", "Waiting")
    pause_requested = False
    running = True
    next_download()
    update_queue_buttons()


def pause_queue():
    global running, pause_requested
    pause_requested = active is not None and not active_control.stopped.is_set()
    running = False
    update_queue_buttons()


def stop_queue():
    if active_control is not None:
        active_control.stop()
        progress_text.set("Stopping…")
    pause_queue()


def poll():
    global searching, active, pending_reset, active_control
    while True:
        try:
            kind, future = EVENTS.get_nowait()
        except queue.Empty:
            break
        if kind == "progress":
            key, percent, label = future
            if key == active and not active_control.stopped.is_set():
                update_progress(percent, label)
        elif kind == "search":
            searching = False
            if pending_reset:
                pending_reset = False
                search_page()
                continue
            try:
                pages, catalog, errors = future.result()
            except Exception as error:
                notice.set(str(error))
                continue
            seen = {catalog_key(item) for item in results}
            new_items = list(catalog)
            for channel, page in pages.items():
                if isinstance(page, str):
                    errors.append(f"{channel or 'All'}: {page}")
                    continue
                # The API's channel search matches prefixes, so SR also returns SRF.
                if channel == "SR":
                    new_items.extend(item for item in page if item["channel"].casefold() == "sr")
                else:
                    new_items.extend(page)
                if len(page) == PAGE_SIZE:
                    offsets[channel] += len(page)
                else:
                    del offsets[channel]
            for item in new_items:
                key = catalog_key(item)
                if key not in seen:
                    seen.add(key)
                    results.append(item)
            refresh_waiting_subtitles(results)
            show_results(append=True)
            summary = f"{len(found.get_children())} shown from {len(results)} loaded."
            notice.set(" | ".join([summary, *errors]))
        else:
            try:
                message = future.result()
            except DownloadStopped:
                message = "Waiting"
            except Exception as error:
                message = ard.failure_status(f"Failed: {error}")
            queued.set(active, "Status", message)
            if message == "Saved with subtitles":
                queued.set(active, "Subs", "Yes")
            active = None
            active_control = None
            progress_bar.stop()
            progress_bar.configure(mode="determinate", value=0)
            progress_text.set("No active download")
            save_queue()
            next_download()
            update_queue_buttons()
    root.after(100, poll)


ttk.Button(toolbar, text="Search", command=search_page).pack(side="left")
def search_cleared(*_):
    if not query.get().strip() and current_query:
        search_page()


query.trace_add("write", search_cleared)
source_picker.bind("<<ComboboxSelected>>", lambda _: search_page())
entry.bind("<Return>", lambda _: search_page())
for name in ("Films", "Shows", "All"):
    ttk.Radiobutton(filters, text=name, value=name, variable=view,
                    command=search_page).pack(side="left", padx=4)
ttk.Checkbutton(search_actions, text="Request subtitles",
                variable=with_subtitles).pack(side="left")
ttk.Button(search_actions, text="Add selected",
           command=add_selected).pack(side="left", padx=6)
start_button = ttk.Button(job_actions, text="Start", command=start_queue)
start_button.pack(side="left", padx=2)
stop_button = ttk.Button(job_actions, text="Stop", command=stop_queue, state="disabled")
stop_button.pack(side="left", padx=2)
pause_button = ttk.Button(job_actions, text="Pause after current", command=pause_queue,
                          state="disabled", width=19)
pause_button.pack(side="left", padx=2)
pause_status = ttk.Label(right, foreground="#955400")
pause_status.pack(anchor="w")
remove_button = ttk.Button(job_actions, text="Remove", command=remove_selected, state="disabled")
remove_button.pack(side="left", padx=2)
queue_cleanup = ttk.Frame(right)
queue_cleanup.pack(fill="x", pady=(0, 5))
retry_button = ttk.Button(queue_cleanup, text="Retry", command=retry_selected, state="disabled")
retry_button.pack(side="left", padx=2)
clear_saved_button = ttk.Button(queue_cleanup, text="Clear saved",
                               command=clear_saved, state="disabled")
clear_saved_button.pack(side="left", padx=2)
queued.bind("<<TreeviewSelect>>", update_queue_buttons)
quality_actions = ttk.Frame(right)
quality_actions.pack(fill="x")
ttk.Label(quality_actions, text="Max quality").pack(side="left")
ttk.Combobox(quality_actions, textvariable=quality_choice, values=QUALITIES,
             state="readonly", width=8).pack(side="left", padx=5)
apply_quality_button = ttk.Button(quality_actions, text="Apply to selected queue entries",
                                  command=set_selected_quality, state="disabled")
apply_quality_button.pack(side="left")


def close_window():
    if active is not None:
        pause_queue()
        messagebox.showinfo(
            "Mediathek Downloader",
            "Queue paused. Close the window once the current download finishes.",
        )
        return
    if save_queue():
        root.destroy()


def run():
    try:
        restore_queue()
    except (OSError, ValueError, KeyError, TypeError) as error:
        messagebox.showerror("Mediathek Downloader", f"Could not read the queue file:\n{error}")
        root.destroy()
        return
    update_queue_buttons()
    root.protocol("WM_DELETE_WINDOW", close_window)
    entry.focus_set()
    root.after(100, poll)
    root.after_idle(search_page)
    root.mainloop()


if __name__ == "__main__":
    reset_windows_dll_search()
    run()
