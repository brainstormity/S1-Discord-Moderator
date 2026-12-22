"""Local checks that need no AI: flooding, repeated messages, and send-then-delete abuse."""

from __future__ import annotations

import logging
import re
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional, Tuple

from urllib.parse import urlsplit

import discord

from database import Database, GuildSettings

logger = logging.getLogger("guards")

URL = re.compile(r"(?:https?://|discord\.gg/|\bwww\.)\S+", re.IGNORECASE)
GIF_ONLY = re.compile(r"^https?://(?:www\.)?(?:tenor\.com|giphy\.com)/\S+$", re.IGNORECASE)

LINK = re.compile(r"(?:https?://|discord\.gg/|\bwww\.)[^\s<>()\[\]|*\"]+", re.IGNORECASE)
DOMAIN = re.compile(r"(?:[a-z0-9-]+\.)+[a-z0-9-]{2,}")
# Members may link to these. The AI still checks such links for scams and self-promotion.
KNOWN_SITES = frozenset("""
    youtube.com youtu.be github.com wikipedia.org discord.com discordapp.com discordapp.net
    tenor.com giphy.com imgur.com reddit.com twitch.tv spotify.com steampowered.com
    steamcommunity.com stackoverflow.com python.org mozilla.org microsoft.com apple.com
    x.com twitter.com
""".split())
GENTLE_LINK_REMOVALS = 3  # per member per day, before links start counting as offenses

DUPLICATE_LIMIT = 4
DUPLICATE_SECONDS = 60
FLOOD_COOLDOWN = 30

QUICK_DELETE_SECONDS = 300  # a deletion only counts within 5 minutes of posting
DAILY_MULTIPLIER = 4
DELETE_WARNING_MINUTES = 5  # first offense
MAX_TIMEOUT_MINUTES = 28 * 24 * 60 - 5  # Discord rejects anything over 28 days


def is_staff(member: Any) -> bool:
    perms = getattr(member, "guild_permissions", None)
    if perms is None:
        return False
    return any(
        getattr(perms, name, False) is True
        for name in ("administrator", "manage_guild", "manage_messages", "moderate_members")
    )


def is_risky(text: str) -> bool:
    """Links and mass pings are checked immediately instead of waiting for a batch."""
    text = text.strip()
    if GIF_ONLY.match(text):
        return False
    return bool(URL.search(text)) or "@everyone" in text or "@here" in text


def is_trivial(text: str) -> bool:
    """Messages like "lol", "ok thanks", an emoji or a GIF are not worth quota."""
    text = text.strip()
    if not text or GIF_ONLY.match(text):
        return True
    if is_risky(text) or "@" in text or "." in text.strip(".") or any(c.isdigit() for c in text):
        return False
    return len(text) <= 15 and len(text.split()) <= 2


def unknown_sites(text: str, allowed: Iterable[str] = ()) -> List[str]:
    """Hosts linked in the text that are neither well known nor allowed by the server."""
    sites = KNOWN_SITES | set(allowed)
    unknown = []
    for link in LINK.findall(text):
        url = link if "://" in link else f"https://{link}"
        try:
            parts = urlsplit(url)
            host = (parts.hostname or "").rstrip(".")
        except ValueError:
            unknown.append("invalid link")
            continue
        invite = host == "discord.com" and parts.path.lower().startswith("/invite")
        known = any(host == site or host.endswith("." + site) for site in sites)
        # Browsers read a backslash as a slash, so the real host may differ from what we parsed.
        if not known or invite or "\\" in link:
            unknown.append(host)
    return unknown


@dataclass
class FloodHit:
    reason: str
    messages: List[discord.Message]
    repeat: bool = False  # still inside a burst that was already punished


class FloodDetector:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._recent: Dict[Tuple[int, int], Deque[Tuple[float, str, discord.Message]]] = {}
        self._punished_until: Dict[Tuple[int, int], float] = {}
        self._last_sweep = clock()

    @staticmethod
    def _fingerprint(message: discord.Message) -> str:
        """Identity used for duplicate checks. Empty when too short to be meaningful."""
        text = " ".join(message.content.lower().split())
        attachments = message.attachments if isinstance(message.attachments, list) else []
        files = ",".join(sorted(f"{a.filename}:{a.size}" for a in attachments))
        return f"{text}|{files}" if files or len(text) >= 10 else ""

    def _sweep(self, now: float) -> None:
        if now - self._last_sweep < 300:
            return
        self._last_sweep = now
        for key in [k for k, v in self._recent.items() if now - v[-1][0] > DUPLICATE_SECONDS]:
            del self._recent[key]
        for key in [k for k, until in self._punished_until.items() if until < now]:
            del self._punished_until[key]

    def track(
        self, guild_id: int, message: discord.Message, limit: int, seconds: int
    ) -> Optional[FloodHit]:
        if limit <= 0:
            return None
        now = self.clock()
        self._sweep(now)
        key = (guild_id, message.author.id)
        if self._punished_until.get(key, 0.0) > now:
            return FloodHit("continued flood", [message], repeat=True)

        history = self._recent.setdefault(key, deque())
        fingerprint = self._fingerprint(message)
        history.append((now, fingerprint, message))
        while history[0][0] < now - max(DUPLICATE_SECONDS, seconds):
            history.popleft()

        burst = [m for sent, _, m in history if sent > now - seconds]
        same = [
            m for sent, print_, m in history
            if fingerprint and print_ == fingerprint and sent > now - DUPLICATE_SECONDS
        ]
        if len(burst) >= limit:
            hit = FloodHit(f"{len(burst)} messages in {seconds} seconds", burst)
        elif len(same) >= DUPLICATE_LIMIT:
            hit = FloodHit(f"the same message {len(same)} times in {DUPLICATE_SECONDS} seconds", same)
        else:
            return None
        del self._recent[key]
        self._punished_until[key] = now + FLOOD_COOLDOWN
        return hit


