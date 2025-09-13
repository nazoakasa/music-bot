import discord
from discord.ext import commands
import asyncio
import yt_dlp
import spotipy
from spotipy.oauth2 import SpotifyClientCredentials
import json
import os
from collections import deque
import re
import aiohttp
from dotenv import load_dotenv
import logging

# 環境変数を読み込み
load_dotenv()

# ログ設定
logging.basicConfig(level=logging.INFO)

# 設定ファイル
CONFIG = {
    "DISCORD_TOKEN": os.getenv("DISCORD_TOKEN"),
    "SPOTIFY_CLIENT_ID": os.getenv("SPOTIFY_CLIENT_ID"),
    "SPOTIFY_CLIENT_SECRET": os.getenv("SPOTIFY_CLIENT_SECRET"),
    "PREFIX": os.getenv("PREFIX", "!"),
    "MAX_VOLUME": int(os.getenv("MAX_VOLUME", "100")),
    "MAX_QUEUE_SIZE": int(os.getenv("MAX_QUEUE_SIZE", "100")),
    "DEFAULT_VOLUME": int(os.getenv("DEFAULT_VOLUME", "50"))
}

# YouTube-DLP設定
YTDL_FORMAT_OPTIONS = {
    'format': 'bestaudio/best',
    'outtmpl': '%(extractor)s-%(id)s-%(title)s.%(ext)s',
    'restrictfilenames': True,
    'noplaylist': True,
    'nocheckcertificate': True,
    'ignoreerrors': False,
    'logtostderr': False,
    'quiet': True,
    'no_warnings': True,
    'default_search': 'auto',
    'source_address': '0.0.0.0',
}

FFMPEG_OPTIONS = {
    'before_options': '-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5',
    'options': '-vn',
}

ytdl = yt_dlp.YoutubeDL(YTDL_FORMAT_OPTIONS)

class YTDLSource(discord.PCMVolumeTransformer):
    def __init__(self, source, *, data, volume=0.5):
        super().__init__(source, volume)
        self.data = data
        self.title = data.get('title')
        self.url = data.get('url')
        self.duration = data.get('duration')
        self.thumbnail = data.get('thumbnail')
        self.uploader = data.get('uploader')

    @classmethod
    async def from_url(cls, url, *, loop=None, stream=False):
        loop = loop or asyncio.get_event_loop()
        data = await loop.run_in_executor(None, lambda: ytdl.extract_info(url, download=not stream))
        
        if 'entries' in data:
            data = data['entries'][0]
        
        filename = data['url'] if stream else ytdl.prepare_filename(data)
        return cls(discord.FFmpegPCMAudio(filename, **FFMPEG_OPTIONS), data=data)

class Song:
    def __init__(self, title, url, duration=None, thumbnail=None, uploader=None, requester=None):
        self.title = title
        self.url = url
        self.duration = duration
        self.thumbnail = thumbnail
        self.uploader = uploader
        self.requester = requester

    def __str__(self):
        return f"{self.title} - {self.uploader}"

