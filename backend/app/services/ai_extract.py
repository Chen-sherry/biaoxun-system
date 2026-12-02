# -*- coding: utf-8 -*-
"""AI 兜底提取（双线策略第二道）+ 分类搭车（方案 A）

双线并行入库流程（2026-11-26）：
  第一道：data_clean.extract_fields_from_text 规则提取（免费、快）
  第二道：本模块——规则提取后关键字段仍缺失才调 DeepSeek 补提取；
          AI 返回 null 视为「确认没有」，按现状放行入库。

方案 A（2026-11-26）：只在本次已触发的调用里顺带让 AI 分类
  （行业 industry / 客群 customer_group / 公告类型 notice_type），
  不为分类新增任何调用；分类值必须命中字典清单才生效，否则保留规则结果。

失败语义（2026-11-26）：返回 (values, ok) 二元组
  - ok=False：调用失败（超时/HTTP 错误/解析失败）→ 调用方把该条 status=0
    转管理后台 /bid/pending 人工审核；
  - ok=True：调用成功（values 只含确实提取到的，AI 返回 null = 确认没有）
  - 未调用（无缺失/未配置 key/正文为空）返回 ({}, True)，不算失败。

开销控制：
  - 只在 missing_fields() 判定为「不满」时才调用（不是每条都跑）
  - 正文截断 4000 字、只问缺失字段+3 个分类、max_tokens=600、temperature=0
  - 30s 超时、最多重试 1 次；绝不阻塞入库
"""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Dict, List, Optional, Tuple

import httpx

from app.config import settings
from app.services import ai_setting_service as svc

logger = logging.getLogger(__name__)

# 单条 AI 提取等待上限：入库路径不能等太久（deepseek 无专属 timeout 配置，用固定值）
AI_TIMEOUT = 30.0
_AI_MAX_RETRIES = 1
_TEXT_TRUNCATE = 4000

# 系统提示词兜底（DB 里 prompt.extract_ai 配了就用 DB 的，没配用这份）
EXTRACT_SYSTEM_PROMPT = "你是招投标公告信息提取引擎，只输出 JSON，不要任何解释。"

_FIELD_DESC = {
    "tenderee": "采购人/招标人/项目单位的全称（公告中负责采购的主体）",
    "winner_unit": "中标人/中标供应商/成交供应商的全称",
    "win_amount": "中标价/成交金额，换算成元的纯数字；费率、百分比、"
                  "代理服务费都不是成交金额，公告没有总价就填 null",
}

# 结果类标签：正文里出现这些才认为有结果字段可提
# v4（2026-11-27）：补成交/挂牌场景（竞得人/受让单位/成交价等）
# v5（2026-12-02）：删掉独立的「中标结果|成交结果」—— 业绩模板里的"中标结果公告查询截图"
#   含"中标结果"但不是结果公告，独立出现是弱信号。只保留带冒号的完整标签。
# - 最终中标公告（有冒号：中标人：XXX / 成交单位：XXX）→ 走 _FINAL_WINNER_RE
# - 候选人公示 → 走 _CANDIDATE_RE（独立分支，取第一候选人）
_FINAL_WINNER_RE = re.compile(
    r"(中标|成交|中选|竞得)(人|供应商|单位|受让人|竞买人)[：:]|"
    r"(?:受让单位|竞得单位)\s*$",  # 表格标题行（无冒号，但在正文段落里）
    re.MULTILINE)
# 候选人公示 / 评标公示：无冒号，只判断是否出现关键词
# v5（2026-12-02）：加负向前瞻排除业绩模板里的"中标候选人公告查询截图"
_CANDIDATE_RE = re.compile(
    r"中标候选人(?!公告|查询|截图|及)|成交候选人(?!公告|查询|截图)|"
    r"评标公示|评审结果公示|中标候选人及")

# winner_unit 脏值（提取到这些视为无效）
_WINNER_BAD = {"未开标", "详见", "/", "-", "—", "无", "待定", "废标"}

# 分类字段（方案 A 搭车）：customer_group 合法值固定 3 个（与前端下拉一致）；
# industry / notice_type 是字典名称，合法清单由调用方经 class_options 传入
_CLASS_KEYS = ("industry", "customer_group", "notice_type")
_CUSTOMERS = ("政务", "国企", "民企")


def missing_fields(mapped: Dict) -> List[str]:
    """判定规则提取结果是否「不满」→ 返回仍缺失的关键字段名；[] = 满足，无需 AI。

    关键字段定义（宁缺勿滥，避免为真没有的字段白花钱）：
      - tenderee（采购人）：任何公告都关键
      - winner_unit / win_amount：仅当正文确实含结果类标签时才关键
    正文为空时不调 AI（没料可喂）。
    """
    ct = mapped.get("content_text") or ""
    if not ct:
        return []
    miss: List[str] = []
    t = (mapped.get("tenderee") or "").strip()
    # 过短的采购人是规则误抓的通用词（如「要求」——正文「采购人要求」被当值），转 AI 纠正
    if not t or len(t) < 4:
        miss.append("tenderee")
    if (_FINAL_WINNER_RE.search(ct[:1500])
            or _CANDIDATE_RE.search(ct[:1500])):
        wu = (mapped.get("winner_unit") or "").strip()
        if not wu or wu in _WINNER_BAD:
            miss.append("winner_unit")
        if not mapped.get("win_amount"):
            miss.append("win_amount")
    return miss


