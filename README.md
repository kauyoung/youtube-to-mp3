# YouTube → MP3

A small, clean desktop app for Windows and Mac that saves audio as WAV or MP3. No ads, no pop-ups, no account.

> [!IMPORTANT]
> **Personal use only.** Only download videos or audio that you own, that are free to share, or that you have permission to download. Please read the [legal notice](#legal-notice) first.

![Search results in the light look](docs/results.png)

## What it does

- **Search or paste.** Type a song name, or paste a link, a playlist or a list of songs.
- **WAV or MP3.** WAV for editing, MP3 for smaller files.
- **Marks the best version** and the songs you already have.
- **Edit screen.** Trim a song, cut a 30, 60 or 90 second clip, and start and end it on a beat.
- **Works with your editor.** Open the song in Reaper, or send it to DaVinci Resolve with a marker on every beat.
- **Light and dark**, or automatic to match your computer.

![The Edit screen in the dark look](docs/edit.png)

## Install

Click **Code > Download ZIP** at the top of this page and unzip it.

### Windows 10 or 11

1. Double-click `install-windows.cmd`.
2. If Windows shows a blue warning, click **More info**, then **Run anyway**. It appears because the app isn't signed.
3. Open **YouTube to MP3** from your desktop or the Start menu.

### Mac

1. Install [Homebrew](https://brew.sh) if you don't have it.
2. Open Terminal, type `bash ` (with the space), drag `install-mac.sh` into the window and press Return.
3. The app opens by itself. Next time, find it in the Applications folder inside your home folder.

Both also install the free tools the app relies on: [Python](https://www.python.org), [yt-dlp](https://github.com/yt-dlp/yt-dlp), [FFmpeg](https://ffmpeg.org) and [Deno](https://deno.com). They are downloaded from their usual sources, aren't part of this project, and have their own licences.

## If something stops working

YouTube changes often. Run the install file again first: it updates yt-dlp, which fixes most problems.

On a Mac, error details are in `Library/Logs/YouTubeToMP3.log` inside your home folder.

## Privacy

The app has no account, ads or tracking. Your settings and the list of saved songs stay on your computer. It connects to YouTube to search, show pictures and download.

## Legal notice

- This app is for personal use. You are responsible for how you use it.
- Do not download, share or publish anything protected by copyright unless you own it, its licence allows it, or you have the owner's permission. Laws differ between countries, so check yours.
- YouTube's [Terms of Service](https://www.youtube.com/t/terms) restrict downloading. Using this app may go against them.
- This project does not host or share any music or video, and it does not remove copy protection.
- It is not affiliated with, endorsed by or sponsored by YouTube, Google, Reaper or Blackmagic Design. Their names belong to their owners and are used only to say what the app works with.
- It is provided as is, with no warranty. See the [licence](LICENSE).

## Licence

[MIT](LICENSE)
