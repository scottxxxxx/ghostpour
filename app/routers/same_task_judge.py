"""Same-task judge for Shoulder Surf (Scott, 2026-12-09: "build it for every plan").

The phone flags a meeting report's action item when it is the same piece of
work as a task the person already has ("investigate the camera problem"
beside a commitment worded differently). Flag only, never merge. The phone
judges each pair with Apple's on-device model first; this route is the
fallback when the device has no Apple Intelligence or the language is one
the device judges poorly.

Jev answers each pair as a three-way CHOICE (same, different, unsure) with
a confidence, because a bare yes/no is weak on fine distinctions (the
September spike). Under the served floor, unsure, a language Jev has not
been checked in, Jev down, or the breaker open: `same` is null, and null
means do not flag. Only the two task strings and the language are sent:
Jev is a separate processor, so no owner, meeting or account text goes.

Metered like chat: the allowance gate runs before any call (an exhausted
account gets nulls and `budget_exhausted`, never an error the phone has to
handle), each call writes one usage_log row and its cost reaches the
account meter, and every Jev attempt writes a typesafe_calls row with no
user text in it.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from datetime import datetime, timezone

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.config import get_settings
from app.database import get_db
from app.dependencies import get_current_user
from app.models.user import UserRecord
from app.services import typesafe_judge as tj

logger = logging.getLogger("ghostpour.same_task_judge")
router = APIRouter()

SLUG = "same-task-judge"
CALL_TYPE = "same_task_judge"
JUDGMENT = "same_task"
# What one pair costs to ask, before Jev says: the two strings plus the
# question's own text, at chars/4. Used only for the pre-call gate.
QUESTION_OVERHEAD_TOKENS = 220

QUESTIONS = {
    "same": {
        "type": "choice",
        "instructions": (
            "`task_a` and `task_b` are two to-do items from the same person's work, "
            "written in `language`. Are they the same piece of work, so that doing "
            "one would also get the other done? Judge the work itself, not the "
            "wording: different verbs, detail or phrasing can still be the same task."),
        "criteria": {
            "same": ("Both describe one piece of work. Example: 'investigate the camera "
                     "problem' and 'look into why the camera keeps failing'."),
            "different": ("They are separate pieces of work, even if related: different "
                          "objects, different steps, or one is only part of the other's "
                          "topic. Example: 'order the new camera' and 'fix the camera "
                          "mount'."),
            "unsure": "The items are too vague or too short to tell.",
        },
    },
}


class Pair(BaseModel):
    key: str = Field(min_length=1, max_length=120)
    a: str = Field(min_length=1)
    b: str = Field(min_length=1)
    language: str | None = None


class JudgeRequest(BaseModel):
    pairs: list[Pair] = Field(min_length=1)


def _config(request: Request) -> dict:
    cfg = (request.app.state.remote_configs or {}).get(SLUG)
    return cfg if isinstance(cfg, dict) else {}


def _lang(value: str | None) -> str:
    return (value or "en").strip().lower().replace("_", "-").split("-")[0] or "en"


def _verdict(body: dict | None, floor: float) -> tuple[bool | None, str | None, float | None]:
    """(same, label, confidence). `same` is None unless Jev was sure enough."""
    if not body:
        return None, None, None
    answer = (body.get("answers") or {}).get("same") or {}
    label = answer.get("choice")
    try:
        conf = float(answer.get("confidence"))
    except (TypeError, ValueError):
        return None, label, None
    if conf < floor or label not in ("same", "different"):
        return None, label, conf
    return label == "same", label, conf


async def _judge_one(api_key: str, pair: Pair) -> tuple[dict | None, dict]:
    state = {"task_a": pair.a, "task_b": pair.b, "language": _lang(pair.language)}
    return await tj.guarded_ask(api_key, state, QUESTIONS, judgment=JUDGMENT, mode="primary")


@router.post("/judge/same-task")
async def judge_same_task(
    body: JudgeRequest,
    request: Request,
    user: UserRecord = Depends(get_current_user),
    db: aiosqlite.Connection = Depends(get_db),
):
    cfg = _config(request)
    if cfg.get("enabled") is not True:
        raise HTTPException(status_code=403, detail={
            "code": "same_task_judge_off", "message": "The same-task judge is not on."})
    max_pairs = int(cfg.get("max_pairs") or 10)
    max_chars = int(cfg.get("max_chars") or 400)
    if len(body.pairs) > max_pairs:
        raise HTTPException(status_code=422, detail={
            "code": "too_many_pairs", "max_pairs": max_pairs})
    keys = [p.key for p in body.pairs]
    if len(set(keys)) != len(keys):
        raise HTTPException(status_code=422, detail={"code": "duplicate_keys"})
    if any(len(p.a) > max_chars or len(p.b) > max_chars for p in body.pairs):
        raise HTTPException(status_code=422, detail={
            "code": "task_too_long", "max_chars": max_chars})
    floor = float(cfg.get("confidence_floor") or 0.7)
    languages = {_lang(x) for x in (cfg.get("languages") or ["en"])}

    results = {p.key: {"key": p.key, "same": None, "verdict": None, "confidence": None}
               for p in body.pairs}
    to_ask = [p for p in body.pairs if _lang(p.language) in languages]
    for p in body.pairs:
        if p not in to_ask:
            results[p.key]["reason"] = "language"
    out = {"results": [results[k] for k in keys]}

    api_key = get_settings().typesafe_api_key
    if not to_ask:
        return out
    if not api_key:
        for p in to_ask:
            results[p.key]["reason"] = "unavailable"
        return out

    # The allowance gate, as chat runs it, before anything is spent.
    from app.services.allowance import effective_monthly_limit
    from app.services.budget_gate import would_exceed_budget
    tier = request.app.state.tier_config.tiers.get(user.effective_tier)
    limit = effective_monthly_limit(user, tier) if tier else -1
    if limit != -1:
        row = await (await db.execute(
            "SELECT monthly_used_usd FROM users WHERE id = ?", (user.id,))).fetchone()
        used = float((row[0] if row else 0) or 0)
        est_tokens = sum((len(p.a) + len(p.b) + 3) // 4 + QUESTION_OVERHEAD_TOKENS
                         for p in to_ask)
        if used >= limit or would_exceed_budget(
                used, est_tokens * tj.USD_PER_INPUT_TOKEN, limit):
            for p in to_ask:
                results[p.key]["reason"] = "budget"
            out["budget_exhausted"] = True
            return out

    app_id = getattr(request.state, "app_id", None)
    start = time.monotonic()
    answered = await asyncio.gather(*(_judge_one(api_key, p) for p in to_ask))
    elapsed_ms = int((time.monotonic() - start) * 1000)

    tokens = 0
    for p, (jev_body, jev_row) in zip(to_ask, answered):
        same, label, conf = _verdict(jev_body, floor)
        results[p.key].update(same=same, verdict=label, confidence=conf)
        if jev_body is None:
            results[p.key]["reason"] = jev_row.get("outcome") or "error"
        elif same is None:
            results[p.key]["reason"] = "not_sure"
            jev_row["outcome"] = "low_confidence"
        jev_row["confidence"] = conf
        tokens += int(jev_row.get("input_tokens") or 0)
        tj.record_later(jev_row, app_id)

    cost = round(tokens * tj.USD_PER_INPUT_TOKEN, 8)
    answered_any = any(b is not None for b, _ in answered)
    await db.execute(
        """INSERT INTO usage_log (id, user_id, app_id, provider, model, input_tokens,
               output_tokens, estimated_cost_usd, request_timestamp, response_time_ms,
               status, call_type, metadata)
           VALUES (?, ?, ?, 'typesafe', ?, ?, 0, ?, ?, ?, ?, ?, ?)""",
        (str(uuid.uuid4()), user.id, app_id, tj.MODEL, tokens, cost,
         datetime.now(timezone.utc).isoformat(), elapsed_ms,
         "success" if answered_any else "error", CALL_TYPE,
         json.dumps({"pairs": len(body.pairs), "asked": len(to_ask)})))
    if cost > 0 and tier is not None:
        await request.app.state.usage_tracker.record_cost(
            db, user.id, cost, tier, user=user, app_id=app_id)
    await db.commit()
    return out
