"""
### hikari-wave: `0.7.0a1`\n
A lightweight, native voice implementation for `hikari`-based Discord bots.

**Documentation:** https://hikari-wave.wildevstudios.net/en/0.7.0a1\n
**GitHub:** https://github.com/WilDev-Studios/hikari-wave
"""

__version__ = "0.7.0a1"
__all__ = (
    "AudioBeginEvent",
    "AudioElapsedEvent",
    "AudioEndEvent",
    "AudioErrorEvent",
    "AudioEvent",
    "AudioInput",
    "AudioMediaEvent",
    "AudioMetadataEvent",
    "AudioOrigin",
    "AudioPlaybackState",
    "AudioPlayer",
    "AudioSource",
    "BotEvent",
    "BotJoinEvent",
    "BotLeaveEvent",
    "BotMoveEvent",
    "BufferAudioSource",
    "BufferConfig",
    "BufferMode",
    "ClientError",
    "Config",
    "EncoderConfig",
    "FileAudioSource",
    "GatewayError",
    "MemberDeafEvent",
    "MemberEvent",
    "MemberJoinEvent",
    "MemberLeaveEvent",
    "MemberMoveEvent",
    "MemberMuteEvent",
    "MemberSpeechEvent",
    "MemberStartSpeakingEvent",
    "MemberStopSpeakingEvent",
    "QueuedAudio",
    "Result",
    "ResultReason",
    "ServerError",
    "URLAudioSource",
    "VoiceClient",
    "VoiceConnection",
    "VoiceEvent",
    "VoiceReconnectEvent",
    "VoiceWarningEvent",
    "VoiceWarningType",
    "YouTubeAudioSource",
    "WaveError",
    "WaveEvent",
)

from hikariwave.audio import (
    AudioInput,
    AudioPlaybackState,
    AudioPlayer,
    AudioSource,
    BufferAudioSource,
    FileAudioSource,
    QueuedAudio,
    URLAudioSource,
    YouTubeAudioSource,
)
from hikariwave.client import VoiceClient
from hikariwave.config import (
    BufferConfig,
    BufferMode,
    Config,
    EncoderConfig,
)
from hikariwave.connection import VoiceConnection
from hikariwave.event import (
    AudioBeginEvent,
    AudioElapsedEvent,
    AudioEndEvent,
    AudioErrorEvent,
    AudioEvent,
    AudioMediaEvent,
    AudioMetadataEvent,
    AudioOrigin,
    BotEvent,
    BotJoinEvent,
    BotLeaveEvent,
    BotMoveEvent,
    MemberDeafEvent,
    MemberEvent,
    MemberJoinEvent,
    MemberLeaveEvent,
    MemberMoveEvent,
    MemberMuteEvent,
    MemberSpeechEvent,
    MemberStartSpeakingEvent,
    MemberStopSpeakingEvent,
    VoiceEvent,
    VoiceReconnectEvent,
    VoiceWarningEvent,
    VoiceWarningType,
    WaveEvent,
)
from hikariwave.internal import (
    ClientError,
    GatewayError,
    Result,
    ResultReason,
    ServerError,
    WaveError,
)
