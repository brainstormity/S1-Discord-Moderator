"""Main entry point for the Discord Moderation Bot .

Configures Discord bot intents, registers slash commands, and connects the
real-time on_message moderation pipeline.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import sys
import typing
from typing import Literal, Optional

import discord
from discord import app_commands
from discord.ext import commands

import config
from database import db_instance
from classifier import MessageClassifier
from gemini import AsyncGeminiDecisions
from guards import DOMAIN, KNOWN_SITES
from moderator import MessageModerator, ModLogButton
from quota import QuotaGovernor
from profiler import evaluate_user_profile
from profile_views import ChannelSelectFallbackView, ProfileReportView, scrape_channel_history
from typesafe import AsyncTypeSafe
from container import create_container, create_container_view, discord_time

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("bot")

class ModerationBot(commands.Bot):
    """Custom Bot class using setup_hook for safe, one-time startup initialization."""

    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        super().__init__(
            command_prefix=config.COMMAND_PREFIX,
            intents=intents,
            max_messages=5000,
            # Alerts quote members' messages, which must never ping anyone.
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def setup_hook(self) -> None:
        """One-time startup hook called before the bot connects to the Discord gateway."""
        # Initialize database schemas once
        await db_instance.init_db()
        self.add_dynamic_items(ModLogButton)
        if governor:
            used, _ = await db_instance.get_api_usage(governor.day())
            governor.restore(used)
        logger.info("Connected to database successfully.")

    async def on_ready(self) -> None:
        """Fires on initial ready and reconnects without re-running heavy startup logic."""
        logger.info("Bot is ready as %s (ID: %s)", self.user, self.user.id if self.user else "N/A")


bot = ModerationBot()

governor: Optional[QuotaGovernor] = None
classifier: Optional[MessageClassifier] = None
if config.AI_PROVIDER == "gemini":
    governor = QuotaGovernor(config.GEMINI_RPM, config.GEMINI_TPM, config.GEMINI_RPD)
    ai_client = AsyncGeminiDecisions(
        config.GEMINI_API_KEY,
        governor,
        model=config.GEMINI_MODEL,
        on_usage=lambda day, requests, tokens: db_instance.add_api_usage(day, requests, tokens),
    )
    classifier = MessageClassifier(ai_client, governor, max_batch=config.MAX_BATCH_SIZE)
else:
    ai_client = AsyncTypeSafe(api_key=config.TYPESAFE_API_KEY)
moderator = MessageModerator(client=ai_client, db=db_instance, classifier=classifier, moderate_staff=config.MODERATE_STAFF)


@bot.event
async def on_message(message: discord.Message) -> None:
    """Real-time message listener hooked into AI moderation and rolling message cache."""
    # 1. Ignore messages from bots
    if message.author.bot:
        return

    # Direct messages (DMs): skip guild moderation and message caching, but process bot prefix commands (e.g. !sync)
    if not message.guild:
        await bot.process_commands(message)
        return

    # 2. Persist to rolling message cache with accurate Discord created_at timestamp
    if message.content.strip():
        try:
            await db_instance.save_user_message(
                guild_id=message.guild.id,
                channel_id=message.channel.id,
                user_id=message.author.id,
                message_id=message.id,
                content=message.content,
                created_at=message.created_at.isoformat(),
            )
        except Exception as exc:
            logger.warning("Failed to cache message %s: %s", message.id, exc)

    # 3. Run moderation pipeline
    try:
        was_moderated = await moderator.handle_message(message)
    except Exception as exc:
        logger.exception("Unexpected error in moderation handler: %s", exc)
        was_moderated = False

    # 4. If message was not removed by moderation, allow normal command processing
    if not was_moderated:
        await bot.process_commands(message)


@bot.event
async def on_raw_message_delete(payload: discord.RawMessageDeleteEvent) -> None:
    """Watch for members who post messages and then delete them.

    Bulk deletes (moderator purges, bans) are a different event and are never counted.
    """
    guild = bot.get_guild(payload.guild_id) if payload.guild_id else None
    if guild is None:
        return
    try:
        await moderator.handle_delete(guild, payload.channel_id, payload.message_id)
    except Exception as exc:
        logger.exception("Unexpected error in delete handler: %s", exc)


@bot.event
async def on_raw_message_edit(payload: discord.RawMessageUpdateEvent) -> None:
    """Re-check edited messages, so a scam can't be edited into a harmless one."""
    message = payload.message
    if not message.guild or message.author.bot or not message.edited_at:
        return
    before = payload.cached_message
    # Discord also sends this event when it adds a link preview; the text is unchanged.
    if before is not None and before.content == message.content:
        return
    if before is None and "content" not in payload.data:
        return
    try:
        await moderator.handle_message(message, edited=True)
    except Exception as exc:
        logger.exception("Unexpected error in edit handler: %s", exc)


