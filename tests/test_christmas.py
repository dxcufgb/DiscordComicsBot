"""The Christmas card: when it is due, once per channel per year, and failures that are retried."""

import asyncio
from datetime import datetime
from types import SimpleNamespace

import discord

from comicsbot.bot import CHRISTMAS_CARD, ComicsBot
from comicsbot.config import Config
from comicsbot.storage import State

DUE = datetime(2026, 12, 24, 9, 0)


class FakeChannel:
    name = "comics"

    def __init__(self, attach_files=True, error=None):
        self.attach_files = attach_files
        self.error = error
        self.sent = []

    def permissions_for(self, member):
        return SimpleNamespace(attach_files=self.attach_files)

    async def send(self, content, *, file, allowed_mentions):
        if self.error:
            raise self.error
        assert allowed_mentions.to_dict() == discord.AllowedMentions.none().to_dict()
        self.sent.append((content, file.filename, file.fp.read()))


def make_bot(tmp_path, monkeypatch, channels, **config):
    """A bot in one server per channel (server ids 1, 2, ...; channel ids 101, 102, ...)."""
    state = State(tmp_path / "state.json")
    guilds = []
    for number, _ in enumerate(channels, 1):
        state.guild(number)["channel_id"] = 100 + number
        guilds.append(SimpleNamespace(id=number, name=f"Server {number}", me=None))
    bot = ComicsBot(Config(token="x", base_dir=tmp_path, **config), state)
    monkeypatch.setattr(ComicsBot, "guilds", property(lambda self: guilds))
    monkeypatch.setattr(bot, "comics_channel", lambda guild: channels[guild.id - 1])
    return bot


def send(bot, now=DUE):
    asyncio.run(bot.send_christmas_cards(now))


def test_only_on_december_24_from_nine(tmp_path, monkeypatch):
    channel = FakeChannel()
    bot = make_bot(tmp_path, monkeypatch, [channel])
    for now in [datetime(2026, 12, 24, 8, 59), datetime(2026, 12, 23, 12), datetime(2026, 12, 25, 12)]:
        send(bot, now)
    send(bot, datetime(2026, 12, 26, 12))
    assert channel.sent == []
    send(bot, datetime(2026, 12, 24, 23, 59))  # catching up late in the day
    assert channel.sent == [("Merry Christmas! \N{CHRISTMAS TREE}", "christmas-card.jpg", CHRISTMAS_CARD.read_bytes())]


def test_once_per_year_also_after_a_restart(tmp_path, monkeypatch):
    channel = FakeChannel()
    bot = make_bot(tmp_path, monkeypatch, [channel])
    send(bot)
    send(bot)
    assert len(channel.sent) == 1
    bot.state = State.load(tmp_path / "state.json")
    send(bot)
    assert len(channel.sent) == 1
    send(bot, datetime(2027, 12, 24, 10))
    assert len(channel.sent) == 2


def test_failures_do_not_stop_other_servers_and_are_retried(tmp_path, monkeypatch):
    failing = FakeChannel(error=OSError("connection reset"))
    forbidden = FakeChannel(attach_files=False)
    working = FakeChannel()
    bot = make_bot(tmp_path, monkeypatch, [failing, forbidden, working])
    send(bot)
    assert len(working.sent) == 1
    assert bot.state.christmas_sent == {"103": 2026}
    failing.error = None
    forbidden.attach_files = True
    send(bot)
    assert [len(c.sent) for c in (failing, forbidden, working)] == [1, 1, 1]


def test_greeting_already_sent_by_an_older_version(tmp_path, monkeypatch):
    channel = FakeChannel()
    bot = make_bot(tmp_path, monkeypatch, [channel])
    bot.state.christmas_year = 2026
    send(bot)
    assert channel.sent == []


def test_can_be_turned_off(tmp_path, monkeypatch):
    channel = FakeChannel()
    bot = make_bot(tmp_path, monkeypatch, [channel], christmas_greeting=False)
    send(bot)
    assert channel.sent == []
