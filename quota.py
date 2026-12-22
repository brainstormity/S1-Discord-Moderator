"""Keeps the bot inside the Gemini API's per-project rate limits.

Google applies three limits at once: requests per minute, input tokens per minute,
and requests per day (reset at midnight Pacific). The defaults in config.py are the
published free-tier numbers for gemini-decision-2.
"""

from __future__ import annotations

import datetime
import time
from collections import deque
from typing import Callable, Deque, List, Optional
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")

# Overheads fitted to the token counts in Google's Decisions API examples. They only
# need to be roughly right: `calibration` corrects them from real usage numbers.
REQUEST_OVERHEAD = 45
QUESTION_OVERHEAD = 37

NORMAL_SHARE = 0.95  # The last 5% of the day is reserved for urgent checks.
SAFETY = 0.9  # Per-minute headroom, because our window and Google's never line up exactly.


class QuotaExhausted(Exception):
    """Today's request quota is used up."""


def estimate_tokens(text: str) -> int:
    """Roughly 4 ASCII characters per token; other scripts are counted as 1 each."""
    ascii_chars = sum(1 for ch in text if ch < "\x80")
    return ascii_chars // 4 + (len(text) - ascii_chars) + 1


class QuotaGovernor:
    def __init__(
        self, rpm: int, tpm: int, rpd: int, clock: Callable[[], float] = time.time
    ) -> None:
        self.rpm, self.tpm, self.rpd = rpm, tpm, rpd
        self.clock = clock
        self.calibration = 1.0
        self.used_today = 0
        self._day = self.day()
        self._blocked_until = 0.0
        self._window: Deque[List[float]] = deque()  # [timestamp, tokens]

    def day(self) -> str:
        return datetime.datetime.fromtimestamp(self.clock(), PACIFIC).date().isoformat()

    def reset_at(self) -> float:
        """Unix time of the next midnight in Pacific time."""
        now = datetime.datetime.fromtimestamp(self.clock(), PACIFIC)
        midnight = datetime.datetime.combine(
            now.date() + datetime.timedelta(days=1), datetime.time(), PACIFIC
        )
        return midnight.timestamp()

    def restore(self, used_today: int) -> None:
        """Load today's count after a restart, so restarting cannot overspend the quota."""
        self._roll()
        self.used_today = max(self.used_today, used_today)

    def _roll(self) -> None:
        now = self.clock()
        while self._window and self._window[0][0] <= now - 60:
            self._window.popleft()
        if self.day() != self._day:
            self._day = self.day()
            self.used_today = 0

    def tokens_last_minute(self) -> int:
        self._roll()
        return int(sum(entry[1] for entry in self._window))

    def requests_last_minute(self) -> int:
        self._roll()
        return len(self._window)

    def delay(self, tokens: float, urgent: bool = False) -> float:
        """Seconds until a request of this size is allowed. 0 means go now."""
        self._roll()
        if self.used_today >= (self.rpd if urgent else self.rpd * NORMAL_SHARE):
            raise QuotaExhausted("Daily AI request quota is used up")
        now = self.clock()
        wait = max(0.0, self._blocked_until - now)
        max_requests = max(1, int(self.rpm * SAFETY))
        max_tokens = self.tpm * SAFETY
        tokens = min(tokens, max_tokens)

        excess_requests = len(self._window) + 1 - max_requests
        excess_tokens = sum(entry[1] for entry in self._window) + tokens - max_tokens
        for sent_at, spent in self._window:
            if excess_requests <= 0 and excess_tokens <= 0:
                break
            excess_requests -= 1
            excess_tokens -= spent
            wait = max(wait, sent_at + 60 - now + 0.01)
        return wait

    def record(self, tokens: float) -> List[float]:
        """Count a request as sent. Returns the entry so settle() can correct it."""
        self._roll()
        entry = [self.clock(), float(tokens)]
        self._window.append(entry)
        self.used_today += 1
        return entry

    def settle(self, entry: List[float], raw_estimate: float, actual: int) -> None:
        """Replace an estimate with the token count the API reported."""
        if actual <= 0 or raw_estimate <= 0:
            return
        entry[1] = float(actual)
        ratio = min(4.0, max(0.25, actual / raw_estimate))
        self.calibration = 0.8 * self.calibration + 0.2 * ratio

    def block(self, seconds: float) -> None:
        self._blocked_until = max(self._blocked_until, self.clock() + seconds)

    def mark_day_exhausted(self) -> None:
        self._roll()
        self.used_today = max(self.used_today, self.rpd)

    def pace_interval(self) -> float:
        """Minimum gap between routine requests so the quota lasts until midnight Pacific.

        0 while usage is on schedule. Once ahead of schedule, the remaining requests are
        spread evenly over the rest of the day (about 9 seconds apart on the free tier).
        """
        self._roll()
        budget = self.rpd * NORMAL_SHARE
        left = max(1.0, self.reset_at() - self.clock())
        elapsed = max(0.0, 1 - left / 86400)
        if self.used_today <= budget * (elapsed + 0.10 * (1 - elapsed)):
            return 0.0
        return min(20.0, left / max(1.0, budget - self.used_today))