# ---------------------------------------------------------------------------
# Owner Prefix Commands
# ---------------------------------------------------------------------------

@bot.command(name="sync")
@commands.is_owner()
async def sync(
    ctx: commands.Context,
    guilds: commands.Greedy[discord.Object],
    spec: typing.Optional[typing.Literal["~", "*", "^"]] = None,
) -> None:
    """Owner command to selectively sync slash commands globally or to specific guilds.

    Usage:
    - !sync               -> Global sync (syncs all commands globally)
    - !sync ~             -> Sync current guild
    - !sync *             -> Copies all global app commands to current guild and syncs
    - !sync ^             -> Clears all commands from current guild and syncs
    - !sync id_1 id_2 ... -> Syncs specified guild IDs
    """
    if not guilds:
        # sync current guild
        if spec == "~":
            synced_commands = await ctx.bot.tree.sync(guild=ctx.guild)

        # copies all global app commands to current guild and syncs
        elif spec == "*":
            ctx.bot.tree.copy_global_to(guild=ctx.guild)
            synced_commands = await ctx.bot.tree.sync(guild=ctx.guild)

        # clears all commands from the current guild target and syncs (removes guild commands)
        elif spec == "^":
            ctx.bot.tree.clear_commands(guild=ctx.guild)
            await ctx.bot.tree.sync(guild=ctx.guild)
            synced_commands = []

        # global sync
        else:
            synced_commands = await ctx.bot.tree.sync()
            if "global_var" in globals() and hasattr(globals()["global_var"], "_store_synced_commands"):
                await globals()["global_var"]._store_synced_commands(synced_commands)

        await ctx.send(
            f"Synced {len(synced_commands)} commands {'globally' if spec is None else 'to the current guild.'}"
        )
        return

    ret = 0
    for guild in guilds:
        try:
            await ctx.bot.tree.sync(guild=guild)
        except discord.HTTPException:
            pass
        else:
            ret += 1

    await ctx.send(f"Synced the tree to {ret}/{len(guilds)}.")


# ---------------------------------------------------------------------------
# Slash Commands
# ---------------------------------------------------------------------------

@bot.tree.command(name="set-mod-log", description="Set the moderation alert log channel for this server.")
@app_commands.describe(channel="The text channel where moderation alerts should be posted")
@app_commands.checks.has_permissions(administrator=True)
async def set_mod_log(interaction: discord.Interaction, channel: discord.TextChannel) -> None:
    """Configure the guild's mod-log channel after validating bot permissions."""
    guild = interaction.guild
    if not guild or not guild.me:
        await interaction.response.send_message("❌ Cannot resolve server information.", ephemeral=True)
        return

    # Check bot permissions in that channel
    perms = channel.permissions_for(guild.me)
    missing = []
    if not perms.view_channel:
        missing.append("View Channel")
    if not perms.send_messages:
        missing.append("Send Messages")
    if not perms.embed_links:
        missing.append("Embed Links")

    if missing:
        missing_str = ", ".join(missing)
        await interaction.response.send_message(
            f"❌ The bot is missing required permissions in {channel.mention}: **{missing_str}**.\n"
            f"Please grant these permissions in channel settings and try again.",
            ephemeral=True,
        )
        return

    await db_instance.set_mod_log_channel(guild.id, channel.id)
    await interaction.response.send_message(
        f"✅ Moderation alert channel successfully set to {channel.mention}.\n"
        f"Moderation alerts with a pardon button will now appear there.",
        ephemeral=True,
    )


