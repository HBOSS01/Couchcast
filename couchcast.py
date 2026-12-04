"""
Couchcast - play videos from the FTP/HTTP server or this PC on the Sony KLV-40W652D.

Open the page it prints (http://<PC>:8000/) on your phone, paste a link to an
.mkv/.mp4 and control playback from there. The PC converts it to H.264 + AAC
MPEG-TS with ffmpeg (the TV can't decode x265/HEVC), serves it over HTTP and
tells the TV's DLNA renderer to play it. Keys in this window work too.

    python couchcast.py
    python couchcast.py "http://172.16.50.12/.../episode.mkv"
"""
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import ThreadingHTTPServer

try:
    import msvcrt
except ImportError:
    sys.exit("Couchcast needs Windows (it reads keys with msvcrt).")

# Reuse the TV control + HTTP serving code from the Twitch/Kick caster next door.
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "KLV-40W652D_STREAM"), os.path.join(HERE, "..", "KLV-40W652D_STREAM")]
try:
    import tvcast
except ImportError:
    sys.exit("Needs KLV-40W652D_STREAM\\tvcast.py inside or next to this folder.")

PORT = 8000                 # same as BRAVIA Cast (KLV-40W652D_HTMLES5): run only one of them at a time
VIDEO_BITRATE = "5M"        # fits the TV's 2.4 GHz Wi-Fi; raise if it's on a cable
SEEK_SMALL, SEEK_BIG = 30, 300
AHEAD = 64 * 1024 * 1024    # ffmpeg may run this far ahead of what the TV has read
MEDIA_FOLDER = r"D:\Torrent_Downloads\Movies"   # video files in this folder are listed on the phone ("On this PC")
VIDEO_EXT = (".mkv", ".mp4", ".avi", ".m4v", ".mov", ".ts", ".webm", ".wmv")
STATE_FILE = os.path.join(HERE, "couchcast_state.json")   # remembers subtitles on/off + audio sync
SUB_FILE = os.path.join(tempfile.gettempdir(), "couchcast_sub.ass")


class FileBroadcaster(tvcast.Broadcaster):
    """tvcast's Broadcaster, but ffmpeg waits for the TV instead of dropping data.

    A file has no live edge: when the TV pauses we stop reading ffmpeg, so its
    pipe fills and it stops too. Nothing the TV hasn't read is ever thrown away.
    """
    def _pump(self):
        out = self.procs[-1].stdout
        while self.alive:
            with self.cond:
                while self.alive and self.bytes - self.delivered > AHEAD:
                    self.cond.wait(0.5)
            chunk = out.read(188 * 348)
            if not chunk:
                break
            with self.cond:
                self.offsets.append(self.bytes)
                self.chunks.append(chunk)
                self.bytes += len(chunk)
                while self.bytes - self.base > self.MAX_BUF:
                    self.base += len(self.chunks.pop(0))
                    self.offsets.pop(0)
                    self.base_idx += 1
                self.cond.notify_all()
        with self.cond:
            self.alive = False
            self.cond.notify_all()


TEXT_SUBS = {"subrip", "ass", "ssa", "mov_text", "webvtt", "text"}


def probe(url):
    """(duration seconds, video can be copied as-is, index N for -map 0:s:N or None)."""
    r = subprocess.run(["ffprobe", "-v", "error", "-of", "json", "-show_entries",
                        "format=duration:stream=codec_type,codec_name,pix_fmt:stream_tags=language",
                        url], capture_output=True, text=True, timeout=60)
    try:
        info = json.loads(r.stdout)
    except ValueError:
        info = {}
    streams = info.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video:
        raise RuntimeError("Could not open the video: " + (r.stderr.strip()[-300:] or "no video stream"))
    subs = [s for s in streams if s.get("codec_type") == "subtitle"]
    text = [i for i, s in enumerate(subs) if s.get("codec_name") in TEXT_SUBS]
    eng = [i for i in text if subs[i].get("tags", {}).get("language", "").lower() in ("eng", "en")]
    dur = float(info.get("format", {}).get("duration") or 0)
    copy = video.get("codec_name") == "h264" and video.get("pix_fmt") == "yuv420p"
    return dur, copy, (eng or text or [None])[0]