def _build_user_prompt(title: str, text: str, missing: List[str],
                       class_options: Optional[Dict[str, List[str]]] = None) -> str:
    desc = "；".join(f"{k}（{_FIELD_DESC.get(k, k)}）" for k in missing)
    example: Dict = {k: None for k in missing}
    lines = [
        f"从下面的招标/采购公告正文中提取这些字段：{desc}。",
        "规则：",
        "1. 正文中确实没有就填 null，不要编造；金额换算成元（纯数字）；单位名称用全称。",
        "2. 如果是中标/成交候选人公示，取「第一中标(成交)候选人」作为中标人、取其对应报价为成交金额。",
        "3. 费率采购、代理服务费不是成交金额，公告没有总价就填 null。",
    ]
    # 分类搭车（方案 A）：只在本次调用已触发时顺带问，不新增调用
    opts = class_options or {}
    if opts.get("industry"):
        lines.append("industry（所属行业）：只能从这份清单里选一个名称："
                     + "、".join(opts["industry"]))
        example["industry"] = opts["industry"][0]
    lines.append("customer_group（采购人客群）：只能填 "
                 + "、".join(_CUSTOMERS) + " 之一")
    example["customer_group"] = _CUSTOMERS[0]
    if opts.get("notice_type"):
        lines.append("notice_type（公告类型）：只能从这份清单里选一个名称："
                     + "、".join(opts["notice_type"]))
        example["notice_type"] = opts["notice_type"][0]
    return (
        "\n".join(lines) + "\n\n"
        f"标题：{title}\n\n"
        f"正文：\n{text}\n\n"
        f"只输出一个 JSON 对象，例如："
        f"{json.dumps(example, ensure_ascii=False)}"
    )


def _parse_json(content: str) -> Optional[Dict]:
    """容错解析模型返回：剥离 ```json 代码块、截取首个多余文本外的花括号"""
    if not content:
        return None
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", content, re.S)
    if m:
        content = m.group(1)
    else:
        m = re.search(r"\{.*\}", content, re.S)
        if m:
            content = m.group(0)
    try:
        obj = json.loads(content)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


_AI_MONEY_RE = re.compile(
    r"(?<![\d,.])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*(亿元|万元|元)")
# 表头写单位的表格：「成交价（万元）482.1375」——数字本身不带单位
_HEADER_UNIT_RE = re.compile(r"[（(]\s*(亿元|万元)\s*[）)]")


def _amount_candidates(text: str) -> List[float]:
    """正文里出现的所有金额 → 元（去重）"""
    out: List[float] = []
    for m in _AI_MONEY_RE.finditer(text or ""):
        try:
            v = float(m.group(1).replace(",", ""))
        except ValueError:
            continue
        u = m.group(2)
        if u == "亿元":
            v *= 1e8
        elif u == "万元":
            v *= 1e4
        if v > 0:
            out.append(v)
    # 表头单位：括号后 60 字内的第一个数字
    for hm in _HEADER_UNIT_RE.finditer(text or ""):
        tail = (text or "")[hm.end():hm.end() + 60]
        mm = re.search(r"(?<![\d.,])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)", tail)
        if not mm:
            continue
        try:
            v = float(mm.group(1).replace(",", ""))
        except ValueError:
            continue
        if hm.group(1) == "亿元":
            v *= 1e8
        else:
            v *= 1e4
        if v > 0:
            out.append(v)
    return out


def reconcile_win_amount(value: Optional[float], text: str) -> Optional[float]:
    """AI 金额必须能在正文金额中找到对应值，否则丢弃。

    2026-11-27 修复：AI 常把「万元」当纯数字返回（148,673,631 元 → 915），
    或从表格里挑错数字（150 / 800），入库后金额少 1 万倍甚至完全对不上。
    规则：v 与正文某金额误差 ≤2% → 采用；v×10000 能对上 → 说明 AI 少乘万，按元修正；
    都对不上 → None（宁可空着，也不展示错误金额）。
    """
    if value is None or value <= 0:
        return None
    # 小于 1000 元的"金额"基本都是标书费/工本费，不是成交金额
    if value < 1000:
        return None
    cands = _amount_candidates(text)
    if not cands:
        return None

    def close(a: float, b: float) -> bool:
        return abs(a - b) <= max(1.0, b * 0.02)

    if any(close(value, c) for c in cands):
        return value
    v2 = value * 10000
    if any(close(v2, c) for c in cands):
        return v2
    logger.info("[ai_extract] 丢弃不可信金额 %s（正文对不上）", value)
    return None


