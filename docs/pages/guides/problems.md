# Common Problems

Most problems print a message that says what's wrong. If yours isn't here, see [Finding problems](hosting.md#finding-problems).

## Joining

### `The bot hasn't started yet`

Connect from a listener or command, not before `bot.run()`. To join right away, use a `hikari.StartedEvent` listener.

### `Discord didn't let the bot join the channel`

The rest of the message has the most likely reason. Usually the bot needs the `View Channel` or `Connect` permission in that channel.

### `The bot is already in another channel of this guild`

A bot can only be in one voice channel per server. Use `await voice.move(channel_id, guild_id=guild_id)` to change channels.

### `Only one voice client can be active per process`

Create one `VoiceClient` next to your bot, and use it everywhere. It handles every server.

### Joining prints a long traceback

`hikari` prints one for every error that a listener doesn't catch. All errors of this library are a `WaveError`, so you can show them yourself:

```python
try:
    connection = await voice.connect(guild_id, channel_id)
except hikariwave.WaveError as e:
    print(f"Couldn't join: {e}")
```

### A listener never runs

Everything below `bot.run()` only runs after the bot stops. Put your listeners above it.

## Playing

### Nobody hears the bot

- The bot needs the `Speak` permission. There's a warning in the console if it doesn't have it.
- In a Stage channel, the bot has to [become a speaker](music-bot.md#stage-channels) first.
- The console says `Skipping` and why if audio couldn't be played. An `AudioErrorEvent` has the same error for your code.
- Check that nobody muted the bot in Discord, and that its volume isn't turned down.

### Audio stutters

Python can only do one thing at a time, so code that blocks your bot also stops its audio. The usual suspects are `time.sleep()`, `requests`, and large calculations. Use `await asyncio.sleep()`, `aiohttp`, and `await asyncio.to_thread(function)` instead.

If that's not it, the computer or its connection may be too slow.

### `This audio needs FFmpeg`

Some audio still needs it, mostly on macOS. [Hosting](hosting.md#what-you-need) shows when.

## YouTube

### Some or all videos stop working

YouTube changes often. Update `yt-dlp` first: `pip install --upgrade "yt-dlp[default]"`

### `Deno isn't installed`

Install [Deno](https://deno.com), then restart your terminal or editor so that it can be found.

### `Sign in to confirm you're not a bot`

YouTube doesn't trust the connection of your server. This is common in data centers, and we can't fix it. The same bot usually works from home.

### `yt-dlp` isn't installed

YouTube support is optional: `pip install "hikari-wave[youtube]"`

## Recording

### `MemberSpeechEvent` never arrives

Set `hikariwave.Config(record=True)`, and don't pass `deaf=True` to `connect()`.

### Someone is missing

If you turned off parts of `hikari`'s cache, members who were in the channel before the bot are only recognized after they rejoin.

## Queue

### A new song replaces the current one

`play()` plays right away. Use `add_queue()` to play it afterwards. It also starts playing if nothing else is.

### `remaining` and `progress` are always `0.0`

They need the duration of the source. YouTube finds it by itself, and the others take a `duration`.'
