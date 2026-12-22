"""Moderation engine: AI classification, flood control and send-then-delete detection.

Handles:
1. Context extraction & dynamic false-flag in-context learning injection.
2. 4-Stage Progressive Escalation (Offense 1-2: Warning DMs, Offense 3: 10m Timeout, Offense 4+: 1h Timeout).
3. Dual audit logging: native Discord Server Audit Logs + dedicated #mod-log channel.
4. Interactive Admin-only Discord UI views with two-step ephemeral confirmation (Pardon).
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

import discord
from discord import ui

from database import Database, GuildSettings, db_instance
from typesafe import AsyncTypeSafe, Choice, Noul, TypeSafeEvaluationResponse
from classifier import LINK_THRESHOLD, ClassifierOverloaded, MessageClassifier
from container import create_container, create_container_view
from gemini import ContentBlocked
from guards import (
    GENTLE_LINK_REMOVALS,
    LINK,
    AuditLogUnavailable,
    DeleteGuard,
    FloodDetector,
    FloodHit,
    delete_timeout_minutes,
    is_risky,
    is_staff,
    is_trivial,
    unknown_sites,
)
from quota import QuotaExhausted

logger = logging.getLogger("moderator")


def build_state_summary(message: discord.Message, recent_false_flags: Optional[List[str]] = None) -> str:
    """Build a structured state string for AI evaluation."""
    now = datetime.datetime.now(datetime.timezone.utc)
    account_age_days = (now - message.author.created_at).days
    has_external_link = "http://" in message.content.lower() or "https://" in message.content.lower()
    channel_name = getattr(message.channel, "name", "unknown")
    channel_id = message.channel.id

    state_lines = [
        "=== DISCORD MESSAGE CONTEXT ===",
        f"Author ID: {message.author.id}",
        f"Account Age (Days): {account_age_days}",
        f"External Link Indicator: {has_external_link}",
        f"Channel: #{channel_name} (ID: {channel_id})",
    ]

    if recent_false_flags:
        state_lines.append("\n=== RECENT SERVER SAFE PRECEDENTS (FALSE POSITIVES TO LEARN FROM) ===")
        for idx, flag in enumerate(recent_false_flags, 1):
            clean_flag = flag.replace("\n", " ").strip()
            state_lines.append(f"Precedent #{idx}: {clean_flag}")

    state_lines.extend([
        "\n=== MESSAGE EVALUATION TARGET ===",
        message.content,
    ])

    return "\n".join(state_lines)


async def send_user_dm(
    member: discord.Member,
    content_item: discord.ui.Container | discord.ui.LayoutView | discord.Embed,
) -> bool:
    """Safely deliver a direct warning message to a user, handling closed DMs gracefully."""
    try:
        if isinstance(content_item, discord.ui.Container):
            view = create_container_view(content_item)
            await member.send(view=view)
        elif isinstance(content_item, discord.ui.LayoutView):
            await member.send(view=content_item)
        elif isinstance(content_item, discord.Embed):
            await member.send(embed=content_item)
        else:
            await member.send(content=str(content_item))
        return True
    except (discord.Forbidden, discord.HTTPException) as exc:
        logger.warning("Could not send DM to user %s (%s): %s", member.id, member.name, exc)
        return False


class PardonConfirmView(ui.View):
    """Two-step ephemeral confirmation view for pardoning an offense."""

    def __init__(
        self,
        offense_id: int,
        user_id: int,
        guild_id: int,
        parent_message: discord.Message,
        db: Database,
    ) -> None:
        super().__init__(timeout=60)
        self.offense_id = offense_id
        self.user_id = user_id
        self.guild_id = guild_id
        self.parent_message = parent_message
        self.db = db

    @ui.button(label="Confirm Pardon", style=discord.ButtonStyle.success, emoji="✅")
    async def confirm_pardon(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ Only administrators can confirm a pardon.", ephemeral=True)
            return

        guild = interaction.guild
        if guild:
            member = guild.get_member(self.user_id)
            if member:
                try:
                    await member.timeout(
                        None,
                        reason=f"False Flag: Pardoned by Admin {interaction.user} ({interaction.user.id})",
                    )
                except Exception as exc:
                    logger.warning("Failed to lift timeout for user %s: %s", self.user_id, exc)

        # Update database record
        await self.db.pardon_offense(self.offense_id, interaction.user.id)

        # Update original mod-log message
        try:
            timestamp = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
            resolved_container = create_container(
                body=(
                    f"## 🟢 [PARDONED AS FALSE FLAG] Moderation Alert\n"
                    f"**Offense ID**: `#{self.offense_id}` | **Target User**: <@{self.user_id}>\n\n"
                    f"### 📝 Resolution\n"
                    f"Pardoned by {interaction.user.mention} (<t:{timestamp}:R>).\n"
                    f"*Precedent saved to improve AI runtime memory.*"
                ),
                accent_color=0x57F287,
                footer_text=f"Offense ID: #{self.offense_id} • S1 Discord Moderator • Pardoned",
            )
            resolved_view = create_container_view(resolved_container)
            if self.parent_message.embeds:
                old_embed = self.parent_message.embeds[0]
                resolved_embed = old_embed.copy()
                resolved_embed.color = discord.Color.green()
                resolved_embed.title = f"🟢 [PARDONED AS FALSE FLAG] {old_embed.title or 'Moderation Alert'}"
                resolved_embed.add_field(
                    name="Resolution",
                    value=f"Pardoned by {interaction.user.mention} (<t:{timestamp}:R>).\n"
                          f"*Precedent saved to improve AI runtime memory.*",
                    inline=False,
                )
                await self.parent_message.edit(embed=resolved_embed, view=resolved_view)
            else:
                await self.parent_message.edit(view=resolved_view)
        except Exception as exc:
            logger.warning("Could not update parent mod-log message: %s", exc)

        await interaction.response.edit_message(
            content="✅ **Successfully Pardoned!** The user's timeout has been lifted, the offense has been pardoned, "
                    "and this example has been added to AI's in-context memory for this server.",
            view=None,
        )

    @ui.button(label="Cancel", style=discord.ButtonStyle.secondary, emoji="✖️")
    async def cancel_pardon(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await interaction.response.edit_message(content="Action cancelled. No changes were made.", view=None)


class ModLogButton(
    ui.DynamicItem[ui.Button],
    template=r"modlog:pardon:(?P<offense>\d+):(?P<user>\d+)",
):
    """Mod-log button whose custom_id holds its state, so it still works after a restart."""

    def __init__(
        self, offense_id: int, user_id: int, db: Optional[Database] = None
    ) -> None:
        super().__init__(
            ui.Button(
                label="Pardon (False Flag)",
                style=discord.ButtonStyle.success,
                emoji="🟢",
                custom_id=f"modlog:pardon:{offense_id}:{user_id}",
            )
        )
        self.offense_id = offense_id
        self.user_id = user_id
        self.db = db or db_instance

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: ui.Button, match: re.Match[str]
    ) -> "ModLogButton":
        return cls(int(match["offense"]), int(match["user"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ Only server administrators can pardon moderation offenses.", ephemeral=True)
            return

        confirm_view = PardonConfirmView(
            offense_id=self.offense_id,
            user_id=self.user_id,
            guild_id=interaction.guild_id or 0,
            parent_message=interaction.message,
            db=self.db,
        )
        await interaction.response.send_message(
            content="⚠️ **Confirm False Flag Pardon**\n"
                    f"Are you sure you want to pardon <@{self.user_id}>?\n"
                    "• Lifts any active timeout.\n"
                    "• Clears the offense from active record.\n"
                    "• Injects this message into AI's runtime memory to prevent future false flags.",
            view=confirm_view,
            ephemeral=True,
        )


class ModLogActionView(ui.LayoutView):
    """Action view attached to #mod-log Components v2 Container, restricted strictly to Administrators."""

    def __init__(
        self,
        offense_id: int,
        user_id: int,
        guild_id: int,
        container: Optional[discord.ui.Container] = None,
        db: Database = db_instance,
    ) -> None:
        super().__init__(timeout=None)  # Persistent view
        self.offense_id = offense_id
        self.user_id = user_id
        self.guild_id = guild_id
        self.container = container
        self.db = db

        if self.container is not None:
            self.add_item(self.container)

        self.pardon_button = ModLogButton(offense_id, user_id, db)

        action_row = ui.ActionRow()
        action_row.add_item(self.pardon_button)
        self.add_item(action_row)


