# -*- coding: utf-8 -*-
"""后台 AI 设置管理接口（一期）
功能：
- /admin/ai/settings   列表 + 按 key 分组（model / prompt / param）
- PUT 单条保存（自动存 snapshot）
- /admin/ai/settings/{key}/snapshots 变更历史
- /admin/ai/settings/{key}/rollback   回滚到某版本
- /admin/ai/test-connection          连通性测试（对某个 model 发一条空对话看是否 200）
- /admin/ai/prompt/chat-system/try   试运行 Prompt（喂一条示例输入 → 返回 LLM 回复）
"""
from typing import List, Optional

import json as _json
import logging

from fastapi import APIRouter, Depends, HTTPException, Body
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, require_role
from app.database import get_db
from app.models.user import SysUser
from app.services import ai_setting_service as svc
from app.utils.response import ApiResponse

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/ai/settings", tags=["后台：AI 设置"])

AdminRole = Depends(require_role("admin", "ops"))


class SettingIn(BaseModel):
    value: Optional[str] = None     # text / json 存原文本，number / bool 也存字符串（解析交给后端）
    remark: Optional[str] = None


# ============= 列表 =============

@router.get("", summary="AI 设置全量列表（按 idx_set 分组）")
def list_settings(db: Session = Depends(get_db), _: SysUser = AdminRole):
    rows = svc.list_all(db)
    # 按 idx_set 分组返回，前端四个 tab 直接渲染
    grouped: dict = {"model": [], "prompt": [], "param": []}
    for r in rows:
        g = r.get("idx_set") or "other"
        grouped.setdefault(g, []).append(r)
    return ApiResponse.ok({"groups": grouped, "flat": rows})


# ============= Prompt 漂移检测 + 重置为源码默认 =============

@router.get("/prompt-drift", summary="检测 DB Prompt 与源码默认值的差异")
def prompt_drift(db: Session = Depends(get_db), _: SysUser = AdminRole):
    """返回与源码默认值不一致的 prompt.* key，便于发现「改了代码却没生效」。"""
    drifted = svc.check_prompt_drift(db)
    return ApiResponse.ok({"drifted": drifted, "count": len(drifted)})


@router.post("/{key:path}/reset", summary="把某条 Prompt 重置为源码默认值")
def reset_setting(key: str, db: Session = Depends(get_db),
                  user: SysUser = Depends(get_current_user)):
    """仅支持 prompt.*（有源码常量可对照的项）。重置前自动存快照，可回滚。"""
    defaults = svc.code_prompt_defaults()
    if key not in defaults:
        raise HTTPException(400, f"{key} 没有可用的源码默认值（仅支持 prompt.*）")
    try:
        svc.update_one(db, key, defaults[key], user.id, user.username, remark="重置为源码默认")
    except KeyError:
        raise HTTPException(404, f"setting {key} 不存在")
    return ApiResponse.ok({"key": key, "reset": True})


# ============= 保存（单条） =============

@router.put("/{key:path}", summary="保存某条设置（自动入快照 + 清缓存立即生效）")
def save_setting(key: str, payload: SettingIn, db: Session = Depends(get_db),
                 user: SysUser = Depends(get_current_user)):
    from app.models.ai_setting import AISetting
    try:
        row = db.query(AISetting).filter(AISetting.setting_key == key).first()
        if not row:
            raise HTTPException(404, f"setting {key} 不存在")

        new_val = payload.value
        if row.value_type == "json" and new_val is not None and new_val.strip():
            try:
                _json.loads(new_val)
            except _json.JSONDecodeError as e:
                raise HTTPException(400, f"JSON 不合法：{e}")
        svc.update_one(db, key, new_val, user.id, user.username, payload.remark)
        return ApiResponse.ok({"key": key})
    except HTTPException:
        raise
    except KeyError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        logger.exception("[admin_ai] save_setting 失败")
        raise HTTPException(500, f"保存失败：{str(e)[:120]}")


