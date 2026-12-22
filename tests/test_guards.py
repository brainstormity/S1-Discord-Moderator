"""Tests for flood control, send-then-delete detection and pipeline integration."""

import datetime
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
import pytest_asyncio

from classifier import Verdict
from database import Database
from guards import MAX_TIMEOUT_MINUTES, FloodDetector, delete_timeout_minutes, is_risky, is_trivial, unknown_sites
from moderator import MessageModerator, ModLogButton
from quota import QuotaExhausted, QuotaGovernor

GUILD, USER, CHANNEL = 100, 200, 300


@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "t.db"))
    await database.init_db()
    await database.set_mod_log_channel(GUILD, 999)
    return database


class World:
    def __init__(self, db, classifier=None):
        self.member = AsyncMock(spec=discord.Member)
        self.member.id, self.member.bot, self.member.mention = USER, False, "<@200>"
        self.member.created_at = discord.utils.utcnow() - datetime.timedelta(days=90)
        self.member.guild_permissions = discord.Permissions.none()
        self.member.is_timed_out = MagicMock(return_value=False)
        self.log = AsyncMock(spec=discord.TextChannel)
        self.log.permissions_for = MagicMock(return_value=discord.Permissions.all())
        self.guild = MagicMock(spec=discord.Guild)
        self.guild.id, self.guild.name = GUILD, "Server"
        self.guild.get_member.return_value = self.member
        self.guild.get_channel.return_value = self.log
        self.guild.me.guild_permissions = discord.Permissions.all()
        self.audit = []

        async def audit_logs(**kwargs):
            for entry in self.audit:
                yield entry

        self.guild.audit_logs = audit_logs
        self.mod = MessageModerator(AsyncMock(), db, classifier=classifier)
        self.mod.audit_log_delay = 0
        self.db = db
        self.next_id = discord.utils.time_snowflake(discord.utils.utcnow())

    def message(self, content):
        self.next_id += 1
        msg = AsyncMock(spec=discord.Message)
        msg.id, msg.content, msg.author, msg.guild = self.next_id, content, self.member, self.guild
        msg.attachments, msg.jump_url = [], "https://discord.com/x"
        msg.channel = MagicMock(id=CHANNEL, mention="<#300>")
        return msg

    async def send_and_delete(self, n, by_moderator=False):
        results = []
        for i in range(n):
            self.next_id += 1
            self.mod.delete_guard.remember(self.next_id, USER)
            await self.db.save_user_message(
                GUILD, CHANNEL, USER, self.next_id, f"secret {i}",
                discord.utils.utcnow().isoformat(),
            )
            if by_moderator:
                self.moderator_deleted(1)
            results.append(await self.mod.handle_delete(self.guild, CHANNEL, self.next_id))
        return results

    def moderator_deleted(self, count):
        """Discord raises the count on one entry rather than adding new ones."""
        if self.audit:
            self.audit[0].extra.count += count
        else:
            self.audit.append(SimpleNamespace(
                id=1, user_id=555, target=SimpleNamespace(id=USER), created_at=discord.utils.utcnow(),
                extra=SimpleNamespace(count=count, channel=SimpleNamespace(id=CHANNEL)),
            ))

    def timeout_hours(self):
        until = self.member.timeout.call_args[0][0]
        return round((until - discord.utils.utcnow()).total_seconds() / 3600)


# -- send-then-delete -------------------------------------------------------

@pytest.mark.asyncio
async def test_fifth_quick_delete_causes_a_warning_and_5_minute_timeout(db):
    w = World(db)
    assert await w.send_and_delete(5) == [False] * 4 + [True]
    until = w.member.timeout.call_args[0][0]
    assert 290 < (until - discord.utils.utcnow()).total_seconds() <= 300
    assert "you will be banned" in str(w.member.send.call_args[1]["view"].to_components())
    alert = str(w.log.send.call_args[1]["view"].to_components())
    assert "secret 0" in alert and "modlog:pardon:" in alert
    assert (await db.get_user_offenses(GUILD, USER))[0]["classification"] == "DELETE_ABUSE"


@pytest.mark.asyncio
async def test_repeat_offenders_get_longer_timeouts(db):
    w = World(db)
    hours = []
    for _ in range(4):
        await w.send_and_delete(5)
        hours.append(w.timeout_hours())
    assert hours == [0, 24, 168, 672]
    # Only the first message is the warning.
    assert "your warning" not in str(w.member.send.call_args[1]["view"].to_components())