class MessageModerator:
    """Core message moderation pipeline integrating AI and progressive escalation."""

    def __init__(
        self,
        client: AsyncTypeSafe,
        db: Database = db_instance,
        consecutive_failure_threshold: int = 3,
        classifier: Optional[MessageClassifier] = None,
        moderate_staff: bool = False,
    ) -> None:
        self.moderate_staff = moderate_staff
        self.classifier = classifier
        self.flood = FloodDetector()
        self.delete_guard = DeleteGuard(db)
        self.audit_log_delay = 2.0  # audit entries can arrive just after the delete event
        self._delete_locks: Dict[Tuple[int, int], asyncio.Lock] = {}
        self._quota_notice_day: Dict[int, str] = {}
        self._audit_warned: set[int] = set()
        self._last_failure: Dict[int, Exception] = {}
        self.client = client
        self.db = db
        self.consecutive_failure_threshold = consecutive_failure_threshold
        self._guild_consecutive_failures: Dict[int, int] = {}
        self._guild_outage_alerted: Dict[int, bool] = {}

    async def _handle_evaluation_failure(
        self, guild: discord.Guild, settings: GuildSettings, exc: Exception
    ) -> None:
        """Track consecutive failures and notify mod-log channel once threshold is reached."""
        # Messages in one batch share one exception; count the failed request once.
        if self.classifier and self._last_failure.get(guild.id) is exc:
            return
        self._last_failure[guild.id] = exc
        failures = self._guild_consecutive_failures.get(guild.id, 0) + 1
        self._guild_consecutive_failures[guild.id] = failures

        if failures >= self.consecutive_failure_threshold and not self._guild_outage_alerted.get(guild.id, False):
            self._guild_outage_alerted[guild.id] = True
            logger.warning(
                "Guild %s reached %s consecutive AI evaluation failures. Dispatching outage warning.",
                guild.id,
                failures,
            )
            if settings.mod_log_channel_id:
                mod_channel = guild.get_channel(settings.mod_log_channel_id)
                if mod_channel and isinstance(mod_channel, discord.TextChannel):
                    bot_member = guild.me
                    perms = mod_channel.permissions_for(bot_member)
                    if perms.view_channel and perms.send_messages:
                        error_type = type(exc).__name__
                        error_detail = str(exc)[:200]
                        outage_body = (
                            "## ⚠️ AI Moderation Service Outage\n"
                            f"Automated moderation has failed for **{failures} consecutive messages**.\n\n"
                            "• **Status**: Failing Open (messages are allowed through unmoderated to prevent false deletions)\n"
                            f"• **Last Error**: `{error_type}`: {error_detail}\n\n"
                            "Please verify your AI provider's API key and system status. "
                            "A recovery notice will be posted here once evaluations succeed again."
                        )
                        container = create_container(
                            body=outage_body,
                            accent_color=0xED4245,
                            footer_text="AI Outage Alert • S1 Discord Moderator",
                        )
                        view = create_container_view(container)
                        try:
                            await mod_channel.send(view=view)
                        except Exception as send_exc:
                            logger.warning("Could not send outage warning to mod-log channel %s: %s", mod_channel.id, send_exc)

    async def _handle_evaluation_success(
        self, guild: discord.Guild, settings: GuildSettings
    ) -> None:
        """Reset consecutive failures and notify mod-log if recovering from an outage."""
        was_alerted = self._guild_outage_alerted.get(guild.id, False)
        self._guild_consecutive_failures[guild.id] = 0

        if was_alerted:
            self._guild_outage_alerted[guild.id] = False
            logger.info("AI evaluation recovered for guild %s. Dispatching recovery notice.", guild.id)
            if settings.mod_log_channel_id:
                mod_channel = guild.get_channel(settings.mod_log_channel_id)
                if mod_channel and isinstance(mod_channel, discord.TextChannel):
                    bot_member = guild.me
                    perms = mod_channel.permissions_for(bot_member)
                    if perms.view_channel and perms.send_messages:
                        recovery_body = (
                            "## ✅ AI Moderation Service Restored\n"
                            "AI message evaluations are succeeding normally again.\n\n"
                            "• **Status**: Operational\n"
                            "• **Automated Moderation**: Active"
                        )
                        container = create_container(
                            body=recovery_body,
                            accent_color=0x57F287,
                            footer_text="AI Status Restored • S1 Discord Moderator",
                        )
                        view = create_container_view(container)
                        try:
                            await mod_channel.send(view=view)
                        except Exception as send_exc:
                            logger.warning("Could not send recovery notice to mod-log channel %s: %s", mod_channel.id, send_exc)

    async def evaluate_message(
        self, message: discord.Message, settings: GuildSettings
    ) -> Tuple[Optional[TypeSafeEvaluationResponse], Optional[str]]:
        """Call S1 Discord Moderator with dynamic in-context precedents."""
        recent_false_flags = await self.db.get_recent_false_flags(message.guild.id, limit=5)
        state_summary = build_state_summary(message, recent_false_flags)

        choice_criteria: Dict[str, Any] = {
            "LEGITIMATE": {
                "description": "Safe, legitimate, ordinary community conversation, questions, or approved links.",
            },
            "SPAM": "Repetitive promotional messages, unsolicited advertisements, commercial links, or copypasta spam.",
            "SCAM_LINK": "Malicious phishing attempts, fake Steam/Discord Nitro giveaways, wallet drainers, credential stealers, or scam URLs.",
        }
        if recent_false_flags:
            choice_criteria["LEGITIMATE"]["known_safe_precedents"] = recent_false_flags

        questions = [
            Choice(
                id="spam_classification",
                options=["LEGITIMATE", "SPAM", "SCAM_LINK"],
                description="Classify if the message content is legitimate, general spam, or a dangerous scam/phishing link.",
                criteria=choice_criteria,
            ),
            # Note: High scores on requires_immediate_ban escalate the infraction to Tier 1
            # so moderators can decide whether to ban.
            # Automated bans are never unassisted; punishment decisions remain strictly administrator-governed.
            Noul(
                id="requires_immediate_ban",
                description="Is this an explicit malicious scam attempt that warrants immediate administrative ban review?",
            ),
        ]

        target_model = settings.model_override or getattr(self.client, "model", "jev-latest")
        response = await self.client.evaluate(state=state_summary, questions=questions, model=target_model)
        return response, state_summary

    # -- shared helpers -----------------------------------------------------

    def _exempt(self, member: discord.Member) -> bool:
        return is_staff(member) and not self.moderate_staff

    def _mod_channel(
        self, guild: discord.Guild, settings: GuildSettings
    ) -> Optional[discord.TextChannel]:
        if not settings.mod_log_channel_id:
            return None
        channel = guild.get_channel(settings.mod_log_channel_id)
        if not isinstance(channel, discord.TextChannel):
            return None
        perms = channel.permissions_for(guild.me)
        return channel if perms.view_channel and perms.send_messages else None

    async def notify(
        self, guild: discord.Guild, settings: GuildSettings, body: str, color: int = 0xFEE75C
    ) -> None:
        channel = self._mod_channel(guild, settings)
        if channel is None:
            return
        try:
            await channel.send(
                view=create_container_view(create_container(body=body, accent_color=color))
            )
        except discord.HTTPException as exc:
            logger.warning("Could not post notice in guild %s: %s", guild.id, exc)

    async def _delete(self, message: discord.Message) -> None:
        self.delete_guard.ignore(message.id)
        try:
            await message.delete()
        except discord.NotFound:
            pass
        except discord.HTTPException as exc:
            logger.warning("Could not delete message %s: %s", message.id, exc)

    async def _punish_rule(
        self,
        *,
        guild: discord.Guild,
        settings: GuildSettings,
        member: discord.Member,
        channel_id: int,
        classification: str,
        title: str,
        reason: str,
        minutes: int,
        evidence: str,
        dm_advice: str,
        log_note: str = "",
    ) -> None:
        """Time a member out for breaking a local rule, record it, and alert moderators."""
        until = discord.utils.utcnow() + datetime.timedelta(minutes=minutes)
        applied = True
        try:
            await member.timeout(until, reason=f"{title}: {reason}"[:500])
        except discord.HTTPException as exc:
            applied = False
            logger.warning("Failed to time out %s: %s", member.id, exc)

        ends = f"<t:{int(until.timestamp())}:R>"
        evidence = evidence.replace("```", "")
        heading = f"⏱️ You were timed out in {guild.name}" if applied else f"⚠️ Warning from {guild.name}"
        ends_line = f"**Ends**: {ends}\n" if applied else ""
        dm_delivered = await send_user_dm(
            member,
            create_container(
                body=(
                    f"## {heading}\n"
                    f"**Reason**: {reason}.\n{ends_line}\n{dm_advice}\n"
                    "If this was a mistake, contact a server administrator."
                ),
                accent_color=0xED4245,
            ),
        )
        offense_id, _ = await self.db.record_offense(
            guild_id=guild.id,
            user_id=member.id,
            channel_id=channel_id,
            message_content=evidence[:2000],
            state_summary=reason,
            classification=classification,
            confidence=1.0,
            noul=0.0,
            action_taken=f"TIMEOUT_{minutes}M" if applied else "TIMEOUT_FAILED",
        )
        channel = self._mod_channel(guild, settings)
        if channel is None:
            return
        outcome = (
            f"Timed out, ends {ends}"
            if applied
            else "⚠️ **Timeout failed.** Discord doesn't allow it for admins or the owner. Otherwise, check my Moderate Members permission and role position"
        )
        alert = create_container(
            body=(
                f"## 🛡️ {title}\n"
                f"• **User**: {member.mention} (`{member.id}`)\n"
                f"• **Reason**: {reason}\n"
                f"• **Action**: {outcome}\n"
                f"• **DM**: {'Delivered' if dm_delivered else 'Not delivered'}\n\n"
                f"**Messages**:\n```{evidence[:900] or '(no text)'}```\n{log_note}"
            ),
            accent_color=0xED4245,
            footer_text=f"Offense ID: #{offense_id}",
        )
        try:
            await channel.send(
                view=ModLogActionView(offense_id, member.id, guild.id, alert, self.db)
            )
        except discord.HTTPException as exc:
            logger.warning("Could not send alert in guild %s: %s", guild.id, exc)

    # -- flooding -----------------------------------------------------------

    async def _handle_flood(
        self, message: discord.Message, settings: GuildSettings, hit: FloodHit
    ) -> None:
        if hit.repeat:
            await self._delete(message)
            return
        prior = await self.db.get_active_offense_count(message.guild.id, message.author.id)
        minutes = (
            settings.subsequent_timeout_minutes if prior else settings.first_timeout_minutes
        )
        await self._punish_rule(
            guild=message.guild,
            settings=settings,
            member=message.author,
            channel_id=message.channel.id,
            classification="FLOOD",
            title="Spam flood",
            reason=f"Sent {hit.reason}",
            minutes=minutes,
            evidence="\n".join(m.content[:150] for m in hit.messages),
            dm_advice="Please slow down and don't repeat messages.",
            log_note="These were removed, along with anything else they post in the next 30 seconds.",
        )
        for flooded in hit.messages:
            await self._delete(flooded)

    # -- send-then-delete ---------------------------------------------------

    async def handle_delete(
        self, guild: discord.Guild, channel_id: int, message_id: int
    ) -> bool:
        """React to one deleted message. Returns True if the author was punished."""
        settings = await self.db.get_guild_settings(guild.id)
        if settings.delete_limit <= 0:
            return False
        user_id = await self.delete_guard.author_of(message_id)
        member = guild.get_member(user_id) if user_id else None
        if member is None or member.bot or self._exempt(member) or member.is_timed_out():
            return False
        if not await self.delete_guard.record(guild.id, channel_id, message_id, member.id):
            return False
        if not await self.delete_guard.over_limit(guild.id, member.id, settings):
            return False

        key = (guild.id, member.id)
        lock = self._delete_locks.setdefault(key, asyncio.Lock())
        try:
            async with lock:
                await asyncio.sleep(self.audit_log_delay)
                try:
                    await self.delete_guard.discount_moderator_deletes(guild, member.id)
                except AuditLogUnavailable:
                    await self._warn_audit_log(guild, settings, member)
                    return False
                found = await self.delete_guard.over_limit(guild.id, member.id, settings)
                if not found:
                    return False
                reason, deleted = found
                prior = await self.db.count_active_by_class(guild.id, member.id, "DELETE_ABUSE")
                await self.db.mark_deletions_punished(guild.id, member.id)
                await self._punish_rule(
                    guild=guild,
                    settings=settings,
                    member=member,
                    channel_id=channel_id,
                    classification="DELETE_ABUSE",
                    title="Repeated send-and-delete" + ("" if prior else " (warning)"),
                    reason=reason,
                    minutes=delete_timeout_minutes(settings.delete_timeout_hours, prior),
                    evidence="\n".join(
                        (row["content"] or "(no text)")[:150] for row in deleted[-8:]
                    ),
                    dm_advice=(
                        "Posting messages and quickly deleting them isn't allowed here."
                        if prior
                        else "⚠️ **This is your warning.** Stop posting messages and quickly "
                        "deleting them. If you do it again, you will be banned."
                    ),
                )
                return True
        finally:
            if not lock.locked():
                self._delete_locks.pop(key, None)

    async def _warn_audit_log(
        self, guild: discord.Guild, settings: GuildSettings, member: discord.Member
    ) -> None:
        if guild.id in self._audit_warned:
            return
        self._audit_warned.add(guild.id)
        await self.notify(
            guild,
            settings,
            "## ⚠️ I need the View Audit Log permission\n"
            f"Many of {member.mention}'s messages were just deleted, but without that permission "
            "I can't tell whether they or a moderator deleted them, so I took no action.",
        )

    # -- links that aren't scams --------------------------------------------

    async def _check_links(
        self, message: discord.Message, settings: GuildSettings, promotion: bool = False
    ) -> Optional[str]:
        """Remove links that are harmless but not allowed, without punishing the member.

        Returns None if there is nothing to do, "removed" if handled gently, or "repeat" if
        the member has had enough reminders today and it should count as an offense.
        """
        if (
            not settings.link_guard
            or self._exempt(message.author)
            or not LINK.search(message.content)
        ):
            return None
        guild, member = message.guild, message.author
        sites = unknown_sites(message.content, await self.db.get_allowed_sites(guild.id))
        if not sites and not promotion:
            return None
        reminders = await self.db.count_link_notices_today(guild.id, member.id)
        if reminders >= GENTLE_LINK_REMOVALS:
            return "repeat"

        reason = "looks like self-promotion" if promotion else f"site not allowed: {sites[0]}"
        await self._delete(message)
        await self.db.record_offense(
            guild_id=guild.id,
            user_id=member.id,
            channel_id=message.channel.id,
            message_content=message.content,
            state_summary=reason,
            classification="LINK",
            confidence=1.0,
            noul=0.0,
            action_taken="LINK_REMOVED",
            status="NOTICE",
        )
        try:
            await message.channel.send(
                f"🔗 {member.mention}, I removed your message because it had a link that isn't "
                "allowed here. You're not in trouble, but please don't post links like that. "
                "If it's useful, ask a moderator to share it.",
                allowed_mentions=discord.AllowedMentions(users=[member]),
            )
        except discord.HTTPException as exc:
            logger.warning("Could not post link notice in %s: %s", message.channel.id, exc)
        text = message.content.replace("```", "")[:900]
        await self.notify(
            guild,
            settings,
            "## 🔗 Link removed (no offense recorded)\n"
            f"• **User**: {member.mention} (`{member.id}`)\n"
            f"• **Channel**: {message.channel.mention}\n"
            f"• **Reason**: {reason}\n"
            f"• **Reminders today**: {reminders + 1} of {GENTLE_LINK_REMOVALS}\n\n"
            f"**Message**:\n```{text}```",
            0x5865F2,
        )
        return "removed"

    # -- AI moderation ------------------------------------------------------

    async def _classify(
        self, message: discord.Message, settings: GuildSettings
    ) -> Optional[Tuple[str, float, float, float, str]]:
        """Return (choice, confidence, threat probability, ban urgency, state) or None."""
        if self.classifier is None:
            response, state = await self.evaluate_message(message, settings)
            spam = response.questions.get("spam_classification") if response else None
            if not spam:
                return None
            ban = response.questions.get("requires_immediate_ban")
            choice = spam.choice or "LEGITIMATE"
            probs = spam.probabilities
            if "SPAM" in probs or "SCAM_LINK" in probs:
                threat = probs.get("SPAM", 0.0) + probs.get("SCAM_LINK", 0.0)
            else:
                threat = spam.confidence if choice in ("SPAM", "SCAM_LINK") else 0.0
            return choice, spam.confidence, threat, ban.noul if ban else 0.0, state or ""

        age = discord.utils.utcnow() - message.author.created_at
        verdict = await self.classifier.classify(
            message.guild.id,
            message.content,
            new_account=age.days < 7,
            urgent=is_risky(message.content),
            precedents=await self.db.get_recent_false_flags(message.guild.id, limit=5),
            confirm_at=settings.tier2_threshold,
            model=settings.model_override,
        )
        flagged = verdict.choice != "LEGITIMATE" and verdict.threat >= settings.tier2_threshold
        # Staff may need to quote a scam link when warning members.
        if (
            not flagged
            and verdict.link_risk >= LINK_THRESHOLD
            and not self._exempt(message.author)
        ):
            return "HIDDEN_SCAM_LINK", verdict.link_risk, verdict.link_risk, 0.0, ""
        # Scam probability doubles as ban urgency, which saves a second question.
        urgency = verdict.probabilities.get("SCAM_LINK", 0.0)
        return verdict.choice, verdict.confidence, verdict.threat, urgency, ""

    async def _notify_quota(self, guild: discord.Guild, settings: GuildSettings) -> None:
        governor = self.classifier.governor
        if self._quota_notice_day.get(guild.id) == governor.day():
            return
        self._quota_notice_day[guild.id] = governor.day()
        await self.notify(
            guild,
            settings,
            "## ⏳ Today's AI quota is used up\n"
            f"AI checks resume <t:{int(governor.reset_at())}:R>. Messages are allowed through "
            "until then. The flood, send-and-delete and link guards don't need AI and stay active.\n"
            "The last 5% of the quota is kept for messages with links or mass pings.",
        )

    async def handle_message(self, message: discord.Message, edited: bool = False) -> bool:
        """Process a message through the moderation pipeline.

        Returns True if a moderation action was taken (message deleted),
        or False if message was allowed through (Tier 3 or error).
        """
        if message.author.bot or not message.guild:
            return False
        guild = message.guild
        self.delete_guard.remember(message.id, message.author.id)
        settings = await self.db.get_guild_settings(guild.id)
        staff = self._exempt(message.author)

        if not staff and not edited and isinstance(message.author, discord.Member):
            hit = self.flood.track(
                guild.id, message, settings.flood_messages, settings.flood_seconds
            )
            if hit:
                await self._handle_flood(message, settings, hit)
                return True

        if self.classifier:
            # Staff are only checked for links and mass pings, in case of a stolen account.
            if is_trivial(message.content) or (staff and not is_risky(message.content)):
                return False

        try:
            result = await self._classify(message, settings)
        except QuotaExhausted:
            await self._notify_quota(guild, settings)
            return bool(await self._check_links(message, settings))
        except ClassifierOverloaded:
            logger.warning("Message %s was not checked: AI queue is full", message.id)
            return bool(await self._check_links(message, settings))
        except ContentBlocked:
            await self.notify(
                guild,
                settings,
                "## 👀 Please review a message\n"
                f"Google's safety filter refused to classify {message.jump_url} by "
                f"{message.author.mention}. I took no action.",
            )
            return False
        except Exception as exc:
            logger.exception("AI evaluation failed for message %s: %s", message.id, exc)
            await self._handle_evaluation_failure(guild, settings, exc)
            return bool(await self._check_links(message, settings))

        if result is None:
            return False
        await self._handle_evaluation_success(guild, settings)
        choice, confidence, threat_prob, noul, state_summary = result

        # Scams go straight to the offense ladder. Other links are removed gently first.
        flagged = choice != "LEGITIMATE" and threat_prob >= settings.tier2_threshold
        promotion = choice == "SPAM" and flagged
        if noul < settings.tier1_threshold and (promotion or not flagged):
            links = await self._check_links(message, settings, promotion)
            if links == "removed":
                return True
            if links == "repeat":
                choice, confidence, threat_prob, noul = "REPEATED_LINKS", 1.0, 1.0, 0.0

        # Tier Decision Logic: use threat_prob for sensitivity thresholds
        is_tier1 = (threat_prob >= settings.tier1_threshold and choice in ["SPAM", "SCAM_LINK"]) or (noul >= settings.tier1_threshold)
        is_tier2 = (settings.tier2_threshold <= threat_prob < settings.tier1_threshold and choice in ["SPAM", "SCAM_LINK"]) and not is_tier1

        hidden_link = choice == "HIDDEN_SCAM_LINK"
        repeated_links = choice == "REPEATED_LINKS"
        if hidden_link or repeated_links:  # always acted on, but with the milder label
            is_tier1, is_tier2 = False, True

        # Tier 3 — Low Confidence / Legitimate: Allow through
        if not is_tier1 and not is_tier2:
            return False

        # 5. Execute Action: Delete message immediately with Audit Log reason
        tier_label = "Tier 1 (High Threat)" if is_tier1 else "Tier 2 (Medium Threat)"
        audit_reason = f"AI {tier_label}: {choice} (Threat: {threat_prob:.2f}, Conf: {confidence:.2f}, Noul: {noul:.2f})"
        await self._delete(message)

        # 6. Progressive Escalation Ladder based on user's active offense count
        prior_active_count = await self.db.get_active_offense_count(guild.id, message.author.id)
        current_offense_num = prior_active_count + 1

        action_taken = ""
        timeout_minutes = 0
        accent_color = 0xED4245 if is_tier1 else 0xE67E22

        if current_offense_num == 1:
            action_taken = "WARN_1_DM"
            warning_headline = (
                "⚠️ **First Warning**: Your message was flagged by automated moderation for spam/scam and removed.\n"
                "Please review the server rules. Continued infractions will result in temporary timeouts and bans."
            )
        elif current_offense_num == 2:
            action_taken = "WARN_2_DM"
            warning_headline = (
                "⚠️ **Final Warning**: This is your **2nd moderation infraction** in this server.\n"
                "Any subsequent violations will result in immediate timeouts."
            )
        elif current_offense_num == 3:
            timeout_minutes = settings.first_timeout_minutes
            action_taken = f"TIMEOUT_{timeout_minutes}M"
            warning_headline = (
                f"⏱️ **Timeout Applied (3rd Infraction)**: You have been placed on a **{timeout_minutes}-minute timeout**.\n"
                "Further violations will trigger longer timeouts or a permanent server ban."
            )
        else:
            timeout_minutes = settings.subsequent_timeout_minutes
            action_taken = f"TIMEOUT_{timeout_minutes}M"
            warning_headline = (
                f"⏱️ **Extended Timeout Applied ({current_offense_num}th Infraction)**: You have been placed on a **{timeout_minutes}-minute timeout**.\n"
                "Please contact a server administrator if you believe this was an error."
            )

        if hidden_link:
            warning_headline += (
                "\n\nYour message contained a link that looks like a scam. If you were asking about "
                "it or reporting it, that's fine, but please leave the link out or send it to a "
                "moderator privately."
            )

        if repeated_links:
            warning_headline += (
                f"\n\nYou were reminded {GENTLE_LINK_REMOVALS} times today not to post links here."
            )

        dm_body = (
            f"## 🛡️ Message Removed in {guild.name}\n"
            f"{warning_headline}\n\n"
            f"• **Violation Category**: `{choice}`\n"
            f"• **Detection Severity**: {tier_label}\n\n"
            f"**Removed Message**:\n```{message.content.replace('```', '')[:200]}```"
        )
        dm_container = create_container(
            body=dm_body,
            accent_color=accent_color,
            footer_text=f"Server: {guild.name} • Offense #{current_offense_num}",
        )

        # Apply timeout if applicable (written to Server Audit Log)
        if timeout_minutes > 0 and isinstance(message.author, discord.Member):
            try:
                await message.author.timeout(
                    datetime.timedelta(minutes=timeout_minutes),
                    reason=f"{audit_reason} | Offense #{current_offense_num}",
                )
            except Exception as exc:
                logger.warning("Failed to apply timeout to %s: %s", message.author.id, exc)
                action_taken = "TIMEOUT_FAILED"

        # Deliver Warning DM
        dm_delivered = False
        if isinstance(message.author, discord.Member):
            dm_delivered = await send_user_dm(message.author, dm_container)

        # 7. Record offense in database
        offense_id, _ = await self.db.record_offense(
            guild_id=guild.id,
            user_id=message.author.id,
            channel_id=message.channel.id,
            message_content=message.content,
            state_summary=state_summary or "",
            classification=choice,
            confidence=threat_prob,
            noul=noul,
            action_taken=action_taken,
        )

        # 8. Mod-log Channel Logging (Dual Logging with Audit Log)
        if settings.mod_log_channel_id:
            mod_channel = guild.get_channel(settings.mod_log_channel_id)
            if mod_channel and isinstance(mod_channel, discord.TextChannel):
                # Verify bot permissions in channel
                bot_member = guild.me
                perms = mod_channel.permissions_for(bot_member)
                if perms.view_channel and perms.send_messages:
                    dm_status_str = "Delivered ✅" if dm_delivered else "Undelivered (DMs Closed) ❌"
                    clean_content = message.content.replace("```", "")[:500]
                    alert_body = (
                        f"## 🛡️ Moderation Alert — {tier_label}\n"
                        f"• **User**: {message.author.mention} (`{message.author.id}`)\n"
                        f"• **Channel**: {message.channel.mention}\n"
                        f"• **Offense Stage**: **Offense #{current_offense_num}** ({action_taken})\n"
                        f"• **Classification**: `{choice}` (Threat: `{threat_prob:.1%}`, Conf: `{confidence:.1%}`)\n"
                        f"• **Scam likelihood**: `{noul:.1%}`\n"
                        f"• **DM Status**: {dm_status_str}\n\n"
                        f"**Message Content**:\n```{clean_content}```"
                    )
                    alert_container = create_container(
                        body=alert_body,
                        accent_color=0xED4245 if is_tier1 else 0xE67E22,
                        footer_text=f"Offense ID: #{offense_id} • S1 Discord Moderator",
                    )

                    action_view = ModLogActionView(
                        offense_id=offense_id,
                        user_id=message.author.id,
                        guild_id=guild.id,
                        container=alert_container,
                        db=self.db,
                    )
                    try:
                        await mod_channel.send(view=action_view)
                    except Exception as exc:
                        logger.warning("Could not send alert to mod-log channel %s: %s", mod_channel.id, exc)

        return True