# ============= AI 兜底提取总开关 =============
# 待审核页面用：关闭后新入库标讯不再调 AI，统一进待审核人工处理

switch_router = APIRouter(prefix="/admin/ai", tags=["后台：AI 提取开关"])

_EXTRACT_SWITCH_KEY = "param.ai_extract_enabled"


class ExtractSwitchIn(BaseModel):
    enabled: bool


@switch_router.get("/extract-switch", summary="读取 AI 提取总开关")
def get_extract_switch(_: SysUser = AdminRole):
    return ApiResponse.ok({"enabled": bool(svc.get(_EXTRACT_SWITCH_KEY, True))})


@switch_router.put("/extract-switch", summary="设置 AI 提取总开关（关→统一转人工）")
def set_extract_switch(payload: ExtractSwitchIn, db: Session = Depends(get_db),
                       user: SysUser = Depends(get_current_user)):
    from app.models.ai_setting import AISetting
    new_val = "1" if payload.enabled else "0"
    row = db.query(AISetting).filter(AISetting.setting_key == _EXTRACT_SWITCH_KEY).first()
    if not row:
        # 首次使用：直接建行（默认值不落库，这里补上便于审计/回滚）
        db.add(AISetting(
            setting_key=_EXTRACT_SWITCH_KEY,
            value=new_val,
            value_type="bool",
            remark="AI 兜底提取总开关（关：统一转人工审核）",
            idx_set="param",
            updated_by=user.id,
        ))
        db.commit()
        svc.invalidate(_EXTRACT_SWITCH_KEY)
    else:
        svc.update_one(db, _EXTRACT_SWITCH_KEY, new_val, user.id, user.username,
                       remark=payload and "后台待审核页开关" or None)
    return ApiResponse.ok({"enabled": payload.enabled})


# ============= 强制 AI：批量转 AI（待审核页一键转AI） =============

@switch_router.post("/batch-force-ai", summary="一键转AI：批量对所有待审核标讯强制 AI 补提取")
def batch_force_ai(db: Session = Depends(get_db), _: SysUser = AdminRole):
    """遍历所有 status=0 的待审核标讯，对每条强制走规则+源站专用+AI 兜底（不等开关）。
    返回统计：total / ok / failed / updated_fields_count。
    """
    import re as _re
    from app.models.bid import BidInfo, BidSource
    from app.services.data_clean import extract_fields_from_text, is_result_notice
    from app.services.source_specs import fill_gaps_via_spec
    from app.services.ai_extract import missing_fields, ai_extract_missing

    FIELDS = ("tenderee", "agency", "budget", "deadline", "winner_unit",
              "win_amount", "project_code", "region_code")

    pending = db.query(BidInfo).filter(BidInfo.status == 0).all()
    total = len(pending)
    ok_count = 0
    fail_count = 0
    total_updated = 0
    details = []

    for b in pending:
        ct = b.content_text or ""
        if not ct:
            fail_count += 1
            details.append({"id": b.id, "msg": "正文为空"})
            continue

        current = {k: getattr(b, k, None) for k in FIELDS}
        merged = dict(current)

        # 规则 + 源站专用
        try:
            conn = db.get_bind().raw_connection()
            try:
                extra = extract_fields_from_text(b.title or "", ct,
                                                  conn=conn.cursor(), current=merged,
                                                  html_content=b.content)
                merged.update(extra)
            finally:
                try: conn.close()
                except Exception: pass
        except Exception as e:
            logger.warning("[batch-force] 规则提取失败 id=%s err=%s", b.id, str(e)[:120])

        if b.source_id:
            src = db.query(BidSource).filter(BidSource.id == b.source_id).first()
            if src:
                try:
                    spec = fill_gaps_via_spec(
                        src.code, b.content or ct, merged,
                        allow_winner=is_result_notice(b.title or "", ct))
                    merged.update(spec)
                except Exception as e:
                    logger.warning("[batch-force] 源站专用失败 id=%s err=%s", b.id, str(e)[:120])

        # 强制 AI
        miss = missing_fields({**merged, "content_text": ct})
        ai_ok = True
        if miss:
            try:
                ai_vals, ai_ok = ai_extract_missing(b.title or "", ct, miss)
                if ai_ok:
                    b.ai_processed = 1
                    for f in ("tenderee", "winner_unit", "win_amount"):
                        if ai_vals.get(f) is not None:
                            merged[f] = ai_vals[f]
            except Exception as e:
                ai_ok = False
                logger.warning("[batch-force] AI 调用异常 id=%s err=%s", b.id, str(e)[:120])

        updated = {}
        for k, v in merged.items():
            if v and current.get(k) in (None, "", 0):
                setattr(b, k, v)
                updated[k] = v
        total_updated += len(updated)

        # AI ok → 直接过
        if ai_ok:
            ok_count += 1
            b.status = 1
            details.append({"id": b.id, "updated": len(updated), "fields": list(updated.keys()), "auto_approved": True})
        else:
            fail_count += 1
            details.append({"id": b.id, "updated": len(updated), "ai_ok": False})

    db.commit()
    return ApiResponse.ok({
        "total": total,
        "ok": ok_count,
        "failed": fail_count,
        "updated_fields": total_updated,
        "details": details[:200],  # 最多返回 200 条明细，避免 payload 过大
    })


