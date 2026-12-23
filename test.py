from __future__ import annotations

import os

from dotenv import load_dotenv
import hikari
import hikariwave as wave

load_dotenv()

TOKEN: str = os.environ["TOKEN"]


bot: hikari.GatewayBot = hikari.GatewayBot(TOKEN)
voice: wave.VoiceClient = wave.VoiceClient(bot, config=wave.Config(
    buffer=wave.BufferConfig(
        wave.BufferMode.DISK,
        duration=15,
    ),
))

@bot.listen()
async def voice_join(event: wave.MemberJoinEvent) -> None:
    connection: wave.VoiceConnection = await voice.connect(event.guild_id, event.channel_id)
    await connection.player.play(wave.YouTubeAudioSource("https://www.youtube.com/watch?v=y9ri8nydMMk"))

@bot.listen()
async def voice_leave(event: wave.MemberLeaveEvent) -> None:
    await voice.disconnect(guild_id=event.guild_id)

bot.run()
