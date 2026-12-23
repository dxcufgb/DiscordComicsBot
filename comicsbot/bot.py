"""The Discord client: feed polling and delivery."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import datetime
from io import BytesIO
from pathlib import Path

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks

from . import announce
from .config import DEFAULT_INTERVAL, Config
from .feeds import FeedEntry, FeedError, fetch_feed, new_entries, new_session
from .storage import State

log = logging.getLogger(__name__)

CHRISTMAS_CARD = Path(__file__).resolve().parent / "assets" / "christmas-card.jpg"
CHRISTMAS_TEXT = "Merry Christmas! \N{CHRISTMAS TREE}"
# The card goes out on December 24 from this hour (host time) until midnight.
CHRISTMAS_HOUR = 9
# How often to look whether a card is due; independent of the feed interval, which may be hours.
CHRISTMAS_CHECK_MINUTES = 10
MAX_CONCURRENT_FETCHES = 4
# Pauses before each retry of a failed slash command sync (seconds).
SYNC_RETRY_DELAYS = (10, 30, 90)


class ComicsBot(discord.Client):
    def __init__(self, config: Config, state: State) -> None:
        # The bot has no voice features; skip the "PyNaCl/davey not installed" warnings.
        discord.VoiceClient.warn_nacl = False
        discord.VoiceClient.warn_dave = False
        # Slash commands need no message content. The privileged Server Members intent is used to
        # find the members with the Administrator permission for update DMs (UPDATE_NOTIFY=admins only).
        # If it is not enabled in the Developer Portal, ComicsBot.py starts again without it ("owner").
        intents = discord.Intents.none()
        intents.guilds = True
        intents.members = config.update_notify == "admins"
        super().__init__(
            intents=intents,
            allowed_mentions=discord.AllowedMentions.none(),
            activity=discord.Activity(type=discord.ActivityType.watching, name="for new comics"),
        )
        self.config = config
        self.state = state
        self.tree = app_commands.CommandTree(self)
        self.session: aiohttp.ClientSession | None = None
        self.owner_ids: set[int] = set(config.owner_ids)
        self.restart_requested = False
        self._check_lock = asyncio.Lock()
        self._background: set[asyncio.Task[None]] = set()
        self._startup_done = False

    # -- lifecycle --------------------------------------------------------

    async def setup_hook(self) -> None:
        from .commands import register_commands

        self.session = new_session()
        if not self.owner_ids:
            info = await self.application_info()
            if info.team:
                self.owner_ids = {member.id for member in info.team.members}
            else:
                self.owner_ids = {info.owner.id}

        register_commands(self)
        # Every start (so every update, automatic or by an installer) syncs the commands of this version.
        # In the background: a failed sync is retried for a few minutes and must not hold up the feeds.
        self.run_in_background(self.sync_commands())

        self.poll_feeds.change_interval(seconds=self.config.interval)
        self.poll_feeds.start()
        if self.config.christmas_greeting:
            self.christmas_cards.start()

    def commands_hash(self) -> str:
        """Short fingerprint of the command definitions, to tell whether they changed since the last sync."""
        body = [cmd.to_dict(self.tree) for cmd in self.tree.get_commands()]
        return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]

    async def sync_commands(self, delays: tuple[float, ...] = SYNC_RETRY_DELAYS) -> bool:
        """Sync the global slash commands, retrying failures. Never raises; returns whether it worked."""
        for attempt in range(len(delays) + 1):
            try:
                synced = await self.tree.sync()
                break
            except Exception as exc:
                if attempt == len(delays):
                    log.error(
                        "Could not sync the slash commands after %d attempts (%s); Discord keeps the previous "
                        "set until the bot starts again",
                        attempt + 1,
                        exc,
                    )
                    return False
                log.warning("Syncing the slash commands failed (%s); trying again in %g s", exc, delays[attempt])
                await asyncio.sleep(delays[attempt])
        digest = self.commands_hash()
        changed = digest != self.state.commands_hash
        if changed:
            self.state.commands_hash = digest
            self.state.save()
        log.info("Synced %d slash commands%s", len(synced), " (changed since the last sync)" if changed else "")
        if changed:
            log.info(
                "Discord clients keep the old command list until they are restarted (Ctrl+R on desktop, "
                "or close and reopen the app)"
            )
        return True

    async def close(self) -> None:
        self.poll_feeds.cancel()
        self.christmas_cards.cancel()
        await super().close()
        if self.session:
            await self.session.close()

    async def on_ready(self) -> None:
        log.info(
            "Logged in as %s in %d servers, checking feeds every %d seconds",
            self.user,
            len(self.guilds),
            self.config.interval,
        )
        # on_ready runs again after every reconnect; the update check is once per process.
        if not self._startup_done:
            self._startup_done = True
            try:
                await self.check_for_update()
            except Exception:
                log.exception("Could not check whether ComicsBot was updated")

    async def check_for_update(self) -> None:
        """After an upgrade, DM the server admins once with the new version's release notes."""
        previous = announce.detect_update(self.state)
        self.state.save()  # recorded before sending: a version is announced at most once
        if previous is None:
            return
        log.info("ComicsBot was updated from %s to %s", previous, self.state.bot_version)
        notes = await asyncio.to_thread(
            announce.load_release_notes, self.config.base_dir, self.state.bot_version, self.config.data_dir
        )
        mode = self.config.update_notify
        if mode == "off":
            return
        recipients = announce.collect_recipients(self.guilds, mode)
        self.run_in_background(self._announce(notes, recipients))

    async def _announce(self, notes: announce.ReleaseNotes, recipients: dict[int, list[str]]) -> None:
        sent = await announce.send_announcements(self, notes, recipients)
        log.info("Sent the update notice for %s to %d of %d server admins", notes.version, sent, len(recipients))

    async def on_guild_join(self, guild: discord.Guild) -> None:
        log.info("Joined server %s (%d)", guild.name, guild.id)
        channel = guild.system_channel
        if channel and channel.permissions_for(guild.me).send_messages:
            await channel.send(
                "Hello! I'm ComicsBot.\n"
                "An admin can pick the channel for comics with `/comics-admin channel-set`, "
                "then anyone can use `/comics available` and `/comics subscribe`.\n"
                "Type `/comics help` for all commands."
            )

    def run_in_background(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background_done)

    def _background_done(self, task: asyncio.Task[None]) -> None:
        self._background.discard(task)
        if not task.cancelled() and task.exception():
            log.error("Background task failed", exc_info=task.exception())

    # -- feed polling -----------------------------------------------------

    @tasks.loop(seconds=DEFAULT_INTERVAL)
    async def poll_feeds(self) -> None:
        try:
            await self.run_check()
        except Exception:
            log.exception("Feed check failed")

    @poll_feeds.before_loop
    async def _before_poll(self) -> None:
        await self.wait_until_ready()

    async def run_check(self, *, guild_id: int | None = None, comic: str | None = None) -> None:
        """Fetch feeds and post new entries.

        Without arguments, checks every subscribed comic for every server.
        ``guild_id`` / ``comic`` narrow the check, e.g. right after subscribing.
        """
        async with self._check_lock:
            names = {comic} if comic else self.state.subscribed_comics()
            names &= set(self.state.comics)
            log.debug("Checking %d feeds", len(names))
            semaphore = asyncio.Semaphore(MAX_CONCURRENT_FETCHES)

            async def fetch(name: str) -> tuple[str, list[FeedEntry] | None]:
                url = self.state.comics[name]["url"]
                async with semaphore:
                    try:
                        entries = await fetch_feed(self.session, url, self.config.allow_private_feed_urls)
                    except FeedError as exc:
                        log.warning("Could not fetch %s (%s): %s", name, url, exc)
                        return name, None
                    except Exception:
                        log.exception("Unexpected error fetching %s (%s)", name, url)
                        return name, None
                return name, entries

            results = dict(await asyncio.gather(*(fetch(n) for n in sorted(names))))

            for guild in self.guilds:
                if guild_id is None or guild.id == guild_id:
                    await self._deliver(guild, results)

    def comics_channel(self, guild: discord.Guild) -> discord.TextChannel | None:
        guild_state = self.state.guilds.get(str(guild.id))
        channel_id = guild_state and guild_state.get("channel_id")
        if not channel_id:
            return None
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            log.warning("Comics channel %s in %s no longer exists", channel_id, guild.name)
            return None
        perms = channel.permissions_for(guild.me)
        if not (perms.view_channel and perms.send_messages):
            log.warning("Missing permission to post in #%s in %s", channel.name, guild.name)
            return None
        return channel

    async def _deliver(self, guild: discord.Guild, results: dict[str, list[FeedEntry] | None]) -> None:
        guild_state = self.state.guilds.get(str(guild.id))
        if not guild_state or not guild_state["subscriptions"]:
            return
        channel = self.comics_channel(guild)
        if channel is None:
            return
        for name, sub in list(guild_state["subscriptions"].items()):
            entries = results.get(name)
            if not entries:
                continue
            for entry in new_entries(entries, sub.get("last_id")):
                try:
                    await channel.send(entry.text)
                except discord.Forbidden:
                    log.warning("Forbidden to post in #%s in %s", channel.name, guild.name)
                    return
                except discord.HTTPException:
                    log.exception("Failed to post %s in %s", name, guild.name)
                    break
                log.info("Posted %s to %s: %s", name, guild.name, entry.link)
                sub["last_id"] = entry.id
                self.state.save()

    # -- Christmas card ---------------------------------------------------

    @tasks.loop(minutes=CHRISTMAS_CHECK_MINUTES)
    async def christmas_cards(self) -> None:
        try:
            await self.send_christmas_cards()
        except Exception:
            log.exception("Christmas card check failed")

    @christmas_cards.before_loop
    async def _before_christmas_cards(self) -> None:
        await self.wait_until_ready()

    async def send_christmas_cards(self, now: datetime | None = None) -> None:
        """On December 24, post the card in every comics channel that has not had it this year."""
        now = now or datetime.now()
        if not self.config.christmas_greeting or (now.month, now.day) != (12, 24) or now.hour < CHRISTMAS_HOUR:
            return
        # Up to 2.3.2 one year was recorded for all servers.
        if self.state.christmas_year == now.year:
            return
        card: bytes | None = None
        for guild in list(self.guilds):
            try:
                guild_state = self.state.guilds.get(str(guild.id))
                channel_id = guild_state and guild_state.get("channel_id")
                if not channel_id or self.state.christmas_sent.get(str(channel_id)) == now.year:
                    continue
                channel = self.comics_channel(guild)
                if channel is None:
                    continue
                if not channel.permissions_for(guild.me).attach_files:
                    log.warning(
                        "Missing the Attach Files permission for the Christmas card in #%s in %s",
                        channel.name,
                        guild.name,
                    )
                    continue
                if card is None:
                    card = await asyncio.to_thread(CHRISTMAS_CARD.read_bytes)
                await channel.send(
                    CHRISTMAS_TEXT,
                    file=discord.File(BytesIO(card), filename=CHRISTMAS_CARD.name),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                # Recorded only after a successful send, so a failed channel is tried again.
                self.state.christmas_sent[str(channel_id)] = now.year
                self.state.save()
                log.info("Sent the Christmas card to %s", guild.name)
            except Exception:
                log.exception("Failed to send the Christmas card to %s", guild.name)