# ============= 历史 + 回滚 =============

@router.get("/{key:path}/snapshots", summary="某条设置的变更历史（最近 20 条）")
def list_snapshots(key: str, db: Session = Depends(get_db), _: SysUser = AdminRole):
    return ApiResponse.ok(svc.list_snapshots(db, key, 20))


@router.post("/{key:path}/rollback", summary="回滚到某快照（传 snapshot_id）")
def rollback_setting(key: str, payload: dict = Body(...), db: Session = Depends(get_db),
                     user: SysUser = Depends(get_current_user)):
    """payload 需含 snapshot_id（int）。"""
    snap_id = payload.get('snapshot_id')
    if snap_id is None:
        raise HTTPException(400, '缺少 snapshot_id')
    try: snap_id = int(snap_id)
    except (TypeError, ValueError): raise HTTPException(400, 'snapshot_id 必须是整数')
    from app.models.ai_setting import AISettingSnapshot
    snap = db.query(AISettingSnapshot).filter(AISettingSnapshot.id == snap_id).first()
    if not snap or snap.setting_key != key:
        raise HTTPException(404, "快照不存在或 key 不匹配")
    try:
        svc.update_one(db, key, snap.old_value, user.id, user.username, remark=f"回滚到 #{snap_id}")
    except KeyError:
        raise HTTPException(404, f"setting {key} 不存在")
    return ApiResponse.ok({"key": key, "rolled_back_to": snap_id})


# ============= 连通性测试 =============

class ConnTestIn(BaseModel):
    provider: Optional[str] = None  # 不传则从 DB 当前 model.chat_system 取
    base_url: str
    api_key: str
    model: str
    temperature: float = 0.0
    timeout: float = 15.0


