import asyncio
import datetime
import io
import json
import math
import os
import random
import re
import sqlite3
import time

import aiohttp
import httpx
import yt_dlp
import discord
from discord import app_commands
from dotenv import load_dotenv

load_dotenv()

# ---------------------------------------------------------------------------
# Configuration — loaded from .env file
# ---------------------------------------------------------------------------
TOKEN = os.getenv("DISCORD_BOT_TOKEN", "")
GUILD_ID = os.getenv("GUILD_ID", "")
DB_PATH = os.getenv("DB_PATH", "reputation.db")

REP_LIMIT_PER_TARGET = 1   # max reps to the same person per 24h
REP_TOTAL_DAILY_LIMIT = 8  # max total reps a member can give per 24h
REP_COOLDOWN_SECONDS = 86400  # 24 hours

# ---------------------------------------------------------------------------
# XP / Leveling configuration
# ---------------------------------------------------------------------------
XP_PER_MESSAGE = 20
XP_PER_REACTION = 25
XP_COOLDOWN_SECONDS = 60  # anti-spam: min seconds between XP-earning messages

# Channels where XP is earned
XP_CHANNELS = {
    1484439054425788596,
    1481311198606659604,
    1484592204076027904,
    1485161856451477707,
    1485160862623862916,
    1485126318466011286,
    1485185818774601728,
    1476769779397165060,
    1476769778948509861,
    1484355099101761687,
    1484383904201965588,
    1484385788417540298,
    1484386432582946826,
    1483225011002277991,
    1476769779871252591,
    1486299435955654687,
}

# Channel where level-up announcements are posted
LEVEL_UP_CHANNEL_ID = 1484441205986299934
MOD_LOG_CHANNEL_ID  = 1486450093107183656

# Channel mute monitor — watch these channels for per-member mutes
MUTE_LOG_CHANNEL_ID     = 1482568024337809589
MUTE_MONITOR_CHANNEL_IDS = {1484776974865010869, 1484437510456344770}


# ---------------------------------------------------------------------------
# Tier system
# ---------------------------------------------------------------------------

LEVELS = [
    (50, "S"),
    (30, "A"),
    (15, "B"),
    (5, "C"),
    (0, "D"),
]

# Role IDs awarded at specific rep thresholds (sorted descending)
REP_ROLE_THRESHOLDS = [
    (35, 1486233933694763008),
    (30, 1486233930561486950),
    (25, 1486233926812045523),
    (20, 1486233812353552455),
    (15, 1486233487118700544),
    (10, 1486233403136409671),
    (5,  1486233092791205898),
    (4,  1486233630274617384),
    (3,  1486233550238908498),
    (2,  1486233637539020870),
    (1,  1486233558975647834),
]

ALL_REP_ROLE_IDS = {role_id for _, role_id in REP_ROLE_THRESHOLDS}


TIER_COLORS = {
    "S": 0xA855F7,  # Diamond purple
    "A": 0xFFD700,  # Gold
    "B": 0xC0C0C0,  # Silver
    "C": 0xCD7F32,  # Bronze
    "D": 0x808080,  # Stone grey
}

TIER_EMOJIS = {
    "S": "\U0001f451",  # Crown
    "A": "\U0001f947",  # Gold medal
    "B": "\U0001f948",  # Silver medal
    "C": "\U0001f949",  # Bronze medal
    "D": "\U0001faa8",  # Stone
}


def _get_level(points: int) -> str:
    for threshold, grade in LEVELS:
        if points >= threshold:
            return grade
    return "D"


def _get_next_tier(current_tier: str) -> tuple[str, int] | None:
    """Return (next_tier_name, threshold) or None if already at max."""
    tier_order = ["D", "C", "B", "A", "S"]
    idx = tier_order.index(current_tier)
    if idx >= len(tier_order) - 1:
        return None
    next_tier = tier_order[idx + 1]
    for threshold, grade in LEVELS:
        if grade == next_tier:
            return (next_tier, threshold)
    return None


def _get_current_tier_threshold(tier: str) -> int:
    """Return the threshold for the current tier."""
    for threshold, grade in LEVELS:
        if grade == tier:
            return threshold
    return 0


def _xp_for_level(level: int) -> int:
    """Return total XP required to reach a given level.
    Level 1 = 0 XP, Level 2 = 50 XP, Level 3 = 125 XP, etc.
    Formula: 25 * (level-1)^2 + 25 * (level-1)
    """
    if level <= 1:
        return 0
    n = level - 1
    return 25 * n * n + 25 * n


def _level_from_xp(xp: int) -> int:
    """Return the level for a given XP total."""
    if xp < 0:
        xp = 0
    # Solve 25n^2 + 25n = xp  =>  n = (-25 + sqrt(625 + 100*xp)) / 50
    n = (-25 + math.sqrt(625 + 100 * xp)) / 50
    return int(n) + 1


def _format_duration(seconds: float) -> str:
    """Format seconds into a human-readable duration string."""
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    m = s // 60
    if m < 60:
        return f"{m}m {s % 60}s"
    h = m // 60
    m = m % 60
    if h < 24:
        return f"{h}h {m}m"
    d = h // 24
    h = h % 24
    return f"{d}d {h}h"


def _make_progress_bar(current: int, start: int, end: int, length: int = 10) -> str:
    """Build a text-based progress bar."""
    if end <= start:
        filled = length
    else:
        ratio = (current - start) / (end - start)
        ratio = max(0.0, min(1.0, ratio))
        filled = int(ratio * length)
    empty = length - filled
    return "\u2588" * filled + "\u2591" * empty


async def _update_roles(member: discord.Member, points: int) -> None:
    """Add all rep roles the member qualifies for and remove ones they don't."""
    earned_role_ids = {role_id for threshold, role_id in REP_ROLE_THRESHOLDS if points >= threshold}
    to_add = earned_role_ids - {r.id for r in member.roles}
    to_remove = (ALL_REP_ROLE_IDS - earned_role_ids) & {r.id for r in member.roles}

    for role_id in to_add:
        role = member.guild.get_role(role_id)
        if role:
            try:
                await member.add_roles(role, reason=f"Rep role: {points} rep")
            except discord.Forbidden:
                print(f"Missing permissions to add role {role.name} ({role_id})")
    for role_id in to_remove:
        role = member.guild.get_role(role_id)
        if role:
            try:
                await member.remove_roles(role, reason=f"Rep role: {points} rep")
            except discord.Forbidden:
                print(f"Missing permissions to remove role {role.name} ({role_id})")


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------

def _get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS reputation (
            guild_id   INTEGER NOT NULL,
            user_id    INTEGER NOT NULL,
            points     INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (guild_id, user_id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rep_log (
            guild_id    INTEGER NOT NULL,
            giver_id    INTEGER NOT NULL,
            receiver_id INTEGER NOT NULL,
            timestamp   REAL    NOT NULL,
            review      TEXT    DEFAULT NULL,
            rep_type    TEXT    DEFAULT '+'
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS xp (
            guild_id   INTEGER NOT NULL,
            user_id    INTEGER NOT NULL,
            xp         INTEGER NOT NULL DEFAULT 0,
            level      INTEGER NOT NULL DEFAULT 1,
            last_xp_at REAL    NOT NULL DEFAULT 0,
            PRIMARY KEY (guild_id, user_id)
        )
        """
    )
    # Add review and rep_type columns if they don't exist (migration for old databases)
    try:
        conn.execute("ALTER TABLE rep_log ADD COLUMN review TEXT DEFAULT NULL")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE rep_log ADD COLUMN rep_type TEXT DEFAULT '+'")
    except sqlite3.OperationalError:
        pass
    conn.commit()
    return conn


def _count_recent_reps(
    guild_id: int, giver_id: int, receiver_id: int
) -> int:
    """Count how many reps *giver* has given to *receiver* in the last 24h."""
    conn = _get_connection()
    try:
        cutoff = time.time() - REP_COOLDOWN_SECONDS
        cursor = conn.execute(
            """
            SELECT COUNT(*) FROM rep_log
            WHERE guild_id = ? AND giver_id = ? AND receiver_id = ?
              AND timestamp >= ?
            """,
            (guild_id, giver_id, receiver_id, cutoff),
        )
        row = cursor.fetchone()
        return row[0] if row else 0
    finally:
        conn.close()


def _count_total_reps_given(guild_id: int, giver_id: int) -> int:
    """Count how many reps *giver* has given to anyone in the last 24h."""
    conn = _get_connection()
    try:
        cutoff = time.time() - REP_COOLDOWN_SECONDS
        cursor = conn.execute(
            """
            SELECT COUNT(*) FROM rep_log
            WHERE guild_id = ? AND giver_id = ? AND timestamp >= ?
            """,
            (guild_id, giver_id, cutoff),
        )
        row = cursor.fetchone()
        return row[0] if row else 0
    finally:
        conn.close()


def _log_rep(guild_id: int, giver_id: int, receiver_id: int, review: str = "", rep_type: str = "+") -> None:
    conn = _get_connection()
    try:
        conn.execute(
            "INSERT INTO rep_log (guild_id, giver_id, receiver_id, timestamp, review, rep_type) VALUES (?, ?, ?, ?, ?, ?)",
            (guild_id, giver_id, receiver_id, time.time(), review, rep_type),
        )
        conn.commit()
    finally:
        conn.close()


def _update_rep(guild_id: int, user_id: int, delta: int) -> int:
    """Add *delta* to a user's rep and return the new total."""
    conn = _get_connection()
    try:
        cursor = conn.execute(
            "SELECT points FROM reputation WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        row = cursor.fetchone()

        if row is None:
            new_total = delta
            conn.execute(
                "INSERT INTO reputation (guild_id, user_id, points) VALUES (?, ?, ?)",
                (guild_id, user_id, new_total),
            )
        else:
            new_total = row[0] + delta
            conn.execute(
                "UPDATE reputation SET points = ? WHERE guild_id = ? AND user_id = ?",
                (new_total, guild_id, user_id),
            )

        conn.commit()
        return new_total
    finally:
        conn.close()


def _get_rep(guild_id: int, user_id: int) -> int:
    conn = _get_connection()
    try:
        cursor = conn.execute(
            "SELECT points FROM reputation WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        row = cursor.fetchone()
        return row[0] if row else 0
    finally:
        conn.close()


def _get_leaderboard(guild_id: int, limit: int = 10) -> list[tuple[int, int]]:
    """Return top *limit* users by rep as (user_id, points) pairs."""
    conn = _get_connection()
    try:
        cursor = conn.execute(
            """
            SELECT user_id, points FROM reputation
            WHERE guild_id = ? AND points > 0
            ORDER BY points DESC
            LIMIT ?
            """,
            (guild_id, limit),
        )
        return cursor.fetchall()
    finally:
        conn.close()


def _set_rep(guild_id: int, user_id: int, points: int) -> None:
    """Set a user's rep to an exact value."""
    conn = _get_connection()
    try:
        conn.execute(
            """
            INSERT INTO reputation (guild_id, user_id, points)
            VALUES (?, ?, ?)
            ON CONFLICT(guild_id, user_id)
            DO UPDATE SET points = excluded.points
            """,
            (guild_id, user_id, points),
        )
        conn.commit()
    finally:
        conn.close()


def _transfer_rep(guild_id: int, old_user_id: int, new_user_id: int) -> int:
    """Move all rep from old_user to new_user. Returns the transferred amount."""
    conn = _get_connection()
    try:
        cursor = conn.execute(
            "SELECT points FROM reputation WHERE guild_id = ? AND user_id = ?",
            (guild_id, old_user_id),
        )
        row = cursor.fetchone()
        old_points = row[0] if row else 0

        if old_points == 0:
            return 0

        # Add old points to new user
        conn.execute(
            """
            INSERT INTO reputation (guild_id, user_id, points)
            VALUES (?, ?, ?)
            ON CONFLICT(guild_id, user_id)
            DO UPDATE SET points = points + excluded.points
            """,
            (guild_id, new_user_id, old_points),
        )
        # Zero out old user
        conn.execute(
            "UPDATE reputation SET points = 0 WHERE guild_id = ? AND user_id = ?",
            (guild_id, old_user_id),
        )
        # Transfer rep_log history: update receiver_id references
        conn.execute(
            """
            UPDATE rep_log SET receiver_id = ?
            WHERE guild_id = ? AND receiver_id = ?
            """,
            (new_user_id, guild_id, old_user_id),
        )
        conn.commit()
        return old_points
    finally:
        conn.close()


def _get_rep_history(
    guild_id: int, user_id: int, limit: int = 20
) -> list[tuple[int, float, str, str]]:
    """Return recent reps received as (giver_id, timestamp, review, rep_type) tuples."""
    conn = _get_connection()
    try:
        cursor = conn.execute(
            """
            SELECT giver_id, timestamp, COALESCE(review, ''), COALESCE(rep_type, '+') FROM rep_log
            WHERE guild_id = ? AND receiver_id = ?
            ORDER BY timestamp DESC
            LIMIT ?
            """,
            (guild_id, user_id, limit),
        )
        return cursor.fetchall()
    finally:
        conn.close()


def _export_all_rep(guild_id: int) -> list[dict[str, int]]:
    """Return all rep data for a guild as a list of dicts."""
    conn = _get_connection()
    try:
        cursor = conn.execute(
            "SELECT user_id, points FROM reputation WHERE guild_id = ? ORDER BY points DESC",
            (guild_id,),
        )
        return [{"user_id": row[0], "points": row[1]} for row in cursor.fetchall()]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# XP database helpers
# ---------------------------------------------------------------------------

def _get_xp(guild_id: int, user_id: int) -> tuple[int, int]:
    """Return (xp, level) for a user."""
    conn = _get_connection()
    try:
        cursor = conn.execute(
            "SELECT xp, level FROM xp WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        row = cursor.fetchone()
        return (row[0], row[1]) if row else (0, 1)
    finally:
        conn.close()


def _add_xp(guild_id: int, user_id: int, amount: int) -> tuple[int, int, bool]:
    """Add XP to a user. Returns (new_xp, new_level, leveled_up)."""
    conn = _get_connection()
    try:
        cursor = conn.execute(
            "SELECT xp, level, last_xp_at FROM xp WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        row = cursor.fetchone()
        now = time.time()

        if row is None:
            old_xp, old_level = 0, 1
        else:
            old_xp, old_level = row[0], row[1]

        new_xp = old_xp + amount
        new_level = _level_from_xp(new_xp)
        leveled_up = new_level > old_level

        conn.execute(
            """
            INSERT INTO xp (guild_id, user_id, xp, level, last_xp_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, user_id)
            DO UPDATE SET xp = ?, level = ?, last_xp_at = ?
            """,
            (guild_id, user_id, new_xp, new_level, now,
             new_xp, new_level, now),
        )
        conn.commit()
        return (new_xp, new_level, leveled_up)
    finally:
        conn.close()


def _can_earn_message_xp(guild_id: int, user_id: int) -> bool:
    """Check if enough time has passed since the user's last XP gain (anti-spam)."""
    conn = _get_connection()
    try:
        cursor = conn.execute(
            "SELECT last_xp_at FROM xp WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        row = cursor.fetchone()
        if row is None:
            return True
        return (time.time() - row[0]) >= XP_COOLDOWN_SECONDS
    finally:
        conn.close()


def _get_xp_leaderboard(guild_id: int, limit: int = 10) -> list[tuple[int, int, int]]:
    """Return top users by XP as (user_id, xp, level) tuples."""
    conn = _get_connection()
    try:
        cursor = conn.execute(
            """
            SELECT user_id, xp, level FROM xp
            WHERE guild_id = ? AND xp > 0
            ORDER BY xp DESC
            LIMIT ?
            """,
            (guild_id, limit),
        )
        return cursor.fetchall()
    finally:
        conn.close()


def _set_xp(guild_id: int, user_id: int, xp: int) -> int:
    """Set a user's XP to an exact value. Returns the new level."""
    new_level = _level_from_xp(xp)
    conn = _get_connection()
    try:
        conn.execute(
            """
            INSERT INTO xp (guild_id, user_id, xp, level, last_xp_at)
            VALUES (?, ?, ?, ?, 0)
            ON CONFLICT(guild_id, user_id)
            DO UPDATE SET xp = ?, level = ?
            """,
            (guild_id, user_id, xp, new_level, xp, new_level),
        )
        conn.commit()
        return new_level
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Sticky messages
# ---------------------------------------------------------------------------

# Role IDs that are treated as moderators/admins across all commands
ALLOWED_ROLE_IDS: set[int] = {1481174048770756692, 1486393866872426596}

# Role IDs allowed to mark/remove Deal of the Day listings (includes shop staff)
DOD_STAFF_ROLE_IDS: set[int] = ALLOWED_ROLE_IDS | {1494875163873775816, 1487773069970899036}

STICKY_ALLOWED_ROLES = {"Moderator", "Manager", "Admin", "Owner"}


def _has_mod_role(user: discord.User | discord.Member) -> bool:
    """Return True if the user has one of the globally allowed role IDs."""
    if not isinstance(user, discord.Member):
        return False
    return any(r.id in ALLOWED_ROLE_IDS for r in user.roles)


def _require(**perms: bool) -> app_commands.check:
    """Custom slash-command check: passes if user has the listed Discord
    permissions OR carries one of the globally allowed mod role IDs."""
    async def predicate(interaction: discord.Interaction) -> bool:
        if _has_mod_role(interaction.user):
            return True
        if isinstance(interaction.user, discord.Member):
            user_perms = interaction.user.guild_permissions
            return all(getattr(user_perms, p, False) for p in perms)
        return False
    return app_commands.check(predicate)

# {channel_id: {"content": str, "image_url": str|None, "bot_message_id": int|None}}
_sticky_data: dict[int, dict] = {}


def _sticky_db_setup() -> None:
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS sticky_messages "
            "(channel_id INTEGER PRIMARY KEY, content TEXT NOT NULL, image_url TEXT, bot_message_id INTEGER)"
        )
        # Add bot_message_id column if upgrading from old schema
        try:
            conn.execute("ALTER TABLE sticky_messages ADD COLUMN bot_message_id INTEGER")
        except Exception:
            pass
        conn.commit()
    finally:
        conn.close()


def _sticky_db_save(channel_id: int, content: str, image_url: str | None, bot_message_id: int | None = None) -> None:
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO sticky_messages (channel_id, content, image_url, bot_message_id) VALUES (?, ?, ?, ?)",
            (channel_id, content, image_url, bot_message_id),
        )
        conn.commit()
    finally:
        conn.close()


def _sticky_db_update_message_id(channel_id: int, bot_message_id: int | None) -> None:
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            "UPDATE sticky_messages SET bot_message_id=? WHERE channel_id=?",
            (bot_message_id, channel_id),
        )
        conn.commit()
    finally:
        conn.close()


def _sticky_db_delete(channel_id: int) -> None:
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("DELETE FROM sticky_messages WHERE channel_id=?", (channel_id,))
        conn.commit()
    finally:
        conn.close()


def _sticky_db_load_all() -> list[tuple[int, str, str | None, int | None]]:
    conn = sqlite3.connect(DB_PATH)
    try:
        return conn.execute(
            "SELECT channel_id, content, image_url, bot_message_id FROM sticky_messages"
        ).fetchall()
    finally:
        conn.close()


async def _send_sticky(
    channel: discord.TextChannel, content: str, image_url: str | None
) -> discord.Message | None:
    no_ping = discord.AllowedMentions.none()
    try:
        if image_url:
            embed = discord.Embed(color=discord.Color.yellow())
            embed.set_image(url=image_url)
            return await channel.send(content=content or None, embed=embed, allowed_mentions=no_ping)
        else:
            return await channel.send(content=content, allowed_mentions=no_ping)
    except Exception as e:
        print(f"[Sticky] Failed to send in {channel.id}: {e}")
        return None


async def _delete_old_sticky(channel_id: int, channel: discord.TextChannel) -> None:
    old_id = _sticky_data.get(channel_id, {}).get("bot_message_id")
    if old_id:
        try:
            old_msg = await channel.fetch_message(old_id)
            await old_msg.delete()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Invite tracker
# ---------------------------------------------------------------------------

INVITE_LOG_CHANNEL_ID = 1485164917031043133

# Cache of guild invite uses: {guild_id: {invite_code: uses}}
_invite_cache: dict[int, dict[str, int]] = {}

# Cache of vanity invite uses: {guild_id: uses}  (vanity URLs aren't in guild.invites())
_vanity_invite_uses: dict[int, int] = {}

# Dedup cache for mod-log events: maps (guild_id, user_id, event_key) -> timestamp
# Prevents duplicate log entries caused by bot restarts replaying Discord events
import time as _time
_modlog_dedup: dict[tuple, float] = {}
_MODLOG_DEDUP_TTL = 30  # seconds — same event within this window is ignored

# Per-guild async lock to serialize invite tracking and prevent race conditions
# when multiple members join at the same time (or the same event fires twice)
_invite_process_locks: dict[int, asyncio.Lock] = {}


def _modlog_is_dup(guild_id: int, user_id: int, key: str) -> bool:
    """Return True if this event was already logged within the dedup window."""
    now = _time.monotonic()
    cache_key = (guild_id, user_id, key)
    last = _modlog_dedup.get(cache_key, 0)
    if now - last < _MODLOG_DEDUP_TTL:
        return True
    _modlog_dedup[cache_key] = now
    # Prune stale entries occasionally
    if len(_modlog_dedup) > 500:
        cutoff = now - _MODLOG_DEDUP_TTL
        stale = [k for k, v in _modlog_dedup.items() if v < cutoff]
        for k in stale:
            del _modlog_dedup[k]
    return False


def _invite_db_setup() -> None:
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS invite_counts "
            "(guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, "
            "invites INTEGER NOT NULL DEFAULT 0, "
            "PRIMARY KEY (guild_id, user_id))"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS member_inviters "
            "(guild_id INTEGER NOT NULL, member_id INTEGER NOT NULL, "
            "inviter_id INTEGER NOT NULL, "
            "PRIMARY KEY (guild_id, member_id))"
        )
        # Persistent event dedup — survives bot restarts/reconnects.
        # Stores the Unix timestamp of the last time we processed each
        # (guild, member, event_type) so replayed Discord events are ignored.
        conn.execute(
            "CREATE TABLE IF NOT EXISTS member_events "
            "(guild_id INTEGER NOT NULL, member_id INTEGER NOT NULL, "
            "event_type TEXT NOT NULL, processed_at INTEGER NOT NULL, "
            "PRIMARY KEY (guild_id, member_id, event_type))"
        )
        conn.commit()
    finally:
        conn.close()


def _member_event_is_dup(guild_id: int, member_id: int, event_type: str,
                          ttl: int = 60) -> bool:
    """Return True if this join/leave was already processed within *ttl* seconds.

    Uses the database so the check survives bot restarts and Discord reconnects.
    If it is NOT a duplicate, records the event timestamp and returns False.
    """
    import time as _t
    now = int(_t.time())
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute(
            "SELECT processed_at FROM member_events "
            "WHERE guild_id=? AND member_id=? AND event_type=?",
            (guild_id, member_id, event_type),
        ).fetchone()
        if row and (now - row[0]) < ttl:
            return True  # duplicate within the TTL window
        # Record (or update) the event timestamp
        conn.execute(
            "INSERT OR REPLACE INTO member_events "
            "(guild_id, member_id, event_type, processed_at) VALUES (?, ?, ?, ?)",
            (guild_id, member_id, event_type, now),
        )
        conn.commit()
        return False
    finally:
        conn.close()


def _inviter_store(guild_id: int, member_id: int, inviter_id: int) -> None:
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO member_inviters (guild_id, member_id, inviter_id) VALUES (?, ?, ?)",
            (guild_id, member_id, inviter_id),
        )
        conn.commit()
    finally:
        conn.close()


def _inviter_get(guild_id: int, member_id: int) -> int | None:
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute(
            "SELECT inviter_id FROM member_inviters WHERE guild_id=? AND member_id=?",
            (guild_id, member_id),
        ).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def _inviter_delete(guild_id: int, member_id: int) -> None:
    """Remove the stored inviter record for a member (called when they leave)."""
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            "DELETE FROM member_inviters WHERE guild_id=? AND member_id=?",
            (guild_id, member_id),
        )
        conn.commit()
    finally:
        conn.close()


def _invite_db_get(guild_id: int, user_id: int) -> int:
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute(
            "SELECT invites FROM invite_counts WHERE guild_id=? AND user_id=?",
            (guild_id, user_id),
        ).fetchone()
        return row[0] if row else 0
    finally:
        conn.close()


def _invite_db_add(guild_id: int, user_id: int, amount: int) -> int:
    """Add amount to user's invite count and return new total."""
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            "INSERT INTO invite_counts (guild_id, user_id, invites) VALUES (?, ?, ?) "
            "ON CONFLICT(guild_id, user_id) DO UPDATE SET invites = invites + ?",
            (guild_id, user_id, amount, amount),
        )
        conn.commit()
        row = conn.execute(
            "SELECT invites FROM invite_counts WHERE guild_id=? AND user_id=?",
            (guild_id, user_id),
        ).fetchone()
        return row[0] if row else amount
    finally:
        conn.close()


async def _cache_invites(guild: discord.Guild) -> None:
    """Snapshot current invite uses for a guild into the cache."""
    try:
        inv_list = await guild.invites()
        _invite_cache[guild.id] = {inv.code: inv.uses or 0 for inv in inv_list}
    except discord.Forbidden:
        _invite_cache[guild.id] = {}


async def _cache_vanity_invite(guild: discord.Guild) -> None:
    """Snapshot the vanity invite uses (separate from regular invites)."""
    try:
        vanity = await guild.vanity_invite()
        if vanity:
            _vanity_invite_uses[guild.id] = vanity.uses or 0
    except (discord.Forbidden, discord.HTTPException):
        pass


# ---------------------------------------------------------------------------
# TikTok live monitor
# ---------------------------------------------------------------------------

TIKTOK_NOTIFICATION_CHANNEL_ID = 1481284485252255755   # Richie's Syndicate (default fallback)
_TIKTOK_ARC_CHANNEL_ID        = 1496082681199460422   # ArcSellingServer live-ping channel
TIKTOK_LIVE_POLL_INTERVAL   = 60    # seconds between live checks
TIKTOK_VIDEO_POLL_INTERVAL  = 300   # seconds between new-video checks (5 min)

# notify_channels: every channel ID that receives live/video pings for this account
TIKTOK_ACCOUNTS = [
    {"unique_id": "@richiesgamingclips", "display": "richiesgamingclips",
     "notify_channels": [1481284485252255755, _TIKTOK_ARC_CHANNEL_ID]},
    {"unique_id": "@elitett__",          "display": "elitett__",
     "notify_channels": [_TIKTOK_ARC_CHANNEL_ID]},
    {"unique_id": "@_elitebp_",          "display": "_elitebp_",
     "notify_channels": [1481284485252255755, _TIKTOK_ARC_CHANNEL_ID]},
    {"unique_id": "@richiessyndicate",   "display": "richiessyndicate",
     "notify_channels": [1481284485252255755, _TIKTOK_ARC_CHANNEL_ID]},
]

# Per-guild notification channel map — add entries for any guild that has its own channel
_TIKTOK_GUILD_CHANNELS: dict[int, int] = {
    1476769778948509861: TIKTOK_NOTIFICATION_CHANNEL_ID,   # Richie's Syndicate
    1487218537796731103: _TIKTOK_ARC_CHANNEL_ID,           # ArcSellingServer
}

def _tiktok_notif_channel(guild: discord.Guild | None) -> discord.TextChannel | None:
    """Return the correct TikTok notification TextChannel for the given guild."""
    if guild is None:
        return None
    ch_id = _TIKTOK_GUILD_CHANNELS.get(guild.id, TIKTOK_NOTIFICATION_CHANNEL_ID)
    print(f"[TikTok] notif channel lookup: guild={guild.id} -> ch_id={ch_id}")
    ch = guild.get_channel(ch_id)
    if ch is None:
        print(f"[TikTok] WARNING: channel {ch_id} not found in guild {guild.id} cache")
    return ch if isinstance(ch, discord.TextChannel) else None


# Tracks which accounts are currently known to be live
_tiktok_live_state: dict[str, bool] = {a["unique_id"]: False for a in TIKTOK_ACCOUNTS}
# Consecutive "not live" polls needed before we accept the stream ended
_OFFLINE_CONFIRM_CHECKS = 3
_tiktok_offline_count: dict[str, int] = {a["unique_id"]: 0 for a in TIKTOK_ACCOUNTS}

# ---------------------------------------------------------------------------
# TikTok new-video helpers
# ---------------------------------------------------------------------------

# yt-dlp is used to extract latest video metadata from TikTok profiles


def _tiktok_db_path() -> str:
    return os.path.join(os.path.dirname(__file__), "tiktok_seen.db")


def _tiktok_db_init() -> None:
    conn = sqlite3.connect(_tiktok_db_path())
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS last_video "
            "(unique_id TEXT PRIMARY KEY, video_id TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS live_state "
            "(unique_id TEXT PRIMARY KEY, is_live INTEGER NOT NULL DEFAULT 0)"
        )
        conn.commit()
    finally:
        conn.close()


def _tiktok_live_state_load() -> dict[str, bool]:
    """Load persisted live states from DB so restarts don't cause duplicate pings."""
    conn = sqlite3.connect(_tiktok_db_path())
    try:
        rows = conn.execute("SELECT unique_id, is_live FROM live_state").fetchall()
        return {row[0]: bool(row[1]) for row in rows}
    finally:
        conn.close()


def _tiktok_live_state_save(unique_id: str, is_live: bool) -> None:
    conn = sqlite3.connect(_tiktok_db_path())
    try:
        conn.execute(
            "INSERT INTO live_state (unique_id, is_live) VALUES (?, ?) "
            "ON CONFLICT(unique_id) DO UPDATE SET is_live = excluded.is_live",
            (unique_id, int(is_live)),
        )
        conn.commit()
    finally:
        conn.close()


# Twitch live state persistence (stored in same DB under twitch_live_state table)
def _twitch_live_state_init() -> None:
    conn = sqlite3.connect(_tiktok_db_path())
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS twitch_live_state "
            "(login TEXT PRIMARY KEY, is_live INTEGER NOT NULL DEFAULT 0)"
        )
        conn.commit()
    finally:
        conn.close()


def _twitch_live_state_load() -> dict[str, bool]:
    conn = sqlite3.connect(_tiktok_db_path())
    try:
        rows = conn.execute("SELECT login, is_live FROM twitch_live_state").fetchall()
        return {row[0]: bool(row[1]) for row in rows}
    finally:
        conn.close()


def _twitch_live_state_save(login: str, is_live: bool) -> None:
    conn = sqlite3.connect(_tiktok_db_path())
    try:
        conn.execute(
            "INSERT INTO twitch_live_state (login, is_live) VALUES (?, ?) "
            "ON CONFLICT(login) DO UPDATE SET is_live = excluded.is_live",
            (login, int(is_live)),
        )
        conn.commit()
    finally:
        conn.close()


def _tiktok_db_get(unique_id: str) -> str | None:
    conn = sqlite3.connect(_tiktok_db_path())
    try:
        row = conn.execute(
            "SELECT video_id FROM last_video WHERE unique_id = ?", (unique_id,)
        ).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def _tiktok_db_set(unique_id: str, video_id: str) -> None:
    conn = sqlite3.connect(_tiktok_db_path())
    try:
        conn.execute(
            "INSERT INTO last_video (unique_id, video_id) VALUES (?, ?) "
            "ON CONFLICT(unique_id) DO UPDATE SET video_id = excluded.video_id",
            (unique_id, video_id),
        )
        conn.commit()
    finally:
        conn.close()


async def _fetch_latest_tiktok_video(username: str) -> dict | None:
    """
    Fetch the latest video posted by a TikTok user via yt-dlp.
    Returns a dict with keys: id, desc, url, thumbnail, create_time — or None on error.
    """
    slug = username if username.startswith("@") else f"@{username}"
    profile_url = f"https://www.tiktok.com/{slug}"

    try:
        proc = await asyncio.create_subprocess_exec(
            "python3", "-m", "yt_dlp",
            "--flat-playlist",
            "--dump-json",
            "--playlist-items", "1",
            "--no-warnings",
            "--quiet",
            profile_url,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
    except Exception:
        return None

    if not stdout:
        return None

    try:
        info = json.loads(stdout.decode())
    except Exception:
        return None

    video_id    = str(info.get("id", ""))
    desc        = (info.get("title") or info.get("description") or "New TikTok").strip()
    video_url   = info.get("webpage_url") or f"https://www.tiktok.com/{slug}/video/{video_id}"
    create_time = info.get("timestamp", 0)

    # Pick the best thumbnail
    thumbnail: str | None = None
    for t in info.get("thumbnails", []):
        if t.get("preference", -99) == -1:
            thumbnail = t.get("url")
            break
    if not thumbnail and info.get("thumbnails"):
        thumbnail = info["thumbnails"][0].get("url")

    if not video_id:
        return None

    return {
        "id":          video_id,
        "desc":        desc,
        "url":         video_url,
        "thumbnail":   thumbnail,
        "create_time": create_time,
    }


async def _check_tiktok_live(unique_id: str) -> tuple[bool, dict | None]:
    """Return (is_live, room_info_dict_or_None).

    Uses multiple methods in priority order:
    1. webcast/room/enter/ — accepts unique_id directly, works from server IPs
    2. user/detail API — may work; extracts roomId
    3. Page scrape of /live — last resort fallback
    """
    import re

    username = unique_id.lstrip("@")

    # Headers that mimic a real browser visiting TikTok
    web_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate, br",
        "Referer": "https://www.tiktok.com/",
        "Origin": "https://www.tiktok.com",
    }
    page_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        # Note: Accept-Encoding intentionally omitted — httpx handles decompression
        # automatically only when we don't set this header manually.
        "Cache-Control": "no-cache",
        "Referer": "https://www.tiktok.com/",
        "Upgrade-Insecure-Requests": "1",
    }

    room_id: str | None = None
    avatar_url: str = ""

    try:
        # ── Method 1: webcast/room/enter/ ─────────────────────────────────────
        # This endpoint accepts `unique_id` directly and returns live status +
        # room data without needing to scrape the HTML page.  It works from
        # server IPs where the main www.tiktok.com API is blocked.
        try:
            enter_params = {
                "aid": "1988",
                "unique_id": username,
                "version_code": "180800",
                "app_name": "tiktok_web",
                "device_platform": "web",
                "browser_language": "en-US",
                "browser_platform": "Win32",
                "browser_name": "Mozilla",
                "browser_version": "5.0 (Windows NT 10.0; Win64; x64)",
            }
            async with httpx.AsyncClient(
                headers=web_headers, follow_redirects=True, timeout=15
            ) as hx:
                enter_resp = await hx.get(
                    "https://webcast.tiktok.com/webcast/room/enter/",
                    params=enter_params,
                )
            enter_data = enter_resp.json()
            room_data = enter_data.get("data") or {}
            status = room_data.get("status")
            r_id = str(room_data.get("id_str") or room_data.get("id") or "")

            print(f"[TikTok] {unique_id} enter/ → status={status} room={r_id}")

            if status == 2 and r_id and r_id != "0":
                # status 2 = streaming live
                return True, room_data

            if status == 4:
                # status 4 = definitively offline
                print(f"[TikTok] {unique_id} offline (status=4 from enter/)")
                return False, None

            # Any other status: record room_id if present and keep trying
            if r_id and r_id != "0":
                room_id = r_id
        except Exception as e:
            print(f"[TikTok] enter/ failed for {unique_id}: {e}")

        # ── Method 2: user/detail API ─────────────────────────────────────────
        if not room_id:
            try:
                detail_url = (
                    f"https://www.tiktok.com/api/user/detail/"
                    f"?uniqueId={username}&aid=1988&app_language=en&app_name=tiktok_web"
                )
                async with httpx.AsyncClient(
                    headers=web_headers, follow_redirects=True, timeout=10
                ) as hx:
                    detail_resp = await hx.get(detail_url)
                detail_data = detail_resp.json()
                user_info = (detail_data.get("userInfo") or {}).get("user") or {}
                r_id = str(user_info.get("roomId") or user_info.get("liveRoomId") or "")
                if r_id and r_id != "0":
                    room_id = r_id
                avatar_url = (
                    user_info.get("avatarLarger")
                    or user_info.get("avatarMedium")
                    or user_info.get("avatarThumb")
                    or ""
                )
            except Exception as e:
                print(f"[TikTok] user/detail failed for {unique_id}: {e}")

        # ── Method 3: scrape /live page ───────────────────────────────────────
        if not room_id:
            try:
                import zlib
                async with httpx.AsyncClient(
                    headers=page_headers, follow_redirects=True, timeout=20
                ) as hx:
                    page_resp = await hx.get(f"https://www.tiktok.com/@{username}/live")
                raw = page_resp.content
                # TikTok always sends gzip regardless of Accept-Encoding — decompress
                # manually.  zlib with wbits=47 handles both gzip and zlib formats.
                try:
                    html = zlib.decompress(raw, 15 + 32).decode("utf-8", errors="ignore")
                except Exception:
                    html = raw.decode("utf-8", errors="ignore")
                for pat in [
                    r'"roomId"\s*:\s*"(\d+)"',
                    r'"room_id"\s*:\s*"(\d+)"',
                    r'"liveRoomId"\s*:\s*"(\d+)"',
                    r'"RoomId"\s*:\s*"(\d+)"',
                ]:
                    m = re.search(pat, html)
                    if m and m.group(1) != "0":
                        room_id = m.group(1)
                        print(f"[TikTok] {unique_id} found room_id={room_id} via page scrape")
                        break
            except Exception as e:
                print(f"[TikTok] page scrape failed for {unique_id}: {e}")

        if not room_id:
            print(f"[TikTok] No room_id found for {unique_id} — not live")
            return False, None

        print(f"[TikTok] {unique_id} found room_id={room_id} — confirming live status")

        # ── Confirm via check_alive ───────────────────────────────────────────
        async with httpx.AsyncClient(
            headers=web_headers, follow_redirects=True, timeout=10
        ) as hx:
            alive_resp = await hx.get(
                f"https://webcast.tiktok.com/webcast/room/check_alive/"
                f"?aid=1988&room_ids={room_id}"
            )
        alive_data = alive_resp.json()
        entries = alive_data.get("data") or []
        is_live = any(
            e.get("alive")
            for e in entries
            if str(e.get("room_id", "")) == str(room_id)
            or str(e.get("room_id_str", "")) == str(room_id)
        )
        if not is_live:
            print(f"[TikTok] {unique_id} room {room_id} not alive per check_alive")
            return False, None

        # ── Fetch stream details (title, viewers) ─────────────────────────────
        room_info: dict = {}
        try:
            async with httpx.AsyncClient(
                headers=web_headers, follow_redirects=True, timeout=10
            ) as hx:
                info_resp = await hx.get(
                    "https://webcast.tiktok.com/webcast/room/info/",
                    params={"aid": "1988", "room_id": str(room_id)},
                )
            room_info = info_resp.json().get("data") or {}
        except Exception:
            pass  # title/viewers optional — notification fires regardless

        if avatar_url:
            room_info["_avatar_url"] = avatar_url

        return True, room_info or None

    except Exception as e:
        print(f"[TikTok] _check_tiktok_live error for {unique_id}: {e}")
        raise


