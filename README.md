# Music Importer

![License: MIT](https://img.shields.io/badge/license-MIT-green)
![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![AI-assisted](https://img.shields.io/badge/AI--assisted-Claude%20Code-D97757?logo=claude&logoColor=white)
![Last commit](https://img.shields.io/github/last-commit/GoboVR/music-importer)

> [!WARNING]
> **AI-assisted.** This project was written with an AI coding assistant and only lightly reviewed by a human. It downloads files from the internet and writes into your music library, so read the code and test it in a sandbox first, and keep it on your home network.

A simple web app for adding songs to a family music library (made for Music Assistant and the Hearth
dashboard): upload files, search by name or paste a link (whole albums too), trim, tag, pick lyrics
(from [LRCLIB](https://lrclib.net)) and cover art (from the iTunes catalog), save. Home network only; don't expose it to the internet.
Only download music you have the right to download. MIT licensed.

## Install

Needs Python 3.11+, ffmpeg and mutagen (`apt install ffmpeg python3-mutagen`).

```sh
git clone https://github.com/GoboVR/music-importer && cd music-importer
mkdir bin && curl -L -o bin/yt-dlp https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp
hearth add native music-importer --exec "/usr/bin/python3 $PWD/app.py" --workdir $PWD --title "Add Music" --port 8780 --memory-max 1G
```

Then open http://your-server:8780. The paths below assume the folder is `~/music-importer`.

## Android app

`android/` is a small wrapper with "Share to Add Music". Build it with `android/build.sh https://your-address`
(needs a JDK and the Android SDK). Put the result at `android/out/add-music.apk` and phones can download it from
`/add-music.apk`. Keep the signing key (`~/.music-importer-keys/`) for future updates.

## Use

- Start / stop / restart: `hearth app start|stop|restart music-importer` (or the Hearth dashboard)
- Logs: `hearth app logs music-importer`
- Config: `~/music-importer/config.json`, then restart. `pin` = shared family PIN ("" = off).
  `ma_token` = a long-lived token from your Music Assistant profile, for an instant library scan
  (empty = Music Assistant finds songs on its own scheduled scan). Also `max_upload_mb`, `port`, `library`.
- Songs removed in "Recently added" are moved to `trash/`, not deleted.
- YouTube links show non-music parts (intro, outro and so on) from
  [SponsorBlock](https://sponsor.ajay.app). Checked parts are cut out when the song is saved.
- The downloader and Deno update themselves weekly. By hand: "Update downloader" button, or `python3 ~/music-importer/bin/yt-dlp -U`
- Update the app: edit `app.py` / `index.html`, then restart (index.html needs no restart).
- Temp files: `~/music-importer/tmp` (cleared on start and after 6 hours).

YouTube also needs Deno: put the `deno` binary from https://github.com/denoland/deno/releases in `bin/`
(update it with `bin/deno upgrade`), then restart.

Limits: Spotify is not supported.
