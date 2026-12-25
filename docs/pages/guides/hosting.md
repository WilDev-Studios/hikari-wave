# Hosting

## What you need

| | Windows and Linux (64-bit) | macOS |
|---|---|---|
| [Supported formats](../../index.md#supported-formats) | Nothing | [FFmpeg](https://ffmpeg.org/download.html) |
| Other formats, like AAC+ on some radio stations | FFmpeg | FFmpeg |
| YouTube | [Deno](https://deno.com) | Deno and FFmpeg |

If FFmpeg isn't in your `PATH`, say where it is:

```python
config = hikariwave.Config(encoder=hikariwave.EncoderConfig(path="/opt/ffmpeg/ffmpeg"))
voice = hikariwave.VoiceClient(bot, config=config)
```

## Docker

With `hikari-wave[youtube]` in your `requirements.txt`:

```dockerfile
FROM python:3.13-slim
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

WORKDIR /bot
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
CMD ["python", "-O", "bot.py"]
```

Without YouTube, you can leave out the `denoland` line, and use the smaller `python:3.13-alpine`.

## Keep YouTube working

YouTube changes often, and `yt-dlp` has to keep up. If songs suddenly stop playing, update it first:

```bash
pip install --upgrade "yt-dlp[default]"
```

YouTube also trusts servers in data centers less than home connections, so a bot can work on your computer but not on a server.

## Saving memory

Up to 10 minutes of each song are loaded ahead, which takes about 5 MB per server. With many servers, you can keep most of that on disk instead. Here, only 30 seconds stay in memory:

```python
buffer = hikariwave.BufferConfig(hikariwave.BufferMode.DISK, duration=30)
voice = hikariwave.VoiceClient(bot, config=hikariwave.Config(buffer=buffer))
```

## Finding problems

`hikari` shows warnings and errors by default. To see more, like why a song needs FFmpeg:

```python
import logging

logging.getLogger("wave").setLevel(logging.DEBUG)
```

Set the environment variable `HIKARIWAVE_DEV=1` to also see errors that are normally handled quietly. Please include that output when you report a bug.