def test_timeout_never_exceeds_discords_limit():
    assert delete_timeout_minutes(671, 9) == MAX_TIMEOUT_MINUTES < 28 * 24 * 60


@pytest.mark.asyncio
async def test_moderator_deletes_are_not_held_against_the_member(db):
    w = World(db)
    assert not any(await w.send_and_delete(12, by_moderator=True))
    w.member.timeout.assert_not_called()
    # Their own deletes afterwards still count from zero.
    assert await w.send_and_delete(5) == [False] * 4 + [True]


@pytest.mark.asyncio
async def test_the_bots_own_removals_do_not_excuse_the_member(db):
    w = World(db)
    w.moderator_deleted(6)
    w.audit[0].user_id = w.guild.me.id
    assert await w.send_and_delete(5) == [False] * 4 + [True]


@pytest.mark.asyncio
async def test_no_timeout_without_audit_log_access_and_one_warning(db):
    w = World(db)
    w.guild.me.guild_permissions = discord.Permissions(moderate_members=True)
    assert not any(await w.send_and_delete(8))
    w.member.timeout.assert_not_called()
    assert w.log.send.call_count == 1


@pytest.mark.asyncio
async def test_deletes_that_do_not_count(db):
    w = World(db)
    # Old messages
    for i in range(10):
        old = discord.utils.time_snowflake(discord.utils.utcnow() - datetime.timedelta(hours=1)) + i
        w.mod.delete_guard.remember(old, USER)
        assert not await w.mod.handle_delete(w.guild, CHANNEL, old)
    # Messages the bot removed
    for _ in range(10):
        msg = w.message("x")
        w.mod.delete_guard.remember(msg.id, USER)
        await w.mod._delete(msg)
        assert not await w.mod.handle_delete(w.guild, CHANNEL, msg.id)
    # Staff
    w.member.guild_permissions = discord.Permissions(manage_messages=True)
    assert not any(await w.send_and_delete(10))
    w.member.timeout.assert_not_called()


@pytest.mark.asyncio
async def test_guard_can_be_turned_off(db):
    await db.set_delete_guard(GUILD, 0, 10, 24)
    assert not any(await World(db).send_and_delete(10))


@pytest.mark.asyncio
async def test_slow_deleting_all_day_is_caught_only_if_it_is_most_messages(db):
    async def day(user, chatter):
        now = time.time()
        for i in range(20):
            await db.record_deletion(GUILD, user, CHANNEL, user * 1000 + i, now - i * 3600)
        for i in range(chatter):
            await db.save_user_message(
                GUILD, CHANNEL, user, user * 1000 + i, "m", discord.utils.utcnow().isoformat()
            )
        settings = await db.get_guild_settings(GUILD)
        return await World(db).mod.delete_guard.over_limit(GUILD, user, settings)

    assert await day(1, 25)
    assert await day(2, 200) is None


@pytest.mark.asyncio
async def test_failed_timeout_is_reported_as_failed(db):
    w = World(db)
    w.member.timeout.side_effect = discord.Forbidden(MagicMock(status=403), "no")
    await w.send_and_delete(5)
    assert "Timeout failed" in str(w.log.send.call_args[1]["view"].to_components())
    assert (await db.get_user_offenses(GUILD, USER))[0]["action_taken"] == "TIMEOUT_FAILED"


@pytest.mark.asyncio
async def test_pardoning_a_rule_offense_does_not_teach_the_ai(db):
    w = World(db)
    await w.send_and_delete(5)
    offense = (await db.get_user_offenses(GUILD, USER))[0]
    await db.pardon_offense(offense["id"], 1)
    assert await db.get_recent_false_flags(GUILD) == []


# -- flooding ---------------------------------------------------------------

def test_flood_detector_limits():
    now = [0.0]
    det = FloodDetector(clock=lambda: now[0])
    msg = lambda t: MagicMock(content=t, author=MagicMock(id=1), attachments=[])
    for i in range(20):  # one message every 2 seconds is fine
        assert det.track(1, msg(f"message {i}"), 6, 8) is None
        now[0] += 2
    now[0] += 100
    assert [bool(det.track(1, msg("buy my stuff now"), 6, 8)) for _ in range(4)] == [False] * 3 + [True]
    now[0] += 100
    assert not any(det.track(1, msg(t), 6, 8) for t in ["lol"] * 5)  # short repeats are normal