@bot.tree.command(name="unset-mod-log", description="Remove the configured mod-log channel.")
@app_commands.checks.has_permissions(administrator=True)
async def unset_mod_log(interaction: discord.Interaction) -> None:
    """Remove mod-log channel. Moderation continues writing to native Server Audit Logs."""
    if not interaction.guild:
        return
    await db_instance.set_mod_log_channel(interaction.guild.id, None)
    await interaction.response.send_message(
        "✅ Mod-log channel has been unset.\n"
        "*(Note: Automated moderation actions will still be recorded in Discord's native Server Audit Log.)*",
        ephemeral=True,
    )


@bot.tree.command(name="set-timeouts", description="Configure progressive timeout durations for offenses.")
@app_commands.describe(
    first_offense_mins="Timeout duration in minutes for the 3rd offense (default: 10)",
    subsequent_offense_mins="Timeout duration in minutes for 4th+ offenses (default: 60)",
)
@app_commands.checks.has_permissions(administrator=True)
async def set_timeouts(
    interaction: discord.Interaction, first_offense_mins: int, subsequent_offense_mins: int
) -> None:
    """Set custom timeout durations for infractions."""
    if not interaction.guild:
        return

    if first_offense_mins <= 0 or subsequent_offense_mins <= 0:
        await interaction.response.send_message("❌ Durations must be positive integers.", ephemeral=True)
        return

    if first_offense_mins > 40320 or subsequent_offense_mins > 40320:  # Discord 28-day max timeout
        await interaction.response.send_message("❌ Durations cannot exceed 40,320 minutes (28 days).", ephemeral=True)
        return

    await db_instance.set_guild_timeouts(interaction.guild.id, first_offense_mins, subsequent_offense_mins)
    await interaction.response.send_message(
        f"✅ Updated timeout durations for **{interaction.guild.name}**:\n"
        f"• **3rd Offense (First Timeout)**: `{first_offense_mins}` minutes\n"
        f"• **4th+ Offenses (Subsequent)**: `{subsequent_offense_mins}` minutes\n\n"
        f"*(Offenses 1 & 2 will continue receiving warning DMs without timeouts.)*",
        ephemeral=True,
    )


@bot.tree.command(name="set-thresholds", description="Adjust AI confidence thresholds.")
@app_commands.describe(
    tier1="Confidence threshold for Tier 1 high-confidence threats (default: 0.95)",
    tier2="Confidence threshold for Tier 2 medium-confidence threats (default: 0.70)",
)
@app_commands.checks.has_permissions(administrator=True)
async def set_thresholds(interaction: discord.Interaction, tier1: float, tier2: float) -> None:
    """Adjust Tier 1 and Tier 2 confidence sensitivity."""
    if not interaction.guild:
        return

    if not (0.0 < tier2 < tier1 <= 1.0):
        await interaction.response.send_message("❌ Thresholds must satisfy: `0.0 < tier2 < tier1 <= 1.0`.", ephemeral=True)
        return

    await db_instance.set_guild_thresholds(interaction.guild.id, tier1, tier2)
    await interaction.response.send_message(
        f"✅ Updated moderation thresholds for **{interaction.guild.name}**:\n"
        f"• **Tier 1 (High Threat)**: `{tier1:.2f}`\n"
        f"• **Tier 2 (Medium Threat)**: `{tier2:.2f}`",
        ephemeral=True,
    )


@bot.tree.command(name="set-flood-guard", description="Set how fast members can post before a timeout.")
@app_commands.describe(
    messages="Messages allowed before it counts as flooding (default: 6, 0 turns it off)",
    seconds="Time span in seconds (default: 8)",
)
@app_commands.checks.has_permissions(administrator=True)
async def set_flood_guard(
    interaction: discord.Interaction,
    messages: app_commands.Range[int, 0, 50],
    seconds: app_commands.Range[int, 1, 60] = 8,
) -> None:
    if not interaction.guild:
        return
    if 0 < messages < 3:
        await interaction.response.send_message("❌ Use at least 3 messages, or 0 to turn it off.", ephemeral=True)
        return
    await db_instance.set_flood_guard(interaction.guild.id, messages, seconds)
    text = f"✅ Posting `{messages}` messages in `{seconds}` seconds now causes a timeout." if messages else "✅ Flood guard is off."
    await interaction.response.send_message(text, ephemeral=True)


