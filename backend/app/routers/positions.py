"""Pozisyon gözetimi, excursion, refleksiyon ve LLM inceleme uçları."""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, HTTPException, Query
from pydantic import BaseModel, Field

from app import database, position_supervisor
from app.api_common import rate_limit

router = APIRouter(prefix="/api", tags=["positions"])


@router.get("/positions/excursions")
async def positions_excursions(days: int = Query(30, ge=1, le=365)):
    rows = await database.list_position_excursions(since_ts=time.time() - days * 86400)
    return {"days": days, "stats": position_supervisor.excursion_stats(rows), "rows": rows[:100]}


def summarize_supervisor_log(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Saf fonksiyon: pozisyon gözetim günlüğü için KPI özeti."""
    applied_count = 0
    proposal_count = 0
    by_action: Dict[str, int] = {}
    by_symbol: Dict[str, int] = {}
    for r in rows or []:
        action = str(r.get("action") or "unknown")
        symbol = str(r.get("symbol") or "?")
        kind = str(r.get("kind") or "")
        mode = str(r.get("mode") or "")
        by_action[action] = by_action.get(action, 0) + 1
        by_symbol[symbol] = by_symbol.get(symbol, 0) + 1
        if kind == "llm_applied" or mode == "act" or action.startswith("komut:"):
            applied_count += 1
        if kind == "llm_proposal" or mode == "proposal_only":
            proposal_count += 1
    return {
        "total": len(rows or []),
        "applied_count": applied_count,
        "proposal_count": proposal_count,
        "by_action": dict(sorted(by_action.items(), key=lambda kv: -kv[1])),
        "by_symbol": dict(sorted(by_symbol.items(), key=lambda kv: -kv[1])),
    }


@router.get("/positions/supervisor-log")
async def positions_supervisor_log(days: int = Query(7, ge=1, le=90), limit: int = Query(200, ge=1, le=1000)):
    rows = await database.list_supervisor_events(since_ts=time.time() - days * 86400, limit=limit)
    try:
        reflections = await database.list_position_reflections(since_ts=time.time() - days * 86400, limit=200)
    except Exception:  # noqa: BLE001
        reflections = []
    return {
        "days": days,
        "count": len(rows),
        "events": rows,
        "rows": rows,
        "summary": summarize_supervisor_log(rows),
        "scorecard": position_supervisor.summarize_doctor_scorecard(reflections),
    }


@router.get("/positions/reflections")
async def positions_reflections(
    days: int = Query(30, ge=1, le=365),
    symbol: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=500),
):
    reflections = await database.list_position_reflections(
        symbol=symbol,
        since_ts=time.time() - days * 86400,
        limit=limit,
    )
    return {
        "days": days,
        "scorecard": position_supervisor.summarize_doctor_scorecard(reflections),
        "reflections": reflections,
    }


class SupervisorToggleRequest(BaseModel):
    mode: Optional[str] = Field(None, pattern="^(off|log|act)$")
    llm_enabled: Optional[bool] = None
    cooldown_min: Optional[int] = Field(None, ge=5, le=120)


class PositionReviewRequest(BaseModel):
    apply: Optional[bool] = None


class ApplyProposalsRequest(BaseModel):
    proposals: List[Dict[str, Any]] = Field(default_factory=list)


@router.get("/positions/supervisor-status")
async def positions_supervisor_status():
    from app.routers import forex as fx
    return position_supervisor.get_supervisor_status(fx._AUTO_SETTINGS)


@router.post("/positions/supervisor-toggle")
async def positions_supervisor_toggle(payload: SupervisorToggleRequest):
    from app.routers import forex as fx
    changes = {}
    if payload.mode is not None:
        changes["position_supervisor_mode"] = payload.mode
    if payload.llm_enabled is not None:
        changes["position_supervisor_llm_enabled"] = bool(payload.llm_enabled)
    if payload.cooldown_min is not None:
        changes["position_supervisor_llm_cooldown_min"] = int(payload.cooldown_min)
    if changes:
        await fx.update_forex_auto_paper_settings(changes)
    return position_supervisor.get_supervisor_status(fx._AUTO_SETTINGS)


@router.post("/positions/llm-review")
@router.post("/positions/review")
async def positions_llm_review(
    apply: bool = Query(False),
    body: Optional[PositionReviewRequest] = Body(default=None),
):
    """LLM'e açık pozisyonlar için değerlendirme yaptırır; apply=True ise doğrulanmış komutları MT5 kuyruğuna ekler."""
    if not rate_limit("positions_llm_review", rate_per_sec=0.05, burst=2):
        raise HTTPException(status_code=429, detail="Çok sık istendi, biraz bekleyin")
    from app.routers import forex as fx
    should_apply = body.apply if (body is not None and body.apply is not None) else apply
    try:
        return await position_supervisor.review_positions(fx._AUTO_SETTINGS, apply=should_apply)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"LLM önerisi alınamadı: {type(exc).__name__}")


@router.post("/positions/apply-proposals")
async def positions_apply_proposals(payload: ApplyProposalsRequest):
    """Seçilen/toplu AI Pozisyon Doktoru önerilerini MT5 komut kuyruğuna ekler."""
    from app.routers import forex as fx
    return await position_supervisor.apply_proposals(payload.proposals, fx._AUTO_SETTINGS)