async def _tiktok_monitor_loop() -> None:
    """Background task that polls TikTok accounts and sends Discord notifications."""
    await bot.wait_until_ready()
    channel = bot.get_channel(TIKTOK_NOTIFICATION_CHANNEL_ID)

    # Restore persisted live states — prevents duplicate pings on restart
    _tiktok_db_init()
    saved = _tiktok_live_state_load()
    for uid in list(_tiktok_live_state.keys()):
        if uid in saved:
            _tiktok_live_state[uid] = saved[uid]

    while not bot.is_closed():
        # Re-fetch channel each loop in case cache was lost after reconnect
        channel = bot.get_channel(TIKTOK_NOTIFICATION_CHANNEL_ID)
        for account in TIKTOK_ACCOUNTS:
            uid = account["unique_id"]
            display = account["display"]
            # Retry up to 3 times before giving up on this poll cycle
            is_live: bool | None = None
            room_info: dict | None = None
            for attempt in range(3):
                try:
                    is_live, room_info = await _check_tiktok_live(uid)
                    break  # Success — exit retry loop
                except Exception as e:
                    print(f"[TikTok] attempt {attempt+1}/3 failed for {uid}: {e}")
                    if attempt < 2:
                        await asyncio.sleep(10)

            if is_live is None:
                # All retries failed — skip without changing state
                print(f"[TikTok] All checks failed for {uid} — skipping this poll")
                continue

            was_live = _tiktok_live_state.get(uid, False)
            print(f"[TikTok Poll] {uid}: is_live={is_live}, was_live={was_live}")

            if is_live:
                _tiktok_offline_count[uid] = 0

            if is_live and not was_live:
                _tiktok_live_state[uid] = True
                _tiktok_live_state_save(uid, True)
                try:
                    stream_title = ""
                    viewers = 0
                    thumbnail_url = ""
                    if room_info:
                        stream_title = (room_info.get("title") or "").strip()
                        viewers = room_info.get("user_count", 0)
                        cover = room_info.get("cover") or {}
                        cover_urls = cover.get("url_list") or []
                        thumbnail_url = (
                            cover_urls[0]
                            if cover_urls
                            else cover.get("url", "")
                            or room_info.get("_avatar_url", "")
                        )

                    profile_url = f"https://www.tiktok.com/{uid}/live"
                    tiktok_icon = "https://sf16-website-login.neutral.ttwstatic.com/obj/tiktok_web_login_static/tiktok/webapp/main/webapp-desktop/8152cef44f4d664f67.png"

                    embed = discord.Embed(
                        description=(
                            f"## 🟢  {stream_title or 'Live Now!'}\n"
                            f"**{display}** is live on TikTok — come watch!\n\n"
                            f"[**➜ Watch the stream**]({profile_url})"
                        ),
                        color=discord.Color.from_rgb(83, 252, 31),
                        timestamp=discord.utils.utcnow(),
                    )
                    embed.set_author(
                        name=f"{display} is live on TikTok!",
                        url=profile_url,
                        icon_url=tiktok_icon,
                    )
                    if thumbnail_url:
                        embed.set_image(url=thumbnail_url)
                    embed.add_field(name="🟢 Status", value="**Live**", inline=True)
                    if viewers:
                        embed.add_field(name="👥 Viewers", value=f"**{viewers:,}**", inline=True)
                    embed.set_footer(text="TikTok Live • Rep Bot", icon_url=tiktok_icon)

                    notify_ids = account.get("notify_channels", [TIKTOK_NOTIFICATION_CHANNEL_ID])
                    for ch_id in notify_ids:
                        ch = bot.get_channel(ch_id)
                        if isinstance(ch, discord.TextChannel):
                            try:
                                await ch.send(
                                    content=f"🟢 @everyone Watch **{display}** live on TikTok! → {profile_url}",
                                    embed=embed,
                                    allowed_mentions=discord.AllowedMentions(everyone=True),
                                )
                            except Exception as e:
                                print(f"[TikTok] Failed to send to channel {ch_id} for {uid}: {e}")
                except Exception as e:
                    print(f"[TikTok] Failed to send notification for {uid}: {e}")

            elif not is_live and was_live:
                _tiktok_offline_count[uid] = _tiktok_offline_count.get(uid, 0) + 1
                if _tiktok_offline_count[uid] >= _OFFLINE_CONFIRM_CHECKS:
                    _tiktok_offline_count[uid] = 0
                    _tiktok_live_state[uid] = False
                    _tiktok_live_state_save(uid, False)

        await asyncio.sleep(TIKTOK_LIVE_POLL_INTERVAL)


async def _tiktok_video_monitor_loop() -> None:
    """Background task: checks for new TikTok uploads and posts notifications."""
    _tiktok_db_init()
    await bot.wait_until_ready()

    # Seed the DB with the current latest video so we don't alert on startup
    for account in TIKTOK_ACCOUNTS:
        uid = account["unique_id"]
        if _tiktok_db_get(uid) is None:
            video = await _fetch_latest_tiktok_video(uid)
            if video:
                _tiktok_db_set(uid, video["id"])

    while not bot.is_closed():
        await asyncio.sleep(TIKTOK_VIDEO_POLL_INTERVAL)
        for account in TIKTOK_ACCOUNTS:
            uid = account["unique_id"]
            display = account["display"]
            try:
                video = await _fetch_latest_tiktok_video(uid)
                if video is None:
                    continue
                last_id = _tiktok_db_get(uid)
                if last_id == video["id"]:
                    continue  # no new upload

                # New video detected
                _tiktok_db_set(uid, video["id"])

                tiktok_icon  = "https://sf16-website-login.neutral.ttwstatic.com/obj/tiktok_web_login_static/tiktok/webapp/main/webapp-desktop/8152cef44f4d664f67.png"
                profile_url  = f"https://www.tiktok.com/{uid}"

                embed = discord.Embed(
                    description=(
                        f"## 🎬  {video['desc']}\n"
                        f"**{display}** just posted a new TikTok — go check it out!\n\n"
                        f"[**➜ Watch the video**]({video['url']})"
                    ),
                    color=discord.Color.from_rgb(254, 44, 85),
                    timestamp=discord.utils.utcnow(),
                )
                embed.set_author(
                    name=f"{display} posted a new TikTok!",
                    url=profile_url,
                    icon_url=tiktok_icon,
                )
                if video.get("thumbnail"):
                    embed.set_image(url=video["thumbnail"])
                embed.add_field(name="🎬 Type", value="**New Upload**", inline=True)
                embed.add_field(name="📱 Platform", value="**TikTok**", inline=True)
                embed.set_footer(
                    text="TikTok • New Upload • Rep Bot",
                    icon_url=tiktok_icon,
                )

                notify_ids = account.get("notify_channels", [TIKTOK_NOTIFICATION_CHANNEL_ID])
                for ch_id in notify_ids:
                    ch = bot.get_channel(ch_id)
                    if isinstance(ch, discord.TextChannel):
                        try:
                            await ch.send(
                                content=f"🎬 @everyone **{display}** just posted a new TikTok! → {video['url']}",
                                embed=embed,
                                allowed_mentions=discord.AllowedMentions(everyone=True),
                            )
                        except Exception as e:
                            print(f"[TikTok Video] Failed to send to channel {ch_id} for {uid}: {e}")
            except Exception:
                pass  # Never crash the monitor loop


# ---------------------------------------------------------------------------
# Twitch live monitor
# ---------------------------------------------------------------------------

TWITCH_NOTIFICATION_CHANNEL_ID = 1481284485252255755   # same channel as TikTok notifications
TWITCH_LIVE_POLL_INTERVAL       = 60                   # seconds between checks

TWITCH_ACCOUNTS = [
    {
        "login":   "richieheretokill",
        "display": "richieheretokill",
        "url":     "https://www.twitch.tv/richieheretokill?sr=a",
    },
]

# Tracks which Twitch accounts are currently known to be live
_twitch_live_state: dict[str, bool] = {a["login"]: False for a in TWITCH_ACCOUNTS}
_twitch_offline_count: dict[str, int] = {a["login"]: 0 for a in TWITCH_ACCOUNTS}

# Twitch GQL uses the public web client-id — no OAuth required
_TWITCH_GQL_URL       = "https://gql.twitch.tv/gql"
_TWITCH_GQL_CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"


async def _check_twitch_live(login: str) -> tuple[bool, dict | None]:
    """Return (is_live, stream_info_or_None) using Twitch's public GQL API."""
    query = [
        {
            "operationName": "StreamMetadata",
            "variables": {"channelLogin": login},
            "extensions": {
                "persistedQuery": {
                    "version": 1,
                    "sha256Hash": "059c4653b788f5bdb2f5a2d2a24b0ddc3831a15079001a3d927556a96fb0517f",
                }
            },
        }
    ]
    headers = {
        "Client-ID": _TWITCH_GQL_CLIENT_ID,
        "Content-Type": "application/json",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36"
        ),
    }
    try:
        async with httpx.AsyncClient(headers=headers, timeout=10, follow_redirects=True) as hx:
            resp = await hx.post(_TWITCH_GQL_URL, json=query)
        data = resp.json()
        user = (data[0].get("data") or {}).get("user") or {}
        stream = user.get("stream")
        if not stream:
            return False, None
        return True, stream
    except Exception:
        return False, None


async def _twitch_monitor_loop() -> None:
    """Background task: polls Twitch accounts and sends Discord notifications."""
    await bot.wait_until_ready()
    channel = bot.get_channel(TWITCH_NOTIFICATION_CHANNEL_ID)

    # Restore persisted live states — prevents duplicate pings on restart
    _twitch_live_state_init()
    saved_twitch = _twitch_live_state_load()
    for login in list(_twitch_live_state.keys()):
        if login in saved_twitch:
            _twitch_live_state[login] = saved_twitch[login]

    while not bot.is_closed():
        for account in TWITCH_ACCOUNTS:
            login   = account["login"]
            display = account["display"]
            url     = account["url"]
            try:
                is_live, stream = await _check_twitch_live(login)
                was_live = _twitch_live_state.get(login, False)

                if is_live:
                    # Confirmed live — reset the offline buffer
                    _twitch_offline_count[login] = 0

                if is_live and not was_live:
                    _twitch_live_state[login] = True
                    _twitch_live_state_save(login, True)
                    if isinstance(channel, discord.TextChannel):
                        stream_title = (stream or {}).get("title", "") or "Live Now!"
                        game         = ((stream or {}).get("game") or {}).get("name", "")
                        viewers      = (stream or {}).get("viewersCount", 0)
                        twitch_icon  = "https://static.twitchcdn.net/assets/favicon-32-e29e246c157142c1.png"
                        # Twitch live preview thumbnail — always available for any live stream
                        preview_img  = (
                            f"https://static-cdn.jtvnw.net/previews-ttv/"
                            f"live_user_{login}-640x360.jpg?t={int(discord.utils.utcnow().timestamp())}"
                        )

                        embed = discord.Embed(
                            description=(
                                f"## 🟣  {stream_title}\n"
                                f"**{display}** is live on Twitch — come watch!\n\n"
                                f"[**➜ Watch the stream**]({url})"
                            ),
                            color=discord.Color.from_rgb(145, 71, 255),
                            timestamp=discord.utils.utcnow(),
                        )
                        embed.set_author(
                            name=f"{display} is live on Twitch!",
                            url=url,
                            icon_url=twitch_icon,
                        )
                        embed.set_image(url=preview_img)
                        embed.add_field(name="🟣 Status", value="**Live**", inline=True)
                        if game:
                            embed.add_field(name="🎮 Playing", value=f"**{game}**", inline=True)
                        if viewers:
                            embed.add_field(name="👥 Viewers", value=f"**{viewers:,}**", inline=True)
                        embed.set_footer(
                            text="Twitch Live • Rep Bot",
                            icon_url=twitch_icon,
                        )

                        await channel.send(
                            content=f"🟣 @everyone Watch **{display}** with me on Twitch! → {url}",
                            embed=embed,
                            allowed_mentions=discord.AllowedMentions(everyone=True),
                        )
                elif not is_live and was_live:
                    # Don't flip offline on a single failed check — require
                    # OFFLINE_CONFIRM_CHECKS consecutive non-live polls first
                    _twitch_offline_count[login] = _twitch_offline_count.get(login, 0) + 1
                    if _twitch_offline_count[login] >= _OFFLINE_CONFIRM_CHECKS:
                        _twitch_offline_count[login] = 0
                        _twitch_live_state[login] = False
                        _twitch_live_state_save(login, False)

            except Exception:
                pass  # never crash the monitor loop

        await asyncio.sleep(TWITCH_LIVE_POLL_INTERVAL)


# ---------------------------------------------------------------------------
# Kick live monitor
# ---------------------------------------------------------------------------

KICK_NOTIFICATION_CHANNEL_ID = 1481284485252255755
KICK_LIVE_POLL_INTERVAL       = 60

KICK_ACCOUNTS = [
    {
        "slug":    "richieheretokill",
        "display": "richieheretokill",
        "url":     "https://kick.com/richieheretokill",
    },
]

_kick_live_state: dict[str, bool] = {a["slug"]: False for a in KICK_ACCOUNTS}
_kick_offline_count: dict[str, int] = {a["slug"]: 0 for a in KICK_ACCOUNTS}


def _kick_live_state_init() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS kick_live_state (slug TEXT PRIMARY KEY, is_live INTEGER NOT NULL DEFAULT 0)"
        )
        conn.commit()


def _kick_live_state_load() -> dict[str, bool]:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute("SELECT slug, is_live FROM kick_live_state").fetchall()
        return {r[0]: bool(r[1]) for r in rows}


def _kick_live_state_save(slug: str, is_live: bool) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO kick_live_state (slug, is_live) VALUES (?,?) "
            "ON CONFLICT(slug) DO UPDATE SET is_live=excluded.is_live",
            (slug, int(is_live)),
        )
        conn.commit()


async def _check_kick_live(slug: str) -> tuple[bool, dict | None]:
    """Return (is_live, stream_info_or_None) using Kick's public channel API.
    Raises on network/parse errors so the monitor loop can skip without flipping state.
    """
    url = f"https://kick.com/api/v2/channels/{slug}"
    headers = {
        "Accept": "application/json",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36"
        ),
    }
    async with httpx.AsyncClient(headers=headers, timeout=15, follow_redirects=True) as hx:
        resp = await hx.get(url)
    resp.raise_for_status()
    data = resp.json()
    livestream = data.get("livestream")
    if not livestream:
        return False, None
    return True, livestream


async def _kick_monitor_loop() -> None:
    """Background task: polls Kick accounts and sends Discord notifications."""
    await bot.wait_until_ready()
    channel = bot.get_channel(KICK_NOTIFICATION_CHANNEL_ID)

    _kick_live_state_init()
    saved = _kick_live_state_load()
    for slug in list(_kick_live_state.keys()):
        if slug in saved:
            _kick_live_state[slug] = saved[slug]

    kick_icon = "https://kick.com/favicon.ico"

    while not bot.is_closed():
        # Re-fetch channel each loop in case cache was lost after reconnect
        channel = bot.get_channel(KICK_NOTIFICATION_CHANNEL_ID)
        for account in KICK_ACCOUNTS:
            slug    = account["slug"]
            display = account["display"]
            url     = account["url"]
            # Retry up to 3 times before giving up on this poll cycle
            is_live: bool | None = None
            stream: dict | None = None
            for attempt in range(3):
                try:
                    is_live, stream = await _check_kick_live(slug)
                    break
                except Exception as e:
                    print(f"[Kick] attempt {attempt+1}/3 failed for {slug}: {e}")
                    if attempt < 2:
                        await asyncio.sleep(10)

            if is_live is None:
                print(f"[Kick] All checks failed for {slug} — skipping this poll")
                continue

            was_live = _kick_live_state.get(slug, False)

            if is_live:
                _kick_offline_count[slug] = 0

            if is_live and not was_live:
                _kick_live_state[slug] = True
                _kick_live_state_save(slug, True)
                try:
                    if isinstance(channel, discord.TextChannel):
                        stream_title  = (stream or {}).get("session_title", "") or "Live Now!"
                        category      = ((stream or {}).get("categories") or [{}])[0].get("name", "")
                        viewers       = (stream or {}).get("viewer_count", 0)
                        thumbnail_url = (stream or {}).get("thumbnail", {})
                        if isinstance(thumbnail_url, dict):
                            thumbnail_url = thumbnail_url.get("url", "")

                        embed = discord.Embed(
                            description=(
                                f"## 🟢  {stream_title}\n"
                                f"**{display}** is live on Kick — come watch!\n\n"
                                f"[**➜ Watch the stream**]({url})"
                            ),
                            color=discord.Color.from_rgb(83, 252, 31),
                            timestamp=discord.utils.utcnow(),
                        )
                        embed.set_author(
                            name=f"{display} is live on Kick!",
                            url=url,
                            icon_url=kick_icon,
                        )
                        if thumbnail_url:
                            embed.set_image(url=thumbnail_url)
                        embed.add_field(name="🟢 Status", value="**Live**", inline=True)
                        if category:
                            embed.add_field(name="🎮 Category", value=f"**{category}**", inline=True)
                        if viewers:
                            embed.add_field(name="👥 Viewers", value=f"**{viewers:,}**", inline=True)
                        embed.set_footer(text="Kick Live • Rep Bot", icon_url=kick_icon)

                        await channel.send(
                            content=f"🟢 @everyone Watch **{display}** live on Kick! → {url}",
                            embed=embed,
                            allowed_mentions=discord.AllowedMentions(everyone=True),
                        )
                except Exception as e:
                    print(f"[Kick] Failed to send notification for {slug}: {e}")

            elif not is_live and was_live:
                _kick_offline_count[slug] = _kick_offline_count.get(slug, 0) + 1
                if _kick_offline_count[slug] >= _OFFLINE_CONFIRM_CHECKS:
                    _kick_offline_count[slug] = 0
                    _kick_live_state[slug] = False
                    _kick_live_state_save(slug, False)

        await asyncio.sleep(KICK_LIVE_POLL_INTERVAL)


# ---------------------------------------------------------------------------
# Giveaway system
# ---------------------------------------------------------------------------

GIVEAWAY_CHANNEL_ID = 1482553762743717889
GIVEAWAY_EMOJI = "\U0001f389"

TRADE_CHANNEL_ID = 1487780838405046312

# active_giveaways[message_id] = {"end_time": float, "winners": int, "prize": str, "channel_id": int}
_active_giveaways: dict[int, dict] = {}


def _parse_duration(text: str) -> int | None:
    """Parse a human duration string into seconds. Returns None if unparseable."""
    import re
    text = text.strip().lower()
    pattern = re.fullmatch(
        r"(\d+)\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days|w|week|weeks)",
        text,
    )
    if not pattern:
        return None
    amount = int(pattern.group(1))
    unit = pattern.group(2)
    if unit in ("s", "sec", "secs", "second", "seconds"):
        return amount
    if unit in ("m", "min", "mins", "minute", "minutes"):
        return amount * 60
    if unit in ("h", "hr", "hrs", "hour", "hours"):
        return amount * 3600
    if unit in ("d", "day", "days"):
        return amount * 86400
    if unit in ("w", "week", "weeks"):
        return amount * 604800
    return None


def _giveaway_embed(prize: str, description: str, winners: int, end_ts: float, host: discord.Member | discord.User) -> discord.Embed:
    embed = discord.Embed(
        title=f"{GIVEAWAY_EMOJI} GIVEAWAY {GIVEAWAY_EMOJI}",
        description=(
            f"**Prize:** {prize}\n"
            + (f"**Description:** {description}\n" if description else "")
            + f"\nReact with {GIVEAWAY_EMOJI} to enter!\n"
            f"**Ends:** <t:{int(end_ts)}:R> (<t:{int(end_ts)}:f>)\n"
            f"**Winners:** {winners}"
        ),
        color=discord.Color.gold(),
    )
    embed.set_footer(text=f"Hosted by {host.display_name}", icon_url=host.display_avatar.url)
    return embed


async def _end_giveaway(message_id: int) -> None:
    data = _active_giveaways.pop(message_id, None)
    if data is None:
        return

    channel = bot.get_channel(data["channel_id"])
    if not isinstance(channel, discord.TextChannel):
        return

    try:
        message = await channel.fetch_message(message_id)
    except (discord.NotFound, discord.HTTPException):
        return

    # Collect entrants from the reaction — resolve to Member so display names work
    reaction = discord.utils.get(message.reactions, emoji=GIVEAWAY_EMOJI)
    entrants: list[discord.Member] = []
    guild = channel.guild
    if reaction:
        async for user in reaction.users():
            if user.bot:
                continue
            member = guild.get_member(user.id)
            if member is None:
                try:
                    member = await guild.fetch_member(user.id)
                except (discord.NotFound, discord.HTTPException):
                    continue  # User left the server — skip them
            entrants.append(member)

    prize = data["prize"]
    winner_count = data["winners"]

    embed = message.embeds[0] if message.embeds else discord.Embed(title="Giveaway Ended")
    embed.color = discord.Color.dark_grey()
    embed.title = f"\U0001f6ab GIVEAWAY ENDED \u2014 {prize}"

    if not entrants:
        embed.description = "No valid entries. No winner was drawn."
        await message.edit(embed=embed)
        await channel.send(f"\U0001f6ab The giveaway for **{prize}** has ended. No one entered!")
        return

    import random
    winners = random.sample(entrants, min(winner_count, len(entrants)))
    winner_mentions = ", ".join(w.mention for w in winners)
    winner_names = ", ".join(w.display_name for w in winners)

    embed.description = f"**Winners:** {winner_mentions}\n**Prize:** {prize}"
    await message.edit(embed=embed)
    await channel.send(
        f"\U0001f389 Congratulations {winner_mentions} (**{winner_names}**)! You won **{prize}**!",
        allowed_mentions=discord.AllowedMentions(users=True),
    )