@bot.tree.command(name="set-delete-guard", description="Time out members who keep sending and deleting messages.")
@app_commands.describe(
    deletes="Quick deletions before a timeout (default: 5, 0 turns it off)",
    window_minutes="Time span in minutes (default: 10)",
    timeout_hours="Timeout after the 5-minute warning (default: 24). Repeats last 7x longer",
)
@app_commands.checks.has_permissions(administrator=True)
async def set_delete_guard(
    interaction: discord.Interaction,
    deletes: app_commands.Range[int, 0, 100],
    window_minutes: app_commands.Range[int, 1, 1440] = 10,
    timeout_hours: app_commands.Range[int, 1, 671] = 24,
) -> None:
    if not interaction.guild:
        return
    if 0 < deletes < 2:
        await interaction.response.send_message("❌ Use at least 2 deletions, or 0 to turn it off.", ephemeral=True)
        return
    await db_instance.set_delete_guard(interaction.guild.id, deletes, window_minutes, timeout_hours)
    if not deletes:
        text = "✅ Send-and-delete guard is off."
    else:
        text = (
            f"✅ Quickly deleting `{deletes}` messages within `{window_minutes}` minutes now causes a "
            f"warning DM and a 5-minute timeout, then `{timeout_hours}` hours, and longer after that."
        )
        if not interaction.guild.me.guild_permissions.view_audit_log:
            text += "\n⚠️ I need the **View Audit Log** permission for this to work."
    await interaction.response.send_message(text, ephemeral=True)


@bot.tree.command(name="set-link-guard", description="Remove links to sites that aren't on the allowed list.")
@app_commands.describe(enabled="On: only allowed sites. Off: any link that isn't a scam or spam")
@app_commands.checks.has_permissions(administrator=True)
async def set_link_guard(interaction: discord.Interaction, enabled: bool) -> None:
    if not interaction.guild:
        return
    await db_instance.set_link_guard(interaction.guild.id, enabled)
    text = "on. Use `/allow-site` to allow more sites" if enabled else "off. Scam links are still removed"
    await interaction.response.send_message(f"✅ Link guard is {text}.", ephemeral=True)


@bot.tree.command(name="allow-site", description="Allow members to post links to a site.")
@app_commands.describe(domain="For example: example.com", remove="Remove it from the allowed list instead")
@app_commands.checks.has_permissions(administrator=True)
async def allow_site(interaction: discord.Interaction, domain: str, remove: bool = False) -> None:
    if not interaction.guild:
        return
    domain = domain.strip().lower().split("://")[-1].split("/")[0].removeprefix("www.")
    if not DOMAIN.fullmatch(domain):
        await interaction.response.send_message("❌ Enter a site such as `example.com`.", ephemeral=True)
        return
    await db_instance.set_site_allowed(interaction.guild.id, domain, not remove)
    sites = await db_instance.get_allowed_sites(interaction.guild.id)
    added = ", ".join(f"`{s}`" for s in sites)[:1200] or "none"
    known = ", ".join(sorted(KNOWN_SITES))
    await interaction.response.send_message(
        f"✅ **Added by this server**: {added}\n**Always allowed**: {known}", ephemeral=True
    )


