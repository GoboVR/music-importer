# Music Importer
A simple web app for adding songs to a family music library (made for Music Assistant and the Hearth
dashboard): upload files or paste a link, trim, tag, save. Home network only; don't expose it to the internet.
Only download music you have the right to download. MIT licensed.

## Install
Needs Python 3.11+, ffmpeg and mutagen (`apt install ffmpeg python3-mutagen`).

    git clone https://github.com/GoboVR/music-importer && cd music-importer
    mkdir bin && curl -L -o bin/yt-dlp https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp
    hearth add native music-importer --exec "/usr/bin/python3 $PWD/app.py" --workdir $PWD --title "Add Music" --port 8780 --memory-max 1G

Then open http://your-server:8780. The paths below assume the folder is `~/music-importer`.

## Use

- Start / stop / restart: `hearth app start|stop|restart music-importer` (or the Hearth dashboard)
- Logs: `hearth app logs music-importer`
- Config: `~/music-importer/config.json`, then restart. `pin` = shared family PIN ("" = off).
  `ma_token` = a long-lived token from your Music Assistant profile, for an instant library scan
  (empty = Music Assistant finds songs on its own scheduled scan). Also `max_upload_mb`, `port`, `library`.
- Update the downloader: "Update downloader" button, or `python3 ~/music-importer/bin/yt-dlp -U`
- Update the app: edit `app.py` / `index.html`, then restart (index.html needs no restart).
- Temp files: `~/music-importer/tmp` (cleared on start and after 6 hours).

Limits: Spotify is not supported. No JavaScript runtime for the downloader is installed (it wants Deno or
a newer Node), so YouTube may offer fewer formats or stop working some day. Installing Deno fixes that.