class GiveawayModal(discord.ui.Modal, title="Create a Giveaway"):
    duration = discord.ui.TextInput(
        label="Duration",
        placeholder="Ex: 10 minutes, 1 hour, 2 days",
        required=True,
        max_length=32,
    )
    winners = discord.ui.TextInput(
        label="Number of Winners",
        placeholder="1",
        default="1",
        required=True,
        max_length=3,
    )
    prize = discord.ui.TextInput(
        label="Prize",
        placeholder="What are you giving away?",
        required=True,
        max_length=200,
    )
    description = discord.ui.TextInput(
        label="Description",
        placeholder="Optional extra details about the giveaway...",
        required=False,
        style=discord.TextStyle.paragraph,
        max_length=500,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        assert interaction.guild is not None

        # Validate duration
        seconds = _parse_duration(self.duration.value)
        if seconds is None or seconds < 5:
            await interaction.response.send_message(
                "Invalid duration. Use a format like `10 minutes`, `2 hours`, or `1 day`.",
                ephemeral=True,
            )
            return

        # Validate winner count
        try:
            winner_count = max(1, int(self.winners.value))
        except ValueError:
            await interaction.response.send_message(
                "Number of winners must be a whole number.", ephemeral=True
            )
            return

        channel = bot.get_channel(GIVEAWAY_CHANNEL_ID)
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message(
                "Could not find the giveaway channel.", ephemeral=True
            )
            return

        end_ts = time.time() + seconds
        embed = _giveaway_embed(
            prize=self.prize.value,
            description=self.description.value or "",
            winners=winner_count,
            end_ts=end_ts,
            host=interaction.user,
        )
        msg = await channel.send(embed=embed)
        await msg.add_reaction(GIVEAWAY_EMOJI)

        # Store and schedule end
        _active_giveaways[msg.id] = {
            "channel_id": channel.id,
            "prize": self.prize.value,
            "winners": winner_count,
            "end_time": end_ts,
        }
        asyncio.get_event_loop().create_task(_schedule_giveaway_end(msg.id, seconds))

        await interaction.response.send_message(
            f"\u2705 Giveaway started in {channel.mention}!", ephemeral=True
        )


async def _schedule_giveaway_end(message_id: int, seconds: int) -> None:
    await asyncio.sleep(seconds)
    await _end_giveaway(message_id)


# ---------------------------------------------------------------------------
# Ticket system
# ---------------------------------------------------------------------------

TICKET_PANEL_CHANNEL_ID = 1488953233392144605
TICKET_CATEGORY_ID = 1485193013213921311
TICKET_CATEGORY_BY_GUILD: dict[int, int] = {
    1476769778948509861: 1485193013213921311,
    1487218537796731103: 1488953448660603001,
}
TICKET_STAFF_ROLE_NAMES = {"Moderator", "Manager", "Administrator", "Admin"}
TICKET_STAFF_ROLE_IDS: set[int] = {1494700747294638171}


SHOP_OWNER_ROLE_ID   = 1487773069970899036
SHOP_STAFF_ROLE_IDS: set[int] = {1487773069970899036, 1494875163873775816, 1495113658773016608}
SHOP_BROUGHT_ROLE_ID = 1487774475666587729  # Role given to the customer when marked as "Brought"
SHOP_TRANSCRIPT_CHANNEL_ID = 1487773881812127811


async def _send_shop_ticket_transcript(
    channel: discord.TextChannel, closed_by: discord.abc.User
) -> None:
    """Fetch all messages from a shop ticket channel and post a transcript."""
    transcript_ch = channel.guild.get_channel(SHOP_TRANSCRIPT_CHANNEL_ID)
    if not isinstance(transcript_ch, discord.TextChannel):
        return

    # Collect messages oldest-first (limit 500 to stay reasonable)
    messages: list[discord.Message] = []
    async for msg in channel.history(limit=500, oldest_first=True):
        messages.append(msg)

    # Build plain-text transcript
    lines: list[str] = [
        f"=== Ticket Transcript: #{channel.name} ===",
        f"Closed by: {closed_by} ({closed_by.id})",
        f"Total messages: {len(messages)}",
        "=" * 50,
        "",
    ]
    for msg in messages:
        ts = msg.created_at.strftime("%Y-%m-%d %H:%M:%S UTC")
        content = msg.content or ""
        if msg.embeds:
            for emb in msg.embeds:
                if emb.title:
                    content += f" [Embed: {emb.title}]"
                if emb.description:
                    content += f" — {emb.description}"
        if msg.attachments:
            content += " " + " ".join(f"[Attachment: {a.filename}]" for a in msg.attachments)
        lines.append(f"[{ts}] {msg.author} ({msg.author.id}): {content}")

    transcript_text = "\n".join(lines)
    transcript_bytes = transcript_text.encode("utf-8")
    file = discord.File(
        fp=__import__("io").BytesIO(transcript_bytes),
        filename=f"transcript-{channel.name}.txt",
    )

    # Build summary embed
    embed = discord.Embed(
        title=f"\U0001f4cb Ticket Transcript — #{channel.name}",
        color=discord.Color.blurple(),
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(name="Closed by", value=closed_by.mention, inline=True)
    embed.add_field(name="Messages", value=str(len(messages)), inline=True)
    # Try to pull opener from channel topic
    if channel.topic:
        import re as _re
        m = _re.search(r"\((\d+)\)$", channel.topic)
        if m:
            embed.add_field(name="Opened by", value=f"<@{m.group(1)}>", inline=True)
    embed.set_footer(text="Rep Bot • Transcript")

    try:
        await transcript_ch.send(embed=embed, file=file)
    except (discord.Forbidden, discord.HTTPException):
        pass


def _ticket_claim_db_path() -> str:
    return os.path.join(os.path.dirname(__file__), "tiktok_seen.db")


def _ticket_claim_db_init() -> None:
    conn = sqlite3.connect(_ticket_claim_db_path())
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS ticket_claims "
            "(channel_id INTEGER PRIMARY KEY, claimer_id INTEGER NOT NULL, "
            "customer_id INTEGER, locked INTEGER NOT NULL DEFAULT 1)"
        )
        # Migrate existing tables that are missing the new columns
        for col, definition in (("customer_id", "INTEGER"), ("locked", "INTEGER NOT NULL DEFAULT 1")):
            try:
                conn.execute(f"ALTER TABLE ticket_claims ADD COLUMN {col} {definition}")
            except Exception:
                pass
        conn.commit()
    finally:
        conn.close()


def _ticket_claim_get(channel_id: int) -> int | None:
    conn = sqlite3.connect(_ticket_claim_db_path())
    try:
        row = conn.execute(
            "SELECT claimer_id FROM ticket_claims WHERE channel_id = ?", (channel_id,)
        ).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def _ticket_claim_get_customer(channel_id: int) -> int | None:
    conn = sqlite3.connect(_ticket_claim_db_path())
    try:
        row = conn.execute(
            "SELECT customer_id FROM ticket_claims WHERE channel_id = ?", (channel_id,)
        ).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def _ticket_claim_is_locked(channel_id: int) -> bool:
    conn = sqlite3.connect(_ticket_claim_db_path())
    try:
        row = conn.execute(
            "SELECT locked FROM ticket_claims WHERE channel_id = ?", (channel_id,)
        ).fetchone()
        return bool(row[0]) if row else False
    finally:
        conn.close()


def _ticket_claim_set_unlocked(channel_id: int) -> None:
    conn = sqlite3.connect(_ticket_claim_db_path())
    try:
        conn.execute(
            "UPDATE ticket_claims SET locked = 0 WHERE channel_id = ?", (channel_id,)
        )
        conn.commit()
    finally:
        conn.close()


def _ticket_claim_set(channel_id: int, claimer_id: int, customer_id: int | None = None) -> None:
    conn = sqlite3.connect(_ticket_claim_db_path())
    try:
        # Try to update an existing pre-saved row (claimer_id was 0)
        affected = conn.execute(
            "UPDATE ticket_claims SET claimer_id = ?, locked = 1 WHERE channel_id = ?",
            (claimer_id, channel_id),
        ).rowcount
        if affected == 0:
            # No pre-saved row — insert fresh
            conn.execute(
                "INSERT OR IGNORE INTO ticket_claims (channel_id, claimer_id, customer_id, locked) "
                "VALUES (?, ?, ?, 1)",
                (channel_id, claimer_id, customer_id),
            )
        conn.commit()
    finally:
        conn.close()


def _ticket_save_customer(channel_id: int, customer_id: int) -> None:
    """Store the customer for a shop ticket before it is claimed."""
    conn = sqlite3.connect(_ticket_claim_db_path())
    try:
        conn.execute(
            "INSERT OR IGNORE INTO ticket_claims (channel_id, claimer_id, customer_id, locked) VALUES (?, 0, ?, 0)",
            (channel_id, customer_id),
        )
        # If row already exists (shouldn't happen here) update customer_id
        conn.execute(
            "UPDATE ticket_claims SET customer_id = ? WHERE channel_id = ? AND claimer_id = 0",
            (customer_id, channel_id),
        )
        conn.commit()
    finally:
        conn.close()


class TicketCloseView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Close Ticket",
        style=discord.ButtonStyle.danger,
        emoji="\U0001f512",
        custom_id="ticket_close",
    )
    async def close_ticket(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        assert interaction.guild is not None
        channel = interaction.channel
        if not isinstance(channel, discord.TextChannel):
            return
        embed = discord.Embed(
            description=f"\U0001f512 Ticket closed by {interaction.user.mention}. Deleting in 5 seconds...",
            color=discord.Color.red(),
        )
        await interaction.response.send_message(embed=embed)
        await asyncio.sleep(5)
        await channel.delete(reason=f"Ticket closed by {interaction.user}")


async def _handle_brought_button(interaction: discord.Interaction) -> None:
    """Shared logic for the 'Brought' button in shop ticket views.

    Restricted to SHOP_OWNER_ROLE_ID. Adds SHOP_BROUGHT_ROLE_ID to the
    member who originally opened the ticket.
    """
    assert interaction.guild is not None
    member = interaction.guild.get_member(interaction.user.id)
    if not member or not any(r.id in SHOP_STAFF_ROLE_IDS for r in member.roles):
        await interaction.response.send_message(
            "Only shop owners can use this button.", ephemeral=True
        )
        return

    channel = interaction.channel
    if not isinstance(channel, discord.TextChannel):
        return

    customer_id = _ticket_claim_get_customer(channel.id)
    if not customer_id:
        await interaction.response.send_message(
            "❌ Could not find the member who opened this ticket.", ephemeral=True
        )
        return

    customer = interaction.guild.get_member(customer_id)
    if customer is None:
        try:
            customer = await interaction.guild.fetch_member(customer_id)
        except (discord.NotFound, discord.HTTPException):
            customer = None

    if customer is None:
        await interaction.response.send_message(
            "❌ The member who opened this ticket is no longer in the server.", ephemeral=True
        )
        return

    brought_role = interaction.guild.get_role(SHOP_BROUGHT_ROLE_ID)
    if brought_role is None:
        await interaction.response.send_message(
            "❌ Could not find the Brought role. Please contact an admin.", ephemeral=True
        )
        return

    if brought_role in customer.roles:
        await interaction.response.send_message(
            f"ℹ️ {customer.mention} already has the **{brought_role.name}** role.", ephemeral=True
        )
        return

    try:
        await customer.add_roles(brought_role, reason=f"Marked as Brought by {interaction.user}")
    except (discord.Forbidden, discord.HTTPException) as exc:
        await interaction.response.send_message(
            f"❌ Failed to add role: {exc}", ephemeral=True
        )
        return

    embed = discord.Embed(
        description=(
            f"✅ {customer.mention} has been marked as **Brought** and given the "
            f"**{brought_role.name}** role."
        ),
        color=discord.Color.green(),
    )
    await interaction.response.send_message(embed=embed)


class ShopTicketCloseView(discord.ui.View):
    """Ticket panel for shop server — Claim + Brought + Close buttons."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Claim Ticket",
        style=discord.ButtonStyle.success,
        emoji="\u270b",
        custom_id="ticket_claim",
    )
    async def claim_ticket(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        assert interaction.guild is not None
        member = interaction.guild.get_member(interaction.user.id)
        if not member or not any(r.id in SHOP_STAFF_ROLE_IDS for r in member.roles):
            await interaction.response.send_message(
                "Only shop owners can claim tickets.", ephemeral=True
            )
            return
        channel = interaction.channel
        if not isinstance(channel, discord.TextChannel):
            return
        # Check if already claimed
        existing = _ticket_claim_get(channel.id)
        if existing:
            claimer = interaction.guild.get_member(existing)
            name = claimer.display_name if claimer else f"<@{existing}>"
            await interaction.response.send_message(
                f"This ticket has already been claimed by **{name}**.", ephemeral=True
            )
            return
        # Mark as claimed (locked=1 set inside)
        _ticket_claim_set(channel.id, interaction.user.id)
        # Swap view to claimed (removes claim button)
        await interaction.response.edit_message(view=ShopTicketClaimedView())

        # --- Lock the ENTIRE shop-owner role out of the channel, then re-grant only the claimer ---
        shop_owner_role = interaction.guild.get_role(SHOP_OWNER_ROLE_ID)
        if shop_owner_role:
            try:
                await channel.set_permissions(
                    shop_owner_role,
                    send_messages=False,
                    read_messages=True,
                    reason="Ticket locked to claiming owner only",
                )
            except (discord.Forbidden, discord.HTTPException):
                pass
        # Also lock role 1495113658773016608 out of typing once ticket is claimed
        _extra_lock_role = interaction.guild.get_role(1495113658773016608)
        if _extra_lock_role:
            try:
                await channel.set_permissions(
                    _extra_lock_role,
                    send_messages=False,
                    read_messages=True,
                    reason="Ticket locked to claiming owner only",
                )
            except (discord.Forbidden, discord.HTTPException):
                pass
        try:
            await channel.set_permissions(
                member,
                send_messages=True,
                read_messages=True,
                reason="Claimer granted exclusive access",
            )
        except (discord.Forbidden, discord.HTTPException):
            pass

        embed = discord.Embed(color=discord.Color.green())
        embed.add_field(
            name="\u270b Ticket Claimed",
            value=f"{interaction.user.mention} is now exclusively handling this order.",
            inline=False,
        )
        embed.add_field(
            name="\U0001f512 Owner Chat Locked",
            value=(
                "Only the claiming owner can currently send messages.\n"
                "• **@mention another owner** to give them access to this ticket."
            ),
            inline=False,
        )
        await channel.send(
            embed=embed,
            allowed_mentions=discord.AllowedMentions(users=True),
        )

    @discord.ui.button(
        label="Brought",
        style=discord.ButtonStyle.success,
        emoji="✅",
        custom_id="ticket_brought",
    )
    async def brought(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await _handle_brought_button(interaction)

    @discord.ui.button(
        label="Close Ticket",
        style=discord.ButtonStyle.danger,
        emoji="\U0001f512",
        custom_id="ticket_close_shop",
    )
    async def close_ticket(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        channel = interaction.channel
        if not isinstance(channel, discord.TextChannel):
            return
        embed = discord.Embed(
            description=f"\U0001f512 Ticket closed by {interaction.user.mention}. Deleting in 5 seconds...",
            color=discord.Color.red(),
        )
        await interaction.response.send_message(embed=embed)
        await _send_shop_ticket_transcript(channel, interaction.user)
        await asyncio.sleep(5)
        await channel.delete(reason=f"Ticket closed by {interaction.user}")


class ShopTicketClaimedView(discord.ui.View):
    """Ticket panel after claim — Brought + Close buttons."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Brought",
        style=discord.ButtonStyle.success,
        emoji="✅",
        custom_id="ticket_brought_claimed",
    )
    async def brought(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await _handle_brought_button(interaction)

    @discord.ui.button(
        label="Close Ticket",
        style=discord.ButtonStyle.danger,
        emoji="\U0001f512",
        custom_id="ticket_close_shop_claimed",
    )
    async def close_ticket(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        channel = interaction.channel
        if not isinstance(channel, discord.TextChannel):
            return
        embed = discord.Embed(
            description=f"\U0001f512 Ticket closed by {interaction.user.mention}. Deleting in 5 seconds...",
            color=discord.Color.red(),
        )
        await interaction.response.send_message(embed=embed)
        await _send_shop_ticket_transcript(channel, interaction.user)
        await asyncio.sleep(5)
        await channel.delete(reason=f"Ticket closed by {interaction.user}")


async def _create_ticket(
    interaction: discord.Interaction,
    ticket_type: str,
    label: str,
    emoji: str,
    product: str = "",
) -> None:
    assert interaction.guild is not None
    guild = interaction.guild
    user = interaction.user

    # Use the guild-specific ticket category
    cat_id = TICKET_CATEGORY_BY_GUILD.get(guild.id, TICKET_CATEGORY_ID)
    category = guild.get_channel(cat_id)
    if category is None or not isinstance(category, discord.CategoryChannel):
        await interaction.followup.send(
            "Could not find the ticket category. Please contact an admin.",
            ephemeral=True,
        )
        return

    # Check for an existing open ticket for this user in this category
    safe_type = "".join(c if c.isalnum() or c == "-" else "-" for c in ticket_type.lower())
    safe_user = "".join(c if c.isalnum() or c == "-" else "-" for c in user.name.lower())
    safe_name = f"{safe_type}-{safe_user}"[:32]
    existing = discord.utils.get(category.text_channels, name=safe_name)
    if existing:
        await interaction.followup.send(
            f"You already have an open ticket: {existing.mention}", ephemeral=True
        )
        return

    # Build permission overwrites
    overwrites: dict = {
        guild.default_role: discord.PermissionOverwrite(read_messages=False),
        guild.me: discord.PermissionOverwrite(
            read_messages=True, send_messages=True, manage_channels=True
        ),
        user: discord.PermissionOverwrite(
            read_messages=True, send_messages=True, attach_files=True, embed_links=True
        ),
    }
    SHOP_STAFF_ROLE_ID = 1487773069970899036
    for role in guild.roles:
        if role.name in TICKET_STAFF_ROLE_NAMES or role.id in ALLOWED_ROLE_IDS or role.id in TICKET_STAFF_ROLE_IDS:
            overwrites[role] = discord.PermissionOverwrite(
                read_messages=True, send_messages=True, manage_messages=True
            )
        if role.id in SHOP_STAFF_ROLE_IDS:
            overwrites[role] = discord.PermissionOverwrite(
                read_messages=True, send_messages=True, manage_messages=True
            )

    try:
        channel = await guild.create_text_channel(
            name=safe_name,
            category=category,
            overwrites=overwrites,
            topic=f"{ticket_type} | Opened by {user} ({user.id})",
        )
    except discord.Forbidden:
        await interaction.followup.send(
            "I don't have permission to create a ticket channel.", ephemeral=True
        )
        return

    TICKET_COLORS = {
        "general": discord.Color.blue(),
        "middleman": discord.Color.green(),
        "giveaway": discord.Color.purple(),
        "scammer": discord.Color.red(),
    }

    description = f"Hello {user.mention}! \U0001f44b\n\n"
    if product:
        description += f"**Item they want to buy:** {product}\n\n"
    if guild.id == 1487218537796731103 and product:
        description += (
            "> ⚠️ **PayPal Notice:** If you are from outside the UK and using PayPal, "
            "you will need to pay a **$1.50 PayPal charge** on top of the price discussed.\n\n"
        )
    description += (
        f"Thank you for opening a **{label}** ticket.\n"
        f"A staff member will be with you shortly."
    )

    embed = discord.Embed(
        title=f"{emoji} {label}",
        description=description,
        color=TICKET_COLORS.get(ticket_type, discord.Color.blurple()),
    )
    embed.set_footer(
        text=f"Ticket opened by {user.display_name}",
        icon_url=user.display_avatar.url,
    )
    notify_content = user.mention
    if guild.id == 1487218537796731103:
        notify_content = f"{user.mention} <@&1487773069970899036>"
        # Pre-save the customer so claim logic can lock them later
        _ticket_save_customer(channel.id, user.id)
    ticket_view = ShopTicketCloseView() if guild.id == 1487218537796731103 else TicketCloseView()
    await channel.send(
        content=notify_content,
        embed=embed,
        view=ticket_view,
        allowed_mentions=discord.AllowedMentions(users=True, roles=True),
    )
    await interaction.followup.send(
        f"\u2705 Your ticket has been created: {channel.mention}", ephemeral=True
    )


class _TicketProductModal(discord.ui.Modal, title="What would you like to buy?"):
    product = discord.ui.TextInput(
        label="Item / Product",
        placeholder="e.g. Kinetic Converter, Ammo pack, Arc Raider skin...",
        min_length=1,
        max_length=200,
    )

    def __init__(self, ticket_type: str, label: str, emoji: str) -> None:
        super().__init__()
        self.ticket_type = ticket_type
        self.label_text  = label
        self.emoji       = emoji

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        await _create_ticket(
            interaction, self.ticket_type, self.label_text, self.emoji,
            product=self.product.value.strip(),
        )


class TicketPanelView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="General Support",
        style=discord.ButtonStyle.primary,
        emoji="\U0001f4e9",
        custom_id="ticket_general",
    )
    async def general_support(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        await _create_ticket(interaction, "general", "General Support", "\U0001f4e9")

    @discord.ui.button(
        label="Report a SCAMMER",
        style=discord.ButtonStyle.danger,
        emoji="\U0001f6a8",
        custom_id="ticket_scammer",
    )
    async def report_scammer(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        await _create_ticket(interaction, "scammer", "Report a SCAMMER", "\U0001f6a8")

    @discord.ui.button(
        label="Middleman",
        style=discord.ButtonStyle.success,
        emoji="\U0001f91d",
        custom_id="ticket_middleman",
    )
    async def middleman(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        await _create_ticket(interaction, "middleman", "Middleman", "\U0001f91d")

    @discord.ui.button(
        label="Giveaway",
        style=discord.ButtonStyle.secondary,
        emoji="\U0001f389",
        custom_id="ticket_giveaway",
    )
    async def giveaway(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        await _create_ticket(interaction, "giveaway", "Giveaway", "\U0001f389")


class ShopTicketPanelView(discord.ui.View):
    """Single-button purchase panel used in server 1487218537796731103."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Purchase",
        style=discord.ButtonStyle.success,
        emoji="\U0001f6d2",
        custom_id="ticket_purchase",
    )
    async def purchase(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.send_modal(
            _TicketProductModal("general", "Purchase", "\U0001f6d2")
        )


# ---------------------------------------------------------------------------
# AFK system
# ---------------------------------------------------------------------------

# Role names that are allowed to use /setafk
AFK_ALLOWED_ROLE_NAMES = {"Moderator", "Manager"}

# (guild_id, user_id) -> (reason, timestamp)
_afk_store: dict[tuple[int, int], tuple[str, float]] = {}


def _is_afk_allowed(member: discord.Member) -> bool:
    """Return True if the member has a Moderator or Manager role, or is an admin."""
    if member.guild_permissions.administrator:
        return True
    return any(r.name in AFK_ALLOWED_ROLE_NAMES for r in member.roles) or _has_mod_role(member)


# ---------------------------------------------------------------------------
# Bot setup
# ---------------------------------------------------------------------------

intents = discord.Intents.default()
intents.members = True
intents.message_content = True
intents.reactions = True

bot = discord.Client(intents=intents, allowed_mentions=discord.AllowedMentions.none())
tree = app_commands.CommandTree(bot)


# ---------------------------------------------------------------------------
# Slash commands
# ---------------------------------------------------------------------------

@tree.command(name="posrep", description="Give a positive reputation point to a member")
@app_commands.describe(
    member="The member to give a positive rep point to",
    review="Optional reason for giving rep",
)
async def posrep(interaction: discord.Interaction, member: discord.Member, review: str) -> None:
    if member.id == interaction.user.id:
        await interaction.response.send_message(
            "You cannot give rep to yourself!", ephemeral=True
        )
        return

    if member.bot:
        await interaction.response.send_message(
            "You cannot give rep to a bot!", ephemeral=True
        )
        return

    assert interaction.guild is not None
    guild_id = interaction.guild.id
    giver_id = interaction.user.id

    # Check total daily rep budget
    total_given = _count_total_reps_given(guild_id, giver_id)
    if total_given >= REP_TOTAL_DAILY_LIMIT:
        await interaction.response.send_message(
            f"You have used all {REP_TOTAL_DAILY_LIMIT} of your daily reps. Come back in 24 hours!",
            ephemeral=True,
        )
        return

    used = _count_recent_reps(guild_id, giver_id, member.id)
    if used >= REP_LIMIT_PER_TARGET:
        await interaction.response.send_message(
            f"You have already repped {member.mention} today. Try someone else!",
            ephemeral=True,
        )
        return

    new_total = _update_rep(guild_id, member.id, 1)
    _log_rep(guild_id, giver_id, member.id, review=review, rep_type="+")
    total_given += 1
    remaining_daily = REP_TOTAL_DAILY_LIMIT - total_given
    level = _get_level(new_total)

    await _update_roles(member, new_total)

    embed = discord.Embed(color=discord.Color.green())
    review_line = f"\n> {review}" if review else ""
    embed.description = (
        f"@ {interaction.user.mention} repped {member.mention}{review_line}\n"
        f"{member.mention} now has **{new_total}** reputation\n"
        f"Tier: **{level}**"
    )
    embed.set_footer(
        text=f"You have used {total_given}/{REP_TOTAL_DAILY_LIMIT} daily reps ({remaining_daily} remaining)."
    )
    await interaction.response.send_message(embed=embed)


@tree.command(name="negrep", description="Remove a reputation point from a member")
@app_commands.describe(
    member="The member to remove a rep point from",
    review="Optional reason for removing rep",
)
async def negrep(interaction: discord.Interaction, member: discord.Member, review: str) -> None:
    if member.id == interaction.user.id:
        await interaction.response.send_message(
            "You cannot remove rep from yourself!", ephemeral=True
        )
        return

    if member.bot:
        await interaction.response.send_message(
            "You cannot remove rep from a bot!", ephemeral=True
        )
        return

    assert interaction.guild is not None
    guild_id = interaction.guild.id
    giver_id = interaction.user.id

    # Check total daily rep budget
    total_given = _count_total_reps_given(guild_id, giver_id)
    if total_given >= REP_TOTAL_DAILY_LIMIT:
        await interaction.response.send_message(
            f"You have used all {REP_TOTAL_DAILY_LIMIT} of your daily reps. Come back in 24 hours!",
            ephemeral=True,
        )
        return

    used = _count_recent_reps(guild_id, giver_id, member.id)
    if used >= REP_LIMIT_PER_TARGET:
        await interaction.response.send_message(
            f"You have already repped {member.mention} today. Try someone else!",
            ephemeral=True,
        )
        return

    new_total = _update_rep(guild_id, member.id, -1)
    _log_rep(guild_id, giver_id, member.id, review=review, rep_type="-")
    total_given += 1
    remaining_daily = REP_TOTAL_DAILY_LIMIT - total_given
    level = _get_level(new_total)

    await _update_roles(member, new_total)

    embed = discord.Embed(color=discord.Color.red())
    review_line = f"\n> {review}" if review else ""
    embed.description = (
        f"@ {interaction.user.mention} removed rep from {member.mention}{review_line}\n"
        f"{member.mention} now has **{new_total}** reputation\n"
        f"Tier: **{level}**"
    )
    embed.set_footer(
        text=f"You have used {total_given}/{REP_TOTAL_DAILY_LIMIT} daily reps ({remaining_daily} remaining)."
    )
    await interaction.response.send_message(embed=embed)


@tree.command(name="checkrep", description="Check the reputation points of a member")
@app_commands.describe(member="The member whose rep you want to check")
async def checkrep(
    interaction: discord.Interaction, member: discord.Member
) -> None:
    target = member
    assert interaction.guild is not None
    points = _get_rep(interaction.guild.id, target.id)
    tier = _get_level(points)
    tier_emoji = TIER_EMOJIS.get(tier, "")
    tier_color = TIER_COLORS.get(tier, 0x5865F2)
    next_tier_info = _get_next_tier(tier)
    current_threshold = _get_current_tier_threshold(tier)

    # Build progress section
    if next_tier_info:
        next_name, next_threshold = next_tier_info
        next_emoji = TIER_EMOJIS.get(next_name, "")
        bar = _make_progress_bar(points, current_threshold, next_threshold)
        progress_text = (
            f"\n\n**Progress to Tier {next_name}** {next_emoji}\n"
            f"`{bar}` **{points}**/**{next_threshold}** rep"
        )
    else:
        bar = _make_progress_bar(1, 0, 1)  # full bar
        progress_text = f"\n\n**Max Tier Reached!** \U0001f3c6\n`{bar}`"

    # Leaderboard rank
    all_rows = _get_leaderboard(interaction.guild.id, limit=100)
    rank = None
    for i, (uid, _pts) in enumerate(all_rows):
        if uid == target.id:
            rank = i + 1
            break
    rank_text = f"#{rank}" if rank else "Unranked"

    embed = discord.Embed(
        title=f"{tier_emoji} {target.display_name}",
        color=tier_color,
    )
    embed.set_thumbnail(url=target.display_avatar.url)
    embed.add_field(name="Reputation", value=f"**{points}** rep", inline=True)
    embed.add_field(name="Tier", value=f"**{tier}**", inline=True)
    embed.add_field(name="Rank", value=f"**{rank_text}**", inline=True)
    embed.description = progress_text
    embed.set_footer(text=f"Requested by {interaction.user.display_name}", icon_url=interaction.user.display_avatar.url)
    await interaction.response.send_message(embed=embed)


@tree.command(name="acctrnf", description="Transfer reputation from an old account to a new one")
@app_commands.default_permissions()
@app_commands.describe(
    old_member="The old account to transfer rep FROM",
    new_member="The new account to transfer rep TO",
)
@_require(administrator=True)
async def acctrnf(
    interaction: discord.Interaction,
    old_member: discord.Member,
    new_member: discord.Member,
) -> None:
    if old_member.id == new_member.id:
        await interaction.response.send_message(
            "Old and new accounts must be different!", ephemeral=True
        )
        return

    assert interaction.guild is not None
    transferred = _transfer_rep(interaction.guild.id, old_member.id, new_member.id)

    if transferred == 0:
        await interaction.response.send_message(
            f"{old_member.mention} has no rep to transfer.", ephemeral=True
        )
        return

    new_total = _get_rep(interaction.guild.id, new_member.id)
    level = _get_level(new_total)

    embed = discord.Embed(color=discord.Color.orange())
    embed.description = (
        f"Transferred **{transferred}** rep from {old_member.mention} "
        f"to {new_member.mention}\n"
        f"{new_member.mention} now has **{new_total}** reputation\n"
        f"Tier: **{level}**"
    )
    embed.set_footer(text=f"Transferred by {interaction.user}")
    await interaction.response.send_message(embed=embed)


@acctrnf.error
async def acctrnf_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
    if isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message(
            "You need **Administrator** permission to use this command.",
            ephemeral=True,
        )


@tree.command(name="setrep", description="Set a member's reputation to a specific value (Admin only)")
@app_commands.describe(
    member="The member whose rep to set",
    value="The rep value to set",
)
@_require(administrator=True)
async def setrep(
    interaction: discord.Interaction,
    member: discord.Member,
    value: int,
) -> None:
    assert interaction.guild is not None
    _set_rep(interaction.guild.id, member.id, value)
    level = _get_level(value)

    await _update_roles(member, value)

    embed = discord.Embed(color=discord.Color.orange())
    embed.description = (
        f"{member.mention} rep set to **{value}**\n"
        f"Tier: **{level}**"
    )
    embed.set_footer(text=f"Set by {interaction.user}")
    await interaction.response.send_message(embed=embed)


@setrep.error
async def setrep_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
    if isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message(
            "You need **Administrator** permission to use this command.",
            ephemeral=True,
        )


@tree.command(name="rephistory", description="View all reps received by a member with reviews")
@app_commands.default_permissions()
@_require(administrator=True)
@app_commands.describe(member="The member whose rep history to view")
async def rephistory(
    interaction: discord.Interaction, member: discord.Member
) -> None:
    assert interaction.guild is not None
    history = _get_rep_history(interaction.guild.id, member.id, limit=20)

    if not history:
        await interaction.response.send_message(
            f"{member.mention} has no rep history yet.", ephemeral=True
        )
        return

    lines: list[str] = []
    for giver_id, ts, review, rep_type in history:
        dt = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
        time_str = discord.utils.format_dt(dt, style="R")
        icon = "\U0001f44d" if rep_type == "+" else "\U0001f44e"
        line = f"{icon} <@{giver_id}> {time_str}"
        if review:
            line += f"\n> <@{giver_id}>: {review}"
        lines.append(line)

    embed = discord.Embed(
        title=f"Rep History for {member.display_name}",
        description="\n".join(lines),
        color=discord.Color.blurple(),
    )
    total = _get_rep(interaction.guild.id, member.id)
    embed.set_footer(text=f"Total: {total} rep")
    await interaction.response.send_message(embed=embed)


@tree.command(name="exportrep", description="Export all reputation data to a JSON file")
@app_commands.default_permissions()
@_require(administrator=True)
async def exportrep(interaction: discord.Interaction) -> None:
    assert interaction.guild is not None
    data = _export_all_rep(interaction.guild.id)

    if not data:
        await interaction.response.send_message(
            "No reputation data to export.", ephemeral=True
        )
        return

    export = {
        "guild_id": interaction.guild.id,
        "guild_name": interaction.guild.name,
        "exported_at": datetime.datetime.now(tz=datetime.timezone.utc).isoformat(),
        "members": data,
    }
    raw = json.dumps(export, indent=2)
    buf = io.BytesIO(raw.encode())
    file = discord.File(buf, filename=f"rep_export_{interaction.guild.id}.json")

    await interaction.response.send_message(
        "Here is the reputation export:", file=file, ephemeral=True
    )


@exportrep.error
async def exportrep_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
    if isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message(
            "You need **Administrator** permission to use this command.",
            ephemeral=True,
        )


@tree.command(name="resetreps", description="Reset everyone's daily rep usage back to 0 (Admin only)")
@_require(administrator=True)
async def resetreps(interaction: discord.Interaction) -> None:
    assert interaction.guild is not None
    conn = _get_connection()
    try:
        cutoff = time.time() - REP_COOLDOWN_SECONDS
        conn.execute(
            "DELETE FROM rep_log WHERE guild_id = ? AND timestamp >= ?",
            (interaction.guild.id, cutoff),
        )
        conn.commit()
    finally:
        conn.close()

    embed = discord.Embed(color=discord.Color.green())
    embed.description = (
        "All daily rep usage has been reset to **0/{limit}** for everyone."
    ).format(limit=REP_TOTAL_DAILY_LIMIT)
    embed.set_footer(text=f"Reset by {interaction.user}")
    await interaction.response.send_message(embed=embed)


@resetreps.error
async def resetreps_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
    if isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message(
            "You need **Administrator** permission to use this command.",
            ephemeral=True,
        )


@tree.command(name="syncroles", description="Sync rep roles for every member based on their current rep (Admin only)")
@_require(administrator=True)
async def syncroles(interaction: discord.Interaction) -> None:
    assert interaction.guild is not None
    await interaction.response.defer(ephemeral=True)

    conn = _get_connection()
    try:
        rows = conn.execute(
            "SELECT user_id, points FROM reputation WHERE guild_id = ?",
            (interaction.guild.id,),
        ).fetchall()
    finally:
        conn.close()

    updated = 0
    skipped = 0
    for user_id, points in rows:
        member = interaction.guild.get_member(user_id)
        if member is None:
            skipped += 1
            continue
        try:
            await _update_roles(member, points)
            updated += 1
        except Exception:
            skipped += 1

    embed = discord.Embed(color=discord.Color.green())
    embed.description = (
        f"Rep roles synced! **{updated}** members updated, {skipped} skipped (not in server)."
    )
    embed.set_footer(text=f"Synced by {interaction.user}")
    await interaction.followup.send(embed=embed, ephemeral=True)


@syncroles.error
async def syncroles_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
    if isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message(
            "You need **Administrator** permission to use this command.",
            ephemeral=True,
        )


@tree.command(name="leaderboard", description="Show the top 10 most repped members")
async def leaderboard(interaction: discord.Interaction) -> None:
    assert interaction.guild is not None
    rows = _get_leaderboard(interaction.guild.id, limit=10)

    if not rows:
        await interaction.response.send_message(
            "No one has any rep yet!", ephemeral=True
        )
        return

    lines: list[str] = []
    position_medals = ["🥇", "🥈", "🥉"]

    for i, (user_id, points) in enumerate(rows):
        position = position_medals[i] if i < len(position_medals) else f"**`#{i + 1}`**"
        tier      = _get_level(points)
        t_emoji   = TIER_EMOJIS.get(tier, "")
        next_info = _get_next_tier(tier)

        if next_info:
            next_name, next_threshold = next_info
            needed = next_threshold - points
            next_emoji = TIER_EMOJIS.get(next_name, "")
            progress = f" *(+{needed} → Tier {next_name} {next_emoji})*"
        else:
            progress = " *(Max Tier!* 🏆*)*"

        lines.append(
            f"{position} {t_emoji} <@{user_id}> — **{points}** rep · Tier **{tier}**{progress}"
        )

    # Use the top member's tier color for the embed
    top_tier  = _get_level(rows[0][1])
    top_color = TIER_COLORS.get(top_tier, 0xFFD700)

    embed = discord.Embed(
        title="🏆 Reputation Leaderboard",
        description=(
            "*Top members ranked by reputation earned in the server.*\n"
            "🎁 **Top 3 traders of the week win a prize!**\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            + "\n".join(lines)
            + "\n━━━━━━━━━━━━━━━━━━━━━━"
        ),
        color=top_color,
        timestamp=discord.utils.utcnow(),
    )
    embed.set_footer(text="Use /posrep to rep a member  •  Use /checkrep to view anyone's rep")
    await interaction.response.send_message(embed=embed)


# ---------------------------------------------------------------------------
# XP / Level slash commands
# ---------------------------------------------------------------------------

@tree.command(name="rank", description="Check your or another member's XP level and rank")
@app_commands.describe(member="The member to check (defaults to yourself)")
async def rank(interaction: discord.Interaction, member: discord.Member | None = None) -> None:
    target = member or interaction.user
    assert interaction.guild is not None
    # Ensure target is a Member
    if not isinstance(target, discord.Member):
        target = interaction.guild.get_member(target.id) or target

    xp, level = _get_xp(interaction.guild.id, target.id)
    current_level_xp = _xp_for_level(level)
    next_level_xp = _xp_for_level(level + 1)
    bar = _make_progress_bar(xp, current_level_xp, next_level_xp, length=12)

    # Rank
    all_rows = _get_xp_leaderboard(interaction.guild.id, limit=100)
    xp_rank = None
    for i, (uid, _xp, _lvl) in enumerate(all_rows):
        if uid == target.id:
            xp_rank = i + 1
            break
    rank_text = f"#{xp_rank}" if xp_rank else "Unranked"

    embed = discord.Embed(
        title=f"Level {level} — {target.display_name}",
        color=discord.Color.blue(),
    )
    if isinstance(target, discord.Member):
        embed.set_thumbnail(url=target.display_avatar.url)
    embed.add_field(name="XP", value=f"**{xp}** / **{next_level_xp}**", inline=True)
    embed.add_field(name="Level", value=f"**{level}**", inline=True)
    embed.add_field(name="Rank", value=f"**{rank_text}**", inline=True)
    embed.description = (
        f"\n**Progress to Level {level + 1}**\n"
        f"`{bar}` **{xp}**/**{next_level_xp}** XP"
    )
    embed.set_footer(
        text=f"Requested by {interaction.user.display_name}",
        icon_url=interaction.user.display_avatar.url,
    )
    await interaction.response.send_message(embed=embed)


@tree.command(name="showxp", description="Show a member's current XP and level (defaults to yourself)")
@app_commands.describe(member="The member whose XP to show — leave blank to check your own")
async def showxp(interaction: discord.Interaction, member: discord.Member | None = None) -> None:
    assert interaction.guild is not None
    target = member or interaction.guild.get_member(interaction.user.id) or interaction.user  # type: ignore[assignment]
    if not isinstance(target, discord.Member):
        target = interaction.guild.get_member(target.id) or target

    xp, level = _get_xp(interaction.guild.id, target.id)
    current_level_xp = _xp_for_level(level)
    next_level_xp = _xp_for_level(level + 1)
    xp_into_level = xp - current_level_xp
    xp_needed = next_level_xp - current_level_xp
    bar = _make_progress_bar(xp, current_level_xp, next_level_xp, length=12)

    embed = discord.Embed(
        title=f"\U0001f4ca {target.display_name}'s XP",
        color=discord.Color.blue(),
    )
    if isinstance(target, discord.Member):
        embed.set_thumbnail(url=target.display_avatar.url)
    embed.add_field(name="Total XP", value=f"**{xp}** XP", inline=True)
    embed.add_field(name="Level", value=f"**{level}**", inline=True)
    embed.add_field(name="Next Level", value=f"**{level + 1}**", inline=True)
    embed.description = (
        f"**Progress to Level {level + 1}**\n"
        f"`{bar}` **{xp_into_level}** / **{xp_needed}** XP this level"
    )
    embed.set_footer(
        text=f"Requested by {interaction.user.display_name}",
        icon_url=interaction.user.display_avatar.url,
    )
    await interaction.response.send_message(embed=embed)


@tree.command(name="xpleaderboard", description="Show the top 10 members by XP")
async def xpleaderboard(interaction: discord.Interaction) -> None:
    assert interaction.guild is not None
    rows = _get_xp_leaderboard(interaction.guild.id, limit=10)

    if not rows:
        await interaction.response.send_message(
            "No one has earned any XP yet!", ephemeral=True
        )
        return

    lines: list[str] = []
    medals = ["\U0001f947", "\U0001f948", "\U0001f949"]
    for i, (user_id, xp, level) in enumerate(rows):
        prefix = medals[i] if i < len(medals) else f"**#{i + 1}**"
        lines.append(
            f"{prefix} <@{user_id}> \u2014 **{xp}** XP (Level **{level}**)"
        )

    embed = discord.Embed(
        title="XP Leaderboard",
        description="\n".join(lines),
        color=discord.Color.blue(),
    )
    await interaction.response.send_message(embed=embed)


@tree.command(name="setxp", description="Set a member's XP to a specific value (Admin only)")
@app_commands.default_permissions()
@app_commands.describe(
    member="The member whose XP to set",
    value="The XP value to set",
)
@_require(administrator=True)
async def setxp(
    interaction: discord.Interaction,
    member: discord.Member,
    value: int,
) -> None:
    assert interaction.guild is not None
    new_level = _set_xp(interaction.guild.id, member.id, value)
    embed = discord.Embed(color=discord.Color.orange())
    embed.description = (
        f"{member.mention} XP set to **{value}**\n"
        f"Level: **{new_level}**"
    )
    embed.set_footer(text=f"Set by {interaction.user}")
    await interaction.response.send_message(embed=embed)


@setxp.error
async def setxp_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
    if isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message(
            "You need **Administrator** permission to use this command.",
            ephemeral=True,
        )


# ---------------------------------------------------------------------------
# Invite slash commands
# ---------------------------------------------------------------------------

@tree.command(name="invites", description="Check how many invites a member has")
@app_commands.describe(member="Member to check (defaults to you)")
async def invites(interaction: discord.Interaction, member: discord.Member | None = None) -> None:
    assert interaction.guild is not None
    target = member or interaction.guild.get_member(interaction.user.id) or interaction.user
    count = _invite_db_get(interaction.guild.id, target.id)
    embed = discord.Embed(
        description=f"\U0001f4e8 **{target.display_name}** has **{count}** invite{'s' if count != 1 else ''}.",
        color=discord.Color.blurple(),
    )
    embed.set_thumbnail(url=target.display_avatar.url)
    await interaction.response.send_message(embed=embed)


@tree.command(name="addinvites", description="Manually add invites to a member (Admin only)")
@app_commands.default_permissions()
@_require(administrator=True)
@app_commands.describe(member="Member to credit", amount="Number of invites to add")
async def addinvites(interaction: discord.Interaction, member: discord.Member, amount: int) -> None:
    assert interaction.guild is not None
    if amount == 0:
        await interaction.response.send_message("Amount must be non-zero.", ephemeral=True)
        return
    new_total = _invite_db_add(interaction.guild.id, member.id, amount)
    embed = discord.Embed(
        description=(
            f"\u2705 Added **{amount}** invite{'s' if amount != 1 else ''} to {member.mention}.\n"
            f"They now have **{new_total}** invite{'s' if new_total != 1 else ''} total."
        ),
        color=discord.Color.green(),
    )
    await interaction.response.send_message(embed=embed)


@addinvites.error
async def addinvites_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
    if isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message(
            "You need **Administrator** permission to use this command.", ephemeral=True
        )


@tree.command(name="purge", description="Delete messages in this channel (Admin only)")
@app_commands.describe(amount="Number of messages to delete — leave blank to delete all")
@_require(administrator=True)
async def purge(interaction: discord.Interaction, amount: int | None = None) -> None:
    assert interaction.guild is not None
    if not isinstance(interaction.channel, discord.TextChannel):
        await interaction.response.send_message("This command can only be used in a text channel.", ephemeral=True)
        return
    if amount is not None and amount < 1:
        await interaction.response.send_message("❌ Amount must be at least 1.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    channel = interaction.channel
    deleted_total = 0

    if amount is not None:
        # Delete exactly `amount` messages
        try:
            deleted = await channel.purge(limit=amount, oldest_first=False)
            deleted_total = len(deleted)
        except discord.HTTPException:
            pass
    else:
        # Delete all messages in batches of 100
        while True:
            try:
                deleted = await channel.purge(limit=100, oldest_first=True)
            except discord.HTTPException:
                break
            if not deleted:
                break
            deleted_total += len(deleted)
            if len(deleted) < 100:
                break
            await asyncio.sleep(1)

    await interaction.followup.send(
        f"✅ Deleted **{deleted_total}** message{'s' if deleted_total != 1 else ''} from {channel.mention}.",
        ephemeral=True,
    )


@purge.error
async def purge_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
    if isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message(
            "You need **Administrator** permission to use this command.", ephemeral=True
        )


@tree.command(name="ban", description="Ban a member from the server")
@app_commands.default_permissions()
@_require(ban_members=True)
@app_commands.describe(member="The member to ban", reason="Reason for the ban")
async def ban(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str,
) -> None:
    assert interaction.guild is not None
    if member.top_role >= interaction.guild.me.top_role:
        await interaction.response.send_message(
            "I can't ban that member — their role is equal to or higher than mine.", ephemeral=True
        )
        return
    if isinstance(interaction.user, discord.Member) and member.top_role >= interaction.user.top_role:
        await interaction.response.send_message(
            "You can't ban someone with a higher or equal role to yours.", ephemeral=True
        )
        return
    try:
        await member.ban(reason=reason)
    except discord.Forbidden:
        await interaction.response.send_message("I don't have permission to ban that member.", ephemeral=True)
        return
    embed = discord.Embed(
        title="🔨 Member Banned",
        color=discord.Color.red(),
    )
    embed.add_field(name="Member", value=f"{member} ({member.id})", inline=False)
    embed.add_field(name="Banned by", value=interaction.user.mention, inline=True)
    embed.add_field(name="Reason", value=reason, inline=True)
    embed.set_thumbnail(url=member.display_avatar.url)
    await interaction.response.send_message(embed=embed)


@ban.error
async def ban_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
    if isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message(
            "You need **Ban Members** permission to use this command.", ephemeral=True
        )


@tree.command(name="timeout", description="Timeout a member for a set duration")
@app_commands.default_permissions()
@_require(moderate_members=True)
@app_commands.describe(
    member="The member to timeout",
    duration="How long to timeout the member",
    reason="Reason for the timeout",
)
@app_commands.choices(duration=[
    app_commands.Choice(name="30 seconds", value=30),
    app_commands.Choice(name="1 minute",   value=60),
    app_commands.Choice(name="5 minutes",  value=300),
    app_commands.Choice(name="10 minutes", value=600),
    app_commands.Choice(name="1 hour",     value=3600),
    app_commands.Choice(name="1 day",      value=86400),
])
async def timeout_cmd(
    interaction: discord.Interaction,
    member: discord.Member,
    duration: int,
    reason: str,
) -> None:
    assert interaction.guild is not None
    if member.top_role >= interaction.guild.me.top_role:
        await interaction.response.send_message(
            "I can't timeout that member — their role is equal to or higher than mine.", ephemeral=True
        )
        return
    if isinstance(interaction.user, discord.Member) and member.top_role >= interaction.user.top_role:
        await interaction.response.send_message(
            "You can't timeout someone with a higher or equal role to yours.", ephemeral=True
        )
        return
    until = discord.utils.utcnow() + datetime.timedelta(seconds=duration)
    try:
        await member.timeout(until, reason=reason)
    except discord.Forbidden:
        await interaction.response.send_message("I don't have permission to timeout that member.", ephemeral=True)
        return
    duration_labels = {30: "30 seconds", 60: "1 minute", 300: "5 minutes", 600: "10 minutes", 3600: "1 hour", 86400: "1 day"}
    embed = discord.Embed(
        title="🔇 Member Timed Out",
        color=discord.Color.orange(),
    )
    embed.add_field(name="Member", value=f"{member} ({member.id})", inline=False)
    embed.add_field(name="Duration", value=duration_labels.get(duration, f"{duration}s"), inline=True)
    embed.add_field(name="By", value=interaction.user.mention, inline=True)
    embed.add_field(name="Reason", value=reason, inline=False)
    embed.set_thumbnail(url=member.display_avatar.url)
    await interaction.response.send_message(embed=embed)


@timeout_cmd.error
async def timeout_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
    if isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message(
            "You need **Timeout Members** permission to use this command.", ephemeral=True
        )


@tree.command(name="addrole", description="Add a role to a member")
@app_commands.default_permissions()
@_require(manage_roles=True)
@app_commands.describe(member="The member to give the role to", role="The role to add")
async def addrole(interaction: discord.Interaction, member: discord.Member, role: discord.Role) -> None:
    assert interaction.guild is not None
    if role >= interaction.guild.me.top_role:
        await interaction.response.send_message("I can't assign that role — it's equal to or higher than my highest role.", ephemeral=True)
        return
    if isinstance(interaction.user, discord.Member) and role >= interaction.user.top_role:
        await interaction.response.send_message("You can't assign a role equal to or higher than your own.", ephemeral=True)
        return
    if role in member.roles:
        await interaction.response.send_message(f"{member.mention} already has the **{role.name}** role.", ephemeral=True)
        return
    try:
        await member.add_roles(role, reason=f"Added by {interaction.user}")
    except discord.Forbidden:
        await interaction.response.send_message("I don't have permission to assign that role.", ephemeral=True)
        return
    embed = discord.Embed(
        description=f"✅ Added **{role.name}** to {member.mention}.",
        color=role.color if role.color.value else discord.Color.green(),
    )
    embed.set_footer(text=f"Done by {interaction.user}")
    await interaction.response.send_message(embed=embed)


@addrole.error
async def addrole_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
    if isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message("You need **Manage Roles** permission to use this command.", ephemeral=True)


@tree.command(name="removerole", description="Remove a role from a member")
@app_commands.default_permissions()
@_require(manage_roles=True)
@app_commands.describe(member="The member to remove the role from", role="The role to remove")
async def removerole(interaction: discord.Interaction, member: discord.Member, role: discord.Role) -> None:
    assert interaction.guild is not None
    if role >= interaction.guild.me.top_role:
        await interaction.response.send_message("I can't remove that role — it's equal to or higher than my highest role.", ephemeral=True)
        return
    if isinstance(interaction.user, discord.Member) and role >= interaction.user.top_role:
        await interaction.response.send_message("You can't remove a role equal to or higher than your own.", ephemeral=True)
        return
    if role not in member.roles:
        await interaction.response.send_message(f"{member.mention} doesn't have the **{role.name}** role.", ephemeral=True)
        return
    try:
        await member.remove_roles(role, reason=f"Removed by {interaction.user}")
    except discord.Forbidden:
        await interaction.response.send_message("I don't have permission to remove that role.", ephemeral=True)
        return
    embed = discord.Embed(
        description=f"✅ Removed **{role.name}** from {member.mention}.",
        color=discord.Color.orange(),
    )
    embed.set_footer(text=f"Done by {interaction.user}")
    await interaction.response.send_message(embed=embed)


@removerole.error
async def removerole_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
    if isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message("You need **Manage Roles** permission to use this command.", ephemeral=True)


@tree.command(name="sendproof", description="Submit proof with a member tag, picture, and review")
@app_commands.describe(
    member="The member to mention in the proof",
    picture="The proof image to attach",
    review="Your review or description of the proof",
)
async def sendproof(
    interaction: discord.Interaction,
    member: discord.Member,
    picture: discord.Attachment,
    review: str,
) -> None:
    if not picture.content_type or not picture.content_type.startswith("image/"):
        await interaction.response.send_message("Please attach an image file.", ephemeral=True)
        return

    embed = discord.Embed(
        description=review,
        color=discord.Color.blurple(),
    )
    embed.set_author(
        name=f"Proof submitted by {interaction.user.display_name}",
        icon_url=interaction.user.display_avatar.url,
    )
    embed.add_field(name="Member", value=member.mention, inline=True)
    embed.add_field(name="Submitted by", value=interaction.user.mention, inline=True)
    embed.set_image(url=picture.url)
    embed.set_footer(text=f"User ID: {member.id}")

    await interaction.response.send_message(content=member.mention, embed=embed)


RULES_CHANNEL_ID  = 1481284579376496812
STREAM_CHANNEL_ID = 1483502540623708392


@tree.command(name="setuprules", description="Post the server rules embed to the rules channel (Admin only)")
@app_commands.default_permissions()
@_require(administrator=True)
async def setuprules(interaction: discord.Interaction) -> None:
    assert interaction.guild is not None
    channel = interaction.guild.get_channel(RULES_CHANNEL_ID)
    if not isinstance(channel, discord.TextChannel):
        await interaction.response.send_message("Rules channel not found.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    embed = discord.Embed(
        title="📜  SERVER RULES",
        description=(
            "Welcome to **Richies Gaming Discord Server**\n"
            "Please follow these rules to help keep our community safe, fair, and fun for everyone."
        ),
        color=discord.Color.gold(),
    )

    embed.add_field(
        name="⚔️  Respect All Players",
        value=(
            "✨ No harassment, hate speech, racism, sexism, or toxic behavior\n"
            "🤝 Treat everyone with respect and enjoy your time here\n"
            "🌍 Keep the community friendly and inclusive for everyone"
        ),
        inline=False,
    )

    embed.add_field(
        name="💬  Chat & Community Conduct",
        value=(
            "💬 Stay on topic and use the correct channels\n"
            "🗨️ Off-topic is fine in moderation — longer conversations should move to off-topic/general-chat "
            "*(more than 1 image or 10 unrelated messages within 10 minutes = warning → timeout)*\n"
            "🔁 No spam or chat flooding\n"
            "📛 No self-promotion until certain levels; outside servers/communities are not allowed\n"
            "⚖️ No politics or controversial topics — debates cause drama; this space is for fun\n"
            "⚖️ No streaming NDA or copyrighted content"
        ),
        inline=False,
    )

    embed.add_field(
        name="🎧  Voice Chat",
        value=(
            "🔇 No mic spamming\n"
            "🎶 No loud music or disruptive background noise"
        ),
        inline=False,
    )

    embed.add_field(
        name="🛡️  Reporting & Enforcement",
        value=(
            "📌 Use ☎️│report or DM a Moderator/Admin if you see issues\n"
            "⚠️ Breaking rules may result in warnings, mutes, kicks, or bans\n"
            "🔥 Help keep this community a strong, fair, and positive place"
        ),
        inline=False,
    )

    embed.add_field(
        name="💸  Trading & Economy",
        value=(
            "💸 Do not sell modding or boosting services\n"
            "🔒 All trading posts must be in-game related — no real-world currency of any kind\n"
            "🔒 We do not encourage any form of gambling in this server. If users choose to engage using "
            "in-game items, they do so **entirely at their own risk** — staff will not handle disputes or losses. "
            "Real-world currency is not allowed."
        ),
        inline=False,
    )

    embed.set_footer(text="Richies Gaming Server  •  Follow the rules and enjoy your stay!")

    await channel.send(embed=embed)
    await interaction.followup.send(f"✅ Rules posted to {channel.mention}!", ephemeral=True)


@tree.command(name="stream", description="Post your stream link to the streams channel")
@app_commands.default_permissions()
@app_commands.describe(link="Your stream link (Twitch, YouTube, Kick, etc.)")
@_require(manage_messages=True)
async def stream(interaction: discord.Interaction, link: str) -> None:
    assert interaction.guild is not None
    channel = interaction.guild.get_channel(STREAM_CHANNEL_ID)
    if not isinstance(channel, discord.TextChannel):
        await interaction.response.send_message("Stream channel not found.", ephemeral=True)
        return

    # Detect platform for nicer display
    if "twitch.tv" in link:
        platform = "Twitch"
        color = discord.Color.purple()
        emoji = "🟣"
    elif "youtube.com" in link or "youtu.be" in link:
        platform = "YouTube"
        color = discord.Color.red()
        emoji = "🔴"
    elif "kick.com" in link:
        platform = "Kick"
        color = discord.Color.green()
        emoji = "🟢"
    else:
        platform = "Stream"
        color = discord.Color.blurple()
        emoji = "🎥"

    embed = discord.Embed(
        title=f"{emoji} {interaction.user.display_name} is live!",
        description=f"**[Click here to watch]({link})**",
        color=color,
    )
    embed.add_field(name="Platform", value=platform, inline=True)
    embed.add_field(name="Streamer", value=interaction.user.mention, inline=True)
    embed.set_thumbnail(url=interaction.user.display_avatar.url)
    embed.set_footer(text=f"Posted by {interaction.user}")

    await channel.send(embed=embed)
    await interaction.response.send_message(
        f"✅ Your stream has been posted to {channel.mention}!", ephemeral=True
    )


@stream.error
async def stream_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
    if isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message(
            "You don't have permission to use this command.", ephemeral=True
        )


@tree.command(name="unban", description="Unban a user from the server by their user ID")
@app_commands.default_permissions()
@_require(ban_members=True)
@app_commands.describe(user_id="The Discord user ID of the banned user", reason="Reason for unbanning")
async def unban(
    interaction: discord.Interaction,
    user_id: str,
    reason: str,
) -> None:
    assert interaction.guild is not None
    try:
        uid = int(user_id.strip())
    except ValueError:
        await interaction.response.send_message("Please provide a valid numeric user ID.", ephemeral=True)
        return
    try:
        ban_entry = await interaction.guild.fetch_ban(discord.Object(id=uid))
    except discord.NotFound:
        await interaction.response.send_message("That user is not banned on this server.", ephemeral=True)
        return
    except discord.Forbidden:
        await interaction.response.send_message("I don't have permission to view bans.", ephemeral=True)
        return
    try:
        await interaction.guild.unban(ban_entry.user, reason=reason)
    except discord.Forbidden:
        await interaction.response.send_message("I don't have permission to unban that user.", ephemeral=True)
        return
    embed = discord.Embed(
        title="✅ Member Unbanned",
        color=discord.Color.green(),
    )
    embed.add_field(name="User", value=f"{ban_entry.user} ({ban_entry.user.id})", inline=False)
    embed.add_field(name="Unbanned by", value=interaction.user.mention, inline=True)
    embed.add_field(name="Reason", value=reason, inline=True)
    embed.set_thumbnail(url=ban_entry.user.display_avatar.url)
    await interaction.response.send_message(embed=embed)


@unban.error
async def unban_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
    if isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message(
            "You need **Ban Members** permission to use this command.", ephemeral=True
        )


@tree.command(name="tiktoktest", description="Test TikTok notifications by force-sending the latest video (Admin only)")
@_require(administrator=True)
@app_commands.describe(
    channel="Channel to send the test notification to",
    account="TikTok account to test (e.g. richiesgamingclips)",
)
async def tiktoktest(interaction: discord.Interaction, channel: discord.TextChannel, account: str = "richiesgamingclips") -> None:
    await interaction.response.defer(ephemeral=True)
    uid = f"@{account.lstrip('@')}"
    display = account.lstrip("@")
    await interaction.followup.send(f"⏳ Fetching latest video for **{uid}**...", ephemeral=True)

    video = await _fetch_latest_tiktok_video(uid)
    if video is None:
        await interaction.followup.send("❌ Could not fetch video data. TikTok may be blocking the request.", ephemeral=True)
        return

    if not isinstance(channel, discord.TextChannel):
        await interaction.followup.send("❌ Notification channel not found.", ephemeral=True)
        return

    embed = discord.Embed(
        title=video["desc"],
        url=video["url"],
        color=discord.Color.from_rgb(254, 44, 85),
    )
    embed.set_author(
        name=f"{display} posted a new TikTok!",
        url=f"https://www.tiktok.com/{uid}",
        icon_url="https://sf16-website-login.neutral.ttwstatic.com/obj/tiktok_web_login_static/tiktok/webapp/main/webapp-desktop/8152cef44f4d664f67.png",
    )
    if video.get("thumbnail"):
        embed.set_image(url=video["thumbnail"])
    embed.set_footer(text="TikTok • Test Notification")

    await channel.send(
        content=f"@everyone **{display}** just posted a new TikTok! 🎬 → {video['url']}",
        embed=embed,
        allowed_mentions=discord.AllowedMentions(everyone=True),
    )
    await interaction.followup.send(f"✅ Test notification sent to {channel.mention}!", ephemeral=True)


@tiktoktest.error
async def tiktoktest_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
    if isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message("You need **Administrator** permission to use this command.", ephemeral=True)


@tree.command(name="gcreate", description="Create a giveaway (Moderator/Manager/Admin only)")
@app_commands.default_permissions()
async def gcreate(interaction: discord.Interaction) -> None:
    assert interaction.guild is not None
    member = interaction.guild.get_member(interaction.user.id)
    allowed_roles = {"Moderator", "Manager", "Administrator", "Admin"}
    has_permission = (
        interaction.user.guild_permissions.administrator  # type: ignore[union-attr]
        or (member is not None and any(r.name in allowed_roles for r in member.roles))
        or _has_mod_role(interaction.user)
    )
    if not has_permission:
        await interaction.response.send_message(
            "You need the **Moderator** or **Manager** role to create a giveaway.", ephemeral=True
        )
        return
    await interaction.response.send_modal(GiveawayModal())


@tree.command(name="showgwwin", description="Show the winner(s) of a giveaway")
@app_commands.describe(message_id="The ID of the ended giveaway message")
async def showgwwin(interaction: discord.Interaction, message_id: str) -> None:
    try:
        msg_id = int(message_id)
    except ValueError:
        await interaction.response.send_message("Invalid message ID.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    giveaway_channel = bot.get_channel(GIVEAWAY_CHANNEL_ID)
    message: discord.Message | None = None
    if isinstance(giveaway_channel, discord.TextChannel):
        try:
            message = await giveaway_channel.fetch_message(msg_id)
        except (discord.NotFound, discord.HTTPException):
            message = None

    if message is None:
        await interaction.followup.send(
            "Could not find that giveaway message. Make sure the ID is correct.", ephemeral=True
        )
        return

    if not message.embeds:
        await interaction.followup.send("That message has no embed — it may not be a giveaway.", ephemeral=True)
        return

    embed = message.embeds[0]
    desc  = embed.description or ""
    title = embed.title or "Giveaway"

    # Parse prize from embed title (e.g. "🚫 GIVEAWAY ENDED — Cool Prize")
    prize = "the prize"
    for sep in [" \u2014 ", " — ", " - ", ": "]:
        if sep in title:
            prize = title.split(sep, 1)[1].strip()
            break

    # Parse winner mentions from the embed description
    winner_mentions_text = ""
    for line in desc.splitlines():
        stripped = line.strip()
        if stripped.startswith("**Winners:**") or stripped.startswith("Winners:"):
            winner_mentions_text = stripped.split(":", 1)[1].strip() if ":" in stripped else ""
            break

    # Fallback: read who reacted with 🎉 and cross-check with the embed info
    reaction = discord.utils.get(message.reactions, emoji=GIVEAWAY_EMOJI)
    entrants: list[discord.Member | discord.User] = []
    if reaction:
        async for user in reaction.users():
            if not user.bot:
                entrants.append(user)

    result = discord.Embed(
        title=f"🏆 Giveaway — {prize}",
        color=discord.Color.gold(),
        timestamp=discord.utils.utcnow(),
    )

    # Prefer the winner stored in the embed; fall back to showing all reactors
    if winner_mentions_text and not winner_mentions_text.isdigit():
        result.description = f"🎉 **Winner(s):** {winner_mentions_text}"
    elif entrants:
        mentions = ", ".join(u.mention for u in entrants)
        result.description = (
            f"🎉 **Entrants / potential winners:** {mentions}\n\n"
            f"*(The giveaway embed didn't record the winner — use /greroll to re-pick)*"
        )
    else:
        result.description = "No winner recorded and no entries found on this giveaway message."

    result.add_field(name="📌 Message", value=f"[Jump to giveaway]({message.jump_url})", inline=False)
    result.set_footer(text="Use /greroll to pick a new winner")

    await interaction.followup.send(embed=result, ephemeral=False)


@tree.command(name="greroll", description="Reroll a giveaway to pick new winner(s) (Moderator/Manager/Admin only)")
@app_commands.describe(
    message_id="The ID of the giveaway message to reroll",
    winners="How many winners to pick (default: 1)",
)
@app_commands.default_permissions()
async def greroll(
    interaction: discord.Interaction,
    message_id: str,
    winners: int = 1,
) -> None:
    assert interaction.guild is not None
    member = interaction.guild.get_member(interaction.user.id)
    allowed_roles = {"Moderator", "Manager", "Administrator", "Admin"}
    has_permission = (
        interaction.user.guild_permissions.administrator  # type: ignore[union-attr]
        or (member is not None and any(r.name in allowed_roles for r in member.roles))
        or _has_mod_role(interaction.user)
    )
    if not has_permission:
        await interaction.response.send_message(
            "You need the **Moderator** or **Manager** role to reroll a giveaway.", ephemeral=True
        )
        return

    # Parse message ID
    try:
        msg_id = int(message_id)
    except ValueError:
        await interaction.response.send_message("Invalid message ID.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    # Try to find the message in the giveaway channel first, then search other channels
    giveaway_channel = bot.get_channel(GIVEAWAY_CHANNEL_ID)
    message: discord.Message | None = None

    if isinstance(giveaway_channel, discord.TextChannel):
        try:
            message = await giveaway_channel.fetch_message(msg_id)
        except (discord.NotFound, discord.HTTPException):
            message = None

    if message is None:
        await interaction.followup.send(
            "Could not find that giveaway message. Make sure the message ID is correct.", ephemeral=True
        )
        return

    # Collect entrants from the 🎉 reaction — resolve to Member for correct display names
    reaction = discord.utils.get(message.reactions, emoji=GIVEAWAY_EMOJI)
    entrants: list[discord.Member] = []
    guild = interaction.guild
    if reaction:
        async for user in reaction.users():
            if user.bot:
                continue
            member = guild.get_member(user.id)
            if member is None:
                try:
                    member = await guild.fetch_member(user.id)
                except (discord.NotFound, discord.HTTPException):
                    continue  # User left the server — skip them
            entrants.append(member)

    if not entrants:
        await interaction.followup.send(
            "No valid entries found on that giveaway message.", ephemeral=True
        )
        return

    import random
    winner_count = max(1, min(winners, len(entrants)))
    new_winners = random.sample(entrants, winner_count)
    winner_mentions = ", ".join(w.mention for w in new_winners)

    # Determine prize from embed title if available
    prize = "the prize"
    if message.embeds:
        title = message.embeds[0].title or ""
        for separator in [" \u2014 ", " - ", ": "]:
            if separator in title:
                prize = title.split(separator, 1)[1].strip()
                break

    await message.reply(
        f"\U0001f389 **Giveaway Rerolled!** Congratulations {winner_mentions}! "
        f"You won **{prize}**!\n*(Rerolled by {interaction.user.mention})*"
    )
    await interaction.followup.send(
        f"✅ Rerolled! New winner(s): {winner_mentions}", ephemeral=True
    )


@tree.command(name="golive", description="Manually announce that you're live (TikTok, Twitch, or Kick)")
@app_commands.describe(
    platform="Which platform are you live on?",
    account="Your account name (e.g. elitett__ or richiesgamingclips)",
    title="Stream title or description (optional)",
)
@app_commands.choices(platform=[
    app_commands.Choice(name="TikTok", value="tiktok"),
    app_commands.Choice(name="Twitch", value="twitch"),
    app_commands.Choice(name="Kick",   value="kick"),
])
@app_commands.default_permissions()
async def golive(
    interaction: discord.Interaction,
    platform: str,
    account: str,
    title: str = "",
) -> None:
    assert interaction.guild is not None
    member = interaction.guild.get_member(interaction.user.id)
    allowed_roles = {"Moderator", "Manager", "Administrator", "Admin"}
    has_permission = (
        interaction.user.guild_permissions.administrator  # type: ignore[union-attr]
        or (member is not None and any(r.name in allowed_roles for r in member.roles))
        or _has_mod_role(interaction.user)
    )
    if not has_permission:
        await interaction.response.send_message(
            "You need the **Moderator** or **Manager** role to use this command.", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)
    channel = _tiktok_notif_channel(interaction.guild)
    if channel is None:
        await interaction.followup.send("Could not find the notification channel.", ephemeral=True)
        return

    stream_title = title or "Live Now!"
    account_clean = account.lstrip("@")

    if platform == "tiktok":
        profile_url  = f"https://www.tiktok.com/@{account_clean}/live"
        tiktok_icon  = "https://sf16-website-login.neutral.ttwstatic.com/obj/tiktok_web_login_static/tiktok/webapp/main/webapp-desktop/8152cef44f4d664f67.png"
        embed = discord.Embed(
            description=(
                f"## 🟢  {stream_title}\n"
                f"**{account_clean}** is live on TikTok — come watch!\n\n"
                f"[**➜ Watch the stream**]({profile_url})"
            ),
            color=discord.Color.from_rgb(83, 252, 31),
            timestamp=discord.utils.utcnow(),
        )
        embed.set_author(name=f"{account_clean} is live on TikTok!", icon_url=tiktok_icon, url=profile_url)
        embed.add_field(name="🟢 Status", value="**Live**", inline=True)
        embed.set_footer(text="TikTok Live • Rep Bot", icon_url=tiktok_icon)
        await channel.send(
            content=f"🟢 @everyone Watch **{account_clean}** live on TikTok! → {profile_url}",
            embed=embed,
            allowed_mentions=discord.AllowedMentions(everyone=True),
        )

    elif platform == "twitch":
        stream_url  = f"https://www.twitch.tv/{account_clean}"
        preview_img = (
            f"https://static-cdn.jtvnw.net/previews-ttv/"
            f"live_user_{account_clean}-640x360.jpg?t={int(discord.utils.utcnow().timestamp())}"
        )
        twitch_icon = "https://static.twitchcdn.net/assets/favicon-32-e29e246c157142c1.png"
        embed = discord.Embed(
            description=(
                f"**{stream_title}**\n\n"
                f"[**➜ Watch the stream**]({stream_url})"
            ),
            color=0x9146FF,
            timestamp=discord.utils.utcnow(),
        )
        embed.set_author(name=f"{account_clean} is LIVE on Twitch!", icon_url=twitch_icon, url=stream_url)
        embed.set_image(url=preview_img)
        embed.add_field(name="🟣 Platform", value="Twitch", inline=True)
        embed.add_field(name="📺 Channel", value=f"[{account_clean}]({stream_url})", inline=True)
        embed.set_footer(text="Rep bot • Twitch Live")
        await channel.send(
            content=f"🟣 @everyone Watch **{account_clean}** live on Twitch! → {stream_url}",
            embed=embed,
            allowed_mentions=discord.AllowedMentions(everyone=True),
        )

    elif platform == "kick":
        kick_url  = f"https://kick.com/{account_clean}"
        kick_icon = "https://kick.com/favicon.ico"
        embed = discord.Embed(
            description=(
                f"**{stream_title}**\n\n"
                f"[**➜ Watch the stream**]({kick_url})"
            ),
            color=discord.Color.from_rgb(83, 252, 31),
            timestamp=discord.utils.utcnow(),
        )
        embed.set_author(name=f"{account_clean} is LIVE on Kick!", icon_url=kick_icon, url=kick_url)
        embed.add_field(name="🟢 Platform", value="Kick", inline=True)
        embed.add_field(name="📺 Channel", value=f"[{account_clean}]({kick_url})", inline=True)
        embed.set_footer(text="Rep bot • Kick Live")
        await channel.send(
            content=f"🟢 @everyone Watch **{account_clean}** live on Kick! → {kick_url}",
            embed=embed,
            allowed_mentions=discord.AllowedMentions(everyone=True),
        )

    await interaction.followup.send(f"✅ Live announcement posted for **{account_clean}** on {platform.capitalize()}!", ephemeral=True)


@tree.command(name="testlivenotif", description="Send a test @everyone live notification to the notifications channel (Admin only)")
@app_commands.default_permissions()
@_require(administrator=True)
async def testlivenotif(interaction: discord.Interaction) -> None:
    await interaction.response.defer(ephemeral=True)
    channel = _tiktok_notif_channel(interaction.guild)
    if channel is None:
        await interaction.followup.send("Could not find the notification channel.", ephemeral=True)
        return
    tiktok_icon = "https://sf16-website-login.neutral.ttwstatic.com/obj/tiktok_web_login_static/tiktok/webapp/main/webapp-desktop/8152cef44f4d664f67.png"
    profile_url = "https://www.tiktok.com/@richiessyndicate/live"
    embed = discord.Embed(
        description=(
            "## 🟢  Live Now!\n"
            "**richiessyndicate** is live on TikTok — come watch!\n\n"
            f"[**➜ Watch the stream**]({profile_url})"
        ),
        color=discord.Color.from_rgb(83, 252, 31),
        timestamp=discord.utils.utcnow(),
    )
    embed.set_author(name="richiessyndicate is live on TikTok!", url=profile_url, icon_url=tiktok_icon)
    embed.add_field(name="🟢 Status", value="**Live**", inline=True)
    embed.set_footer(text="TikTok Live • Rep Bot", icon_url=tiktok_icon)
    await channel.send(
        content=f"🟢 @everyone Watch **richiessyndicate** live on TikTok! → {profile_url}",
        embed=embed,
        allowed_mentions=discord.AllowedMentions(everyone=True),
    )
    await interaction.followup.send("✅ Test live notification sent!", ephemeral=True)


@tree.command(name="setuptickets", description="Post the ticket panel in the support channel (Admin only)")
@app_commands.default_permissions()
@_require(administrator=True)
async def setuptickets(interaction: discord.Interaction) -> None:
    assert interaction.guild is not None
    channel = interaction.guild.get_channel(TICKET_PANEL_CHANNEL_ID)
    if channel is None or not isinstance(channel, discord.TextChannel):
        await interaction.response.send_message(
            "Could not find the ticket panel channel. Check the channel ID.", ephemeral=True
        )
        return

    if interaction.guild_id == 1487218537796731103:
        embed = discord.Embed(
            title="\U0001f6d2 Place an Order",
            description=(
                "Hello \U0001f44b\n\n"
                "Ready to buy? Click the **Purchase** button below and tell us "
                "what you'd like to order. A staff member will be with you shortly."
            ),
            color=discord.Color.green(),
        )
        embed.set_footer(text=interaction.guild.name, icon_url=interaction.guild.icon.url if interaction.guild.icon else None)
        panel_view = ShopTicketPanelView()
    else:
        embed = discord.Embed(
            title="\U0001f3ab Create a Ticket",
            description=(
                "Hello \U0001f44b\n\n"
                "Need help? Click the button below that best matches your request "
                "and a private ticket will be created for you.\n\n"
                "A staff member will be with you shortly."
            ),
            color=discord.Color.blurple(),
        )
        embed.set_footer(text=interaction.guild.name, icon_url=interaction.guild.icon.url if interaction.guild.icon else None)
        panel_view = TicketPanelView()
    await channel.send(embed=embed, view=panel_view)
    await interaction.response.send_message(
        f"\u2705 Ticket panel posted in {channel.mention}.", ephemeral=True
    )


@setuptickets.error
async def setuptickets_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
    if isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message(
            "You need **Administrator** permission to use this command.", ephemeral=True
        )


@tree.command(name="close", description="Close the current ticket channel")
@app_commands.default_permissions()
async def close_ticket_cmd(interaction: discord.Interaction) -> None:
    assert interaction.guild is not None
    channel = interaction.channel

    if not isinstance(channel, discord.TextChannel):
        await interaction.response.send_message("This command can only be used in a text channel.", ephemeral=True)
        return

    # Must be inside the ticket category
    if channel.category_id not in TICKET_CATEGORY_BY_GUILD.values():
        await interaction.response.send_message(
            "This command can only be used inside a ticket channel.", ephemeral=True
        )
        return

    # Allow: staff roles, mod role IDs, or the member who opened the ticket
    member = interaction.guild.get_member(interaction.user.id)
    is_staff = (
        _has_mod_role(interaction.user)
        or (member is not None and any(r.name in TICKET_STAFF_ROLE_NAMES for r in member.roles))
        or (member is not None and any(r.id in TICKET_STAFF_ROLE_IDS for r in member.roles))
    )

    # Try to identify the ticket opener from the channel topic
    opener_id: int | None = None
    if channel.topic:
        m = re.search(r"\((\d+)\)$", channel.topic)
        if m:
            opener_id = int(m.group(1))

    if not is_staff and interaction.user.id != opener_id:
        await interaction.response.send_message(
            "Only staff or the ticket opener can close this ticket.", ephemeral=True
        )
        return

    embed = discord.Embed(
        description=f"🔒 Ticket closed by {interaction.user.mention}. Deleting in 5 seconds…",
        color=discord.Color.red(),
    )
    await interaction.response.send_message(embed=embed)
    if interaction.guild.id == 1487218537796731103:
        await _send_shop_ticket_transcript(channel, interaction.user)
    await asyncio.sleep(5)
    try:
        await channel.delete(reason=f"Ticket closed by {interaction.user}")
    except discord.Forbidden:
        pass


@tree.command(name="addmember", description="Add a member to this ticket channel")
@app_commands.default_permissions()
@app_commands.describe(member="The member to add to this ticket")
@app_commands.guilds(
    discord.Object(id=1476769778948509861),
    discord.Object(id=1487218537796731103),
)
async def addmember(interaction: discord.Interaction, member: discord.Member) -> None:
    assert interaction.guild is not None
    channel = interaction.channel

    if not isinstance(channel, discord.TextChannel):
        await interaction.response.send_message("This can only be used in a text channel.", ephemeral=True)
        return

    # Must be inside this guild's ticket category
    guild_cat_id = TICKET_CATEGORY_BY_GUILD.get(interaction.guild.id)
    if guild_cat_id is None or channel.category_id != guild_cat_id:
        await interaction.response.send_message(
            "This command can only be used inside a ticket channel.", ephemeral=True
        )
        return

    # Only staff / shop owners can add members
    invoker = interaction.guild.get_member(interaction.user.id)
    is_authorised = invoker and (
        any(r.id in ALLOWED_ROLE_IDS for r in invoker.roles)
        or any(r.id in TICKET_STAFF_ROLE_IDS for r in invoker.roles)
        or any(r.id == SHOP_OWNER_ROLE_ID for r in invoker.roles)
        or any(r.name in TICKET_STAFF_ROLE_NAMES for r in invoker.roles)
    )
    if not is_authorised:
        await interaction.response.send_message(
            "Only staff can add members to a ticket.", ephemeral=True
        )
        return

    # Grant the member access
    try:
        await channel.set_permissions(
            member,
            read_messages=True,
            send_messages=True,
            reason=f"Added to ticket by {interaction.user}",
        )
    except discord.Forbidden:
        await interaction.response.send_message("I don't have permission to edit this channel.", ephemeral=True)
        return

    embed = discord.Embed(
        description=f"\u2705 {member.mention} has been added to this ticket by {interaction.user.mention}.",
        color=discord.Color.green(),
    )
    await interaction.response.send_message(
        embed=embed,
        allowed_mentions=discord.AllowedMentions(users=True),
    )


@tree.command(name="liampp", description="Liam's PayPal link")
@app_commands.default_permissions()
@app_commands.guilds(discord.Object(id=1487218537796731103))
async def liampp(interaction: discord.Interaction) -> None:
    await interaction.response.send_modal(_PaymentModal(
        title="\U0001f4b8 Liam's PayPal",
        link_line="[Click here to pay Liam via PayPal](https://www.paypal.com/paypalme/aswann20)",
        footer="PayPal • paypal.com/paypalme/aswann20",
    ))


@tree.command(name="liambank", description="Liam's bank details")
@app_commands.default_permissions()
@app_commands.guilds(discord.Object(id=1487218537796731103))
async def liambank(interaction: discord.Interaction) -> None:
    await interaction.response.send_modal(_PaymentModal(
        title="\U0001f3e6 Liam's Bank Details",
        link_line="**Name:** Liam Hallam\n**Sort Code:** 07-13-06\n**Account Number:** 03311356",
        footer="Bank Transfer • Liam Hallam",
    ))


@tree.command(name="sendrules", description="Post the official rules embed to the rules channel")
@app_commands.default_permissions(administrator=True)
@app_commands.guilds(discord.Object(id=1487218537796731103))
async def sendrules(interaction: discord.Interaction) -> None:
    """Admin-only: posts the ArcSellingServer rules embeds to the rules channel."""
    await interaction.response.defer(ephemeral=True)

    rules_channel_id = 1487773881812127806
    guild = interaction.guild
    assert guild is not None

    channel = guild.get_channel(rules_channel_id)
    if channel is None or not isinstance(channel, discord.TextChannel):
        await interaction.followup.send("❌ Rules channel not found.", ephemeral=True)
        return

    # --- Embed 1: Header / intro ---
    header = discord.Embed(
        title="📋  ArcSellingServer – Official Rules",
        description=(
            "**Welcome to ArcSellingServer!** 🎮\n\n"
            "This is a dedicated **buying-only** community for **ARC Raiders**.\n"
            "Buyers can post what they are looking to purchase — gear, blueprints, resources, accounts, services, and more.\n\n"
            "🔒 **Staff are the only ones who sell items and services in this server.**\n"
            "Members are **not allowed** to sell, offer, or trade anything. This server is strictly for **buy requests only**.\n\n"
            "*By joining and staying in this server, you agree to follow these rules.\n"
            "Breaking them may result in a warning, mute, kick, or permanent ban.*"
        ),
        color=0xE84545,
    )
    header.set_footer(text="ArcSellingServer  •  Official Rules")

    # --- Embed 2: Rules 1–5 ---
    rules_a = discord.Embed(color=0xE84545)
    rules_a.add_field(
        name="1️⃣  Be Respectful & Mature",
        value=(
            "• Treat every member with respect — no toxicity, harassment, insults, or drama.\n"
            "• No hate speech, discrimination, racism, sexism, or bigotry.\n"
            "• Keep politics, religion, and sensitive topics out of the server.\n"
            "• Handle disputes privately with staff — never publicly."
        ),
        inline=False,
    )
    rules_a.add_field(
        name="2️⃣  Buying Rules  *(Core of the Server)*",
        value=(
            "• Only **buy requests** are allowed — post what you want, your budget, and details.\n"
            "• Use the correct channels only (<#1487457404462436474>, <#1488953233392144605>, etc.).\n"
            "• Be **clear and specific**: item name, quantity, max budget.\n"
            "• Once purchased, edit your post to say `Bought / Closed` or delete it.\n"
            "• Do **not** reply to other buy posts trying to offer or sell.\n"
            "• No begging, spamming the same request, or pressuring others."
        ),
        inline=False,
    )
    rules_a.add_field(
        name="3️⃣  No Selling or Offering by Members",
        value=(
            "• Selling, offering, trading, or advertising anything is **strictly forbidden**.\n"
            "• Posts like `WTS`, `Selling`, `I have…` will be **deleted immediately**.\n"
            "• Repeated attempts to sell will result in a **ban**."
        ),
        inline=False,
    )
    rules_a.add_field(
        name="4️⃣  No Scamming or Malicious Behavior",
        value=(
            "• Scamming or attempting to scam = **permanent ban with no appeal**.\n"
            "• Report suspicious activity to staff immediately with evidence."
        ),
        inline=False,
    )
    rules_a.add_field(
        name="5️⃣  No Spam or Flooding",
        value=(
            "• No spam, emoji floods, caps abuse, or repetitive buy posts.\n"
            "• No advertising other servers, websites, or unrelated content.\n"
            "• One buy post per item type at a time — don't flood channels."
        ),
        inline=False,
    )

    # --- Embed 3: Rules 6–10 + sign-off ---
    rules_b = discord.Embed(color=0xE84545)
    rules_b.add_field(
        name="6️⃣  Nicknames & Profiles",
        value=(
            "• Use a clear, readable nickname — no blank names, excessive symbols, or offensive usernames.\n"
            "• Profiles and avatars must not contain NSFW or hateful content."
        ),
        inline=False,
    )
    rules_b.add_field(
        name="7️⃣  NSFW & Inappropriate Content",
        value=(
            "• Keep the server **SFW**. No porn, gore, explicit images, or sexual discussions.\n"
            "• Mild swearing is allowed — excessive or targeted profanity is not."
        ),
        inline=False,
    )
    rules_b.add_field(
        name="8️⃣  Voice Channels",
        value=(
            "• Be respectful in voice chats. No mic spam, earrape, or disruptive behaviour.\n"
            "• Voice channels are for friendly discussion only."
        ),
        inline=False,
    )
    rules_b.add_field(
        name="9️⃣  Staff & Moderation",
        value=(
            "• Respect all staff — Mods, Admins, Owners.\n"
            "• Do not ping staff unnecessarily. Use the ticket channel for assistance.\n"
            "• Report rule-breaking (especially selling attempts) **privately** to staff."
        ),
        inline=False,
    )
    rules_b.add_field(
        name="🔟  Appeals & Final Notes",
        value=(
            "• Bans are usually final, but you may appeal **once** via ticket with a polite explanation.\n"
            "• Rules can be updated at any time — check this channel regularly.\n"
            "• **Main rule:** Use common sense. If something feels wrong, don't do it."
        ),
        inline=False,
    )
    rules_b.add_field(
        name="\u200b",
        value=(
            "🎯 **Happy hunting!**\n"
            "Post your buy requests clearly and let staff help you get what you need.\n"
            "Let's keep this server clean and focused on buyers.\n\n"
            "📌 Head to <#1487456706521731082> to post your buy requests!\n\n"
            "— *Server Staff*"
        ),
        inline=False,
    )
    rules_b.add_field(
        name="\u200b",
        value=(
            "*By joining and staying in this server, you agree to follow these rules.\n"
            "Breaking them may result in a warning, mute, kick, or permanent ban.*"
        ),
        inline=False,
    )
    rules_b.set_footer(text="ArcSellingServer  •  Official Rules")

    await channel.send(embed=header)
    await channel.send(embed=rules_a)
    await channel.send(embed=rules_b)
    await interaction.followup.send(f"✅ Rules posted to <#{rules_channel_id}>!", ephemeral=True)


class _PaymentModal(discord.ui.Modal):
    """Shared modal for payment commands — lets staff add a custom message."""

    note_field = discord.ui.TextInput(
        label="Message",
        style=discord.TextStyle.paragraph,
        placeholder="e.g. Please pay £10 for the Kinetic Converter — thank you!",
        min_length=1,
        max_length=500,
    )

    def __init__(self, title: str, link_line: str, footer: str) -> None:
        super().__init__(title=title)
        self._link_line = link_line
        self._footer = footer

    async def on_submit(self, interaction: discord.Interaction) -> None:
        embed = discord.Embed(
            title=self.title,
            color=discord.Color.from_rgb(0, 112, 186),
        )
        embed.add_field(name="\U0001f4dd Message", value=self.note_field.value.strip(), inline=False)
        embed.add_field(name="\U0001f4b3 Payment Link", value=self._link_line, inline=False)
        embed.set_footer(text=self._footer)
        await interaction.response.send_message(embed=embed)


@tree.command(name="logiepp", description="Logie's PayPal link")
@app_commands.default_permissions()
@app_commands.guilds(discord.Object(id=1487218537796731103))
async def logiepp(interaction: discord.Interaction) -> None:
    await interaction.response.send_modal(_PaymentModal(
        title="\U0001f4b8 Logie's PayPal",
        link_line="[Click here to pay Logie via PayPal](https://www.paypal.com/paypalme/datmon3y)",
        footer="PayPal • paypal.com/paypalme/datmon3y",
    ))


@tree.command(name="alabamapp", description="Alabama's PayPal link")
@app_commands.default_permissions()
@app_commands.guilds(discord.Object(id=1487218537796731103))
async def alabamapp(interaction: discord.Interaction) -> None:
    await interaction.response.send_modal(_PaymentModal(
        title="\U0001f4b8 Alabama's PayPal",
        link_line="[Click here to pay Alabama via PayPal](https://www.paypal.com/paypalme/AustinCourtright830)",
        footer="PayPal • paypal.com/paypalme/AustinCourtright830",
    ))


@tree.command(name="elitepp", description="Elite's PayPal link")
@app_commands.default_permissions()
@app_commands.guilds(discord.Object(id=1487218537796731103))
async def elitepp(interaction: discord.Interaction) -> None:
    await interaction.response.send_modal(_PaymentModal(
        title="\U0001f4b8 Elite's PayPal",
        link_line="[Click here to pay Elite via PayPal](https://www.paypal.com/paypalme/JordanKennard818)",
        footer="PayPal • paypal.com/paypalme/JordanKennard818",
    ))


@tree.command(name="kaypp", description="Kay's PayPal link")
@app_commands.default_permissions()
@app_commands.guilds(discord.Object(id=1487218537796731103))
async def kaypp(interaction: discord.Interaction) -> None:
    await interaction.response.send_modal(_PaymentModal(
        title="\U0001f4b8 Kay's PayPal",
        link_line="[Click here to pay Kay via PayPal](https://www.paypal.com/paypalme/KieranKing219)",
        footer="PayPal • paypal.com/paypalme/KieranKing219",
    ))


@tree.command(name="kayrev", description="Kay's Revolut link")
@app_commands.default_permissions()
@app_commands.guilds(discord.Object(id=1487218537796731103))
async def kayrev(interaction: discord.Interaction) -> None:
    await interaction.response.send_modal(_PaymentModal(
        title="\U0001f4b8 Kay's Revolut",
        link_line="[Click here to pay Kay via Revolut](https://revolut.me/kieranxlgk)",
        footer="Revolut • revolut.me/kieranxlgk",
    ))


# ---------------------------------------------------------------------------
# Shop open / close  (ArcSellingServer only)
# ---------------------------------------------------------------------------

_SHOP_HOURS: list[tuple[str, str, str]] = [
    ("Monday",    "11:00 AM", "11:00 PM"),
    ("Tuesday",   "11:00 AM", "11:00 PM"),
    ("Wednesday", "11:00 AM", "11:00 PM"),
    ("Thursday",  "11:00 AM", "11:00 PM"),
    ("Friday",    "11:00 AM", "11:00 PM"),
    ("Saturday",  "11:00 AM", "11:00 PM"),
    ("Sunday",    "11:00 AM", "11:00 PM"),
]


# Stores (channel_id, message_id) of the last /openshop post so /closeshop can delete it
_shop_open_message: dict[int, tuple[int, int]] = {}   # guild_id -> (channel_id, msg_id)


def _shop_schedule_field() -> str:
    """Return a formatted schedule string for embeds."""
    lines = []
    for day, open_t, close_t in _SHOP_HOURS:
        lines.append(f"**{day}** {open_t} – {close_t}")
    return "\n".join(lines)


def _build_shop_open_embed() -> discord.Embed:
    import datetime
    now = datetime.datetime.utcnow()
    today_name = now.strftime("%A")
    embed = discord.Embed(
        title="🟢  Shop is NOW OPEN!",
        description=(
            "We are **open** and ready to serve you.\n"
            "Browse our listings and open a ticket to purchase!\n\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "📅  **Shop Hours**\n\n"
            f"{_shop_schedule_field()}\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━"
        ),
        color=0x2ECC71,
        timestamp=discord.utils.utcnow(),
    )
    embed.set_footer(text=f"ArcSellingServer  •  Today is {today_name}  •  All times UTC")
    return embed


def _build_shop_closed_embed() -> discord.Embed:
    import datetime
    now = datetime.datetime.utcnow()
    today_name = now.strftime("%A")
    # Find tomorrow's name
    tomorrow_name = (now + datetime.timedelta(days=1)).strftime("%A")
    embed = discord.Embed(
        title="🔴  Shop is NOW CLOSED",
        description=(
            "We are **closed** right now. Thanks for stopping by!\n"
            f"We'll be back open at **11:00 AM** tomorrow (**{tomorrow_name}**).\n\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "📅  **Shop Hours**\n\n"
            f"{_shop_schedule_field()}\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━"
        ),
        color=0xE74C3C,
        timestamp=discord.utils.utcnow(),
    )
    embed.set_footer(text=f"ArcSellingServer  •  Today is {today_name}  •  All times UTC")
    return embed


def _is_shop_owner(interaction: discord.Interaction) -> bool:
    if interaction.user.guild_permissions.administrator:   # type: ignore[union-attr]
        return True
    member = interaction.guild.get_member(interaction.user.id) if interaction.guild else None
    if member is None:
        return False
    allowed_roles = {SHOP_OWNER_ROLE_ID, 1487773881812127806}   # Shop Owner + staff
    return any(r.id in allowed_roles or r.name in {"Admin", "Administrator", "Manager", "Moderator"}
               for r in member.roles)


@tree.command(name="openshop", description="Announce the shop is open and show hours (Shop Owner only)")
@app_commands.default_permissions()
@app_commands.guilds(discord.Object(id=1487218537796731103))
async def openshop(interaction: discord.Interaction) -> None:
    assert interaction.guild is not None
    if not _is_shop_owner(interaction):
        await interaction.response.send_message(
            "You need the **Shop Owner** role to use this command.", ephemeral=True
        )
        return
    embed = _build_shop_open_embed()
    await interaction.response.send_message(
        content="🟢 @everyone The shop is **open**! Come check us out.",
        embed=embed,
        allowed_mentions=discord.AllowedMentions(everyone=True),
    )
    # Save the message so /closeshop can delete it later
    msg = await interaction.original_response()
    _shop_open_message[interaction.guild.id] = (interaction.channel_id, msg.id)  # type: ignore[index]


@tree.command(name="closeshop", description="Announce the shop is closed and show hours (Shop Owner only)")
@app_commands.default_permissions()
@app_commands.guilds(discord.Object(id=1487218537796731103))
async def closeshop(interaction: discord.Interaction) -> None:
    assert interaction.guild is not None
    if not _is_shop_owner(interaction):
        await interaction.response.send_message(
            "You need the **Shop Owner** role to use this command.", ephemeral=True
        )
        return

    # Delete the previous /openshop message if we have one saved
    saved = _shop_open_message.pop(interaction.guild.id, None)
    if saved is not None:
        ch_id, msg_id = saved
        try:
            ch = interaction.guild.get_channel(ch_id)
            if isinstance(ch, discord.TextChannel):
                old_msg = await ch.fetch_message(msg_id)
                await old_msg.delete()
        except Exception:
            pass  # Already deleted or no longer accessible — continue anyway

    embed = _build_shop_closed_embed()
    await interaction.response.send_message(
        content="🔴 @everyone The shop is now **closed**. See you next time!",
        embed=embed,
        allowed_mentions=discord.AllowedMentions(everyone=True),
    )


@tree.command(name="setafk", description="Set yourself as AFK (Moderator/Manager only)")
@app_commands.default_permissions()
@app_commands.describe(reason="Reason for being AFK")
async def setafk(interaction: discord.Interaction, reason: str) -> None:
    assert interaction.guild is not None
    member = interaction.guild.get_member(interaction.user.id)
    if member is None or not _is_afk_allowed(member):
        await interaction.response.send_message(
            "You need the **Moderator** or **Manager** role to use this command.",
            ephemeral=True,
        )
        return

    key = (interaction.guild.id, interaction.user.id)
    _afk_store[key] = (reason, time.time())

    embed = discord.Embed(color=discord.Color.orange())
    reason_line = f"\n> {reason}" if reason else ""
    embed.description = (
        f"\U0001f4a4 {interaction.user.mention} is now **AFK**{reason_line}\n"
        f"Anyone who pings you will be notified."
    )
    await interaction.response.send_message(embed=embed)


@tree.command(name="removeafk", description="Manually remove someone's AFK status (Admin only)")
@app_commands.default_permissions()
@app_commands.describe(member="The member whose AFK to remove")
@_require(administrator=True)
async def removeafk(interaction: discord.Interaction, member: discord.Member) -> None:
    assert interaction.guild is not None
    key = (interaction.guild.id, member.id)
    if key not in _afk_store:
        await interaction.response.send_message(
            f"{member.mention} is not currently AFK.", ephemeral=True
        )
        return
    _afk_store.pop(key)
    await interaction.response.send_message(
        f"Removed AFK status for {member.mention}.", ephemeral=True
    )


@removeafk.error
async def removeafk_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
    if isinstance(error, app_commands.CheckFailure):
        await interaction.response.send_message(
            "You need **Administrator** permission to use this command.", ephemeral=True
        )


# ---------------------------------------------------------------------------
# FAQ command
# ---------------------------------------------------------------------------

def _faq_embed(topic: str) -> discord.Embed:
    if topic == "rep":
        e = discord.Embed(
            title="🏆 Reputation System",
            description=(
                "Give +rep or -rep to members as a trust signal. Rep is tracked server-wide and "
                "unlocks tier roles automatically as your score grows."
            ),
            color=discord.Color.gold(),
        )
        e.add_field(name="📌 Channel", value="Any channel", inline=False)
        e.add_field(
            name="Member Commands",
            value=(
                "`/posrep <member> [review]` — Give +1 rep (once per day per target)\n"
                "`/negrep <member> [review]` — Give -1 rep (once per day per target)\n"
                "`/checkrep [member]` — View a member's total reputation score\n"
                "`/leaderboard` — Top 10 most repped members\n"
                "`/sendproof <member> <image> <review>` — Post trade proof with an image"
            ),
            inline=False,
        )
        e.add_field(
            name="Admin / Staff Commands",
            value=(
                "`/setrep <member> <value>` — Set rep to a specific number\n"
                "`/acctrnf <old> <new>` — Transfer rep from one account to another\n"
                "`/resetreps` — Reset everyone's daily rep usage back to 0\n"
                "`/rephistory <member>` — View the full rep history for a member\n"
                "`/exportrep` — Export all rep data as a JSON file\n"
                "`/syncroles` — Sync rep tier roles for every member based on current rep"
            ),
            inline=False,
        )
        e.set_footer(text="You can give up to 1 rep per member per day. Tier roles are awarded automatically.")
        return e

    if topic == "xp":
        e = discord.Embed(
            title="⭐ XP & Leveling",
            description="Earn XP by chatting. The more you contribute, the higher your level.",
            color=discord.Color.blue(),
        )
        e.add_field(
            name="📌 Channel",
            value="XP earned in any chat channel. Level-up announcements → <#1484441205986299934>",
            inline=False,
        )
        e.add_field(
            name="Member Commands",
            value=(
                "`/rank [member]` — View your (or another member's) rank card\n"
                "`/showxp [member]` — Show current XP total and level\n"
                "`/xpleaderboard` — Top 10 members by XP"
            ),
            inline=False,
        )
        e.add_field(
            name="Admin Commands",
            value="`/setxp <member> <value>` — Manually set a member's XP (Admin only)",
            inline=False,
        )
        e.set_footer(text="Level-up announcements fire automatically. Keep chatting to climb the ranks!")
        return e

    if topic == "tickets":
        e = discord.Embed(
            title="🎫 Ticket System",
            description=(
                "Open a private support ticket by clicking a button in the ticket panel. "
                "A private channel is created that only you and staff can see."
            ),
            color=discord.Color.blurple(),
        )
        e.add_field(name="📌 Ticket Panel Channel", value="<#1483916027694813194>", inline=False)
        e.add_field(
            name="Ticket Types",
            value=(
                "🟢 **General Support** — Any question or help request\n"
                "🔴 **Report a Scammer** — Report a member with evidence\n"
                "🟡 **Middleman** — Request a trusted middleman for a high-value trade\n"
                "🟣 **Giveaway** — Giveaway-related queries or disputes"
            ),
            inline=False,
        )
        e.add_field(
            name="Staff Commands",
            value=(
                "`/close` — Close the current ticket channel (logs a full transcript automatically)\n"
                "`/setuptickets` — Re-post the ticket panel in the support channel (Admin only)"
            ),
            inline=False,
        )
        e.set_footer(text="Ticket transcripts are saved automatically when a ticket is closed.")
        return e

    if topic == "giveaways":
        e = discord.Embed(
            title="🎉 Giveaways",
            description="Staff run giveaways and members enter by reacting. Winners are chosen randomly when the timer ends.",
            color=discord.Color.purple(),
        )
        e.add_field(name="📌 Channel", value="<#1482553762743717889>", inline=False)
        e.add_field(
            name="How to Enter",
            value=(
                "React with 🎉 on the giveaway message. You must still be in the server when "
                "the giveaway ends to be eligible — members who left are automatically skipped."
            ),
            inline=False,
        )
        e.add_field(
            name="Staff Commands",
            value=(
                "`/gcreate` — Start a new giveaway (prompted for prize, duration, winner count)\n"
                "`/greroll <message_id> [winners]` — Reroll a finished giveaway to pick new winners\n"
                "`/showgwwin <message_id>` — Show the winner(s) of a past giveaway"
            ),
            inline=False,
        )
        e.set_footer(text="Moderator / Manager / Admin only for staff commands.")
        return e

    if topic == "notifications":
        e = discord.Embed(
            title="🔔 Live & Upload Notifications",
            description=(
                "The bot monitors TikTok, Kick, and Twitch accounts and automatically pings "
                "@everyone in the notification channel when anyone goes live or uploads a new video."
            ),
            color=discord.Color.from_rgb(254, 44, 85),
        )
        e.add_field(name="📌 Notification Channel", value="<#1481284485252255755>", inline=False)
        e.add_field(
            name="🎬 TikTok — Tracked Accounts",
            value=(
                "`@richiesgamingclips` · `@elitett__` · `@_elitebp_` · `@richiessyndicate`\n"
                "Notified for: **going live** (checked every 60 s) and **new video uploads** (checked every 5 min)"
            ),
            inline=False,
        )
        e.add_field(
            name="🟢 Kick — Tracked Accounts",
            value=(
                "`richieheretokill`\n"
                "Notified for: **going live** (checked every 60 s)"
            ),
            inline=False,
        )
        e.add_field(
            name="💜 Twitch — Tracked Accounts",
            value=(
                "`richieheretokill`\n"
                "Notified for: **going live** (checked every 60 s)"
            ),
            inline=False,
        )
        e.add_field(
            name="Staff Commands",
            value=(
                "`/golive <platform> <account> [title]` — Manually post a live notification (Mod / Manager / Admin)\n"
                "`/tiktoktest [channel] [account]` — Force-post the latest TikTok video as a test (Admin)\n"
                "`/testlivenotif` — Send a test @everyone live ping to the channel (Admin)"
            ),
            inline=False,
        )
        e.set_footer(text="All notifications are fully automatic — no manual action needed.")
        return e

    if topic == "invites":
        e = discord.Embed(
            title="📨 Invite Tracker",
            description="The bot tracks who invited each member the moment they join the server.",
            color=discord.Color.green(),
        )
        e.add_field(name="📌 Log Channel", value="<#1485164917031043133>", inline=False)
        e.add_field(
            name="Member Commands",
            value="`/invites [member]` — Check how many successful invites a member has",
            inline=False,
        )
        e.add_field(
            name="Admin Commands",
            value="`/addinvites <member> <amount>` — Manually credit invites to a member",
            inline=False,
        )
        e.set_footer(text="Invite counts update automatically whenever a new member joins.")
        return e

    if topic == "moderation":
        e = discord.Embed(
            title="🛡️ Moderation Commands",
            description=(
                "Staff commands for managing members and channels. All mod actions are logged "
                "automatically to the mod log channel."
            ),
            color=discord.Color.red(),
        )
        e.add_field(
            name="Member Actions",
            value=(
                "`/ban <member> <reason>` — Permanently ban a member\n"
                "`/unban <user_id> <reason>` — Unban a user by their Discord ID\n"
                "`/timeout <member> <duration> <reason>` — Temporarily mute (30 s / 1 m / 5 m / 10 m / 1 h / 1 d)"
            ),
            inline=False,
        )
        e.add_field(
            name="Role Management",
            value=(
                "`/addrole <member> <role>` — Give a role to a member\n"
                "`/removerole <member> <role>` — Remove a role from a member"
            ),
            inline=False,
        )
        e.add_field(
            name="Channel Management",
            value=(
                "`/purge [amount]` — Delete messages in the current channel.\n"
                "Leave `amount` blank to delete **all** messages; provide a number to delete that many (Admin only)"
            ),
            inline=False,
        )
        e.set_footer(text="All mod actions are auto-logged to the mod log channel.")
        return e

    if topic == "modlog":
        e = discord.Embed(
            title="📋 Mod Log",
            description=(
                "Every moderation action is automatically recorded in the mod log channel "
                "so the full staff team has a clear audit trail."
            ),
            color=discord.Color.dark_red(),
        )
        e.add_field(name="📌 Mod Log Channel", value=f"<#{MOD_LOG_CHANNEL_ID}>", inline=False)
        e.add_field(
            name="What Gets Logged",
            value=(
                "• **Bans** — member banned, reason, actioned by\n"
                "• **Unbans** — user unbanned, reason, actioned by\n"
                "• **Timeouts** — member, duration, reason, actioned by\n"
                "• **Role changes** — role added/removed, target, actioned by\n"
                "• **Purges** — number of messages deleted, channel, actioned by\n"
                "• **Reputation changes** — /setrep, /acctrnf, /resetreps actions"
            ),
            inline=False,
        )
        e.add_field(
            name="Admin Commands",
            value="`/testmodlog` — Send a test embed to confirm the mod log channel is working",
            inline=False,
        )
        e.set_footer(text="Logged automatically — no manual steps required.")
        return e

    if topic == "afk":
        e = discord.Embed(
            title="💤 AFK System",
            description=(
                "Staff can mark themselves as AFK. Anyone who pings them while they're away "
                "gets an automatic reply explaining why they're not responding."
            ),
            color=discord.Color.light_grey(),
        )
        e.add_field(name="📌 Channel", value="Any channel", inline=False)
        e.add_field(
            name="Staff Commands",
            value=(
                "`/setafk <reason>` — Mark yourself as AFK with a custom reason (Moderator / Manager only)\n"
                "`/removeafk <member>` — Manually clear someone's AFK status (Admin only)"
            ),
            inline=False,
        )
        e.add_field(
            name="How It Works",
            value=(
                "When someone pings an AFK member, the bot replies with the reason and how long they've been away. "
                "AFK status clears automatically the next time the AFK member sends a message."
            ),
            inline=False,
        )
        e.set_footer(text="AFK clears automatically when you send your next message.")
        return e

    if topic == "streams":
        e = discord.Embed(
            title="📢 Stream Announcements",
            description="Share your own live stream or video with the community.",
            color=discord.Color.red(),
        )
        e.add_field(name="📌 Channel", value="<#1483502540623708392>", inline=False)
        e.add_field(
            name="Commands",
            value=(
                "`/stream <link>` — Post your stream or video link to the streams channel\n"
                "The bot detects the platform (Twitch, YouTube, Kick, TikTok, etc.) "
                "and posts a styled embed automatically."
            ),
            inline=False,
        )
        e.set_footer(text="Only post your own content. No spam or others' links.")
        return e

    if topic == "sticky":
        e = discord.Embed(
            title="📌 Sticky Messages",
            description=(
                "Keep an important message permanently visible at the bottom of any channel. "
                "The bot re-posts it automatically every time a new message is sent."
            ),
            color=discord.Color.orange(),
        )
        e.add_field(
            name="📌 Channel",
            value="Any channel (Moderator / Manager / Admin only)",
            inline=False,
        )
        e.add_field(
            name="Commands",
            value=(
                "`?stick <message>` — Stick a message to the channel (attach an image to include it)\n"
                "`?unstick` — Remove the sticky from the current channel"
            ),
            inline=False,
        )
        e.set_footer(text="Only one sticky per channel at a time. ?unstick to clear it.")
        return e

    if topic == "welcome":
        e = discord.Embed(
            title="👋 Welcome System",
            description="When a new member joins, the bot automatically sends a welcome embed and tracks who invited them.",
            color=discord.Color.teal(),
        )
        e.add_field(name="📌 Welcome Channel", value="<#1481284678999605259>", inline=False)
        e.add_field(
            name="What Happens on Join",
            value=(
                "• New member is mentioned by name\n"
                "• Welcome embed with links to rules, announcements, chat, trading, and giveaways\n"
                "• Current member count displayed\n"
                "• Arc Raiders server banner included"
            ),
            inline=False,
        )
        e.add_field(
            name="Invite Logging",
            value="Who invited the new member is logged automatically in <#1485164917031043133>.",
            inline=False,
        )
        e.set_footer(text="Fully automatic — no staff action needed.")
        return e

    if topic == "rules":
        e = discord.Embed(
            title="📜 Server Rules",
            description="The server rules are pinned in the rules channel for all members to read.",
            color=discord.Color.gold(),
        )
        e.add_field(name="📌 Channel", value="<#1481284579376496812>", inline=False)
        e.add_field(
            name="Admin Commands",
            value="`/setuprules` — Re-post the full rules embed to <#1481284579376496812>",
            inline=False,
        )
        e.set_footer(text="All members must read and follow the rules.")
        return e

    return discord.Embed(title="📖 Bot FAQ", description="Select a topic from the menu below.", color=discord.Color.blurple())


class FAQSelect(discord.ui.Select):
    def __init__(self) -> None:
        options = [
            discord.SelectOption(label="Reputation System",         emoji="🏆", description="/posrep, /negrep, /checkrep, /leaderboard…",   value="rep"),
            discord.SelectOption(label="XP & Leveling",             emoji="⭐", description="/rank, /showxp, /xpleaderboard, /setxp",        value="xp"),
            discord.SelectOption(label="Ticket System",             emoji="🎫", description="Ticket panel, /close, /setuptickets",           value="tickets"),
            discord.SelectOption(label="Giveaways",                 emoji="🎉", description="/gcreate, /greroll, /showgwwin",                value="giveaways"),
            discord.SelectOption(label="Live & Upload Notifications",emoji="🔔", description="TikTok, Kick & Twitch auto-pings + /golive",   value="notifications"),
            discord.SelectOption(label="Invite Tracker",            emoji="📨", description="/invites, /addinvites",                         value="invites"),
            discord.SelectOption(label="Moderation Commands",       emoji="🛡️", description="/ban, /unban, /timeout, /purge, /addrole…",    value="moderation"),
            discord.SelectOption(label="Mod Log",                   emoji="📋", description="Auto audit trail of all mod actions",           value="modlog"),
            discord.SelectOption(label="AFK System",                emoji="💤", description="/setafk, /removeafk",                           value="afk"),
            discord.SelectOption(label="Stream Announcements",      emoji="📢", description="/stream — post your own live link",             value="streams"),
            discord.SelectOption(label="Sticky Messages",           emoji="📌", description="?stick / ?unstick prefix commands",             value="sticky"),
            discord.SelectOption(label="Welcome System",            emoji="👋", description="Auto welcome + invite log on member join",      value="welcome"),
            discord.SelectOption(label="Server Rules",              emoji="📜", description="/setuprules — rules channel",                   value="rules"),
        ]
        super().__init__(placeholder="Choose a topic…", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(embed=_faq_embed(self.values[0]), view=self.view)


class FAQView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=180)
        self.add_item(FAQSelect())


@tree.command(name="faq", description="Browse the full list of bot features and commands")
@app_commands.describe(topic="The topic you want to learn about")
@app_commands.choices(topic=[
    app_commands.Choice(name="🏆 Reputation System",          value="rep"),
    app_commands.Choice(name="⭐ XP & Leveling",              value="xp"),
    app_commands.Choice(name="🎫 Ticket System",              value="tickets"),
    app_commands.Choice(name="🎉 Giveaways",                  value="giveaways"),
    app_commands.Choice(name="🔔 Live & Upload Notifications", value="notifications"),
    app_commands.Choice(name="📨 Invite Tracker",             value="invites"),
    app_commands.Choice(name="🛡️ Moderation Commands",       value="moderation"),
    app_commands.Choice(name="📋 Mod Log",                    value="modlog"),
    app_commands.Choice(name="💤 AFK System",                 value="afk"),
    app_commands.Choice(name="📢 Stream Announcements",       value="streams"),
    app_commands.Choice(name="📌 Sticky Messages",            value="sticky"),
    app_commands.Choice(name="👋 Welcome System",             value="welcome"),
    app_commands.Choice(name="📜 Server Rules",               value="rules"),
])
async def faq(interaction: discord.Interaction, topic: str) -> None:
    await interaction.response.send_message(embed=_faq_embed(topic), ephemeral=True)


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------

@bot.event
async def on_message(message: discord.Message) -> None:
    """Handle AFK notifications and award XP for messages in allowed channels."""
    if message.author.bot:
        return
    if message.guild is None:
        return

    # --- Shop ticket: delete messages from unauthorized owners ---
    if (
        message.guild.id == 1487218537796731103
        and isinstance(message.channel, discord.TextChannel)
    ):
        ch_id_chk = message.channel.id
        claimer_id_chk = _ticket_claim_get(ch_id_chk)
        if claimer_id_chk and claimer_id_chk != message.author.id:
            # Author is not the claimer — check if they have the shop owner role
            _shop_role_chk = message.guild.get_role(SHOP_OWNER_ROLE_ID)
            if _shop_role_chk and _shop_role_chk in (message.guild.get_member(message.author.id) or message.author).roles:
                # Check if they have been explicitly granted access (individual overwrite)
                ow = message.channel.overwrites_for(message.guild.get_member(message.author.id) or message.author)
                if ow.send_messages is not True:
                    # Not authorised — delete the message immediately
                    try:
                        await message.delete()
                    except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                        pass
                    try:
                        await message.channel.send(
                            f"{message.author.mention} This ticket is currently locked to the claiming owner. "
                            "You'll be @mentioned if your help is needed.",
                            delete_after=8,
                            allowed_mentions=discord.AllowedMentions(users=True),
                        )
                    except (discord.Forbidden, discord.HTTPException):
                        pass
                    return  # Don't process the rest of on_message for this deleted msg

    # --- Shop ticket: grant access when claimer @mentions someone ---
    if (
        message.guild.id == 1487218537796731103
        and isinstance(message.channel, discord.TextChannel)
        and message.mentions
    ):
        ch_id = message.channel.id
        claimer_id = _ticket_claim_get(ch_id)
        if claimer_id and claimer_id == message.author.id:
            unlocked_owners: list[str] = []
            for mentioned in message.mentions:
                if mentioned.bot:
                    continue
                m = message.guild.get_member(mentioned.id)
                if not m:
                    continue
                # Grant access to anyone with a shop staff or mod role
                if not any(r.id in SHOP_STAFF_ROLE_IDS for r in m.roles):
                    continue
                try:
                    await message.channel.set_permissions(
                        m,
                        send_messages=True,
                        read_messages=True,
                        reason="Claimer granted staff access via @mention",
                    )
                    unlocked_owners.append(m.mention)
                except (discord.Forbidden, discord.HTTPException):
                    pass
            if unlocked_owners:
                try:
                    await message.channel.send(
                        embed=discord.Embed(
                            description=(
                                f"\U0001f91d {', '.join(unlocked_owners)} "
                                "has been added to this ticket and can now send messages."
                            ),
                            color=discord.Color.blurple(),
                        ),
                        allowed_mentions=discord.AllowedMentions(users=True),
                    )
                except (discord.Forbidden, discord.HTTPException):
                    pass

    # --- AFK: author returning ---
    author_key = (message.guild.id, message.author.id)
    if author_key in _afk_store:
        _reason, afk_since = _afk_store.pop(author_key)
        duration = _format_duration(time.time() - afk_since)
        try:
            await message.channel.send(
                f"Welcome back {message.author.mention}! You were AFK for **{duration}**.",
                delete_after=15,
            )
        except (discord.Forbidden, discord.HTTPException):
            pass

    # --- AFK: mentions of AFK users ---
    if message.mentions:
        afk_lines: list[str] = []
        for mentioned in message.mentions:
            key = (message.guild.id, mentioned.id)
            if key in _afk_store:
                reason, afk_since = _afk_store[key]
                duration = _format_duration(time.time() - afk_since)
                line = f"\U0001f4a4 {mentioned.mention} is **AFK** (for **{duration}**)"
                if reason:
                    line += f" — *{reason}*"
                afk_lines.append(line)
        if afk_lines:
            try:
                await message.channel.send("\n".join(afk_lines))
            except (discord.Forbidden, discord.HTTPException):
                pass

    # --- Sticky: handle ?stick / ?unstick commands ---
    raw = message.content.strip()
    if raw.lower().startswith("?stick") and not raw.lower().startswith("?unstick"):
        member = message.guild.get_member(message.author.id)
        has_perm = member and (any(r.name in STICKY_ALLOWED_ROLES for r in member.roles) or _has_mod_role(member))
        if not has_perm:
            try:
                await message.channel.send("You don't have permission to use ?stick.", delete_after=5)
            except Exception:
                pass
            return
        text = raw[6:].strip()
        image_url: str | None = None
        for att in message.attachments:
            if any(att.filename.lower().endswith(ext) for ext in (".png", ".jpg", ".jpeg", ".gif", ".webp")):
                image_url = att.url
                break
        if not text and not image_url:
            try:
                await message.channel.send("Please provide a message to sticky.", delete_after=5)
            except Exception:
                pass
            return
        # Remove the old sticky if one exists
        if isinstance(message.channel, discord.TextChannel):
            await _delete_old_sticky(message.channel.id, message.channel)
        # Delete the command message
        try:
            await message.delete()
        except Exception:
            pass
        # Send and store the new sticky
        if isinstance(message.channel, discord.TextChannel):
            bot_msg = await _send_sticky(message.channel, text, image_url)
            _sticky_data[message.channel.id] = {
                "content": text,
                "image_url": image_url,
                "bot_message_id": bot_msg.id if bot_msg else None,
            }
            _sticky_db_save(message.channel.id, text, image_url, bot_msg.id if bot_msg else None)
        return

    if raw.lower().startswith("?unstick"):
        member = message.guild.get_member(message.author.id)
        has_perm = member and (any(r.name in STICKY_ALLOWED_ROLES for r in member.roles) or _has_mod_role(member))
        if not has_perm:
            try:
                await message.channel.send("You don't have permission to use ?unstick.", delete_after=5)
            except Exception:
                pass
            return
        if isinstance(message.channel, discord.TextChannel) and message.channel.id in _sticky_data:
            await _delete_old_sticky(message.channel.id, message.channel)
            del _sticky_data[message.channel.id]
            _sticky_db_delete(message.channel.id)
            try:
                await message.channel.send("Sticky message removed.", delete_after=5)
            except Exception:
                pass
        else:
            try:
                await message.channel.send("No sticky message in this channel.", delete_after=5)
            except Exception:
                pass
        try:
            await message.delete()
        except Exception:
            pass
        return

    # --- Sticky: auto-resend when someone else sends a message ---
    if isinstance(message.channel, discord.TextChannel) and message.channel.id in _sticky_data:
        sticky = _sticky_data[message.channel.id]
        await _delete_old_sticky(message.channel.id, message.channel)
        bot_msg = await _send_sticky(message.channel, sticky["content"], sticky["image_url"])
        new_id = bot_msg.id if bot_msg else None
        _sticky_data[message.channel.id]["bot_message_id"] = new_id
        _sticky_db_update_message_id(message.channel.id, new_id)

    # --- XP: only in allowed channels ---
    # For threads, check the parent channel ID; for normal channels, use channel ID directly
    if isinstance(message.channel, discord.Thread):
        effective_id = message.channel.parent_id or message.channel.id
    else:
        effective_id = message.channel.id
    if effective_id not in XP_CHANNELS:
        return
    if not _can_earn_message_xp(message.guild.id, message.author.id):
        return

    new_xp, new_level, leveled_up = _add_xp(
        message.guild.id, message.author.id, XP_PER_MESSAGE
    )

    if leveled_up:
        print(f"[XP] {message.author} leveled up to {new_level} in guild {message.guild.id} (msg xp)")
        channel = message.guild.get_channel(LEVEL_UP_CHANNEL_ID)
        if channel and isinstance(channel, discord.TextChannel):
            # Build checkrep-style level-up embed with tier info
            rep_points = _get_rep(message.guild.id, message.author.id)
            tier = _get_level(rep_points)
            tier_emoji = TIER_EMOJIS.get(tier, "")
            tier_color = TIER_COLORS.get(tier, 0x5865F2)
            next_tier_info = _get_next_tier(tier)
            current_threshold = _get_current_tier_threshold(tier)

            next_level_xp = _xp_for_level(new_level + 1)
            current_level_xp = _xp_for_level(new_level)
            xp_bar = _make_progress_bar(new_xp, current_level_xp, next_level_xp)

            if next_tier_info:
                next_name, next_thresh = next_tier_info
                next_emoji = TIER_EMOJIS.get(next_name, "")
                rep_bar = _make_progress_bar(rep_points, current_threshold, next_thresh)
                progress_text = (
                    f"**Progress to Tier {next_name}** {next_emoji}\n"
                    f"`{rep_bar}` **{rep_points}**/**{next_thresh}** rep"
                )
            else:
                rep_bar = _make_progress_bar(1, 0, 1)
                progress_text = f"**Max Tier Reached!** \U0001f3c6\n`{rep_bar}`"

            embed = discord.Embed(
                title=f"{tier_emoji} {message.author.display_name} leveled up!",
                color=tier_color,
            )
            embed.set_thumbnail(url=message.author.display_avatar.url)
            embed.description = (
                f"{message.author.mention} reached **Level {new_level}**!\n\n"
                f"{progress_text}\n\n"
                f"**XP Progress to Level {new_level + 1}**\n"
                f"`{xp_bar}` **{new_xp}**/**{next_level_xp}** XP"
            )
            embed.add_field(name="Reputation", value=f"**{rep_points}** rep", inline=True)
            embed.add_field(name="Tier", value=f"**{tier}**", inline=True)
            embed.add_field(name="Level", value=f"**{new_level}**", inline=True)
            await channel.send(embed=embed)


@bot.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent) -> None:
    """Award XP when someone reacts to a post in allowed channels."""
    if payload.guild_id is None:
        return

    guild = bot.get_guild(payload.guild_id)
    if guild is None:
        return

    # Resolve channel — could be a TextChannel or a Thread
    channel = guild.get_channel_or_thread(payload.channel_id)
    if channel is None:
        return

    # Determine the effective channel ID to check against XP_CHANNELS.
    # For threads, use the parent channel's ID; for normal channels, use its own ID.
    if isinstance(channel, discord.Thread):
        effective_channel_id = channel.parent_id or payload.channel_id
    else:
        effective_channel_id = payload.channel_id

    if effective_channel_id not in XP_CHANNELS:
        return

    # Only handle text channels and threads
    if not isinstance(channel, (discord.TextChannel, discord.Thread)):
        return

    try:
        message = await channel.fetch_message(payload.message_id)
    except (discord.NotFound, discord.Forbidden):
        return

    # Don't award XP for reacting to your own message or bot messages
    if message.author.bot:
        return
    # Award XP to the message author (not the reactor)
    if payload.user_id == message.author.id:
        return

    # Check reactor is not a bot
    reactor = guild.get_member(payload.user_id)
    if reactor is None or reactor.bot:
        return

    new_xp, new_level, leveled_up = _add_xp(
        payload.guild_id, message.author.id, XP_PER_REACTION
    )

    if leveled_up:
        print(f"[XP] {message.author} leveled up to {new_level} in guild {payload.guild_id} (reaction xp)")
        level_channel = guild.get_channel(LEVEL_UP_CHANNEL_ID)
        if level_channel and isinstance(level_channel, discord.TextChannel):
            # Build checkrep-style level-up embed with tier info
            rep_points = _get_rep(payload.guild_id, message.author.id)
            tier = _get_level(rep_points)
            tier_emoji = TIER_EMOJIS.get(tier, "")
            tier_color = TIER_COLORS.get(tier, 0x5865F2)
            next_tier_info = _get_next_tier(tier)
            current_threshold = _get_current_tier_threshold(tier)

            next_level_xp = _xp_for_level(new_level + 1)
            current_level_xp = _xp_for_level(new_level)
            xp_bar = _make_progress_bar(new_xp, current_level_xp, next_level_xp)

            if next_tier_info:
                next_name, next_thresh = next_tier_info
                next_emoji = TIER_EMOJIS.get(next_name, "")
                rep_bar = _make_progress_bar(rep_points, current_threshold, next_thresh)
                progress_text = (
                    f"**Progress to Tier {next_name}** {next_emoji}\n"
                    f"`{rep_bar}` **{rep_points}**/**{next_thresh}** rep"
                )
            else:
                rep_bar = _make_progress_bar(1, 0, 1)
                progress_text = f"**Max Tier Reached!** \U0001f3c6\n`{rep_bar}`"

            embed = discord.Embed(
                title=f"{tier_emoji} {message.author.display_name} leveled up!",
                color=tier_color,
            )
            embed.set_thumbnail(url=message.author.display_avatar.url)
            embed.description = (
                f"{message.author.mention} reached **Level {new_level}**!\n\n"
                f"{progress_text}\n\n"
                f"**XP Progress to Level {new_level + 1}**\n"
                f"`{xp_bar}` **{new_xp}**/**{next_level_xp}** XP"
            )
            embed.add_field(name="Reputation", value=f"**{rep_points}** rep", inline=True)
            embed.add_field(name="Tier", value=f"**{tier}**", inline=True)
            embed.add_field(name="Level", value=f"**{new_level}**", inline=True)
            await level_channel.send(embed=embed)


@bot.event
async def on_invite_create(invite: discord.Invite) -> None:
    if invite.guild:
        await _cache_invites(invite.guild)  # type: ignore[arg-type]


@bot.event
async def on_invite_delete(invite: discord.Invite) -> None:
    if invite.guild:
        await _cache_invites(invite.guild)  # type: ignore[arg-type]


@bot.event
async def on_member_join(member: discord.Member) -> None:
    guild = member.guild

    # ── Persistent dedup (survives bot restarts / Discord reconnects) ──────────
    # Discord sometimes replays gateway events after a reconnect.  We write a
    # timestamp to SQLite the first time we process a join so that any replay
    # within 90 seconds is silently ignored.
    if _member_event_is_dup(guild.id, member.id, "join", ttl=90):
        print(f"[Invites] Duplicate join event for {member} — skipped.")
        return

    # ── Mod-log embed ──────────────────────────────────────────────────────────
    embed = discord.Embed(title="📥 Member Joined", color=discord.Color.green(),
                          timestamp=discord.utils.utcnow())
    embed.add_field(name="Member", value=f"{member.mention} (`{member}`)", inline=True)
    embed.add_field(name="Account created",
                    value=f"<t:{int(member.created_at.timestamp())}:R>", inline=True)
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.set_footer(text=f"User ID: {member.id} • Total members: {guild.member_count}")
    await _send_mod_log(guild, embed)

    # ── Welcome message ────────────────────────────────────────────────────────
    await _send_welcome(member)

    # ── Invite tracking (serialised per guild to avoid races) ─────────────────
    if guild.id not in _invite_process_locks:
        _invite_process_locks[guild.id] = asyncio.Lock()

    async with _invite_process_locks[guild.id]:
        old_cache      = _invite_cache.get(guild.id, {})
        old_vanity     = _vanity_invite_uses.get(guild.id, 0)

        try:
            current_invites = await guild.invites()
        except discord.Forbidden:
            return

        # Refresh cache for the NEXT join before we do anything else
        _invite_cache[guild.id] = {inv.code: inv.uses or 0 for inv in current_invites}

        try:
            vanity = await guild.vanity_invite()
            new_vanity = vanity.uses or 0 if vanity else 0
        except (discord.Forbidden, discord.HTTPException):
            new_vanity = old_vanity
        _vanity_invite_uses[guild.id] = new_vanity

        log_ch = guild.get_channel(INVITE_LOG_CHANNEL_ID)

        # Find which regular invite was just used
        for inv in current_invites:
            if (inv.uses or 0) > old_cache.get(inv.code, 0) and inv.inviter:
                _inviter_store(guild.id, member.id, inv.inviter.id)
                total = _invite_db_add(guild.id, inv.inviter.id, 1)
                print(f"[Invites] {member} joined via {inv.inviter}'s invite "
                      f"(code: {inv.code}). Inviter now has {total} invite(s).")
                if isinstance(log_ch, discord.TextChannel):
                    try:
                        await log_ch.send(
                            f"{member.mention} has been invited by "
                            f"{inv.inviter.mention} and they now have "
                            f"{total} invite{'s' if total != 1 else ''}.",
                            allowed_mentions=discord.AllowedMentions.none(),
                        )
                    except Exception:
                        pass
                return

        # Vanity URL join
        if new_vanity > old_vanity:
            print(f"[Invites] {member} joined via the server vanity URL.")
            if isinstance(log_ch, discord.TextChannel):
                try:
                    await log_ch.send(
                        f"{member.mention} joined via the server's vanity URL.",
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                except Exception:
                    pass
            return

        print(f"[Invites] {member} joined but could not determine inviter.")


@bot.event
async def on_member_remove(member: discord.Member) -> None:
    guild = member.guild

    # ── Persistent dedup (survives bot restarts / Discord reconnects) ──────────
    if _member_event_is_dup(guild.id, member.id, "leave", ttl=90):
        print(f"[Invites] Duplicate leave event for {member} — skipped.")
        return

    # ── Mod-log embed ──────────────────────────────────────────────────────────
    roles = [r.mention for r in member.roles if r != guild.default_role]
    embed = discord.Embed(title="📤 Member Left", color=discord.Color.red(),
                          timestamp=discord.utils.utcnow())
    embed.add_field(name="Member", value=f"{member.mention} (`{member}`)", inline=True)
    if roles:
        embed.add_field(name="Roles", value=" ".join(roles)[:1024], inline=False)
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.set_footer(text=f"User ID: {member.id} • Total members: {guild.member_count}")
    await _send_mod_log(guild, embed)

    # ── Invite-log message ─────────────────────────────────────────────────────
    log_ch = guild.get_channel(INVITE_LOG_CHANNEL_ID)
    if not isinstance(log_ch, discord.TextChannel):
        return

    # Look up who originally invited them, then clear the record so a future
    # re-join is tracked fresh (avoids the DB guard blocking a legitimate rejoin)
    inviter_id = _inviter_get(guild.id, member.id)
    _inviter_delete(guild.id, member.id)

    if inviter_id:
        inviter = guild.get_member(inviter_id) or await bot.fetch_user(inviter_id)
        try:
            await log_ch.send(
                f"**{member.display_name}** left the server. "
                f"They were originally invited by {inviter.mention}.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception:
            pass
    else:
        try:
            await log_ch.send(
                f"**{member.display_name}** left the server.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception:
            pass


# Per-guild welcome config: guild_id -> {channel_id, title, description, image_filename, color}
WELCOME_CONFIGS: dict[int, dict] = {
    # Richie's Syndicate (second server)
    1476769778948509861: {
        "channel_id": 1481284678999605259,
        "title": "Welcome Too Richie's Syndicate",
        "image": "arc_raiders.jpg",
        "color": discord.Color.from_rgb(43, 45, 49),
        "channel_links": True,  # show rules/announce/general/trading/giveaway links
    },
    # ArcSellingServer
    1487218537796731103: {
        "channel_id": 1487218538245656687,
        "title": "Welcome Too ArcSellingServer",
        "description": (
            "Here at ArcSellingServer We do everything ArcRaiders related "
            "Make a ticket in this sever <#1488953233392144605> too purchase\n\n"
            "Shop: <#1487457404462436474>"
        ),
        "image": "arc_selling_server.png",
        "color": discord.Color.from_rgb(43, 45, 49),
        "channel_links": False,
    },
}

# Default welcome channel for any guild not in WELCOME_CONFIGS
_DEFAULT_WELCOME_CHANNEL = 1481284678999605259


async def _send_welcome(member: discord.Member) -> None:
    """Send a welcome embed to the welcome channel when a member joins."""
    guild = member.guild
    config = WELCOME_CONFIGS.get(guild.id)

    welcome_channel_id = config["channel_id"] if config else _DEFAULT_WELCOME_CHANNEL
    welcome_channel = guild.get_channel(welcome_channel_id)
    if not isinstance(welcome_channel, discord.TextChannel):
        print(f"[Welcome] Could not find welcome channel {welcome_channel_id} in guild {guild.id}")
        return

    # Build description
    if config and not config.get("channel_links", True):
        # Custom fixed description, no channel links
        desc = config.get("description", "")
    else:
        # Build channel-link description (Richie's Syndicate style)
        def _find_ch(keywords: list[str]) -> discord.TextChannel | None:
            for ch in guild.text_channels:
                for kw in keywords:
                    if kw in ch.name.lower():
                        return ch
            return None

        rules_ch    = _find_ch(["rules"])
        announce_ch = _find_ch(["announce"])
        general_ch  = guild.get_channel(1476769779397165060) or _find_ch(["general"])  # type: ignore[assignment]
        trading_ch  = _find_ch(["trading", "trade"])
        giveaway_ch = _find_ch(["giveaway"])

        def _ref(ch: discord.TextChannel | None) -> str:
            return ch.mention if ch else "—"

        desc = (
            f"Here at Richies Gaming we are everything Arc Raiders! Below are links "
            f"for the important sections of the server.\n\n"
            f"Rules: {_ref(rules_ch)}\n"
            f"Announcements: {_ref(announce_ch)}\n"
            f"General Chat: {_ref(general_ch)}\n"
            f"Trading: {_ref(trading_ch)}\n"
            f"Giveaway: {_ref(giveaway_ch)}"
        )

    title = config["title"] if config else "Welcome Too Richie's Syndicate"
    color = config["color"] if config else discord.Color.from_rgb(43, 45, 49)
    image_filename = config["image"] if config else "arc_raiders.jpg"

    embed = discord.Embed(title=title, description=desc, color=color)
    embed.set_author(name=member.display_name, icon_url=member.display_avatar.url)
    embed.set_footer(text=f"We now have {guild.member_count} Members!")

    image_path = os.path.join(os.path.dirname(__file__), image_filename)
    try:
        if os.path.exists(image_path):
            embed.set_image(url=f"attachment://{image_filename}")
            file = discord.File(image_path, filename=image_filename)
            await welcome_channel.send(content=member.mention, embed=embed, file=file)
        else:
            await welcome_channel.send(content=member.mention, embed=embed)
    except Exception as e:
        print(f"[Welcome] Failed to send welcome message: {e}")


# ---------------------------------------------------------------------------
# Mod log
# ---------------------------------------------------------------------------

async def _send_mod_log(guild: discord.Guild, embed: discord.Embed) -> None:
    channel = guild.get_channel(MOD_LOG_CHANNEL_ID)
    if isinstance(channel, discord.TextChannel):
        try:
            await channel.send(embed=embed)
        except Exception as e:
            print(f"[ModLog] Failed to send: {e}")


@bot.event
async def on_message_delete(message: discord.Message) -> None:
    if message.author.bot or message.guild is None:
        return
    # Skip sticky message deletions (bot-managed)
    if isinstance(message.channel, discord.TextChannel):
        if _sticky_data.get(message.channel.id, {}).get("bot_message_id") == message.id:
            return
    embed = discord.Embed(title="🗑️ Message Deleted", color=discord.Color.red(),
                          timestamp=discord.utils.utcnow())
    embed.add_field(name="Author", value=f"{message.author.mention} (`{message.author}`)", inline=True)
    embed.add_field(name="Channel", value=message.channel.mention, inline=True)
    if message.content:
        embed.add_field(name="Content", value=message.content[:1024], inline=False)
    embed.set_footer(text=f"User ID: {message.author.id}")
    await _send_mod_log(message.guild, embed)


@bot.event
async def on_message_edit(before: discord.Message, after: discord.Message) -> None:
    if before.author.bot or before.guild is None:
        return
    if before.content == after.content:
        return
    embed = discord.Embed(title="✏️ Message Edited", color=discord.Color.orange(),
                          timestamp=discord.utils.utcnow())
    embed.add_field(name="Author", value=f"{before.author.mention} (`{before.author}`)", inline=True)
    embed.add_field(name="Channel", value=before.channel.mention, inline=True)
    embed.add_field(name="Before", value=before.content[:1024] or "*empty*", inline=False)
    embed.add_field(name="After", value=after.content[:1024] or "*empty*", inline=False)
    embed.set_footer(text=f"User ID: {before.author.id}")
    await _send_mod_log(before.guild, embed)


@bot.event
async def on_member_ban(guild: discord.Guild, user: discord.User) -> None:
    embed = discord.Embed(title="🔨 Member Banned", color=discord.Color.dark_red(),
                          timestamp=discord.utils.utcnow())
    embed.add_field(name="User", value=f"{user.mention} (`{user}`)", inline=True)
    embed.set_thumbnail(url=user.display_avatar.url)
    embed.set_footer(text=f"User ID: {user.id}")
    try:
        async for entry in guild.audit_logs(action=discord.AuditLogAction.ban, limit=1):
            if entry.target and entry.target.id == user.id:
                if entry.user:
                    embed.add_field(name="Banned by", value=entry.user.mention, inline=True)
                if entry.reason:
                    embed.add_field(name="Reason", value=entry.reason, inline=False)
            break
    except Exception:
        pass
    await _send_mod_log(guild, embed)


@bot.event
async def on_member_unban(guild: discord.Guild, user: discord.User) -> None:
    embed = discord.Embed(title="✅ Member Unbanned", color=discord.Color.green(),
                          timestamp=discord.utils.utcnow())
    embed.add_field(name="User", value=f"{user.mention} (`{user}`)", inline=True)
    embed.set_thumbnail(url=user.display_avatar.url)
    embed.set_footer(text=f"User ID: {user.id}")
    try:
        async for entry in guild.audit_logs(action=discord.AuditLogAction.unban, limit=1):
            if entry.target and entry.target.id == user.id and entry.user:
                embed.add_field(name="Unbanned by", value=entry.user.mention, inline=True)
            break
    except Exception:
        pass
    await _send_mod_log(guild, embed)


@bot.event
async def on_member_update(before: discord.Member, after: discord.Member) -> None:
    guild = after.guild

    # Timeout added or removed
    if before.timed_out_until != after.timed_out_until:
        if after.timed_out_until is not None:
            embed = discord.Embed(title="⏳ Member Timed Out", color=discord.Color.orange(),
                                  timestamp=discord.utils.utcnow())
            embed.add_field(name="Member", value=f"{after.mention} (`{after}`)", inline=True)
            embed.add_field(name="Until", value=f"<t:{int(after.timed_out_until.timestamp())}:F>", inline=True)
            embed.set_thumbnail(url=after.display_avatar.url)
            embed.set_footer(text=f"User ID: {after.id}")
            try:
                async for entry in guild.audit_logs(action=discord.AuditLogAction.member_update, limit=1):
                    if entry.user:
                        embed.add_field(name="Timed out by", value=entry.user.mention, inline=True)
                    break
            except Exception:
                pass
        else:
            embed = discord.Embed(title="✅ Timeout Removed", color=discord.Color.green(),
                                  timestamp=discord.utils.utcnow())
            embed.add_field(name="Member", value=f"{after.mention} (`{after}`)", inline=True)
            embed.set_footer(text=f"User ID: {after.id}")
        await _send_mod_log(guild, embed)
        return

    # Role changes
    added_roles   = [r for r in after.roles if r not in before.roles]
    removed_roles = [r for r in before.roles if r not in after.roles]
    if added_roles or removed_roles:
        role_key = "roles:" + ",".join(
            sorted(str(r.id) for r in added_roles + removed_roles)
        )
        if _modlog_is_dup(guild.id, after.id, role_key):
            return
        embed = discord.Embed(title="🎭 Roles Updated", color=discord.Color.blurple(),
                              timestamp=discord.utils.utcnow())
        embed.add_field(name="Member", value=f"{after.mention} (`{after}`)", inline=False)
        if added_roles:
            embed.add_field(name="✅ Added", value=" ".join(r.mention for r in added_roles), inline=True)
        if removed_roles:
            embed.add_field(name="❌ Removed", value=" ".join(r.mention for r in removed_roles), inline=True)

        # Look up who made the change from the audit log
        try:
            async for entry in guild.audit_logs(action=discord.AuditLogAction.member_role_update, limit=5):
                if entry.target and entry.target.id == after.id:
                    embed.add_field(
                        name="👮 Changed by",
                        value=f"{entry.user.mention} (`{entry.user}`)" if entry.user else "Unknown",
                        inline=False,
                    )
                    break
        except Exception:
            pass

        embed.set_thumbnail(url=after.display_avatar.url)
        embed.set_footer(text=f"User ID: {after.id}")
        await _send_mod_log(guild, embed)


@bot.event
async def on_guild_channel_update(before: discord.abc.GuildChannel, after: discord.abc.GuildChannel) -> None:
    """Detect when a member is muted (denied send_messages) in a monitored channel."""
    if after.id not in MUTE_MONITOR_CHANNEL_IDS:
        return
    if not isinstance(after, discord.TextChannel):
        return

    guild = after.guild
    log_channel = guild.get_channel(MUTE_LOG_CHANNEL_ID)
    if not isinstance(log_channel, discord.TextChannel):
        return

    before_overwrites = before.overwrites  # type: ignore[attr-defined]
    after_overwrites  = after.overwrites   # type: ignore[attr-defined]

    # Find members/roles whose overwrites changed
    all_targets = set(before_overwrites.keys()) | set(after_overwrites.keys())
    for target in all_targets:
        old_ow = before_overwrites.get(target, discord.PermissionOverwrite())
        new_ow = after_overwrites.get(target, discord.PermissionOverwrite())

        old_send = old_ow.send_messages
        new_send = new_ow.send_messages

        # Muted = send_messages explicitly set to False (denied)
        if new_send is False and old_send is not False:
            action = "🔇 Muted in channel"
            color  = discord.Color.red()
        # Unmuted = send_messages no longer denied
        elif old_send is False and new_send is not False:
            action = "🔊 Unmuted in channel"
            color  = discord.Color.green()
        else:
            continue

        embed = discord.Embed(
            title=action,
            color=color,
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(
            name="Member",
            value=f"{target.mention} (`{target}`)" if isinstance(target, discord.Member) else target.mention,
            inline=True,
        )
        embed.add_field(name="Channel", value=after.mention, inline=True)

        # Fetch who made the change from the audit log
        try:
            audit_action = (
                discord.AuditLogAction.overwrite_create
                if target not in before_overwrites
                else discord.AuditLogAction.overwrite_update
            )
            async for entry in guild.audit_logs(action=audit_action, limit=5):
                if entry.target and entry.target.id == after.id:
                    embed.add_field(
                        name="👮 Muted by" if "Muted" in action else "👮 Unmuted by",
                        value=f"{entry.user.mention} (`{entry.user}`)" if entry.user else "Unknown",
                        inline=False,
                    )
                    break
        except Exception:
            pass

        if isinstance(target, discord.Member):
            embed.set_thumbnail(url=target.display_avatar.url)
        embed.set_footer(text=f"Channel ID: {after.id}")

        await log_channel.send(embed=embed)


# ---------------------------------------------------------------------------
# Arc Raiders Trade Listings
# ---------------------------------------------------------------------------

import string as _string

_RARITY_CFG: dict[str, tuple[str, int]] = {
    "Common":    ("⬜", 0xAAAAAA),
    "Uncommon":  ("🟩", 0x4CAF50),
    "Rare":      ("🟦", 0x2196F3),
    "Epic":      ("🟪", 0x9C27B0),
    "Legendary": ("🟧", 0xFF9800),
}

_TRADE_BUMP_COOLDOWN = 3600  # 1 hour between bumps


def _trade_db_setup() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS trade_listings (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id        INTEGER NOT NULL,
                channel_id      INTEGER NOT NULL,
                message_id      INTEGER NOT NULL,
                owner_id        INTEGER NOT NULL,
                offering_item   TEXT    NOT NULL,
                offering_rarity TEXT    NOT NULL,
                offering_qty    INTEGER NOT NULL DEFAULT 1,
                offering_price  REAL    NOT NULL,
                looking_item    TEXT    NOT NULL,
                looking_rarity  TEXT    NOT NULL,
                looking_qty     INTEGER NOT NULL DEFAULT 1,
                looking_price   REAL    NOT NULL,
                image_url       TEXT,
                ref_code        TEXT    NOT NULL,
                created_at      INTEGER NOT NULL,
                bumped_at       INTEGER NOT NULL,
                active          INTEGER NOT NULL DEFAULT 1
            )
        """)


def _trade_db_insert(
    guild_id: int, channel_id: int, message_id: int, owner_id: int,
    offering_item: str, offering_rarity: str, offering_qty: int, offering_price: float,
    looking_item: str, looking_rarity: str, looking_qty: int, looking_price: float,
    image_url: str | None, ref_code: str, ts: int,
) -> int:
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute("""
            INSERT INTO trade_listings
            (guild_id, channel_id, message_id, owner_id,
             offering_item, offering_rarity, offering_qty, offering_price,
             looking_item,  looking_rarity,  looking_qty,  looking_price,
             image_url, ref_code, created_at, bumped_at, active)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)
        """, (guild_id, channel_id, message_id, owner_id,
              offering_item, offering_rarity, offering_qty, offering_price,
              looking_item,  looking_rarity,  looking_qty,  looking_price,
              image_url, ref_code, ts, ts))
        return cur.lastrowid  # type: ignore[return-value]


def _trade_db_get(listing_id: int) -> dict | None:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT * FROM trade_listings WHERE id=?", (listing_id,)
        ).fetchone()
    if not row:
        return None
    cols = ["id", "guild_id", "channel_id", "message_id", "owner_id",
            "offering_item", "offering_rarity", "offering_qty", "offering_price",
            "looking_item",  "looking_rarity",  "looking_qty",  "looking_price",
            "image_url", "ref_code", "created_at", "bumped_at", "active"]
    return dict(zip(cols, row))


def _trade_db_bump(listing_id: int, new_message_id: int, ts: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE trade_listings SET message_id=?, bumped_at=? WHERE id=?",
            (new_message_id, ts, listing_id),
        )


def _trade_db_deactivate(listing_id: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("UPDATE trade_listings SET active=0 WHERE id=?", (listing_id,))


def _trade_ref_code() -> str:
    return "".join(random.choices(_string.ascii_uppercase + _string.digits, k=8))


def _fmt_price(v: float) -> str:
    """Format a ¢ currency value — no decimals for whole numbers, 2 d.p. otherwise."""
    if v == int(v):
        return f"¢{int(v):,}"
    return f"¢{v:,.2f}"


def _trade_make_embed(listing: dict, member: discord.Member | discord.User) -> discord.Embed:
    off_emoji, off_color = _RARITY_CFG.get(listing["offering_rarity"], ("⬜", 0xAAAAAA))

    embed = discord.Embed(color=off_color, timestamp=discord.utils.utcnow())
    embed.set_author(
        name=f"{member.display_name}  ·  Trade Listing",
        icon_url=member.display_avatar.url,
    )

    off_qty  = listing["offering_qty"]
    off_name = f"{off_qty}x {listing['offering_item']}" if off_qty > 1 else listing["offering_item"]
    embed.add_field(
        name="💰  Offering",
        value=f"**{off_name}**\n{off_emoji} {listing['offering_rarity']}  ·  {_fmt_price(listing['offering_price'])}",
        inline=False,
    )
    embed.add_field(name="\u200b", value="\u200b", inline=False)

    wants_item = listing.get("looking_item", "")
    if wants_item and wants_item != "Open Offer":
        wants_qty  = listing["looking_qty"]
        wants_name = f"{wants_qty}x {wants_item}" if wants_qty > 1 else wants_item
        embed.add_field(
            name="🔍  Wants in Return",
            value=f"**{wants_name}**",
            inline=False,
        )
    else:
        embed.add_field(
            name="🔓  Open Offer",
            value="*Will consider any fair trade — DM to negotiate.*",
            inline=False,
        )

    # Full-width image: user's attached photo takes priority, otherwise use the item image
    if listing.get("image_url"):
        embed.set_image(url=listing["image_url"])
    else:
        thumb = _get_item_thumbnail(listing["offering_item"])
        if thumb:
            embed.set_image(url=thumb)

    embed.set_footer(text=f"ArcSellingServer  ·  {listing['ref_code']}")
    return embed


# --- Persistent dynamic buttons ---

class _TradeContactBtn(discord.ui.DynamicItem[discord.ui.Button], template=r"trade_contact:(?P<id>[0-9]+)"):
    def __init__(self, listing_id: int) -> None:
        super().__init__(discord.ui.Button(
            label="Contact Trader", emoji="💬",
            style=discord.ButtonStyle.primary,
            custom_id=f"trade_contact:{listing_id}",
        ))
        self.listing_id = listing_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match) -> "_TradeContactBtn":  # type: ignore[override]
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        listing = _trade_db_get(self.listing_id)
        if not listing or not listing["active"]:
            await interaction.response.send_message("This listing is no longer active.", ephemeral=True)
            return
        if interaction.user.id == listing["owner_id"]:
            await interaction.response.send_message("That's your own listing!", ephemeral=True)
            return
        guild = interaction.guild
        owner = guild.get_member(listing["owner_id"]) if guild else None
        owner_ref = owner.mention if owner else f"<@{listing['owner_id']}>"
        await interaction.response.send_message(
            f"📨 To trade, DM or mention {owner_ref} and reference code **{listing['ref_code']}**.",
            ephemeral=True,
        )


class _TradeInfoBtn(discord.ui.DynamicItem[discord.ui.Button], template=r"trade_info:(?P<id>[0-9]+)"):
    def __init__(self, listing_id: int) -> None:
        super().__init__(discord.ui.Button(
            label="Item Info", emoji="ℹ️",
            style=discord.ButtonStyle.secondary,
            custom_id=f"trade_info:{listing_id}",
        ))
        self.listing_id = listing_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match) -> "_TradeInfoBtn":  # type: ignore[override]
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        listing = _trade_db_get(self.listing_id)
        if not listing:
            await interaction.response.send_message("Listing not found.", ephemeral=True)
            return
        off_emoji, _ = _RARITY_CFG.get(listing["offering_rarity"], ("⬜", 0))
        off_qty      = listing["offering_qty"]
        off_name     = f"{off_qty}x {listing['offering_item']}" if off_qty > 1 else listing["offering_item"]

        wants_item = listing.get("looking_item", "")
        if wants_item and wants_item != "Open Offer":
            wants_qty  = listing["looking_qty"]
            wants_str  = f"{wants_qty}x {wants_item}" if wants_qty > 1 else wants_item
            wants_line = f"**🔍 Wants in Return:** {wants_str}"
        else:
            wants_line = "**🔓 Wants in Return:** Open Offer — any fair trade considered"

        lines = [
            f"**💰 Offering:** {off_emoji} {off_name} ({listing['offering_rarity']}) — {_fmt_price(listing['offering_price'])}",
            wants_line,
            f"**📋 Reference:** `{listing['ref_code']}`",
            f"**📅 Posted:** <t:{listing['created_at']}:R>",
            f"**🔄 Last Bumped:** <t:{listing['bumped_at']}:R>",
        ]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)


class _TradeBumpBtn(discord.ui.DynamicItem[discord.ui.Button], template=r"trade_bump:(?P<id>[0-9]+)"):
    def __init__(self, listing_id: int) -> None:
        super().__init__(discord.ui.Button(
            label="Bump", emoji="⬆️",
            style=discord.ButtonStyle.success,
            custom_id=f"trade_bump:{listing_id}",
        ))
        self.listing_id = listing_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match) -> "_TradeBumpBtn":  # type: ignore[override]
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        listing = _trade_db_get(self.listing_id)
        if not listing or not listing["active"]:
            await interaction.response.send_message("This listing is no longer active.", ephemeral=True)
            return
        if interaction.user.id != listing["owner_id"] and not _has_mod_role(interaction.user):  # type: ignore[arg-type]
            await interaction.response.send_message("Only the listing owner can bump it.", ephemeral=True)
            return
        now = int(discord.utils.utcnow().timestamp())
        elapsed = now - listing["bumped_at"]
        if elapsed < _TRADE_BUMP_COOLDOWN:
            mins = (_TRADE_BUMP_COOLDOWN - elapsed) // 60
            await interaction.response.send_message(
                f"⏳ You can bump again in **{mins} minute(s)**.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        channel = interaction.channel
        try:
            old_msg = await channel.fetch_message(listing["message_id"])  # type: ignore[union-attr]
            await old_msg.delete()
        except Exception:
            pass
        guild = interaction.guild
        member = guild.get_member(listing["owner_id"]) if guild else interaction.user
        embed = _trade_make_embed(listing, member or interaction.user)  # type: ignore[arg-type]
        new_view = _TradeListingView(self.listing_id)
        new_msg = await channel.send(embed=embed, view=new_view)  # type: ignore[union-attr]
        _trade_db_bump(self.listing_id, new_msg.id, now)
        await interaction.followup.send("✅ Listing bumped!", ephemeral=True)


class _TradeDeleteBtn(discord.ui.DynamicItem[discord.ui.Button], template=r"trade_delete:(?P<id>[0-9]+)"):
    def __init__(self, listing_id: int) -> None:
        super().__init__(discord.ui.Button(
            label="Delete", emoji="🗑️",
            style=discord.ButtonStyle.danger,
            custom_id=f"trade_delete:{listing_id}",
        ))
        self.listing_id = listing_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match) -> "_TradeDeleteBtn":  # type: ignore[override]
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        listing = _trade_db_get(self.listing_id)
        if not listing:
            await interaction.response.send_message("Listing not found.", ephemeral=True)
            return
        if interaction.user.id != listing["owner_id"] and not _has_mod_role(interaction.user):  # type: ignore[arg-type]
            await interaction.response.send_message(
                "Only the listing owner or a moderator can delete this.", ephemeral=True
            )
            return
        _trade_db_deactivate(self.listing_id)
        try:
            await interaction.message.delete()  # type: ignore[union-attr]
        except Exception:
            pass
        await interaction.response.send_message("✅ Trade listing deleted.", ephemeral=True)


