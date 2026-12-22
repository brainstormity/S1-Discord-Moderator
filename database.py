"""Database layer for the Discord Moderation Bot using aiosqlite.

Manages persistent guild configurations, offense histories, and
TypeSafe AI feedback memory for real-time in-context learning.
"""

from __future__ import annotations

import datetime
import os
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import aiosqlite

DEFAULT_DB_PATH = os.environ.get("DATABASE_PATH", "bot_data.db")


@dataclass
class GuildSettings:
    guild_id: int
    mod_log_channel_id: Optional[int] = None
    tier1_threshold: float = 0.95
    tier2_threshold: float = 0.70
    first_timeout_minutes: int = 10
    subsequent_timeout_minutes: int = 60
    model_override: Optional[str] = None
    flood_messages: int = 6
    flood_seconds: int = 8
    delete_limit: int = 5
    delete_window_minutes: int = 10
    delete_timeout_hours: int = 24
    link_guard: int = 1


# Columns added after the first release. Existing databases are upgraded at startup.
ADDED_SETTINGS = {
    "flood_messages": 6,
    "flood_seconds": 8,
    "delete_limit": 5,
    "delete_window_minutes": 10,
    "delete_timeout_hours": 24,
    "link_guard": 1,
}

# Pardoning these clears the member but must not teach the AI that the message is safe.
# For a hidden scam link, that would whitelist the scam.
RULE_CLASSIFICATIONS = ("FLOOD", "DELETE_ABUSE", "HIDDEN_SCAM_LINK", "REPEATED_LINKS")