@router.post("/test-connection", summary="连通性测试：打一条 ping 看模型是否可用")
async def test_connection(payload: ConnTestIn, _: SysUser = AdminRole):
    """直接打 /chat/completions，15s 超时。返回 ok+延迟ms / 失败原因。"""
    import asyncio
    import httpx

    url = f"{payload.base_url.rstrip('/')}/chat/completions"
    headers = {
        "Authorization": f"Bearer {payload.api_key}",
        "Content-Type": "application/json",
    }
    body = {
        "model": payload.model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 4,
        "temperature": payload.temperature,
    }
    import time as _t
    t0 = _t.monotonic()
    try:
        async with httpx.AsyncClient(timeout=payload.timeout) as client:
            r = await client.post(url, headers=headers, json=body)
        latency_ms = int((_t.monotonic() - t0) * 1000)
        if r.status_code == 200:
            try:
                content = (r.json().get("choices") or [{}])[0].get("message", {}).get("content", "")
            except Exception:
                content = r.text[:80]
            return ApiResponse.ok({
                "ok": True,
                "latency_ms": latency_ms,
                "model": payload.model,
                "preview": content[:80],
            })
        if r.status_code in (401, 403):
            return ApiResponse.ok({"ok": False, "reason": "鉴权失败（API Key 不对）",
                                   "latency_ms": latency_ms})
        if r.status_code == 404:
            return ApiResponse.ok({"ok": False, "reason": "模型不存在或 base_url 错（404）",
                                   "latency_ms": latency_ms})
        return ApiResponse.ok({"ok": False, "reason": f"HTTP {r.status_code}: {r.text[:200]}",
                               "latency_ms": latency_ms})
    except (httpx.TimeoutException, httpx.ConnectError, httpx.ConnectTimeout) as e:
        return ApiResponse.ok({"ok": False, "reason": f"网络/超时：{str(e)[:120]}"})
    except Exception as e:
        return ApiResponse.ok({"ok": False, "reason": f"异常：{str(e)[:120]}"})


# ============= Prompt 试运行 =============

class PromptTryIn(BaseModel):
    setting_key: str   # 哪个 Prompt（prompt.chat_system / prompt.push_generate / prompt.extract_ai）
    input_text: str    # 喂给模型的示例输入


@router.post("/prompt/try", summary="Prompt 试运行（admin 后台直接看 LLM 回复）")
async def prompt_try(payload: PromptTryIn, _: SysUser = AdminRole):
    from app.services.llm import achat, LLMError

    if payload.setting_key not in ("prompt.chat_system", "prompt.push_generate", "prompt.extract_ai"):
        raise HTTPException(400, f"不支持的 setting_key: {payload.setting_key}")

    prompt_text = svc.get(payload.setting_key)
    if not prompt_text:
        raise HTTPException(400, "Prompt 为空，先保存一下再试")

    # 拿 chat_system 的 model 配置（其他 prompt 用通用 chat 测试即可）
    model_cfg = svc.get("model.chat_system") or {}
    base_url = model_cfg.get("base_url") or svc._DEFAULTS["model.chat_system"]["base_url"]
    api_key = model_cfg.get("api_key") or ""
    model = model_cfg.get("model") or svc._DEFAULTS["model.chat_system"]["model"]

    # 把 api_key 临时注入 settings（或直接手拼 httpx）
    # achat 走 settings 全局，这里用更简单的方式：临时 patch settings.deepseek_*
    from app.config import settings as app_settings
    orig_key = app_settings.deepseek_api_key
    orig_url = app_settings.deepseek_base_url
    orig_model = app_settings.deepseek_model
    app_settings.deepseek_api_key = api_key
    app_settings.deepseek_base_url = base_url
    app_settings.deepseek_model = model
    try:
        result = await achat(
            [{"role": "system", "content": prompt_text},
             {"role": "user", "content": payload.input_text}],
            max_tokens=800,
            timeout=30,
            temperature=0.0,
            tag="admin_prompt_try",
        )
        return ApiResponse.ok({
            "content": result.content,
            "latency_ms": result.latency_ms,
            "model": result.model,
            "usage": result.usage,
        })
    except LLMError as e:
        return ApiResponse.ok({"error": True, "kind": e.kind,
                               "message": str(e)[:200]})
    finally:
        app_settings.deepseek_api_key = orig_key
        app_settings.deepseek_base_url = orig_url
        app_settings.deepseek_model = orig_model


# ================================================================ #
#  AI 用量统计（成本评估）：日 / 周 / 月 + 30 天趋势 + 按功能拆分
# ================================================================ #

usage_router = APIRouter(prefix="/admin/ai", tags=["后台：AI 用量"])

# DeepSeek（deepseek-chat）计费估算（元 / 百万 token）。仅用于后台展示，不影响实际计费。
# 输入按缓存未命中价；缓存命中价更低，此处不单独区分。
PRICE_INPUT_PER_M = 2.0
PRICE_OUTPUT_PER_M = 3.0