def _TradeListingView(listing_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(_TradeContactBtn(listing_id))
    view.add_item(_TradeInfoBtn(listing_id))
    view.add_item(_TradeBumpBtn(listing_id))
    view.add_item(_TradeDeleteBtn(listing_id))
    return view


# ── Arc Raiders item list for autocomplete ──────────────────────────────────
_ARC_ITEMS: list[str] = [
    # ── Weapons ──
    "Anvil", "Aphelion", "Bettina", "Bobcat", "Burletta",
    "Equalizer", "Ferro", "Hullcracker", "Il Cinghiale", "Il Toro",
    "Jupiter", "Kettle", "Osprey", "Rattler", "Renegade",
    "Stitcher", "Tempest", "Torrente", "Umbra", "Venator", "Vulcano",
    # ── Weapon Blueprints ──
    "Anvil Blueprint", "Aphelion Blueprint", "Bettina Blueprint",
    "Bobcat Blueprint", "Burletta Blueprint", "Equalizer Blueprint",
    "Ferro Blueprint", "Hullcracker Blueprint", "Il Cinghiale Blueprint",
    "Il Toro Blueprint", "Jupiter Blueprint", "Kettle Blueprint",
    "Osprey Blueprint", "Rattler Blueprint", "Renegade Blueprint",
    "Stitcher Blueprint", "Tempest Blueprint", "Torrente Blueprint",
    "Umbra Blueprint", "Venator Blueprint", "Vulcano Blueprint",
    # ── Weapon Mods / Converters ──
    "Kinetic Converter", "Voltage Converter", "Thermal Converter",
    "Optical Sight", "Red Dot Sight", "Holographic Sight",
    "Extended Magazine", "Drum Magazine", "Suppressor",
    "Foregrip", "Vertical Grip", "Angled Grip",
    "Laser Sight", "Flashlight",
    # ── Common Crafting Materials ──
    "Battery", "Chemicals", "Durable Cloth", "Duct Tape", "Electrical Components",
    "Fabric", "Metal Parts", "Oil", "Plastic Parts", "Rubber Parts",
    "Sensors", "Steel Spring", "Wires",
    # ── ARC Parts ──
    "ARC Alloy", "ARC Circuitry", "ARC Flex Rubber", "ARC Motion Core",
    "ARC Performance Steel", "ARC Synthetic Resin", "ARC Thermo Lining",
    "Bastion Cell", "Bombardier Cell", "Hornet Driver",
    "Leaper Pulse Unit", "Rocketeer Driver", "Sentinel Firing Core",
    "Snitch Scanner", "Spotter Relay", "Surveyor Vault", "Wasp Driver",
    # ── Rare / Endgame Materials ──
    "Advanced Electrical Components", "Comet Igniter", "Exodus Modules",
    "Firefly Burner", "Magnetic Accelerator",
    "Matriarch Reactor", "Queen Reactor",
    # ── Consumables ──
    "Antiseptic", "Bandage", "Medkit", "Sterilized Bandage", "Syringe",
    # ── Ammo ──
    "Energy Clip", "Heavy Ammo", "Light Ammo", "Medium Ammo", "Shotgun Ammo",
    # ── Armour / Gear ──
    "Helmet", "Chest Armour", "Backpack", "Shield",
    # ── Other ──
    "Augment", "Free Loadout Augment",
]
_ARC_ITEMS_SORTED: list[str] = sorted(_ARC_ITEMS, key=str.casefold)


def _arc_autocomplete(current: str) -> list[app_commands.Choice[str]]:
    """Return up to 25 Arc Raiders items matching the user's input."""
    low = current.casefold()
    matches = [i for i in _ARC_ITEMS_SORTED if low in i.casefold()]
    if not matches and current:
        matches = _ARC_ITEMS_SORTED[:25]
    return [app_commands.Choice(name=i, value=i) for i in matches[:25]]


# ── Item thumbnail images ────────────────────────────────────────────────────
# Primary: Fandom CDN (static.wikia.nocookie.net) — reliably rendered by Discord
# Fallback: arcraiders.wiki or arcraiderscheatsheet.org for gaps
_FD = "https://static.wikia.nocookie.net/arc-raiders/images"
_W  = "https://arcraiders.wiki/w/images"
_CS = "https://arcraiderscheatsheet.org/items"

_ITEM_THUMBNAILS: dict[str, str] = {
    # All URLs verified via the Fandom MediaWiki API — only _FD (static.wikia.nocookie.net) used
    # ── Weapons ──
    "Anvil":       f"{_FD}/4/49/Anvil_Inspect2.png",
    "Aphelion":    f"{_FD}/e/e6/Aphelion_Inspect.png",
    "Bettina":     f"{_FD}/9/9e/Bettina_Inspect.png",
    "Bobcat":      f"{_FD}/9/98/Bobcat_Inspect.png",
    "Burletta":    f"{_FD}/0/03/Burletta_Inspect.png",
    "Equalizer":   f"{_FD}/6/61/Equalizer_Inspect.png",
    "Ferro":       f"{_FD}/4/4a/Ferro_Inspect.png",
    "Hullcracker": f"{_FD}/5/54/Hullcracker_Inspect.png",
    "Jupiter":     f"{_FD}/f/f6/Jupiter_Inspecrt.png",
    "Kettle":      f"{_FD}/0/03/Kettle_Inspect.png",
    "Osprey":      f"{_FD}/2/2b/Osprey_Inspect.png",
    "Rattler":     f"{_FD}/f/f9/Rattler_Inspect.png",
    "Renegade":    f"{_FD}/a/a2/Renegade_Inspect.png",
    "Stitcher":    f"{_FD}/1/1b/Stitcher_Inspect.png",
    "Tempest":     f"{_FD}/a/a9/Tempest_Inspect.png",
    "Torrente":    f"{_FD}/e/ee/Torrente_Inspect.png",
    "Venator":     f"{_FD}/3/31/Venator_Inspect.png",
    "Vulcano":     f"{_FD}/5/50/Vulcano_Inspect.png",
    # ── Weapon Mods / Converters ──
    "Kinetic Converter": f"{_FD}/7/71/Kinetic_Converter.png",
    "Voltage Converter": f"{_FD}/a/ab/Voltage_Converter_Inspect.png",
    # ── Ammo ──
    "Light Ammo":   f"{_FD}/2/22/Light_Ammo.png",
    "Medium Ammo":  f"{_FD}/d/d3/Medium_Ammo.png",
    "Heavy Ammo":   f"{_FD}/6/6f/Heavy_Ammo.png",
    "Shotgun Ammo": f"{_FD}/6/61/Shotgun_Ammo.png",
    # ── Rare / Endgame Materials ──
    "Matriarch Reactor":              f"{_FD}/e/e3/Matriarch_Reactor_Inspect.png",
    "Queen Reactor":                  f"{_FD}/6/6b/Queen_Reactor.png",
    "Exodus Modules":                 f"{_FD}/e/e8/Exodus_Modules_Inspect.png",
    "Magnetic Accelerator":           f"{_FD}/9/90/Magnetic_Accelerator_Inspect.png",
    "Advanced Electrical Components": f"{_FD}/9/9b/Advanced_Electrical_Components.png",
    # ── Common Materials ──
    "Battery":               f"{_FD}/a/a4/Battery_Inspect.png",
    "Chemicals":             f"{_FD}/5/54/Chemicals_Inspect.png",
    "Durable Cloth":         f"{_FD}/e/e2/Durable_Cloth_Inspect.png",
    "Duct Tape":             f"{_FD}/e/e6/Duct_Tape_Inspect.png",
    "Electrical Components": f"{_FD}/8/84/Electrical_Components_Inspect.png",
    "Fabric":                f"{_FD}/2/2d/Fabric_Inspect.png",
    "Metal Parts":           f"{_FD}/a/a1/Metal_Parts_Inspect.png",
    "Oil":                   f"{_FD}/5/55/Oil_Inspect.png",
    "Plastic Parts":         f"{_FD}/9/9f/Plastic_Parts_Inspect.png",
    "Rubber Parts":          f"{_FD}/5/5f/Rubber_Parts_Inspect.png",
    "Sensors":               f"{_FD}/4/44/Sensors_Inspect.png",
    "Steel Spring":          f"{_FD}/0/06/Steel_Spring_Inspect.png",
    "Wires":                 f"{_FD}/a/ad/Wires_Inspect.png",
    # ── ARC Parts ──
    "ARC Alloy":             f"{_FD}/6/6e/ARC_Alloy_Inspect.png",
    "ARC Circuitry":         f"{_FD}/a/a2/ARC_Circuitry_Inspect.png",
    "ARC Flex Rubber":       f"{_FD}/2/2d/ARC_Flex_Rubber_Inspect.png",
    "ARC Motion Core":       f"{_FD}/4/43/ARC_Motion_Core_Inspect.png",
    "ARC Performance Steel": f"{_FD}/6/62/ARC_Performance_Steel_Inspect.png",
    "ARC Synthetic Resin":   f"{_FD}/0/01/ARC_Synthethic_Resin_Inspect.png",
    "ARC Thermo Lining":     f"{_FD}/e/eb/ARC_Thermo_Lining_Inspect.png",
    "Bastion Cell":          f"{_FD}/6/61/Bastion_Cell_Inspect.png",
    "Bombardier Cell":       f"{_FD}/4/40/Bombardier_Cell_Inspect.png",
    "Hornet Driver":         f"{_FD}/b/bb/Hornet_Driver.png",
    "Leaper Pulse Unit":     f"{_FD}/a/a0/Leaper_Pulse_Unit.png",
    "Rocketeer Driver":      f"{_FD}/e/ef/Rocketeer_Driver_Inspect.png",
    "Sentinel Firing Core":  f"{_FD}/6/63/Sentinel-part_%281%29.png",
    "Snitch Scanner":        f"{_FD}/0/07/SnitchScannerPNG.png",
    "Spotter Relay":         f"{_FD}/a/a8/Spotter_Relay_Inspect.png",
    "Surveyor Vault":        f"{_FD}/a/a9/Surveyor_Vault.png",
    "Wasp Driver":           f"{_FD}/f/fc/Wasp_Driver_Inspect.png",
    # ── Consumables ──
    "Antiseptic": f"{_FD}/6/68/Antiseptic_Inspect.png",
    "Bandage":    f"{_FD}/0/0c/Bandage.png",
    "Syringe":    f"{_FD}/1/17/Syringe.png",
}


def _get_item_thumbnail(item_name: str) -> str | None:
    """Return an image URL for a known Arc Raiders item, or None."""
    return _ITEM_THUMBNAILS.get(item_name)


_RARITY_CHOICES = [
    app_commands.Choice(name="Common",    value="Common"),
    app_commands.Choice(name="Uncommon",  value="Uncommon"),
    app_commands.Choice(name="Rare",      value="Rare"),
    app_commands.Choice(name="Epic",      value="Epic"),
    app_commands.Choice(name="Legendary", value="Legendary"),
]

# Default rarity for every known item — used when the user doesn't pick one
_ITEM_DEFAULT_RARITY: dict[str, str] = {
    # ── Weapons ──
    "Rattler": "Common", "Kettle": "Common", "Stitcher": "Common",
    "Ferro": "Uncommon", "Anvil": "Uncommon", "Burletta": "Uncommon",
    "Bettina": "Rare", "Bobcat": "Rare", "Osprey": "Rare",
    "Tempest": "Rare", "Renegade": "Rare", "Vulcano": "Rare", "Il Cinghiale": "Rare",
    "Jupiter": "Epic", "Venator": "Epic", "Torrente": "Epic",
    "Hullcracker": "Epic", "Equalizer": "Epic", "Umbra": "Epic", "Aphelion": "Epic",
    "Il Toro": "Legendary",
    # ── Weapon Blueprints ──
    "Rattler Blueprint": "Common", "Kettle Blueprint": "Common", "Stitcher Blueprint": "Common",
    "Ferro Blueprint": "Uncommon", "Anvil Blueprint": "Uncommon", "Burletta Blueprint": "Uncommon",
    "Bettina Blueprint": "Rare", "Bobcat Blueprint": "Rare", "Osprey Blueprint": "Rare",
    "Tempest Blueprint": "Rare", "Renegade Blueprint": "Rare",
    "Vulcano Blueprint": "Rare", "Il Cinghiale Blueprint": "Rare",
    "Jupiter Blueprint": "Epic", "Venator Blueprint": "Epic", "Torrente Blueprint": "Epic",
    "Hullcracker Blueprint": "Epic", "Equalizer Blueprint": "Epic",
    "Umbra Blueprint": "Epic", "Aphelion Blueprint": "Epic",
    "Il Toro Blueprint": "Legendary",
    # ── Converters ──
    "Kinetic Converter": "Legendary",
    "Voltage Converter": "Rare",
    "Thermal Converter": "Rare",
    # ── Weapon Mods / Sights ──
    "Optical Sight": "Uncommon", "Red Dot Sight": "Uncommon",
    "Holographic Sight": "Rare", "Laser Sight": "Uncommon", "Flashlight": "Common",
    "Extended Magazine": "Uncommon", "Drum Magazine": "Rare",
    "Suppressor": "Rare",
    "Foregrip": "Common", "Vertical Grip": "Common", "Angled Grip": "Uncommon",
    # ── Common Crafting Materials ──
    "Battery": "Common", "Chemicals": "Common", "Duct Tape": "Common",
    "Electrical Components": "Common", "Fabric": "Common", "Metal Parts": "Common",
    "Oil": "Common", "Plastic Parts": "Common", "Rubber Parts": "Common", "Wires": "Common",
    "Durable Cloth": "Uncommon", "Sensors": "Uncommon", "Steel Spring": "Uncommon",
    # ── ARC Parts ──
    "ARC Alloy": "Rare", "ARC Circuitry": "Rare", "ARC Flex Rubber": "Rare",
    "ARC Motion Core": "Rare", "ARC Performance Steel": "Rare",
    "ARC Synthetic Resin": "Rare", "ARC Thermo Lining": "Rare",
    "Bastion Cell": "Rare", "Bombardier Cell": "Rare",
    "Hornet Driver": "Rare", "Snitch Scanner": "Rare",
    "Surveyor Vault": "Rare", "Wasp Driver": "Rare",
    "Spotter Relay": "Uncommon",
    "Leaper Pulse Unit": "Epic", "Rocketeer Driver": "Epic", "Sentinel Firing Core": "Epic",
    # ── Rare / Endgame Materials ──
    "Advanced Electrical Components": "Rare", "Magnetic Accelerator": "Rare",
    "Comet Igniter": "Epic", "Exodus Modules": "Epic", "Firefly Burner": "Epic",
    "Matriarch Reactor": "Legendary", "Queen Reactor": "Legendary",
    # ── Consumables ──
    "Bandage": "Common", "Medkit": "Uncommon", "Sterilized Bandage": "Uncommon",
    "Antiseptic": "Rare", "Syringe": "Rare",
    # ── Ammo ──
    "Energy Clip": "Common", "Heavy Ammo": "Common",
    "Light Ammo": "Common", "Medium Ammo": "Common", "Shotgun Ammo": "Common",
    # ── Armour / Gear ──
    "Helmet": "Common", "Chest Armour": "Common", "Backpack": "Common", "Shield": "Uncommon",
    # ── Other ──
    "Augment": "Rare", "Free Loadout Augment": "Common",
}


@tree.command(name="sell", description="Post a trade listing in the trades channel")
@app_commands.guilds(discord.Object(id=1487218537796731103))
@app_commands.describe(
    offering="Item you are offering",
    offering_rarity="Rarity of your offered item (auto-detected if left blank)",
    offering_qty="Quantity you're offering (default: 1)",
    offering_price="Your asking price in ¢ credits",
    wants="The item you want in return (leave empty for open offers)",
    wants_qty="How many you want in return (default: 1)",
    image="Optional image of your offered item",
)
@app_commands.choices(offering_rarity=_RARITY_CHOICES)
async def cmd_sell(
    interaction: discord.Interaction,
    offering: str,
    offering_price: float,
    offering_rarity: str = "",
    offering_qty: int = 1,
    wants: str = "",
    wants_qty: int = 1,
    image: discord.Attachment | None = None,
) -> None:
    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild
    if not guild:
        await interaction.followup.send("Must be used in a server.", ephemeral=True)
        return

    # Auto-detect rarity from the item name if not provided
    if not offering_rarity:
        offering_rarity = _ITEM_DEFAULT_RARITY.get(offering, "Common")

    channel: discord.TextChannel | None = None
    if TRADE_CHANNEL_ID:
        ch = bot.get_channel(TRADE_CHANNEL_ID)
        if isinstance(ch, discord.TextChannel):
            channel = ch
    if channel is None:
        if isinstance(interaction.channel, discord.TextChannel):
            channel = interaction.channel
        else:
            await interaction.followup.send("Could not find a trading channel.", ephemeral=True)
            return

    image_url     = image.url if image else None
    ref_code      = _trade_ref_code()
    now           = int(discord.utils.utcnow().timestamp())
    member        = guild.get_member(interaction.user.id) or interaction.user
    wants_stored  = wants.strip() if wants.strip() else "Open Offer"

    listing_data: dict = {
        "id": 0,
        "offering_item":   offering,
        "offering_rarity": offering_rarity,
        "offering_qty":    max(1, offering_qty),
        "offering_price":  offering_price,
        "looking_item":    wants_stored,
        "looking_rarity":  "",
        "looking_qty":     max(1, wants_qty),
        "looking_price":   0,
        "image_url":       image_url,
        "ref_code":        ref_code,
        "created_at":      now,
        "bumped_at":       now,
        "active":          1,
    }

    embed     = _trade_make_embed(listing_data, member)
    temp_view = discord.ui.View(timeout=None)
    msg       = await channel.send(embed=embed, view=temp_view)

    listing_id = _trade_db_insert(
        guild.id, channel.id, msg.id, interaction.user.id,
        offering, offering_rarity, max(1, offering_qty), offering_price,
        wants_stored, "", max(1, wants_qty), 0,
        image_url, ref_code, now,
    )

    real_view = _TradeListingView(listing_id)
    await msg.edit(view=real_view)

    jump = msg.jump_url if channel != interaction.channel else ""
    await interaction.followup.send(
        f"✅ Trade listing posted! Reference: `{ref_code}`" + (f"  →  {jump}" if jump else ""),
        ephemeral=True,
    )


@cmd_sell.autocomplete("offering")
async def _sell_offering_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    return _arc_autocomplete(current)


@cmd_sell.autocomplete("wants")
async def _sell_wants_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    return _arc_autocomplete(current)


# ════════════════════════════════════════════════════════════════════════════
# AUCTION SYSTEM
# ════════════════════════════════════════════════════════════════════════════

AUCTION_CHANNEL_ID: int = 1487780838405046312


def _auction_db_setup() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS auction_listings (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id        INTEGER NOT NULL,
                channel_id      INTEGER NOT NULL,
                message_id      INTEGER,
                seller_id       INTEGER NOT NULL,
                item_name       TEXT    NOT NULL,
                starting_price  REAL    NOT NULL,
                current_price   REAL    NOT NULL,
                current_bidder  INTEGER,
                bid_increment   REAL    NOT NULL DEFAULT 1.0,
                start_time      INTEGER NOT NULL,
                end_time        INTEGER NOT NULL,
                status          TEXT    NOT NULL DEFAULT 'active',
                ref_code        TEXT    NOT NULL,
                lot_number      INTEGER NOT NULL,
                image_url       TEXT,
                created_at      INTEGER NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS auction_bids (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                auction_id  INTEGER NOT NULL,
                bidder_id   INTEGER NOT NULL,
                amount      REAL    NOT NULL,
                timestamp   INTEGER NOT NULL
            )
        """)
        conn.commit()


def _auction_next_lot(guild_id: int) -> int:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT MAX(lot_number) FROM auction_listings WHERE guild_id=?", (guild_id,)
        ).fetchone()
        return (row[0] or 0) + 1


def _auction_insert(
    guild_id: int, channel_id: int, seller_id: int, item_name: str,
    starting_price: float, bid_increment: float,
    start_time: int, end_time: int,
    ref_code: str, lot_number: int, image_url: str | None,
) -> int:
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """INSERT INTO auction_listings
               (guild_id, channel_id, seller_id, item_name, starting_price,
                current_price, bid_increment, start_time, end_time, status,
                ref_code, lot_number, image_url, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,'active',?,?,?,?)""",
            (guild_id, channel_id, seller_id, item_name, starting_price,
             starting_price, bid_increment, start_time, end_time,
             ref_code, lot_number, image_url, start_time),
        )
        conn.commit()
        return cur.lastrowid


def _auction_set_message(auction_id: int, message_id: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("UPDATE auction_listings SET message_id=? WHERE id=?", (message_id, auction_id))
        conn.commit()


def _auction_get(auction_id: int) -> dict | None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM auction_listings WHERE id=?", (auction_id,)).fetchone()
        return dict(row) if row else None


def _auction_get_active() -> list[dict]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM auction_listings WHERE status='active'").fetchall()
        return [dict(r) for r in rows]


def _auction_place_bid(auction_id: int, bidder_id: int, amount: float) -> None:
    now = int(discord.utils.utcnow().timestamp())
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE auction_listings SET current_price=?, current_bidder=? WHERE id=?",
            (amount, bidder_id, auction_id),
        )
        conn.execute(
            "INSERT INTO auction_bids (auction_id, bidder_id, amount, timestamp) VALUES (?,?,?,?)",
            (auction_id, bidder_id, amount, now),
        )
        conn.commit()


def _auction_undo_bid(auction_id: int, bidder_id: int) -> bool:
    """Remove the current highest bidder's most recent bid and revert the price."""
    with sqlite3.connect(DB_PATH) as conn:
        last = conn.execute(
            "SELECT id FROM auction_bids WHERE auction_id=? AND bidder_id=? ORDER BY id DESC LIMIT 1",
            (auction_id, bidder_id),
        ).fetchone()
        if not last:
            return False
        conn.execute("DELETE FROM auction_bids WHERE id=?", (last[0],))
        prev = conn.execute(
            "SELECT bidder_id, amount FROM auction_bids WHERE auction_id=? ORDER BY amount DESC LIMIT 1",
            (auction_id,),
        ).fetchone()
        start = conn.execute(
            "SELECT starting_price FROM auction_listings WHERE id=?", (auction_id,)
        ).fetchone()
        if prev:
            conn.execute(
                "UPDATE auction_listings SET current_price=?, current_bidder=? WHERE id=?",
                (prev[1], prev[0], auction_id),
            )
        else:
            conn.execute(
                "UPDATE auction_listings SET current_price=?, current_bidder=NULL WHERE id=?",
                (start[0], auction_id),
            )
        conn.commit()
        return True


def _auction_extend(auction_id: int, extra_seconds: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE auction_listings SET end_time=end_time+? WHERE id=?",
            (extra_seconds, auction_id),
        )
        conn.commit()


def _auction_close(auction_id: int, status: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("UPDATE auction_listings SET status=? WHERE id=?", (status, auction_id))
        conn.commit()


def _auction_make_embed(listing: dict, seller: discord.Member | discord.User) -> discord.Embed:
    rarity = _ITEM_DEFAULT_RARITY.get(listing["item_name"], "Common")
    _, colour = _RARITY_CFG.get(rarity, ("", 0x5865F2))

    now        = int(discord.utils.utcnow().timestamp())
    start_time = listing["start_time"]
    end_time   = listing["end_time"]
    status     = listing.get("status", "active")

    if status == "withdrawn":
        title_prefix = "🔴 WITHDRAWN — "
    elif status == "ended":
        title_prefix = "🏁 ENDED — "
    else:
        title_prefix = ""

    embed = discord.Embed(colour=colour, title=f"{title_prefix}{listing['item_name']}")
    embed.set_author(name=f"{seller.display_name} · Auction", icon_url=seller.display_avatar.url)
    embed.add_field(name="Scheduled Start", value=f"<t:{start_time}:F>", inline=False)
    embed.add_field(name="Scheduled End",   value=f"<t:{end_time}:F>",   inline=False)

    if status == "active" and end_time > now:
        embed.add_field(name="Expiration", value=f"<t:{end_time}:R>",     inline=False)
    elif status == "ended":
        embed.add_field(name="Expiration", value="Auction has ended",      inline=False)
    else:
        embed.add_field(name="Expiration", value="Withdrawn by seller",    inline=False)

    embed.add_field(name="Item Owner", value=f"<@{listing['seller_id']}>", inline=False)

    current_price  = listing.get("current_price",  listing["starting_price"])
    current_bidder = listing.get("current_bidder")
    if current_bidder:
        embed.add_field(
            name="Current Bid",
            value=f"¢{current_price:.2f} — <@{current_bidder}>",
            inline=False,
        )
    else:
        embed.add_field(name="Starting Bid", value=f"¢{current_price:.2f}", inline=False)

    embed.set_footer(text=f"Reference Code: {listing['ref_code']}  ·  LOT #{listing['lot_number']}")

    if listing.get("image_url"):
        embed.set_image(url=listing["image_url"])
    else:
        thumb = _get_item_thumbnail(listing["item_name"])
        if thumb:
            embed.set_image(url=thumb)

    return embed


def _auction_make_view(listing: dict) -> discord.ui.View:
    """Build a fresh view for an auction message from stored listing data."""
    return _AuctionView(listing["id"], listing["seller_id"], listing["bid_increment"])


# ── Modals ──────────────────────────────────────────────────────────────────

class _CustomBidModal(discord.ui.Modal, title="Place a Custom Bid"):
    amount = discord.ui.TextInput(
        label="Bid Amount (¢)", placeholder="e.g. 25.00", min_length=1, max_length=12
    )

    def __init__(self, auction_id: int) -> None:
        super().__init__()
        self.auction_id = auction_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            bid = float(self.amount.value.replace("¢", "").strip())
        except ValueError:
            await interaction.response.send_message("❌ Invalid amount — enter a number.", ephemeral=True)
            return
        await _auction_process_bid(interaction, self.auction_id, bid)


class _ExtendModal(discord.ui.Modal, title="Extend Auction"):
    minutes = discord.ui.TextInput(
        label="Extend by how many minutes?", placeholder="e.g. 10", min_length=1, max_length=4
    )

    def __init__(self, auction_id: int) -> None:
        super().__init__()
        self.auction_id = auction_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            mins = int(self.minutes.value.strip())
            if not (1 <= mins <= 1440):
                raise ValueError
        except ValueError:
            await interaction.response.send_message("❌ Enter a whole number 1–1440.", ephemeral=True)
            return
        _auction_extend(self.auction_id, mins * 60)
        listing = _auction_get(self.auction_id)
        if not listing:
            await interaction.response.send_message("❌ Auction not found.", ephemeral=True)
            return
        guild  = interaction.guild
        seller = (guild.get_member(listing["seller_id"]) if guild else None) or interaction.user
        embed  = _auction_make_embed(listing, seller)
        view   = _auction_make_view(listing)
        await interaction.response.edit_message(embed=embed, view=view)


# ── Bid processing helper ────────────────────────────────────────────────────

async def _auction_process_bid(
    interaction: discord.Interaction, auction_id: int, bid: float
) -> None:
    listing = _auction_get(auction_id)
    if not listing or listing["status"] != "active":
        await interaction.response.send_message("❌ This auction is no longer active.", ephemeral=True)
        return
    now = int(discord.utils.utcnow().timestamp())
    if listing["end_time"] <= now:
        await interaction.response.send_message("❌ This auction has already ended.", ephemeral=True)
        return
    if interaction.user.id == listing["seller_id"]:
        await interaction.response.send_message("❌ You cannot bid on your own auction.", ephemeral=True)
        return
    min_next = listing["current_price"] + listing["bid_increment"]
    if bid < min_next:
        await interaction.response.send_message(
            f"❌ Minimum bid is ¢{min_next:.2f}.", ephemeral=True
        )
        return
    _auction_place_bid(auction_id, interaction.user.id, bid)
    listing = _auction_get(auction_id)
    guild   = interaction.guild
    seller  = (guild.get_member(listing["seller_id"]) if guild else None) or interaction.user
    embed   = _auction_make_embed(listing, seller)
    view    = _auction_make_view(listing)
    await interaction.response.edit_message(embed=embed, view=view)
    await interaction.followup.send(f"✅ Bid of ¢{bid:.2f} placed!", ephemeral=True)


# ── Persistent View ──────────────────────────────────────────────────────────

class _AuctionWithdrawBtn(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"auc_withdraw:(?P<id>\d+)",
):
    def __init__(self, auction_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="Withdraw",
                style=discord.ButtonStyle.danger,
                custom_id=f"auc_withdraw:{auction_id}",
                row=0,
            )
        )
        self.auction_id = auction_id

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction,
        item: discord.ui.Button, match: re.Match[str],
    ) -> "_AuctionWithdrawBtn":
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        listing = _auction_get(self.auction_id)
        if not listing:
            await interaction.response.send_message("Auction not found.", ephemeral=True); return
        if interaction.user.id != listing["seller_id"]:
            await interaction.response.send_message("❌ Only the seller can withdraw.", ephemeral=True); return
        if listing["status"] != "active":
            await interaction.response.send_message("❌ Auction is not active.", ephemeral=True); return
        _auction_close(self.auction_id, "withdrawn")
        listing = _auction_get(self.auction_id)
        guild   = interaction.guild
        seller  = (guild.get_member(listing["seller_id"]) if guild else None) or interaction.user
        embed   = _auction_make_embed(listing, seller)
        view    = _auction_make_view(listing)
        for child in view.children:
            child.disabled = True  # type: ignore[attr-defined]
        await interaction.response.edit_message(embed=embed, view=view)


class _AuctionExtendBtn(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"auc_extend:(?P<id>\d+)",
):
    def __init__(self, auction_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="Extend",
                style=discord.ButtonStyle.primary,
                custom_id=f"auc_extend:{auction_id}",
                row=0,
            )
        )
        self.auction_id = auction_id

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction,
        item: discord.ui.Button, match: re.Match[str],
    ) -> "_AuctionExtendBtn":
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        listing = _auction_get(self.auction_id)
        if not listing:
            await interaction.response.send_message("Auction not found.", ephemeral=True); return
        if interaction.user.id != listing["seller_id"]:
            await interaction.response.send_message("❌ Only the seller can extend.", ephemeral=True); return
        if listing["status"] != "active":
            await interaction.response.send_message("❌ Auction is not active.", ephemeral=True); return
        await interaction.response.send_modal(_ExtendModal(self.auction_id))


