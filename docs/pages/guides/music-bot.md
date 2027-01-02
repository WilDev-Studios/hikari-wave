# Music Bot

This is a complete music bot with slash commands. It searches YouTube, plays songs in order, and leaves once everyone else does.

Install the library with YouTube support, and [Deno](https://deno.com), which some videos need:

```bash
pip install "hikari-wave[youtube]"
```

```python
import os

import hikari
import hikariwave
from hikariwave.utils import YouTube

bot = hikari.GatewayBot(os.environ["DISCORD_TOKEN"])
voice = hikariwave.VoiceClient(bot)


async def play(interaction: hikari.CommandInteraction) -> str:
    state = bot.cache.get_voice_state(interaction.guild_id, interaction.user.id)
    if not state:
        return "Join a voice channel first."

    query = interaction.options[0].value
    if query.startswith("https://"):
        source = hikariwave.YouTubeAudioSource(query)
    else:
        result = await YouTube.search(query, limit=1)
        if not result or not result.videos:
            return "Nothing found."

        source = result.videos[0].to_source()

    connection = voice.get_connection(guild_id=interaction.guild_id)
    if not connection:
        connection = await voice.connect(interaction.guild_id, state.channel_id)

    await connection.player.add_queue(source)
    return f"Added **{source.name or query}** to the queue."


async def pause(interaction: hikari.CommandInteraction) -> str:
    connection = voice.get_connection(guild_id=interaction.guild_id)
    if not connection:
        return "Nothing is playing."

    player = connection.player
    if player.state is hikariwave.AudioPlaybackState.PAUSED:
        return "Resumed." if await player.resume() else "Nothing is paused."

    return "Paused." if await player.pause() else "Nothing is playing."


async def skip(interaction: hikari.CommandInteraction) -> str:
    connection = voice.get_connection(guild_id=interaction.guild_id)
    return "Skipped." if connection and await connection.player.next() else "Nothing is playing."


async def leave(interaction: hikari.CommandInteraction) -> str:
    connection = voice.get_connection(guild_id=interaction.guild_id)
    if not connection:
        return "I'm not in a voice channel."

    await connection.disconnect()
    return "Goodbye!"


COMMANDS = {
    "play": ("Play a song from YouTube", play),
    "pause": ("Pause or resume the music", pause),
    "skip": ("Skip the current song", skip),
    "leave": ("Stop the music and leave", leave),
}


@bot.listen()
async def on_started(_: hikari.StartedEvent) -> None:
    commands = [bot.rest.slash_command_builder(name, description) for name, (description, _) in COMMANDS.items()]
    commands[0].add_option(hikari.CommandOption(
        type=hikari.OptionType.STRING, name="song", description="A link, or what to search for", is_required=True,
    ))

    await bot.rest.set_application_commands(bot.get_me().id, commands)


@bot.listen()
async def on_command(event: hikari.InteractionCreateEvent) -> None:
    interaction = event.interaction
    if not isinstance(interaction, hikari.CommandInteraction) or not interaction.guild_id:
        return

    # Looking up a video can take longer than the 3 seconds that Discord allows
    await interaction.create_initial_response(hikari.ResponseType.DEFERRED_MESSAGE_CREATE)
    _, action = COMMANDS[interaction.command_name]

    try:
        reply = await action(interaction)
    except hikariwave.WaveError as e:
        reply = f"That didn't work: {e}"

    await interaction.edit_initial_response(reply)


@bot.listen()
async def on_leave(event: hikariwave.MemberLeaveEvent | hikariwave.MemberMoveEvent) -> None:
    connection = event.get_connection()

    if connection and not connection.members:
        await connection.disconnect()


@bot.listen()
async def on_error(event: hikariwave.AudioErrorEvent) -> None:
    print(f"Couldn't play {event.audio.name}: {event.error}")


bot.run()
```

## What to add next

Everything below is on [`AudioPlayer`](../api/audio/player.md), which each connection has as `connection.player`.

| To | Use |
|----|-----|
| Show what's playing | `player.current.name`, `player.elapsed`, and `player.remaining` |
| Show the queue | `player.queue` |
| Repeat a song or the queue | `player.set_loop(hikariwave.LoopMode.CURRENT)` or `QUEUE` |
| Change the volume | `player.set_volume(0.5)` or `player.set_volume("-6dB")` |
| Jump to a position | `await player.seek(90)` |
| Go back | `await player.previous()` |
| Play something next | `await player.add_queue(source, index=0)` |
| Change the order | `await player.shuffle()`, `move_queue()`, `remove_queue()`, and `skip_to()` |
| Add a whole playlist | `await YouTube.queue_from_playlist(player, url)` |

Methods with `await` return a [`Result`](../api/internal/result.md), which is falsy when they couldn't do anything. Its `reason` says why:

```python
result = await player.next()

if not result and result.reason is hikariwave.ResultReason.NO_TRACK:
    print("Nothing is playing")
```

## Playing one sound

For a sound effect or announcement, wait until it ends before leaving:

```python
connection = await voice.connect(guild_id, channel_id)
await connection.player.play(hikariwave.FileAudioSource("hello.mp3"))
await connection.player.wait()
await connection.disconnect()
```

## Sound effects

`play_sfx()` plays over the current audio, without touching the queue:

```python
ding = hikariwave.FileAudioSource("ding.wav", volume=0.5)
await player.play_sfx(ding, hikariwave.Effect.SOFTEN)
```

| Effect | The current audio |
|--------|-------------------|
| `NONE` | Keeps playing at the same volume |
| `SOFTEN` | Gets quieter until the sound effect ends, which is the default |
| `INTERRUPT` | Waits, then continues from the same position |

Only one sound effect plays at a time, so a new one replaces the last. It also plays while the player is paused, or when nothing else is playing.

## Stage channels

Bots join the audience of a Stage channel, where nobody can hear them. Become a speaker first:

```python
connection = await voice.connect(guild_id, stage_id)

if connection.is_suppressed:
    await connection.become_speaker()
```

This needs the `Mute Members` permission. Without it, `request_to_speak()` raises the bot's hand instead.
