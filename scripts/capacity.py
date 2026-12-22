"""Estimate how many Discord messages the configured Gemini limits can handle.

Usage: python scripts/capacity.py [average message length in characters]
Builds the same payloads the bot sends. Token counts are estimates.
"""

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
from classifier import _Item, build_batch_questions, build_state
from gemini import build_questions, estimate_request


def request_tokens(batch: int, length: int) -> int:
    text = ("could someone look at this when they get a chance " * 90)[:length]
    items = [_Item(text, False, False, (), 0.7, None, time.monotonic(), None) for _ in range(batch)]
    return estimate_request(build_state(items), build_questions(build_batch_questions(batch)))


def main() -> None:
    length = int(sys.argv[1]) if len(sys.argv) > 1 else 60
    print(f"Limits: {config.GEMINI_RPM} requests/min, {config.GEMINI_TPM:,} tokens/min, "
          f"{config.GEMINI_RPD:,} requests/day. Messages of {length} characters.\n")
    print(f"{'batch':>5} {'tokens/request':>15} {'peak msgs/min':>14} {'msgs/day':>10} {'24h avg/min':>12}")
    for batch in (1, 5, 10, config.MAX_BATCH_SIZE):
        tokens = request_tokens(batch, length)
        per_minute = min(config.GEMINI_RPM, config.GEMINI_TPM / tokens) * batch
        per_day = min(per_minute * 1440, config.GEMINI_RPD * batch)
        print(f"{batch:>5} {tokens:>15,} {per_minute:>14,.0f} {per_day:>10,.0f} {per_day / 1440:>12,.0f}")


if __name__ == "__main__":
    main()