def encoder_args(enc):
    br = int(VIDEO_BITRATE.rstrip("M"))
    rate = ["-b:v", VIDEO_BITRATE, "-maxrate", f"{br + 1}M", "-bufsize", f"{br * 2}M",
            "-g", "48", "-pix_fmt", "yuv420p"]
    if enc == "h264_amf":
        return ["-c:v", enc, "-quality", "balanced", "-profile:v", "main", "-level", "4.1"] + rate
    if enc in ("h264_nvenc", "h264_qsv"):
        return ["-c:v", enc, "-preset", "fast" if enc == "h264_qsv" else "p4",
                "-profile:v", "main", "-level", "4.1"] + rate
    return ["-c:v", "libx264", "-preset", "veryfast", "-profile:v", "main", "-level", "4.1"] + rate


def pick_encoder():
    for enc in ("h264_amf", "h264_nvenc", "h264_qsv", "libx264"):
        cmd = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
               "testsrc2=size=1920x1080:rate=24,format=yuv420p10le", "-t", "1",
               *encoder_args(enc), "-f", "null", "-"]
        try:
            if subprocess.run(cmd, capture_output=True, timeout=20).returncode == 0:
                return enc
        except Exception:
            pass
    sys.exit("No working H.264 encoder found in ffmpeg.")


def net_opts(url):
    # ffmpeg refuses to open a local file when given http-only options
    if os.path.isfile(url):
        return []
    return ["-reconnect", "1", "-reconnect_on_network_error", "1", "-reconnect_delay_max", "5"]


def ffmpeg_cmd(url, pos, copy, enc, sub_file=None, sync=0.0):
    """sub_file: .ass to burn in. sync > 0 plays the audio that many seconds earlier, < 0 later."""
    vf, af = [], []
    if sub_file:
        # the subtitle file uses episode time; the seeked video starts at 0
        esc = sub_file.replace("\\", "/").replace(":", "\\:")
        vf += [f"setpts=PTS+{pos:.3f}/TB", f"subtitles=filename='{esc}'"]
    if sub_file or sync > 0:
        vf.append(f"setpts=PTS-STARTPTS+{max(sync, 0):.3f}/TB")
    if sync < 0:
        af.append(f"adelay={int(-sync * 1000)}:all=1")
    video = ["-c:v", "copy"] if copy and not vf else encoder_args(enc)
    # ffmpeg refuses to open a local file when given http-only options
    return [["ffmpeg", "-hide_banner", "-loglevel", "error", *net_opts(url),
             "-ss", f"{pos:.1f}", "-i", url, "-map", "0:v:0", "-map", "0:a:0?",
             *(["-vf", ",".join(vf)] if vf else []), *(["-af", ",".join(af)] if af else []),
             *video, "-c:a", "aac", "-ac", "2", "-ar", "48000", "-b:a", "192k",
             "-f", "mpegts", "-mpegts_flags", "+resend_headers", "pipe:1"]]


def hms(s):
    s = int(max(0, s))
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}"


def list_media():
    """Video files directly inside MEDIA_FOLDER, newest first."""
    try:
        entries = [e for e in os.scandir(MEDIA_FOLDER)
                   if e.is_file() and e.name.lower().endswith(VIDEO_EXT)]
    except OSError:
        return []
    entries.sort(key=lambda e: e.stat().st_mtime, reverse=True)
    return [{"name": e.name, "size": e.stat().st_size} for e in entries]


def media_path(name):
    """Full path for a file name the phone sent, only if it is a listed video in MEDIA_FOLDER."""
    if any(f["name"] == name for f in list_media()):
        return os.path.join(MEDIA_FOLDER, name)
    return None


def clean_link(link):
    """Link pasted from a phone/browser -> URL ffmpeg accepts, or None."""
    # phones often copy "title + link" or add line breaks: take the link wherever it is
    m = re.search(r"(?:https?|ftp)://[^\r\n\"']+", link, re.I)
    if not m:
        return None
    link = m.group(0).strip()
    # links copied from the browser bar may contain raw spaces / unicode
    return urllib.parse.quote(link, safe=":/%?=&#+@")