@pytest.mark.asyncio
async def test_flood_is_timed_out_and_cleaned_up_without_ai(db):
    classifier = MagicMock(classify=AsyncMock(return_value=Verdict("LEGITIMATE", 1, {})))
    w = World(db, classifier)
    messages = [w.message(f"flood message number {i}") for i in range(8)]
    results = [await w.mod.handle_message(m) for m in messages]
    assert results == [False] * 5 + [True] * 3
    w.member.timeout.assert_called_once()
    assert all(m.delete.called for m in messages)
    assert classifier.classify.call_count == 5


# -- pipeline ---------------------------------------------------------------

@pytest.mark.parametrize("text,trivial,risky", [
    ("lol", True, False), ("ok thanks", True, False), ("🔥", True, False),
    ("https://tenor.com/view/cat-1", True, False), ("free nitro dm me", False, False),
    ("see http://a.example", False, True), ("discord.gg/abc", False, True),
    ("@everyone hi", False, True), ("evil.com", False, False),
])
def test_message_filters(text, trivial, risky):
    assert (is_trivial(text), is_risky(text)) == (trivial, risky)


@pytest.mark.asyncio
async def test_ai_verdict_drives_warning_and_staff_are_only_checked_for_links(db):
    scam = Verdict("SCAM_LINK", 0.99, {"SCAM_LINK": 0.99, "SPAM": 0.0, "LEGITIMATE": 0.01})
    classifier = MagicMock(classify=AsyncMock(return_value=scam))
    w = World(db, classifier)
    msg = w.message("claim http://nitro.example")
    assert await w.mod.handle_message(msg)
    msg.delete.assert_called_once()
    assert classifier.classify.call_args[1]["urgent"] is True

    classifier.classify.reset_mock()
    w.member.guild_permissions = discord.Permissions(manage_messages=True)
    assert not await w.mod.handle_message(w.message("long ordinary staff message"))
    classifier.classify.assert_not_called()


@pytest.mark.asyncio
async def test_quota_notice_is_posted_once_and_messages_pass(db):
    classifier = MagicMock(classify=AsyncMock(side_effect=QuotaExhausted()), governor=QuotaGovernor(1, 1, 1))
    w = World(db, classifier)
    for i in range(3):
        assert not await w.mod.handle_message(w.message(f"an ordinary message {i}"))
    assert w.log.send.call_count == 1


@pytest.mark.asyncio
async def test_mod_log_button_is_rebuilt_from_its_id_after_restart():
    original = ModLogButton(12, 34)
    match = ModLogButton.__discord_ui_compiled_template__.fullmatch(original.item.custom_id)
    rebuilt = await ModLogButton.from_custom_id(MagicMock(), original.item, match)
    assert (rebuilt.offense_id, rebuilt.user_id) == (12, 34)