class _AuctionUndoBtn(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"auc_undo:(?P<id>\d+)",
):
    def __init__(self, auction_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="Undo Bid",
                style=discord.ButtonStyle.danger,
                custom_id=f"auc_undo:{auction_id}",
                row=1,
            )
        )
        self.auction_id = auction_id

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction,
        item: discord.ui.Button, match: re.Match[str],
    ) -> "_AuctionUndoBtn":
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        listing = _auction_get(self.auction_id)
        if not listing or listing["status"] != "active":
            await interaction.response.send_message("❌ Auction not active.", ephemeral=True); return
        if listing["current_bidder"] != interaction.user.id:
            await interaction.response.send_message("❌ You are not the current highest bidder.", ephemeral=True); return
        if not _auction_undo_bid(self.auction_id, interaction.user.id):
            await interaction.response.send_message("❌ No bid to undo.", ephemeral=True); return
        listing = _auction_get(self.auction_id)
        guild   = interaction.guild
        seller  = (guild.get_member(listing["seller_id"]) if guild else None) or interaction.user
        embed   = _auction_make_embed(listing, seller)
        view    = _auction_make_view(listing)
        await interaction.response.edit_message(embed=embed, view=view)
        await interaction.followup.send("✅ Your bid has been undone.", ephemeral=True)