def _clean_value(field: str, value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        if field == "win_amount":
            v = float(value)
            return v if v > 0 else None
        return value
    s = str(value).strip()
    if not s or s in _WINNER_BAD:
        return None
    if field == "win_amount":
        m = re.search(r"([0-9]+(?:\.[0-9]+)?)", s.replace(",", ""))
        if not m:
            return None
        v = float(m.group(1))
        if "万" in s:
            v *= 10000
        return v if v > 0 else None
    if field == "tenderee" and len(s) > 120:
        return None
    if field == "winner_unit" and len(s) > 120:
        return None
    return s


def _clean_class(key: str, value,
                 options: Dict[str, List[str]]) -> Optional[str]:
    """分类值清洗：必须命中字典清单（客群限 3 值），否则 None（保留规则结果）"""
    if value is None:
        return None
    s = str(value).strip().strip("「」“”\"'· ")
    if not s:
        return None
    if key == "customer_group":
        for g in _CUSTOMERS:
            if g == s or g in s:
                return g
        return None
    # 行业/公告类型：与调用方传入的字典清单精确比对（忽略内部空白）
    norm = re.sub(r"\s+", "", s)
    for name in options.get(key) or []:
        if name == s or re.sub(r"\s+", "", name) == norm:
            return name
    return None


def ai_extract_missing(title: str, content_text: str,
                       missing: List[str],
                       class_options: Optional[Dict[str, List[str]]] = None,
                       ) -> Tuple[Dict, bool]:
    """调 DeepSeek 提取缺失字段，并顺带让 AI 分类（方案 A，不新增触发）。

    返回 (values, ok)：
      - ok=True：调用成功——values 只含确实提取/分类到的（AI 返回 null
        = 确认没有，不写入）；
      - ok=False：调用失败（超时/HTTP 错误/解析失败）→ 调用方应把该条
        status=0 转管理后台待审核；
      - 未调用（无缺失/未配置 key/正文为空）返回 ({}, True)，不算失败。
    class_options: {"industry": [字典行业名...], "notice_type": [字典类型名...]}，
    提供时 prompt 附带清单让模型从中选择，返回前校验命中才写入 values。
    """
    if not missing:
        return {}, True
    # 从 AI 设置（DB）读模型/key，未配置时回退 config.py / .env
    model_cfg = svc.get_model("extract_ai")
    key = model_cfg.get("api_key") or settings.deepseek_api_key
    if not key:
        logger.debug("[ai_extract] api_key 未配置，跳过 AI 提取")
        return {}, True

    text = (content_text or "")[:_TEXT_TRUNCATE]
    if not text:
        return {}, True

    system_prompt = svc.get_prompt("prompt.extract_ai", EXTRACT_SYSTEM_PROMPT)
    payload = {
        "model": model_cfg.get("model") or settings.deepseek_model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user",
             "content": _build_user_prompt(title or "", text, missing,
                                           class_options)},
        ],
        "max_tokens": 600,
        "temperature": 0,
    }
    base_url = model_cfg.get("base_url") or settings.deepseek_base_url
    url = f"{base_url.rstrip('/')}/chat/completions"
    headers = {"Authorization": f"Bearer {key}"}

    raw_json: Optional[Dict] = None
    for attempt in range(_AI_MAX_RETRIES + 1):
        try:
            t0 = time.monotonic()
            r = httpx.post(url, json=payload, headers=headers,
                           timeout=AI_TIMEOUT)
            latency_ms = int((time.monotonic() - t0) * 1000)
            r.raise_for_status()
            data = r.json()
            content = (data.get("choices") or [{}])[0] \
                .get("message", {}).get("content")
            try:
                from app.services.llm import record_usage
                record_usage("extract", payload.get("model") or "",
                             data.get("usage") or {}, latency_ms)
            except Exception:  # noqa: BLE001
                pass
            raw_json = _parse_json(content)
            break
        except Exception as e:
            logger.warning(
                "[ai_extract] 调用失败 attempt=%d fields=%s err=%s",
                attempt + 1, missing, str(e)[:200])
    if raw_json is None:
        # 超时/HTTP 错误/解析失败 → 失败信号，由调用方转待审核
        return {}, False

    opts = class_options or {}
    out: Dict = {}
    for f in missing:
        v = _clean_value(f, raw_json.get(f))
        if f == "win_amount" and v is not None:
            v = reconcile_win_amount(v, content_text or "")
        if v is not None:
            out[f] = v
    for ck in _CLASS_KEYS:
        cv = _clean_class(ck, raw_json.get(ck), opts)
        if cv is not None:
            out[ck] = cv
    logger.info("[ai_extract] fields=%s -> got=%s missing_left=%s class=%s",
                missing, list(out.keys()),
                [f for f in missing if f not in out],
                [k for k in _CLASS_KEYS if k in out])
    return out, True
