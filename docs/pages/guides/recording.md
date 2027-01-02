# Recording Speech

Set `record` to receive what members say. Each time someone stops speaking, a `MemberSpeechEvent` has their speech as a playable `.ogg` file:

```python
import os
import time
from pathlib import Path

import hikari
import hikariwave

bot = hikari.GatewayBot(os.environ["DISCORD_TOKEN"])
voice = hikariwave.VoiceClient(bot, config=hikariwave.Config(record=True))


@bot.listen()
async def on_speech(event: hikariwave.MemberSpeechEvent) -> None:
    if event.duration < 0.5:
        return

    folder = Path("recordings")
    folder.mkdir(exist_ok=True)
    (folder / f"{event.member.username}-{time.time():.0f}.ogg").write_bytes(event.ogg)


bot.run()
```

!!! warning "Ask first"
    Many places only allow recording people who agreed to it, and Discord's rules for bots apply as well. Tell members before you record them.

## Good to know

- **The bot must not be deafened.** `connect()` takes care of that when `record` is set, unless you pass `deaf=True`.
- **A pause of about a quarter of a second ends the speech**, so one sentence can arrive in several parts. Speech longer than 5 minutes is split too.
- **Each member is recorded separately**, even if they speak at the same time.
- `event.opus` has the raw Opus packets, each containing 20 milliseconds.

## Recognizing speech

Speech recognition usually needs raw audio instead of a file, often at 16,000 Hz with one channel:

```python
@bot.listen()
async def on_speech(event: hikariwave.MemberSpeechEvent) -> None:
    pcm = event.to_pcm(rate=16_000, channels=1)
```

The samples are signed 16-bit integers. Recognizing them takes a while, so do that with `asyncio.to_thread`.

## Repeating what someone said

`to_source()` turns the speech into audio that a player can play:

```python
@bot.listen()
async def on_speech(event: hikariwave.MemberSpeechEvent) -> None:
    if connection := event.get_connection():
        await connection.player.add_queue(event.to_source())
```