class _AuctionMinBidBtn(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"auc_minbid:(?P<id>\d+)",
):
    def __init__(self, auction_id: int, bid_increment: float) -> None:
        super().__init__(
            discord.ui.Button(
                label=f"Min Bid [ (+) ¢{bid_increment:.2f} ]",
                style=discord.ButtonStyle.primary,
                custom_id=f"auc_minbid:{auction_id}",
                row=1,
            )
        )
        self.auction_id    = auction_id
        self.bid_increment = bid_increment

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction,
        item: discord.ui.Button, match: re.Match[str],
    ) -> "_AuctionMinBidBtn":
        listing = _auction_get(int(match["id"]))
        inc = listing["bid_increment"] if listing else 1.0
        return cls(int(match["id"]), inc)

    async def callback(self, interaction: discord.Interaction) -> None:
        listing  = _auction_get(self.auction_id)
        if not listing:
            await interaction.response.send_message("Auction not found.", ephemeral=True); return
        min_next = listing["current_price"] + listing["bid_increment"]
        await _auction_process_bid(interaction, self.auction_id, min_next)


class _AuctionCustomBidBtn(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"auc_custom:(?P<id>\d+)",
):
    def __init__(self, auction_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="Custom Bid",
                style=discord.ButtonStyle.success,
                custom_id=f"auc_custom:{auction_id}",
                row=2,
            )
        )
        self.auction_id = auction_id

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction,
        item: discord.ui.Button, match: re.Match[str],
    ) -> "_AuctionCustomBidBtn":
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        listing = _auction_get(self.auction_id)
        if not listing or listing["status"] != "active":
            await interaction.response.send_message("❌ Auction not active.", ephemeral=True); return
        await interaction.response.send_modal(_CustomBidModal(self.auction_id))