class MusicPlayer:
    def __init__(self, ctx):
        # Interaction と Context 両方に対応
        self.bot = getattr(ctx, 'client', getattr(ctx, 'bot', None))
        self._guild = ctx.guild
        # Interaction の場合は channel、Context の場合も channel
        self._channel = ctx.channel
        self._cog = getattr(ctx, 'cog', None)

        self.queue = deque()
        self.next = asyncio.Event()
        self.current = None
        self.volume = CONFIG["DEFAULT_VOLUME"] / 100
        self.loop_song = False
        self.loop_queue = False

        self.bot.loop.create_task(self.player_loop())

    async def player_loop(self):
        await self.bot.wait_until_ready()

        while not self.bot.is_closed():
            self.next.clear()

            if not self.queue and not self.current:
                await asyncio.sleep(1)
                continue

            if not self.current and self.queue:
                self.current = self.queue.popleft()

            if self.current:
                try:
                    source = await YTDLSource.from_url(self.current.url, loop=self.bot.loop, stream=True)
                    source.volume = self.volume
                    
                    voice_client = self._guild.voice_client
                    if voice_client:
                        voice_client.play(source, after=lambda _: self.bot.loop.call_soon_threadsafe(self.next.set))
                        
                        embed = discord.Embed(
                            title="🎵 再生中",
                            description=f"**{self.current.title}**",
                            color=discord.Color.green()
                        )
                        if self.current.thumbnail:
                            embed.set_thumbnail(url=self.current.thumbnail)
                        embed.add_field(name="アップロード者", value=self.current.uploader or "不明", inline=True)
                        embed.add_field(name="リクエスト者", value=self.current.requester.mention if self.current.requester else "不明", inline=True)
                        if self.current.duration:
                            minutes, seconds = divmod(self.current.duration, 60)
                            embed.add_field(name="時間", value=f"{int(minutes):02d}:{int(seconds):02d}", inline=True)
                        
                        await self._channel.send(embed=embed)
                        
                        await self.next.wait()
                        
                        if self.loop_song and self.current:
                            continue
                        elif self.loop_queue and self.current:
                            self.queue.append(self.current)
                        
                        self.current = None
                        
                except Exception as e:
                    embed = discord.Embed(
                        title="❌ エラー",
                        description=f"再生中にエラーが発生しました: {str(e)}",
                        color=discord.Color.red()
                    )
                    await self._channel.send(embed=embed)
                    self.current = None

class MusicBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.voice_states = True
        
        super().__init__(
            command_prefix=CONFIG["PREFIX"],
            intents=intents,
            help_command=None
        )
        
        self.players = {}
        
        # Spotify API設定
        try:
            client_credentials_manager = SpotifyClientCredentials(
                client_id=CONFIG["SPOTIFY_CLIENT_ID"],
                client_secret=CONFIG["SPOTIFY_CLIENT_SECRET"]
            )
            self.spotify = spotipy.Spotify(client_credentials_manager=client_credentials_manager)
        except:
            self.spotify = None
            print("Spotify APIの設定に失敗しました。Spotify機能は無効になります。")

    async def setup_hook(self):
        await self.add_cog(Music(self))
        await self.tree.sync()
        print("スラッシュコマンドが同期されました")

    def get_player(self, ctx):
        try:
            player = self.players[ctx.guild.id]
        except KeyError:
            player = MusicPlayer(ctx)
            self.players[ctx.guild.id] = player
        
        return player

class SearchView(discord.ui.View):
    def __init__(self, entries, user, bot):
        super().__init__(timeout=60.0)
        self.entries = entries
        self.user = user
        self.bot = bot
        
        # 選択肢を動的に生成
        for i in range(min(len(entries), 5)):
            button = discord.ui.Button(
                label=str(i+1),
                style=discord.ButtonStyle.primary,
                custom_id=f"select_{i}"
            )
            button.callback = self.create_callback(i)
            self.add_item(button)
        
        # キャンセルボタン
        cancel_button = discord.ui.Button(
            label="キャンセル",
            style=discord.ButtonStyle.secondary,
            custom_id="cancel"
        )
        cancel_button.callback = self.cancel_callback
        self.add_item(cancel_button)
    
    def create_callback(self, index):
        async def callback(interaction):
            if interaction.user != self.user:
                await interaction.response.send_message("この検索は他のユーザーのものです。", ephemeral=True)
                return
            
            entry = self.entries[index]
            song = Song(
                title=entry.get('title'),
                url=entry.get('webpage_url'),
                duration=entry.get('duration'),
                thumbnail=entry.get('thumbnail'),
                uploader=entry.get('uploader'),
                requester=interaction.user
            )
            
            # プレイヤーに追加
            player = self.bot.get_player(interaction)
            player.queue.append(song)
            
            embed = discord.Embed(
                title="✅ 追加完了",
                description=f"**{song.title}**をキューに追加しました。",
                color=discord.Color.green()
            )
            if song.thumbnail:
                embed.set_thumbnail(url=song.thumbnail)
            
            await interaction.response.edit_message(embed=embed, view=None)
        
        return callback
    
    async def cancel_callback(self, interaction):
        if interaction.user != self.user:
            await interaction.response.send_message("この検索は他のユーザーのものです。", ephemeral=True)
            return
        
        embed = discord.Embed(
            title="❌ キャンセル",
            description="検索がキャンセルされました。",
            color=discord.Color.red()
        )
        await interaction.response.edit_message(embed=embed, view=None)
    
    async def on_timeout(self):
        for item in self.children:
            item.disabled = True