class AuditLogUnavailable(Exception):
    """Without the audit log, self-deletes and moderator deletes look identical."""


class DeleteGuard:
    """Counts messages that members post and then quickly delete themselves."""

    def __init__(self, db: Database, clock: Callable[[], float] = time.time) -> None:
        self.db = db
        self.clock = clock
        self._authors: "OrderedDict[int, int]" = OrderedDict()
        self._removed_by_bot: "OrderedDict[int, None]" = OrderedDict()
        self._audit_counts: "OrderedDict[int, int]" = OrderedDict()

    @staticmethod
    def _put(store: OrderedDict, key: int, value: Any, size: int = 20_000) -> None:
        store[key] = value
        while len(store) > size:
            store.popitem(last=False)

    def remember(self, message_id: int, author_id: int) -> None:
        self._put(self._authors, message_id, author_id)

    def ignore(self, message_id: int) -> None:
        """Call before the bot itself deletes a message."""
        self._put(self._removed_by_bot, message_id, None)

    async def author_of(self, message_id: int) -> Optional[int]:
        author = self._authors.get(message_id)
        return author if author is not None else await self.db.get_message_author(message_id)

    async def record(
        self, guild_id: int, channel_id: int, message_id: int, user_id: int
    ) -> bool:
        """Store a deletion if it was quick enough to count."""
        if message_id in self._removed_by_bot:
            return False
        now = self.clock()
        sent_at = discord.utils.snowflake_time(message_id).timestamp()
        if now - sent_at > QUICK_DELETE_SECONDS:
            return False
        await self.db.record_deletion(guild_id, user_id, channel_id, message_id, now)
        return True

    async def over_limit(
        self, guild_id: int, user_id: int, settings: GuildSettings
    ) -> Optional[Tuple[str, List[Dict[str, Any]]]]:
        if settings.delete_limit <= 0:
            return None
        now = self.clock()
        window = settings.delete_window_minutes
        recent = await self.db.get_deletions(guild_id, user_id, now - window * 60)
        if len(recent) >= settings.delete_limit:
            return f"{len(recent)} messages deleted within {window} minutes", recent
        # Slow version of the same habit: many over a day, and most of what they post.
        today = await self.db.get_deletions(guild_id, user_id, now - 86400)
        if len(today) >= settings.delete_limit * DAILY_MULTIPLIER:
            sent = await self.db.count_messages_since(guild_id, user_id, now - 86400)
            if len(today) >= sent * 0.5:
                return f"{len(today)} messages deleted within 24 hours", today
        return None

    async def discount_moderator_deletes(self, guild: discord.Guild, user_id: int) -> None:
        """Remove deletions done by moderators or other bots from the member's count.

        Discord writes a message_delete audit entry only when someone other than the
        author deletes, and merges repeats into one entry by raising its count.
        """
        if not guild.me.guild_permissions.view_audit_log:
            raise AuditLogUnavailable
        now = self.clock()
        try:
            async for entry in guild.audit_logs(
                limit=100, action=discord.AuditLogAction.message_delete
            ):
                if entry.created_at.timestamp() < now - 86400:
                    break
                if getattr(entry.target, "id", None) != user_id:
                    continue
                # The bot's own removals were never recorded, so there is nothing to discount.
                if entry.user_id == guild.me.id:
                    continue
                count = entry.extra.count
                new = count - self._audit_counts.get(entry.id, 0)
                self._put(self._audit_counts, entry.id, count)
                if new > 0:
                    await self.db.attribute_deletions_to_moderator(
                        guild.id, user_id, entry.extra.channel.id, new
                    )
        except discord.HTTPException as exc:
            raise AuditLogUnavailable from exc


def delete_timeout_minutes(base_hours: int, prior: int) -> int:
    """A 5-minute warning, then 24 hours, 7 days and 28 days (with the default base)."""
    if prior == 0:
        return DELETE_WARNING_MINUTES
    return min(base_hours * 60 * 7 ** min(prior - 1, 5), MAX_TIMEOUT_MINUTES)
