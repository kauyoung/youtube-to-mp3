"""YouTube to MP3: save songs as WAV or MP3, and cut clips. Uses yt-dlp and ffmpeg."""
import ctypes
import json
import math
import os
import queue
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import zlib
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from urllib.parse import parse_qs, urlparse

if not (__name__ == "__main__" and sys.argv[1:2] == ["--resolve"]):
    import tkinter as tk
    from tkinter import filedialog, font as tkfont, messagebox, ttk

MAC = sys.platform == "darwin"
if MAC:
    # Apps opened from Finder don't get the folders Homebrew installs to.
    os.environ["PATH"] = os.pathsep.join(
        ("/opt/homebrew/bin", "/usr/local/bin", os.environ.get("PATH", "")))
else:
    import winreg

QUALITIES = {
    "Best, 320 kbps": "320K",
    "Good, 192 kbps": "192K",
    "Small, 128 kbps": "128K",
}
CHOICES = {  # the first of each is what a new user gets
    "Format": ("MP3", "WAV"),
    "Quality": tuple(QUALITIES),
    "Finish": ("Do nothing", "Show in folder"),
    "Appearance": ("Automatic", "Light", "Dark"),
}
SETTINGS_KEY = r"Software\YouTubeToMP3"  # Windows
SETTINGS_FILE = Path.home() / "Library/Application Support/YouTubeToMP3/settings.json"  # Mac
HAVE_IT, LIST_READY = "Already saved", "List ready"
MAX_TEXT = 2000  # a whole page pasted by mistake would freeze the box
RESULTS, PLAYLIST_LIMIT, PER_PAGE, RECENT = 15, 200, 5, 5
NOISE = re.compile(
    r"\(\s*(?:official (?:music video|video|audio|lyric video)|lyrics?|lyric video|hd|4k|visualizer)\s*\)"
    r"|\[\s*(?:official (?:music video|video|audio|lyric video)|lyrics?|lyric video|hd|4k|visualizer)\s*\]",
    re.I,
)
# Words in a title that mean it isn't the studio recording, unless you searched for them.
OTHER_VERSIONS = set("""8d acoustic album alternate analysis bass behind concert cover demo drum drumming
    drums explained extended guitar hour instrumental karaoke lesson live loop mashup nightcore piano
    reaction remake remix reverb scene slowed sped tab tabs teaser trailer tutorial""".split())
FONT, STRONG_FONT = (".AppleSystemUIFont",) * 2 if MAC else ("Segoe UI", "Segoe UI Semibold")
REASONS = (
    ("getaddrinfo|Failed to resolve|timed out|Unable to connect",
     "Check your internet connection and try again."),
    ("confirm your age|age.restricted", "It has an age limit, so YouTube won\u2019t share it."),
    ("not a bot|HTTP Error 429", "YouTube is limiting downloads. Try again in a little while."),
    ("HTTP Error 403",
     "YouTube blocked it. Updating the downloader (yt-dlp) usually fixes this."),
    ("private video|video is private", "This video is private."),
    ("members.only|join this channel", "This video is for members only."),
    ("your country|your location", "This video is blocked in your country."),
    ("Premieres in|live event will begin", "This video hasn\u2019t come out yet."),
    ("No space left|not enough space", "Your disk is full. Free up some space and try again."),
    ("Permission denied", "That folder can\u2019t be saved to. Choose another in Settings."),
    ("No such file or directory", "Your save folder is missing. Choose another in Settings."),
)
THUMBNAIL = "https://i.ytimg.com/vi/%s/mqdefault.jpg"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def is_youtube_url(url):
    try:
        parts = urlparse(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and (
        host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")
    )


YOUTUBE_LINK = re.compile(
    r"(?<![\w/.=@-])(?:https?://)?(?:www\.|m\.|music\.)?(?:youtube\.com|youtu\.be)/[^\s<>\"']+", re.I)


def links_in(text):
    """Every YouTube link in some text, such as a message with a link in it."""
    links = [link.rstrip(".,;:!)]") for link in YOUTUBE_LINK.findall(text)]
    return list(dict.fromkeys(
        link if "://" in link else "https://" + link for link in links))


def as_link(text):
    """The web address in what was typed, or None if it's words to search for."""
    links = links_in(text)
    if links:
        return links[0]
    return text if re.match(r"[a-z]+://|www\.", text, re.I) else None


def playlist_link(url):
    parts = urlparse(url)
    return (parts.hostname != "youtu.be" and parts.path.rstrip("/") == "/playlist"
            and bool(parse_qs(parts.query).get("list")))


def video_key(url):
    parts = urlparse(url)
    path = parts.path.strip("/").split("/")
    if parts.hostname == "youtu.be":
        return path[0] or url
    if len(path) == 2 and path[0] in ("shorts", "live", "embed", "v", "clip"):
        return path[1]
    return parse_qs(parts.query).get("v", [url])[0]


def video_link(url):
    """Whether a link is one video. A channel link would fetch every video in it."""
    return video_key(url) not in ("", url)


def clean_tags(video):
    original = video.get("title") or ""
    clean = " ".join(NOISE.sub("", original).split())
    fields = re.split(r"\s+-\s+", clean, maxsplit=1)
    if len(fields) == 2 and all(fields):
        artist, title = fields
        return artist, title, clean
    channel = video.get("channel") or video.get("uploader") or ""
    artist = re.sub(r"\s+-\s+Topic$|\s*VEVO$", "", channel.strip(), flags=re.I).strip()
    title = clean.removeprefix("- ").removesuffix(" -").strip() or "Untitled"
    return artist, title, title


def safe_name(name, folder=""):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    # Windows allows about 260 characters for the folder and name together.
    room = min(180, max(20, 240 - len(folder)))
    name = name.encode("utf-16-le")[:room * 2].decode("utf-16-le", errors="ignore")
    if MAC:  # which counts bytes instead
        name = name.encode()[:240].decode(errors="ignore")
    name = name.strip(" .")
    if re.fullmatch(r"CON|CONIN\$|CONOUT\$|PRN|AUX|NUL|(?:COM|LPT)[1-9¹²³]",
                    name.partition(".")[0].rstrip(), re.I):
        name = "_" + name
    return name or "Untitled"


def read_settings():
    found = {}
    try:
        if MAC:
            found = json.loads(SETTINGS_FILE.read_text("utf-8"))
        else:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, SETTINGS_KEY) as key:
                for i in range(winreg.QueryInfoKey(key)[1]):
                    name, value, _ = winreg.EnumValue(key, i)
                    found[name] = value
    except (OSError, ValueError):
        pass
    return found if isinstance(found, dict) else {}


def load_settings():
    found = read_settings()
    settings = {name: found[name] if found.get(name) in options else options[0]
                for name, options in CHOICES.items()}
    folder = found.get("Folder")
    if not (isinstance(folder, str) and os.path.isabs(folder) and os.path.isdir(folder)):
        folder = str(Path.home() / "Downloads")
    # Where each song was saved, by video and type, such as "jNQXAC9IVRw.wav".
    files = {name: path for name, path in found.items()
             if name.endswith((".wav", ".mp3")) and isinstance(path, str)}
    recent = found.get("Recent")
    recent = [words for words in recent.split("\n") if words] if isinstance(recent, str) else []
    return settings | {"Folder": folder, "Files": files, "Recent": recent[:RECENT]}


def save_setting(name, value):
    try:
        if MAC:
            SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
            # Written whole, then swapped in, so a crash can't leave half a file.
            draft = SETTINGS_FILE.with_suffix(f".{os.getpid()}")
            draft.write_text(json.dumps(read_settings() | {name: value}), "utf-8")
            os.replace(draft, SETTINGS_FILE)
        else:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, SETTINGS_KEY) as key:
                winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
    except OSError:
        pass


def ytdlp_command(options, *urls):
    cmd = ["yt-dlp", "--ignore-config", "--encoding", "utf-8", "--color", "never"]
    if shutil.which("node"):
        cmd += ["--js-runtimes", "node"]
    return cmd + options + ["--", *urls]


def check_room(video, job):
    """Stop before downloading if the song can't fit on the disk or in a WAV file."""
    size = (video.get("duration") or 0) * (40_000 if job["bitrate"] else 192_000)
    if not job["bitrate"] and size > 4e9:
        raise OSError("It\u2019s too long for a WAV file. Choose MP3 in Settings.")
    # One copy is made in the temporary folder and one in the save folder.
    if any(shutil.disk_usage(place).free < 2 * size
           for place in (tempfile.gettempdir(), job["folder"])):
        raise OSError("No space left")


def build_command(url, folder, bitrate):
    """bitrate is for MP3; None makes a WAV."""
    audio = ["mp3", "--audio-quality", bitrate] if bitrate else ["wav"]
    return ytdlp_command([
        "--no-playlist", "--newline", "-f", "bestaudio/best",
        "-x", "--audio-format", *audio,
        "-P", str(folder), "-o", "audio.%(ext)s", "--no-simulate", "--progress",
        "--progress-template", "download:PROGRESS %(progress._percent_str)s",
        "--progress-template", "postprocess:CONVERTING",
        "--print", "before_dl:VIDEO %(.{id,title,channel,uploader,thumbnail,is_live,duration})j",
    ], url)


def songs_in(text):
    """The songs in a pasted list. The search box keeps them apart with semicolons."""
    songs = [] if as_link(text) else dict.fromkeys(filter(None, map(str.strip, text.split(";"))))
    return list(songs) if len(songs) > 1 else []


def one_line(text):
    """Pasted text cut to fit the search box, with a list of songs kept apart."""
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT]
        text = text.rpartition("\n")[0] or text  # not half a song
    lines = [line.strip() for line in text.splitlines()]
    if not links_in(text) and sum(map(bool, lines)) > 1:
        # Drop the bullets and numbers that lists often start with.
        lines = [re.sub(r"^(?:[-*\u2022]|\d{1,3}[.)])\s+", "", line) for line in lines]
        text = "; ".join(line.replace(";", ",") for line in lines if line)
    return re.sub(r"\s", " ", text)


def words_in(text):
    """The words in a title, without accents, capitals or apostrophes."""
    text = unicodedata.normalize("NFKD", text).casefold()
    return re.findall(r"\w+", re.sub(r"[\u0300-\u036f'\u2019`]", "", text))


def is_studio(video, search):
    # Counted, because "Live Forever (Live)" isn't.
    title, wanted = words_in(video["title"]), words_in(search)
    return not any(title.count(word) > wanted.count(word) for word in OTHER_VERSIONS & set(title))


def best_version(videos, search):
    """The artist's own studio recording. None if that isn't clear."""
    wanted = set(words_in(search)) - {"audio", "by", "music", "official", "song", "the", "video"}
    best, top, owner = None, 0, None
    for video in videos:
        title, channel = words_in(video["title"]), words_in(video.get("channel") or "")
        name = "".join(word for word in channel if word not in ("official", "topic")).removesuffix("vevo")
        artist, dash, _ = video["title"].partition(" - ")
        bare = set(title) <= wanted | set(channel)  # only the song's name
        if (wanted <= set(title + channel) and owner in (None, channel)
                and (video.get("channel_is_verified") or {"official", "topic"} & set(channel))
                and (name and name in "".join(title) or bare
                     or dash and "".join(words_in(artist)) in name)):
            owner = channel  # YouTube lists the original artist before other artists' covers
            if not is_studio(video, search):
                continue
            # Music videos can have talking or extra scenes, so audio comes first.
            rank = 2 if "audio" in title or bare else 1
            if rank > top:
                best, top = video, rank
    return best


def search_command(words, playlist, songs):
    options = ["--flat-playlist", "--print", "%(.{id,title,channel,channel_is_verified,duration,"
               "availability,playlist_id})j"]
    if playlist:
        return ytdlp_command(options + ["--yes-playlist", "--playlist-end", str(PLAYLIST_LIMIT)], words)
    if songs:
        return ytdlp_command(options, *(f"ytsearch{PER_PAGE}:{song}" for song in songs))
    return ytdlp_command(options, f"ytsearch{RESULTS}:{words}")


def follow_search(proc, playlist, count=lambda number: None):
    """Return the available videos and any error yt-dlp reported."""
    found, error, searches = [], "", set()
    for line in proc.stdout:
        if line.startswith("{"):
            video = json.loads(line)
            if video.get("playlist_id") not in searches:
                searches.add(video.get("playlist_id"))
                count(len(searches))
            if (video.get("id") and video.get("title")
                    and (playlist or video.get("duration"))
                    and video.get("availability") not in ("private", "needs_auth")
                    and video["title"] not in ("[Private video]", "[Deleted video]")):
                found.append(video)
        elif line.startswith("ERROR:"):
            error = line[6:].strip()
    code = proc.wait()
    if found or code == 0:
        return "results", found
    return "error", error


def match_songs(videos, songs):
    """One video for each song in a list, and the songs that weren't found."""
    chosen, missing = {}, []
    for song in songs:
        options = [video for video in videos if video.get("playlist_id") == song]
        if options:
            video = best_version(options, song) or next(
                (video for video in options if is_studio(video, song)), options[0])
            chosen.setdefault(video["id"], video)
        else:
            missing.append(song)
    return list(chosen.values()), missing


@contextmanager
def song_folder():
    folder = Path(tempfile.mkdtemp(prefix="YouTubeToMP3-"))
    try:
        yield folder
    finally:
        # A download that was just stopped can hold its files for a moment.
        for _ in range(20):
            shutil.rmtree(folder, ignore_errors=True)
            if not folder.exists():
                break
            time.sleep(.1)


def save_song(source, folder, name, stop):
    number = 1
    while not stop.is_set():
        suffix = f" ({number})" if number > 1 else ""
        path = Path(folder) / (name + suffix + source.suffix)
        try:
            out = path.open("xb")
        except FileExistsError:
            number += 1
            continue
        except PermissionError:
            if path.is_dir():
                number += 1
                continue
            raise
        saved = False
        try:
            with out, source.open("rb") as audio:
                shutil.copyfileobj(audio, out)
            saved = not stop.is_set()
            if saved:
                return str(path)
        finally:
            if not saved:
                path.unlink()


def clock(seconds):
    minutes, seconds = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"


def fetch_thumbnail(process, url, width, height):
    """The video's picture as raw RGB bytes, or None if it can't be loaded."""
    try:
        with process(
            ["ffmpeg", "-loglevel", "error", "-threads", "1", "-i", url, "-frames:v", "1", "-vf",
             f"scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos,"
             f"crop={width}:{height}", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
            stdout=subprocess.PIPE,
        ) as proc:
            data = proc.communicate(timeout=20)[0]
    except (OSError, subprocess.TimeoutExpired):
        return None
    return data if len(data) == width * height * 3 else None


# See-through colours are worked out against the card, since Tk needs solid ones.
LIGHT = {
    "page": "#E9ECF1", "card": "#FFFFFF", "card_edge": "#DDE0E6", "shadow": .06,
    "ink": "#0F172A", "ink_hover": "#26304A", "ink_press": "#3A445C", "on_ink": "#FFFFFF",
    "ink_ring": "#6BBDFF", "text": "#0F172A", "label": "#334155", "muted": "#566479",
    "off": "#8A95A5", "fill": "#F1F2F5", "fill_hover": "#E7E9ED", "fill_press": "#DBDEE4",
    "picked": "#FFFFFF", "picked_edge": "#DFE2E7", "field": "#FFFFFF", "field_edge": "#DDDFE1",
    "field_focus": "#4AA6F2", "glow": "#DAEFFF", "accent": "#1A69AC", "playing": "#E8561E",
    "error": "#D92D20", "raised": "#FFFFFF", "raised_hover": "#F8F9FA",
    "raised_press": "#E7E9ED", "raised_edge": "#D5D9E0",
}
DARK = {
    "page": "#000000", "card": "#1F2024", "card_edge": "#1F2024", "shadow": 0,
    "ink": "#F5F6F8", "ink_hover": "#DDE0E5", "ink_press": "#C3C7CE", "on_ink": "#1F2024",
    "ink_ring": "#1A69AC", "text": "#F5F6F8", "label": "#D0D4DB", "muted": "#9BA1AB",
    "off": "#6C727C", "fill": "#2F3033", "fill_hover": "#3A3B3F", "fill_press": "#46484F",
    "picked": "#46484F", "picked_edge": "#46484F", "field": "#2A2B30", "field_edge": "#48494D",
    "field_focus": "#6BBDFF", "glow": "#304354", "accent": "#7CC4FF", "playing": "#FF9466",
    "error": "#FF7A70", "raised": "#46484F", "raised_hover": "#53555D",
    "raised_press": "#3A3B3F", "raised_edge": "#46484F",
}
ICON_TOP, ICON_BOTTOM = "#2A86D1", "#14568F"  # around the web app's logo blue #1B6FB5


def system_is_dark():
    if MAC:
        return "Dark" in subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"],
                                        capture_output=True, text=True).stdout
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
    except OSError:
        return False


def wants_motion():
    """The computer's own setting for showing animations."""
    if MAC:
        return "1" not in subprocess.run(
            ["defaults", "read", "com.apple.universalaccess", "reduceMotion"],
            capture_output=True, text=True).stdout
    on = ctypes.c_int(1)
    ctypes.windll.user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(on), 0)
    return bool(on.value)


def ease(at):
    """Start quickly and settle gently, from 0 to 1."""
    return 1 - (1 - at) ** 3


# Tk can't draw smooth rounded corners, so the shapes are small generated images
# that ttk stretches to fit each widget.
def rgb(color):
    return tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))


def png(width, height, pixel, mirror=""):
    """Encode an image where pixel(x, y) returns an (r, g, b, a) tuple, or its finished rows.

    mirror is "x" if the left and right halves match, "xy" if top and bottom do too.
    """
    def line(y):
        half = [pixel(x, y) for x in range((width + 1) // 2 if mirror else width)]
        if mirror:
            half += half[::-1][width % 2:]
        return b"\0" + bytes(c for color in half for c in color)

    rows = [pixel] if not callable(pixel) else [
        line(y) for y in range((height + 1) // 2 if mirror == "xy" else height)]
    if mirror == "xy":
        rows += rows[::-1][height % 2:]

    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data)))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows))) + chunk(b"IEND", b""))


def faded(picture, color, amount):
    """One of our PNGs, mixed with a colour. Much quicker than drawing it again."""
    width, height = struct.unpack(">II", picture[16:24])
    size = struct.unpack(">I", picture[33:37])[0]
    data = bytearray(zlib.decompress(picture[41:41 + size]))
    row = 1 + width * 4
    for channel, under in enumerate(rgb(color)):
        table = bytes(round(under + (value - under) * amount) for value in range(256))
        for at in range(1 + channel, len(data), row):
            data[at:at + width * 4 - channel:4] = data[at:at + width * 4 - channel:4].translate(table)
    return png(width, height, data)


