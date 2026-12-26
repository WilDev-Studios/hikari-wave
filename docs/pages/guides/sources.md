# Audio Sources

| Source | Plays |
|--------|-------|
| `FileAudioSource("song.mp3")` | A file on your computer |
| `URLAudioSource("https://...")` | A link to a file, web radio, or livestream |
| `BufferAudioSource(data)` | Audio that you already have in memory |
| `YouTubeAudioSource("https://...")` | A YouTube video or livestream |

All of them take a `name`, `volume`, `bitrate`, and `channels`. The first three also take a `duration`, which `player.remaining` and `player.progress` need. YouTube finds it by itself, along with the `title`, `channel`, and `thumbnail`. To get those before the video plays, use `await source.resolve_metadata()`.

## Your own source

To play from somewhere else, like your own music server, inherit from `AudioSource` and override `resolve`. It returns an `AudioInput` with a link, a filepath, or the audio itself:

```python
import hikariwave


class LibraryAudioSource(hikariwave.AudioSource):
    """Plays songs from a private music server."""

    def __init__(self, song_id: int, **settings) -> None:
        super().__init__(**settings)
        self.song_id = song_id

    async def resolve(self, *, refresh: bool = False) -> hikariwave.AudioInput:
        token = await get_token(renew=refresh)

        return hikariwave.AudioInput(
            f"https://music.example.com/songs/{self.song_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
```

`resolve` is called right before the audio is needed, which can be up to 20 seconds before it plays. So it's the best place to look up links that expire.

`refresh` is `True` if the last link was refused, even partway through a song. Get a new one then, instead of returning the same again. The song continues where it stopped.

If there's nothing to play, raise a `hikariwave.SourceError` that says why. The audio is skipped, and your reason is in the console and in `AudioErrorEvent`.