class Player:
    """Owns the TV and ffmpeg. The phone page and the keys only queue commands;
    one worker thread runs them, so TV commands never overlap."""

    def __init__(self, tv, srv, enc):
        self.tv, self.srv, self.enc = tv, srv, enc
        self.my_ip = tvcast.local_ip_for(tv.ip)
        self.q = queue.Queue()
        self.gen = 0
        self.url, self.title, self.duration, self.copy = None, "", 0.0, False
        self.offset = self.played = 0.0  # position = where ffmpeg started + time the TV spent PLAYING
        self.paused_by_stop = False      # TV refused Pause, so we stopped it and resume by seeking
        self.pending, self.pending_at = 0.0, 0.0
        self.gone = 0
        self.st = "IDLE"
        self.msg = "Paste a link to start"
        self.last = time.time()
        self.tv_ok = True
        self.sub_state = "none"          # none | loading | ready | failed  (for the current episode)
        self.sub_proc = None
        self.sub_pct = 0
        self.subs_on, self.sync = True, 0.0
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                saved = json.load(f)
            self.subs_on, self.sync = bool(saved.get("subs", True)), float(saved.get("sync", 0))
        except (OSError, ValueError):
            pass
        threading.Thread(target=self._run, daemon=True).start()
        threading.Thread(target=self._watch_tv, daemon=True).start()

    def _watch_tv(self):
        # own thread: a TV in standby makes SOAP calls hang for seconds, which must not delay commands
        while True:
            try:
                self.tv.state()
                self.tv_ok = True
            except Exception:
                self.tv_ok = False
            time.sleep(3)

    def pos(self):
        return min(self.offset + self.played, self.duration or 1e9)

    def status(self):
        if not self.url:
            label = "Stopped"
        elif self.paused_by_stop or self.st == "PAUSED_PLAYBACK":
            label = "Paused"
        else:
            label = {"PLAYING": "Playing", "TRANSITIONING": "Loading...", "IDLE": "Loading..."}.get(self.st, self.st.title())
        return {"title": self.title, "pos": self.pos(), "duration": self.duration,
                "state": label, "pending": self.pending, "msg": self.msg, "tv": self.tv_ok,
                "subs": self.subs_on, "sub_state": self.sub_state, "sub_pct": self.sub_pct, "sync": self.sync}

    def _save(self):
        try:
            with open(STATE_FILE, "w", encoding="utf-8") as f:
                json.dump({"subs": self.subs_on, "sync": self.sync}, f)
        except OSError:
            pass

    def _load_subs(self, url, idx, reload=True):
        """Extract the subtitle track to SUB_FILE. ffmpeg has to read the whole file (~40 s on the LAN, ~2 s local)."""
        tmp = SUB_FILE + ".part.ass"
        self.sub_pct = 0
        # rw_timeout: a stalled server connection reconnects instead of hanging forever
        net = net_opts(url) + (["-rw_timeout", "15000000"] if net_opts(url) else [])
        self.sub_proc = p = subprocess.Popen(
            ["ffmpeg", "-v", "error", "-y", *net, "-i", url, "-map", f"0:s:{idx}", "-c:s", "ass",
             "-progress", "pipe:1", "-nostats", tmp],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        for line in p.stdout:            # out_time = how far into the episode ffmpeg has read
            if line.startswith("out_time_us=") and self.duration:
                try:
                    self.sub_pct = min(99, int(int(line[12:]) / 1e4 / self.duration))
                except ValueError:       # "N/A" before the first subtitle
                    pass
        ok = p.wait() == 0
        if self.url != url:
            return                       # episode changed or stopped meanwhile
        if ok:
            os.replace(tmp, SUB_FILE)
            self.sub_state = "ready"
            if self.subs_on and reload:
                self.q.put(("reload", None))
        else:
            self.sub_state = "failed"

    # ---- worker thread ----
    def _run(self):
        while True:
            try:
                cmd, arg = self.q.get(timeout=0.5)
            except queue.Empty:
                cmd = arg = None
            try:
                if cmd == "play":
                    self._open(arg)
                elif cmd == "stop":
                    self._stop("Stopped")
                elif self.url and cmd == "pause":
                    self._toggle()
                elif self.url and cmd == "seek":
                    self.pending += arg
                    self.pending_at = time.time()
                elif self.url and cmd == "seekto":
                    self.pending = arg - self.pos()
                    self.pending_at = time.time() - 1      # jump now, no wait for more presses
                elif cmd == "subs":
                    self.subs_on = not self.subs_on
                    self._save()
                    if self.url and self.sub_state == "ready":
                        self.pending_at = time.time() - 1  # restart here with/without subtitles
                elif cmd == "sync":
                    self.sync = max(-5.0, min(5.0, round(self.sync + arg, 2)))
                    self._save()
                    if self.url:
                        self.pending_at = time.time()      # restart once the taps stop
                elif self.url and cmd == "reload":
                    self.pending_at = time.time() - 1
                self._tick()
            except Exception as e:
                self._stop(f"Error: {e}")

    def _start_at(self, pos):
        if self.srv.bc:
            self.srv.bc.stop()
        sub = SUB_FILE if self.subs_on and self.sub_state == "ready" else None
        bc = FileBroadcaster(ffmpeg_cmd(self.url, pos, self.copy, self.enc, sub, self.sync))
        bc.start()
        t0 = time.time()
        while bc.bytes == 0 and bc.alive and time.time() - t0 < 30:
            time.sleep(0.2)
        if bc.bytes == 0:
            bc.stop()
            raise RuntimeError("ffmpeg produced no video (link dead or server busy).")
        self.srv.bc = bc
        self.gen += 1
        stream = f"http://{self.my_ip}:{PORT}/stream{self.gen}.ts"
        try:
            self.tv.play_url(stream, self.title)
        except OSError:              # TV sometimes misses one command right after a stop; try once more
            time.sleep(2)
            self.tv.play_url(stream, self.title)
        self.offset, self.played, self.gone, self.paused_by_stop = pos, 0.0, 0, False
        self.last = time.time()

    def _open(self, url):
        self._stop("")
        local = os.path.isfile(url)
        self.title = (os.path.basename(url) if local else urllib.parse.unquote(url.rsplit("/", 1)[-1]))[:120]
        self.msg = "Checking the file..."
        self.duration, self.copy, sub_idx = probe(url)
        self.url = url
        if sub_idx is not None:
            self.sub_state = "loading"
            if local:      # fast from disk: have subtitles from the first frame, no reload
                self.msg = "Loading subtitles..."
                self._load_subs(url, sub_idx, reload=False)
            else:
                threading.Thread(target=self._load_subs, args=(url, sub_idx), daemon=True).start()
        self.msg = "Starting on the TV (5-15 s)..." if self.copy else "Converting for the TV, starting (5-15 s)..."
        self._start_at(0)
        self.msg = ""

    def _stop(self, msg):
        self.url = None
        self.sub_state = "none"
        if self.sub_proc and self.sub_proc.poll() is None:
            self.sub_proc.kill()
        self.pending, self.pending_at = 0.0, 0.0
        self.msg = msg
        self.tv.stop(quiet=True)
        if self.srv.bc:
            self.srv.bc.stop()
            self.srv.bc = None

    def _toggle(self):
        if self.paused_by_stop:
            self.msg = ""
            self.pending, self.pending_at = 0.0, time.time() - 1   # resume = seek to where we were
        elif self.st == "PAUSED_PLAYBACK":
            self.tv._soap("Play", "<Speed>1</Speed>")
        elif "Fault" in self.tv._soap("Pause"):
            self.tv.stop(quiet=True)
            self.paused_by_stop = True

    def _tick(self):
        now = time.time()
        if not self.url:
            self.last = now
            return
        try:
            self.st = self.tv.state()
        except Exception:
            self.st = "?"
        if self.st == "PLAYING":
            self.played += now - self.last
        self.last = now

        # wait 1 s after the last seek press so repeated presses = one restart
        if self.pending_at and now - self.pending_at > 1:
            end = self.duration - 5 if self.duration else 1e9
            target = max(0.0, min(self.pos() + self.pending, end))
            self.pending, self.pending_at = 0.0, 0.0
            self.msg = f"Jumping to {hms(target)}..."
            self._start_at(target)
            self.msg = ""
            return

        # TV stopped by itself: end of file, STOP on the remote, or it gave up (Wi-Fi hiccup)
        if self.st in ("STOPPED", "NO_MEDIA_PRESENT") and self.played > 0 and not self.paused_by_stop:
            self.gone += 1
            if self.gone >= 6:
                bc = self.srv.bc
                if bc and (bc.alive or bc.delivered < bc.bytes):
                    # file not fully sent, so not the end: keep the spot, play resumes from here
                    self.paused_by_stop = True
                    self.msg = f"TV stopped at {hms(self.pos())}. Tap play to resume."
                else:
                    self._stop("Finished")
        else:
            self.gone = 0


with open(os.path.join(HERE, "remote.html"), encoding="utf-8") as _f:
    PAGE = _f.read()  # the phone remote page


def make_handler(player):
    Base = tvcast.make_handler()  # serves /streamN.ts to the TV

    class H(Base):
        def do_GET(self):
            if self.path.startswith("/stream"):
                if not self.server.bc:      # TV re-requesting an old stream after Stop
                    return self.send_error(404)
                return super().do_GET()
            if self.path == "/":
                return self._send(PAGE.encode(), "text/html; charset=utf-8")
            if self.path == "/api/status":
                return self._send(json.dumps(player.status()).encode(), "application/json")
            if self.path in ("/logo.svg", "/favicon.ico"):
                with open(os.path.join(HERE, "logo.svg"), "rb") as f:
                    return self._send(f.read(), "image/svg+xml")
            if self.path == "/api/files":
                return self._reply({"folder": MEDIA_FOLDER, "files": list_media()})
            self.send_error(404)

        def do_POST(self):
            if self.path != "/api/cmd":
                return self.send_error(404)
            try:
                n = min(int(self.headers.get("Content-Length") or 0), 65536)
                d = json.loads(self.rfile.read(n) or b"{}")
                c = d.get("cmd")
                if c == "play":
                    url = clean_link(str(d.get("url", "")))
                    if not url:
                        return self._reply({"error": "The link must start with http:// or ftp://"})
                    player.q.put(("play", url))
                elif c == "file":
                    path = media_path(str(d.get("name", "")))
                    if not path:
                        return self._reply({"error": "That file is no longer in " + MEDIA_FOLDER})
                    player.q.put(("play", path))
                elif c in ("pause", "stop", "subs"):
                    player.q.put((c, None))
                elif c == "sync":
                    player.q.put((c, float(d["value"])))
                elif c in ("seek", "seekto"):
                    player.q.put((c, float(d["value"])))
                else:
                    raise ValueError(c)
            except (ValueError, KeyError, TypeError, AttributeError):
                return self.send_error(400)
            self._reply({"ok": True})

        def _reply(self, obj):
            self._send(json.dumps(obj).encode(), "application/json")

        def _send(self, body, ctype):
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

    return H


def read_keys():
    """Yield commands for every key pressed in this window."""
    while msvcrt.kbhit():
        k = msvcrt.getwch()
        if k in ("\x00", "\xe0"):
            d = {"K": -SEEK_SMALL, "M": SEEK_SMALL, "P": -SEEK_BIG, "H": SEEK_BIG}.get(msvcrt.getwch())
            if d:
                yield "seek", d
        elif k in (" ", "p", "P"):
            yield "pause", None
        elif k in ("s", "S", "\x1b"):
            yield "stop", None


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # phones open spare connections and drop them when the screen locks: not an error
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)