@pytest.mark.asyncio
async def test_old_database_is_upgraded_in_place(tmp_path):
    path = str(tmp_path / "old.db")
    con = sqlite3.connect(path)
    con.execute("""CREATE TABLE guild_settings (guild_id INTEGER PRIMARY KEY, mod_log_channel_id INTEGER,
        tier1_threshold REAL DEFAULT 0.95, tier2_threshold REAL DEFAULT 0.70,
        first_timeout_minutes INTEGER DEFAULT 10, subsequent_timeout_minutes INTEGER DEFAULT 60,
        model_override TEXT, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
    con.execute("INSERT INTO guild_settings (guild_id, tier1_threshold) VALUES (1, 0.9)")
    con.commit(); con.close()
    database = Database(path)
    await database.init_db()
    await database.init_db()
    settings = await database.get_guild_settings(1)
    assert settings.tier1_threshold == 0.9 and settings.delete_limit == 5


@pytest.mark.asyncio
async def test_failed_ai_timeout_is_shown_as_failed_in_the_mod_log(db):
    scam = Verdict("SCAM_LINK", 0.99, {"SCAM_LINK": 0.99})
    w = World(db, MagicMock(classify=AsyncMock(return_value=scam)))
    w.member.timeout.side_effect = discord.Forbidden(MagicMock(status=403), "no")
    for i in range(3):  # the third offense is the first with a timeout
        await w.mod.handle_message(w.message(f"claim http://nitro{i}.example"))
    assert "TIMEOUT_FAILED" in str(w.log.send.call_args[1]["view"].to_components())


@pytest.mark.asyncio
async def test_scam_link_inside_an_innocent_question_is_removed(db):
    verdict = Verdict("LEGITIMATE", 0.97, {"LEGITIMATE": 0.97, "SCAM_LINK": 0.03}, link_risk=0.97)
    w = World(db, MagicMock(classify=AsyncMock(return_value=verdict)))
    first = w.message("is http://nitro-gift.example a scam? someone sent it to me")
    assert await w.mod.handle_message(first)
    first.delete.assert_called_once()
    w.member.timeout.assert_not_called()
    assert "asking about" in str(w.member.send.call_args[1]["view"].to_components())

    # Pardoning the member must not whitelist the scam.
    offense = (await db.get_user_offenses(GUILD, USER))[0]
    await db.pardon_offense(offense["id"], 1)
    assert await db.get_recent_false_flags(GUILD) == []

    # Repeating it climbs the normal ladder to a timeout.
    for _ in range(3):
        await w.mod.handle_message(w.message("is http://nitro-gift.example a scam?"))
    w.member.timeout.assert_called_once()

    w.member.guild_permissions = discord.Permissions(manage_messages=True)
    assert not await w.mod.handle_message(w.message("warning: http://nitro-gift.example is a scam"))


@pytest.mark.asyncio
async def test_moderate_staff_switch_applies_the_rules_to_admins(db):
    w = World(db)
    w.mod.moderate_staff = True
    w.member.guild_permissions = discord.Permissions.all()
    w.member.timeout.side_effect = discord.Forbidden(MagicMock(status=403), "admin")
    assert await w.send_and_delete(5) == [False] * 4 + [True]
    dm = str(w.member.send.call_args[1]["view"].to_components())
    assert "you will be banned" in dm and "timed out" not in dm


# -- links ------------------------------------------------------------------

@pytest.mark.parametrize("text,count", [
    ("https://www.youtube.com/watch?v=1", 0), ("[x](https://en.wikipedia.org/wiki/A)", 0),
    ("https://alexdesigns.dev", 1), ("https://notyoutube.com", 1), ("https://youtube.com.evil.io", 1),
    ("https://youtube.com@evil.io", 1), ("https://evil.io\\\\@youtube.com", 1),
    ("discord.gg/abc", 1), ("https://discord.com/invite/abc", 1), ("https://ok.mysite.com/a", 0),
    ("no link", 0),
])
def test_unknown_sites(text, count):
    assert len(unknown_sites(text, ["mysite.com"])) == count


@pytest.mark.asyncio
async def test_harmless_link_is_removed_kindly_then_counts_after_three(db):
    fine = Verdict("LEGITIMATE", 0.99, {"LEGITIMATE": 0.99, "SPAM": 0.01}, link_risk=0.01)
    w = World(db, MagicMock(classify=AsyncMock(return_value=fine)))
    for i in range(3):
        msg = w.message(f"look https://alexdesigns.dev/{i}")
        msg.channel.send = AsyncMock()
        assert await w.mod.handle_message(msg)
        msg.delete.assert_called_once()
        assert "not in trouble" in msg.channel.send.call_args[0][0]
        assert "alexdesigns" not in msg.channel.send.call_args[0][0]
    w.member.send.assert_not_called()
    assert "alexdesigns.dev/2" in str(w.log.send.call_args[1]["view"].to_components())
    assert await db.get_active_offense_count(GUILD, USER) == 0

    msg = w.message("again https://alexdesigns.dev/4")
    assert await w.mod.handle_message(msg)
    assert await db.get_active_offense_count(GUILD, USER) == 1
    w.member.timeout.assert_not_called()  # the first real offense is still only a warning


@pytest.mark.asyncio
async def test_promotion_on_a_known_site_is_gentle_but_scams_are_not(db):
    classify = AsyncMock(return_value=Verdict("SPAM", 0.95, {"SPAM": 0.95, "SCAM_LINK": 0.01}))
    w = World(db, MagicMock(classify=classify))
    msg = w.message("subscribe to me https://youtube.com/@me")
    msg.channel.send = AsyncMock()
    assert await w.mod.handle_message(msg)
    assert await db.get_active_offense_count(GUILD, USER) == 0
    classify.return_value = Verdict("SCAM_LINK", 0.95, {"SCAM_LINK": 0.95})
    assert await w.mod.handle_message(w.message("free https://nitro.example"))
    assert await db.get_active_offense_count(GUILD, USER) == 1


@pytest.mark.asyncio
async def test_link_guard_can_be_off_and_allows_known_sites(db):
    fine = Verdict("LEGITIMATE", 0.99, {"LEGITIMATE": 0.99})
    w = World(db, MagicMock(classify=AsyncMock(return_value=fine)))
    assert not await w.mod.handle_message(w.message("https://github.com/a/b is great"))
    await db.set_link_guard(GUILD, False)
    assert not await w.mod.handle_message(w.message("https://alexdesigns.dev is great"))