def _agg(db, start, end=None):
    """聚合 [start, end) 区间的调用次数与 token 数。"""
    from sqlalchemy import func
    from app.models.ai_usage import AIUsageLog
    q = db.query(
        func.count(AIUsageLog.id),
        func.coalesce(func.sum(AIUsageLog.prompt_tokens), 0),
        func.coalesce(func.sum(AIUsageLog.completion_tokens), 0),
    ).filter(AIUsageLog.created_at >= start)
    if end is not None:
        q = q.filter(AIUsageLog.created_at < end)
    calls, pt, ct = q.one()
    pt, ct = int(pt or 0), int(ct or 0)
    return {
        "calls": int(calls or 0),
        "prompt_tokens": pt,
        "completion_tokens": ct,
        "total_tokens": pt + ct,
        "est_cost": round(pt / 1e6 * PRICE_INPUT_PER_M + ct / 1e6 * PRICE_OUTPUT_PER_M, 4),
    }


def _period_starts():
    from datetime import date, datetime, timedelta
    now = datetime.now()
    today0 = datetime(now.year, now.month, now.day)
    week0 = today0 - timedelta(days=today0.weekday())      # 周一 00:00
    month0 = datetime(now.year, now.month, 1)              # 本月 1 日 00:00
    return today0, week0, month0, now


@usage_router.get("/usage", summary="AI 用量统计（今日/本周/本月 + 30 天趋势 + 按功能）")
def ai_usage_stats(db: Session = Depends(get_db), _: SysUser = AdminRole):
    from sqlalchemy import func
    from app.models.ai_usage import AIUsageLog

    today0, week0, month0, now = _period_starts()

    summary = {
        "today": _agg(db, today0),
        "week": _agg(db, week0),
        "month": _agg(db, month0),
    }

    # 近 30 天逐日
    from datetime import timedelta
    start30 = (today0 - timedelta(days=29))
    rows = (
        db.query(
            func.date(AIUsageLog.created_at).label("d"),
            func.count(AIUsageLog.id),
            func.coalesce(func.sum(AIUsageLog.total_tokens), 0),
        )
        .filter(AIUsageLog.created_at >= start30)
        .group_by(func.date(AIUsageLog.created_at))
        .all()
    )
    by_day = {str(r[0]): {"calls": int(r[1] or 0), "total_tokens": int(r[2] or 0)}
              for r in rows}
    series = []
    for i in range(30):
        d = (start30 + timedelta(days=i)).date()
        v = by_day.get(str(d), {"calls": 0, "total_tokens": 0})
        series.append({"date": d.strftime("%m-%d"), **v})

    # 本月按功能拆分
    tag_rows = (
        db.query(
            AIUsageLog.tag,
            func.count(AIUsageLog.id),
            func.coalesce(func.sum(AIUsageLog.prompt_tokens), 0),
            func.coalesce(func.sum(AIUsageLog.completion_tokens), 0),
        )
        .filter(AIUsageLog.created_at >= month0)
        .group_by(AIUsageLog.tag)
        .all()
    )
    by_tag = []
    for tag, calls, pt, ct in tag_rows:
        pt, ct = int(pt or 0), int(ct or 0)
        by_tag.append({
            "tag": tag or "unknown",
            "calls": int(calls or 0),
            "prompt_tokens": pt,
            "completion_tokens": ct,
            "total_tokens": pt + ct,
            "est_cost": round(pt / 1e6 * PRICE_INPUT_PER_M + ct / 1e6 * PRICE_OUTPUT_PER_M, 4),
        })
    by_tag.sort(key=lambda x: x["total_tokens"], reverse=True)

    return ApiResponse.ok({
        "summary": summary,
        "series_30d": series,
        "by_tag": by_tag,
        "by_tag_scope": "month",
        "pricing": {
            "input_per_m": PRICE_INPUT_PER_M,
            "output_per_m": PRICE_OUTPUT_PER_M,
            "currency": "CNY",
        },
        "server_time": now.strftime("%Y-%m-%d %H:%M:%S"),
    })