@bot.tree.command(name="quota", description="Show how much of today's AI quota has been used.")
@app_commands.checks.has_permissions(moderate_members=True)
async def quota_command(interaction: discord.Interaction) -> None:
    if governor is None or classifier is None:
        await interaction.response.send_message("ℹ️ Quota tracking is only available with Gemini.", ephemeral=True)
        return
    _, tokens = await db_instance.get_api_usage(governor.day())
    pace = governor.pace_interval()
    body = (
        "## 📊 AI quota\n"
        f"• **Requests today**: `{governor.used_today:,}` of `{governor.rpd:,}`\n"
        f"• **Last minute**: `{governor.requests_last_minute()}` of `{governor.rpm}` requests, "
        f"`{governor.tokens_last_minute():,}` of `{governor.tpm:,}` tokens\n"
        f"• **Tokens today**: `{tokens:,}`\n"
        f"• **Resets**: <t:{int(governor.reset_at())}:R>\n"
        f"• **Pace**: {f'saving quota, routine checks every {pace:.0f}s' if pace else 'normal'}\n\n"
        "**Since the bot started**\n"
        f"• **Messages checked**: `{classifier.checked:,}`\n"
        f"• **Answered from cache**: `{classifier.reused:,}`\n"
        f"• **Let through unchecked (queue full)**: `{classifier.shed:,}`"
    )
    await interaction.response.send_message(
        view=create_container_view(create_container(body=body, accent_color=0x5865F2)), ephemeral=True
    )


@bot.tree.command(name="user-offenses", description="View a member's complete infraction timeline and what they said.")
@app_commands.describe(user="The member whose offense history you want to inspect")
@app_commands.checks.has_permissions(moderate_members=True)
async def user_offenses(interaction: discord.Interaction, user: discord.Member) -> None:
    """Display user offense history with timestamps, message snippets, and resolution status."""
    if not interaction.guild:
        return

    offenses = await db_instance.get_user_offenses(interaction.guild.id, user.id, limit=10)
    if not offenses:
        await interaction.response.send_message(f"✅ {user.mention} has no recorded moderation offenses in this server.", ephemeral=True)
        return

    active_count = sum(1 for o in offenses if o["status"] == "ACTIVE")
    pardoned_count = sum(1 for o in offenses if o["status"] == "PARDONED")

    body_lines = [
        f"## 📋 Infraction History — {user.display_name}",
        f"**Member**: {user.mention} (`{user.id}`)",
        f"**Active Infractions**: `{active_count}` | **Pardoned**: `{pardoned_count}`",
        f"*Showing the {len(offenses)} most recent offenses:*\n",
    ]

    for off in offenses:
        status_emoji = "🔴" if off["status"] == "ACTIVE" else ("🟢" if off["status"] == "PARDONED" else "⚫")
        created_str = discord_time(off["created_at"])
        clean_msg = off["message_content"].replace("```", "")[:120]

        body_lines.append(
            f"### {status_emoji} Offense #{off['id']} • {off['action_taken']} [{off['status']}]\n"
            f"• **Channel**: <#{off['channel_id']}> | **Date**: {created_str}\n"
            f"• **Classification**: `{off['classification']}` (Conf: `{off['confidence']:.1%}`)\n"
            f"• **Content**: ```{clean_msg}```"
        )

    container = create_container(
        body="\n".join(body_lines),
        accent_color=0xFEE75C if active_count > 0 else 0x57F287,
        thumbnail_url=user.display_avatar.url if user.display_avatar else None,
        footer_text=f"Server: {interaction.guild.name} • Offenses Record",
    )

    await interaction.response.send_message(view=create_container_view(container), ephemeral=True)


@bot.tree.command(name="pardon", description="Manually lift timeout and pardon a member's latest infraction.")
@app_commands.describe(user="The member to pardon")
@app_commands.checks.has_permissions(administrator=True)
async def pardon_user(interaction: discord.Interaction, user: discord.Member) -> None:
    """Manually pardon a user and store feedback in AI memory."""
    if not interaction.guild:
        return

    offenses = await db_instance.get_user_offenses(interaction.guild.id, user.id, limit=5)
    active_offenses = [o for o in offenses if o["status"] == "ACTIVE"]

    if not active_offenses:
        await interaction.response.send_message(f"ℹ️ {user.mention} does not have any active infractions to pardon.", ephemeral=True)
        return

    latest = active_offenses[0]

    # Lift timeout if active
    timeout_status = "No active timeout"
    if user.is_timed_out():
        try:
            timeout_status = "Timeout lifted"
            await user.timeout(None, reason=f"Manually pardoned by {interaction.user}")
        except Exception as exc:
            timeout_status = "⚠️ Could not lift the timeout. Check my permissions and role position"
            logger.warning("Could not lift timeout for %s: %s", user.id, exc)

    await db_instance.pardon_offense(latest["id"], interaction.user.id, notes="Manually pardoned via /pardon slash command")
    await interaction.response.send_message(
        f"✅ **Pardoned Offense #{latest['id']} for {user.mention}.**\n"
        f"• {timeout_status}.\n"
        f"• Infraction record marked as PARDONED.",
        ephemeral=True,
    )
    await moderator.notify(
        interaction.guild,
        await db_instance.get_guild_settings(interaction.guild.id),
        f"## 🟢 Offense #{latest['id']} pardoned\n"
        f"• **User**: {user.mention} (`{user.id}`)\n"
        f"• **Pardoned by**: {interaction.user.mention}\n"
        f"• **Original action**: {latest['action_taken']} ({latest['classification']})\n"
        f"• **Timeout**: {timeout_status}",
        0x57F287,
    )