def edge_distance(x, y, width, height, radius):
    """How far a point is outside a rounded box (negative when inside)."""
    qx = abs(x - width / 2) - width / 2 + radius
    qy = abs(y - height / 2) - height / 2 + radius
    return math.hypot(max(qx, 0), max(qy, 0)) + min(max(qx, qy), 0) - radius


def mix(top, under, amount):
    if amount in (0, 1):  # most of a picture is one plain colour or the other
        return top if amount else under
    return tuple(a * amount + b * (1 - amount) for a, b in zip(top, under))


def blend(top, under, amount):
    """The same for two named colours, such as "#1a66ad"."""
    return "#%02x%02x%02x" % tuple(map(round, mix(rgb(top), rgb(under), amount)))


def cover(distance):
    return min(max(.5 - distance, 0), 1)


def rounded(width, height, radius, fill, line, line_width, behind, margin=0, glow=None):
    """A rounded box, with an optional soft ring filling the margin around it."""
    fill, line, behind = rgb(fill), rgb(line), rgb(behind)
    glow = rgb(glow) if glow else behind

    def pixel(x, y):
        edge = edge_distance(x + .5 - margin, y + .5 - margin,
                             width - 2 * margin, height - 2 * margin, radius)
        color = mix(glow, behind, cover(edge - margin))
        color = mix(mix(fill, line, cover(edge + line_width)), color, cover(edge))
        return tuple(round(c) for c in color) + (255,)

    return png(width, height, pixel, "xy")


def card(size, radius, margin, scale, fill, line, page, strength):
    """The web app's card: a rounded box with two faint shadows under it."""
    fill, line, page = rgb(fill), rgb(line), rgb(page)
    inner = size - 2 * margin

    def pixel(x, y):
        x, y = x + .5 - margin, y + .5 - margin
        color = page
        for drop, blur in ((6, 16), (1, 3)):
            away = edge_distance(x, y - drop * scale, inner, inner, radius)
            shade = strength * .5 * (1 - math.erf(away / (blur * scale / 2 * math.sqrt(2))))
            color = mix((15, 23, 42), color, shade)
        edge = edge_distance(x, y, inner, inner, radius)
        color = mix(mix(fill, line, cover(edge + 1)), color, cover(edge))
        return tuple(round(c) for c in color) + (255,)

    return png(size, size, pixel, "x")


CHECK = ((-.42, .04, -.12, .34), (-.12, .34, .44, -.28))
EXCLAIM = ((0, -.48, 0, .1), (0, .46, 0, .46))


def stroke_distance(x, y, line):
    x1, y1, x2, y2 = line
    dx, dy = x2 - x1, y2 - y1
    along = ((x - x1) * dx + (y - y1) * dy) / (dx * dx + dy * dy or 1)
    along = min(max(along, 0), 1)
    return math.hypot(x - x1 - along * dx, y - y1 - along * dy)


def joined(*points):
    return tuple((*a, *b) for a, b in zip(points, points[1:]))


# Each icon's lines, then its circles as x, y and radius, on a 24 by 24 grid.
ICONS = {
    "arrow": (joined((3, 12), (21, 12)) + joined((15.6, 6.6), (21, 12), (15.6, 17.4)), ()),
    "save": (joined((12, 3.6), (12, 15.6)) + joined((7, 10.8), (12, 15.6), (17, 10.8))
             + joined((5.4, 20.4), (18.6, 20.4)), ()),
    "waiting": (joined((12, 6.8), (12, 12), (15.4, 14)), ((12, 12, 9),)),
    "remove": (joined((6, 6), (18, 18)) + joined((18, 6), (6, 18)), ()),
    "error": (joined((12, 7.4), (12, 12.6)) + ((12, 16.4, 12, 16.4),), ((12, 12, 9),)),
    "left": (joined((14.8, 5.6), (8.4, 12), (14.8, 18.4)), ()),
    "right": (joined((9.2, 5.6), (15.6, 12), (9.2, 18.4)), ()),
    "search": (joined((15.4, 15.4), (20.6, 20.6)), ((10.4, 10.4, 7),)),
    "folder": (joined((3, 18.6), (3, 5.4), (9, 5.4), (11.6, 8.4), (21, 8.4), (21, 18.6), (3, 18.6)), ()),
    "gear": (joined(*((12 + r * math.cos(math.radians(a)), 12 + r * math.sin(math.radians(a)))
                      for tooth in range(0, 361, 45) for r, a in (
                          (7.2, tooth - 14), (9.8, tooth - 8), (9.8, tooth + 8), (7.2, tooth + 14)))),
             ((12, 12, 3),)),
}


@lru_cache
def icon_shape(name, size):
    """How solid each dot of an icon is. Worked out once, then used for every colour."""
    (lines, circles), scale = ICONS[name], size / 24

    def solid(px, py):
        x, y = (px + .5) / scale, (py + .5) / scale
        near = min([stroke_distance(x, y, line) for line in lines]
                   + [abs(math.hypot(x - cx, y - cy) - radius) for cx, cy, radius in circles])
        return round(255 * cover((near - 1) * scale))

    return [[solid(px, py) for px in range(size)] for py in range(size)]


def icon(name, size, color):
    shape, color = icon_shape(name, size), rgb(color)
    return png(size, size, lambda x, y: color + (shape[y][x],))


def play_icon(size, color, stop=False):
    """A play triangle or stop square with slightly rounded corners."""
    color, soft = rgb(color), size * .06
    points = ((-.27, -.27), (.27, -.27), (.27, .27), (-.27, .27)) if stop else (
        (-.27, -.4), (.45, 0), (-.27, .4))
    points = [(x * size, y * size) for x, y in points]
    sides = [(*a, *b) for a, b in zip(points, points[1:] + points[:1])]

    def pixel(px, py):
        x, y = px + .5 - size / 2, py + .5 - size / 2
        near = min(stroke_distance(x, y, side) for side in sides)
        if all((x2 - x1) * (y - y1) >= (y2 - y1) * (x - x1) for x1, y1, x2, y2 in sides):
            near = -near
        return color + (round(255 * cover(near - soft)),)

    return png(size, size, pixel)


def trim_handle(width, height, radius, color, grip, grip_width, behind, right=False):
    """One end of the waveform's highlight, with a mark to show it can be dragged."""
    color, grip, behind = rgb(color), rgb(grip), rgb(behind)

    def pixel(px, py):
        x, y = (width - px if right else px + 1) - .5, py + .5
        mark = stroke_distance(x, y, (width / 2, height * .4, width / 2, height * .6))
        shade = mix(mix(grip, color, cover(mark - grip_width / 2)), behind,
                    cover(edge_distance(x, y, 4 * (width + height), height, radius)))
        return tuple(round(c) for c in shade) + (255,)

    return png(width, height, pixel)


def play_line(width, height, line, at, color, gap):
    """The line that shows what's playing, with a gap round it to part it from the bars.

    at is its centre. It can be between two dots, so slow movement looks smooth.
    """
    color, gap = rgb(color), rgb(gap)
    half = line / 2

    def pixel(px, py):
        away = stroke_distance(px + .5, py + .5, (at, 2 * half, at, height - 2 * half)) - half
        shade = mix(color, gap, cover(away))
        return tuple(round(c) for c in shade) + (round(255 * cover(away - half)),)

    return png(width, height, pixel)


def artwork(width, height, radius, back, behind, photo=None, logo=None, badge=None):
    """The panel's picture: a photo or plain tile, with an optional logo or badge.

    behind is the colour at the corners, or None to leave them clear.
    badge is (x, y, radius, colour, mark colour, strokes, ring width).
    """
    back, behind = rgb(back), behind and rgb(behind)
    logo = logo and rgb(logo)
    if badge:
        bx, by, size, fill, mark, strokes, ring = badge
        fill, mark = rgb(fill), rgb(mark)

    def pixel(px, py):
        x, y = px + .5, py + .5
        at = (py * width + px) * 3
        color = tuple(photo[at:at + 3]) if photo else back
        if logo and not photo:
            color = mix(logo, color, logo_cover(x - (width - height) // 2, y, height))
        inside = cover(edge_distance(x, y, width, height, radius))
        if not behind:
            return tuple(round(c) for c in color) + (round(255 * inside),)
        color = mix(color, behind, inside)
        if badge:
            away = math.hypot(x - bx, y - by) - size
            color = mix(behind, color, cover(away - ring))
            color = mix(fill, color, cover(away))
            near = min(stroke_distance((x - bx) / size, (y - by) / size, s) for s in strokes)
            color = mix(mark, color, cover((near - .12) * size))
        return tuple(round(c) for c in color) + (255,)

    return png(width, height, pixel)


def logo_cover(x, y, size):
    """How much of a pixel the logo covers: a play button sliced into sound bars."""
    corners = ((.315, .25), (.315, .75), (.755, .5))
    u, v = x / size, y / size
    if not (.2 < u < .85 and .15 < v < .85):
        return 0  # nothing out here, so skip the maths
    sides = [(*corners[i], *corners[(i + 1) % 3]) for i in range(3)]
    away = min(stroke_distance(u, v, side) for side in sides)
    if all((x2 - x1) * (v - y1) <= (y2 - y1) * (u - x1) for x1, y1, x2, y2 in sides):
        away = -away
    amount = cover((away - .045) * size)
    # Whole-pixel cuts, and fewer of them on tiny icons, keep the bars sharp.
    gap = max(1, round(.042 * size))
    for middle in (.42, .555, .68) if size >= 30 else (.45, .64):
        start = round(middle * size - gap / 2)
        amount *= 1 - max(0, min(x + .5, start + gap) - max(x - .5, start))
    return amount


def progress_ring(size, line, track, fill, start=0, length=1, grow=1, shown=1, stop=0, tick=0):
    """A clear-centred ring, part filled clockwise, with a stop square or tick inside.

    start and length are parts of a turn. grow, shown, stop and tick go from 0 to 1.
    """
    track, fill = rgb(track), rgb(fill)
    radius = (size - line) / 2 * (.5 + .5 * grow)
    ends = [(radius * math.sin(turn * math.tau), -radius * math.cos(turn * math.tau))
            for turn in (start, start + length)]
    square, unit = 2 * round(size * .15) * stop, size * .6
    x1, y1, x2, y2 = CHECK[0]
    first, second = min(tick / .35, 1), max(tick - .35, 0) / .65
    marks = [(x1, y1, x1 + (x2 - x1) * first, y1 + (y2 - y1) * first)]
    x1, y1, x2, y2 = CHECK[1]
    marks.append((x1, y1, x1 + (x2 - x1) * second, y1 + (y2 - y1) * second))

    def pixel(px, py):
        x, y = px + .5 - size / 2, py + .5 - size / 2
        away = abs(math.hypot(x, y) - radius)
        ring, inside, color = cover(away - line / 2) * shown * grow, 0, fill
        if square:
            inside = grow * cover(edge_distance(x + square / 2, y + square / 2,
                                                square, square, square * .2))
        if tick:
            near = min(stroke_distance(x / unit, y / unit, mark) for mark in marks)
            inside = cover(near * unit - line * .3)
        if ring > inside:
            if (math.atan2(x, -y) / math.tau - start) % 1 > length:
                away = min(math.hypot(x - ex, y - ey) for ex, ey in ends)
            color = mix(fill, track, cover(away - line / 2) if length else 0)
        return tuple(round(c) for c in color) + (round(255 * max(ring, inside)),)

    return png(size, size, pixel)


def app_icon(size):
    """The logo in white on a blue rounded square."""
    top, bottom = rgb(ICON_TOP), rgb(ICON_BOTTOM)

    def pixel(px, py):
        x, y = px + .5, py + .5
        color = mix((255, 255, 255), mix(bottom, top, y / size), logo_cover(x, y, size))
        edge = cover(edge_distance(x, y, size, size, .23 * size))
        return tuple(round(c) for c in color) + (round(255 * edge),)

    return png(size, size, pixel)


LENGTHS = {"Full song": 0, "90 sec": 90, "60 sec": 60, "30 sec": 30}
TOO_LONG = "This song is too long to edit"
MISSING_SONG = "Can’t find that song"


def edit_probe(process, path, stop):
    with process(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                  "stream=sample_rate,duration,duration_ts,time_base,start_time",
                  "-of", "json", str(path)], stop,
                 stdout=subprocess.PIPE) as proc:
        data = proc.communicate(timeout=15)[0]
    streams = json.loads(data).get("streams", [])
    if not streams:
        raise OSError("Couldn’t read this song.")
    stream = streams[0]
    rate = int(stream["sample_rate"])
    duration = float(stream["duration"])
    if path.suffix.lower() == ".mp3":
        duration -= max(0, float(stream.get("start_time", 0)))
    elif stream.get("time_base") == f"1/{rate}" and "duration_ts" in stream:
        duration = int(stream["duration_ts"]) / rate
    if not math.isfinite(duration) or duration <= 0 or rate <= 0:
        raise OSError("Couldn’t read this song.")
    if duration > 1800:
        raise OSError(TOO_LONG)
    return duration, rate


def edit_error(exc, path, fallback):
    if (getattr(exc, "errno", None) == 28 or getattr(exc, "winerror", None) == 112
            or "No space left" in str(exc)):
        return "Your disk is full. Free up some space and try again."
    if not path.is_file():
        return MISSING_SONG
    if isinstance(exc, PermissionError) or "Permission denied" in str(exc):
        return "That folder can’t be saved to."
    if isinstance(exc, FileNotFoundError) and any(
            not shutil.which(tool) for tool in ("ffmpeg", "ffprobe")):
        return "FFmpeg and FFprobe need to be installed."
    return str(exc) if type(exc) is OSError and exc.errno is None else fallback


def listen_to_song(process, path, duration, stop):
    from array import array

    # Keep only a 10 ms envelope and short, evenly spaced pitch windows.
    rate, hop, count = 4800, 48, 480
    energy, onset = array("f"), array("f")
    windows, window = [], bytearray()
    spacing = max(110, round(duration * 100 / 56))
    next_window = min(40, round(duration * 20))
    low = high = previous_low = previous_high = 0.
    samples = 0
    with process(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-map", "0:a:0",
                  "-ac", "1", "-ar", str(rate), "-c:a", "pcm_s16le",
                  "-f", "s16le", "-"], stop, stdout=subprocess.PIPE) as proc:
        while block := proc.stdout.read(hop * 2 * 128):
            if stop.is_set():
                raise InterruptedError()
            for offset in range(0, len(block), hop * 2):
                frame = block[offset:offset + hop * 2]
                pcm = memoryview(frame).cast("h")
                i = len(energy)
                power = sum(s * s for s in pcm) / len(pcm)
                energy.append(power)
                # Sample differences give the attack its own band, away from bass and vocals.
                bass = power ** .25
                treble = (sum((b - a) ** 2 for a, b in zip(pcm, pcm[1:])) / len(pcm)) ** .25
                attack = max(0, bass - max(previous_low, low))
                attack += 1.4 * max(0, treble - max(previous_high, high))
                onset.append(attack)
                previous_low, previous_high = bass, treble
                low, high = .85 * low + .15 * bass, .85 * high + .15 * treble
                if i >= next_window:
                    window.extend(frame)
                    if len(window) >= 8192:
                        windows.append(bytes(window[:8192]))
                        window.clear()
                        next_window += spacing
                samples += len(pcm)
        if proc.wait() or not samples:
            raise OSError("Couldn’t read this song.")
    if path.suffix.lower() == ".mp3":
        duration = samples / rate
    beats = find_beats(onset, stop)
    tempo = beat_speed(beats)
    key, tuning = song_pitch(windows, stop)
    total = 0.
    prefix = [0.]
    for i in range(0, len(energy), 10):
        total += sum(energy[i:i + 10])
        prefix.append(total)
    # Suggest the loudest 30 seconds. Every other length starts from there too.
    start = 0.
    if duration > 30:
        candidates = [b for b in beats if b <= duration - 30] or [
            i / 10 for i in range(int((duration - 30) * 10) + 1)]

        def strength(start):
            a = round(start * 10)
            return prefix[min(len(prefix) - 1, a + 300)] - prefix[a]

        start = max(candidates, key=strength)
    edges = [round(i * (len(prefix) - 1) / count) for i in range(count + 1)]
    bars = [(prefix[b] - prefix[a]) / max(1, b - a) for a, b in zip(edges, edges[1:])]
    top = max(bars) or 1
    return duration, [bar / top for bar in bars], beats, tempo, key, tuning, start