class Music(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def search_youtube(self, query):
        """YouTube検索"""
        try:
            data = ytdl.extract_info(f"ytsearch:{query}", download=False)
            if 'entries' in data and len(data['entries']) > 0:
                entry = data['entries'][0]
                return Song(
                    title=entry.get('title'),
                    url=entry.get('webpage_url'),
                    duration=entry.get('duration'),
                    thumbnail=entry.get('thumbnail'),
                    uploader=entry.get('uploader')
                )
        except Exception as e:
            print(f"YouTube検索エラー: {e}")
        return None

    async def search_spotify(self, query):
        """Spotify検索（YouTube経由で再生）"""
        if not self.bot.spotify:
            return None
        
        try:
            # Spotify URLの場合
            if 'spotify.com' in query:
                if 'track/' in query:
                    track_id = query.split('track/')[-1].split('?')[0]
                    track = self.bot.spotify.track(track_id)
                    search_query = f"{track['artists'][0]['name']} {track['name']}"
                    return await self.search_youtube(search_query)
                elif 'playlist/' in query:
                    playlist_id = query.split('playlist/')[-1].split('?')[0]
                    playlist = self.bot.spotify.playlist(playlist_id)
                    songs = []
                    for item in playlist['tracks']['items'][:50]:  # 最大50曲
                        track = item['track']
                        search_query = f"{track['artists'][0]['name']} {track['name']}"
                        song = await self.search_youtube(search_query)
                        if song:
                            songs.append(song)
                    return songs
            else:
                # テキスト検索
                results = self.bot.spotify.search(q=query, type='track', limit=1)
                if results['tracks']['items']:
                    track = results['tracks']['items'][0]
                    search_query = f"{track['artists'][0]['name']} {track['name']}"
                    return await self.search_youtube(search_query)
        except Exception as e:
            print(f"Spotify検索エラー: {e}")
        return None

    @discord.app_commands.command(name="join", description="ボイスチャンネルに参加します")
    async def join(self, interaction: discord.Interaction):
        """ボイスチャンネルに参加"""
        if not interaction.user.voice:
            embed = discord.Embed(
                title="❌ エラー",
                description="先にボイスチャンネルに参加してください。",
                color=discord.Color.red()
            )
            await interaction.response.send_message(embed=embed)
            return

        channel = interaction.user.voice.channel
        
        if interaction.guild.voice_client:
            await interaction.guild.voice_client.move_to(channel)
        else:
            await channel.connect()

        embed = discord.Embed(
            title="✅ 参加完了",
            description=f"{channel.name}に参加しました。",
            color=discord.Color.green()
        )
        await interaction.response.send_message(embed=embed)

    @discord.app_commands.command(name="leave", description="ボイスチャンネルから退出します")
    async def leave(self, interaction: discord.Interaction):
        """ボイスチャンネルから退出"""
        voice_client = interaction.guild.voice_client
        
        if not voice_client:
            embed = discord.Embed(
                title="❌ エラー",
                description="ボイスチャンネルに参加していません。",
                color=discord.Color.red()
            )
            await interaction.response.send_message(embed=embed)
            return

        if interaction.guild.id in self.bot.players:
            del self.bot.players[interaction.guild.id]
        
        await voice_client.disconnect()
        
        embed = discord.Embed(
            title="✅ 退出完了",
            description="ボイスチャンネルから退出しました。",
            color=discord.Color.green()
        )
        await interaction.response.send_message(embed=embed)

    @discord.app_commands.command(name="play", description="音楽を再生します")
    @discord.app_commands.describe(query="YouTubeのURL、Spotify URL、または検索キーワード")
    async def play(self, interaction: discord.Interaction, query: str):
        """音楽を再生"""
        await interaction.response.defer()
        
        if not interaction.user.voice:
            embed = discord.Embed(
                title="❌ エラー",
                description="先にボイスチャンネルに参加してください。",
                color=discord.Color.red()
            )
            await interaction.followup.send(embed=embed)
            return

        if not interaction.guild.voice_client:
            channel = interaction.user.voice.channel
            await channel.connect()

        player = self.bot.get_player(interaction)
        
        # キューサイズ制限チェック
        if len(player.queue) >= CONFIG["MAX_QUEUE_SIZE"]:
            embed = discord.Embed(
                title="❌ エラー",
                description=f"キューが満杯です（最大{CONFIG['MAX_QUEUE_SIZE']}曲）。",
                color=discord.Color.red()
            )
            await interaction.followup.send(embed=embed)
            return
        
        # URL判定と検索
        if 'youtube.com' in query or 'youtu.be' in query:
            # YouTube URL
            try:
                data = ytdl.extract_info(query, download=False)
                if 'entries' in data:  # プレイリスト
                    songs_added = 0
                    for entry in data['entries'][:50]:  # 最大50曲
                        song = Song(
                            title=entry.get('title'),
                            url=entry.get('webpage_url'),
                            duration=entry.get('duration'),
                            thumbnail=entry.get('thumbnail'),
                            uploader=entry.get('uploader'),
                            requester=interaction.user
                        )
                        player.queue.append(song)
                        songs_added += 1
                    
                    embed = discord.Embed(
                        title="✅ プレイリスト追加",
                        description=f"{songs_added}曲をキューに追加しました。",
                        color=discord.Color.green()
                    )
                else:  # 単体の動画
                    song = Song(
                        title=data.get('title'),
                        url=data.get('webpage_url'),
                        duration=data.get('duration'),
                        thumbnail=data.get('thumbnail'),
                        uploader=data.get('uploader'),
                        requester=interaction.user
                    )
                    player.queue.append(song)
                    
                    embed = discord.Embed(
                        title="✅ 追加完了",
                        description=f"**{song.title}**をキューに追加しました。",
                        color=discord.Color.green()
                    )
                    if song.thumbnail:
                        embed.set_thumbnail(url=song.thumbnail)
            except Exception as e:
                embed = discord.Embed(
                    title="❌ エラー",
                    description=f"動画の読み込みに失敗しました: {str(e)}",
                    color=discord.Color.red()
                )
        elif 'spotify.com' in query:
            # Spotify URL
            result = await self.search_spotify(query)
            if isinstance(result, list):  # プレイリスト
                for song in result:
                    song.requester = interaction.user
                    player.queue.append(song)
                embed = discord.Embed(
                    title="✅ Spotifyプレイリスト追加",
                    description=f"{len(result)}曲をキューに追加しました。",
                    color=discord.Color.green()
                )
            elif result:  # 単体の曲
                result.requester = interaction.user
                player.queue.append(result)
                embed = discord.Embed(
                    title="✅ Spotify楽曲追加",
                    description=f"**{result.title}**をキューに追加しました。",
                    color=discord.Color.green()
                )
            else:
                embed = discord.Embed(
                    title="❌ エラー",
                    description="Spotify楽曲の読み込みに失敗しました。",
                    color=discord.Color.red()
                )
        else:
            # テキスト検索 (YouTube優先、Spotify補完)
            song = await self.search_youtube(query)
            if not song and self.bot.spotify:
                song = await self.search_spotify(query)
            
            if song:
                song.requester = interaction.user
                player.queue.append(song)
                embed = discord.Embed(
                    title="✅ 追加完了",
                    description=f"**{song.title}**をキューに追加しました。",
                    color=discord.Color.green()
                )
                if song.thumbnail:
                    embed.set_thumbnail(url=song.thumbnail)
            else:
                embed = discord.Embed(
                    title="❌ エラー",
                    description="楽曲が見つかりませんでした。",
                    color=discord.Color.red()
                )

        await interaction.followup.send(embed=embed)

    @discord.app_commands.command(name="pause", description="再生を一時停止します")
    async def pause(self, interaction: discord.Interaction):
        """再生を一時停止"""
        voice_client = interaction.guild.voice_client
        
        if voice_client and voice_client.is_playing():
            voice_client.pause()
            embed = discord.Embed(
                title="⏸️ 一時停止",
                description="再生を一時停止しました。",
                color=discord.Color.yellow()
            )
        else:
            embed = discord.Embed(
                title="❌ エラー",
                description="現在音楽を再生していません。",
                color=discord.Color.red()
            )
        
        await interaction.response.send_message(embed=embed)

    @discord.app_commands.command(name="resume", description="再生を再開します")
    async def resume(self, interaction: discord.Interaction):
        """再生を再開"""
        voice_client = interaction.guild.voice_client
        
        if voice_client and voice_client.is_paused():
            voice_client.resume()
            embed = discord.Embed(
                title="▶️ 再開",
                description="再生を再開しました。",
                color=discord.Color.green()
            )
        else:
            embed = discord.Embed(
                title="❌ エラー",
                description="一時停止されていません。",
                color=discord.Color.red()
            )
        
        await interaction.response.send_message(embed=embed)

    @discord.app_commands.command(name="skip", description="現在の曲をスキップします")
    async def skip(self, interaction: discord.Interaction):
        """曲をスキップ"""
        voice_client = interaction.guild.voice_client
        
        if voice_client and voice_client.is_playing():
            voice_client.stop()
            embed = discord.Embed(
                title="⏭️ スキップ",
                description="曲をスキップしました。",
                color=discord.Color.blue()
            )
        else:
            embed = discord.Embed(
                title="❌ エラー",
                description="現在音楽を再生していません。",
                color=discord.Color.red()
            )
        
        await interaction.response.send_message(embed=embed)

    @discord.app_commands.command(name="stop", description="再生を停止してキューを削除します")
    async def stop(self, interaction: discord.Interaction):
        """再生を停止"""
        voice_client = interaction.guild.voice_client
        player = self.bot.get_player(interaction)
        
        if voice_client:
            voice_client.stop()
            player.queue.clear()
            player.current = None
            embed = discord.Embed(
                title="⏹️ 停止",
                description="再生を停止してキューをクリアしました。",
                color=discord.Color.red()
            )
        else:
            embed = discord.Embed(
                title="❌ エラー",
                description="現在音楽を再生していません。",
                color=discord.Color.red()
            )
        
        await interaction.response.send_message(embed=embed)

    @discord.app_commands.command(name="queue", description="現在のキューを表示します")
    async def queue(self, interaction: discord.Interaction):
        """キューを表示"""
        player = self.bot.get_player(interaction)
        
        if not player.queue and not player.current:
            embed = discord.Embed(
                title="📃 キュー",
                description="キューは空です。",
                color=discord.Color.blue()
            )
            await interaction.response.send_message(embed=embed)
            return
        
        embed = discord.Embed(
            title="📃 現在のキュー",
            color=discord.Color.blue()
        )
        
        if player.current:
            embed.add_field(
                name="🎵 再生中",
                value=f"**{player.current.title}**",
                inline=False
            )
        
        if player.queue:
            queue_text = ""
            for i, song in enumerate(list(player.queue)[:10], 1):
                queue_text += f"{i}. **{song.title}**\n"
            
            if len(player.queue) > 10:
                queue_text += f"\n...他{len(player.queue)-10}曲"
            
            embed.add_field(
                name="⏯️ 待機中",
                value=queue_text,
                inline=False
            )
        
        await interaction.response.send_message(embed=embed)

    @discord.app_commands.command(name="volume", description="音量を設定します")
    @discord.app_commands.describe(volume="音量 (0-100)")
    async def volume(self, interaction: discord.Interaction, volume: int):
        """音量を設定"""
        max_vol = CONFIG["MAX_VOLUME"]
        if not 0 <= volume <= max_vol:
            embed = discord.Embed(
                title="❌ エラー",
                description=f"音量は0から{max_vol}の間で設定してください。",
                color=discord.Color.red()
            )
            await interaction.response.send_message(embed=embed)
            return
        
        voice_client = interaction.guild.voice_client
        player = self.bot.get_player(interaction)
        
        player.volume = volume / 100
        
        if voice_client and hasattr(voice_client.source, 'volume'):
            voice_client.source.volume = player.volume
        
        # 音量に応じた絵文字
        if volume == 0:
            emoji = "🔇"
        elif volume <= 30:
            emoji = "🔈"
        elif volume <= 70:
            emoji = "🔉"
        else:
            emoji = "🔊"
        
        embed = discord.Embed(
            title=f"{emoji} 音量設定",
            description=f"音量を{volume}%に設定しました。",
            color=discord.Color.green()
        )
        await interaction.response.send_message(embed=embed)

    @discord.app_commands.command(name="loop", description="ループモードを切り替えます")
    async def loop_command(self, interaction: discord.Interaction):
        """ループモードを設定"""
        player = self.bot.get_player(interaction)
        
        # サイクル: オフ → 単曲 → キュー → オフ
        if not player.loop_song and not player.loop_queue:
            player.loop_song = True
            player.loop_queue = False
            status = "単曲リピート"
            emoji = "🔂"
        elif player.loop_song and not player.loop_queue:
            player.loop_song = False
            player.loop_queue = True
            status = "キューリピート"
            emoji = "🔁"
        else:
            player.loop_song = False
            player.loop_queue = False
            status = "オフ"
            emoji = "▶️"
        
        embed = discord.Embed(
            title=f"{emoji} ループ設定",
            description=f"ループモードを**{status}**に設定しました。",
            color=discord.Color.blue()
        )
        await interaction.response.send_message(embed=embed)

    @discord.app_commands.command(name="shuffle", description="キューをシャッフルします")
    async def shuffle(self, interaction: discord.Interaction):
        """キューをシャッフル"""
        import random
        
        player = self.bot.get_player(interaction)
        
        if not player.queue:
            embed = discord.Embed(
                title="❌ エラー",
                description="キューが空です。",
                color=discord.Color.red()
            )
            await interaction.response.send_message(embed=embed)
            return
        
        queue_list = list(player.queue)
        random.shuffle(queue_list)
        player.queue = deque(queue_list)
        
        embed = discord.Embed(
            title="🔀 シャッフル",
            description="キューをシャッフルしました。",
            color=discord.Color.green()
        )
        await interaction.response.send_message(embed=embed)

    @discord.app_commands.command(name="nowplaying", description="現在再生中の曲を表示します")
    async def nowplaying(self, interaction: discord.Interaction):
        """現在再生中の曲を表示"""
        player = self.bot.get_player(interaction)
        
        if not player.current:
            embed = discord.Embed(
                title="❌ エラー",
                description="現在音楽を再生していません。",
                color=discord.Color.red()
            )
            await interaction.response.send_message(embed=embed)
            return
        
        embed = discord.Embed(
            title="🎵 現在再生中",
            description=f"**{player.current.title}**",
            color=discord.Color.green()
        )
        
        if player.current.thumbnail:
            embed.set_thumbnail(url=player.current.thumbnail)
        
        embed.add_field(name="アップロード者", value=player.current.uploader or "不明", inline=True)
        embed.add_field(name="リクエスト者", value=player.current.requester.mention if player.current.requester else "不明", inline=True)
        embed.add_field(name="音量", value=f"{int(player.volume * 100)}%", inline=True)
        
        if player.current.duration:
            minutes, seconds = divmod(player.current.duration, 60)
            embed.add_field(name="時間", value=f"{int(minutes):02d}:{int(seconds):02d}", inline=True)
        
        loop_status = "オフ"
        if player.loop_song:
            loop_status = "単曲リピート"
        elif player.loop_queue:
            loop_status = "キューリピート"
        embed.add_field(name="ループ", value=loop_status, inline=True)
        embed.add_field(name="キュー", value=f"{len(player.queue)}曲", inline=True)
        
        await interaction.response.send_message(embed=embed)

    @discord.app_commands.command(name="clear", description="キューをクリアします")
    async def clear(self, interaction: discord.Interaction):
        """キューをクリア"""
        player = self.bot.get_player(interaction)
        
        if not player.queue:
            embed = discord.Embed(
                title="❌ エラー",
                description="キューは既に空です。",
                color=discord.Color.red()
            )
        else:
            queue_size = len(player.queue)
            player.queue.clear()
            embed = discord.Embed(
                title="🗑️ クリア完了",
                description=f"{queue_size}曲をキューから削除しました。",
                color=discord.Color.green()
            )
        
        await interaction.response.send_message(embed=embed)

    @discord.app_commands.command(name="remove", description="キューから指定の曲を削除します")
    @discord.app_commands.describe(position="削除する曲の位置 (1から開始)")
    async def remove(self, interaction: discord.Interaction, position: int):
        """キューから曲を削除"""
        player = self.bot.get_player(interaction)
        
        if not player.queue:
            embed = discord.Embed(
                title="❌ エラー",
                description="キューが空です。",
                color=discord.Color.red()
            )
            await interaction.response.send_message(embed=embed)
            return
        
        if not 1 <= position <= len(player.queue):
            embed = discord.Embed(
                title="❌ エラー",
                description=f"位置は1から{len(player.queue)}の間で指定してください。",
                color=discord.Color.red()
            )
            await interaction.response.send_message(embed=embed)
            return
        
        queue_list = list(player.queue)
        removed_song = queue_list.pop(position - 1)
        player.queue = deque(queue_list)
        
        embed = discord.Embed(
            title="🗑️ 削除完了",
            description=f"**{removed_song.title}**をキューから削除しました。",
            color=discord.Color.green()
        )
        await interaction.response.send_message(embed=embed)

    @discord.app_commands.command(name="move", description="キュー内の曲の順序を変更します")
    @discord.app_commands.describe(
        from_pos="移動元の位置", 
        to_pos="移動先の位置"
    )
    async def move(self, interaction: discord.Interaction, from_pos: int, to_pos: int):
        """キュー内の曲を移動"""
        player = self.bot.get_player(interaction)
        
        if not player.queue:
            embed = discord.Embed(
                title="❌ エラー",
                description="キューが空です。",
                color=discord.Color.red()
            )
            await interaction.response.send_message(embed=embed)
            return
        
        queue_length = len(player.queue)
        if not (1 <= from_pos <= queue_length and 1 <= to_pos <= queue_length):
            embed = discord.Embed(
                title="❌ エラー",
                description=f"位置は1から{queue_length}の間で指定してください。",
                color=discord.Color.red()
            )
            await interaction.response.send_message(embed=embed)
            return
        
        queue_list = list(player.queue)
        song = queue_list.pop(from_pos - 1)
        queue_list.insert(to_pos - 1, song)
        player.queue = deque(queue_list)
        
        embed = discord.Embed(
            title="↔️ 移動完了",
            description=f"**{song.title}**を{from_pos}番目から{to_pos}番目に移動しました。",
            color=discord.Color.green()
        )
        await interaction.response.send_message(embed=embed)

    @discord.app_commands.command(name="search", description="楽曲を検索して選択します")
    @discord.app_commands.describe(query="検索キーワード")
    async def search(self, interaction: discord.Interaction, query: str):
        """楽曲を検索"""
        await interaction.response.defer()
        
        try:
            # YouTube検索（複数結果）
            search_results = ytdl.extract_info(f"ytsearch10:{query}", download=False)
            if not search_results or 'entries' not in search_results:
                embed = discord.Embed(
                    title="❌ エラー",
                    description="検索結果が見つかりませんでした。",
                    color=discord.Color.red()
                )
                await interaction.followup.send(embed=embed)
                return
            
            # 検索結果を表示
            entries = search_results['entries'][:5]  # 最大5件
            embed = discord.Embed(
                title="🔍 検索結果",
                description="番号を選択して楽曲を追加してください。",
                color=discord.Color.blue()
            )
            
            for i, entry in enumerate(entries, 1):
                duration = entry.get('duration')
                duration_str = f"{duration//60:02d}:{duration%60:02d}" if duration else "不明"
                embed.add_field(
                    name=f"{i}. {entry['title'][:50]}{'...' if len(entry['title']) > 50 else ''}",
                    value=f"**{entry.get('uploader', '不明')}** - {duration_str}",
                    inline=False
                )
            
            # 選択用のView
            view = SearchView(entries, interaction.user, self.bot)
            await interaction.followup.send(embed=embed, view=view)
            
        except Exception as e:
            embed = discord.Embed(
                title="❌ エラー",
                description=f"検索中にエラーが発生しました: {str(e)}",
                color=discord.Color.red()
            )
            await interaction.followup.send(embed=embed)

    @discord.app_commands.command(name="lyrics", description="現在再生中の楽曲の歌詞を検索します")
    async def lyrics(self, interaction: discord.Interaction):
        """歌詞を検索（簡易版）"""
        player = self.bot.get_player(interaction)
        
        if not player.current:
            embed = discord.Embed(
                title="❌ エラー",
                description="現在音楽を再生していません。",
                color=discord.Color.red()
            )
            await interaction.response.send_message(embed=embed)
            return
        
        embed = discord.Embed(
            title="🎤 歌詞検索",
            description=f"**{player.current.title}**",
            color=discord.Color.purple()
        )
        embed.add_field(
            name="検索してください",
            value=f"Google検索: [歌詞を検索](https://www.google.com/search?q={player.current.title.replace(' ', '+')}+歌詞)",
            inline=False
        )
        embed.set_footer(text="歌詞の表示機能は著作権の関係で提供していません。")
        
        await interaction.response.send_message(embed=embed)

# ボットの実行
if __name__ == "__main__":
    # 必要な環境変数チェック
    if not CONFIG["DISCORD_TOKEN"]:
        print("❌ エラー: DISCORD_TOKENが設定されていません。")
        print("📝 .envファイルを作成し、DISCORD_TOKEN=your_token_hereを追加してください。")
        exit(1)
    
    bot = MusicBot()
    
    @bot.event
    async def on_ready():
        print(f'✅ {bot.user}がログインしました!')
        print(f'🏰 ギルド数: {len(bot.guilds)}')
        print(f'👥 ユーザー数: {sum(guild.member_count for guild in bot.guilds)}')
        if bot.spotify:
            print("🎵 Spotify機能: 有効")
        else:
            print("⚠️  Spotify機能: 無効（APIキーが未設定）")
        print('-------------------')
    
    @bot.event
    async def on_voice_state_update(member, before, after):
        """ボイスチャンネルの状態変更を監視"""
        if member == bot.user:
            return
        
        voice_client = member.guild.voice_client
        if voice_client and voice_client.channel:
            # ボット以外のユーザーがいなくなったら退出
            members = [m for m in voice_client.channel.members if not m.bot]
            if not members:
                await asyncio.sleep(30)  # 30秒待機
                members = [m for m in voice_client.channel.members if not m.bot]
                if not members:  # まだ誰もいない場合
                    await voice_client.disconnect()
                    if member.guild.id in bot.players:
                        del bot.players[member.guild.id]
    
    @bot.event
    async def on_application_command_error(interaction, error):
        """スラッシュコマンドエラーハンドリング"""
        if isinstance(error, commands.CommandOnCooldown):
            embed = discord.Embed(
                title="⏱️ クールダウン中",
                description=f"{error.retry_after:.2f}秒後に再試行してください。",
                color=discord.Color.yellow()
            )
        else:
            embed = discord.Embed(
                title="❌ エラー",
                description="コマンドの実行中にエラーが発生しました。",
                color=discord.Color.red()
            )
            print(f"Command error: {error}")
        
        try:
            if interaction.response.is_done():
                await interaction.followup.send(embed=embed, ephemeral=True)
            else:
                await interaction.response.send_message(embed=embed, ephemeral=True)
        except:
            pass
    
    try:
        bot.run(CONFIG["DISCORD_TOKEN"])
    except discord.LoginFailure:
        print("❌ 無効なトークンです。DISCORD_TOKENを確認してください。")
    except Exception as e:
        print(f"❌ エラーが発生しました: {e}")