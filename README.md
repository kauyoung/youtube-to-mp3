# YouTube → MP3

Get audio ready for your guitar videos and highlight reels. Trim a song, cut a clip on the beat, and open it in Reaper or DaVinci Resolve. A small, clean desktop app for Windows and Mac, with no ads and no account.

> [!IMPORTANT]
> **Only download videos you own or have permission to download.** Please read the [legal notice](#legal-notice) first.

![The first page, with a box to search YouTube or paste a link](docs/home.png)

## What it does

**Get the audio**

- **Paste a link**, a playlist or a list of songs, or search by name.
- **MP3 or WAV.** MP3 for smaller files, WAV for editing.
- **See what you already have**, so you don't save it twice.
- **Search again** from your recent searches. Remove one with its X, or clear them all.

![Search results](docs/results.png)

![Recent searches on the first page, each with an X to remove it](docs/recent.png)

**Edit**

- **Trim a song**, or cut a 30, 60 or 90 second clip.
- **Start and end on a beat.** The app finds the beat and shows the speed, and the key when it's clear.
- **Open in Reaper** with the clip on a track and the speed already set.
- **Send to DaVinci Resolve** with a marker on every beat.

![A clip playing on the Edit screen](docs/edit.png)

It comes in light and dark, or can match your computer.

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

The app has no account, ads or tracking. Your settings, recent searches and the list of saved songs stay on your computer. It connects to YouTube to search, show pictures and download.

## Legal notice

- This app is for personal use. You are responsible for how you use it.
- Only download videos you own or have permission to download. That includes videos whose licence allows it. The same goes for sharing or publishing them. Laws differ between countries, so check yours.
- YouTube's [Terms of Service](https://www.youtube.com/t/terms) restrict downloading. Using this app may go against them.
- This project does not host or share any music or video, and it does not remove copy protection.
- It is not affiliated with, endorsed by or sponsored by YouTube, Google, Reaper or Blackmagic Design. Their names belong to their owners and are used only to say what the app works with.
- It is provided as is, with no warranty. See the [licence](LICENSE).

## Licence

[MIT](LICENSE)