@bot.tree.command(name="export-feedback", description="Export moderation feedback data (for AI tuning).")
@app_commands.describe(file_format="Format for the exported dataset (json or csv)")
@app_commands.checks.has_permissions(administrator=True)
async def export_feedback(
    interaction: discord.Interaction, file_format: Literal["json", "csv"] = "json"
) -> None:
    """Export feedback records for evaluating and refining moderation prompts."""
    if not interaction.guild:
        return

    records = await db_instance.get_feedback_records(interaction.guild.id, limit=500)
    if not records:
        await interaction.response.send_message("ℹ️ No feedback records found for this server.", ephemeral=True)
        return

    if file_format == "json":
        data_str = json.dumps(records, indent=2)
        file_bytes = io.BytesIO(data_str.encode("utf-8"))
        filename = f"feedback_guild_{interaction.guild.id}.json"
    else:
        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=list(records[0].keys()))
        writer.writeheader()
        writer.writerows(records)
        file_bytes = io.BytesIO(output.getvalue().encode("utf-8"))
        filename = f"feedback_guild_{interaction.guild.id}.csv"

    file_bytes.seek(0)
    discord_file = discord.File(fp=file_bytes, filename=filename)
    await interaction.response.send_message(
        f"📁 Exported **{len(records)}** feedback record(s) for AI evaluation.",
        file=discord_file,
        ephemeral=True,
    )


@bot.tree.command(name="mod-config", description="View current server moderation settings and AI status.")
@app_commands.checks.has_permissions(administrator=True)
async def mod_config(interaction: discord.Interaction) -> None:
    """View current guild settings and active false flag memory."""
    if not interaction.guild:
        return

    settings = await db_instance.get_guild_settings(interaction.guild.id)
    recent_flags = await db_instance.get_recent_false_flags(interaction.guild.id, limit=10)

    channel_mention = f"<#{settings.mod_log_channel_id}>" if settings.mod_log_channel_id else "*None (Server Audit Log only)*"

    body = (
        f"## ⚙️ Moderation Settings — {interaction.guild.name}\n\n"
        f"### 🛡️ Detection & Channels\n"
        f"• **Mod-Log Channel**: {channel_mention}\n"
        f"• **Tier 1 Threshold**: `{settings.tier1_threshold:.2f}`\n"
        f"• **Tier 2 Threshold**: `{settings.tier2_threshold:.2f}`\n\n"
        f"### ⏱️ Timeout Escalation\n"
        f"• **1st Timeout Duration**: `{settings.first_timeout_minutes}` mins (3rd Offense)\n"
        f"• **Subsequent Timeout**: `{settings.subsequent_timeout_minutes}` mins (4th+ Offenses)\n"
        f"• **AI Model**: `{settings.model_override or ai_client.model}`\n\n"
        f"### 🚫 Spam & Deletion Guards\n"
        f"• **Flood**: {f'`{settings.flood_messages}` messages in `{settings.flood_seconds}`s' if settings.flood_messages else 'off'}\n"
        f"• **Links**: {'approved sites only' if settings.link_guard else 'any safe link'}\n"
        f"• **Send-and-delete**: {f'`{settings.delete_limit}` in `{settings.delete_window_minutes}` min, warning then `{settings.delete_timeout_hours}`h timeout' if settings.delete_limit else 'off'}\n\n"
        f"### 🧠 AI In-Context Memory\n"
        f"**{len(recent_flags)}** active safe precedent(s) currently guiding AI checks in this server."
    )

    container = create_container(
        body=body,
        accent_color=0x5865F2,
        footer_text=f"Guild ID: {interaction.guild.id} • Configuration",
    )

    await interaction.response.send_message(view=create_container_view(container), ephemeral=True)


