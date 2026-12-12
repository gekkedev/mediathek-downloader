# Mediathek Downloader

<img src="icon.png" alt="Mediathek Downloader icon" width="320">

Search German public broadcasters' media libraries and queue videos to download for offline viewing.

The app uses the [MediathekViewWeb API](https://mediathekviewweb.de/) to search for programmes. Downloads come directly from the broadcasters' media servers.

![Mediathek Downloader app preview](screenshot.png)

## Downloads

Download and extract the archive for your system from [GitHub Releases](https://github.com/gekkedev/mediathek-downloader/releases). Builds are available for Windows x64, macOS on Intel and Apple Silicon, and Linux x64 (Ubuntu 22.04 or compatible).

On Windows, run `MediathekDownloader.exe`. On macOS and Linux, open a terminal in the extracted folder and run `./MediathekDownloader`. The app saves downloads in its working directory. The macOS binary is distributed without Apple notarization and may require approval in System Settings before first launch.

## Running from source

Python 3 with Tkinter and an internet connection. Install yt-dlp for ZDF catalog downloads and FFmpeg for stream downloads and subtitle conversion.

### Windows

- Install Python 3 with Tkinter using the standard [Python installer for Windows](https://www.python.org/downloads/windows/).
- Install FFmpeg with `winget install "FFmpeg (Essentials Build)"`. [FFmpeg Windows builds](https://www.gyan.dev/ffmpeg/builds/)

### macOS

- Install Python 3 with Tkinter using the standard [Python installer for macOS](https://www.python.org/downloads/macos/).
- Install FFmpeg with `brew install ffmpeg`. [Homebrew FFmpeg package](https://formulae.brew.sh/formula/ffmpeg)

### Linux (Debian and Ubuntu)

```sh
sudo apt install python3 python3-tk python3-venv ffmpeg
python3 -m venv .venv
source .venv/bin/activate
```

On any platform, install yt-dlp and launch from the project folder.

```sh
python3 -m pip install -U "yt-dlp[default]"
python3 index.py
```