def _AuctionView(auction_id: int, seller_id: int, bid_increment: float) -> discord.ui.View:
    """Build a view containing all 5 auction buttons."""
    view = discord.ui.View(timeout=None)
    view.add_item(_AuctionWithdrawBtn(auction_id))
    view.add_item(_AuctionExtendBtn(auction_id))
    view.add_item(_AuctionUndoBtn(auction_id))
    view.add_item(_AuctionMinBidBtn(auction_id, bid_increment))
    view.add_item(_AuctionCustomBidBtn(auction_id))
    return view


# ── Auto-end background task ─────────────────────────────────────────────────

async def _auction_monitor_loop() -> None:
    await bot.wait_until_ready()
    while not bot.is_closed():
        await asyncio.sleep(30)
        try:
            now      = int(discord.utils.utcnow().timestamp())
            actives  = _auction_get_active()
            for listing in actives:
                if listing["end_time"] > now:
                    continue
                # Close it
                _auction_close(listing["id"], "ended")
                listing = _auction_get(listing["id"])
                ch      = bot.get_channel(listing["channel_id"])
                if not isinstance(ch, discord.TextChannel):
                    continue
                try:
                    msg = await ch.fetch_message(listing["message_id"])
                except Exception:
                    continue
                guild  = ch.guild
                seller = guild.get_member(listing["seller_id"])
                if seller is None:
                    try:
                        seller = await guild.fetch_member(listing["seller_id"])
                    except Exception:
                        seller = bot.get_user(listing["seller_id"]) or msg.author
                embed = _auction_make_embed(listing, seller)
                # Disable all buttons on ended auction
                ended_view = discord.ui.View(timeout=None)
                for btn_cls_instance in [
                    _AuctionWithdrawBtn(listing["id"]),
                    _AuctionExtendBtn(listing["id"]),
                    _AuctionUndoBtn(listing["id"]),
                    _AuctionMinBidBtn(listing["id"], listing["bid_increment"]),
                    _AuctionCustomBidBtn(listing["id"]),
                ]:
                    btn_cls_instance.item.disabled = True
                    ended_view.add_item(btn_cls_instance)
                await msg.edit(embed=embed, view=ended_view)
                # Announce winner
                winner_id = listing.get("current_bidder")
                if winner_id:
                    winner_price = listing["current_price"]
                    await ch.send(
                        f"🏁 Auction ended! **{listing['item_name']}** (LOT #{listing['lot_number']}) "
                        f"won by <@{winner_id}> for **¢{winner_price:.2f}**. "
                        f"Contact <@{listing['seller_id']}> to complete the trade.",
                        allowed_mentions=discord.AllowedMentions(users=True),
                    )
                else:
                    await ch.send(
                        f"🏁 Auction ended with no bids — **{listing['item_name']}** "
                        f"(LOT #{listing['lot_number']}) has been returned to "
                        f"<@{listing['seller_id']}>.",
                        allowed_mentions=discord.AllowedMentions(users=True),
                    )
        except Exception as exc:
            print(f"[Auction Monitor] Error: {exc}")


# ── /auction create command ──────────────────────────────────────────────────

auction_group = app_commands.Group(name="auction", description="Auction system for Arc Raiders items")
tree.add_command(auction_group)


@auction_group.command(name="create", description="List an Arc Raiders item for auction")
@app_commands.describe(
    item="Item you are auctioning",
    starting_bid="Starting bid in ¢ credits",
    duration_minutes="How long the auction runs (in minutes)",
    bid_increment="Minimum bid step above current price (default: ¢1.00)",
    image="Optional photo of your item",
)
async def cmd_auction_create(
    interaction: discord.Interaction,
    item: str,
    starting_bid: float,
    duration_minutes: int,
    bid_increment: float = 1.0,
    image: discord.Attachment | None = None,
) -> None:
    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild
    if not guild:
        await interaction.followup.send("Must be used in a server.", ephemeral=True)
        return

    ch = bot.get_channel(AUCTION_CHANNEL_ID)
    if not isinstance(ch, discord.TextChannel):
        ch = interaction.channel
    if not isinstance(ch, discord.TextChannel):
        await interaction.followup.send("Could not find the auction channel.", ephemeral=True)
        return

    if starting_bid <= 0:
        await interaction.followup.send("❌ Starting bid must be greater than ¢0.", ephemeral=True)
        return
    if duration_minutes < 1 or duration_minutes > 10080:
        await interaction.followup.send("❌ Duration must be between 1 and 10080 minutes (1 week).", ephemeral=True)
        return
    if bid_increment <= 0:
        await interaction.followup.send("❌ Bid increment must be greater than ¢0.", ephemeral=True)
        return

    now        = int(discord.utils.utcnow().timestamp())
    end_time   = now + duration_minutes * 60
    ref_code   = f"{random.randint(0, 9999):04d}"
    lot_number = _auction_next_lot(guild.id)
    image_url  = image.url if image else None

    auction_id = _auction_insert(
        guild.id, ch.id, interaction.user.id, item,
        starting_bid, bid_increment, now, end_time,
        ref_code, lot_number, image_url,
    )

    listing = _auction_get(auction_id)
    member  = guild.get_member(interaction.user.id) or interaction.user
    embed   = _auction_make_embed(listing, member)
    view    = _AuctionView(auction_id, interaction.user.id, bid_increment)

    msg = await ch.send(embed=embed, view=view)
    _auction_set_message(auction_id, msg.id)

    jump = msg.jump_url if ch != interaction.channel else ""
    await interaction.followup.send(
        f"✅ Auction posted! LOT #{lot_number} · Ref: `{ref_code}`" + (f"  →  {jump}" if jump else ""),
        ephemeral=True,
    )


@cmd_auction_create.autocomplete("item")
async def _auction_item_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    return _arc_autocomplete(current)


# ════════════════════════════════════════════════════════════════════════════
# SHOP / FIXED-PRICE LISTING SYSTEM  (/sellitem)
# ════════════════════════════════════════════════════════════════════════════

SHOP_CHANNEL_ID: int = 1487780838405046312


def _shop_db_setup() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS shop_listings (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id    INTEGER NOT NULL,
                channel_id  INTEGER NOT NULL,
                message_id  INTEGER,
                seller_id   INTEGER NOT NULL,
                item_name   TEXT    NOT NULL,
                price       REAL    NOT NULL,
                quantity    INTEGER NOT NULL DEFAULT 1,
                status      TEXT    NOT NULL DEFAULT 'available',
                buyer_id    INTEGER,
                ref_code    TEXT    NOT NULL,
                image_url   TEXT,
                created_at  INTEGER NOT NULL
            )
        """)
        conn.commit()


def _shop_insert(
    guild_id: int, channel_id: int, seller_id: int,
    item_name: str, price: float, quantity: int,
    ref_code: str, image_url: str | None,
) -> int:
    now = int(discord.utils.utcnow().timestamp())
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """INSERT INTO shop_listings
               (guild_id, channel_id, seller_id, item_name, price, quantity,
                status, ref_code, image_url, created_at)
               VALUES (?,?,?,?,?,?,'available',?,?,?)""",
            (guild_id, channel_id, seller_id, item_name, price, quantity,
             ref_code, image_url, now),
        )
        conn.commit()
        return cur.lastrowid


def _shop_set_message(listing_id: int, message_id: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE shop_listings SET message_id=? WHERE id=?", (message_id, listing_id)
        )
        conn.commit()


def _shop_get(listing_id: int) -> dict | None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM shop_listings WHERE id=?", (listing_id,)).fetchone()
        return dict(row) if row else None


def _shop_mark_sold(listing_id: int, buyer_id: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE shop_listings SET status='sold', buyer_id=? WHERE id=?",
            (buyer_id, listing_id),
        )
        conn.commit()


def _shop_mark_withdrawn(listing_id: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE shop_listings SET status='withdrawn' WHERE id=?", (listing_id,)
        )
        conn.commit()


def _shop_make_embed(listing: dict, seller: discord.Member | discord.User) -> discord.Embed:
    rarity = _ITEM_DEFAULT_RARITY.get(listing["item_name"], "Common")
    _, colour = _RARITY_CFG.get(rarity, ("", 0x57F287))

    status = listing.get("status", "available")
    if status == "sold":
        prefix = "✅ SOLD — "
    elif status == "withdrawn":
        prefix = "🔴 WITHDRAWN — "
    else:
        prefix = ""

    embed = discord.Embed(colour=colour, title=f"{prefix}{listing['item_name']}")
    embed.set_author(
        name=f"{seller.display_name} · Shop Listing",
        icon_url=seller.display_avatar.url,
    )
    embed.add_field(name="Price",    value=f"¢{listing['price']:.2f}", inline=True)
    embed.add_field(name="Quantity", value=str(listing["quantity"]),    inline=True)
    embed.add_field(name="Seller",   value=f"<@{listing['seller_id']}>", inline=False)

    if status == "sold" and listing.get("buyer_id"):
        embed.add_field(name="Sold To", value=f"<@{listing['buyer_id']}>", inline=False)

    embed.set_footer(text=f"ArcSellingServer · Ref: {listing['ref_code']}")

    if listing.get("image_url"):
        embed.set_image(url=listing["image_url"])
    else:
        thumb = _get_item_thumbnail(listing["item_name"])
        if thumb:
            embed.set_image(url=thumb)

    return embed


# ── Persistent buttons ────────────────────────────────────────────────────────

class _ShopBuyBtn(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"shop_buy:(?P<id>\d+)",
):
    def __init__(self, listing_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="Buy Now",
                style=discord.ButtonStyle.success,
                custom_id=f"shop_buy:{listing_id}",
                emoji="🛒",
                row=0,
            )
        )
        self.listing_id = listing_id

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction,
        item: discord.ui.Button, match: re.Match[str],
    ) -> "_ShopBuyBtn":
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        listing = _shop_get(self.listing_id)
        if not listing:
            await interaction.response.send_message("Listing not found.", ephemeral=True)
            return
        if listing["status"] != "available":
            await interaction.response.send_message(
                "❌ This item is no longer available.", ephemeral=True
            )
            return
        if interaction.user.id == listing["seller_id"]:
            await interaction.response.send_message(
                "❌ You cannot buy your own listing.", ephemeral=True
            )
            return

        _shop_mark_sold(self.listing_id, interaction.user.id)
        listing = _shop_get(self.listing_id)
        guild   = interaction.guild
        seller  = (guild.get_member(listing["seller_id"]) if guild else None)
        if seller is None:
            try:
                seller = await guild.fetch_member(listing["seller_id"])
            except Exception:
                seller = interaction.user

        embed = _shop_make_embed(listing, seller)
        # Disable all buttons
        sold_view = discord.ui.View(timeout=None)
        buy_btn  = discord.ui.Button(label="Buy Now", style=discord.ButtonStyle.success, emoji="🛒", disabled=True, row=0)
        with_btn = discord.ui.Button(label="Withdraw", style=discord.ButtonStyle.danger, disabled=True, row=0)
        sold_view.add_item(buy_btn)
        sold_view.add_item(with_btn)

        await interaction.response.edit_message(embed=embed, view=sold_view)
        await interaction.followup.send(
            f"✅ Purchase confirmed! Contact <@{listing['seller_id']}> to collect your "
            f"**{listing['item_name']}** (Ref: `{listing['ref_code']}`).",
            allowed_mentions=discord.AllowedMentions(users=True),
        )


class _ShopWithdrawBtn(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"shop_withdraw:(?P<id>\d+)",
):
    def __init__(self, listing_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="Withdraw",
                style=discord.ButtonStyle.danger,
                custom_id=f"shop_withdraw:{listing_id}",
                row=0,
            )
        )
        self.listing_id = listing_id

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction,
        item: discord.ui.Button, match: re.Match[str],
    ) -> "_ShopWithdrawBtn":
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        listing = _shop_get(self.listing_id)
        if not listing:
            await interaction.response.send_message("Listing not found.", ephemeral=True)
            return
        if interaction.user.id != listing["seller_id"]:
            await interaction.response.send_message(
                "❌ Only the seller can withdraw this listing.", ephemeral=True
            )
            return
        if listing["status"] != "available":
            await interaction.response.send_message(
                "❌ Listing is already closed.", ephemeral=True
            )
            return

        _shop_mark_withdrawn(self.listing_id)
        listing = _shop_get(self.listing_id)
        guild   = interaction.guild
        seller  = (guild.get_member(listing["seller_id"]) if guild else None) or interaction.user
        embed   = _shop_make_embed(listing, seller)

        withdrawn_view = discord.ui.View(timeout=None)
        buy_btn  = discord.ui.Button(label="Buy Now", style=discord.ButtonStyle.success, emoji="🛒", disabled=True, row=0)
        with_btn = discord.ui.Button(label="Withdraw", style=discord.ButtonStyle.danger, disabled=True, row=0)
        withdrawn_view.add_item(buy_btn)
        withdrawn_view.add_item(with_btn)

        await interaction.response.edit_message(embed=embed, view=withdrawn_view)


def _ShopView(listing_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(_ShopBuyBtn(listing_id))
    view.add_item(_ShopWithdrawBtn(listing_id))
    return view


# ── /sellitem command ─────────────────────────────────────────────────────────

@tree.command(name="sellitem", description="Post a fixed-price item listing so members can buy it")
@app_commands.guilds(discord.Object(id=1487218537796731103))
@app_commands.describe(
    item="Item you are selling",
    price="Price in ¢ credits",
    quantity="Number of units available (default: 1)",
    image="Optional photo of your item",
)
async def cmd_sellitem(
    interaction: discord.Interaction,
    item: str,
    price: float,
    quantity: int = 1,
    image: discord.Attachment | None = None,
) -> None:
    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild
    if not guild:
        await interaction.followup.send("Must be used in a server.", ephemeral=True)
        return

    ch = bot.get_channel(SHOP_CHANNEL_ID)
    if not isinstance(ch, discord.TextChannel):
        ch = interaction.channel
    if not isinstance(ch, discord.TextChannel):
        await interaction.followup.send("Could not find the shop channel.", ephemeral=True)
        return

    if price <= 0:
        await interaction.followup.send("❌ Price must be greater than ¢0.", ephemeral=True)
        return
    if quantity < 1:
        await interaction.followup.send("❌ Quantity must be at least 1.", ephemeral=True)
        return

    ref_code  = f"{random.randint(0, 9999):04d}"
    image_url = image.url if image else None

    listing_id = _shop_insert(
        guild.id, ch.id, interaction.user.id,
        item, price, quantity, ref_code, image_url,
    )
    listing = _shop_get(listing_id)
    member  = guild.get_member(interaction.user.id) or interaction.user
    embed   = _shop_make_embed(listing, member)
    view    = _ShopView(listing_id)

    msg = await ch.send(embed=embed, view=view)
    _shop_set_message(listing_id, msg.id)

    jump = msg.jump_url if ch != interaction.channel else ""
    await interaction.followup.send(
        f"✅ Shop listing posted! Ref: `{ref_code}`" + (f"  →  {jump}" if jump else ""),
        ephemeral=True,
    )


@cmd_sellitem.autocomplete("item")
async def _sellitem_item_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    return _arc_autocomplete(current)


@bot.event
async def on_ready() -> None:
    # Register persistent views so buttons work after restarts
    bot.add_view(TicketPanelView())
    bot.add_view(ShopTicketPanelView())
    bot.add_view(TicketCloseView())
    bot.add_view(ShopTicketCloseView())
    bot.add_view(ShopTicketClaimedView())
    bot.add_view(_DodSoldView())
    _ticket_claim_db_init()
    _dod_db_init()
    # Restore any pending DOD deletions that survived a restart
    import time as _time
    for msg_id, ch_id, exp_at in _dod_load_pending():
        delay = max(0.0, exp_at - _time.time())
        asyncio.create_task(_dod_schedule_deletion(msg_id, ch_id, delay))
    bot.add_dynamic_items(_TradeContactBtn, _TradeInfoBtn, _TradeBumpBtn, _TradeDeleteBtn)
    bot.add_dynamic_items(
        _AuctionWithdrawBtn, _AuctionExtendBtn, _AuctionUndoBtn,
        _AuctionMinBidBtn, _AuctionCustomBidBtn,
    )
    bot.add_dynamic_items(_ShopBuyBtn, _ShopWithdrawBtn)

    # Set up sticky messages
    _sticky_db_setup()
    for ch_id, content, image_url, bot_message_id in _sticky_db_load_all():
        _sticky_data[ch_id] = {"content": content, "image_url": image_url, "bot_message_id": bot_message_id}

    # Set up invite tracker
    _invite_db_setup()
    for guild in bot.guilds:
        await _cache_invites(guild)
        await _cache_vanity_invite(guild)

    # Set up trade listings
    _trade_db_setup()

    # Set up auction listings
    _auction_db_setup()

    # Set up shop listings
    _shop_db_setup()

    # Start TikTok live + upload monitors
    bot.loop.create_task(_tiktok_monitor_loop())
    bot.loop.create_task(_tiktok_video_monitor_loop())

    # Start Twitch live monitor
    bot.loop.create_task(_twitch_monitor_loop())

    # Start Kick live monitor
    bot.loop.create_task(_kick_monitor_loop())

    # Start auction auto-end monitor
    bot.loop.create_task(_auction_monitor_loop())

    # Start member counter updater
    bot.loop.create_task(_counter_monitor_loop())

    # All guilds to sync slash commands to (primary + any additional servers)
    EXTRA_GUILD_IDS: list[int] = [1487218537796731103]

    if GUILD_ID:
        guilds_to_sync: list[discord.Object] = [discord.Object(id=int(GUILD_ID))]
        for extra_id in EXTRA_GUILD_IDS:
            if extra_id != int(GUILD_ID):
                guilds_to_sync.append(discord.Object(id=extra_id))
        for g in guilds_to_sync:
            tree.copy_global_to(guild=g)
            await tree.sync(guild=g)
            print(f"Synced slash commands to guild {g.id}.")
        # Clear stale global commands to prevent duplicates
        tree.clear_commands(guild=None)
        await tree.sync()
        print("Cleared global commands.")
    else:
        await tree.sync()
        print("Synced slash commands globally (may take up to 1 hour).")
    print(f"Logged in as {bot.user} (ID: {bot.user.id})")  # type: ignore[union-attr]
    print("------")


# ---------------------------------------------------------------------------
# Mod log test command (temporary)
# ---------------------------------------------------------------------------

@tree.command(name="testmodlog", description="Send a test entry to the mod log channel")
@app_commands.default_permissions()
async def cmd_testmodlog(interaction: discord.Interaction) -> None:
    if not _has_mod_role(interaction.user):  # type: ignore[arg-type]
        await interaction.response.send_message("No permission.", ephemeral=True)
        return
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("Must be used in a server.", ephemeral=True)
        return
    embed = discord.Embed(
        title="🧪 Mod Log Test",
        description="If you can see this in the mod log channel, everything is working correctly!",
        color=discord.Color.blurple(),
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(name="Triggered by", value=interaction.user.mention, inline=True)
    embed.set_footer(text="Test complete — mod log is operational")
    await _send_mod_log(guild, embed)
    await interaction.response.send_message("✅ Test embed sent to the mod log channel!", ephemeral=True)


# ---------------------------------------------------------------------------
# Deal of the Day
# ---------------------------------------------------------------------------

DOD_CHANNEL_ID    = 1487458905998229506
DOD_DURATION_SECS = 4 * 60 * 60   # 4 hours


def _dod_db_path() -> str:
    return os.path.join(os.path.dirname(__file__), "tiktok_seen.db")


def _dod_db_init() -> None:
    conn = sqlite3.connect(_dod_db_path())
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS dod_posts "
            "(message_id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL, expires_at REAL NOT NULL)"
        )
        conn.commit()
    finally:
        conn.close()


def _dod_save(message_id: int, channel_id: int, expires_at: float) -> None:
    conn = sqlite3.connect(_dod_db_path())
    try:
        conn.execute(
            "INSERT OR REPLACE INTO dod_posts (message_id, channel_id, expires_at) VALUES (?, ?, ?)",
            (message_id, channel_id, expires_at),
        )
        conn.commit()
    finally:
        conn.close()


def _dod_delete_record(message_id: int) -> None:
    conn = sqlite3.connect(_dod_db_path())
    try:
        conn.execute("DELETE FROM dod_posts WHERE message_id = ?", (message_id,))
        conn.commit()
    finally:
        conn.close()


def _dod_load_pending() -> list[tuple[int, int, float]]:
    conn = sqlite3.connect(_dod_db_path())
    try:
        return conn.execute(
            "SELECT message_id, channel_id, expires_at FROM dod_posts"
        ).fetchall()
    finally:
        conn.close()


async def _dod_schedule_deletion(message_id: int, channel_id: int, delay_secs: float) -> None:
    """Sleep then delete the DOD message and remove DB record."""
    if delay_secs > 0:
        await asyncio.sleep(delay_secs)
    try:
        ch = bot.get_channel(channel_id)
        if isinstance(ch, discord.TextChannel):
            msg = await ch.fetch_message(message_id)
            await msg.delete()
    except Exception:
        pass
    _dod_delete_record(message_id)


class _DodSoldView(discord.ui.View):
    """Persistent view attached to every DOD post — contains the red Sold button."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Sold",
        style=discord.ButtonStyle.danger,
        emoji="\U0001f534",
        custom_id="dod_mark_sold",
    )
    async def mark_sold(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        member = interaction.guild.get_member(interaction.user.id) if interaction.guild else None
        if not member or not any(r.id in DOD_STAFF_ROLE_IDS for r in member.roles):
            await interaction.response.send_message(
                "Only staff can mark a deal as sold.", ephemeral=True
            )
            return
        if not interaction.message or not interaction.message.embeds:
            await interaction.response.send_message("Could not find the deal embed.", ephemeral=True)
            return

        orig = interaction.message.embeds[0]
        sold_embed = discord.Embed(
            title="\U0001f534 SOLD — Deal of the Day",
            description=orig.description,
            color=discord.Color.red(),
            timestamp=orig.timestamp,
        )
        if orig.author.name:
            sold_embed.set_author(name=orig.author.name, icon_url=orig.author.icon_url)
        if orig.image.url:
            sold_embed.set_image(url=orig.image.url)
        sold_embed.set_footer(
            text=f"\u2705 Marked as sold by {interaction.user.display_name} • Rep Bot"
        )

        button.disabled = True
        button.label = "Sold ✓"
        await interaction.response.edit_message(embed=sold_embed, view=self)


class _DodModal(discord.ui.Modal, title="\U0001f525 Create Deal of the Day"):
    description_field = discord.ui.TextInput(
        label="Deal Description",
        style=discord.TextStyle.paragraph,
        placeholder="Describe the deal, price, what's included...",
        min_length=5,
        max_length=1000,
    )

    def __init__(self, image_url: str = "") -> None:
        super().__init__()
        self._image_url = image_url

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        channel = interaction.guild.get_channel(DOD_CHANNEL_ID) if interaction.guild else None
        if not isinstance(channel, discord.TextChannel):
            await interaction.followup.send("Could not find the Deal of the Day channel.", ephemeral=True)
            return

        import time as _time
        expires_at = _time.time() + DOD_DURATION_SECS
        hours_left = DOD_DURATION_SECS // 3600

        embed = discord.Embed(
            title="\U0001f525 Deal of the Day",
            description=self.description_field.value.strip(),
            color=discord.Color.orange(),
            timestamp=discord.utils.utcnow(),
        )
        embed.set_author(
            name=f"Posted by {interaction.user.display_name}",
            icon_url=interaction.user.display_avatar.url,
        )
        if self._image_url:
            embed.set_image(url=self._image_url)
        embed.set_footer(text=f"\u23f3 This deal expires in {hours_left} hours • Rep Bot")

        msg = await channel.send(
            content="@everyone \U0001f525 **New Deal of the Day!** Don't miss out!",
            embed=embed,
            view=_DodSoldView(),
            allowed_mentions=discord.AllowedMentions(everyone=True),
        )

        _dod_save(msg.id, channel.id, expires_at)
        asyncio.create_task(_dod_schedule_deletion(msg.id, channel.id, DOD_DURATION_SECS))

        await interaction.followup.send(
            f"\u2705 Deal of the Day posted in {channel.mention}! It will be automatically deleted in {hours_left} hours.",
            ephemeral=True,
        )


@tree.command(name="createdod", description="Post a Deal of the Day (expires in 4 hours)")
@app_commands.guilds(discord.Object(id=1487218537796731103))
@app_commands.describe(image="Attach a screenshot or image for the deal (optional)")
@app_commands.default_permissions()
async def createdod(
    interaction: discord.Interaction,
    image: discord.Attachment | None = None,
) -> None:
    image_url = image.url if image else ""
    await interaction.response.send_modal(_DodModal(image_url=image_url))


# ---------------------------------------------------------------------------
# /shoplist — ArcSellingServer price list with wiki images
# ---------------------------------------------------------------------------

# Weapons: (display_name, price_gbp, price_usd, wiki_image_url, color_rgb)
_SHOP_WEAPONS = [
    # Legendary — £1.50 / $2
    ("Dolabra",        "£1.50", "$2",    "https://arcraiders.wiki/w/images/0/07/Dolabra-Level1.png",    (255, 165,   0)),
    ("Jupiter",        "£1.50", "$2",    "https://arcraiders.wiki/w/images/6/68/Jupiter.png",            (255, 165,   0)),
    ("Equalizer",      "£1.50", "$2",    "https://arcraiders.wiki/w/images/9/96/Equalizer.png",          (255, 165,   0)),
    ("Aphelion",       "£1.50", "$2",    "https://arcraiders.wiki/w/images/8/88/Aphelion.png",           (255, 165,   0)),
    # Epic — £1 / $1.50
    ("Canto IV",       "£1",    "$1.50", "https://arcraiders.wiki/w/images/8/83/Canto-Level1.png",       (138,  43, 226)),
    ("Renegade IV",    "£1",    "$1.50", "https://arcraiders.wiki/w/images/b/b5/Renegade-Level1.png",    (138,  43, 226)),
    ("Anvil IV",       "£1",    "$1.50", "https://arcraiders.wiki/w/images/0/00/Anvil-Level1.png",       (138,  43, 226)),
    ("Osprey IV",      "£1",    "$1.50", "https://arcraiders.wiki/w/images/a/ae/Osprey-Level1.png",      (138,  43, 226)),
    ("Tempest IV",     "£1",    "$1.50", "https://arcraiders.wiki/w/images/c/c9/Tempest-Level1.png",     (138,  43, 226)),
    ("Bobcat IV",      "£1",    "$1.50", "https://arcraiders.wiki/w/images/3/36/Bobcat-Level1.png",      (138,  43, 226)),
    ("IL Toro IV",     "£1",    "$1.50", "https://arcraiders.wiki/w/images/5/50/Il_Toro-Level1.png",     (138,  43, 226)),
    ("Hullcracker IV", "£1",    "$1.50", "https://arcraiders.wiki/w/images/b/ba/Hullcracker-Level1.png", (138,  43, 226)),
    ("Vulcano IV",     "£1",    "$1.50", "https://arcraiders.wiki/w/images/d/da/Vulcano-Level1.png",     (138,  43, 226)),
    ("Betinna IV",     "£1",    "$1.50", "https://arcraiders.wiki/w/images/a/ac/Bettina.png",            (138,  43, 226)),
    ("Burletta IV",    "£1",    "$1.50", "https://arcraiders.wiki/w/images/d/d4/Burletta-Level1.png",    (138,  43, 226)),
    ("Torrente IV",    "£1",    "$1.50", "https://arcraiders.wiki/w/images/1/1e/Torrente-Level1.png",    (138,  43, 226)),
    ("Venator IV",     "£1",    "$1.50", "https://arcraiders.wiki/w/images/b/b4/Venator-Level1.png",     (138,  43, 226)),
]

# Keys: (display_name, price_gbp, price_usd, color_rgb)
_SHOP_KEYS = [
    ("🟣 All Purple Keys", "£1",   "$1.50", (138,  43, 226)),
    ("🔵 All Blue Keys",   "75p",  "$1",    ( 30, 144, 255)),
    ("🟢 All Green Keys",  "50p",  "$0.75", ( 50, 205,  50)),
]

# Augments mk3: (display_name, price_gbp, price_usd, wiki_image_url)
_SHOP_AUGMENTS = [
    ("Survivor Mk3",   "50p", "$1", "https://arcraiders.wiki/w/images/7/74/Looting_Mk._3_%28Survivor%29.png"),
    ("Cautious Mk3",   "50p", "$1", "https://arcraiders.wiki/w/images/6/68/Looting_Mk._3_%28Cautious%29.png"),
    ("Safekeeper Mk3", "50p", "$1", "https://arcraiders.wiki/w/images/c/c6/Looting_Mk._3_%28Safekeeper%29.png"),
    ("Flanking Mk3",   "50p", "$1", "https://arcraiders.wiki/w/images/7/73/Combat_Mk._3_%28Flanking%29.png"),
    ("Aggressive Mk3", "50p", "$1", "https://arcraiders.wiki/w/images/a/a4/Combat_Mk._3_%28Aggressive%29.png"),
    ("Revival Mk3",    "50p", "$1", "https://arcraiders.wiki/w/images/e/e0/Tactical_Mk._3_%28Revival%29.png"),
    ("Healing Mk3",    "50p", "$1", "https://arcraiders.wiki/w/images/1/12/Tactical_Mk._3_%28Healing%29.png"),
    ("Defensive Mk3",  "50p", "$1", "https://arcraiders.wiki/w/images/a/a9/Tactical_Mk._3_%28Defensive%29.png"),
]


SHOPLIST_CHANNEL_ID = 1487457404462436474  # #shop-list channel in ArcSellingServer


@tree.command(name="shoplist", description="Post the full ArcSellingServer price list to the shop channel")
@app_commands.guilds(discord.Object(id=1487218537796731103))
async def cmd_shoplist(interaction: discord.Interaction) -> None:
    await interaction.response.defer(ephemeral=True)

    ch = bot.get_channel(SHOPLIST_CHANNEL_ID)
    if not isinstance(ch, discord.TextChannel):
        await interaction.followup.send("❌ Could not find the shop-list channel.", ephemeral=True)
        return

    async def _send(*args, **kwargs):
        await ch.send(*args, **kwargs)

    # Header embed
    header = discord.Embed(
        title="🛒 ArcSellingServer Price List",
        description=(
            "Everything ArcRaiders related, all in one place.\n"
            "Make a ticket in <#1488953233392144605> to purchase.\n\n"
            "💰 **Prices listed in £ GBP / $ USD**"
        ),
        color=discord.Color.from_rgb(43, 45, 49),
    )
    header.set_image(url="https://arcraiders.wiki/w/images/f/f3/ARCRaiders_Wiki_Banner.png")
    await _send(embed=header)

    # --- Weapons section ---
    weapon_embeds: list[discord.Embed] = []
    for name, gbp, usd, img_url, rgb in _SHOP_WEAPONS:
        e = discord.Embed(
            title=name,
            description=f"**{gbp}** / **{usd}**",
            color=discord.Color.from_rgb(*rgb),
        )
        e.set_thumbnail(url=img_url)
        weapon_embeds.append(e)

    section_weapons = discord.Embed(title="⚔️  Weapons", color=discord.Color.from_rgb(60, 60, 60))
    await _send(embeds=[section_weapons] + weapon_embeds[:9])
    for i in range(9, len(weapon_embeds), 10):
        await _send(embeds=weapon_embeds[i:i + 10])

    # --- Keys section ---
    key_lines = "\n".join(f"{n} — **{gbp}** / **{usd}**" for n, gbp, usd, _ in _SHOP_KEYS)
    keys_embed = discord.Embed(
        title="🔑  Keys",
        description=key_lines,
        color=discord.Color.from_rgb(138, 43, 226),
    )
    keys_embed.set_thumbnail(url="https://arcraiders.wiki/w/images/4/49/Icon_Key.png")
    await _send(embed=keys_embed)

    # --- Augments section ---
    aug_embeds: list[discord.Embed] = []
    for name, gbp, usd, img_url in _SHOP_AUGMENTS:
        e = discord.Embed(
            title=name,
            description=f"**{gbp}** / **{usd}**",
            color=discord.Color.from_rgb(138, 43, 226),
        )
        e.set_thumbnail(url=img_url)
        aug_embeds.append(e)

    section_aug = discord.Embed(title="🧰  Augments (Mk3)", color=discord.Color.from_rgb(60, 60, 60))
    await _send(embeds=[section_aug] + aug_embeds)

    await interaction.followup.send(f"✅ Price list posted in {ch.mention}!", ephemeral=True)


# ---------------------------------------------------------------------------
# Music System — Richie's Syndicate only
# ---------------------------------------------------------------------------

MUSIC_GUILD_ID = 1476769778948509861

_music_queues:  dict[int, list[dict]]              = {}
_music_current: dict[int, dict | None]             = {}
_music_volume:  dict[int, float]                   = {}
_music_vc:      dict[int, discord.VoiceClient]     = {}

_YTDL_OPTS = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
    "source_address": "0.0.0.0",
}

