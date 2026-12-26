# Events

Listen to these like any other `hikari` event:

```python
@bot.listen()
async def on_begin(event: hikariwave.AudioBeginEvent) -> None:
    print(f"Now playing {event.audio.name}")
```

Every event has a `guild_id`, a `channel_id`, and `get_connection()`, which returns the bot's connection in that server, or `None` if there isn't one.

## Audio

These also have the source as `event.audio`.

| Event | When | Also has |
|-------|------|----------|
| `AudioBeginEvent` | Audio starts playing | `origin` |
| `AudioElapsedEvent` | Every second of audio | `hours`, `minutes`, and `seconds` |
| `AudioEndEvent` | Audio stops playing | `reason`, like `AudioEndReason.SKIPPED` |
| `AudioErrorEvent` | Audio couldn't be played and was skipped | `error` and `origin` |
| `AudioMetadataEvent` | The title and other details of a YouTube video were found | |
| `AudioMediaEvent` | The media link of a YouTube video was found | |

`hours`, `minutes`, and `seconds` each count the whole time: after 90 seconds, `minutes` is `1` and `seconds` is `90`.

## Members

These also have the member as `event.member`. They're sent for every voice channel in every server, even without a connection.

| Event | When | Also has |
|-------|------|----------|
| `MemberJoinEvent` | A member joins a voice channel | |
| `MemberLeaveEvent` | A member leaves a voice channel | |
| `MemberMoveEvent` | A member changes channels | `old_channel_id` |
| `MemberMuteEvent` | A member is muted or unmuted | `is_mute` |
| `MemberDeafEvent` | A member is deafened or undeafened | `is_deaf` |

These are only sent for the bot's own channel, and only if the bot isn't deafened. `connect()` deafens it by default, unless you pass `deaf=False` or set `record`:

| Event | When | Also has |
|-------|------|----------|
| `MemberStartSpeakingEvent` | A member starts speaking | |
| `MemberStopSpeakingEvent` | A member stops speaking | |
| `MemberSpeechEvent` | A member finished speaking. Needs [`record`](recording.md) | `ogg`, `opus`, `duration`, and `to_source()` |

## Bot and connection

| Event | When | Also has |
|-------|------|----------|
| `BotJoinEvent` | The bot joined a voice channel | `is_mute` and `is_deaf` |
| `BotLeaveEvent` | The bot left, was kicked, or lost its connection | |
| `BotMoveEvent` | The bot was moved to another channel | `old_channel_id` |
| `VoiceReconnectEvent` | A lost connection was restored | |
| `VoiceWarningEvent` | Many packets are lost or late | `type` and `details` |