def beat_speed(beats):
    """Beats a minute, from the middle one of many short stretches so odd gaps don't count."""
    n = min(16, len(beats) - 1)
    spans = sorted(b - a for a, b in zip(beats, beats[n:])) if n > 0 else []
    return 60 * n / spans[len(spans) // 2] if spans else 0


def find_beats(onset, stop):
    from bisect import bisect_left

    if len(onset) < 110 or max(onset) < 3:
        return []
    peaks = [i for i, value in enumerate(onset)
             if value > 3 and value == max(onset[max(0, i - 8):i + 9])]
    if len(peaks) < 4:
        return []
    levels = sorted(onset[i] for i in peaks)
    reference = levels[max(0, len(levels) - max(4, len(onset) // 200))]
    threshold = max(3, .22 * reference, min(.8 * reference, levels[len(levels) // 2] * 1.25))
    peaks = [i for i in peaks if onset[i] >= threshold]
    if len(peaks) < 4:
        return []
    weights = [min(1.5, onset[i] / max(threshold, reference)) for i in peaks]

    # Local onset autocorrelation tolerates gradual tempo changes and brief rests.
    blocks = []
    for start in range(0, len(onset), 1000):
        if stop.is_set():
            raise InterruptedError()
        a = bisect_left(peaks, start)
        b = bisect_left(peaks, start + 1000)
        hist = [0.] * 204
        for j in range(a, b):
            for k in range(j - 1, -1, -1):
                gap = peaks[j] - peaks[k]
                if gap >= len(hist):
                    break
                hist[gap] += weights[j] * weights[k]
        denom = sum(weights[j] ** 2 for j in range(a, b)) or 1
        blocks.append([sum(hist[lag - 2:lag + 3]) / denom for lag in range(102)])
    quality = sorted(max(row[31:101]) - sum(row[31:101]) / 70 for row in blocks)
    if quality[len(quality) // 2] < .23 and max(quality) < .50:
        return []

    def period_score(lag):
        local = [max(row[max(29, lag - 4):min(102, lag + 5)]) for row in blocks]
        return sum(local) * (1 - .000012 * (lag - 54) ** 2)

    period = max(range(32, 101), key=period_score)
    # A pulse train correlates at multiples too. Prefer a supported faster pulse.
    for faster in (round(period / 3), round(period / 2)):
        if faster >= 32 and period_score(faster) >= .82 * period_score(period):
            period = faster
            break
    periods = []
    for row in blocks:
        lo, hi = max(32, round(period * .74)), min(100, round(period * 1.33))
        periods.append(max(range(lo, hi + 1),
                           key=lambda lag: row[lag] - .00022 * (lag - period) ** 2))

    periods = [sorted(periods[max(0, i - 2):i + 3])[len(periods[max(0, i - 2):i + 3]) // 2]
               for i in range(len(periods))]

    # Follow the pulse through the whole song: each moment picks its best previous beat,
    # weighing how strong the hits are against how even the spacing is.
    score, previous = [], []
    for at, value in enumerate(onset):
        if at % 1000 == 0:
            if stop.is_set():
                raise InterruptedError()
            beat = periods[at // 1000]
            gaps = [(gap, 60 * math.log(gap / beat) ** 2)
                    for gap in range(round(beat * .8), round(beat * 1.25) + 1)]
        best, parent = 0., -1
        for gap, cost in gaps:
            if gap > at:
                break
            if score[at - gap] - cost > best:
                best, parent = score[at - gap] - cost, at - gap
        score.append(best + min(1.5, value / reference))
        previous.append(parent)
    at = max(range(len(score) - periods[-1], len(score)), key=score.__getitem__)
    beats = []
    while at >= 0:
        beats.append(at / 100)
        at = previous[at]
    return beats[::-1]


def song_pitch(windows, stop):
    import cmath

    size = 4096
    order = [int(f"{i:012b}"[::-1], 2) for i in range(size)]
    taper = [.5 - .5 * math.cos(math.tau * i / size) for i in range(size)]
    stages = [[cmath.exp(-1j * math.tau * k / width) for k in range(width // 2)]
              for width in (2 ** i for i in range(1, 13))]
    chroma = [0.] * 12
    tuning = 0j
    weight = 0.
    for window in windows:
        if stop.is_set():
            raise InterruptedError()
        pcm = memoryview(window).cast("h")
        if max(max(pcm), -min(pcm)) < 90:
            continue
        spectrum = [pcm[i] * taper[i] for i in order]
        for twiddles in stages:
            half = len(twiddles)
            for base in range(0, size, 2 * half):
                for k, turn in enumerate(twiddles, base):
                    first, second = spectrum[k], spectrum[k + half] * turn
                    spectrum[k], spectrum[k + half] = first + second, first - second
        magnitudes = [abs(x) for x in spectrum[:1025]]
        top = max(magnitudes[40:])
        floor = max(top * .09, sum(magnitudes[40:]) / 120)
        for i in range(40, len(magnitudes) - 1):
            a, b, c = magnitudes[i - 1:i + 2]
            if b <= max(a, c, floor):
                continue
            a, b_log, c = math.log(a or 1), math.log(b), math.log(c or 1)
            bin_pos = i + .5 * (a - c) / (a - 2 * b_log + c)
            note = 69 + 12 * math.log2(bin_pos * 4800 / (size * 440))
            strength = (b / top) ** .7
            chroma[round(note) % 12] += strength
            tuning += strength * cmath.exp(1j * math.tau * note)
            weight += strength
    if not weight:
        return "", None
    cents = round(100 * cmath.phase(tuning) / math.tau) if abs(tuning) > .74 * weight else None
    names = "C C♯ D E♭ E F F♯ G A♭ A B♭ B".split()
    profiles = (
        ("major", (6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88)),
        ("minor", (6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17)),
    )
    scores = []
    spread = math.sqrt(sum((x - weight / 12) ** 2 for x in chroma))
    for mode, profile in profiles:
        mean = sum(profile) / 12
        norm = math.sqrt(sum((p - mean) ** 2 for p in profile))
        for root, name in enumerate(names):
            score = sum(chroma[(root + i) % 12] * (p - mean) for i, p in enumerate(profile))
            scores.append((score / (norm * spread or 1), f"{name} {mode}"))
    scores.sort(reverse=True)
    score, key = scores[0]
    if score < .60 or score - scores[1][0] < .15 or sum(x > weight * .045 for x in chroma) < 3:
        key = ""
    return key, cents


def nearest_beat(beats, at, lo=0, hi=None):
    from bisect import bisect_left

    hi = len(beats) if hi is None else hi
    i = bisect_left(beats, at, lo, hi)
    if i == hi or i > lo and at - beats[i - 1] <= beats[i] - at:
        return i - 1
    return i


def cut_audio(process, path, out, selection, rate, stop):
    start, end = (round(t * rate) for t in selection)
    count = end - start
    fade_in = min(round(rate * .002), count // 2) if start else 0
    fade_out = min(round(rate * .006), count // 2)
    filters = [f"atrim=start_sample={start}:end_sample={end}", "asetpts=N/SR/TB"]
    if fade_in:
        filters.append(f"afade=t=in:ns={fade_in}:curve=qsin")
    if fade_out:
        filters.append(f"afade=t=out:ss={count - fade_out}:ns={fade_out}")
    codec = ["-c:a", "pcm_s16le"]
    if out.suffix.lower() == ".mp3":
        codec = ["-map", "0:v?", "-c:v", "copy", "-c:a", "libmp3lame", "-b:a", "320k",
                 "-id3v2_version", "3"]
    with process(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-map", "0:a:0",
                  "-af", ",".join(filters), *codec, str(out)], stop,
                 stderr=subprocess.PIPE) as proc:
        error = proc.communicate(timeout=180)[1].decode("utf-8", "replace")
        if proc.returncode:
            for message in ("No space left", "Permission denied"):
                if message in error:
                    raise OSError(message)
            raise OSError("Couldn’t make the clip.")


def rpp_quote(text):
    for quote in ('"', "'", chr(96)):
        if quote not in text:
            return quote + text + quote
    if not any(c.isspace() for c in text) and text[0] not in ('"', "'", chr(96), '#', ';'):
        return text
    raise OSError('Reaper can’t read this file name. Rename the song and try again.')


def reaper_command():
    if MAC:
        return ['open', '-n', '-a', 'REAPER']
    for hive, key, name in (
        (winreg.HKEY_LOCAL_MACHINE,
         r'SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\REAPER', 'InstallLocation'),
        (winreg.HKEY_CLASSES_ROOT, r'Reaper.Project\shell\open64new\command', ''),
    ):
        for access in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, key, 0, winreg.KEY_READ | access) as opened:
                    value = os.path.expandvars(winreg.QueryValueEx(opened, name)[0]).strip()
                if name:
                    exe = Path(value.strip('"')) / 'reaper.exe'
                else:
                    match = re.match(r'^"([^"]+\.exe)"|^(.+?\.exe)(?:\s|$)', value, re.I)
                    if not match:
                        continue
                    exe = Path(match[1] or match[2])
                if exe.is_file():
                    return [str(exe), '-newinst', '-project']
            except OSError:
                pass
    raise OSError('Reaper isn’t installed on this computer')


def reaper_project(clip, title, length, bpm, key, tuning):
    title = re.sub(r'[\x00-\x1f]', ' ', title)
    if all(quote in title for quote in ('"', "'", chr(96))):
        title = title.replace('"', '”')
    if any(c in clip.name for c in '\r\n\t'):
        raise OSError('Reaper can’t read this file name. Rename the song and try again.')
    notes = [f'Tempo: {bpm:.3f} beats a minute' if bpm else 'Tempo: 120 (no clear beat)',
             f'Key: {key or "unclear"}',
             f'Tuning: {tuning:+d} cents' if tuning is not None else 'Tuning: unclear']
    lines = ['<REAPER_PROJECT 0.1 "7.0" 0', '  RIPPLE 0',
             f'  TEMPO {bpm or 120:.6f} 4 4', '  <NOTES 0',
             *(f'    |{note}' for note in notes), '  >', '  <TRACK',
             f'    NAME {rpp_quote(title)}', '    <ITEM', '      POSITION 0',
             f'      LENGTH {length:.9f}', '      SOFFS 0', '      PLAYRATE 1 1 0 -1 0 0.0025',
             f'      <SOURCE {"MP3" if clip.suffix.lower() == ".mp3" else "WAVE"}',
             f'        FILE {rpp_quote(clip.name)}', '      >', '    >', '  >', '>', '']
    return '\n'.join(lines)


def resolve_import(path, beats, length):
    import importlib.machinery
    import importlib.util

    library = os.environ.get('RESOLVE_SCRIPT_LIB') or (
               '/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/'
               'fusionscript.so' if MAC else
               r'C:\Program Files\Blackmagic Design\DaVinci Resolve\fusionscript.dll')
    waiting = 'Open your project in Resolve, then try again'
    failed = 'Couldn’t add the song to Resolve.'
    try:
        loader = importlib.machinery.ExtensionFileLoader('fusionscript', library)
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        resolve = module.scriptapp('Resolve')
        manager = resolve.GetProjectManager() if resolve else None
        project = manager.GetCurrentProject() if manager else None
    except (ImportError, OSError, AttributeError):
        return False, waiting
    if not project:
        return False, waiting
    pool = project.GetMediaPool()
    clips = pool.ImportMedia([path]) if pool else None
    if not clips:
        return False, failed
    clip = clips[0]
    try:
        fps = float(clip.GetClipProperty('FPS'))
    except (TypeError, ValueError):
        fps = 0
    count = 0
    if math.isfinite(fps) and fps > 0:
        frames = {round(beat * fps) for beat in beats if 0 <= beat < length}
        already = clip.GetMarkers() or {}  # the same clip may have been sent before
        for frame in sorted(frames):
            if frame < round(length * fps) and (
                    frame in already or clip.AddMarker(frame, 'Blue', 'Beat', '', 1)):
                count += 1
    return True, 'Added to your Resolve project' + (
        f' with {count} beat marker{"s" if count != 1 else ""}' if count else '')


class App:
    def __init__(self, root, dark=None):
        self.root = root
        self.events = queue.Queue()
        self.pending = deque()
        self.failed = {}  # why each song didn't work
        self.reminder = "", None  # a short message over the results, and the song it's about
        self.active = None
        self.search_stop = None
        self.batch_total = self.batch_saved = self.batch_failed = 0
        self.batch_summary = ""
        self.step = ""
        self.closed = threading.Event()
        self.process_lock = threading.Lock()
        self.processes = {}
        if not MAC:
            self.kernel = ctypes.WinDLL("kernel32")
            self.kernel.CreateJobObjectW.restype = ctypes.c_void_p
        self.saved = None
        self.editor = self.edit_stop = self.edit_button = None
        self.edit_ready = False
        self.edit_play_stop = self.edit_play_started = self.edit_play_timer = None
        self.title = ""
        self.thumb = None  # address of the current video's picture
        self.art_owner = None
        self.photo = None  # that picture, once loaded
        self.kind = "plain"
        self.panel_status = "", ""
        self.target = 0
        self.glide_timer = None
        self.motion = wants_motion()
        self.motions = {}   # timers of the small animations now running
        self.height = 0     # the window's, or what it's gliding to
        self.wave_rise = 1  # how far the Edit screen's waveform has risen
        self.wave_keys = False  # whether it was reached with Tab, so should show it
        self.wave_parts = {}   # its little pictures, by shape
        self.wave_over = ""    # which of its handles the mouse is on
        self.space_down = False
        self.hint_box, self.hint_label = None, None
        self.playlist = False
        self.words = ""     # the last search
        self.results = []   # what it found
        self.songs = ()     # the list it was for, if any
        self.missing = []   # songs from that list that weren't found
        self.best = set()   # the best versions in it
        self.page = 0
        self.showing = 0    # goes up with each page, so late pictures can be ignored
        self.covers = {}    # their pictures, kept so paging back doesn't reload them
        self.loaders = ThreadPoolExecutor(2)
        self.images = []
        self.scale = 1 if MAC else root.winfo_fpixels("1i") / 96  # Macs scale by themselves

        root.withdraw()
        root.title("YouTube to MP3")
        root.resizable(False, False)
        root.protocol("WM_DELETE_WINDOW", self.close)
        if MAC:
            root.createcommand("::tk::mac::Quit", self.close)
        root.iconphoto(True, *[
            self.image(app_icon(n)) for n in (64, 48, 32, 24, 16)])
        saved = load_settings()
        self.appearance = tk.StringVar(
            value=saved["Appearance"] if dark is None else "Dark" if dark else "Light")
        self.make_fonts()
        self.use_colors()
        self.build(saved)
        self.appearance.trace_add("write", lambda *_a: self.change_colors())
        self.center()
        self.entry.focus()
        self.poll()

    # Appearance

    def px(self, value):
        return round(value * self.scale)

    def image(self, data):
        picture = tk.PhotoImage(master=self.root, data=data)
        self.images.append(picture)
        return picture

    def make_fonts(self):
        def font(family, size, weight="normal"):
            # Mac points are smaller, so sizes there are given in pixels.
            return tkfont.Font(self.root, family=family, weight=weight,
                               size=-round(size * 4 / 3) if MAC else size)

        self.body = font(FONT, 10)
        self.strong = font(STRONG_FONT, 10, "bold" if MAC else "normal")
        self.under = self.strong.copy()
        self.under.config(underline=True)
        self.typing = font(FONT, 11)
        self.action = font(FONT, 12, "bold")
        self.heading = font(FONT, 18, "bold")

    def use_colors(self):
        """Light or dark. Each is a ttk theme, made the first time it's needed."""
        choice = self.appearance.get()
        self.dark = system_is_dark() if choice == "Automatic" else choice == "Dark"
        self.c = DARK if self.dark else LIGHT
        self.root.configure(bg=self.c["page"])
        style, name = ttk.Style(self.root), "dark" if self.dark else "light"
        if name in style.theme_names():
            style.theme_use(name)
        else:
            # A new theme gets the default one's shapes, but its settings have to be copied.
            style.theme_use("default")
            style.theme_create(name, parent="default", settings={
                part: {"configure": style.configure(part) or {}, "map": style.map(part)}
                for part in (".", "TButton", "TRadiobutton", "TCheckbutton", "TEntry")})
            style.theme_use(name)
            self.make_styles(style)

    def change_colors(self):
        save_setting("Appearance", self.appearance.get())
        before = self.dark
        self.use_colors()
        if self.dark == before:
            return
        # ttk repaints itself. These are drawn by hand.
        self.menu.config(**self.menu_colors())
        self.no_cover.config(data=self.empty_cover())
        self.draw_art()
        self.draw_ring()
        if self.editor is not None:
            self.wave.config(bg=self.c["fill"])
            self.draw_wave()
        self.color_title_bar()

    def color_title_bar(self):
        try:
            if MAC:
                self.root.tk.call("::tk::unsupported::MacWindowStyle", "appearance", ".",
                                  "darkaqua" if self.dark else "aqua")
            else:
                window, user32 = int(self.root.wm_frame(), 16), ctypes.windll.user32
                ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    window, 20, ctypes.byref(ctypes.c_int(self.dark)), 4)
                # Windows 10 only repaints the bar when the window gains or loses focus.
                active = user32.GetForegroundWindow() == window
                for state in (not active, active):
                    user32.SendMessageW(window, 0x86, state, 0)  # WM_NCACTIVATE
        except (AttributeError, OSError, tk.TclError):
            pass

    def make_styles(self, style):
        c, px = self.c, self.px
        style.configure(".", background=c["card"], foreground=c["text"], font=self.body)
        style.configure("Page.TFrame", background=c["page"])
        style.configure("Heading.TLabel", background=c["page"], font=self.heading)
        style.configure("Accent.Heading.TLabel", foreground=c["accent"])
        style.configure("Box.TLabel", background=c["field"], foreground=c["label"])
        style.configure("Link.Box.TLabel", foreground=c["accent"], font=self.strong)
        style.configure("Panel.TFrame", background=c["fill"])
        style.configure("Panel.TLabel", background=c["fill"], foreground=c["muted"])
        style.configure("Title.Panel.TLabel", foreground=c["text"], font=self.strong)
        style.configure("Title.TLabel", font=self.action)
        style.configure("Note.TLabel", foreground=c["muted"])
        style.configure("Error.Note.TLabel", foreground=c["error"])
        style.layout("Link.TButton", [("Button.label", {})])
        style.configure("Link.TButton", background=c["card"], foreground=c["accent"], font=self.strong)
        style.map("Link.TButton", background=[], font=[("active", self.under), ("focus", self.under)])
        style.configure("Gear.TButton", background=c["page"], borderwidth=0,
                        padding=(px(8), px(8), 0, px(8)))
        style.map("Gear.TButton", background=[])
        style.configure("Page.Gear.TButton", background=c["card"], padding=px(7))
        style.configure("Strong.TLabel", foreground=c["label"], font=self.strong)
        style.configure("Error.Strong.TLabel", foreground=c["error"])
        style.configure("Hint.TLabel", background=c["field"], foreground=c["muted"],
                        font=self.typing)
        for name, color, font in (("Row.TLabel", "muted", self.body),
                                  ("Title.Row.TLabel", "text", self.strong)):
            style.configure(name, background=c["card"], foreground=c[color], font=font)
            style.map(name, background=[("pressed", c["fill_press"]), ("active", c["fill"])])
        style.configure("Best.Row.TLabel", foreground=c["accent"])
        style.configure("Error.Row.TLabel", foreground=c["error"])
        style.configure("Edit.Row.TLabel", foreground=c["accent"], font=self.strong)

        # Icons: the style each belongs to, its size, and its colour at rest and pointed at.
        for part, name, size, color, over in (
                ("arrow", "Arrow.Heading.TLabel", 20, "muted", None),
                ("search", "Search.Hint.TLabel", 18, "muted", None),
                ("folder", "Folder.Box.TLabel", 20, "muted", None),
                ("gear", "Gear.TButton", 24, "muted", "accent"),
                ("left", "Left.Page.Gear.TButton", 18, "muted", "accent"),
                ("right", "Right.Page.Gear.TButton", 18, "muted", "accent"),
                ("save", "Save.Icon.Row.TLabel", 20, "muted", "accent"),
                ("waiting", "Waiting.Icon.Row.TLabel", 20, "muted", "accent"),
                ("folder", "Done.Icon.Row.TLabel", 20, "accent", None),
                ("remove", "Remove.Icon.Row.TLabel", 14, "muted", None),
                ("error", "Error.Icon.Row.TLabel", 20, "error", None)):
            def draw(color):
                return self.image(icon(part, 2 * px(size / 2), c[color]))

            states = [("disabled", draw("off"))] if part == "right" else []
            if over:
                lit = draw(over)
                states += ("active", lit), ("focus", lit)
            style.element_create(f"{name}.icon", "image", draw(color), *states)
            around = "Action.shape" if name.startswith(("Done", "Remove")) else "Label.border"
            style.layout(name, [(around, {"sticky": "nswe", "children": [
                ("Label.padding", {"sticky": "nswe", "children": [
                    (f"{name}.icon", {"sticky": ""})]})]})])
        thin, thick = max(1, px(1)), max(2, px(2))

        def element(name, border, default, *states):
            style.element_create(f"{name}.shape", "image", default, *states,
                                 border=border, padding=0, sticky="nswe")

        def button(name, shape, font, padding, color="text"):
            style.layout(name, [(f"{shape}.shape", {"sticky": "nswe", "children": [
                ("Button.padding", {"sticky": "nswe", "children": [
                    ("Button.label", {"sticky": ""})]})]})])
            style.configure(name, padding=padding, font=font, anchor="center",
                            foreground=c[color])
            style.map(name, foreground=[("disabled", c["off"])], background=[])

        # Pill buttons: black for the main action, grey for the rest.
        def pill(name, height, kind, font, side, color, edge=None, behind="card"):
            height = px(height)

            def shape(fill, ring=None):
                return self.image(rounded(height + px(24), height, height / 2, c[fill],
                                          c[ring or edge or fill],
                                          thick if ring else thin if edge else 0, c[behind]))

            normal = shape(kind)
            element(name, (height // 2 + 1, height // 2 - 1), normal, ("disabled", normal),
                    ("pressed", shape(f"{kind}_press")),
                    ("focus", shape(kind, "ink_ring" if kind == "ink" else "accent")),
                    ("active", shape(f"{kind}_hover")))
            button(f"{name}.TButton", name, font, (px(side), 0), color)

        pill("Primary", 50, "ink", self.action, 20, "on_ink")
        pill("Small", 36, "fill", self.strong, 14, "text")
        pill("Raised", 40, "raised", self.strong, 13, "text", "raised_edge", "fill")

        # Quality: the segmented control, a raised piece on a grey track.
        radius = px(10)
        size = 2 * radius + px(24)
        element("Segments", radius, self.image(rounded(
            size, size, radius, c["fill"], c["fill"], 0, c["card"])))
        style.layout("Segments.TFrame", [("Segments.shape", {"sticky": "nswe"})])
        radius = px(8)
        width, height = 2 * radius + px(24), px(34)

        def segment(fill, line, line_width=thin):
            return self.image(rounded(
                width, height, radius, c[fill], c[line], line_width, c["fill"]))

        element("Segment", radius + 1, segment("fill", "fill"),
                ("selected focus", segment("picked", "accent", thick)),
                ("selected", segment("picked", "picked_edge")),
                ("focus", segment("fill", "accent", thick)),
                ("active", segment("fill_hover", "fill_hover")))
        button("Segment.TRadiobutton", "Segment", self.strong, (px(8), 0), "label")
        style.map("Segment.TRadiobutton", foreground=[("selected", c["text"])])

        # Text field: a thin ring that turns blue with a soft glow while typing.
        # The glow sits in a margin that build() allows for.
        self.glow = px(4)
        radius = px(12)
        size = 2 * (radius + self.glow) + px(20)

        def field(fill, line, line_width=thin, glow=None):
            return self.image(rounded(size, size, radius, c[fill], c[line], line_width,
                                      c["card"], self.glow, glow and c[glow]))

        element("Field", radius + self.glow, field("field", "field_edge"),
                ("invalid", field("field", "error", max(1.5, 1.5 * self.scale))),
                ("focus", field("field", "field_focus", max(1.5, 1.5 * self.scale), "glow")))
        style.layout("Field.TEntry", [("Field.shape", {"sticky": "nswe", "children": [
            ("Entry.padding", {"sticky": "nswe", "children": [
                ("Entry.textarea", {"sticky": "we"})]})]})])
        style.configure("Field.TEntry", padding=(px(38) + self.glow, 0, px(12) + self.glow, 0), foreground=c["text"],
                        insertcolor=c["text"], selectbackground=c["accent"],
                        selectforeground=c["card"])

        # The folder box matches the field; the panel is a grey tile.
        size = 2 * radius + px(20)

        def box(fill, line, line_width=thin):
            return self.image(rounded(
                size, size, radius, c[fill], c[line], line_width, c["card"]))

        element("Box", radius, box("field", "field_edge"),
                ("focus", box("field", "accent", thick)))
        style.layout("Box.TFrame", [("Box.shape", {"sticky": "nswe"})])
        element("Row", radius, box("card", "card"), ("pressed", box("fill_press", "fill_press")),
                ("focus active", box("fill", "accent", thick)), ("active", box("fill", "fill")),
                ("focus", box("card", "accent", thick)))
        style.layout("Row.TFrame", [("Row.shape", {"sticky": "nswe"})])

        # The buttons inside a row look like part of it until reached with Tab.
        small = 2 * radius + px(2)

        def flat(fill):
            return self.image(rounded(small, small, radius, c[fill], c[fill], 0, c[fill]))

        def ringed(fill):
            return self.image(rounded(small, small, radius, c[fill], c["accent"], thick, c[fill]))

        element("Action", radius, flat("card"), ("pressed", flat("fill_press")),
                ("focus active", ringed("fill")), ("active", flat("fill")),
                ("focus", ringed("card")))
        style.layout("Edit.Row.TLabel", [("Action.shape", {"sticky": "nswe", "children": [
            ("Label.padding", {"sticky": "nswe", "children": [
                ("Label.label", {"sticky": "nswe"})]})]})])
        radius = px(16)
        size = 2 * radius + px(20)
        element("Tile", radius, box("fill", "fill"))
        style.layout("Tile.TFrame", [("Tile.shape", {"sticky": "nswe"})])

        # The card, with room around it for its shadow.
        radius, self.shade = px(18), px(20)
        size = 2 * (radius + self.shade) + px(32)
        element("Card", radius + self.shade, self.image(card(
            size, radius, self.shade, self.scale, c["card"], c["card_edge"], c["page"],
            c["shadow"])))
        style.layout("Card.TFrame", [("Card.shape", {"sticky": "nswe"})])

        thickness = max(4, px(4))
        # ttk finds the moving part by its "pbar" suffix.
        for name, color, behind in (("Slim.trough", "raised_edge", "fill"),
                                    ("Slim.pbar", "accent", "raised_edge")):
            style.element_create(name, "image", self.image(rounded(
                thickness * 4, thickness, thickness / 2, c[color], c[color], 0, c[behind])),
                border=(thickness // 2 + 1, 0), padding=0, sticky="we")
        style.layout("Slim.Horizontal.TProgressbar", [("Slim.trough", {
            "sticky": "we", "children": [("Slim.pbar", {"side": "left", "sticky": "w"})]})])

        # The Edit screen's play button and tick box.
        size, ring = px(36), max(1, px(2))

        def circle(fill, line=None, stronger=0):
            color = blend(c["text"], c[fill], stronger)
            return self.image(rounded(size, size, size / 2, color, c[line] if line else color,
                                      ring, c["card"]))

        style.element_create("Play.shape", "image", circle("accent"), ("disabled", circle("fill")),
                             ("pressed", circle("accent", stronger=.3)),
                             ("focus", circle("accent", "ink_ring")),
                             ("active", circle("accent", stronger=.15)))
        # It's "selected" while playing.
        play, stop, off = (self.image(play_icon(2 * px(9), c[color], shape)) for color, shape in (
            ("card", False), ("card", True), ("off", False)))
        style.element_create("Play.icon", "image", play, ("disabled", off), ("selected", stop))
        style.layout("Play.TButton", [("Play.shape", {"sticky": "nswe",
                     "children": [("Play.icon", {"sticky": ""})]})])

        size = px(18)

        def check(fill, line, mark=False):
            def pixel(x, y):
                x, y = x + .5, y + .5
                edge = edge_distance(x, y, size, size, px(4))
                color = mix(rgb(c[fill]), rgb(c[line]), cover(edge + px(1)))
                color = mix(color, rgb(c["card"]), cover(edge))
                if mark:
                    room = size * .62
                    distance = min(stroke_distance((x - size / 2) / room, (y - size / 2) / room, line)
                                   for line in CHECK)
                    color = mix(rgb(c["card"]), color, cover(distance * room - px(1)))
                return tuple(round(channel) for channel in color) + (255,)
            return self.image(png(size, size, pixel))

        style.element_create("Beat.check", "image", check("card", "field_edge"),
                             ("disabled", check("card", "off")),
                             ("selected focus", check("accent", "text", True)),
                             ("selected", check("accent", "accent", True)),
                             ("focus", check("card", "accent")))
        style.layout("Beat.TCheckbutton", [
            ("Beat.check", {"side": "left", "sticky": ""}),
            ("Checkbutton.padding", {"side": "left", "children": [("Checkbutton.label", {})]})])
        style.configure("Beat.TCheckbutton", padding=(px(7), px(3)), font=self.body)
        style.map("Beat.TCheckbutton", background=[], foreground=[("disabled", c["muted"])])

    def build(self, saved):
        px, glow = self.px, self.glow
        page = ttk.Frame(self.root, style="Page.TFrame", padding=(0, px(22), 0, 0))
        page.grid(sticky="nw")
        page.bind("<Configure>", lambda event: self.fit(event.width, event.height))

        header = ttk.Frame(page, style="Page.TFrame")
        header.grid(row=0, column=0, sticky="ew", padx=self.shade + px(20))
        header.columnconfigure(4, weight=1)
        ttk.Label(header, style="Heading.TLabel", image=self.image(
            app_icon(px(44)))).grid(padx=(0, px(12)))
        for i, (text, style) in enumerate((("YouTube", "Heading.TLabel"),
                                           ("", "Arrow.Heading.TLabel"),
                                           ("MP3", "Accent.Heading.TLabel"))):
            ttk.Label(header, text=text, style=style).grid(row=0, column=i + 1, padx=(0, px(6)))
        ttk.Button(header, style="Gear.TButton", cursor="hand2",
                   command=self.toggle_settings).grid(row=0, column=4, sticky="e")

        box = ttk.Frame(page, style="Card.TFrame", padding=(
            self.shade + px(20) - glow, self.shade + px(18),
            self.shade + px(20) - glow, self.shade + px(20)))
        box.grid(row=1, column=0)
        box.columnconfigure(0, weight=1, minsize=px(480) + 2 * glow)

        self.url = tk.StringVar()
        self.entry_label = ttk.Label(box, style="Strong.TLabel")
        self.entry_label.grid(row=1, column=0, sticky="w")
        row = self.link_row = self.row(box, 2)
        # The field's glow margin overlaps the gaps around it, so its edge still lines up.
        row.grid(pady=(px(6) - glow, px(18) - glow))
        self.entry = ttk.Entry(row, textvariable=self.url, style="Field.TEntry",
                               font=self.typing)
        row.rowconfigure(0, minsize=px(44) + 2 * glow)
        self.entry.grid(row=0, column=0, sticky="nsew")
        self.entry.bind("<Return>", lambda _e: self.start())
        self.hint = ttk.Label(self.entry, text="Search YouTube or paste a link", style="Hint.TLabel",
                              cursor="xterm")
        icon = ttk.Label(self.entry, style="Search.Hint.TLabel")
        icon.place(x=px(13) + glow, rely=.5, anchor="w")
        for widget in (self.hint, icon):
            widget.bind("<Button-1>", lambda _e: self.entry.focus())
        self.entry.bind("<Down>", lambda _e: self.move(0))
        self.root.bind("<Escape>", lambda _e: self.back())
        self.menu = tk.Menu(self.root, tearoff=False, font=self.body, **self.menu_colors())
        self.menu.add_command(label="Paste", command=self.paste)
        for widget in (self.entry, self.hint, icon):
            for click in ("<Button-2>", "<Button-3>", "<Control-Button-1>") if MAC else ("<Button-3>",):
                widget.bind(click, self.show_menu)

        # Below the link box: the home screen or the search results.
        self.files = saved["Files"]
        self.format, self.quality, self.finish, self.folder = (
            self.setting(name, saved[name]) for name in ("Format", "Quality", "Finish", "Folder"))
        card_box, box = box, ttk.Frame(box)
        self.view = self.home = box
        box.grid(row=3, column=0, sticky="ew")
        box.columnconfigure(0, weight=1)
        self.button = ttk.Button(box, style="Primary.TButton", command=self.start)
        self.button.grid(row=7, column=0, sticky="ew")
        row = ttk.Frame(box)
        row.grid(row=8, column=0, pady=(px(12), 0))
        self.summary = ttk.Label(row, style="Note.TLabel")
        self.summary.grid()
        self.folder_link = ttk.Button(row, style="Link.TButton", width=0, cursor="hand2",
                                      command=self.open_folder)
        self.folder_link.grid(row=0, column=1, padx=(px(4), 0))

        # What's happening now. Hidden until there is something to show.
        self.art_size = px(112), px(63)
        panel = self.panel = ttk.Frame(box, style="Tile.TFrame", padding=px(12))
        panel.grid(row=9, column=0, sticky="ew", pady=(px(12), 0))
        panel.grid_remove()
        panel.columnconfigure(1, weight=1)
        self.art = ttk.Label(panel, style="Panel.TLabel")
        self.art.grid(row=0, column=0, padx=(0, px(14)))
        area = ttk.Frame(panel, style="Panel.TFrame", height=self.art_size[1])
        area.grid(row=0, column=1, sticky="ew")
        area.grid_propagate(False)
        area.columnconfigure(0, weight=1)
        area.rowconfigure((0, 4), weight=1)  # centres the text
        self.status = tk.StringVar()
        self.status_label = ttk.Label(area, textvariable=self.status, style="Title.Panel.TLabel")
        self.status_label.grid(row=1, column=0, columnspan=2, sticky="w")
        self.detail = ttk.Label(area, style="Panel.TLabel")
        self.detail.grid(row=2, column=0, sticky="w")
        self.percent = ttk.Label(area, style="Panel.TLabel")
        self.percent.grid(row=2, column=1, sticky="e")
        self.progress = tk.DoubleVar()  # also drives the ring in the song's own row
        self.progress.trace_add("write", self.draw_ring)
        self.bar = ttk.Progressbar(area, maximum=100, variable=self.progress,
                                   style="Slim.Horizontal.TProgressbar")
        self.show_button = ttk.Button(panel, text="Show in folder", style="Raised.TButton",
                                      command=self.show_file)
        self.recent = saved["Recent"]
        self.build_recent()

        self.found = ttk.Frame(card_box, height=px(334))
        self.found.grid(row=3, column=0, sticky="ew")
        self.found.grid_propagate(False)
        self.found.columnconfigure(0, weight=1)
        self.build_results()
        self.build_settings(card_box)

        for child in card_box.winfo_children():
            if child is not self.link_row:
                child.grid(padx=glow)
        self.found.grid_remove()
        self.options.grid_remove()
        self.url.trace_add("write", lambda *_a: self.update_hint())
        self.settings_changed()

    def setting(self, name, value):
        """A value that is saved, and shown, as soon as it changes."""
        variable = tk.StringVar(value=value)

        def changed(*_args):
            save_setting(name, variable.get())
            self.settings_changed()

        variable.trace_add("write", changed)
        return variable

    def settings_changed(self):
        folder, kind = self.folder.get(), self.format.get()
        self.set_text(self.folder_label, folder, self.px(355), middle=True)
        name = self.shorten(os.path.basename(folder), self.px(260))
        # A whole drive has no name.
        self.summary.config(text=f"Saving {kind} files to" + (" your" if name else ""))
        self.folder_link.config(
            text=f"{name} folder" if name else self.shorten(folder, self.px(300)))
        if kind == "MP3":
            self.wav_note.grid_remove()
            self.quality_row.grid()
        else:
            self.quality_row.grid_remove()
            self.wav_note.grid()
        self.refresh_results()
        self.update_hint()

    def build_settings(self, parent):
        px = self.px
        box = self.options = ttk.Frame(parent)
        box.grid(row=3, column=0, sticky="ew")
        box.columnconfigure(0, weight=1)
        ttk.Label(box, text="Settings", style="Title.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Button(box, text="Done", style="Small.TButton", command=self.toggle_settings).grid(
            row=0, column=0, sticky="e")

        def label(row, text):
            ttk.Label(box, text=text, style="Strong.TLabel").grid(
                row=row, column=0, sticky="w", pady=(px(14), 0))

        label(1, "File type")
        self.segments(box, 2, self.format, CHOICES["Format"]).grid(pady=(px(6), px(8)))
        # MP3 has a quality to pick. WAV has a note in the same space, so nothing moves.
        box.rowconfigure(3, minsize=px(40))
        self.quality_row = self.segments(box, 3, self.quality, CHOICES["Quality"])
        self.quality_row.grid(pady=0)
        self.wav_note = ttk.Label(box, style="Note.TLabel", text=(
            "Best for editing. A 4-minute song is about 45 MB."))
        self.wav_note.grid(row=3, column=0, sticky="w")

        label(4, "Save to")
        row = self.row(box, 5)
        row.grid(pady=(px(6), 0))
        row.rowconfigure(0, minsize=px(44))
        holder = ttk.Frame(row, style="Box.TFrame", padding=(px(13), 0), cursor="hand2",
                           takefocus=True)
        holder.grid(row=0, column=0, sticky="nsew")
        holder.rowconfigure(0, weight=1)
        holder.columnconfigure(1, weight=1)
        ttk.Label(holder, style="Folder.Box.TLabel").grid(padx=(0, px(10)))
        self.folder_label = ttk.Label(holder, style="Box.TLabel")
        self.folder_label.grid(row=0, column=1, sticky="w")
        ttk.Label(holder, text="Change", style="Link.Box.TLabel").grid(row=0, column=2)
        for widget in (holder, *holder.winfo_children()):
            widget.bind("<Button-1>", lambda _e: self.browse())
        for key in ("<Return>", "<space>"):
            holder.bind(key, lambda _e: self.browse())
        holder.bind("<FocusIn>", lambda _e: holder.state(["focus"]))
        holder.bind("<FocusOut>", lambda _e: holder.state(["!focus"]))

        label(6, "After saving")
        self.segments(box, 7, self.finish, CHOICES["Finish"]).grid(pady=(px(6), 0))

        label(8, "Appearance")
        self.segments(box, 9, self.appearance, CHOICES["Appearance"]).grid(pady=(px(6), 0))

    def segments(self, parent, index, variable, options):
        row = self.row(parent, index)
        row.config(style="Segments.TFrame", padding=self.px(3))
        for i, name in enumerate(options):
            row.columnconfigure(i, weight=1, uniform="choice")
            ttk.Radiobutton(row, text=name, value=name, variable=variable,
                            style="Segment.TRadiobutton").grid(row=0, column=i, sticky="ew")
        return row

    def build_recent(self):
        px = self.px
        box = self.recent_box = ttk.Frame(self.home)
        box.grid(row=10, column=0, sticky="ew", pady=(px(18), 0))
        box.columnconfigure(0, weight=1)
        # In line with the icons under it.
        ttk.Label(box, text="Recent searches", style="Strong.TLabel").grid(
            sticky="w", padx=(px(9), 0), pady=(0, px(6)))
        ttk.Button(box, text="Clear", width=0, style="Link.TButton", cursor="hand2",
                   command=self.clear_recent).grid(
                       row=0, column=1, padx=(0, px(23)), pady=(0, px(6)))
        self.recent_rows = []
        for i in range(RECENT):
            row = ttk.Frame(box, style="Row.TFrame", padding=(px(8), 0), cursor="hand2",
                            takefocus=True)
            row.grid(row=i + 1, column=0, columnspan=2, sticky="ew")
            row.rowconfigure(0, minsize=px(36))
            row.columnconfigure(1, weight=1)
            icon = ttk.Label(row, style="Waiting.Icon.Row.TLabel")
            icon.grid(padx=(0, px(10)))
            row.words = ttk.Label(row, style="Title.Row.TLabel")
            row.words.grid(row=0, column=1, sticky="w")
            row.remove = ttk.Label(row, style="Remove.Icon.Row.TLabel", takefocus=True)
            row.remove.grid(row=0, column=2, sticky="ns", ipadx=px(3), padx=px(4), pady=px(3))
            row.parts, row.buttons = (row, icon, row.words, row.remove), (row.remove,)
            self.wire_row(row, i, self.use_recent)
            self.recent_rows.append(row)
        self.refresh_recent()

    def refresh_recent(self):
        for i, row in enumerate(self.recent_rows):
            if i < len(self.recent):
                self.set_text(row.words, self.recent[i], self.px(385), self.strong)
                row.grid()
            else:
                row.grid_remove()
        if self.recent and not self.search_stop:
            self.recent_box.grid()
        else:
            self.recent_box.grid_remove()

    def save_recent(self, searches):
        self.recent = searches[:RECENT]
        save_setting("Recent", "\n".join(self.recent))
        self.refresh_recent()

    def add_recent(self):
        if not self.playlist:
            self.save_recent([self.words] + [words for words in self.recent
                                             if words.lower() != self.words.lower()])

    def clear_recent(self):
        self.save_recent([])
        self.entry.focus()

    def use_recent(self, i, part):
        words = self.recent[i]
        if part is self.recent_rows[i].remove:
            self.save_recent(self.recent[:i] + self.recent[i + 1:])
            left = len(self.recent)
            if self.root.focus_get() in self.recent_rows[left].parts:  # that row has gone
                (self.recent_rows[left - 1].remove if left else self.entry).focus()
        else:
            self.entry.focus()
            self.url.set(words)
            self.search(words)

    def wire_row(self, row, i, use):
        """Light a row up under the mouse, and run use(i, part) when it or a button is chosen."""
        def light(_event):
            # Moving between a row's parts must not make it flicker.
            under = self.root.winfo_containing(*self.root.winfo_pointerxy())
            self.light_row(row, under in row.parts)

        for part in row.parts:
            part.bind("<Enter>", light)
            part.bind("<Leave>", light)
            part.bind("<ButtonPress-1>", lambda event: self.press(row, event.widget))
            part.bind("<ButtonRelease-1>", lambda _e: self.release(row, i, use))
        for part in (row, *row.buttons):
            # Buttons wait for the key to come up, so holding it can't remove several searches.
            for key in ("Return", "space"):
                part.bind(f"<{'Key' if part is row else 'KeyRelease'}-{key}>",
                          lambda _e, part=part: use(i, part))
            part.bind("<Down>", lambda _e: self.move(i + 1))
            part.bind("<Up>", lambda _e: self.move(i - 1))

    def build_results(self):
        px, found = self.px, self.found
        row = ttk.Frame(found)
        row.grid(row=0, column=0, sticky="w", pady=(0, px(6)))
        self.result_heading = ttk.Label(row, style="Strong.TLabel")
        self.result_heading.grid()
        self.result_link = ttk.Button(row, text="Show in folder", style="Link.TButton",
                                      cursor="hand2", command=lambda: self.show_file())
        self.add_button = ttk.Button(found, text="Add all", style="Small.TButton",
                                     command=self.add_all)
        self.add_button.grid(row=0, column=1, pady=(0, px(6)))
        self.add_button.grid_remove()
        ttk.Button(found, style="Left.Page.Gear.TButton", cursor="hand2",
                   command=self.back).grid(row=0, column=2, padx=(px(8), 0), pady=(0, px(6)))
        self.page_label = ttk.Label(found, style="Note.TLabel", anchor="center")
        self.page_label.grid(row=0, column=3, pady=(0, px(6)))
        self.next_button = ttk.Button(found, style="Right.Page.Gear.TButton",
                                      cursor="hand2", command=lambda: self.show_page(self.page + 1))
        self.next_button.grid(row=0, column=4, pady=(0, px(6)))
        self.cover_size = px(80), px(45)
        self.no_cover = self.image(self.empty_cover())
        self.rows = []
        self.song_row = None  # the row of the song being saved, if it's on this page
        self.ring, self.ring_step = tk.PhotoImage(master=self.root), None
        self.ring_size = 2 * px(11)
        # The tick drawn when a song is saved, and which song it's for.
        self.tick, self.ticked = tk.PhotoImage(master=self.root), None
        self.stop_pressed = self.pressed = None
        for i in range(PER_PAGE):
            row = ttk.Frame(found, style="Row.TFrame", padding=(px(6), 0, px(2), 0),
                            cursor="hand2", takefocus=True)
            row.grid(row=i + 1, column=0, columnspan=5, sticky="nsew")
            found.rowconfigure(i + 1, weight=1, uniform="row")
            row.columnconfigure(1, weight=1)
            row.columnconfigure(3, minsize=px(24) + self.ring_size)  # easy to hit
            row.rowconfigure((0, 3), weight=1)  # centres the text
            row.cover = ttk.Label(row, style="Row.TLabel")
            row.cover.grid(row=0, column=0, rowspan=4, padx=(0, px(12)))
            row.title = ttk.Label(row, style="Title.Row.TLabel")
            row.title.grid(row=1, column=1, sticky="w")
            row.detail = ttk.Label(row, style="Row.TLabel")
            row.detail.grid(row=2, column=1, sticky="w")
            row.retry = ttk.Label(row, text=" · Click to try again", style="Row.TLabel")
            row.check = ttk.Label(row, text="✓", style="Best.Row.TLabel")
            row.edit = ttk.Label(row, text="Edit", style="Edit.Row.TLabel", takefocus=True,
                                 padding=(px(10), px(12)))
            row.icon = ttk.Label(row, style="Row.TLabel", anchor="center")
            row.icon.grid(row=0, column=3, rowspan=4, sticky="nsew",
                          pady=px(8))  # clear of the round corners
            row.parts = (row, row.cover, row.title, row.detail, row.retry, row.check, row.icon,
                         row.edit)
            row.buttons = row.edit, row.icon  # once the song is saved
            self.wire_row(row, i, self.use_result)
            self.rows.append(row)

    def empty_cover(self):
        return artwork(*self.cover_size, self.px(6), self.c["raised_edge"], None,
                       logo=self.c["muted"])

    def menu_colors(self):
        return dict(bg=self.c["field"], fg=self.c["text"], activebackground=self.c["fill_press"],
                    activeforeground=self.c["text"])

    def light_row(self, row, active, pressed="!pressed"):
        for part in row.parts:
            part.state(["active" if active else "!active", pressed])

    def row(self, parent, index):
        frame = ttk.Frame(parent)
        frame.grid(row=index, column=0, sticky="ew", pady=(self.px(6), self.px(18)))
        frame.columnconfigure(0, weight=1)
        return frame

    def center(self):
        self.root.update_idletasks()
        # The window grows downwards for the other screens, so leave room for that.
        width, self.height = self.root.winfo_reqwidth(), self.root.winfo_reqheight()
        x = (self.root.winfo_screenwidth() - width) // 2
        y = max(0, (self.root.winfo_screenheight() - self.height - self.px(300)) // 2 - self.px(30))
        self.root.geometry(f"{width}x{self.height}+{x}+{y}")
        self.color_title_bar()
        if not MAC:
            # Windows redraws every widget each time a Tk window changes size, unless told not to.
            user32, style = ctypes.windll.user32, -26
            for window in (int(self.root.wm_frame(), 16), self.root.winfo_id()):
                window = ctypes.c_void_p(window)
                user32.SetClassLongW(window, style, user32.GetClassLongW(window, style) & ~3)
        self.root.deiconify()

    def animate(self, name, seconds, draw):
        """Call draw with 0 to 1 until the time is up, in place of any animation by that name."""
        started = None

        def step():
            nonlocal started
            started = started or time.monotonic()
            at = min((time.monotonic() - started) / seconds, 1)
            if at < 1:
                self.motions[name] = self.root.after(15, step)
            else:
                self.motions.pop(name, None)
            draw(at)

        if name in self.motions:
            self.root.after_cancel(self.motions.pop(name))
        if self.motion:
            self.motions[name] = self.root.after_idle(step)
        else:
            draw(1)

    def fit(self, width, height):
        """Glide the window to the height of what it shows."""
        if self.height and height != self.height:
            before, self.height = self.root.winfo_height(), height
            self.animate("window", .2, lambda at: self.root.geometry(
                f"{width}x{round(before + (height - before) * ease(at))}"))

    def shorten(self, text, width, middle=False, font=None):
        measure = (font or self.body).measure
        if measure(text) <= width:
            return text
        for keep in range(len(text) - 1, 0, -1):
            left = keep // 3 if middle else keep
            short = text[:left].rstrip() + "\u2026" + (text[left - keep:] if middle else "")
            if measure(short) <= width:
                return short
        return "\u2026"

    def set_hint(self, label, text, shown):
        """Show the full text when the mouse rests on a label it didn't fit in."""
        new = not hasattr(label, "hint")
        label.hint = text if shown != text and "\u2026" in shown else ""
        if new:
            label.bind("<Enter>", lambda _e: self.wait_hint(label), add="+")
            for event in ("<Leave>", "<ButtonPress>", "<Unmap>"):
                label.bind(event, lambda _e: self.hide_hint(), add="+")
        elif label is self.hint_label:
            self.hide_hint()

    def wait_hint(self, label):
        self.hide_hint()
        if label.hint:
            self.motions["hint"] = self.root.after(500, self.show_hint, label)

    def show_hint(self, label):
        c, px = self.c, self.px
        self.motions.pop("hint")
        self.hint_label = label
        self.hint_box = box = tk.Toplevel(self.root, bg=c["off"])
        box.withdraw()
        if MAC:
            box.tk.call("::tk::unsupported::MacWindowStyle", "style", box, "help", "noActivates")
        box.overrideredirect(True)
        tk.Label(box, text=label.hint, bg=c["card"], fg=c["text"], font=self.body, justify="left",
                 wraplength=px(400), padx=px(8), pady=px(5)).pack(padx=1, pady=1)
        box.update_idletasks()
        x, y = label.winfo_rootx() - px(8), label.winfo_rooty() + label.winfo_height() + px(4)
        if y + box.winfo_reqheight() > self.root.winfo_screenheight():
            y = label.winfo_rooty() - box.winfo_reqheight() - px(4)
        box.geometry(f"+{x}+{y}")
        box.deiconify()

    def hide_hint(self):
        timer = self.motions.pop("hint", None)
        if timer:
            self.root.after_cancel(timer)
        if self.hint_box:
            self.hint_box.destroy()
        self.hint_box = self.hint_label = None

    def set_text(self, label, text, width, font=None, middle=False):
        shown = self.shorten(text, width, middle, font)
        label.config(text=shown)
        self.set_hint(label, text, shown)

    def wrap(self, text, width, font):
        """Fit text on two lines, ending in an ellipsis if it is too long."""
        words, first = text.split(), ""
        while words and font.measure(f"{first} {words[0]}".strip()) <= width:
            first = f"{first} {words.pop(0)}".strip()
        if not first:
            return self.shorten(text, width, font=font)
        rest = self.shorten(" ".join(words), width, font=font)
        return f"{first}\n{rest}" if rest else first

    def label_entry(self, text="", style="Strong.TLabel"):
        """A message over the search box, shown only when there is something to say."""
        self.entry_label.config(text=text, style=style)
        if text and self.view in (self.home, self.found):
            self.entry_label.grid()
        else:
            self.entry_label.grid_remove()

    def update_hint(self):
        text = self.url.get()
        tidy = one_line(text)
        if tidy != text:
            self.url.set(tidy)
        self.entry.state(["!invalid"])
        self.label_entry()
        if as_link(self.url.get().strip()) or songs_in(self.url.get()) and self.url.get() != self.words:
            self.show(self.home)
        self.button.config(text=self.button_text())
        if not self.active and not self.search_stop:
            songs = songs_in(self.url.get())
            have = [self.saved_file(video_key(link)) for link in links_in(self.url.get())]
            if have and all(self.is_saved(path) for path in have):
                self.saved = have[-1]
                ready = HAVE_IT, Path(self.saved).name, "done"
            elif songs:
                ready = LIST_READY, f"Press Show songs to find all {len(songs)}.", "plain"
            else:
                ready = "Link ready", f"Press {self.button_text()} to start.", "plain"
            if songs or is_youtube_url(as_link(self.url.get().strip()) or ""):
                if self.panel_status[:3] != ready:
                    self.photo = self.art_owner = None  # the last song's picture
                    self.show_status(*ready)
            elif self.panel_status[0] in ("Link ready", LIST_READY, HAVE_IT):
                self.show_status("", "")
        if self.url.get():
            self.hint.place_forget()
        else:
            self.hint.place(x=self.px(39) + self.glow, rely=.5, anchor="w")

    def button_text(self):
        link = as_link(self.url.get().strip())
        if link and is_youtube_url(link) and playlist_link(link) or songs_in(self.url.get()):
            return "Show songs"
        return "Save as " + self.format.get() if link else "Search YouTube"

    def saved_file(self, key):
        """The file saved from a video, preferring the type being saved now."""
        kinds = ".wav", ".mp3"
        for kind in kinds if self.format.get() == "WAV" else kinds[::-1]:
            path = self.files.get(key + kind, "")
            if os.path.isfile(path):
                return path
        return ""

    def is_saved(self, path):
        """Whether a saved file is also the type being saved now."""
        return path.lower().endswith("." + self.format.get().lower())

    # Search results

    def editing(self):
        """Whether the Edit screen is open, or waiting behind Settings."""
        return self.editor is not None and self.editor in (
            self.view, self.view is self.options and self.before)

    def show(self, view):
        """Keep background search results from replacing the editor."""
        if self.edit_stop and self.editing() and view in (self.home, self.found):
            self.edit_before = view
            return
        if self.view is self.options:
            self.before = view  # wait until Settings is closed
            return
        self.view = view
        if view is self.home:
            self.showing += 1
            self.refresh_recent()
        for part in (self.home, self.found, self.options, self.editor):
            if part is not None and part is not view:
                part.grid_remove()
        if view in (self.options, self.editor):
            self.link_row.grid_remove()
            self.entry_label.grid_remove()
        else:
            self.link_row.grid()
            if self.entry_label["text"]:
                self.entry_label.grid()
        view.grid()

    def toggle_settings(self):
        if self.view is self.options:
            self.view = None
            self.show(self.before)
            (self.wave if self.view is self.editor else self.entry).focus_set()
        else:
            if self.view is self.editor:
                self.stop_preview()
            self.before = self.view
            self.show(self.options)
            self.root.focus()

    def page_videos(self):
        return self.results[self.page * PER_PAGE:(self.page + 1) * PER_PAGE]

    def show_page(self, page):
        self.page = page
        self.reminder = "", None
        self.showing += 1
        videos = self.page_videos()
        for i, row in enumerate(self.rows):
            self.light_row(row, False)
            if i >= len(videos):
                row.grid_remove()
                continue
            video = videos[i]
            row.grid()
            cover = self.covers.get(video["id"])
            row.cover.config(image=cover or self.no_cover)
            if not cover:
                self.loaders.submit(self.load_cover, self.showing, i, video["id"])
        pages = math.ceil(len(self.results) / PER_PAGE)
        # As wide as the longest one, so the arrows stay put.
        self.page_label.config(text=f"{page + 1} of {pages}", width=len(f"{pages} of {pages}"))
        self.next_button.state(["!disabled" if page + 1 < pages else "disabled"])
        if self.playlist:
            self.add_button.grid()
        else:
            self.add_button.grid_remove()
        self.refresh_results()
        self.show(self.found)

    def load_cover(self, showing, i, video_id):
        if showing == self.showing:
            data = fetch_thumbnail(self.process, THUMBNAIL % video_id, *self.cover_size)
            if data:
                self.events.put(("cover", (showing, i, video_id, artwork(
                    *self.cover_size, self.px(6), self.c["raised_edge"], None, data))))

    def back(self):
        if self.view is self.options:
            self.toggle_settings()
        elif self.view is self.editor:
            self.done_edit()
        elif self.view is self.home:
            return
        elif self.page:
            self.show_page(self.page - 1)
        else:
            self.show(self.home)
            self.entry.focus()

    def move(self, i):
        """Arrow keys: from the search box down through the rows under it and back."""
        rows = self.rows if self.view is self.found else self.recent_rows
        if i < 0:
            self.entry.focus()
        elif i < len(rows) and rows[i].winfo_ismapped():
            rows[i].focus()

    def aim(self, row, part):
        """What a click on part of a row is for: one of its buttons or the row itself."""
        if part in row.buttons and row.buttons[0].winfo_manager():
            return part
        return row if part in row.parts else None

    def press(self, row, part):
        self.light_row(row, True, "pressed")
        self.pressed = self.aim(row, part)
        # A double-click on the arrow must not stop the song it just started.
        if (row is self.song_row and part is row.icon
                and time.monotonic() - self.song_started > .6):
            self.stop_pressed = self.active[1]
            self.draw_ring()

    def release(self, row, i, use):
        self.light_row(row, False)
        # Letting go somewhere else is a change of mind.
        under = self.root.winfo_containing(*self.root.winfo_pointerxy())
        if self.stop_pressed:
            stop, self.stop_pressed = self.stop_pressed, None
            if under is row.icon and self.active and stop is self.active[1]:
                self.stop_processes(stop)
            self.draw_ring()
        elif under and self.aim(row, under) is self.pressed:
            use(i, self.pressed)

    def use_result(self, i, part):
        path = self.saved_file(self.page_videos()[i]["id"])
        if part is self.rows[i]:
            self.pick(i)
        elif path:
            (self.open_edit if part is self.rows[i].edit else self.show_file)(path)
        else:
            self.cannot_edit(MISSING_SONG)
            self.refresh_results()

    def pick(self, i):
        videos = self.page_videos()
        if 0 <= i < len(videos):
            key = videos[i]["id"]
            if self.is_saved(self.saved_file(key)) and self.reminder[1] != key:
                self.remind("Already saved. Click again for a copy.", key)
            else:
                self.remind("")
                self.add_videos([videos[i]])

    def add_all(self):
        new = [video for video in self.results if not self.is_saved(self.saved_file(video["id"]))]
        self.remind("" if new else "You already have all of these")
        self.add_videos(new)

    def remind(self, text, key=None):
        self.reminder = reminder = text, key
        self.refresh_heading()
        if text:
            self.root.after(5000, lambda: self.reminder is reminder and self.remind(""))

    def refresh_results(self):
        waiting = {job["key"] for job in self.pending}
        working = self.active and self.active[0]["key"]
        self.song_row = None
        for row, video in zip(self.rows, self.page_videos()):
            key = video["id"]
            saved = self.saved_file(key)
            state = ("waiting" if key in waiting
                     else "error" if key in self.failed else "done" if saved else "save")
            moving = self.ring if key == working else self.tick if key == self.ticked else ""
            row.icon.config(image=moving, style="Row.TLabel" if moving
                            else f"{state.title()}.Icon.Row.TLabel",
                            takefocus=state == "done" and key != working)
            width = self.px(326)
            row.retry.grid_remove()
            row.check.grid_remove()
            if key == working:
                self.song_row = row
                row.edit.grid_remove()
                self.set_text(row.title, video["title"], width, self.strong)
                continue
            if state == "done":
                row.edit.grid(row=0, column=2, rowspan=4)
                width -= row.edit.winfo_reqwidth()
            else:
                row.edit.grid_remove()
            self.set_text(row.title, video["title"], width, self.strong)
            if state == "error":
                why = re.split(r"\. |\.$|, so | and try ", self.failed[key])[0]
                why = self.shorten(why, width - row.retry.winfo_reqwidth())
                row.detail.config(text=why, style="Error.Row.TLabel")
                row.retry.grid(row=2, column=1, sticky="w", padx=(row.detail.winfo_reqwidth(), 0))
                continue
            duration = video.get("duration")
            length = f" · {clock(duration)}" if duration else ""
            if state == "done":
                length += f"  ✓ Saved as {Path(saved).suffix[1:].upper()}"
            best = "Best version · " if key in self.best else ""
            channel = self.shorten(video.get("channel") or "YouTube",
                                   width - self.body.measure(best + length))
            row.detail.config(text=best + channel + length,
                              style="Best.Row.TLabel" if best else "Row.TLabel")
            if state == "done":
                # A label has one colour, so a blue check covers the grey one.
                before = self.body.measure(row.detail["text"].rpartition("✓")[0])
                row.check.grid(row=2, column=1, sticky="w", padx=(before, 0))
        self.refresh_heading()

    def refresh_heading(self):
        text = self.batch_summary or "Choose a song to save"
        if self.active:
            text = self.step
            if self.batch_total > 1:
                text += f" {self.position()} of {self.batch_total}"
            percent = self.percent["text"]
            if self.song_row:
                self.song_row.detail.config(text=f"{self.step} {percent}", style="Row.TLabel")
                self.draw_ring()
            elif percent:
                text += f", {percent}"
        self.result_heading.config(text=self.reminder[0] or text)
        if (self.batch_summary and self.batch_saved and not self.active and not self.reminder[0]
                and (self.strong.measure(text) < self.px(160) or not self.add_button.winfo_manager())):
            self.result_link.grid(row=0, column=1, padx=(self.px(12), 0))
        else:
            self.result_link.grid_remove()

    # Progress

    def draw_ring(self, *_args):
        if not self.song_row:
            return
        busy, value = str(self.bar["mode"]) == "indeterminate", self.progress.get()
        grow = min((time.monotonic() - self.song_started) / .25, 1)
        pressed = self.stop_pressed or self.active[1].is_set()
        step = busy, self.dark, self.step, value // 2 if busy else round(value), grow, pressed
        if step != self.ring_step:
            self.ring_step = step
            start, length = (value / 100 % 1, .8) if busy else (0, value / 100)
            self.ring.config(data=progress_ring(
                self.ring_size, max(2, self.px(2.5)), self.c["raised_edge"],
                self.c["muted" if self.step == "Getting ready" else "accent"],
                start, length, ease(grow), stop=.7 if pressed else 1))

    def draw_tick(self, at):
        """The full ring fades while its square turns into a tick."""
        self.tick.config(data=progress_ring(
            self.ring_size, max(2, self.px(2.5)), self.c["accent"], self.c["accent"],
            shown=1 - at, stop=max(1 - at * 4, 0), tick=ease(max(at - .25, 0) / .75)))
        if at == 1:
            self.animate("tick", .8, self.end_tick)

    def end_tick(self, at):
        """The tick stays a moment, then makes way for the folder button."""
        if at == 1:
            self.ticked = None
            self.refresh_results()

    def draw_art(self):
        c, px = self.c, self.px
        width, height = self.art_size
        photo, back, logo, badge = self.photo, c["raised_edge"], c["muted"], None
        if self.kind == "done":
            size = px(10)
            badge = (width - size - px(5), height - size - px(5), size, c["accent"],
                     c["card"], CHECK, px(2))
        elif self.kind == "error":
            photo, logo, back = None, None, blend(c["error"], c["fill"], .16)
            badge = (width / 2, height / 2, px(13), c["error"], c["card"], EXCLAIM, 0)
        self.art_image = tk.PhotoImage(master=self.root, data=artwork(
            width, height, px(8), back, c["fill"], photo, logo, badge))
        self.art.config(image=self.art_image)

    def show_status(self, title, detail, kind="plain", bar=None):
        """kind is plain, done or error; bar is None (hidden), "busy" or "percent"."""
        self.panel_status = title, detail, kind, bar
        self.panel.grid() if title else self.panel.grid_remove()
        width = self.px(480 - 24 - 112 - 14 - 4)
        busy = bool(self.active or self.search_stop)
        if busy or kind == "done":
            self.show_button.config(text="Cancel" if busy else "Show in folder",
                                    command=self.cancel if busy else self.show_file)
            self.show_button.grid(row=0, column=2, padx=(self.px(12), 0))
            width -= self.show_button.winfo_reqwidth() + self.px(12)
        can_edit = kind == "done" and not busy and self.saved
        if can_edit:
            if self.edit_button is None:
                self.edit_button = ttk.Button(self.show_button.master, text="Edit", width=0,
                                              style="Raised.TButton", command=self.open_edit)
            self.edit_button.grid(row=0, column=3, padx=(self.px(6), 0))
            width -= self.edit_button.winfo_reqwidth() + self.px(6)
        elif self.edit_button is not None:
            self.edit_button.grid_remove()
        self.status.set(self.wrap(title, width, self.strong) if kind == "done" else
                        self.shorten(title, width, font=self.strong))
        self.set_hint(self.status_label, title, self.status.get())
        if not (busy or kind == "done"):
            self.show_button.grid_remove()
        if bar == "percent":
            detail = self.shorten(detail, width - self.body.measure("100%  "))
        elif can_edit:
            detail = self.shorten(detail, width)
        else:
            detail = self.wrap(detail, width, self.body)
        self.detail.config(text=detail)
        self.percent.config(text="")
        if self.glide_timer:
            self.root.after_cancel(self.glide_timer)
            self.glide_timer = None
        self.bar.stop()
        self.target = 0
        if bar:
            self.bar.config(mode="indeterminate" if bar == "busy" else "determinate")
            self.progress.set(0)
            self.bar.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(self.px(9), 0))
            if bar == "busy":
                self.bar.start(15)
        else:
            self.bar.grid_remove()
        self.kind = kind
        self.draw_art()

    def glide(self):
        """Ease the bar towards the latest progress instead of jumping."""
        gap = self.target - self.progress.get()
        self.glide_timer = None
        if str(self.bar["mode"]) == "determinate" and gap > .2:
            self.progress.set(self.progress.get() + gap * .2)
            self.glide_timer = self.root.after(16, self.glide)

    # Song editor

    def build_editor(self):
        px, c = self.px, self.c
        box = self.editor = ttk.Frame(self.home.master)
        box.grid(row=3, column=0, sticky="ew", padx=self.glow)
        box.columnconfigure(0, weight=1)
        self.edit_title = ttk.Label(box, style="Title.TLabel")
        self.edit_title.grid(row=0, column=0, sticky="w")
        self.edit_summary = ttk.Label(box, style="Note.TLabel")
        self.edit_summary.grid(row=1, column=0, columnspan=2, sticky="w")
        self.edit_done = ttk.Button(box, text="Done", style="Small.TButton", command=self.done_edit)
        self.edit_done.grid(row=0, column=1, sticky="e")
        tile = ttk.Frame(box, style="Tile.TFrame", padding=px(8))
        tile.grid(row=2, columnspan=2, sticky="ew", pady=(px(14), px(10)))
        self.wave = tk.Canvas(tile, width=px(464), height=px(80), bg=c["fill"], bd=0,
                              highlightthickness=0, takefocus=True)
        self.wave.grid()
        for event in ("<Configure>", "<FocusIn>", "<FocusOut>"):
            self.wave.bind(event, lambda _e: self.draw_wave())
        self.root.bind("<Tab>", lambda _e: setattr(self, "wave_keys", True))
        for event in ("<Button-1>", "<B1-Motion>"):
            self.wave.bind(event, self.drag_wave)
        self.wave.bind("<ButtonRelease-1>", self.release_wave)
        for event in ("<Motion>", "<Leave>"):
            self.wave.bind(event, self.point_wave)
        self.wave.bind("<Left>", lambda _e: self.nudge_wave(-1))
        self.wave.bind("<Right>", lambda _e: self.nudge_wave(1))
        row = ttk.Frame(box)
        row.grid(row=3, columnspan=2, sticky="ew")
        self.edit_play = ttk.Button(row, style="Play.TButton", command=self.toggle_play)
        self.edit_play.grid(row=0, column=0)
        self.edit_range = ttk.Label(row, style="Note.TLabel")
        self.edit_range.grid(row=0, column=1, padx=px(10))
        ttk.Label(box, text="Length", style="Strong.TLabel").grid(
            row=4, column=0, sticky="w", pady=(px(14), 0))
        self.edit_length = tk.StringVar()
        row = self.segments(box, 5, self.edit_length, LENGTHS)
        row.grid(columnspan=2, pady=(px(6), px(10)))
        self.edit_lengths = row.winfo_children()
        self.edit_length.trace_add("write", lambda *_a: self.change_length())
        self.edit_snap = tk.BooleanVar()
        self.edit_check = ttk.Checkbutton(box, text="Start and end on a beat", style="Beat.TCheckbutton",
                                         variable=self.edit_snap, command=self.snap_changed)
        self.edit_check.grid(row=6, columnspan=2, sticky="w", pady=(0, px(14)))
        self.edit_save = ttk.Button(box, style="Primary.TButton", command=lambda: self.export_edit("save"))
        self.edit_save.grid(row=7, columnspan=2, sticky="ew")
        row = ttk.Frame(box)
        row.grid(row=8, columnspan=2, sticky="ew", pady=(px(8), 0))
        self.edit_exports = []
        for i, (label, kind) in enumerate((("Open in Reaper", "reaper"), ("Send to Resolve", "resolve"))):
            row.columnconfigure(i, weight=1, uniform="export")
            button = ttk.Button(row, text=label, style="Small.TButton",
                                command=lambda kind=kind: self.export_edit(kind))
            button.grid(row=0, column=i, sticky="ew", padx=(0, px(4)) if not i else (px(4), 0))
            self.edit_exports.append(button)
        # Makes room for messages at the first one, then keeps it so the window doesn't jump.
        row = self.edit_note = ttk.Frame(box)
        row.grid(row=9, columnspan=2, sticky="ew", pady=(px(12), 0))
        row.columnconfigure(0, weight=1)
        self.edit_result = ttk.Label(row, style="Note.TLabel")
        self.edit_result.grid(sticky="w")
        self.edit_link = ttk.Button(row, text="Show in folder", style="Link.TButton", cursor="hand2",
                                    command=lambda: self.show_file(self.edit_saved))
        self.play_lock = threading.Lock()
        # As in other editors, Space always plays. Enter presses the chosen button instead.
        for widget in (self.wave, self.edit_play, self.edit_done, *self.edit_lengths, self.edit_check,
                       self.edit_save, *self.edit_exports, self.edit_link):
            for event in ("<KeyPress-space>", "<KeyRelease-space>"):
                widget.bind(event, self.press_space)
            if widget is not self.wave:
                widget.bind("<Return>", lambda _e, widget=widget: widget.invoke())
        self.edit_length.set("30 sec")
        box.grid_remove()

    def open_edit(self, path=None):
        if self.edit_stop:
            return
        self.edit_source = Path(path or self.saved)
        self.label_entry()
        if not self.edit_source.is_file():
            self.cannot_edit(MISSING_SONG)
            return
        self.edit_stop = threading.Event()
        self.work(self.analyze_edit, self.edit_stop, self.edit_source)

    def cannot_edit(self, reason):
        if self.view is self.found or self.active:
            self.label_entry(reason, "Error.Strong.TLabel")  # the panel is hidden or busy
        else:
            detail = "It has been moved or deleted." if reason == MISSING_SONG else ""
            self.show_status(reason, detail, "error")

    def analyze_edit(self, stop, path):
        try:
            duration, rate = edit_probe(self.process, path, stop)
            self.events.put(("edit", (stop, "open", (duration, rate))))
            result = listen_to_song(self.process, path, duration, stop)
            self.events.put(("edit", (stop, "analysis", result)))
        except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
            if not stop.is_set():
                self.events.put(("edit", (stop, "listen_error",
                                          edit_error(exc, path, "Couldn’t read this song."))))

    def show_editor(self, duration, rate):
        if self.editor is None:
            self.build_editor()
        self.edit_before = self.before if self.view is self.options else self.view
        self.edit_duration, self.edit_rate = duration, rate
        self.edit_peaks, self.edit_beats, self.edit_start = [], [], 0.
        self.edit_tempo, self.edit_key, self.edit_tuning = 0, "", None
        self.edit_selection, self.edit_drag = (0., duration), None
        self.edit_cache, self.edit_busy = {}, False
        self.edit_ready = False
        self.edit_length.set("30 sec" if duration > 30 else "Full song")
        self.edit_snap.set(True)
        self.edit_check.config(text="Start and end on a beat")
        width = self.px(468) - self.edit_done.winfo_reqwidth()
        self.set_text(self.edit_title, self.edit_source.stem, width, self.action)
        self.edit_summary.config(text="Listening to the song…")
        self.edit_message("")
        self.edit_note.grid_remove()
        self.update_editor()
        self.show(self.editor)
        if self.view is self.editor:
            self.wave_keys = False
            self.wave.focus_set()

    def done_edit(self):
        self.stop_preview()
        self.stop_processes(self.edit_stop)
        self.edit_stop = None
        self.edit_ready = False
        self.edit_peaks, self.edit_beats, self.edit_cache = [], [], {}
        self.show(self.edit_before)
        self.entry.focus()

    def edit_message(self, text, style="Note.TLabel", saved=None):
        """saved is the clip that a "Show in folder" link should open."""
        width, self.edit_saved = self.px(480), saved
        if text:
            self.edit_note.grid()
        if saved:
            self.edit_link.grid(row=0, column=1)
            width -= self.edit_link.winfo_reqwidth() + self.px(12)
        else:
            self.edit_link.grid_remove()
        self.edit_result.config(style=style)
        self.set_text(self.edit_result, text, width, middle=text.startswith("Saved "))

    def edit_event(self, stop, kind, value):
        if stop is not self.edit_stop or stop.is_set():
            return
        if kind == "open":
            self.show_editor(*value)
        elif kind == "listen_error":
            editing = self.editing()
            if editing and value != TOO_LONG:
                self.edit_summary.config(text=clock(self.edit_duration))
                self.edit_message(value, "Error.Note.TLabel")
            else:
                if editing:
                    if self.view is self.options:
                        self.before = self.edit_before
                        self.stop_processes(stop)
                        self.edit_stop = None
                    else:
                        self.done_edit()
                else:
                    self.edit_stop = None
                self.cannot_edit(value)
        elif kind == "analysis":
            (self.edit_duration, self.edit_peaks, self.edit_beats, self.edit_tempo,
             self.edit_key, self.edit_tuning, self.edit_start) = value
            bits = [clock(self.edit_duration)]
            if self.edit_tempo:
                bits.append(f"about {round(self.edit_tempo)} beats a minute")
            if self.edit_key:
                bits.append(f"probably {self.edit_key}")
            if self.edit_tuning is not None and abs(self.edit_tuning) >= 15:
                cents = self.edit_tuning
                bits.append(f"tuned about {abs(cents)} cents {'low' if cents < 0 else 'high'}")
            self.edit_summary.config(text=self.shorten(" · ".join(bits), self.px(480)
                                                      - self.edit_done.winfo_reqwidth() - self.px(12)))
            self.edit_snap.set(bool(self.edit_beats))
            if not self.edit_beats:
                self.edit_check.config(text="No clear beat found")
            if self.edit_duration <= LENGTHS[self.edit_length.get()]:
                self.edit_length.set("Full song")
            self.edit_ready = True
            self.wave_rise = 0
            self.change_length()
            self.animate("wave", .35, self.raise_wave)
        elif kind == "export":
            selection, saved, message, good, kind = value
            if saved:
                self.edit_cache[selection] = saved
            self.edit_busy = False
            self.edit_message(message, "Note.TLabel" if good else "Error.Note.TLabel",
                              saved if good else None)
            if kind == "save" and good and self.finish.get() != CHOICES["Finish"][0]:
                self.show_file(saved)
            self.update_editor()
        elif kind in ("playing", "played"):
            request, data = value
            if request is self.edit_play_stop:
                if kind == "playing":
                    self.edit_play_started = data
                    self.tick_preview()
                else:
                    self.stop_preview()
                    if data:
                        self.edit_message(data, "Error.Note.TLabel")

    def any_length(self):
        """Whether the part can be any length: the full song, or one trimmed by hand."""
        length = LENGTHS.get(self.edit_length.get(), 0)
        return not length or length >= self.edit_duration

    def change_length(self):
        # It's empty after trimming by hand, which keeps the part as it is.
        if self.edit_ready and self.edit_length.get():
            self.select_edit((0., self.edit_duration) if self.any_length()
                             else self.fixed_selection(self.edit_start))

    def fixed_selection(self, start):
        length = LENGTHS[self.edit_length.get()]
        beats = self.edit_beats if self.edit_snap.get() else []
        if beats:
            from bisect import bisect_right

            # Start early enough to fit the requested length, within half a beat.
            last = bisect_right(beats, beats[-1] - length + 30 / self.edit_tempo)
            i = nearest_beat(beats, start, hi=min(len(beats) - 1, max(1, last)))
            j = nearest_beat(beats, beats[i] + length, lo=i + 1)
            return beats[i], beats[j]
        start = max(0., min(start, self.edit_duration - length))
        return start, start + length

    def snap_changed(self):
        a, b = self.edit_selection
        if not self.any_length():
            self.select_edit(self.fixed_selection(self.edit_start))
        elif self.edit_snap.get() and (a, b) != (0., self.edit_duration):
            self.select_edit(self.trim_selection(a, b, "snap"))

    def trim_selection(self, a, b, part):
        from bisect import bisect_left, bisect_right

        duration = self.edit_duration
        minimum = min(1., duration)
        beats = self.edit_beats if self.edit_snap.get() else []
        if beats and beats[-1] - beats[0] >= minimum:
            if part == "start" and b in beats:
                hi = bisect_right(beats, b - minimum)
                if hi:
                    return beats[nearest_beat(beats, a, hi=hi)], b
            if part == "end" and a in beats:
                lo = bisect_left(beats, a + minimum)
                if lo < len(beats):
                    return a, beats[nearest_beat(beats, b, lo=lo)]
            # When trimming from the whole song, snap the opposite end too.
            if part == "start":
                b = beats[-1]
            hi = bisect_right(beats, beats[-1] - minimum)
            i = nearest_beat(beats, a, hi=hi)
            lo = bisect_left(beats, beats[i] + minimum)
            return beats[i], beats[nearest_beat(beats, b, lo=lo)]
        if part == "start":
            return min(max(0., a), b - minimum), b
        if part == "end":
            return a, min(duration, max(a + minimum, b))
        length = b - a
        a = max(0., min(a, duration - length))
        return a, min(duration, a + length)

    def move_edit(self, selection):
        """Take the part chosen by hand. Other lengths will start there too."""
        if selection != self.edit_selection:
            self.edit_start = selection[0]
            self.select_edit(selection)

    def select_edit(self, selection):
        if selection != self.edit_selection:
            self.stop_preview()
            self.edit_selection = selection
            self.edit_message("")
        self.update_editor()

    def update_editor(self):
        ready = self.edit_ready
        self.edit_play.state(["!disabled" if ready else "disabled"])
        self.edit_check.state(["!disabled" if ready and self.edit_beats else "disabled"])
        for button in self.edit_lengths:
            button.state(["!disabled" if ready else "disabled"])
        for button in (self.edit_save, *self.edit_exports):
            button.state(["!disabled" if ready and not self.edit_busy else "disabled"])
        whole = self.edit_selection == (0., self.edit_duration)
        self.edit_save.config(text="Save song" if whole else "Save clip")
        self.show_range()
        self.draw_wave()

    def show_range(self, at=None):
        """The part's times, or how far it has played."""
        def show(t):
            return f"0:{t:05.2f}" if self.edit_duration < 1. else clock(t)

        a, b = self.edit_selection
        if at is not None:
            text = f"{show(at)} of {show(b)}"
        else:
            tip = ("drag the ends to trim it" if (a, b) == (0., self.edit_duration)
                   else f"{clock(b - a)} long" if self.any_length()
                   else "drag to move, or trim the ends")
            text = f"{show(a)} to {show(b)}" + (f" · {tip}" if self.edit_ready else "")
        if text != self.edit_range["text"]:
            self.edit_range.config(text=text)

    def wave_limits(self):
        """Where the waveform starts and how wide it is: a whole number of even bars."""
        room, step = self.wave.winfo_width(), self.px(5)
        width = max(1, (room - 2 * self.px(12)) // step) * step
        return (room - width) // 2, width

    def wave_part(self, draw, *shape, **options):
        """A small picture for the waveform, drawn once and then kept."""
        key = draw, shape, *options.items()
        if key not in self.wave_parts:
            self.wave_parts[key] = tk.PhotoImage(master=self.root, data=draw(*shape, **options))
        return self.wave_parts[key]

    def draw_wave(self):
        wave, c, px = self.wave, self.c, self.px
        wave.delete("all")
        if not self.edit_stop or not hasattr(self, "edit_selection"):
            return
        x, width = self.wave_limits()
        height = wave.winfo_height()
        start, end = (round(x + width * t / self.edit_duration) for t in self.edit_selection)
        inner = outer = (0, 0)  # what the highlight's inside and outside cover
        if self.edit_ready:
            edge = c["text" if self.wave_keys and wave.focus_get() is wave else "accent"]
            line = max(1, px(2))
            size = px(10)
            left, right = start - size, end
            inner, outer = (start + px(1), end - px(1)), (left, right + size)
            wave.create_rectangle(start, 0, end, height, fill=c["glow"], width=0)
            for part, at in ("start", left), ("end", right):
                color = blend(c["text"], edge, .25) if part == self.wave_over else edge
                wave.create_image(at, 0, anchor="nw", image=self.wave_part(
                    trim_handle, size, height, px(5), color, c["card"], line, c["fill"],
                    right=part == "end"))
            for y in (0, height - line):
                wave.create_rectangle(start, y, end, y + line, fill=edge, width=0)
        step = px(5)
        count = width // step
        peaks = self.edit_peaks or [0]
        bars = []
        for i in range(count):
            a = i * len(peaks) // count
            part = peaks[a:max(a + 1, (i + 1) * len(peaks) // count)]
            bars.append(sum(part) / len(part))
        top, thick = max(bars) or 1, round(step * .6)
        for i, bar in enumerate(bars):
            left = x + i * step + (step - thick) // 2
            inside = inner[0] <= left and left + thick <= inner[1]
            if not inside and left + thick >= outer[0] and left <= outer[1]:
                continue  # it would touch the highlight's edge
            half = max(thick / 2, bar / top * self.wave_rise * (height / 2 - px(9)))
            color = c["accent" if inside else "off"]
            wave.create_image(left, height // 2 - round(half), anchor="nw",
                              image=self.wave_part(rounded, thick, 2 * round(half), thick / 2,
                                                   color, color, 0, c["glow" if inside else "fill"]))
        self.play_line = wave.create_image(0, 0, anchor="nw", state="hidden")
        self.move_play_line()

    def raise_wave(self, at):
        self.wave_rise = ease(at)
        self.draw_wave()

    def wave_at(self, at):
        """What dragging from here would do: trim the start or end, or move the part."""
        x, width = self.wave_limits()
        start, end = (x + width * t / self.edit_duration for t in self.edit_selection)
        reach, inside = self.px(13), min(self.px(3), (end - start) / 4)
        if start - reach <= at <= start + inside:
            return "start"
        if end - inside <= at <= end + reach:
            return "end"
        return "move" if self.edit_selection != (0., self.edit_duration) else ""

    def point_wave(self, event):
        leaving = event.type == tk.EventType.Leave
        part = self.edit_ready and not leaving and self.wave_at(event.x)
        over = part if part in ("start", "end") else ""
        self.wave.config(cursor="sb_h_double_arrow" if over else "hand2" if self.edit_ready else "")
        if over != self.wave_over and not (leaving and self.edit_drag):
            self.wave_over = over
            self.draw_wave()

    def drag_wave(self, event):
        if not self.edit_ready:
            return
        x, width = self.wave_limits()
        at = (event.x - x) / width * self.edit_duration
        if event.type == tk.EventType.ButtonPress:
            self.wave_keys = False
            self.wave.focus_set()  # a canvas has its own, different focus()
            a, b = self.edit_selection
            part = self.wave_at(event.x)
            self.edit_drag, self.edit_click = (part, at, a, b), event.x
            self.point_wave(event)
            if part != "move" or a <= at <= b:
                return
            self.edit_drag, self.edit_click = (part, at, at - (b - a) / 2, at + (b - a) / 2), None
        if not self.edit_drag:
            return
        if self.edit_click is not None:
            if abs(event.x - self.edit_click) < self.px(3):
                return  # still a click
            self.edit_click = None
        part, anchor, a, b = self.edit_drag
        delta = at - anchor
        if part == "move":
            self.move_part(a, b, a + delta)
        elif part:
            trimmed = self.trim_selection(*((a + delta, b) if part == "start" else (a, b + delta)), part)
            if trimmed != self.edit_selection:
                self.edit_length.set("Full song" if trimmed == (0., self.edit_duration) else "")
                self.move_edit(trimmed)

    def release_wave(self, event):
        drag, self.edit_drag = self.edit_drag, None
        if drag and self.edit_click is not None and drag[0] in ("move", ""):
            self.stop_preview()
            self.play_from(max(drag[1], self.edit_selection[0]))
        self.point_wave(event)

    def move_part(self, a, b, start):
        if not self.any_length():
            self.move_edit(self.fixed_selection(start))
            return
        beats = self.edit_beats if self.edit_snap.get() else []
        if beats and a in beats and b in beats:
            count = nearest_beat(beats, b) - nearest_beat(beats, a)
            i = nearest_beat(beats, start, hi=len(beats) - count)
            if beats[i + count] - beats[i] >= 1.:
                self.move_edit((beats[i], beats[i + count]))
        else:
            self.move_edit(self.trim_selection(start, start + b - a, "move"))

    def nudge_wave(self, direction):
        if not self.edit_ready or self.edit_selection == (0., self.edit_duration):
            return "break"
        self.wave_keys = True
        a, b = self.edit_selection
        beats = self.edit_beats if self.edit_snap.get() else []
        step = 60 / self.edit_tempo if self.edit_tempo else 1.
        if beats:
            i = nearest_beat(beats, a)
            step = abs(beats[min(len(beats) - 1, max(0, i + direction))] - a)
        start = a + direction * step
        self.move_part(a, b, start)
        return "break"

    def edit_samples(self, selection):
        return tuple(round(t * self.edit_rate) for t in selection)

    def export_edit(self, kind):
        if not self.edit_ready or self.edit_busy:
            return
        selection = self.edit_selection
        full = selection == (0., self.edit_duration)
        if kind == "save" and full:
            self.edit_message("Trim the song first")
            return
        samples = self.edit_samples(selection)
        start, end = selection
        # Include the end beat in the tempo calculation. Resolve discards that marker.
        beats = [beat - start for beat in self.edit_beats if start <= beat <= end]
        tempo = beat_speed(beats)
        label = "trimmed" if self.any_length() else self.edit_length.get() + " clip"
        self.edit_busy = True
        self.edit_message("Saving…" if kind == "save" else "Getting the song ready…")
        self.update_editor()
        self.work(self.write_edit, self.edit_stop, kind, self.edit_source, selection, self.edit_rate,
                  full, label, self.edit_cache.get(samples) if kind != "save" else None,
                  beats, tempo, self.edit_key,
                  self.edit_tuning)

    def write_edit(self, stop, kind, path, selection, rate, full, label, cached, beats, tempo,
                   key, tuning):
        saved, good = None, True
        try:
            length = (round(selection[1] * rate) - round(selection[0] * rate)) / rate
            with song_folder() as folder:
                if full:
                    clip = path
                elif cached and Path(cached).is_file():
                    clip = Path(cached)
                    saved = cached
                else:
                    if not path.is_file():
                        raise OSError(MISSING_SONG)
                    out = folder / ("clip" + path.suffix.lower())
                    cut_audio(self.process, path, out, selection, rate, stop)
                    suffix = f" ({label})"
                    stem = safe_name(path.stem, str(path.parent) + " " * len(suffix))
                    if MAC:
                        stem = stem.encode()[:240 - len(suffix)].decode(errors="ignore")
                    saved = save_song(out, path.parent, stem + suffix, stop)
                    if not saved:
                        return
                    clip = Path(saved)
                if not clip.is_file():
                    raise OSError(MISSING_SONG)
                if stop.is_set():
                    return
                if kind == "reaper":
                    command = reaper_command()
                    project = folder / "project.rpp"
                    project.write_text(reaper_project(clip, path.stem, length, tempo, key, tuning),
                                       encoding="utf-8")
                    target = save_song(project, clip.parent, safe_name(clip.stem, str(clip.parent)), stop)
                    if not target:
                        return
                    with self.process_lock:
                        if stop.is_set() or self.closed.is_set():
                            return
                        # This launch belongs to REAPER and outlives our app.
                        launcher = subprocess.Popen(command + [target], creationflags=NO_WINDOW,
                                                    stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    if MAC and launcher.wait(timeout=15):
                        raise OSError("Reaper isn’t installed on this computer")
                    message = "Opened in Reaper"
                elif kind == "resolve":
                    command = [sys.executable, str(Path(__file__).resolve()), "--resolve", str(clip)]
                    with self.process(command, stop, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      encoding="utf-8") as proc:
                        reply = proc.communicate(json.dumps({"beats": beats, "length": length}),
                                                 timeout=30)[0]
                    good, message = json.loads(reply)
                else:
                    message = f"Saved {clip.name}"
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            good = False
            fallback = {"save": "Couldn’t save the clip.", "reaper": "Couldn’t open the Reaper project.",
                        "resolve": "Couldn’t add the song to Resolve."}
            message = edit_error(exc, path, fallback[kind])
        samples = tuple(round(t * rate) for t in selection)
        self.events.put(("edit", (stop, "export", (samples, saved, message, good, kind))))

    def toggle_play(self):
        if self.edit_play_stop:
            self.stop_preview()
            return
        if self.edit_ready:
            self.play_from(self.edit_selection[0])

    def press_space(self, event):
        pressed = event.type == tk.EventType.KeyPress
        if pressed and not self.space_down:  # holding it down repeats the key
            self.toggle_play()
        self.space_down = pressed
        return "break"

    def play_from(self, start):
        end = self.edit_selection[1]
        self.edit_play_at = start = max(0., min(start, end - .2))
        self.edit_play_stop = play = threading.Event()
        self.edit_play.state(["selected"])
        self.work(self.play_edit, self.edit_stop, play, self.edit_source, (start, end), self.edit_rate)

    def play_edit(self, stop, play, path, selection, rate):
        def emit(kind, value):
            self.events.put(("edit", (stop, kind, (play, value))))

        error = ""
        try:
            with song_folder() as folder:
                out = folder / "preview.wav"
                cut_audio(self.process, path, out, selection, rate, play)
                with self.play_lock:
                    if play.is_set() or self.closed.is_set():
                        return
                    if MAC:
                        with self.process(["afplay", str(out)], play) as proc:
                            emit("playing", time.monotonic())
                            if proc.wait() and not play.is_set():
                                raise OSError("Couldn’t play the song.")
                    else:
                        import winsound

                        winsound.PlaySound(str(out), winsound.SND_FILENAME | winsound.SND_ASYNC
                                           | winsound.SND_NODEFAULT)
                        try:
                            emit("playing", time.monotonic())
                            play.wait(selection[1] - selection[0] + .05)
                        finally:
                            winsound.PlaySound(None, 0)
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
            if not play.is_set():
                error = edit_error(exc, path, "Couldn’t play the song.")
        emit("played", error)

    def stop_preview(self):
        if self.edit_play_stop:
            self.stop_processes(self.edit_play_stop)
            self.edit_play_stop = None
            self.edit_play_started = None
            self.edit_play.state(["!selected"])
            self.wave.itemconfigure(self.play_line, state="hidden")
            self.show_range()
        if self.edit_play_timer:
            self.root.after_cancel(self.edit_play_timer)
            self.edit_play_timer = None

    def move_play_line(self):
        if self.edit_play_started is None:
            return
        x, width = self.wave_limits()
        at = min(self.edit_selection[1], self.edit_play_at + time.monotonic() - self.edit_play_started)
        self.show_range(at)
        line, top = max(2, self.px(2)), self.px(4)
        # Its place to an eighth of a dot, as whole dots and what's left over.
        x, part = divmod(round(8 * (x + width * at / self.edit_duration)), 8)
        self.wave.coords(self.play_line, x - 2 * line, top)
        self.wave.itemconfigure(self.play_line, state="normal", image=self.wave_part(
            play_line, 4 * line + 1, self.wave.winfo_height() - 2 * top, line, 2 * line + part / 8,
            self.c["playing"], self.c["glow"]))

    def tick_preview(self):
        self.move_play_line()
        self.edit_play_timer = self.root.after(16, self.tick_preview)

    # Actions

    def show_menu(self, event):
        self.entry.focus()
        self.menu.tk_popup(event.x_root, event.y_root)
        return "break"

    def paste(self):
        try:
            self.url.set(self.root.clipboard_get().strip())
            self.entry.icursor("end")
        except tk.TclError:
            self.input_error("Nothing to paste", "Copy a YouTube link or a song name first.")

    def browse(self):
        chosen = filedialog.askdirectory(parent=self.root, initialdir=self.folder.get())
        if chosen:
            self.folder.set(os.path.normpath(chosen))

    def have_folder(self):
        if os.path.isdir(self.folder.get()):
            return True
        if self.active or self.search_stop:
            self.label_entry("Your save folder is missing", "Error.Strong.TLabel")
        else:
            self.show(self.home)
            self.show_status("Your save folder is missing", "Choose another one in Settings.", "error")
        return False

    def open_folder(self):
        if not self.have_folder():
            return
        if MAC:
            subprocess.run(["open", self.folder.get()])
        else:
            os.startfile(self.folder.get())

    def show_file(self, clip=None):
        path = clip or self.saved
        if path and os.path.exists(path) and MAC:
            subprocess.run(["open", "-R", path])
        elif path and os.path.exists(path):
            # Plain "explorer /select" doesn't highlight the song in a folder it hasn't opened before.
            shell, ole = ctypes.windll.shell32, ctypes.windll.ole32
            item = ctypes.c_void_p()
            init = ole.CoInitialize(None)
            try:
                if shell.SHParseDisplayName(ctypes.c_wchar_p(path), None,
                                            ctypes.byref(item), 0, None) == 0:
                    shell.SHOpenFolderAndSelectItems(item, 0, None, 0)
            finally:
                if item:
                    ole.CoTaskMemFree(item)
                if init >= 0:
                    ole.CoUninitialize()
        elif clip:
            self.edit_message("That clip has been moved or deleted", "Error.Note.TLabel")
        else:
            self.show_status("Can’t find that song", "It has been moved or deleted.", "error")

    def input_error(self, title, detail):
        self.entry.state(["invalid"])
        if self.active or self.search_stop:
            self.label_entry(title, "Error.Strong.TLabel")
        else:
            self.show(self.home)
            self.show_status(title, detail, "error")

    def start(self):
        text = self.url.get().strip()
        link = as_link(text)
        videos = [found for found in links_in(text) if video_link(found)]
        words = link and is_youtube_url(link) and parse_qs(urlparse(link).query).get("search_query")
        if not text:
            self.input_error("Nothing to search for", "Type a song name or paste a YouTube link.")
        elif songs_in(text):
            self.search(text, songs=[song[:200] for song in songs_in(text)])
        elif not link:
            self.search(" ".join(text.split())[:200])
        elif words:
            words = " ".join(words[0].split())[:200]
            self.url.set(words)
            self.search(words)
        elif not is_youtube_url(link):
            self.input_error("That isn’t a YouTube link",
                             "Copy it from the video’s address bar or Share button, "
                             "or search for the song instead.")
        elif len(links_in(text)) > 1 and any(map(playlist_link, links_in(text))):
            self.input_error("Paste the playlist by itself",
                             "Playlists and other links can’t be added together.")
        elif videos:
            new = [found for found in videos if not self.is_saved(self.saved_file(video_key(found)))]
            self.enqueue([(found, None) for found in new or videos], text)
        elif playlist_link(link):
            self.search(link, playlist=True)
        else:
            self.input_error("That link isn\u2019t a video",
                             "Open the video or playlist you want, then copy its link.")

    def search(self, words, playlist=False, songs=()):
        if self.search_stop and words == self.words and not self.search_stop.is_set():
            return
        if self.search_stop:
            self.stop_processes(self.search_stop)
        if words == self.words and self.results:
            self.search_stop = None
            self.add_recent()
            self.show_page(0)
            return
        self.search_stop = stop = threading.Event()
        self.words, self.results, self.playlist = words, [], bool(playlist or songs)
        self.songs, self.missing, self.best = songs, [], set()
        self.covers = {}
        if not self.active:
            self.batch_summary = ""
            self.art_owner = self.photo = None
            self.show_status("Finding songs…" if self.playlist else "Searching YouTube…",
                             "This takes a few seconds", bar="busy")
        else:
            self.label_entry("Finding songs\u2026" if self.playlist else "Searching YouTube\u2026")
        self.show(self.home)
        self.work(self.find_videos, stop, words, playlist, songs)

    def find_videos(self, stop, words, playlist, songs):
        def count(number):
            if songs:
                self.events.put(("finding", (stop, f"{number} of {len(songs)}")))

        try:
            with self.process(search_command(words, playlist, songs), stop, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              encoding="utf-8", errors="replace") as proc:
                kind, value = follow_search(proc, playlist, count)
        except (OSError, ValueError) as exc:
            kind, value = "error", str(exc)
        self.events.put(("search", (stop, kind, value)))

    def add_videos(self, videos):
        self.enqueue((("https://www.youtube.com/watch?v=" + video["id"], video)
                      for video in videos))

    def enqueue(self, videos, entry=None):
        if not self.have_folder():
            return
        queued = {job["key"] for job in self.pending}
        if self.active and not self.active[1].is_set():
            queued.add(self.active[0]["key"])
        bitrate = QUALITIES[self.quality.get()] if self.format.get() == "MP3" else None
        added = 0
        for link, video in videos:
            key = video["id"] if video else video_key(link)
            if key not in queued:
                queued.add(key)
                self.pending.append(dict(link=link, key=key, video=video, entry=entry,
                                         folder=self.folder.get(), bitrate=bitrate))
                added += 1
        if not added:
            return
        if self.active:
            self.batch_total += added
            self.update_song_text(*self.song_status())
        else:
            self.batch_total, self.batch_saved, self.batch_failed = added, 0, 0
            self.batch_summary = ""
            self.next_song()
        self.refresh_results()

    def position(self):
        return self.batch_saved + self.batch_failed + 1

    def next_song(self):
        job = self.pending.popleft()
        stop = threading.Event()
        self.active = job, stop
        self.photo = self.thumb = None
        self.art_owner = stop
        video = job["video"]
        self.title = video["title"] if video else "Looking up the video…"
        self.step = "Getting ready"
        self.song_started = time.monotonic()
        self.show_song()
        if video:
            self.song_photo(stop, THUMBNAIL % video["id"])
        self.work(self.convert_song, job, stop)

    def song_status(self):
        detail = self.step
        if self.batch_total > 1:
            detail = f"{detail} · {self.position()} of {self.batch_total}"
        return self.title, detail, "percent" if self.step == "Downloading" else "busy"

    def show_song(self):
        title, detail, bar = self.song_status()
        self.show_status(title, detail, bar=bar)

    def update_song_text(self, title, detail, bar):
        width = self.px(480 - 24 - 112 - 14 - 4 - 12) - self.show_button.winfo_reqwidth()
        self.status.set(self.shorten(title, width, font=self.strong))
        self.set_hint(self.status_label, title, self.status.get())
        if bar == "percent":
            width -= self.body.measure("100%  ")
        self.detail.config(text=self.shorten(detail, width))

    def convert_song(self, job, stop):
        emit = lambda kind, value: self.events.put(("song", (stop, kind, value)))
        try:
            with song_folder() as folder:
                video, error = {}, ""
                with self.process(build_command(job["link"], folder, job["bitrate"]), stop,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, encoding="utf-8", errors="replace") as proc:
                    for line in proc.stdout:
                        kind, _, value = line.strip().partition(" ")
                        if kind == "VIDEO":
                            video = json.loads(value)
                            if video.get("is_live"):
                                raise OSError("This is live now. Try again when it has ended.")
                            check_room(video, job)
                            emit("video", video)
                        elif kind == "PROGRESS":
                            try:
                                emit("progress", float(value.strip().rstrip("%")))
                            except ValueError:
                                pass
                        elif kind == "CONVERTING":
                            emit("converting", None)
                        elif kind == "ERROR:":
                            error = value
                    code = proc.wait()
                song = folder / ("audio.mp3" if job["bitrate"] else "audio.wav")
                if code or not song.is_file():
                    emit("error", error)
                    return
                emit("converting", None)
                artist, title, name = clean_tags(video)
                if job["bitrate"]:
                    song = self.tag_mp3(folder, stop, artist, title, video.get("thumbnail"))
                saved = save_song(song, job["folder"], safe_name(name, job["folder"]), stop)
            emit("done" if saved else "error", saved)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            emit("error", str(exc))

    def tag_mp3(self, folder, stop, artist, title, thumbnail):
        source, output, cover = (folder / name for name in ("audio.mp3", "tagged.mp3", "cover.jpg"))
        base = ["ffmpeg", "-nostdin", "-loglevel", "error", "-y"]
        maps = ["-map", "0:a:0"]
        if thumbnail and thumbnail.startswith(("https://", "http://")):
            try:
                with self.process(base + [
                    "-rw_timeout", "10000000", "-i", thumbnail, "-frames:v", "1",
                    "-vf", r"crop=min(iw\,ih):min(iw\,ih):exact=1,setsar=1",
                    "-c:v", "mjpeg", str(cover),
                ], stop) as proc:
                    if proc.wait(timeout=20) == 0 and cover.is_file():
                        maps = ["-i", str(cover), "-map", "0:a:0", "-map", "1:v:0",
                                "-disposition:v:0", "attached_pic",
                                "-metadata:s:v", "comment=Cover (front)"]
            except subprocess.TimeoutExpired:
                pass
        tags = ["-map_metadata", "-1", "-metadata", f"title={title}",
                "-metadata", f"artist={artist}", "-id3v2_version", "3", str(output)]
        with self.process(base + ["-i", str(source)] + maps + ["-c", "copy"] + tags,
                          stop) as proc:
            if proc.wait(timeout=300) == 0:
                return output
        raise OSError("Couldn’t finish the MP3.")

    def song_photo(self, stop, url):
        if url != self.thumb:
            self.thumb = url
            self.work(self.load_photo, stop, url)

    def load_photo(self, stop, url):
        data = fetch_thumbnail(lambda *a, **kw: self.process(*a, stop=stop, **kw),
                               url, *self.art_size)
        self.events.put(("photo", (stop, url, data)))

    @staticmethod
    def work(target, *args):
        threading.Thread(target=target, args=args).start()

    @contextmanager
    def process(self, cmd, stop=None, **options):
        with self.process_lock:
            if self.closed.is_set() or (stop and stop.is_set()):
                raise InterruptedError()
            proc = subprocess.Popen(cmd, creationflags=NO_WINDOW,
                                    start_new_session=MAC,  # so kill() can stop its helpers
                                    **({"stdin": subprocess.DEVNULL,
                                        "stderr": subprocess.DEVNULL} | options))
            # On Windows a job holds the program and its helpers, to stop them together.
            job = None if MAC else ctypes.c_void_p(self.kernel.CreateJobObjectW(None, None))
            if job and not self.kernel.AssignProcessToJobObject(
                    job, ctypes.c_void_p(int(proc._handle))):
                self.kernel.CloseHandle(job)
                job = None
            self.processes[proc] = stop, job
        try:
            with proc:
                try:
                    yield proc
                finally:
                    self.kill(proc)
        finally:
            with self.process_lock:
                self.processes.pop(proc, None)
                if job:
                    self.kernel.CloseHandle(job)

    def kill(self, proc):
        """Stop a program and any helpers it started."""
        with self.process_lock:
            _, job = self.processes.get(proc, (None, None))
            if job and self.kernel.TerminateJobObject(job, 1):
                return
            try:
                if MAC:
                    os.killpg(proc.pid, signal.SIGKILL)  # helpers can outlive the program
                else:
                    proc.kill()
            except OSError:
                pass  # it had just finished

    def stop_processes(self, stop):
        with self.process_lock:
            stop.set()
            procs = [proc for proc, (owner, _) in self.processes.items()
                     if stop is self.closed or owner is stop]
        for proc in procs:
            self.kill(proc)

    def cancel(self):
        self.pending.clear()
        if self.active:
            # Songs added from here on start a fresh count.
            self.batch_total = self.position()
            self.stop_processes(self.active[1])
        if self.search_stop:
            self.stop_processes(self.search_stop)
        self.refresh_results()

    def close(self):
        if self.active and not messagebox.askokcancel(
                "Still downloading", "Close now and stop the songs that aren\u2019t finished?",
                parent=self.root):
            return
        self.stop_preview()
        if self.edit_stop:
            self.stop_processes(self.edit_stop)
        self.cancel()
        self.stop_processes(self.closed)
        while not self.events.empty():
            self.handle(*self.events.get())  # a song may have just been saved
        self.bar.stop()
        self.loaders.shutdown(wait=False, cancel_futures=True)
        self.root.after_cancel(self.poll_timer)
        for timer in (self.glide_timer, *self.motions.values()):
            if timer:
                self.root.after_cancel(timer)
        self.root.destroy()

    def poll(self):
        while not self.events.empty():
            self.handle(*self.events.get())
        self.poll_timer = self.root.after(100, self.poll)

    def handle(self, kind, value):
        if kind == "search":
            self.search_finished(*value)
        elif kind == "song":
            self.song_event(*value)
        elif kind == "edit":
            self.edit_event(*value)
        elif kind == "finding":
            stop, progress = value
            if stop is self.search_stop and not stop.is_set():
                if self.active:
                    self.label_entry("Finding songs\u2026 " + progress)
                else:
                    self.detail.config(text=progress)
        elif kind == "cover":
            showing, i, video_id, data = value
            if showing == self.showing:
                cover = self.covers[video_id] = tk.PhotoImage(master=self.root)
                self.animate(video_id, .25, lambda at: cover.config(
                    data=faded(data, self.c["raised_edge"], at) if at < 1 else data))
                self.rows[i].cover.config(image=cover)
        elif kind == "photo":
            stop, url, data = value
            if stop is self.art_owner and not stop.is_set() and url == self.thumb and data:
                self.photo = data
                self.draw_art()

    @staticmethod
    def reason(text):
        missing = [t for t in ("yt-dlp", "ffmpeg") if not shutil.which(t)]
        if missing:
            return (" and ".join(missing) + (" are" if missing[1:] else " is")
                    + " missing. Run the install file again.")
        reason = re.sub(r"^\[[^\]]+\] (\S+: )?", "", text or "")
        for pattern, plain in REASONS:
            if re.search(pattern, reason, re.I):
                return plain
        if not (shutil.which("node") or shutil.which("deno")):
            # yt-dlp needs one of them for some videos.
            return "deno is missing. Run the install file again."
        return reason or "Something went wrong. Try again in a moment."

    def search_finished(self, stop, kind, value):
        if stop is not self.search_stop:
            return
        self.search_stop = None
        self.refresh_recent()
        self.label_entry()
        if kind == "results" and self.songs:
            value, self.missing = match_songs(value, self.songs)
            self.best = {video["id"] for video in value if any(
                best_version([video], song) for song in self.songs)}
        elif kind == "results" and not self.playlist:
            best = best_version(value, self.words)
            self.best = {best["id"]} if best else set()
        if not self.active:
            if self.batch_summary and (stop.is_set() or kind == "results" and value):
                self.show_status(*self.panel_status)
            elif stop.is_set():
                self.show_status("Cancelled", "Start again whenever you like.")
            elif kind == "error":
                self.show_status("Couldn’t search YouTube", self.reason(value), "error")
            elif value and not self.playlist:
                self.show_status("", "")  # it's the first of the recent searches
            elif value:
                self.show_status("Choose a song", f"Press {self.button_text()} to see the list again.")
            else:
                self.show_status("Nothing found", "Check the spelling or try different words.", "error")
        if not stop.is_set() and kind == "results" and value:
            self.results = value
            self.add_recent()
            if not self.editing():
                self.entry.focus()
            self.show_page(0)
            if self.missing:
                self.label_entry("Couldn\u2019t find " + (
                    self.shorten(self.missing[0], self.px(340)) if len(self.missing) == 1
                    else f"{len(self.missing)} of the songs"), "Error.Strong.TLabel")
        elif not stop.is_set() and self.active:
            self.input_error("Nothing found, try different words" if kind == "results"
                             else "Couldn\u2019t search YouTube, try again", "")

    def song_event(self, stop, kind, value):
        if not self.active or stop is not self.active[1]:
            return
        if kind in ("done", "error"):
            self.finish_song(stop, kind, value)
        elif not stop.is_set():
            if kind == "video":
                self.title = clean_tags(value)[2]
                self.step = "Downloading"
                job = self.active[0]
                job["key"] = value.get("id") or job["key"]
                if value.get("id"):
                    self.song_photo(stop, THUMBNAIL % value["id"])
                self.show_song()
                self.refresh_results()
            elif kind == "progress":
                self.target = min(100, max(0, value))
                self.percent.config(text=f"{self.target:.0f}%")
                if not self.glide_timer:
                    self.glide()
            elif kind == "converting" and self.step != "Converting":
                self.step = "Converting"
                self.show_song()
            self.refresh_heading()

    def finish_song(self, stop, kind, value):
        job = self.active[0]
        cancelled = stop.is_set() and kind != "done"
        self.active = None
        self.failed.pop(job["key"], None)
        if kind == "done":
            name = job["key"] + Path(value).suffix.lower()
            self.saved = self.files[name] = value
            save_setting(name, value)
            self.batch_saved += 1
            if self.song_row:
                self.ticked = job["key"]
                self.animate("tick", .45, self.draw_tick)
            if job["entry"] and self.url.get().strip() == job["entry"]:
                self.url.set("")
        elif not cancelled:
            self.failed[job["key"]] = self.reason(value)
            self.batch_failed += 1
        if self.pending:
            self.batch_total -= cancelled
            self.next_song()
        elif self.batch_total > 1 and (self.batch_saved or self.batch_failed):
            saved, failed = self.batch_saved, self.batch_failed
            summary = f"{saved} {'song' if saved == 1 else 'songs'} saved"
            if failed:
                summary += f", {failed} didn’t work"
            self.batch_summary = summary
            self.show_status(summary, "Cancelled" if stop.is_set() else "All done",
                             "done" if saved else "error" if failed else "plain")
        elif cancelled:
            self.batch_summary = "Cancelled"
            self.photo = None
            self.show_status("Cancelled", "Start again whenever you like.")
        elif kind == "done":
            self.batch_summary = "1 song saved"
            try:
                size = f" · {os.path.getsize(value) / 1e6:.1f} MB"
            except OSError:
                size = ""
            self.show_status(self.title, Path(value).suffix[1:].upper() + size, "done")
        else:
            self.batch_summary = "1 song didn’t work"
            self.show_status("Couldn’t save this song", self.reason(value), "error")
        self.refresh_results()
        if (not self.active and self.batch_saved and not stop.is_set()
                and self.finish.get() != CHOICES["Finish"][0]):
            self.show_file()


def main():
    if sys.argv[1:2] == ["--resolve"]:
        try:
            data = json.load(sys.stdin)
            reply = resolve_import(sys.argv[2], data["beats"], data["length"])
        except Exception:
            reply = False, "Couldn’t add the song to Resolve."
        print(json.dumps(reply), flush=True)
        return
    try:
        # Sharp text on scaled displays, and our own icon in the taskbar.
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("YouTubeToMP3")
    except (AttributeError, OSError):
        pass
    window = tk.Tk()
    App(window)
    window.mainloop()


if __name__ == "__main__":
    main()
