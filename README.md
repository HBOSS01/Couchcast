<img src="logo.svg" width="96" alt="Couchcast logo">

# Couchcast

Play episodes and movies from the FTP server (e.g. `http://172.16.50.12/...mkv`) or from
this PC on the Sony KLV-40W652D, and control everything from your phone on the couch:
pause, rewind, fast-forward, subtitles and audio sync.

```
PC: ffmpeg reads the link -> converts x265/HEVC to H.264 (AMD GPU) -> MPEG-TS
PC -> UPnP SetAVTransportURI + Play -> TV plays http://<PC>:8000/streamN.ts
```

The TV can't decode x265 / 10-bit video, so the PC converts it on the fly
(about 6x faster than real time on the AMD GPU). H.264 files are sent as-is.

## Use

1. Turn the TV fully on (not standby).
2. Double-click `couchcast.bat` on the PC and leave the window open.
3. On your phone (same Wi-Fi) open **http://192.168.0.199:8000/** (the window prints
   the address) and add it to your home screen or bookmarks.
4. Paste a video link into the box and tap **Play on TV**. The picture appears in about 10 seconds.

The phone page has:
- a TV icon at the top: green **TV connected**, or red **TV offline** when the TV is off,
  in standby, or not answering (**PC offline** means the phone can't reach the PC)
- **⏯** pause / play
- **-30 / +30** back / forward 30 seconds, **-5m / +5m** back / forward 5 minutes
- a slider to jump anywhere in the episode
- **Stop**, or just paste the next link and tap Play
- Two pages, switched with the tabs at the bottom: **Remote** (everything below except the
  file list) and **PC files**.
- If you paste "title + link" or extra lines, the link is picked out of the pasted text.
- If the TV stops in the middle of an episode (Wi-Fi hiccup), the spot is kept: the page
  says "TV stopped at ... Tap play to resume". "Finished" means the whole file was sent.
- **PC files** page: the video files in `E:\Torrent_E\Movies`, newest first. Tap one to play it.
  Drop new files into that folder and tap the refresh button. Subtitles from a local file load
  in about 2 seconds, so they're on from the first frame. To use another folder, change
  `MEDIA_FOLDER` at the top of `couchcast.py`. Only files directly in that folder are shown or
  playable; subfolders and the rest of the PC are not.
- **Subtitles** on/off (see below)
- **Audio sync**: if the sound comes late, tap **Earlier** (0.25 s per tap) until lips match.
  Tap **Later** if it comes early. The setting is remembered for next time.

### Subtitles

If the file has text subtitles (English preferred), they're burned into the picture.
The PC must read the whole file to extract them (about 40 s), so the episode starts
without them, then reloads once at the same spot with subtitles on (a 5-10 s blip).
Turning them off or on later restarts the stream at the same spot.

### Why the audio was late

The PC sends audio and video in sync (measured within 0.02 s). The delay is added on the
TV side: its audio processing, or a soundbar or Bluetooth speaker. The **Audio sync**
setting shifts the sound before it's sent, to cancel that out. Also check the TV's own
**A/V Sync** setting (Settings > Sound) if you use external speakers.

Each jump restarts the stream on the TV from the new time, so it takes 5-10 seconds.
Tap several times in a row (e.g. +30 four times = +2 min) and it makes one jump.

Keys in the PC window do the same: SPACE pause/play, ← / → 30 s, ↓ / ↑ 5 min,
S stop, Ctrl+C quit. The pause button on the TV remote works too.

You can also start a link from the PC: `python couchcast.py "http://.../episode.mkv"`

## Requirements

- Python 3 and `ffmpeg` / `ffprobe` on PATH (`winget install Gyan.FFmpeg`).
- `remote.html` next to `couchcast.py`. It's the phone page; edit it to change the look.
- `KLV-40W652D_STREAM\tvcast.py` inside this folder or next to it. Couchcast
  uses its TV control and HTTP server code.
- TV: HOME > Settings > Network > Home Network Setup > Renderer > Renderer Function **On**,
  and allow this PC under Renderer Access Control.
- If Windows Firewall asks about Python, allow it on **Private** networks.

## Settings

Edit the values at the top of `couchcast.py`:

| Name | Default | Meaning |
|---|---|---|
| `VIDEO_BITRATE` | `5M` | Lower it (e.g. `3M`) if the video stutters on Wi-Fi; raise it with a LAN cable |
| `SEEK_SMALL` / `SEEK_BIG` | `30` / `300` | Seconds per arrow press |
| `PORT` | `8000` | Port for the phone page and the TV stream. BRAVIA Cast (`KLV-40W652D_HTMLES5`) also uses 8000, so run only one of them at a time |

The TV address comes from `tvcast.py` (`192.168.0.125`). If the TV isn't found there,
Couchcast searches the network for it.

## Limits

- Only text subtitles inside the file (SRT/ASS). Picture-based subtitles (PGS, DVD) and separate
  `.srt` files on the server aren't used. Only the first audio track plays.
- Any audio-sync or subtitle change restarts the stream, so it takes 5-10 seconds.
- `couchcast_state.json` (created next to `couchcast.py`) remembers subtitles on/off and audio sync.
  Delete it to reset.
- The time shown in the window is counted on the PC, so it can drift a few seconds from the TV.
- Seeking with the TV remote doesn't work. Use the phone page or the PC keys.
- The phone page has no password. Anyone on your Wi-Fi who opens it can control the TV.

## Troubleshooting (phone)

- **Page won't open**: the phone must be on the same Wi-Fi as the PC, `couchcast.bat` must be
  running, and Windows Firewall must allow Python on **Private** networks.
- **"PC not reachable"** on the page: the PC window was closed or the PC went to sleep.

## Troubleshooting

- **"Could not open the video"**: the link is wrong or the server is down. Open it in a browser to check.
- **"Could not find the TV"**: the TV is off or in standby, or isn't on the same network.
- **Video stutters**: lower `VIDEO_BITRATE`, or connect the TV with a LAN cable.
- **"No working H.264 encoder"**: update the GPU driver or ffmpeg. libx264 (CPU) is the fallback.
