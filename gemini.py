"""Client for Google's Gemini Decisions API (gemini-decision-2).

Exposes the same evaluate() method as typesafe.AsyncTypeSafe, so the profiler works
with either provider. Every HTTP attempt goes through the QuotaGovernor.

Docs: https://ai.google.dev/gemini-api/docs/decisions-api
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Union

import httpx

from quota import QUESTION_OVERHEAD, REQUEST_OVERHEAD, QuotaGovernor, estimate_tokens
from typesafe import Choice, Noul, QuestionResult, TypeSafeEvaluationResponse

logger = logging.getLogger("gemini")

ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/decisions"
BLOCK_CODES = {"safety", "prohibited_content", "blocklist", "image_safety", "content_blocked"}

UsageCallback = Callable[[str, int, int], Awaitable[None]]


class GeminiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"Gemini API error {status}: {message}")
        self.status = status


class ContentBlocked(GeminiError):
    """Google's input safety filter refused the text, so there is no verdict for it."""


def build_questions(questions: List[Union[Choice, Noul]]) -> Dict[str, Any]:
    payload: Dict[str, Any] = {}
    for q in questions:
        item: Dict[str, Any] = {"instructions": q.description}
        if isinstance(q, Choice):
            item["type"] = "choice"
            item["criteria"] = dict(q.criteria) if q.criteria else {opt: "" for opt in q.options}
        else:
            item["type"] = "noul"
            if q.criteria:
                item["criteria"] = dict(q.criteria)
        payload[q.id] = item
    return payload


def estimate_request(state: str, questions: Dict[str, Any]) -> int:
    total = REQUEST_OVERHEAD + estimate_tokens(state)
    for q in questions.values():
        total += QUESTION_OVERHEAD + estimate_tokens(q["instructions"])
        for key, description in q.get("criteria", {}).items():
            total += estimate_tokens(f"{key}: {description}")
    return total


def _retry_after(resp: httpx.Response) -> float:
    try:
        return min(60.0, max(1.0, float(resp.headers["retry-after"])))
    except (KeyError, ValueError):
        match = re.search(r'"retryDelay"\s*:\s*"([\d.]+)s"', resp.text)
        return min(60.0, max(1.0, float(match.group(1)))) if match else 15.0


class AsyncGeminiDecisions:
    def __init__(
        self,
        api_key: str,
        governor: QuotaGovernor,
        model: str = "gemini-decision-2",
        timeout: float = 10.0,
        on_usage: Optional[UsageCallback] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self.model = model
        self.governor = governor
        self.on_usage = on_usage
        self._http = httpx.AsyncClient(
            timeout=timeout, headers={"x-goog-api-key": api_key}, transport=transport
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def evaluate(
        self,
        state: str,
        questions: List[Union[Choice, Noul]],
        model: Optional[str] = None,
        urgent: bool = True,
    ) -> TypeSafeEvaluationResponse:
        # A model name saved for the other provider must not be sent to Google.
        target = model if model and model.startswith("gemini-") else self.model
        payload = {"model": target, "input": state, "questions": build_questions(questions)}
        raw_estimate = estimate_request(state, payload["questions"])

        # One retry only: every attempt costs daily quota.
        for attempt in (1, 2):
            tokens = raw_estimate * self.governor.calibration
            while (wait := self.governor.delay(tokens, urgent)) > 0:
                await asyncio.sleep(wait)
            entry = self.governor.record(tokens)
            actual = 0
            try:
                resp = await self._http.post(ENDPOINT, json=payload)
                if resp.status_code == 200:
                    data = resp.json()
                    actual = int(data.get("usage", {}).get("total_input_tokens", 0))
                    self.governor.settle(entry, raw_estimate, actual)
                    return TypeSafeEvaluationResponse(
                        model=target,
                        questions={
                            key: QuestionResult(key, ans.get("type", "unknown"), ans)
                            for key, ans in data.get("answers", {}).items()
                        },
                        usage=data.get("usage", {}),
                    )
                error = self._to_error(resp)
            except httpx.TransportError as exc:
                error = GeminiError(0, f"{type(exc).__name__}: {exc}")
            finally:
                await self._report_usage(actual)

            retryable = error.status in (0, 429) or error.status >= 500
            if attempt == 2 or not retryable:
                raise error
            if error.status != 429:  # 429 already told the governor how long to wait
                await asyncio.sleep(1)
        raise AssertionError("unreachable")

    def _to_error(self, resp: httpx.Response) -> GeminiError:
        try:
            detail = resp.json().get("error", {})
        except ValueError:
            detail = {}
        if not isinstance(detail, dict):
            detail = {"message": str(detail)}
        message = str(detail.get("message") or resp.text)[:300]
        if resp.status_code == 400 and str(detail.get("code")).lower() in BLOCK_CODES:
            return ContentBlocked(400, message)
        if resp.status_code == 429:
            if re.search(r"per\s*day", resp.text, re.IGNORECASE):
                self.governor.mark_day_exhausted()
            else:
                self.governor.block(_retry_after(resp))
        return GeminiError(resp.status_code, message)

    async def _report_usage(self, tokens: int) -> None:
        if self.on_usage is None:
            return
        try:
            await self.on_usage(self.governor.day(), 1, tokens)
        except Exception as exc:
            logger.warning("Could not save API usage: %s", exc)