class Database:
    def __init__(self, db_path: str = DEFAULT_DB_PATH) -> None:
        self.db_path = db_path

    async def init_db(self) -> None:
        """Initialize all tables and indexes if they do not exist."""
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS guild_settings (
                    guild_id INTEGER PRIMARY KEY,
                    mod_log_channel_id INTEGER,
                    tier1_threshold REAL DEFAULT 0.95,
                    tier2_threshold REAL DEFAULT 0.70,
                    first_timeout_minutes INTEGER DEFAULT 10,
                    subsequent_timeout_minutes INTEGER DEFAULT 60,
                    model_override TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS user_offenses (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    message_content TEXT NOT NULL,
                    state_summary TEXT,
                    classification TEXT,
                    confidence REAL,
                    noul REAL,
                    action_taken TEXT,
                    status TEXT DEFAULT 'ACTIVE',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                """
            )
            await db.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_user_offenses_guild_user
                ON user_offenses (guild_id, user_id, status);
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS moderation_feedback (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    offense_id INTEGER,
                    user_id INTEGER NOT NULL,
                    moderator_id INTEGER NOT NULL,
                    message_content TEXT NOT NULL,
                    state_summary TEXT,
                    original_choice TEXT,
                    original_confidence REAL,
                    original_noul REAL,
                    feedback_type TEXT NOT NULL,
                    notes TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (offense_id) REFERENCES user_offenses(id)
                );
                """
            )
            await db.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_feedback_guild_type
                ON moderation_feedback (guild_id, feedback_type, created_at DESC);
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS user_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    message_id INTEGER UNIQUE NOT NULL,
                    content TEXT NOT NULL,
                    created_at TIMESTAMP NOT NULL
                );
                """
            )
            await db.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_user_messages_guild_user
                ON user_messages (guild_id, user_id, created_at DESC);
                """
            )
            await db.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_user_messages_message_id
                ON user_messages (message_id);
                """
            )
            cursor = await db.execute("PRAGMA table_info(guild_settings);")
            existing = {row[1] for row in await cursor.fetchall()}
            for column, default in ADDED_SETTINGS.items():
                if column not in existing:
                    await db.execute(
                        f"ALTER TABLE guild_settings ADD COLUMN {column} INTEGER DEFAULT {default};"
                    )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS message_deletions (
                    message_id INTEGER PRIMARY KEY,
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    deleted_at REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'SELF'
                );
                """
            )
            await db.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_deletions_user
                ON message_deletions (guild_id, user_id, status, deleted_at);
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS allowed_sites (
                    guild_id INTEGER NOT NULL,
                    domain TEXT NOT NULL,
                    PRIMARY KEY (guild_id, domain)
                );
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS api_usage (
                    day TEXT PRIMARY KEY,
                    requests INTEGER NOT NULL DEFAULT 0,
                    tokens INTEGER NOT NULL DEFAULT 0
                );
                """
            )
            await db.commit()

    async def get_guild_settings(self, guild_id: int) -> GuildSettings:
        """Fetch settings for a guild, or return defaults if unconfigured."""
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                """
                SELECT guild_id, mod_log_channel_id, tier1_threshold,
                       tier2_threshold, first_timeout_minutes,
                       subsequent_timeout_minutes, model_override,
                       flood_messages, flood_seconds, delete_limit,
                       delete_window_minutes, delete_timeout_hours, link_guard
                FROM guild_settings WHERE guild_id = ?;
                """,
                (guild_id,),
            )
            row = await cursor.fetchone()
            if row:
                return GuildSettings(
                    guild_id=row["guild_id"],
                    mod_log_channel_id=row["mod_log_channel_id"],
                    tier1_threshold=row["tier1_threshold"],
                    tier2_threshold=row["tier2_threshold"],
                    first_timeout_minutes=row["first_timeout_minutes"],
                    subsequent_timeout_minutes=row["subsequent_timeout_minutes"],
                    model_override=row["model_override"],
                    **{column: row[column] for column in ADDED_SETTINGS},
                )
            return GuildSettings(guild_id=guild_id)

    async def set_mod_log_channel(self, guild_id: int, channel_id: Optional[int]) -> None:
        """Assign or clear the designated mod-log channel for a guild."""
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO guild_settings (guild_id, mod_log_channel_id)
                VALUES (?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    mod_log_channel_id = excluded.mod_log_channel_id,
                    updated_at = CURRENT_TIMESTAMP;
                """,
                (guild_id, channel_id),
            )
            await db.commit()

    async def set_guild_timeouts(self, guild_id: int, first_mins: int, subsequent_mins: int) -> None:
        """Update first and subsequent timeout durations (in minutes)."""
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO guild_settings (guild_id, first_timeout_minutes, subsequent_timeout_minutes)
                VALUES (?, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    first_timeout_minutes = excluded.first_timeout_minutes,
                    subsequent_timeout_minutes = excluded.subsequent_timeout_minutes,
                    updated_at = CURRENT_TIMESTAMP;
                """,
                (guild_id, first_mins, subsequent_mins),
            )
            await db.commit()

    async def set_guild_thresholds(self, guild_id: int, tier1: float, tier2: float) -> None:
        """Update confidence thresholds for tier 1 and tier 2."""
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO guild_settings (guild_id, tier1_threshold, tier2_threshold)
                VALUES (?, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    tier1_threshold = excluded.tier1_threshold,
                    tier2_threshold = excluded.tier2_threshold,
                    updated_at = CURRENT_TIMESTAMP;
                """,
                (guild_id, tier1, tier2),
            )
            await db.commit()

    async def _set_columns(self, guild_id: int, values: Dict[str, int]) -> None:
        columns = list(values)
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                f"""
                INSERT INTO guild_settings (guild_id, {', '.join(columns)})
                VALUES (?{', ?' * len(columns)})
                ON CONFLICT(guild_id) DO UPDATE SET
                    {', '.join(f'{c} = excluded.{c}' for c in columns)},
                    updated_at = CURRENT_TIMESTAMP;
                """,
                (guild_id, *values.values()),
            )
            await db.commit()

    async def set_flood_guard(self, guild_id: int, messages: int, seconds: int) -> None:
        await self._set_columns(guild_id, {"flood_messages": messages, "flood_seconds": seconds})

    async def set_delete_guard(
        self, guild_id: int, limit: int, window_minutes: int, timeout_hours: int
    ) -> None:
        await self._set_columns(
            guild_id,
            {
                "delete_limit": limit,
                "delete_window_minutes": window_minutes,
                "delete_timeout_hours": timeout_hours,
            },
        )

    # -- links --------------------------------------------------------------

    async def set_link_guard(self, guild_id: int, enabled: bool) -> None:
        await self._set_columns(guild_id, {"link_guard": int(enabled)})

    async def set_site_allowed(self, guild_id: int, domain: str, allowed: bool) -> None:
        sql = (
            "INSERT OR IGNORE INTO allowed_sites (guild_id, domain) VALUES (?, ?);"
            if allowed
            else "DELETE FROM allowed_sites WHERE guild_id = ? AND domain = ?;"
        )
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(sql, (guild_id, domain))
            await db.commit()

    async def get_allowed_sites(self, guild_id: int) -> List[str]:
        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute(
                "SELECT domain FROM allowed_sites WHERE guild_id = ? ORDER BY domain;", (guild_id,)
            )
            return [row[0] for row in await cursor.fetchall()]

    async def count_link_notices_today(self, guild_id: int, user_id: int) -> int:
        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute(
                """
                SELECT COUNT(*) FROM user_offenses
                WHERE guild_id = ? AND user_id = ? AND classification = 'LINK'
                      AND created_at >= datetime('now', '-1 day');
                """,
                (guild_id, user_id),
            )
            row = await cursor.fetchone()
            return row[0] if row else 0

    # -- send-then-delete tracking ------------------------------------------

    async def get_message_author(self, message_id: int) -> Optional[int]:
        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute(
                "SELECT user_id FROM user_messages WHERE message_id = ?;", (message_id,)
            )
            row = await cursor.fetchone()
            return row[0] if row else None

    async def count_messages_since(self, guild_id: int, user_id: int, since: float) -> int:
        cutoff = datetime.datetime.fromtimestamp(since, datetime.timezone.utc).isoformat()
        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute(
                """
                SELECT COUNT(*) FROM user_messages
                WHERE guild_id = ? AND user_id = ? AND created_at >= ?;
                """,
                (guild_id, user_id, cutoff),
            )
            row = await cursor.fetchone()
            return row[0] if row else 0

    async def record_deletion(
        self, guild_id: int, user_id: int, channel_id: int, message_id: int, deleted_at: float
    ) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT OR IGNORE INTO message_deletions
                    (message_id, guild_id, user_id, channel_id, deleted_at)
                VALUES (?, ?, ?, ?, ?);
                """,
                (message_id, guild_id, user_id, channel_id, deleted_at),
            )
            await db.commit()

    async def get_deletions(
        self, guild_id: int, user_id: int, since: float
    ) -> List[Dict[str, Any]]:
        """Self-deletions not yet punished, oldest first, with the text where it was cached."""
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                """
                SELECT d.message_id, d.channel_id, d.deleted_at, m.content
                FROM message_deletions d
                LEFT JOIN user_messages m ON m.message_id = d.message_id
                WHERE d.guild_id = ? AND d.user_id = ? AND d.status = 'SELF'
                      AND d.deleted_at >= ?
                ORDER BY d.deleted_at;
                """,
                (guild_id, user_id, since),
            )
            return [dict(row) for row in await cursor.fetchall()]

    async def attribute_deletions_to_moderator(
        self, guild_id: int, user_id: int, channel_id: int, count: int
    ) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                UPDATE message_deletions SET status = 'MODERATOR'
                WHERE message_id IN (
                    SELECT message_id FROM message_deletions
                    WHERE guild_id = ? AND user_id = ? AND channel_id = ? AND status = 'SELF'
                    ORDER BY deleted_at DESC LIMIT ?
                );
                """,
                (guild_id, user_id, channel_id, count),
            )
            await db.commit()

    async def mark_deletions_punished(self, guild_id: int, user_id: int) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                UPDATE message_deletions SET status = 'PUNISHED'
                WHERE guild_id = ? AND user_id = ? AND status = 'SELF';
                """,
                (guild_id, user_id),
            )
            await db.commit()

    # -- AI quota accounting ------------------------------------------------

    async def add_api_usage(self, day: str, requests: int, tokens: int) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO api_usage (day, requests, tokens) VALUES (?, ?, ?)
                ON CONFLICT(day) DO UPDATE SET
                    requests = requests + excluded.requests,
                    tokens = tokens + excluded.tokens;
                """,
                (day, requests, tokens),
            )
            await db.commit()

    async def get_api_usage(self, day: str) -> Tuple[int, int]:
        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute(
                "SELECT requests, tokens FROM api_usage WHERE day = ?;", (day,)
            )
            row = await cursor.fetchone()
            return (row[0], row[1]) if row else (0, 0)

    async def count_active_by_class(
        self, guild_id: int, user_id: int, classification: str
    ) -> int:
        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute(
                """
                SELECT COUNT(*) FROM user_offenses
                WHERE guild_id = ? AND user_id = ? AND classification = ? AND status = 'ACTIVE';
                """,
                (guild_id, user_id, classification),
            )
            row = await cursor.fetchone()
            return row[0] if row else 0

    async def get_active_offense_count(self, guild_id: int, user_id: int) -> int:
        """Get the number of currently ACTIVE infractions for a user."""
        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute(
                """
                SELECT COUNT(*) FROM user_offenses
                WHERE guild_id = ? AND user_id = ? AND status = 'ACTIVE';
                """,
                (guild_id, user_id),
            )
            row = await cursor.fetchone()
            return row[0] if row else 0

    async def record_offense(
        self,
        guild_id: int,
        user_id: int,
        channel_id: int,
        message_content: str,
        state_summary: str,
        classification: str,
        confidence: float,
        noul: float,
        action_taken: str,
        status: str = "ACTIVE",
    ) -> Tuple[int, int]:
        """Record an offense and return (offense_id, new_active_offense_count)."""
        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute(
                """
                INSERT INTO user_offenses (
                    guild_id, user_id, channel_id, message_content,
                    state_summary, classification, confidence, noul,
                    action_taken, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    guild_id,
                    user_id,
                    channel_id,
                    message_content,
                    state_summary,
                    classification,
                    confidence,
                    noul,
                    action_taken,
                    status,
                ),
            )
            offense_id = cursor.lastrowid or 0

            count_cursor = await db.execute(
                """
                SELECT COUNT(*) FROM user_offenses
                WHERE guild_id = ? AND user_id = ? AND status = 'ACTIVE';
                """,
                (guild_id, user_id),
            )
            count_row = await count_cursor.fetchone()
            total_active = count_row[0] if count_row else 1

            await db.commit()
            return offense_id, total_active

    async def get_user_offenses(
        self, guild_id: int, user_id: int, limit: int = 10
    ) -> List[Dict[str, Any]]:
        """Fetch past infractions for a user in chronological order (newest first)."""
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                """
                SELECT id, channel_id, message_content, classification,
                       confidence, noul, action_taken, status, created_at
                FROM user_offenses
                WHERE guild_id = ? AND user_id = ?
                ORDER BY id DESC
                LIMIT ?;
                """,
                (guild_id, user_id, limit),
            )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def pardon_offense(
        self, offense_id: int, moderator_id: int, notes: str = ""
    ) -> bool:
        """Mark an offense as PARDONED and record it into moderation_feedback as FALSE_FLAG."""
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                """
                SELECT id, guild_id, user_id, message_content, state_summary,
                       classification, confidence, noul, status
                FROM user_offenses WHERE id = ?;
                """,
                (offense_id,),
            )
            offense = await cursor.fetchone()
            if not offense:
                return False

            # Update status to PARDONED
            await db.execute(
                "UPDATE user_offenses SET status = 'PARDONED' WHERE id = ?;",
                (offense_id,),
            )

            # Insert into moderation_feedback
            await db.execute(
                """
                INSERT INTO moderation_feedback (
                    guild_id, offense_id, user_id, moderator_id,
                    message_content, state_summary, original_choice,
                    original_confidence, original_noul, feedback_type, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    offense["guild_id"],
                    offense["id"],
                    offense["user_id"],
                    moderator_id,
                    offense["message_content"],
                    offense["state_summary"],
                    offense["classification"],
                    offense["confidence"],
                    offense["noul"],
                    "RULE_PARDON"
                    if offense["classification"] in RULE_CLASSIFICATIONS
                    else "FALSE_FLAG",
                    notes or "Pardoned as false flag by administrator",
                ),
            )
            await db.commit()
            return True

    async def get_recent_false_flags(self, guild_id: int, limit: int = 5) -> List[str]:
        """Fetch the most recent pardoned false-positive message contents for this guild.

        These are dynamically injected into Jev AI's prompt criteria on subsequent
        evaluations, improving model performance in real time on the fly.
        """
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                """
                SELECT message_content FROM moderation_feedback
                WHERE guild_id = ? AND feedback_type = 'FALSE_FLAG'
                ORDER BY id DESC
                LIMIT ?;
                """,
                (guild_id, limit),
            )
            rows = await cursor.fetchall()
            return [row["message_content"] for row in rows if row["message_content"]]

    async def get_feedback_records(
        self, guild_id: int, limit: int = 100
    ) -> List[Dict[str, Any]]:
        """Export feedback records (false flags & confirmed threats) for auditing/evaluation."""
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                """
                SELECT id, offense_id, user_id, moderator_id, message_content,
                       original_choice, original_confidence, original_noul,
                       feedback_type, notes, created_at
                FROM moderation_feedback
                WHERE guild_id = ?
                ORDER BY id DESC
                LIMIT ?;
                """,
                (guild_id, limit),
            )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def save_user_message(
        self,
        guild_id: int,
        channel_id: int,
        user_id: int,
        message_id: int,
        content: str,
        created_at: str,
    ) -> bool:
        """Save a single user message with its original Discord created_at timestamp.

        Duplicate message IDs are safely ignored via INSERT OR IGNORE.
        """
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT OR IGNORE INTO user_messages (
                    guild_id, channel_id, user_id, message_id, content, created_at
                ) VALUES (?, ?, ?, ?, ?, ?);
                """,
                (guild_id, channel_id, user_id, message_id, content, created_at),
            )
            await db.commit()
            return True

    async def save_user_messages_bulk(
        self,
        messages_data: List[Tuple[int, int, int, int, str, str]],
    ) -> int:
        """Bulk insert messages for multiple users with INSERT OR IGNORE.

        Tuples are: (guild_id, channel_id, user_id, message_id, content, created_at).
        Returns the number of rows processed.
        """
        if not messages_data:
            return 0
        async with aiosqlite.connect(self.db_path) as db:
            await db.executemany(
                """
                INSERT OR IGNORE INTO user_messages (
                    guild_id, channel_id, user_id, message_id, content, created_at
                ) VALUES (?, ?, ?, ?, ?, ?);
                """,
                messages_data,
            )
            await db.commit()
            return len(messages_data)

    async def get_user_recent_messages(
        self, guild_id: int, user_id: int, limit: int = 50
    ) -> List[Dict[str, Any]]:
        """Retrieve the most recent messages for a specific user in a guild, ordered newest first."""
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                """
                SELECT id, guild_id, channel_id, user_id, message_id, content, created_at
                FROM user_messages
                WHERE guild_id = ? AND user_id = ?
                ORDER BY created_at DESC, id DESC
                LIMIT ?;
                """,
                (guild_id, user_id, limit),
            )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def count_user_messages(self, guild_id: int, user_id: int) -> int:
        """Return the total number of cached messages for a user in a guild."""
        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute(
                """
                SELECT COUNT(*) FROM user_messages
                WHERE guild_id = ? AND user_id = ?;
                """,
                (guild_id, user_id),
            )
            row = await cursor.fetchone()
            return row[0] if row else 0

    async def prune_old_messages(self, days: int = 30) -> int:
        """Prune messages older than a specified number of days."""
        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute(
                """
                DELETE FROM user_messages
                WHERE created_at < datetime('now', '-' || ? || ' days');
                """,
                (days,),
            )
            await db.commit()
            return cursor.rowcount


db_instance = Database()