_FFMPEG_OPTS = {
    "before_options": (
        "-reconnect 1 -reconnect_streamed 1 "
        "-reconnect_delay_max 5 -nostdin"
    ),
    "options": "-vn",
}


async def _music_fetch(query: str) -> dict | None:
    """Resolve a search query or URL into a yt-dlp info dict (audio URL + metadata)."""
    loop = asyncio.get_event_loop()

    if "soundcloud.com/" in query:
        search = query
    elif "youtube.com/" in query or "youtu.be/" in query:
        search = query
    elif query.lower().startswith("sc:"):
        search = "scsearch1:" + query[3:].strip()
    else:
        search = "ytsearch1:" + query

    def _run():
        with yt_dlp.YoutubeDL(_YTDL_OPTS) as ydl:
            info = ydl.extract_info(search, download=False)
            if "entries" in (info or {}):
                info = info["entries"][0]
            return info

    try:
        return await loop.run_in_executor(None, _run)
    except Exception as e:
        print(f"[Music] fetch error: {e}")
        return None


def _music_fmt_duration(seconds: int | None) -> str:
    if not seconds:
        return "?"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _music_after(guild_id: int, error: Exception | None) -> None:
    if error:
        print(f"[Music] playback error guild {guild_id}: {error}")
    asyncio.run_coroutine_threadsafe(_music_advance(guild_id), bot.loop)


async def _music_advance(guild_id: int) -> None:
    """Pop the next track from the queue and start playing it."""
    vc = _music_vc.get(guild_id)
    if not vc or not vc.is_connected():
        _music_current[guild_id] = None
        return

    queue = _music_queues.get(guild_id, [])
    if not queue:
        _music_current[guild_id] = None
        return

    track = queue.pop(0)
    _music_queues[guild_id] = queue
    _music_current[guild_id] = track

    volume = _music_volume.get(guild_id, 0.5)
    source = discord.PCMVolumeTransformer(
        discord.FFmpegPCMAudio(track["url"], **_FFMPEG_OPTS),
        volume=volume,
    )
    vc.play(source, after=lambda e: _music_after(guild_id, e))
    print(f"[Music] Now playing in {guild_id}: {track['title']}")


async def _music_ensure_vc(interaction: discord.Interaction) -> discord.VoiceClient | None:
    """Join or return existing voice client for the interaction's voice channel."""
    guild_id = interaction.guild_id
    member = interaction.user
    if not isinstance(member, discord.Member) or not member.voice or not member.voice.channel:
        await interaction.followup.send("You need to be in a voice channel first.", ephemeral=True)
        return None

    vc = _music_vc.get(guild_id)
    target_channel = member.voice.channel

    if vc and vc.is_connected():
        if vc.channel != target_channel:
            await vc.move_to(target_channel)
        return vc

    # Try up to 3 times — the first UDP handshake often times out on Replit
    last_err: Exception | None = None
    for attempt in range(1, 4):
        try:
            print(f"[Music] Connecting to voice channel (attempt {attempt}/3)…")
            vc = await target_channel.connect(timeout=60.0, self_deaf=True, reconnect=True)
            _music_vc[guild_id] = vc
            print(f"[Music] Connected on attempt {attempt}.")
            return vc
        except Exception as e:
            last_err = e
            print(f"[Music] Voice connect attempt {attempt} failed: {e}")
            # Clean up any partial state before retrying
            try:
                existing = target_channel.guild.voice_client
                if existing:
                    await existing.disconnect(force=True)
            except Exception:
                pass
            if attempt < 3:
                await asyncio.sleep(3)

    await interaction.followup.send(
        "❌ Couldn't connect to your voice channel after 3 attempts. "
        "Make sure the bot has **Connect** and **Speak** permissions in that channel, "
        "then try again.",
        ephemeral=True,
    )
    return None


def _music_guild_check(interaction: discord.Interaction) -> bool:
    return interaction.guild_id == MUSIC_GUILD_ID


@tree.command(
    name="play",
    description="Search and play a song from YouTube or SoundCloud (prefix sc: for SoundCloud)",
)
@app_commands.guilds(discord.Object(id=1476769778948509861), discord.Object(id=1487218537796731103))
@app_commands.describe(query="Song name, YouTube/SoundCloud link, or 'sc: <song>' for SoundCloud")
async def music_play(interaction: discord.Interaction, query: str) -> None:
    await interaction.response.defer()

    vc = await _music_ensure_vc(interaction)
    if vc is None:
        return

    guild_id = interaction.guild_id

    loading = discord.Embed(
        description=f"🔍 Searching for **{query}**…",
        color=discord.Color.blurple(),
    )
    msg = await interaction.followup.send(embed=loading)

    track = await _music_fetch(query)
    if not track:
        await msg.edit(embed=discord.Embed(
            description="❌ Couldn't find anything for that search. Try a different query.",
            color=discord.Color.red(),
        ))
        return

    entry = {
        "title":       track.get("title", "Unknown"),
        "url":         track.get("url") or track.get("formats", [{}])[0].get("url", ""),
        "webpage_url": track.get("webpage_url", ""),
        "duration":    track.get("duration"),
        "thumbnail":   track.get("thumbnail", ""),
        "requester":   interaction.user.display_name,
        "uploader":    track.get("uploader", ""),
    }

    queue = _music_queues.setdefault(guild_id, [])

    if vc.is_playing() or vc.is_paused():
        queue.append(entry)
        embed = discord.Embed(
            description=(
                f"**[{entry['title']}]({entry['webpage_url']})**\n"
                f"⏱ Duration: `{_music_fmt_duration(entry['duration'])}` "
                f"· Position: **#{len(queue)}** in queue"
            ),
            color=discord.Color.blurple(),
        )
        embed.set_author(name="Added to queue 🎵")
        if entry["thumbnail"]:
            embed.set_thumbnail(url=entry["thumbnail"])
        await msg.edit(embed=embed)
    else:
        _music_current[guild_id] = entry
        volume = _music_volume.get(guild_id, 0.5)
        source = discord.PCMVolumeTransformer(
            discord.FFmpegPCMAudio(entry["url"], **_FFMPEG_OPTS),
            volume=volume,
        )
        vc.play(source, after=lambda e: _music_after(guild_id, e))
        embed = discord.Embed(
            description=(
                f"**[{entry['title']}]({entry['webpage_url']})**\n"
                f"⏱ Duration: `{_music_fmt_duration(entry['duration'])}`"
            ),
            color=discord.Color.green(),
        )
        embed.set_author(name="Now playing 🎶")
        if entry["thumbnail"]:
            embed.set_thumbnail(url=entry["thumbnail"])
        embed.set_footer(text=f"Requested by {entry['requester']}")
        await msg.edit(embed=embed)


@tree.command(
    name="skip",
    description="Skip the current song",
)
@app_commands.guilds(discord.Object(id=1476769778948509861), discord.Object(id=1487218537796731103))
async def music_skip(interaction: discord.Interaction) -> None:
    guild_id = interaction.guild_id
    vc = _music_vc.get(guild_id)
    if not vc or not vc.is_playing():
        await interaction.response.send_message("Nothing is playing right now.", ephemeral=True)
        return
    vc.stop()
    await interaction.response.send_message("⏭ Skipped!", ephemeral=True)


@tree.command(
    name="pause",
    description="Pause the current song",
)
@app_commands.guilds(discord.Object(id=1476769778948509861), discord.Object(id=1487218537796731103))
async def music_pause(interaction: discord.Interaction) -> None:
    guild_id = interaction.guild_id
    vc = _music_vc.get(guild_id)
    if not vc or not vc.is_playing():
        await interaction.response.send_message("Nothing is playing.", ephemeral=True)
        return
    vc.pause()
    await interaction.response.send_message("⏸ Paused.", ephemeral=True)


@tree.command(
    name="resume",
    description="Resume a paused song",
)
@app_commands.guilds(discord.Object(id=1476769778948509861), discord.Object(id=1487218537796731103))
async def music_resume(interaction: discord.Interaction) -> None:
    guild_id = interaction.guild_id
    vc = _music_vc.get(guild_id)
    if not vc or not vc.is_paused():
        await interaction.response.send_message("Nothing is paused.", ephemeral=True)
        return
    vc.resume()
    await interaction.response.send_message("▶️ Resumed.", ephemeral=True)


@tree.command(
    name="stop",
    description="Stop music, clear the queue, and leave the voice channel",
)
@app_commands.guilds(discord.Object(id=1476769778948509861), discord.Object(id=1487218537796731103))
async def music_stop(interaction: discord.Interaction) -> None:
    guild_id = interaction.guild_id
    vc = _music_vc.pop(guild_id, None)
    _music_queues.pop(guild_id, None)
    _music_current.pop(guild_id, None)
    if vc and vc.is_connected():
        await vc.disconnect()
    await interaction.response.send_message("⏹ Stopped and left the voice channel.", ephemeral=True)


@tree.command(
    name="leave",
    description="Leave the voice channel",
)
@app_commands.guilds(discord.Object(id=1476769778948509861), discord.Object(id=1487218537796731103))
async def music_leave(interaction: discord.Interaction) -> None:
    guild_id = interaction.guild_id
    vc = _music_vc.pop(guild_id, None)
    if vc and vc.is_connected():
        vc.stop()
        await vc.disconnect()
    _music_queues.pop(guild_id, None)
    _music_current.pop(guild_id, None)
    await interaction.response.send_message("👋 Left the voice channel.", ephemeral=True)


@tree.command(
    name="queue",
    description="Show the current music queue",
)
@app_commands.guilds(discord.Object(id=1476769778948509861), discord.Object(id=1487218537796731103))
async def music_queue(interaction: discord.Interaction) -> None:
    guild_id = interaction.guild_id
    current = _music_current.get(guild_id)
    queue   = _music_queues.get(guild_id, [])

    embed = discord.Embed(title="🎵 Music Queue", color=discord.Color.blurple())

    if current:
        embed.add_field(
            name="▶️ Now Playing",
            value=f"[{current['title']}]({current['webpage_url']}) `{_music_fmt_duration(current['duration'])}`",
            inline=False,
        )
    else:
        embed.add_field(name="▶️ Now Playing", value="Nothing", inline=False)

    if queue:
        lines = []
        for i, t in enumerate(queue[:15], 1):
            lines.append(f"`{i}.` [{t['title']}]({t['webpage_url']}) `{_music_fmt_duration(t['duration'])}`")
        if len(queue) > 15:
            lines.append(f"*…and {len(queue) - 15} more*")
        embed.add_field(name="Up Next", value="\n".join(lines), inline=False)
    else:
        embed.add_field(name="Up Next", value="Queue is empty", inline=False)

    await interaction.response.send_message(embed=embed)


@tree.command(
    name="nowplaying",
    description="Show details about the current song",
)
@app_commands.guilds(discord.Object(id=1476769778948509861), discord.Object(id=1487218537796731103))
async def music_nowplaying(interaction: discord.Interaction) -> None:
    guild_id = interaction.guild_id
    current  = _music_current.get(guild_id)
    if not current:
        await interaction.response.send_message("Nothing is playing right now.", ephemeral=True)
        return
    embed = discord.Embed(
        title="🎶 Now Playing",
        description=f"**[{current['title']}]({current['webpage_url']})**",
        color=discord.Color.green(),
    )
    embed.add_field(name="Duration", value=f"`{_music_fmt_duration(current['duration'])}`", inline=True)
    if current.get("uploader"):
        embed.add_field(name="Artist", value=current["uploader"], inline=True)
    embed.add_field(name="Requested by", value=current["requester"], inline=True)
    if current.get("thumbnail"):
        embed.set_thumbnail(url=current["thumbnail"])
    await interaction.response.send_message(embed=embed)


@tree.command(
    name="volume",
    description="Set the music volume (1–200)",
)
@app_commands.guilds(discord.Object(id=1476769778948509861), discord.Object(id=1487218537796731103))
@app_commands.describe(level="Volume level from 1 to 200 (100 = normal)")
async def music_volume(interaction: discord.Interaction, level: int) -> None:
    if level < 1 or level > 200:
        await interaction.response.send_message("Volume must be between 1 and 200.", ephemeral=True)
        return
    guild_id = interaction.guild_id
    vol = level / 100.0
    _music_volume[guild_id] = vol
    vc = _music_vc.get(guild_id)
    if vc and vc.source and isinstance(vc.source, discord.PCMVolumeTransformer):
        vc.source.volume = vol
    await interaction.response.send_message(f"🔊 Volume set to **{level}%**.", ephemeral=True)


# ---------------------------------------------------------------------------
# ARC Raiders patch notes  (/arcpatch)
# ---------------------------------------------------------------------------

_STEAM_NEWS_URL   = "https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/"
_ARC_APP_ID       = 1808500
_ARC_HEADER_IMG   = "https://cdn.cloudflare.steamstatic.com/steam/apps/1808500/header.jpg"
_ARC_THUMB_IMG    = "https://cdn.cloudflare.steamstatic.com/steam/apps/1808500/capsule_sm_120.jpg"
_ARC_PATCH_COLOR  = 0x00C896   # teal-green (matches PatchBot's ARC Raiders accent)


async def _fetch_arc_patch_news(count: int = 15) -> list[dict]:
    """Fetch official ARC Raiders Steam community announcements."""
    params = {
        "appid": _ARC_APP_ID,
        "count": count,
        "maxlength": 3000,
        "format": "json",
        "feeds": "steam_community_announcements",
    }
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(_STEAM_NEWS_URL, params=params, timeout=aiohttp.ClientTimeout(total=10)) as r:
                if r.status != 200:
                    return []
                data = await r.json()
                items = data.get("appnews", {}).get("newsitems", [])
                # Keep only official dev announcements
                return [i for i in items if i.get("feedname") == "steam_community_announcements"]
    except Exception as e:
        print(f"[ArcPatch] fetch error: {e}")
        return []


def _clean_steam_html(text: str, max_len: int = 1100) -> str:
    """Strip Steam BBCode/HTML and normalize whitespace."""
    import re, html
    # BBCode [list] / [*] / [h1] etc.
    text = re.sub(r'\[h[0-9]\]', '**', text)
    text = re.sub(r'\[/h[0-9]\]', '**\n', text)
    text = re.sub(r'\[\*\]', '• ', text)
    text = re.sub(r'\[list\]', '', text)
    text = re.sub(r'\[/list\]', '', text)
    text = re.sub(r'\[b\](.*?)\[/b\]', r'**\1**', text, flags=re.S)
    text = re.sub(r'\[i\](.*?)\[/i\]', r'*\1*', text, flags=re.S)
    text = re.sub(r'\[url=[^\]]+\](.*?)\[/url\]', r'\1', text, flags=re.S)
    text = re.sub(r'\[[^\]]+\]', '', text)          # any remaining BBCode tag
    # HTML tags
    text = re.sub(r'<br\s*/?>', '\n', text, flags=re.I)
    text = re.sub(r'<[^>]+>', '', text)
    text = html.unescape(text)
    # Collapse excess blank lines
    text = re.sub(r'\n{3,}', '\n\n', text).strip()
    if len(text) > max_len:
        text = text[:max_len].rsplit('\n', 1)[0] + "\n…"
    return text


def _build_arc_patch_embed(item: dict, index: int, total: int) -> discord.Embed:
    import datetime
    title = item.get("title", "ARC Raiders Update")
    url   = item.get("url", "https://store.steampowered.com/news/app/1808500")
    author = item.get("author") or "Embark Studios"
    ts    = datetime.datetime.fromtimestamp(item.get("date", 0))
    body  = _clean_steam_html(item.get("contents", ""))

    embed = discord.Embed(
        title=title,
        url=url,
        description=body,
        color=_ARC_PATCH_COLOR,
        timestamp=ts,
    )
    embed.set_author(
        name="ARC Raiders",
        icon_url=_ARC_THUMB_IMG,
        url="https://store.steampowered.com/app/1808500/ARC_Raiders/",
    )
    embed.set_image(url=_ARC_HEADER_IMG)
    embed.set_footer(text=f"by {author}  •  {index+1} / {total}  •  Steam Community Announcements")
    return embed


class _ArcPatchView(discord.ui.View):
    def __init__(self, items: list[dict], index: int = 0) -> None:
        super().__init__(timeout=180)
        self.items  = items
        self.index  = index
        self._sync_buttons()
        self.add_item(discord.ui.Button(
            label="View on Steam",
            url=items[index].get("url", "https://store.steampowered.com/news/app/1808500"),
            style=discord.ButtonStyle.link,
            emoji="🔗",
            row=1,
        ))

    def _sync_buttons(self) -> None:
        for child in list(self.children):
            if isinstance(child, discord.ui.Button) and child.custom_id in ("arc_prev", "arc_next"):
                self.remove_item(child)

    def _rebuild_link(self) -> None:
        for child in list(self.children):
            if isinstance(child, discord.ui.Button) and child.url:
                self.remove_item(child)
        self.add_item(discord.ui.Button(
            label="View on Steam",
            url=self.items[self.index].get("url", "https://store.steampowered.com/news/app/1808500"),
            style=discord.ButtonStyle.link,
            emoji="🔗",
            row=1,
        ))

    @discord.ui.button(label="◀ Previous", style=discord.ButtonStyle.secondary,
                       custom_id="arc_prev", row=0)
    async def prev_patch(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if self.index > 0:
            self.index -= 1
        self._rebuild_link()
        embed = _build_arc_patch_embed(self.items[self.index], self.index, len(self.items))
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Next ▶", style=discord.ButtonStyle.secondary,
                       custom_id="arc_next", row=0)
    async def next_patch(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if self.index < len(self.items) - 1:
            self.index += 1
        self._rebuild_link()
        embed = _build_arc_patch_embed(self.items[self.index], self.index, len(self.items))
        await interaction.response.edit_message(embed=embed, view=self)


@tree.command(name="arcpatch", description="Show the latest ARC Raiders patch notes")
@app_commands.guilds(
    discord.Object(id=1476769778948509861),
    discord.Object(id=1487218537796731103),
)
async def arc_patch(interaction: discord.Interaction) -> None:
    await interaction.response.defer()
    items = await _fetch_arc_patch_news()
    if not items:
        await interaction.followup.send(
            "❌ Could not fetch patch notes from Steam right now. Try again shortly.", ephemeral=True
        )
        return
    embed = _build_arc_patch_embed(items[0], 0, len(items))
    await interaction.followup.send(embed=embed, view=_ArcPatchView(items, 0))


_ARC_API = "https://arctracker.io/api/map-events"
_ARC_SITE = "https://arctracker.io/en/map-events"
_ARC_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Referer": "https://arctracker.io/en/map-events",
}
_MAP_IMAGES: dict[str, str] = {
    "dam-battleground": "https://cdn.arctracker.io/maps/dam_battleground_hero.png",
    "the-spaceport":    "https://cdn.arctracker.io/maps/spaceport_hero.png",
    "buried-city":      "https://cdn.arctracker.io/maps/buried_city_hero.png",
    "blue-gate":        "https://cdn.arctracker.io/maps/bluegate_hero.png",
    "stella-montis":    "https://cdn.arctracker.io/maps/stella_montis_hero.png",
}
_ARC_MAJOR_COLOR = 0xFFB800   # gold  – major events
_ARC_MINOR_COLOR = 0x3B82F6   # blue  – minor events


async def _fetch_arc_events() -> dict | None:
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(_ARC_API, headers=_ARC_HEADERS, timeout=aiohttp.ClientTimeout(total=10)) as r:
                if r.status != 200:
                    return None
                return await r.json()
    except Exception as e:
        print(f"[ArcEvents] fetch error: {e}")
        return None


def _arc_ends_in(current_hour: int) -> tuple[str, str]:
    """Return ('Ends in X min', 'HH:MM AM/PM') for the current event window."""
    import datetime
    now = datetime.datetime.utcnow()
    next_hour = now.replace(minute=0, second=0, microsecond=0) + datetime.timedelta(hours=1)
    mins_left = int((next_hour - now).total_seconds() / 60)
    time_str = next_hour.strftime("%-I:%M %p").replace("AM", "AM").replace("PM", "PM")
    return f"Ends in {mins_left} min", time_str


def _arc_time_label(hour: int, current_hour: int) -> str:
    """Return 'HH:MM AM (in X hours)' for a future hour."""
    import datetime
    now = datetime.datetime.utcnow()
    next_hour_dt = now.replace(minute=0, second=0, microsecond=0) + datetime.timedelta(hours=1)
    hours_ahead = (hour - current_hour) % 24
    if hours_ahead == 0:
        hours_ahead = 24
    target_dt = next_hour_dt + datetime.timedelta(hours=hours_ahead - 1)
    time_str = target_dt.strftime("%-I:%M %p")
    hours_label = "in 1 hour" if hours_ahead == 1 else f"in {hours_ahead} hours"
    return f"{time_str} ({hours_label})"


def _build_arc_embeds(data: dict) -> list[discord.Embed]:
    embeds: list[discord.Embed] = []
    current_hour: int = data.get("currentHour", 0)
    ends_in, ends_time = _arc_ends_in(current_hour)

    # --- Current active events ---
    for ev in data.get("currentEvents", []):
        cat = ev.get("eventCategory", "minor")
        color = _ARC_MAJOR_COLOR if cat == "major" else _ARC_MINOR_COLOR
        map_id = ev.get("mapId", "")
        embed = discord.Embed(
            title=ev.get("eventType", "Unknown Event"),
            description=(
                f"**{ev.get('mapName', 'Unknown Map')}**\n"
                f"{ends_in} • {ends_time}"
            ),
            color=color,
        )
        icon = ev.get("iconPath")
        if icon:
            embed.set_author(name=ev.get("eventType", ""), icon_url=icon)
        img = _MAP_IMAGES.get(map_id)
        if img:
            embed.set_thumbnail(url=img)
        embeds.append(embed)

    # --- Upcoming events ---
    upcoming = data.get("upcomingEvents", [])
    if upcoming:
        # Group by hour
        by_hour: dict[int, list[dict]] = {}
        for ev in upcoming:
            h = ev["hour"]
            by_hour.setdefault(h, []).append(ev)

        lines: list[str] = []
        for h in sorted(by_hour.keys()):
            time_label = _arc_time_label(h, current_hour)
            for ev in by_hour[h]:
                lines.append(f"`{time_label}` — **{ev['mapName']}**: {ev['eventType']}")

        # Split into chunks of ≤10 per embed to avoid 4096-char limit
        chunk_size = 10
        for i in range(0, len(lines), chunk_size):
            chunk = lines[i:i + chunk_size]
            future_embed = discord.Embed(
                title="📅 Future Events" if i == 0 else "\u200b",
                description="\n".join(chunk),
                color=0x2B2D31,
            )
            embeds.append(future_embed)

    # Footer on last embed
    import datetime
    if embeds:
        embeds[-1].set_footer(
            text=f"arctracker.io  •  Auto-updated  •  Today at {datetime.datetime.utcnow().strftime('%-I:%M %p')} UTC"
        )

    return embeds


class _ArcEventsView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)
        self.add_item(discord.ui.Button(
            label="Open Map Events",
            url=_ARC_SITE,
            style=discord.ButtonStyle.link,
            emoji="🗺️",
        ))

    @discord.ui.button(label="Refresh", style=discord.ButtonStyle.primary, emoji="🔄")
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer()
        data = await _fetch_arc_events()
        if data is None:
            await interaction.followup.send("❌ Could not reach arctracker.io right now.", ephemeral=True)
            return
        embeds = _build_arc_embeds(data)
        await interaction.edit_original_response(embeds=embeds, view=self)


@tree.command(name="arcevents", description="Show current and upcoming ARC Raiders map events")
@app_commands.guilds(
    discord.Object(id=1476769778948509861),
    discord.Object(id=1487218537796731103),
)
async def arc_events(interaction: discord.Interaction) -> None:
    await interaction.response.defer()
    data = await _fetch_arc_events()
    if data is None:
        await interaction.followup.send("❌ Could not reach arctracker.io right now. Try again shortly.", ephemeral=True)
        return
    embeds = _build_arc_embeds(data)
    await interaction.followup.send(embeds=embeds, view=_ArcEventsView())


# ---------------------------------------------------------------------------
# Member counter channels
# ---------------------------------------------------------------------------

_COUNTER_TYPES = {
    "members and bots": "total",
    "members only":     "members",
    "bots only":        "bots",
    "online members":   "online",
}

def _counter_db_setup() -> None:
    conn = _get_connection()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS counters (
                guild_id     INTEGER NOT NULL,
                channel_id   INTEGER NOT NULL,
                counter_type TEXT    NOT NULL,
                PRIMARY KEY (guild_id, channel_id)
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def _counter_load_all() -> list[tuple[int, int, str]]:
    conn = _get_connection()
    try:
        return conn.execute(
            "SELECT guild_id, channel_id, counter_type FROM counters"
        ).fetchall()
    finally:
        conn.close()


def _counter_save(guild_id: int, channel_id: int, counter_type: str) -> None:
    conn = _get_connection()
    try:
        conn.execute(
            """
            INSERT INTO counters (guild_id, channel_id, counter_type)
            VALUES (?, ?, ?)
            ON CONFLICT(guild_id, channel_id)
            DO UPDATE SET counter_type = excluded.counter_type
            """,
            (guild_id, channel_id, counter_type),
        )
        conn.commit()
    finally:
        conn.close()


def _counter_delete(guild_id: int, channel_id: int) -> None:
    conn = _get_connection()
    try:
        conn.execute(
            "DELETE FROM counters WHERE guild_id = ? AND channel_id = ?",
            (guild_id, channel_id),
        )
        conn.commit()
    finally:
        conn.close()


def _counter_label(guild: discord.Guild, counter_type: str) -> str:
    if counter_type == "total":
        count = guild.member_count or 0
        return f"👥 Total Members: {count:,}"
    if counter_type == "members":
        count = sum(1 for m in guild.members if not m.bot)
        return f"👤 Members: {count:,}"
    if counter_type == "bots":
        count = sum(1 for m in guild.members if m.bot)
        return f"🤖 Bots: {count:,}"
    if counter_type == "online":
        count = sum(
            1 for m in guild.members
            if m.status != discord.Status.offline and not m.bot
        )
        return f"🟢 Online: {count:,}"
    return f"👥 Members: {guild.member_count or 0:,}"


async def _counter_update_all() -> None:
    for guild_id, channel_id, counter_type in _counter_load_all():
        guild = bot.get_guild(guild_id)
        if guild is None:
            continue
        channel = guild.get_channel(channel_id)
        if channel is None or not isinstance(channel, discord.VoiceChannel):
            continue
        new_name = _counter_label(guild, counter_type)
        if channel.name == new_name:
            continue
        try:
            await channel.edit(name=new_name, reason="Counter update")
            print(f"[Counter] Updated {channel.name!r} in {guild.name}")
        except discord.Forbidden:
            print(f"[Counter] Missing permission to edit channel {channel_id} in {guild.name}")
        except discord.HTTPException as e:
            print(f"[Counter] HTTPException updating {channel_id}: {e}")


async def _counter_monitor_loop() -> None:
    await bot.wait_until_ready()
    _counter_db_setup()
    while not bot.is_closed():
        await _counter_update_all()
        await asyncio.sleep(600)  # update every 10 minutes (Discord rate limit)


# /counter command group -------------------------------------------------------

counter_group = app_commands.Group(
    name="counter",
    description="Manage member counter channels",
    guild_ids=[1476769778948509861, 1487218537796731103],
    default_permissions=discord.Permissions(manage_channels=True),
)


@counter_group.command(name="create", description="Create a new member counter channel")
@app_commands.describe(
    counter="What to count",
    channel="Existing voice channel to use as counter (leave blank to auto-create)",
)
@app_commands.choices(counter=[
    app_commands.Choice(name="members and bots", value="total"),
    app_commands.Choice(name="members only",     value="members"),
    app_commands.Choice(name="bots only",         value="bots"),
    app_commands.Choice(name="online members",    value="online"),
])
async def counter_create(
    interaction: discord.Interaction,
    counter: app_commands.Choice[str],
    channel: discord.VoiceChannel | None = None,
) -> None:
    assert interaction.guild is not None
    guild = interaction.guild
    await interaction.response.defer(ephemeral=True)

    label = _counter_label(guild, counter.value)

    if channel is None:
        # Create a new locked voice channel so nobody can join it
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(connect=False, view_channel=True)
        }
        try:
            channel = await guild.create_voice_channel(
                name=label,
                overwrites=overwrites,
                reason=f"Counter created by {interaction.user}",
            )
        except discord.Forbidden:
            await interaction.followup.send(
                "❌ I don't have permission to create voice channels.", ephemeral=True
            )
            return
    else:
        try:
            await channel.edit(name=label, reason=f"Counter set up by {interaction.user}")
        except discord.Forbidden:
            await interaction.followup.send(
                "❌ I don't have permission to edit that channel.", ephemeral=True
            )
            return

    _counter_save(guild.id, channel.id, counter.value)
    await interaction.followup.send(
        f"✅ Counter created! <#{channel.id}> will update every **10 minutes**.",
        ephemeral=True,
    )


@counter_group.command(name="remove", description="Stop tracking a counter channel")
@app_commands.describe(channel="The voice channel counter to remove")
async def counter_remove(
    interaction: discord.Interaction,
    channel: discord.VoiceChannel,
) -> None:
    assert interaction.guild is not None
    _counter_delete(interaction.guild.id, channel.id)
    await interaction.response.send_message(
        f"✅ Counter for <#{channel.id}> removed. The channel itself was **not** deleted.",
        ephemeral=True,
    )


tree.add_command(counter_group)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    bot.run(TOKEN)