@bot.tree.command(
    name="profile",
    description="Build an AI behavioral dossier for a member (Noobness, Spam, Scam, Toxicity).",
)
@app_commands.describe(
    user="The member whose behavioral profile you want to inspect",
    message_count="Number of recent messages to analyze (10 to 100, default: 25)",
    channel="Optional specific channel to scrape if local cache is insufficient",
)
@app_commands.checks.has_permissions(moderate_members=True)
async def profile_user(
    interaction: discord.Interaction,
    user: discord.Member,
    message_count: app_commands.Range[int, 10, 100] = 25,
    channel: Optional[discord.TextChannel] = None,
) -> None:
    """Generate an AI behavioral profile for a member using local cache or targeted channel scrape."""
    if not interaction.guild:
        await interaction.response.send_message("❌ This command can only be used in a server.", ephemeral=True)
        return

    # Ephemeral deferral allows moderators to inspect privately without timing out
    await interaction.response.defer(ephemeral=True)

    guild_id = interaction.guild.id
    settings = await db_instance.get_guild_settings(guild_id)
    prior_offenses = await db_instance.get_user_offenses(guild_id, user.id, limit=10)

    # 1. If a specific channel was explicitly provided, scrape it directly and backfill
    if channel:
        perms = channel.permissions_for(interaction.guild.me)
        if not perms.read_message_history or not perms.view_channel:
            await interaction.followup.send(
                f"❌ The bot lacks `Read Message History` permission in {channel.mention}.",
                ephemeral=True,
            )
            return

        await scrape_channel_history(
            channel=channel,
            target_user_id=user.id,
            count=message_count,
            max_scan=300,
            db=db_instance,
        )

    # 2. Retrieve messages from local database
    messages = await db_instance.get_user_recent_messages(guild_id, user.id, limit=message_count)

    # 3. If no messages exist in DB, offer interactive channel dropdown fallback
    if not messages:
        fallback_view = ChannelSelectFallbackView(
            target_member=user,
            requested_count=message_count,
            client=ai_client,
            db=db_instance,
            existing_cached_count=0,
        )
        await interaction.followup.send(
            f"ℹ️ **No cached messages found for {user.mention}** in local database.\n"
            f"Please select a channel from the dropdown below where {user.display_name} has been active to fetch their history:",
            view=fallback_view,
            ephemeral=True,
        )
        return

    # 4. Generate AI profile
    profile = await evaluate_user_profile(
        client=ai_client,
        member=user,
        messages=messages,
        prior_offenses=prior_offenses,
        model=settings.model_override,
    )

    report_view = ProfileReportView(
        profile=profile,
        target_member=user,
        client=ai_client,
        guild=interaction.guild,
        db=db_instance,
        requested_count=message_count,
    )

    notice = None
    if len(messages) < message_count and not channel:
        notice = f"-# *(Note: Found only `{len(messages)}/{message_count}` messages in local cache. Use 'Scan Another Channel' below to pull more.)*"

    report_view = ProfileReportView(
        profile=profile,
        target_member=user,
        client=ai_client,
        guild=interaction.guild,
        db=db_instance,
        requested_count=message_count,
        notice=notice,
    )

    await interaction.followup.send(
        view=report_view,
        ephemeral=True,
    )