def main():
    sys.stdout.reconfigure(errors="replace")   # titles/errors with ♦ etc. must not crash the console
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            sys.exit(f"{tool} not found in PATH")
    tv = tvcast.get_renderer(tvcast.DEFAULT_TV_IP)
    print(f"TV: {tv.name} ({tv.ip})")
    enc = pick_encoder()

    srv = Server(("0.0.0.0", PORT), tvcast.make_handler())
    srv.bc = None
    player = Player(tv, srv, enc)
    srv.RequestHandlerClass = make_handler(player)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    print(f"\n  On your phone (same Wi-Fi) open:  http://{player.my_ip}:{PORT}/\n")
    print(f"Keys here: SPACE pause/play | <- -> {SEEK_SMALL}s | up/down {SEEK_BIG // 60} min | "
          "S stop | Ctrl+C quit")
    if len(sys.argv) > 1 and clean_link(sys.argv[1]):
        player.q.put(("play", clean_link(sys.argv[1])))
    try:
        while True:
            for k in read_keys():
                player.q.put(k)
            s = player.status()
            line = f"{hms(s['pos'])} / {hms(s['duration'])}  {s['state']:<10} {s['msg']}"
            print(f"\r  {line[:100]:<100}", end="", flush=True)
            time.sleep(0.2)
    except KeyboardInterrupt:
        print("\nStopping...")
    finally:
        tv.stop(quiet=True)
        if srv.bc:
            srv.bc.stop()
        srv.shutdown()


if __name__ == "__main__":
    main()