# ============= 线路用量/余额 =============

_BALANCE_CACHE: dict = {"ts": 0.0, "data": None}
_BALANCE_TTL = 300  # 秒：5 分钟缓存，避免每次刷首页都打上游


@usage_router.get("/balance", summary="AI 线路用量（主线路已用 + 备用线路余额）")
async def ai_balance(_: SysUser = AdminRole):
    """主线路（eazydata）只开放已用量查询；备用线路（DeepSeek 官方）开放余额查询。
    任一失败不阻塞另一个，字段为 null 表示查不到。"""
    import time as _time
    if _BALANCE_CACHE["data"] and _time.time() - _BALANCE_CACHE["ts"] < _BALANCE_TTL:
        return ApiResponse.ok(_BALANCE_CACHE["data"])

    import httpx
    from app.config import settings

    primary = None
    backup = None

    # 主线路：eazydata 已用额度（/v1/dashboard/billing/usage）
    if settings.deepseek_api_key and settings.deepseek_base_url:
        try:
            url = settings.deepseek_base_url.rstrip("/") + "/dashboard/billing/usage"
            async with httpx.AsyncClient(timeout=8) as client:
                r = await client.get(
                    url,
                    headers={"Authorization": f"Bearer {settings.deepseek_api_key}"})
            if r.status_code == 200:
                used = r.json().get("total_usage")
                # 单位是「美分」不是美元（one-api/new-api 兼容接口惯例）：
                # 实测接口返回 33.359，平台后台「统计配额」显示 $0.335（33.359/100）
                used_f = round(float(used) / 100.0, 6) if used is not None else None
                # eazydata 只开放已用量；总额度在 admin 设置 param.ai_quota_total 配置
                # 剩余 = 总额 - 已用
                try:
                    quota_total = float(svc.get("param.ai_quota_total", 100.0) or 100.0)
                except (TypeError, ValueError):
                    quota_total = 100.0
                primary = {
                    "line": "主线路",
                    "provider": settings.deepseek_base_url.split("//")[-1].split("/")[0],
                    "used": used_f,
                    "quota_total": quota_total,
                    "remaining": (round(quota_total - used_f, 4)
                                  if used_f is not None else None),
                    "ok": True,
                }
            else:
                primary = {"line": "主线路", "ok": False,
                           "error": f"HTTP {r.status_code}"}
        except Exception as e:  # noqa: BLE001
            primary = {"line": "主线路", "ok": False, "error": str(e)[:120]}

    # 备用线路：DeepSeek 官方余额（/user/balance）
    if settings.deepseek_api_key_backup:
        try:
            async with httpx.AsyncClient(timeout=8) as client:
                r = await client.get(
                    "https://api.deepseek.com/user/balance",
                    headers={"Authorization": f"Bearer {settings.deepseek_api_key_backup}"})
            if r.status_code == 200:
                infos = (r.json() or {}).get("balance_infos") or []
                b = infos[0] if infos else {}
                backup = {
                    "line": "备用线路",
                    "provider": "api.deepseek.com",
                    "balance": float(b.get("balance") or b.get("total_balance") or 0),
                    "currency": b.get("currency") or "CNY",
                    "available": (r.json() or {}).get("is_available"),
                    "ok": True,
                }
            else:
                backup = {"line": "备用线路", "ok": False,
                          "error": f"HTTP {r.status_code}"}
        except Exception as e:  # noqa: BLE001
            backup = {"line": "备用线路", "ok": False, "error": str(e)[:120]}

    data = {"primary": primary, "backup": backup,
            "server_time": _time.strftime("%Y-%m-%d %H:%M:%S")}
    _BALANCE_CACHE["ts"] = _time.time()
    _BALANCE_CACHE["data"] = data
    return ApiResponse.ok(data)