@bot.tree.context_menu(name="Generate AI Profile")
@app_commands.checks.has_permissions(moderate_members=True)
async def profile_user_context(interaction: discord.Interaction, user: discord.Member) -> None:
    """Right-click context menu shortcut to generate an AI profile for a member."""
    if not interaction.guild:
        await interaction.response.send_message("❌ This action can only be used in a server.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    guild_id = interaction.guild.id
    settings = await db_instance.get_guild_settings(guild_id)
    prior_offenses = await db_instance.get_user_offenses(guild_id, user.id, limit=10)
    messages = await db_instance.get_user_recent_messages(guild_id, user.id, limit=25)

    if not messages:
        fallback_view = ChannelSelectFallbackView(
            target_member=user,
            requested_count=25,
            client=ai_client,
            db=db_instance,
            existing_cached_count=0,
        )
        await interaction.followup.send(
            f"ℹ️ **No cached messages found for {user.mention}** in local database.\n"
            f"Please select a channel below to fetch their history:",
            view=fallback_view,
            ephemeral=True,
        )
        return

    profile = await evaluate_user_profile(
        client=ai_client,
        member=user,
        messages=messages,
        prior_offenses=prior_offenses,
        model=settings.model_override,
    )

    report_view = ProfileReportView(
        profile=profile,
        target_member=user,
        client=ai_client,
        guild=interaction.guild,
        db=db_instance,
        requested_count=25,
    )

    await interaction.followup.send(view=report_view, ephemeral=True)


@bot.tree.command(name="help", description="List all available moderation and administration commands.")
@app_commands.checks.has_permissions(moderate_members=True)
async def help_command(interaction: discord.Interaction) -> None:
    """Show available bot commands and descriptions for staff."""
    if not interaction.guild:
        await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
        return

    body = (
        "## 🛡️ Moderation Commands Reference\n"
        "Available commands for server moderators and administrators:\n\n"
        "### 👥 Member Intelligence\n"
        "• `/profile` — Build an AI behavioral profile from recent messages.\n"
        "• `/user-offenses` — View a member's past infraction timeline.\n\n"
        "### ⚖️ Moderation Actions\n"
        "• `/pardon` — Lift timeout and pardon a member's latest infraction.\n\n"
        "### ⚙️ Configuration (Administrator)\n"
        "• `/set-mod-log` — Set the channel for moderation alerts.\n"
        "• `/unset-mod-log` — Remove the moderation alert channel.\n"
        "• `/set-timeouts` — Configure timeout durations for offenses.\n"
        "• `/set-thresholds` — Adjust AI detection sensitivity.\n"
        "• `/set-flood-guard` — Set the message flood limit.\n"
        "• `/set-delete-guard` — Time out members who keep sending and deleting.\n"
        "• `/set-link-guard` — Allow only approved sites, or any safe link.\n"
        "• `/allow-site` — Allow links to a site.\n"
        "• `/quota` — View today's AI quota usage.\n"
        "• `/mod-config` — View current server moderation settings.\n"
        "• `/export-feedback` — Export false flags and threat logs.\n\n"
        "### ⚡ Shortcuts\n"
        "• Right-click user -> **Apps** -> **Generate AI Profile**"
    )

    container = create_container(
        body=body,
        accent_color=0x5865F2,
        footer_text="S1 Discord Moderator • Staff Reference Guide",
    )

    await interaction.response.send_message(view=create_container_view(container), ephemeral=True)


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
    """Handle application command permission errors gracefully."""
    if isinstance(error, app_commands.MissingPermissions):
        perms = ", ".join(error.missing_permissions)
        await interaction.response.send_message(
            f"❌ You do not have the required permissions (`{perms}`) to use this command.",
            ephemeral=True,
        )
    else:
        logger.error("Command error in %s: %s", interaction.command.name if interaction.command else "unknown", error)
        if not interaction.response.is_done():
            await interaction.response.send_message(f"❌ An error occurred while executing the command: {error}", ephemeral=True)


def main() -> None:
    """Main startup script."""
    if not config.DISCORD_TOKEN:
        logger.error("DISCORD_TOKEN environment variable is not set. Please update .env.")
        sys.exit(1)
    if not (config.GEMINI_API_KEY or config.TYPESAFE_API_KEY):
        logger.warning("No AI key is set. Add GEMINI_API_KEY to .env; until then only the local guards work.")
    if config.MODERATE_STAFF:
        logger.warning("MODERATE_STAFF is on: staff are moderated like everyone else.")
    logger.info("AI provider: %s (%s)", config.AI_PROVIDER, ai_client.model)

    bot.run(config.DISCORD_TOKEN)


if __name__ == "__main__":
    main()
