# Video Editor AI Agent

An AI agent that turns long videos and live streams into YouTube Shorts and long "best moments" videos.

Give it a stream. The AI watches it and suggests videos, you preview each cut, and it makes the finished videos with
titles, descriptions, tags and thumbnails. The app is called
Shorts Studio and runs in your browser on a Windows PC.

![Video ideas planned from a stream](docs/plan-ideas.png)

## What it does

- **Plan a stream:** paste a YouTube link or upload a recording. You get ideas for Shorts and long videos, each with
  its scenes, their times in the stream, and a preview of exactly that cut.
- **Make one video:** give a time (such as 26:50) and a few words about what happens. The AI finds the start and end.
- **Change a video in your own words:** "start when he gets out of the car", "slow motion when he falls",
  "funnier title". You can undo changes, and older versions are kept.
- **Shorts:** 1080×1920 with a gaming layout, text on top, better picture and sound, and a channel end screen.
- **Long videos:** 1920×1080 with an opening teaser, chapter titles, an end screen and chapter times in the description.
- **Share it:** open the app from another phone or PC with a link and a password.

| A finished Short | Making one video from a known time |
|---|---|
| ![Finished Short with its scenes, title and description](docs/finished-short.png) | ![Form for making one video](docs/make-one-video.png) |

## Setup

You need Windows, Python 3.11 or newer, and a free [Gemini API key](https://aistudio.google.com/apikey).

1. Download or clone this repository.
2. Double-click `setup.bat`. It installs the Python packages, installs ffmpeg if it is missing, and asks for your key.
3. Double-click `studio.bat`. The app opens at http://localhost:8000.

The key is saved in `.env` on your PC. Git ignores that file. Never share it or commit it.

In VS Code you can also press **F5** and pick **Shorts Studio**.

## Share it with a friend

Close `studio.bat` and double-click `share.bat`. The window shows a web link and a password.

- It works while that window is open and the PC is on, awake and online.
- The link is new every time. The password stays the same until you change `STUDIO_PASSWORD` in `.env`.
- Everybody with the password can see and change all videos, and uses your Gemini key.

## How it works

1. **Download:** yt-dlp gets the stream, or only the part you asked for.
2. **Watch:** Gemini watches a small 360p copy in parts and lists the good moments. The result is saved, so a stream is
   watched only once.
3. **Plan:** the AI chooses the cuts and writes the titles and descriptions.
4. **Render:** ffmpeg makes the final video from the full-quality file.

| Path | What is in it |
|---|---|
| `studio.py` | Web app: API and job queue |
| `web/index.html` | The whole front end |
| `shorts/edits.py` | Video ideas, cuts, and changes by prompt |
| `shorts/watch.py`, `shorts/judge.py` | AI that watches the stream and picks moments |
| `shorts/render.py`, `shorts/longform.py` | Making Shorts and long videos |
| `shorts/youtube.py` | Downloads from YouTube |
| `shorts/sharing.py` | Password and share link |
| `prompts/` | Instructions for the AI, including the title style |
| `config.toml` | Channel name, end screen, AI models, captions |
| `tests/` | Quick checks of the cutting rules |
| `output/`, `work/` | Finished videos and downloads (not in git) |

## Settings

- **Your own channel:** the AI instructions are set up for a gaming channel, and titles and tags name its game. Edit the
  files in `prompts/` for other topics. Also change `[channel]` and `[outro]` in `config.toml`, and replace `assets/channel_photo.jpg`.
- **Title style:** edit `prompts/title_style.md`.
- **Captions:** off by default. Set `enabled = true` under `[subtitles]` to add Hinglish captions.
- **End-screen music for long videos:** put an `.mp3` you are allowed to use in `assets/music/`.

## Command line

The app covers normal use. These scripts do the same work without it:

| Command | What it does |
|---|---|
| `process_stream.bat --url "<link>"` | Shorts and a long video from one stream |
| `make_custom.bat --url "<link>" --clips 12:30-13:10` | Videos from exact times |
| `make_custom.bat --url "<link>" --prompt "every police chase"` | Videos from a request |
| `make_long.bat --url "<link>"` | Only the long video |
| `find_highlights.bat --url "<link>"` | Finds the best moments and saves a report |
| `make_shorts.bat` | Makes Shorts from the newest report |

Use `--video "D:\stream.mp4"` instead of `--url` for a file on your PC.

## Tests

```
.venv\Scripts\python.exe -m unittest discover tests
```

## Limits

- The free Gemini plan has limits and is sometimes busy, so planning can be slow.
- It can't add music to Shorts, voice-over or stickers.
- It does not upload to YouTube. You download the video and copy the title and description.
- Use only videos you own or have permission to use, and check for copyrighted music before you upload.
