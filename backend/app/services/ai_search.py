# -*- coding: utf-8 -*-
"""
AI 检索（大白话搜索）
=====================
流程：
  1. LLM 转译：用户大白话 → 结构化检索条件（关键词/地区/日期/公告类型/预算/同义词）
  2. 知识库粗筛：FULLTEXT(ngram) 召回为主，逐级放宽，LIKE 兜底（最多 120 条候选）
  3. 预算软过滤：budget 超出用户要求的候选剔除（解析失败的保留交打分层判断）
  4. LLM 语义打分：DeepSeek 分批并行打 0~100 分（单批失败只降级该批，不再整体降级）
  5. 分档返回：>=75 高度相关 / 60~74 辅助展示 / <60 丢弃，附诊断信息

DeepSeek 不可用时降级：转译失败直接用原句分词，打分失败用本地关键词加权分。
FULLTEXT 索引不存在时自动走 LIKE 老路（解耦部署顺序，回滚只需 drop 索引）。
"""
from __future__ import annotations

import json
import logging
import re
import time
from app.redis_client import cache_get, cache_set, cache_key
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import text

from app.config import settings
from app.services import ai_setting_service as svc
from app.services.data_clean import parse_budget_wan

logger = logging.getLogger(__name__)

HIGH_SCORE = 70        # >= 此分：高度相关
MID_SCORE = 60         # 60~69：较相关，辅助展示；<60 丢弃
# 相关性四维权重（总分 100）：主题40 / 地区25 / 类型20 / 时间15
W_TOPIC, W_REGION, W_TYPE, W_TIME = 40, 25, 20, 15
# 语义向量召回
SEMANTIC_TOPN = 60        # 每次语义召回的 TopN（与关键词候选求并集）
SEMANTIC_MIN_SIM = 0.32   # 语义召回最低余弦相似度
NEG_SIM_THRESHOLD = 0.58  # 否定意图的语义相似度阈值（实测：0.55 误伤 2.6%，0.60 仅 0.25%）
CANDIDATE_LIMIT = 200  # 召回池上限（DB 粗筛）—— 扩大召回范围
SCORE_CAP = 100        # 默认送 LLM 打分的候选上限 —— 扩大 LLM 打分范围
MIN_CANDIDATES = 40    # 单层召回不足此数则继续放宽并累积合并（避免首层非空即停导致召回过少）
FALLBACK_MIN_SCORE = 40  # 兜底展示的分数线：最高分低于此值视为真无关，返回空态而非垃圾
FILL_MIN = MID_SCORE      # 补足一页时的最低分：低于展示线的"沾边项"宁可不要，不硬凑 10 条
SCORING_CHUNK = 25     # 每次打分调用的候选批量 —— 25 是经实验最优的批大小（50 会掉精度）
SCORE_WORKERS = 2      # 打分批次并行度 —— 从 4 降到 2，减少 API 瞬时爆击省 token

FT_INDEX_CACHE_S = 300   # FULLTEXT 索引存在性探测缓存
LIB_DATE_CACHE_S = 600   # 库内日期范围缓存

# 大区/口语区域 → 覆盖地区的国标码前缀（省用 2 位，市用 4 位）
# 用于把「华南/珠三角」这类宏观词落成可判定的地区约束，供地区维度精确判分。
REGION_GROUPS: Dict[str, Tuple[str, List[str]]] = {
    "华南": ("华南", ["44", "45", "46", "81", "82"]),            # 广东 广西 海南 香港 澳门
    "华东": ("华东", ["31", "32", "33", "34", "35", "36", "37"]),  # 沪苏浙皖闽赣鲁
    "华北": ("华北", ["11", "12", "13", "14", "15"]),            # 京津冀晋蒙
    "华中": ("华中", ["41", "42", "43"]),                        # 豫鄂湘
    "西北": ("西北", ["61", "62", "63", "64", "65"]),            # 陕甘青宁新
    "西南": ("西南", ["50", "51", "52", "53", "54"]),            # 渝川贵云藏
    "东北": ("东北", ["21", "22", "23"]),                        # 辽吉黑
    "珠三角": ("珠三角", ["4401", "4403", "4404", "4406", "4407", "4412", "4413", "4419", "4420"]),
    "长三角": ("长三角", ["31", "3201", "3202", "3205", "3301", "3302"]),
    "京津冀": ("京津冀", ["11", "12", "1301"]),
    "粤北": ("粤北", ["4402", "4418", "4453"]),                  # 韶关 清远 云浮
    "粤东": ("粤东", ["4405", "4451", "4452", "4415"]),          # 汕头 潮州 揭阳 汕尾
    "粤西": ("粤西", ["4408", "4409", "4417"]),                  # 湛江 茂名 阳江
}


def _detect_region_group(query: str) -> Optional[Tuple[str, List[str]]]:
    """从用户原句里识别大区/口语区域词，返回 (显示名, 地区码前缀列表)；没命中返回 None。"""
    q = query or ""
    for name in sorted(REGION_GROUPS, key=len, reverse=True):  # 长词优先，避免"粤东"被"东"类干扰
        if name in q:
            return REGION_GROUPS[name]
    return None


# 城市 → {code: 4 位国标前缀, near: 相邻地级市 4 位前缀}
# 用于「X周边 / X附近 / X周围」这类邻接查询：把"周边"落成邻市集合，
# 核心城市本身降权（用户要的是周边，不是核心市）。
# 目前覆盖广东 21 地级市 + 主要城市；未收录的城市不识别，回退原地区逻辑，避免错判。
CITY_NEIGHBORS: Dict[str, Dict[str, Any]] = {
    # ---- 广东 ----
    "广州": {"code": "4401", "near": ["4406", "4419", "4413", "4418", "4402", "4420", "4407"]},
    "深圳": {"code": "4403", "near": ["4419", "4413", "8100"]},
    "珠海": {"code": "4404", "near": ["4420", "4407", "8200"]},
    "汕头": {"code": "4405", "near": ["4451", "4452"]},
    "佛山": {"code": "4406", "near": ["4401", "4420", "4407", "4412", "4418"]},
    "韶关": {"code": "4402", "near": ["4401", "4418", "4416"]},
    "湛江": {"code": "4408", "near": ["4409"]},
    "肇庆": {"code": "4412", "near": ["4406", "4453", "4418"]},
    "江门": {"code": "4407", "near": ["4406", "4420", "4404", "4417", "4453"]},
    "茂名": {"code": "4409", "near": ["4417", "4408", "4453"]},
    "惠州": {"code": "4413", "near": ["4419", "4403", "4401", "4416", "4415"]},
    "梅州": {"code": "4414", "near": ["4451", "4452", "4416"]},
    "汕尾": {"code": "4415", "near": ["4452", "4413", "4416"]},
    "河源": {"code": "4416", "near": ["4413", "4414", "4402"]},
    "阳江": {"code": "4417", "near": ["4407", "4409", "4453"]},
    "清远": {"code": "4418", "near": ["4401", "4406", "4412", "4402"]},
    "东莞": {"code": "4419", "near": ["4401", "4403", "4413"]},
    "中山": {"code": "4420", "near": ["4401", "4406", "4404", "4407"]},
    "潮州": {"code": "4451", "near": ["4405", "4452", "4414"]},
    "揭阳": {"code": "4452", "near": ["4405", "4451", "4415", "4414"]},
    "云浮": {"code": "4453", "near": ["4412", "4407", "4417", "4409"]},
    # ---- 其他主要城市 ----
    "北京": {"code": "1101", "near": ["1310", "1201", "1306"]},   # 廊坊 天津 保定
    "上海": {"code": "3101", "near": ["3205", "3304", "3206"]},   # 苏州 嘉兴 南通
    "杭州": {"code": "3301", "near": ["3306", "3304", "3305"]},   # 绍兴 嘉兴 湖州
    "南京": {"code": "3201", "near": ["3204", "3203", "3210"]},   # 常州 徐州 扬州
    "成都": {"code": "5101", "near": ["5106", "5114", "5120"]},   # 德阳 眉山 资阳
    "武汉": {"code": "4201", "near": ["4209", "4211", "4207"]},   # 孝感 黄冈 鄂州
    "西安": {"code": "6101", "near": ["6104", "6105"]},           # 咸阳 渭南
    "天津": {"code": "1201", "near": ["1101", "1310"]},
    "苏州": {"code": "3205", "near": ["3101", "3202", "3206"]},   # 上海 无锡 南通
}

# 「周边/附近/周围」等邻接语义词
_SURROUND_RE = re.compile(
    r"([\u4e00-\u9fa5]{2,4}?)(?:周边城市|周围城市|附近城市|周边地区|周边|周围|附近|邻近|一带)")

# 需要从关键词里剔除的邻接噪声词
_SURROUND_NOISE = {
    "周边", "周围", "附近", "邻近", "一带", "周边城市", "周围城市", "附近城市",
    "周边地区", "几座城市", "几座", "城市", "的地方",
}


def _detect_surrounding(query: str) -> Optional[Tuple[str, str, List[str]]]:
    """识别「X周边/附近/周围」，返回 (核心城市, 核心4位码, 邻市4位前缀列表)。
    未收录的城市或没命中返回 None（回退原地区逻辑，不强判）。"""
    q = query or ""
    for m in _SURROUND_RE.finditer(q):
        raw = m.group(1).replace("市", "")
        raw = re.sub(r"[的等之]+$", "", raw).strip()   # 去掉"东莞市的"这类尾缀
        if not raw:
            continue
        # 精确或后缀命中城市名（如"东莞市"→"东莞"、"广东东莞"→"东莞"）
        city = raw if raw in CITY_NEIGHBORS else next(
            (c for c in CITY_NEIGHBORS if raw.endswith(c)), None)
        if city:
            info = CITY_NEIGHBORS[city]
            return city, info["code"], list(info["near"])
    return None


def _strip_surround_words(cond: Dict[str, Any], core_city: str) -> Dict[str, Any]:
    """邻接查询下清洗关键词：剔除「周边/附近」等噪声词和核心城市名，
    避免核心城市名把本市公告的 topic 刷高、盖过真正的邻市结果。
    注意 keywords 兜底：若剔除后为空则至少保留非噪声词（甚至原词），避免召回退化成纯最新。"""
    for key in ("keywords", "synonyms"):
        orig = [str(w).strip() for w in (cond.get(key) or []) if str(w).strip()]
        kept = [w for w in orig if w not in _SURROUND_NOISE and w != core_city]
        if key == "keywords" and not kept:
            kept = [w for w in orig if w not in _SURROUND_NOISE] or orig
        cond[key] = kept
    return cond


def _decompound_cond(cond: Dict[str, Any]) -> Dict[str, Any]:
    """LLM 常把「通信」写成「通信网络」、「食堂」写成「食堂承包」，召回按整词 OR 会漏。
    给每个长词补一个首二字干（中文复合名词多为「中心词+后缀」），锁定召回面，
    对抗同一查询两次转译词形不同导致候选池 79→35 的塌缩。"""
    if not cond:
        return cond
    out = dict(cond)
    syn = [str(w).strip() for w in (cond.get("synonyms") or []) if str(w).strip()]
    have = set(syn) | {str(w).strip() for w in (cond.get("keywords") or [])}
    added = 0
    for w in list(cond.get("keywords") or []) + syn:
        w = str(w).strip()
        if len(w) < 4 or added >= 8:
            continue
        root = w[:2]
        if root in have or root in _KW_STOP:
            continue
        syn.append(root)
        have.add(root)
        added += 1
    kws = [str(w).strip() for w in (cond.get("keywords") or [])]
    blob = " ".join(kws + syn)
    if any(g in blob for g in _SMART_GATING):
        # 智慧城市类查询固定补领域同义词：转译常把「数字化」丢掉，而库里 45 条数字化项目
        # 全靠它才能被召回。必须进 keywords —— synonyms 只会进 FT 那一层，
        # 且被 build_ft_query 的 12 位上限排在末尾直接截掉。
        for w in ("数字化", "智慧化"):
            if w in have:
                continue
            if len(kws) < 8:
                kws.append(w)
            else:
                syn.insert(0, w)
            have.add(w)
    out["keywords"] = kws
    out["synonyms"] = syn
    return out


# ---------------------------------------------------------------- #
#  0.5 DB Prompt 同步：启动时强制把源码默认 Prompt 刷进 DB
#     坑：ai_setting 表有 DB 缓存，`svc.get_prompt()` 永远返回 DB 里的值
#     即使你改了源码 `TRANSLATE_PROMPT`，DB 不更就不生效！
#     这个函数在模块 import 时跑一次，确保 DB 和源码对齐
#     注意：必须在 TRANSLATE_PROMPT / SCORE_PROMPT 定义之后调用
# ---------------------------------------------------------------- #

def _force_sync_code_prompts_to_db() -> None:
    """启动时把源码里的 TRANSLATE_PROMPT/SCORE_PROMPT 灌进 DB（若 DB 值偏离源码）。"""
    import threading
    def _work():
        try:
            from app.database import SessionLocal
            db = SessionLocal()
            try:
                # prompt.search_translate
                db_cur = svc.get_prompt("prompt.search_translate", TRANSLATE_PROMPT)
                if db_cur != TRANSLATE_PROMPT:
                    db.execute(text(
                        "UPDATE ai_setting SET value = :v, updated_at = NOW() "
                        "WHERE setting_key = 'prompt.search_translate'"
                    ), {"v": TRANSLATE_PROMPT})
                    logger.warning("[ai_search] DB prompt.search_translate 与源码不一致，已强制同步")
                # prompt.search_score
                db_cur2 = svc.get_prompt("prompt.search_score", SCORE_PROMPT)
                if db_cur2 != SCORE_PROMPT:
                    db.execute(text(
                        "UPDATE ai_setting SET value = :v, updated_at = NOW() "
                        "WHERE setting_key = 'prompt.search_score'"
                    ), {"v": SCORE_PROMPT})
                    logger.warning("[ai_search] DB prompt.search_score 与源码不一致，已强制同步")
                db.commit()
            finally:
                db.close()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[ai_search] 启动 DB Prompt 同步跳过（DB 未就绪？）: {e}")
    # 后台线程跑，不阻塞 import
    threading.Thread(target=_work, daemon=True).start()


# ---------------------------------------------------------------- #
#  1. 大白话 → 结构化检索条件
# ---------------------------------------------------------------- #

TRANSLATE_PROMPT = """你是标讯（招投标公告）检索系统的查询转译器。把用户的大白话检索意图转译成结构化的 JSON 检索条件。

今天日期：{today}

可用字段与取值规则：
- keywords: string[]，3~6 个核心检索词（保留原意，名词短语，不要含"找/帮我/最近"等虚词）
- synonyms: string[]，2~10 个业务同义词、上位词或同类机构名（如 学校→中小学、幼儿园、教育局；医院→卫生院、人民医院；运营商→通信、基站），用于扩大召回；**只放业务词，绝对不要放地区名/省市名**；没有合适的给 []
- 地区处理规则：region_code 字段独立承接地区过滤（如用户说"华南"，region_code=null，但 region_name="华南"，代码层会自动展开成 44/45/46/81/82 前缀匹配）。**synonyms 里绝对不要放地区名、省市名、区县名**，这些会污染业务同义词、稀释真正的业务关键词排名
- region_code: 6 位国标行政区划代码（如 合肥=340100、安徽=340000、北京=110000、朝阳区=110105）。用户提到市/区县用对应完整代码，提到省用省代码，没提则 null
- region_name: 与 region_code 对应的中文名（如 合肥、安徽），用于显示，没提则 null
- date_from / date_to: YYYY-MM-DD，按用户话里的相对时间换算成具体日期（如"最近一个月"→ date_from=一个月前），没提则 null
- notice_type: 公告类型（招标公告/中标公告/政府采购/询价公告等），用户没提则 null
- procure_type: 招采类型（公开招标/邀请招标/竞争性谈判/单一来源等），没提则 null
- customer_group: 客群（政务/国企/民企），没提则 null
- budget_min / budget_max: 数字，单位万元。用户提到预算时提取（"预算100万以内"→ budget_max=100；"300万以上"→ budget_min=300；"50~200万"→ 两个都给），没提则 null
- exclude_keywords: string[]，用户明确要排除/不要的内容（"不要培训类"→["培训"]；"排除物业"→["物业"]；"不含劳务派遣"→["劳务派遣"]），没提则 []
- weights: 对象，按用户意图判断四个维度的相对重要度（整数，四项之和必须=100）：
  · topic（主题）默认最重要，一般 40~60
  · region（地区）：用户强调地区范围/地名时提高（如"只看广东""华南的"），否则 20~30
  · type（公告类型）：用户强调"只要中标/只要招标"时提高，否则 10~20
  · time（时间）：用户强调"最近一周/本月/刚发布"时提高，否则 10~15
  默认基准 {"topic":45,"region":25,"type":15,"time":15}，按用户实际侧重调整，四项合计=100

硬性要求：
1. 用户话里提到的地区、时间范围、公告类型、预算，必须逐一提取到对应字段，一个都不能漏
2. 提到"最近/近 N 天/本月"等相对时间必须换算成具体日期
3. keywords 必须覆盖检索主题核心名词（如"学校""医院"），不得用"项目""招标"这类泛词顶替
4. weights 四维之和必须等于 100

注：具体品牌词的强制注入已由代码层 `_inject_brand_keywords` 兜底（零 token 成本），
本 Prompt 不做重复约束，以免干扰你对普通 query 的正常关键词组织。

只输出 JSON，不要任何其他文字。示例输出：
{"keywords":["学校","消防设施改造"],"synonyms":["中小学","幼儿园"],"region_code":"340100","region_name":"合肥","date_from":"2026-10-24","date_to":null,"notice_type":"中标公告","procure_type":null,"customer_group":null,"budget_min":null,"budget_max":null,"exclude_keywords":[],"weights":{"topic":45,"region":25,"type":15,"time":15}}
"""


def _today() -> str:
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d")


def get_now_info() -> Dict[str, Any]:
    """统一权威时间源（Asia/Shanghai）。返回 LLM 可直接引用的时间上下文：
    日期字符串、星期、时间戳、相对日名（今天/明天/昨天）。
    ai_search translate prompt 和 ai_chat system prompt 都从这里取时间。"""
    from datetime import datetime, timedelta, timezone
    try:
        tz = timezone(timedelta(hours=8))
    except Exception:
        tz = None
    now = datetime.now(tz) if tz else datetime.now()
    weekday_cn = ["一", "二", "三", "四", "五", "六", "日"][now.weekday()]
    base = now.date()

    def _rel(offset: int) -> str:
        d = base + timedelta(days=offset)
        return d.strftime("%Y-%m-%d")

    return {
        "date": base.strftime("%Y-%m-%d"),
        "time": now.strftime("%H:%M:%S"),
        "weekday": f"星期{weekday_cn}",
        "today": _rel(0),
        "yesterday": _rel(-1),
        "tomorrow": _rel(1),
        "day_after_tomorrow": _rel(2),
        "day_before_yesterday": _rel(-2),
        "ts": int(now.timestamp()),
    }


def format_now_for_prompt() -> str:
    """拼一段可直接塞进 system prompt / translate prompt 的时间说明。"""
    n = get_now_info()
    return (
        f"当前时间（Asia/Shanghai）：{n['date']} {n['weekday']} {n['time']}。"
        f"今天={n['today']}，昨天={n['yesterday']}，明天={n['tomorrow']}，"
        f"后天={n['day_after_tomorrow']}，前天={n['day_before_yesterday']}。"
    )


# 口语化区域 → 覆盖城市（确定性展开，不依赖 LLM 是否听话；DB Prompt 可另补充）
REGION_ALIAS = {
    "华南": ["广东", "广西", "海南", "香港", "澳门"],
    "华东": ["上海", "江苏", "浙江", "安徽", "福建", "江西", "山东"],
    "华北": ["北京", "天津", "河北", "山西", "内蒙古"],
    "华中": ["河南", "湖北", "湖南"],
    "西北": ["陕西", "甘肃", "青海", "宁夏", "新疆"],
    "西南": ["重庆", "四川", "贵州", "云南", "西藏"],
    "粤北": ["韶关", "清远", "云浮"],
    "珠三角": ["广州", "深圳", "佛山", "东莞", "中山", "珠海", "惠州", "江门", "肇庆"],
    "粤东": ["汕头", "潮州", "揭阳", "汕尾"],
    "粤西": ["湛江", "茂名", "阳江"],
    "长三角": ["上海", "南京", "杭州", "苏州", "无锡", "宁波"],
    "京津冀": ["北京", "天津", "石家庄"],
    "东北": ["沈阳", "大连", "长春", "哈尔滨"],
}


# 纯地区词集合：地区已由 SQL 强拦截保证，不应占用 FT 关键词位
# 覆盖：省/直辖市名 + 省会/地级市名 + 常见区名 + 带省/市/区后缀的完整名
# LLM 经常把一堆城市名塞进 synonyms，占满 12 cap 把业务词挤掉——这里全过滤
REGION_WORD_SET = {
    # —— 省/直辖市/自治区特别行政区名 ——
    "广东", "广西", "海南", "香港", "澳门", "上海", "江苏", "浙江", "安徽", "福建", "江西", "山东",
    "北京", "天津", "河北", "山西", "内蒙古", "河南", "湖北", "湖南", "陕西", "甘肃", "青海",
    "宁夏", "新疆", "重庆", "四川", "贵州", "云南", "西藏", "辽宁", "吉林", "黑龙江",
    # —— 广东 ——
    "广州", "深圳", "佛山", "东莞", "中山", "珠海", "惠州", "江门", "肇庆", "韶关", "清远", "云浮",
    "汕头", "潮州", "揭阳", "汕尾", "湛江", "茂名", "阳江", "河源", "梅州",
    # —— 江苏 ——
    "南京", "苏州", "无锡", "常州", "徐州", "南通", "连云港", "淮安", "盐城", "扬州", "镇江", "泰州", "宿迁",
    # —— 浙江 ——
    "杭州", "宁波", "温州", "绍兴", "嘉兴", "湖州", "金华", "台州", "丽水", "衢州",
    # —— 山东 ——
    "济南", "青岛", "烟台", "潍坊", "临沂", "淄博", "枣庄", "东营", "济宁", "泰安", "威海", "日照", "德州", "聊城", "滨州", "菏泽",
    # —— 湖北 ——
    "武汉", "宜昌", "襄阳", "荆州", "黄冈", "孝感", "荆门", "咸宁", "随州", "恩施", "黄石", "鄂州",
    # —— 湖南 ——
    "长沙", "株洲", "湘潭", "衡阳", "邵阳", "岳阳", "常德", "张家界", "益阳", "郴州", "永州", "怀化", "娄底",
    # —— 四川 ——
    "成都", "绵阳", "德阳", "自贡", "攀枝花", "泸州", "宜宾", "广元", "遂宁", "内江", "乐山", "南充", "眉山", "达州", "雅安", "巴中", "资阳",
    # —— 河南 ——
    "郑州", "洛阳", "开封", "新乡", "安阳", "鹤壁", "濮阳", "许昌", "漯河", "三门峡", "南阳", "商丘", "信阳", "周口", "驻马店",
    # —— 河北 ——
    "石家庄", "唐山", "秦皇岛", "邯郸", "邢台", "保定", "张家口", "承德", "沧州", "廊坊", "衡水",
    # —— 山西 ——
    "太原", "大同", "阳泉", "长治", "晋城", "朔州", "晋中", "运城", "忻州", "临汾", "吕梁",
    # —— 陕西 ——
    "西安", "铜川", "宝鸡", "咸阳", "渭南", "延安", "汉中", "榆林", "安康", "商洛",
    # —— 福建 ——
    "福州", "厦门", "莆田", "三明", "泉州", "漳州", "南平", "龙岩", "宁德",
    # —— 安徽 ——
    "合肥", "芜湖", "蚌埠", "淮南", "马鞍山", "淮北", "铜陵", "安庆", "黄山", "滁州", "阜阳", "宿州", "六安", "亳州", "池州", "宣城",
    # —— 江西 ——
    "南昌", "景德镇", "萍乡", "九江", "新余", "鹰潭", "赣州", "吉安", "宜春", "抚州", "上饶",
    # —— 辽宁 ——
    "沈阳", "大连", "鞍山", "抚顺", "本溪", "丹东", "锦州", "营口", "阜新", "辽阳", "盘锦", "铁岭", "朝阳", "葫芦岛",
    # —— 吉林 ——
    "长春", "吉林", "四平", "辽源", "通化", "白山", "松原", "白城",
    # —— 黑龙江 ——
    "哈尔滨", "齐齐哈尔", "鸡西", "鹤岗", "双鸭山", "大庆", "伊春", "佳木斯", "七台河", "牡丹江", "黑河", "绥化",
    # —— 内蒙古 ——
    "呼和浩特", "包头", "乌海", "赤峰", "通辽", "鄂尔多斯", "呼伦贝尔", "巴彦淖尔", "乌兰察布",
    # —— 广西 ——
    "南宁", "柳州", "桂林", "梧州", "北海", "防城港", "钦州", "贵港", "玉林", "百色", "贺州", "河池", "来宾", "崇左",
    # —— 贵州 ——
    "贵阳", "六盘水", "遵义", "安顺", "毕节", "铜仁",
    # —— 云南 ——
    "昆明", "曲靖", "玉溪", "保山", "昭通", "丽江", "普洱", "临沧",
    # —— 甘肃 ——
    "兰州", "嘉峪关", "金昌", "白银", "天水", "武威", "张掖", "平凉", "酒泉", "庆阳", "定西", "陇南",
    # —— 青海 ——
    "西宁", "海东",
    # —— 宁夏 ——
    "银川", "石嘴山", "吴忠", "固原", "中卫",
    # —— 新疆 ——
    "乌鲁木齐", "克拉玛依", "吐鲁番", "哈密",
    # —— 西藏 ——
    "拉萨", "日喀则", "昌都", "林芝", "山南", "那曲",
    # —— 北京主要区 ——
    "朝阳", "海淀", "东城", "西城", "丰台", "石景山", "通州", "昌平", "大兴", "顺义", "房山", "门头沟", "平谷", "怀柔", "密云", "延庆",
    "朝阳区", "海淀区", "东城区", "西城区", "丰台区", "石景山区", "通州区", "昌平区", "大兴区", "顺义区",
    "房山区", "门头沟区", "平谷区", "怀柔区", "密云区", "延庆区",
    # —— 上海主要区 ——
    "浦东", "黄浦", "徐汇", "长宁", "静安", "普陀", "虹口", "杨浦", "闵行", "宝山", "嘉定", "金山", "松江", "青浦", "奉贤", "崇明",
    "浦东新区", "黄浦区", "徐汇区", "长宁区", "静安区", "普陀区", "虹口区", "杨浦区", "闵行区", "宝山区",
    # —— 天津主要区 ——
    "和平", "河东", "河西", "南开", "河北", "红桥", "东丽", "西青", "津南", "北辰", "武清", "宝坻", "滨海",
    # —— 重庆主要区 ——
    "渝中", "大渡口", "江北", "沙坪坝", "九龙坡", "南岸", "北碚", "渝北", "巴南",
    # —— 带省/市后缀（LLM 有时给完整名）——
    "江苏省", "浙江省", "广东省", "山东省", "湖北省", "湖南省", "四川省", "河南省",
    "河北省", "山西省", "陕西省", "福建省", "安徽省", "江西省", "辽宁省", "吉林省", "黑龙江省",
    "海南省", "贵州省", "云南省", "甘肃省", "青海省", "台湾省",
    "内蒙古自治区", "广西壮族自治区", "宁夏回族自治区", "新疆维吾尔自治区", "西藏自治区",
    "北京市", "上海市", "天津市", "重庆市",
    "香港特别行政区", "澳门特别行政区",
}


# ---------------------------------------------------------------- #
#  核心品牌词硬注入：pro 模型把具体品牌从 keywords 踢去 synonyms 是已知退化
#  零 token 成本兜底——只要主体概念命中，强制把品牌词提到 keywords 头部
# ---------------------------------------------------------------- #

# 主体概念 → 必须进入 keywords 的具体品牌/实体词列表
#  触发条件：keywords 或 query 里包含左侧任一概念词
#  动作：右侧品牌词从 synonyms 搬到 keywords 头部（去重保序）
#  注意：**全名优先**（中国移动 > 移动），避免 FT 用泛简称召回无关公告
_CORE_BRAND_MAP: Dict[str, List[str]] = {
    # —— 运营商主体（全名必须在前，防止"移动警务""联通工程""广电旅游局"污染 FT）——
    "运营商": ["中国移动", "中国电信", "中国联通", "中国铁塔", "中国广电", "通信运营商"],
    "三大运营商": ["中国移动", "中国电信", "中国联通"],
    "四大运营商": ["中国移动", "中国电信", "中国联通", "中国广电"],
    "通信运营商": ["中国移动", "中国电信", "中国联通", "中国铁塔", "中国广电"],
    # —— 金融主体 ——
    "银行": ["工商银行", "建设银行", "农业银行", "中国银行", "交通银行", "招商银行", "邮储银行"],
    "国有银行": ["工商银行", "建设银行", "农业银行", "中国银行", "交通银行", "邮储银行"],
    "股份制银行": ["招商银行", "兴业银行", "中信银行", "浦发银行", "民生银行", "光大银行"],
    # —— 能源主体 ——
    "电力": ["国家电网", "南方电网", "华能集团", "华电集团", "国家电投", "大唐集团", "中核集团"],
    "电网": ["国家电网", "南方电网"],
    "石油": ["中石油", "中石化", "中海油"],
    "石化": ["中石化"],
    "中石油": ["中石油"],
    # —— 交通主体 ——
    "铁路": ["国铁集团", "中铁集团", "中铁建"],
    "高铁": ["国铁集团", "中铁集团", "中铁建"],
    "航空": ["国航", "东航", "南航", "海航", "厦航"],
    "机场": ["机场"],
    # —— 其他常见主体 ——
    "医院": ["人民医院", "中心医院", "卫生院", "中医院", "妇幼保健院"],
    "学校": ["中小学", "幼儿园", "中学", "小学", "职业学校"],
    "教育": ["中小学", "幼儿园", "中学", "小学", "培训机构"],
    "烟草": ["烟草集团", "中烟"],
    "邮政": ["邮政集团", "邮储银行"],
}

# 同义词归一化 → _CORE_BRAND_MAP 的实际 key
#  比如"运营商项目"包含"运营商"，但 "通信运营商" 是精确 key，直接命中
_BRAND_TRIGGER_KEYS = set(_CORE_BRAND_MAP.keys())


def _inject_brand_keywords(cond: Dict[str, Any], query: str = "") -> Dict[str, Any]:
    """硬注入品牌词：检测 keywords/query 里是否有主体概念，如果有就把对应的具体品牌词
    从 synonyms 搬到 keywords 头部。零 token 成本兜底 pro 模型把品牌词踢去 synonyms 的退化。

    关键设计：全名优先 + 简称清洗
    - 运营商注入 "中国移动/中国电信/中国联通"（全名），不注入泛简称 "移动/联通/电信"
    - 注入全名时同时从 syn 里摘掉对应的泛简称（防止 FT 里同时有 "中国移动" 和 "移动"
      导致 "移动警务""联通工程" 这类完全无关的公告被召回）
    """
    keywords = [str(w).strip() for w in (cond.get("keywords") or []) if str(w).strip()]
    synonyms = [str(w).strip() for w in (cond.get("synonyms") or []) if str(w).strip()]
    blob = (query or "") + " " + " ".join(keywords)

    to_inject: List[str] = []
    for trigger, brands in _CORE_BRAND_MAP.items():
        if trigger in blob:
            for b in brands:
                if b not in to_inject:
                    to_inject.append(b)

    if not to_inject:
        return cond

    # 从 synonyms 里摘掉要注入的品牌词全名
    syn_set = set(to_inject)
    synonyms = [s for s in synonyms if s not in syn_set]

    # 关键：如果注入了全名，同时摘掉 syn 里的泛简称
    #  防止 FT "中国移动" + "移动" 双召回（"移动" 太泛会匹配任何带"移动"的公告）
    _FULL_NAME_TO_SHORT = {
        "中国移动": ["移动"],
        "中国电信": ["电信"],
        "中国联通": ["联通"],
        "中国铁塔": ["铁塔"],
        "中国广电": ["广电"],
        "国家电网": ["电网"],
        "南方电网": ["电网"],
    }
    for full_name in to_inject:
        shorts = _FULL_NAME_TO_SHORT.get(full_name, [])
        if shorts:
            synonyms = [s for s in synonyms if s not in set(shorts)]
            # 也从原始 keywords 里摘掉泛简称（如果 LLM 自己放进去了）
            keywords = [k for k in keywords if k not in set(shorts)]

    # 注入到 keywords 头部（去重保序）
    existing = set(keywords)
    injected = [b for b in to_inject if b not in existing]
    keywords = injected + keywords

    # keywords 也要去重
    _seen = set()
    keywords = [w for w in keywords if not (w in _seen or _seen.add(w))]

    # 写回 cond（cap：keywords 上限 12，synonyms 上限 12）
    cond["keywords"] = keywords[:12]
    cond["synonyms"] = synonyms[:12]
    if injected:
        logger.info(f"[ai_search] 品牌词硬注入 +{len(injected)} → {injected[:5]}")
    return cond


def _expand_region_aliases(query: str, cond: Dict[str, Any]) -> Dict[str, Any]:
    """已废弃：地区过滤由 region_code 字段 + LIKE 前缀独立处理，synonyms 塞地区城市反而稀释业务关键词排名。
    保留函数签名兼容旧调用点，但不再往 synonyms 里加东西。"""
    return cond


def _filter_region_words_from_cond(cond: Dict[str, Any]) -> Dict[str, Any]:
    """兜底：从 synonyms 和 keywords 里摘掉 REGION_WORD_SET 命中的地区词。
    即使 prompt 改了 / _expand_region_aliases 空了，LLM 仍可能把地区词偷偷塞进 syn/kw。"""
    if not REGION_WORD_SET:
        return cond
    before_syn = len(cond.get("synonyms") or [])
    before_kw = len(cond.get("keywords") or [])
    for key in ("keywords", "synonyms"):
        words = cond.get(key) or []
        cond[key] = [w for w in words if w not in REGION_WORD_SET]
    removed = (before_syn - len(cond.get("synonyms") or [])) + (before_kw - len(cond.get("keywords") or []))
    if removed:
        logger.info(f"[ai_search] 过滤地区词 -{removed} → syn剩{len(cond.get('synonyms') or [])} kw剩{len(cond.get('keywords') or [])}")
    return cond


def _fallback_keywords(query: str) -> List[str]:
    """LLM 不可用时的中文分词（零依赖）：
    - 先按标点/空白拆句
    - 每个片段用双字滑窗（"医院信息化建设" → 医院/信息/化建/建设）
    - 再剥掉过于泛化的 1 字词尾（"化"、"设"、"的"…）
    - 去重保序，最多 8 个
    这样 LLM 挂了后 "医院信息化建设" 不会整串卡死关键词匹配。"""
    parts = re.split(r"[,，、。.\s（）()\[\]【】]+", query or "")
    out: List[str] = []
    seen: set = set()
    _GENERIC = {"化", "设", "建", "的", "和", "及", "与", "或", "等", "类", "项目", "工程", "服务", "采购", "建设"}
    for p in parts:
        p = p.strip()
        if len(p) < 2:
            continue
        out.append(p)          # 先把整片段加进去（"珠三角消防工程"）
        seen.add(p)
        # 2-4 字滑窗
        for ln in (3, 4, 2):
            for i in range(0, len(p) - ln + 1):
                seg = p[i:i + ln]
                if seg in seen or seg in _GENERIC:
                    continue
                # 段尾是泛化字就去掉（"信息化"→保留，"化建"→去掉"化"）
                if ln >= 3 and seg[-1] in _GENERIC and seg[:-1] not in seen and len(seg[:-1]) >= 2:
                    continue
                seen.add(seg)
                out.append(seg)
        # 剥掉整片段里的常见尾缀后保留（"医院信息化建设" → 剥掉"建设" → "医院信息化"）
        for suf in ("建设", "工程项目", "项目", "工程", "服务", "采购", "招标", "投标"):
            if p.endswith(suf):
                stem = p[:-len(suf)]
                if len(stem) >= 2 and stem not in seen:
                    seen.add(stem)
                    out.append(stem)
    # 过滤单泛化字
    out = [w for w in out if w not in _GENERIC]
    return out[:8] or ([query.strip()] if query.strip() else [])


def _default_cond(query: str) -> Dict[str, Any]:
    return dict(keywords=_fallback_keywords(query), region_code=None, region_name=None,
                date_from=None, date_to=None, notice_type=None,
                procure_type=None, customer_group=None,
                budget_min=None, budget_max=None, synonyms=[], exclude_keywords=[])


def translate_query(query: str) -> Tuple[Dict[str, Any], bool]:
    """大白话 → 结构化条件。返回 (条件, LLM 是否成功)。失败降级为纯关键词。
    带 Redis 缓存（TTL 600s），相同 query 直接返回缓存结果。"""
    # 缓存查询
    ck = cache_key("ai_translate", query)
    cached = cache_get(ck)
    if cached is not None:
        logger.debug(f"[ai_search] 转译缓存命中: {query[:30]}")
        return cached, True

    default = _inject_brand_keywords(_expand_region_aliases(query, _default_cond(query)), query)
    model_cfg = svc.get_model("search")
    if not (model_cfg.get("api_key") or settings.deepseek_api_key):
        return default, False
    try:
        from app.services.llm import chat_json
        prompt = svc.get_prompt("prompt.search_translate", TRANSLATE_PROMPT)
        # 用 replace 而非 format：Prompt 可在 admin 后台编辑，避免用户写入花括号导致格式化异常
        prompt_text = prompt.replace("{today}", _today())
        # 转译是结构化 JSON 提取任务，用 qwen-turbo 加速（比 qwen-plus 快 2~3x）
        translate_model = "qwen-turbo" if model_cfg.get("provider") == "alibaba" else model_cfg.get("model")
        data = chat_json(
            [
                {"role": "system", "content": prompt_text},
                {"role": "user", "content": query},
            ],
            expect="object",
            temperature=0,
            timeout=15,
            json_mode=True,
            tag="translate",
            model_override=translate_model,
            base_url_override=model_cfg.get("base_url"),
            api_key_override=model_cfg.get("api_key"),
        )
        if not isinstance(data.get("keywords"), list) or not data["keywords"]:
            data["keywords"] = default["keywords"]
        syn = data.get("synonyms")
        data["synonyms"] = [str(s).strip() for s in syn if isinstance(s, str) and s.strip()][:10] \
            if isinstance(syn, list) else []
        exc = data.get("exclude_keywords")
        data["exclude_keywords"] = [str(s).strip() for s in exc
                                    if isinstance(s, str) and str(s).strip()][:6] \
            if isinstance(exc, list) else []
        for k in default:
            data.setdefault(k, default[k])
        # 维度权重：LLM 按用户意图给出，归一化到合计 100；缺失/非法则留空走代码默认
        w = data.get("weights")
        if isinstance(w, dict):
            vals = {k: max(0.0, float(w.get(k) or 0)) for k in ("topic", "region", "type", "time")}
            tot = sum(vals.values())
            if tot > 0:
                data["weights"] = {k: round(v / tot * 100, 1) for k, v in vals.items()}
            else:
                data.pop("weights", None)
        else:
            data.pop("weights", None)
        result = _expand_region_aliases(query, data)
        # 品牌词硬注入：兜底 pro 模型把具体品牌踢去 synonyms 的退化
        result = _inject_brand_keywords(result, query)
        # 兜底：从 syn/kw 里摘掉 REGION_WORD_SET 命中的地区词（prompt 可能不听话）
        result = _filter_region_words_from_cond(result)
        # 写入缓存（转译结果对同一 query 高度稳定，缓存 1 小时，减少重复 LLM 与结果抖动）
        cache_set(ck, result, ttl=3600)
        return result, True
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[ai_search] 转译失败，降级关键词: {e}")
        return default, False


# ---------------------------------------------------------------- #
#  2. FULLTEXT 索引探测 + 布尔模式查询构造
# ---------------------------------------------------------------- #

_ft_cache: Dict[str, Any] = {"t": 0.0, "cols": None}


def _ft_columns() -> Optional[List[str]]:
    """返回 FULLTEXT 索引覆盖列（优先含 content_text 的索引），None=无索引。缓存 300s。"""
    now = time.time()
    if _ft_cache["cols"] is not None and now - _ft_cache["t"] < FT_INDEX_CACHE_S:
        return _ft_cache["cols"]
    cols: Optional[List[str]] = None
    try:
        from app.database import SessionLocal
        db = SessionLocal()
        try:
            rows = db.execute(text(
                "SELECT INDEX_NAME, COLUMN_NAME FROM information_schema.STATISTICS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'bid_info' "
                "AND INDEX_TYPE = 'FULLTEXT' ORDER BY INDEX_NAME, SEQ_IN_INDEX"
            )).fetchall()
            if rows:
                by_name: Dict[str, List[str]] = {}
                for name, col in rows:
                    by_name.setdefault(name, []).append(col)
                for _, cols_ in by_name.items():
                    if "content_text" in cols_:
                        cols = cols_
                        break
                if cols is None:
                    cols = list(by_name.values())[0]
        finally:
            db.close()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[ai_search] FULLTEXT 索引探测失败，走 LIKE: {e}")
        cols = None
    _ft_cache.update(t=now, cols=cols)
    if cols:
        logger.info(f"[ai_search] FULLTEXT 索引可用: {cols}")
    return cols


_FT_SPECIAL = re.compile(r'[+\-<>()~*"@\\]')


def build_ft_query(keywords: List[str], mode: str = "or",
                   extra: Optional[List[str]] = None) -> Tuple[Optional[str], List[str]]:
    """构造 FULLTEXT 布尔模式表达式。
    - 关键词必须带引号（ngram 下裸词会被拆成单 bigram 全库噪音）
    - AND 用 + 前缀；len<2 的词 ngram 无法索引，丢弃
    - 全部词都过短 → 返回 (None, dropped)（AGAINST('') 会 1064，整层跳过 FT）
    - keywords 优先占前 8 位，synonyms 只填剩余到 12（避免同义词挤掉业务主体词）
    返回 (表达式或 None, 被丢弃的短词列表)。"""
    dropped: List[str] = []
    seen = set()
    cleaned: List[str] = []

    def _push(w_list: List[str], cap: int) -> None:
        for w in w_list:
            if len(cleaned) >= cap:
                break
            w = _FT_SPECIAL.sub("", str(w or "")).strip()
            if not w:
                continue
            if len(w) < 2:
                if w not in dropped:
                    dropped.append(w)
                continue
            if w in seen:
                continue
            seen.add(w)
            cleaned.append(w)

    # keywords 先入池（上限 8，保证核心词优先）——也要剔除纯地区词，
    # 否则 translate 把"广东/广西"塞进 keywords 会直接把召回池放大 3x
    _push([w for w in (keywords or []) if str(w).strip() not in REGION_WORD_SET], 8)
    # extra/synonyms 补位：剔除纯地区词，只填剩余到 12
    if extra:
        _push([w for w in extra if str(w).strip() not in REGION_WORD_SET], 12)

    if not cleaned:
        return None, dropped
    if mode == "and" and len(cleaned) >= 2:
        expr = " ".join(f'+\"{w}\"' for w in cleaned)
    else:
        expr = " ".join(f'\"{w}\"' for w in cleaned)
    return expr, dropped


# ---------------------------------------------------------------- #
#  3. 知识库粗筛（FULLTEXT 为主，LIKE 兜底）
# ---------------------------------------------------------------- #

def _notice_type_id(name: str) -> Optional[int]:
    try:
        from app.database import SessionLocal
        db = SessionLocal()
        try:
            row = db.execute(
                text("SELECT id FROM dict_notice_type WHERE name LIKE :n LIMIT 1"),
                {"n": f"%{name}%"},
            ).fetchone()
            return int(row[0]) if row else None
        finally:
            db.close()
    except Exception:
        return None


def search_candidates(cond: Dict[str, Any], query: str = ""
                      ) -> Tuple[List[Dict[str, Any]], bool, Dict[str, Any]]:
    """按条件粗筛候选（明确意图 = 强拦截）。

    分层策略（严格 → 放宽），地区是铁律、永不放开：
      L0 全条件（地区 + 时间 + 类型）
      L1 放时间
      L2 放时间 + 类型
    每层内 match 顺序：FT(+同义词) → FT(仅关键词) → LIKE 兜底。
    层级一有结果即采用（地区不会因结果少而放开）；全空且无地区约束才退纯最新。
    返回 (候选列表, 是否放宽了日期, 诊断 meta)。"""
    keywords = cond.get("keywords") or []
    synonyms = cond.get("synonyms") or []
    has_region = _has_region_constraint(cond)
    has_date = bool(cond.get("date_from") or cond.get("date_to"))
    has_type = bool(cond.get("notice_type") or cond.get("procure_type") or cond.get("customer_group"))

    meta: Dict[str, Any] = {"match_mode": "latest", "relax_level": "latest",
                            "dropped_short": [], "region_locked": has_region}

    # ---- 条件严格度层（地区始终保留）----
    raw_levels = [{"region": has_region, "date": has_date, "type": has_type, "label": "strict"}]
    if has_date:
        raw_levels.append({"region": has_region, "date": False, "type": has_type, "label": "date_relaxed"})
    if has_date or has_type:
        raw_levels.append({"region": has_region, "date": False, "type": False, "label": "loose"})
    levels: List[Dict[str, Any]] = []
    seen_lv: set = set()
    for L in raw_levels:
        k = (L["region"], L["date"], L["type"])
        if k not in seen_lv:
            seen_lv.add(k)
            levels.append(L)

    # ---- 关键词匹配策略 ----
    ft_cols = _ft_columns()
    matches: List[Tuple[str, Optional[Dict[str, Any]]]] = []
    if ft_cols and keywords:
        or_expr, dropped1 = build_ft_query(keywords, "or")
        exp_expr, dropped2 = build_ft_query(keywords, "or", extra=synonyms)
        meta["dropped_short"] = sorted(set(dropped1 + dropped2))
        if exp_expr and or_expr and exp_expr != or_expr:
            matches.append(("ft_or_exp", {"kind": "ft", "cols": ft_cols, "expr": exp_expr}))
        if or_expr:
            matches.append(("ft_or", {"kind": "ft", "cols": ft_cols, "expr": or_expr}))
    matches.append(("like_or", {"kind": "like"}))

    # ---- 逐层取数 ----
    for L in levels:
        merged: Dict[int, Dict[str, Any]] = {}
        order: List[str] = []
        for mname, match in matches:
            rows = _fetch_rows(cond, match, use_region=L["region"],
                               use_date=L["date"], use_type=L["type"])
            for r in rows:
                if r["id"] not in merged:
                    merged[r["id"]] = r
                    order.append(mname)
            if len(merged) >= MIN_CANDIDATES:
                break
        if merged:
            meta["match_mode"] = order[0] if order else "like"
            meta["relax_level"] = L["label"]
            meta["layer_counts"] = {m: order.count(m) for m in set(order)}
            date_relaxed = bool(has_date and not L["date"])
            candidates = [merged[k] for k in merged]
            candidates, sem_meta = _augment_with_semantic(
                candidates, cond, query,
                use_region=L["region"], use_date=L["date"], use_type=L["type"])
            meta.update(sem_meta)
            return candidates, date_relaxed, meta

    # ---- 全空 ----
    if has_region:
        # 地区强拦截：不给外地结果，直接空态（前端提示该地区暂无匹配）
        meta["relax_level"] = "empty_region"
        return [], has_date, meta

    # 无地区约束 → 纯最新兜底
    rows = _fetch_rows(dict(cond, keywords=[]), None,
                       use_region=False, use_date=False, use_type=False)
    meta["match_mode"] = "latest"
    meta["relax_level"] = "latest"
    rows, sem_meta = _augment_with_semantic(rows, cond, query,
                                            use_region=False, use_date=False, use_type=False)
    meta.update(sem_meta)
    return rows, has_date, meta


def _strong_filters(cond: Dict[str, Any], params: Dict[str, Any],
                    use_region: bool = True, use_date: bool = True,
                    use_type: bool = True) -> List[str]:
    """构造「明确意图 → 强拦截」的 WHERE 片段（地区/时间/类型），供召回与计数共用。
    参数写入 params，返回 where 列表（用别名 b）。"""
    out: List[str] = []
    if use_region:
        prefixes = cond.get("region_prefixes")
        code = str(cond.get("region_code") or "").strip()
        rp: List[str] = []
        if prefixes:
            for i, p in enumerate(prefixes):
                params[f"_rp{i}"] = p + "%"
                rp.append(f"b.region_code LIKE :_rp{i}")
        elif len(code) == 6 and code.isdigit():
            if code.endswith("0000"):
                params["_rp"] = code[:2] + "%"
                rp.append("b.region_code LIKE :_rp")
            elif code.endswith("00"):
                params["_rp"] = code[:4] + "%"
                rp.append("b.region_code LIKE :_rp")
            else:
                params["_rp"] = code
                rp.append("b.region_code = :_rp")
        if rp:
            out.append("(" + " OR ".join(rp) + ")")
    if use_date:
        if cond.get("date_from"):
            params["_df"] = cond["date_from"]
            out.append("b.publish_time >= :_df")
        if cond.get("date_to"):
            params["_dt"] = cond["date_to"] + " 23:59:59"
            out.append("b.publish_time <= :_dt")
    if use_type:
        if cond.get("notice_type"):
            nid = _notice_type_id(cond["notice_type"])
            if nid:
                params["_nt"] = nid
                out.append("b.notice_type_id = :_nt")
        if cond.get("procure_type"):
            params["_pt"] = f"%{cond['procure_type']}%"
            out.append("b.procure_type LIKE :_pt")
        if cond.get("customer_group"):
            params["_cg"] = cond["customer_group"]
            out.append("b.customer_group = :_cg")
    return out


def _exclude_where(cond: Dict[str, Any], params: Dict[str, Any]) -> List[str]:
    """否定意图：exclude_keywords 命中标题或正文即排除（始终生效）。"""
    out: List[str] = []
    words = [str(w).strip() for w in (cond.get("exclude_keywords") or []) if str(w).strip()][:6]
    for i, w in enumerate(words):
        params[f"_ex{i}"] = f"%{w}%"
        out.append(f"(b.title NOT LIKE :_ex{i} AND b.content_text NOT LIKE :_ex{i})")
    return out


def _fetch_rows(cond: Dict[str, Any], match: Optional[Dict[str, Any]],
                use_region: bool = True, use_date: bool = True,
                use_type: bool = True) -> List[Dict[str, Any]]:
    """按一层策略取候选。match: {"kind":"ft","cols":[...],"expr":...} / {"kind":"like"} / None(纯最新)。

    明确意图 → 强拦截（SQL WHERE 硬过滤）：
    - use_region: 地区（region_prefixes / region_code）硬匹配，地区不符直接不进候选
    - use_date:   时间区间硬匹配
    - use_type:   公告类型 / 招采方式 / 客群硬匹配
    严禁 SELECT content / content_text 大列（snippet 只取 LEFT 前 400 字）。"""
    from app.database import SessionLocal
    db = SessionLocal()
    try:
        where = ["b.status = 1"]
        params: Dict[str, Any] = {}
        rank_expr_parts = []
        keywords = []
        match_cols = ""
        ft_expr = None

        # ===== 关键词匹配（硬过滤）=====
        if match and match["kind"] == "ft":
            ft_expr = match["expr"]
            match_cols = ", ".join(f"b.`{c}`" for c in match["cols"])
            where.append(f"MATCH({match_cols}) AGAINST(:ft IN BOOLEAN MODE) > 0")
            params["ft"] = ft_expr
        elif match and match["kind"] == "like":
            keywords = list(cond.get("keywords") or [])
            for s in cond.get("synonyms") or []:
                if s and s not in keywords:
                    keywords.append(s)
            keywords = keywords[:10]
            for i, kw in enumerate(keywords):
                params[f"kw{i}"] = f"%{kw}%"
                rank_expr_parts.append(
                    f"(CASE WHEN b.title LIKE :kw{i} THEN 2 ELSE 0 END"
                    f" + CASE WHEN b.content_text LIKE :kw{i} THEN 1 ELSE 0 END)"
                )
            if keywords:
                where.append("(" + " OR ".join(
                    f"b.title LIKE :kw{i} OR b.content_text LIKE :kw{i}"
                    for i in range(len(keywords))
                ) + ")")

        # ===== 地区/时间/类型强拦截 + 否定词排除 =====
        where.extend(_strong_filters(cond, params, use_region, use_date, use_type))
        where.extend(_exclude_where(cond, params))

        # ===== 预算过滤（始终硬过滤，超出预算的结果无意义）=====
        if cond.get("budget_min") is not None:
            where.append("b.budget >= :bmin")
            params["bmin"] = cond["budget_min"] * 10000
        if cond.get("budget_max") is not None:
            where.append("b.budget <= :bmax")
            params["bmax"] = cond["budget_max"] * 10000

        # ===== 构建 ORDER BY =====
        rank_expr = " + ".join(rank_expr_parts) if rank_expr_parts else ""
        if ft_expr:
            ft_select = f", MATCH({match_cols}) AGAINST(:ft IN BOOLEAN MODE) AS ft_rank"
            order_clause = "ft_rank DESC, b.publish_time DESC" if not rank_expr \
                else f"(ft_rank + {rank_expr}) DESC, b.publish_time DESC"
        else:
            order_clause = f"({rank_expr}) DESC, b.publish_time DESC" if rank_expr else "b.publish_time DESC"
            ft_select = ""

        sql = text(f"""
            SELECT b.id, b.title, b.tenderee, b.agency, b.procure_type,
                   b.publish_time, b.deadline, b.budget, b.winner_unit, b.project_code,
                   b.region_code, b.source_url,
                   COALESCE(r.name, '') AS region_name,
                   COALESCE(nt.name, '') AS notice_type,
                   LEFT(COALESCE(b.content_text, ''), 400) AS snippet
                   {ft_select}
            FROM bid_info b
            LEFT JOIN dict_region r ON r.code = b.region_code
            LEFT JOIN dict_notice_type nt ON nt.id = b.notice_type_id
            WHERE {' AND '.join(where)}
            ORDER BY {order_clause}
            LIMIT :lim
        """)
        params["lim"] = CANDIDATE_LIMIT
        rows = db.execute(sql, params).mappings().all()
        return [dict(r) for r in rows]
    finally:
        db.close()


# ---------------------------------------------------------------- #
#  3.5 语义向量召回（关键词 ∪ 向量 TopN）
# ---------------------------------------------------------------- #

def _semantic_enabled() -> bool:
    """语义召回开关（后台 param.search_semantic_recall，缺省开启）。"""
    try:
        return bool(svc.get("param.search_semantic_recall", True))
    except Exception:
        return True


def _fetch_bids_by_ids(ids: List[int]) -> List[Dict[str, Any]]:
    """按 id 批量取候选（字段与 _fetch_rows 一致），供语义召回补入关键词缺口。"""
    if not ids:
        return []
    from app.database import SessionLocal
    db = SessionLocal()
    try:
        in_clause = ", ".join(f":id{i}" for i in range(len(ids)))
        params = {f"id{i}": int(v) for i, v in enumerate(ids)}
        sql = text(f"""
            SELECT b.id, b.title, b.tenderee, b.agency, b.procure_type,
                   b.publish_time, b.deadline, b.budget, b.winner_unit, b.project_code,
                   b.region_code, b.source_url,
                   COALESCE(r.name, '') AS region_name,
                   COALESCE(nt.name, '') AS notice_type,
                   LEFT(COALESCE(b.content_text, ''), 400) AS snippet
            FROM bid_info b
            LEFT JOIN dict_region r ON r.code = b.region_code
            LEFT JOIN dict_notice_type nt ON nt.id = b.notice_type_id
            WHERE b.status = 1 AND b.id IN ({in_clause})
        """)
        rows = db.execute(sql, params).mappings().all()
        return [dict(r) for r in rows]
    finally:
        db.close()


def _semantic_extra_ok(cond: Dict[str, Any], r: Dict[str, Any],
                       use_region: bool, use_date: bool, use_type: bool) -> bool:
    """语义新增候选同样要服从强拦截（地区/时间/类型），避免绕过 SQL 硬过滤污染结果。"""
    if use_region and _region_match(cond, r.get("region_code")) is False:
        return False
    if use_date:
        df, dt = cond.get("date_from"), cond.get("date_to")
        if df or dt:
            s = str(r.get("publish_time") or "")[:10]
            if not s or (df and s < str(df)) or (dt and s > str(dt)):
                return False
    if use_type:
        nt = str(cond.get("notice_type") or "").strip()
        pt = str(cond.get("procure_type") or "").strip()
        if nt and nt not in str(r.get("notice_type") or ""):
            return False
        if pt and pt not in str(r.get("procure_type") or ""):
            return False
    exc = [str(w).strip() for w in (cond.get("exclude_keywords") or []) if str(w).strip()]
    if exc:
        blob = str(r.get("title") or "") + " " + str(r.get("snippet") or "")
        if any(w in blob for w in exc):
            return False
    return True


def _augment_with_semantic(candidates: List[Dict[str, Any]], cond: Dict[str, Any],
                           query: str, use_region: bool = True,
                           use_date: bool = True, use_type: bool = True
                           ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """向量语义召回：取语义 TopN 与关键词候选求并集，并给每条候选挂上 _sim（余弦）。
    新增候选同样受地区/时间/类型强拦截约束。失败/未建库/关闭时静默降级。"""
    if not query or not _semantic_enabled():
        return candidates, {"semantic_enabled": False}
    try:
        from app.services import embedding_service as emb
        cand_ids = [c["id"] for c in candidates]
        ordered, sim_by_id = emb.semantic_recall(query, SEMANTIC_TOPN, cand_ids)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[ai_search] 语义召回失败，降级关键词: {e}")
        return candidates, {"semantic_enabled": False}
    if not ordered:
        return candidates, {"semantic_enabled": True, "semantic_added": 0}

    ordered = [i for i in ordered if sim_by_id.get(i, 0.0) >= SEMANTIC_MIN_SIM]
    existing = {c["id"] for c in candidates}
    for c in candidates:
        s = sim_by_id.get(c["id"])
        if s is not None:
            c["_sim"] = s
    missing = [i for i in ordered if i not in existing]
    extra = _fetch_bids_by_ids(missing)
    # 语义新增候选必须同时通过地区/时间/类型强拦截，否则不并入
    extra = [r for r in extra
             if _semantic_extra_ok(cond, r, use_region, use_date, use_type)]
    for r in extra:
        r["_sim"] = sim_by_id.get(r["id"], 0.0)
    return candidates + extra, {"semantic_enabled": True, "semantic_added": len(extra)}


def _negative_semantic_filter(items: List[Dict[str, Any]],
                              cond: Optional[Dict[str, Any]]
                              ) -> Tuple[List[Dict[str, Any]], int]:
    """否定意图的语义过滤（#8）：exclude_keywords 的字面命中已由 SQL LIKE 拦掉，
    这里再用向量相似度捞出「字面不同、语义同类」的项（如"不要培训"→ 实训基地/职业院校课程）。
    只对用户明确说了"不要/排除"时生效；向量不可用时静默跳过。"""
    exc = [str(w).strip() for w in ((cond or {}).get("exclude_keywords") or [])
           if str(w).strip()][:2]
    if not exc or not items:
        return items, 0
    try:
        from app.services import embedding_service as emb
    except Exception:  # noqa: BLE001
        return items, 0
    ids = [it["id"] for it in items]
    bad: set = set()
    for w in exc:
        try:
            sims = emb.similarity_to_text(w, ids)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[ai_search] 否定语义过滤失败（{w}）: {e}")
            continue
        bad.update(bid for bid, s in sims.items() if s >= NEG_SIM_THRESHOLD)
    if not bad:
        return items, 0
    kept = [it for it in items if it["id"] not in bad]
    logger.info(f"[ai_search] 否定语义过滤: 剔除 {len(items) - len(kept)} 条（{exc}）")
    return kept, len(items) - len(kept)


def _dedup_by_title_prefix(items: List[Dict[str, Any]],
                           prefix_len: int = 18) -> List[Dict[str, Any]]:
    """标题前缀去重：同一项目的不同公告（招标/中标/更正）常共享标题前 15-20 字。
    project_code 为空时兜底用，避免同一项目多条霸占 Top10。"""
    seen: set = set()
    out: List[Dict[str, Any]] = []
    for it in items:
        pc = str(it.get("project_code") or "").strip()
        if pc:
            # 有 project_code 交给 _dedup_by_project 在后续处理
            out.append(it)
            continue
        title = str(it.get("title") or "").strip()
        key = title[:prefix_len] if len(title) >= prefix_len else title
        if key in seen:
            continue
        seen.add(key)
        out.append(it)
    return out


_TITLE_NOISE = re.compile(r"[\s\u3000（）()【】\[\]《》<>·\-—_/\\、,，.。:：;；\"'“”‘’|~*]")


def _dedup_by_exact_title(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """同一条公告被多个采集源重复入库时，标题完全一致 —— 只保留分数最高的一条。
    中文标点/空白差异先归一化；不改动 project_code 分支（那由 _dedup_by_project 负责）。"""
    seen: set = set()
    out: List[Dict[str, Any]] = []
    for it in items:  # 已按分数降序，先到即最高分
        key = _TITLE_NOISE.sub("", str(it.get("title") or ""))
        if key:
            if key in seen:
                continue
            seen.add(key)
        out.append(it)
    return out


def _dedup_by_project(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """按 project_code 合并同一项目的多条公告（招标/中标/更正）。
    保留分数最高的一条，并标注 variant_count（该项目共几条）；无 project_code 的不合并。"""
    if not items:
        return items
    seen: Dict[str, Dict[str, Any]] = {}
    out: List[Dict[str, Any]] = []
    for it in items:  # items 已按分数降序
        pc = str(it.get("project_code") or "").strip()
        if not pc:
            it["variant_count"] = 1
            out.append(it)
            continue
        if pc in seen:
            seen[pc]["variant_count"] = int(seen[pc].get("variant_count", 1)) + 1
            continue
        it["variant_count"] = 1
        seen[pc] = it
        out.append(it)
    return out


# ---------------------------------------------------------------- #
#  4. DeepSeek 语义打分（分批并行，单批失败只降级该批）
# ---------------------------------------------------------------- #

SCORE_PROMPT = """你是标讯相关性评分员。对每条候选公告，分别给出四个维度的吻合度（0~100 的整数），只给分维度，不要自己加权求和。

维度定义（100=完全吻合，0=完全不相关）：
- topic（主题吻合度）：公告标题、采购内容与用户检索主体的匹配程度。必须用连续刻度，不要只在两端取值：
    · 完全就是同一类项目 90~100
    · 明确属于同一业务领域（如搜"三大运营商"命中"铁塔/通信/运营商拓展业务"）70~88
    · 属于相关上下游或泛领域（如通信培训、网络工程）45~65
    · 只是地区/单位沾边、主题无关 10~40
    · 完全不同主题 0~8
- region（地区吻合度）：完全一致 100；同省或相邻 85；同大区 60；不同大区 0。用户未提地区时给 0（系统会忽略）。
- type（公告类型吻合度）：一致 100；相近 60；不符 0。用户未提类型时给 0（系统会忽略）。
- time（时间吻合度）：区间内 100；略超 70；明显超出 0。用户未提时间时给 0（系统会忽略）。

一致性要求（重要）：同一批里主题相近的公告，topic 分必须接近（例如两条"运营商拓展业务"不能一个 60 一个 10）；请按吻合程度给出有区分度的连续分数。

只输出 JSON：{"results":[{"id":1,"topic":82,"region":100,"type":90,"time":100}]}"""


# 启动时后台线程把源码 Prompt 强制刷进 DB（防 DB 覆盖源码的坑）
_force_sync_code_prompts_to_db()


def _lib_date_note() -> Tuple[str, str]:
    """查库内 publish_time 范围（缓存 600s）。返回 (范围串, 打分提示)。"""
    cache = _lib_date_note.__dict__
    now = time.time()
    if cache.get("range") is not None and now - cache.get("t", 0) < LIB_DATE_CACHE_S:
        return cache["range"], cache["note"]
    range_str, note = "", ""
    try:
        from app.database import SessionLocal
        db = SessionLocal()
        try:
            row = db.execute(text(
                "SELECT MIN(publish_time), MAX(publish_time) FROM bid_info WHERE status = 1"
            )).fetchone()
            if row and row[0]:
                mn, mx = str(row[0])[:10], str(row[1])[:10]
                range_str = f"{mn}~{mx}"
                note = (f"\n注意：用户要求的时间段与库内数据范围（{range_str}）不完全重合。"
                        f"日期不吻合时按主题、地区、公告类型的相关性给分，最多扣 10 分，"
                        f"不要因日期直接打低分。")
        finally:
            db.close()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[ai_search] 查库内日期范围失败: {e}")
    _lib_date_note.__dict__.update(t=now, range=range_str, note=note)
    return range_str, note


def _to_score(v: Any) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def _cond_note(cond: Optional[Dict[str, Any]]) -> str:
    """把转译出的结构化限定条件拼成打分提示（未限定的维度不提，避免误扣分）。"""
    if not cond:
        return ""
    parts = []
    if cond.get("region_name"):
        parts.append(f"地区限定={cond['region_name']}")
    if cond.get("notice_type"):
        parts.append(f"公告类型限定={cond['notice_type']}")
    if cond.get("procure_type"):
        parts.append(f"采招方式限定={cond['procure_type']}")
    if cond.get("date_from") or cond.get("date_to"):
        parts.append(f"时间限定={cond.get('date_from') or '不限'}~{cond.get('date_to') or '不限'}")
    if cond.get("budget_min") is not None:
        parts.append(f"预算≥{cond['budget_min']}万")
    if cond.get("budget_max") is not None:
        parts.append(f"预算≤{cond['budget_max']}万")
    if not parts:
        return ""
    return "\n用户限定条件（只对这些维度扣分）：" + "；".join(parts)


def _region_match(cond: Optional[Dict[str, Any]], region_code: Any) -> Optional[bool]:
    """判断候选是否落在用户地区约束内。
    True=命中 / False=明确不符或无法确认 / None=用户未限定地区（不判分）。
    大区用前缀集合；精确区划码按层级前缀比对；有约束但候选缺码时判 False（无法确认不算命中）。"""
    if not cond:
        return None
    prefixes = cond.get("region_prefixes")
    code = str(region_code or "").strip()
    if prefixes:
        if not code:
            return False
        return any(code.startswith(p) for p in prefixes)
    rc = str(cond.get("region_code") or "").strip()
    if len(rc) == 6 and rc.isdigit():
        if not code:
            return False
        if rc.endswith("0000"):
            return code.startswith(rc[:2])
        if rc.endswith("00"):
            return code.startswith(rc[:4])
        return code == rc
    return None


def _region_subscore(cond: Optional[Dict[str, Any]], region_code: Any) -> Optional[int]:
    """地区维度确定性命中分：命中 100 / 不符 0 / 无地区约束 None（交给模型）。"""
    m = _region_match(cond, region_code)
    if m is None:
        return None
    return 100 if m else 0


def _compose_score(s: Dict[str, Any], cond: Optional[Dict[str, Any]],
                   cand: Optional[Dict[str, Any]] = None) -> int:
    """把 LLM 返回的四维吻合度按权重合成总分（代码确定性加权，避免模型自求和出错）。
    地区维度：大区词（华南等）已落成地区码前缀，用候选 region_code 精确命中，不依赖模型。
    用户未限定的维度直接计满分权重；主题无关/地区不符时按硬规则压分。"""
    if s.get("score") is not None and s.get("topic") is None:
        return _to_score(s.get("score"))   # 兼容旧格式（直接给了总分）

    def _v(k: str) -> int:
        try:
            return max(0, min(100, int(float(s.get(k, 0)))))
        except (TypeError, ValueError):
            return 0

    topic = _v("topic")
    total = topic / 100 * W_TOPIC

    has_region = bool(cond and (cond.get("region_code") or cond.get("region_name")
                                or cond.get("region_prefixes")))
    has_type = bool(cond and cond.get("notice_type"))
    has_time = bool(cond and (cond.get("date_from") or cond.get("date_to")))

    region_zero = False
    if has_region:
        rs = _region_subscore(cond, (cand or {}).get("region_code"))
        rv = rs if rs is not None else _v("region")
        total += rv / 100 * W_REGION
        region_zero = (rv == 0)
    else:
        total += W_REGION

    total += (_v("type") / 100 * W_TYPE) if has_type else W_TYPE
    total += (_v("time") / 100 * W_TIME) if has_time else W_TIME

    # 语义相似度平滑：把加权总和与语义余弦做小幅融合，消除评分断崖（须在硬性封顶前，避免抬高地区越界项）
    sim = (cand or {}).get("_sim")
    if sim is not None:
        try:
            total = 0.85 * total + 0.15 * max(0.0, min(1.0, float(sim))) * 100
        except (TypeError, ValueError):
            pass
    total = int(round(total))

    if topic == 0:
        total = min(total, 25)
    if has_region and region_zero:
        total = min(total, 60)
    return max(0, min(100, total))


def _score_batch(query: str, batch: List[Dict[str, Any]], date_note: str,
                 cond_note: str = "", cond: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """对一个批次（SCORING_CHUNK 条）调用 LLM 打四维分；失败抛异常由调用方按批降级。"""
    from app.services.llm import chat_json
    model_cfg = svc.get_model("search")
    prompt = svc.get_prompt("prompt.search_score", SCORE_PROMPT)
    items = [
        {"id": c["id"], "title": c["title"],
         "snippet": (c.get("snippet") or "")[:120],
         "notice_type": c.get("notice_type"),
         "region": c.get("region_name")}
        for c in batch
    ]
    scores = chat_json(
        [
            {"role": "system", "content": prompt},
            {"role": "user", "content":
                f"用户检索意图：{query}{cond_note}{date_note}\n\n候选公告 JSON：\n"
                + json.dumps(items, ensure_ascii=False)},
        ],
        expect="array",
        json_mode=True,
        temperature=0,
        max_tokens=2000,
        timeout=60,
        tag="score",
        model_override=model_cfg.get("model"),
        base_url_override=model_cfg.get("base_url"),
        api_key_override=model_cfg.get("api_key"),
    )
    by_id = {int(s["id"]): s for s in scores
             if isinstance(s, dict) and s.get("id") is not None}
    out = []
    for c in batch:
        s = by_id.get(c["id"], {})
        out.append({**c, "score": _compose_score(s, cond, c),
                    "reason": (s.get("reason") or "")[:120]})
    return out


def _has_region_constraint(cond: Optional[Dict[str, Any]]) -> bool:
    """判断用户是否提了明确地区约束（region_code / region_name / region_prefixes 任一）。"""
    if not cond:
        return False
    return bool(cond.get("region_prefixes")
                or (cond.get("region_code") and len(str(cond["region_code"]).strip()) == 6)
                or cond.get("region_name"))


def _dim_weights(cond: Optional[Dict[str, Any]]) -> Tuple[float, float, float, float]:
    """按用户意图返回四维权重 (topic, region, type, time)，各自归一到 0~1 且合计=1。

    - 权重来源：LLM 转译出的 cond["weights"]（按意图动态定），缺失则用默认 W_*。
    - **未限定的维度权重直接剔除**（不白送满分），只用「用户真正关心的维度 + topic」归一化：
      例如没提地区，region 权重归 0，总分只由 topic/type/time 决定，避免弱相关项靠"满分维度"混入。
    """
    w = (cond or {}).get("weights") or {}
    wt = float(w.get("topic", W_TOPIC)) if w else float(W_TOPIC)
    has_r = _has_region_constraint(cond)
    has_t = bool(cond and (cond.get("notice_type") or cond.get("procure_type")))
    has_m = bool(cond and (cond.get("date_from") or cond.get("date_to")))
    wr = 0.0  # 地区已由召回层硬过滤（地区是铁律），候选几乎全部命中 → 无区分度，不参与加权
    wd = (float(w.get("type", W_TYPE)) if w else float(W_TYPE)) if has_t else 0.0
    wm = (float(w.get("time", W_TIME)) if w else float(W_TIME)) if has_m else 0.0
    tot = wt + wr + wd + wm
    if tot <= 0:
        return 1.0, 0.0, 0.0, 0.0
    return wt / tot, wr / tot, wd / tot, wm / tot


def score_candidates(query: str, candidates: List[Dict[str, Any]],
                     date_relaxed: bool = False,
                     cond: Optional[Dict[str, Any]] = None,
                     score_cap: Optional[int] = None,
                     ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """打分主入口：region/type/time 永远走规则，topic 走 LLM（语义判断）。

    维度分工（核心设计）：
    - region/type/time 是确定性维度 → 规则算，零 token、零偏移（用户提到地区时尤其可靠）
    - topic 是语义维度 → 只有 LLM 能判准 → 走 LLM
    - 四维权重按用户意图由转译层给出（cond.weights），未限定维度权重归零

    分支：
    1. LLM 可用 → _score_batch_single_topic（LLM 只打 topic，其余规则）
    2. LLM 不可用 / admin 强制 → _rule_score_batch（全规则兜底）

    返回 (按分数降序的完整结果, 诊断)。"""
    if not candidates:
        return [], {"batch_failures": 0, "llm_score_ok": False}

    model_cfg = svc.get_model("search")
    llm_available = bool(model_cfg.get("api_key") or settings.deepseek_api_key)
    # 后台开关：强制纯规则（param.search_force_rule_score）——零 token，精度略降，用于压测/降本
    try:
        force_rule = bool(svc.get("param.search_force_rule_score", False))
    except Exception:
        force_rule = False

    # ===== 路径 A：纯规则打分兜底（LLM 不可用 或 admin 强制）=====
    if force_rule or not llm_available:
        logger.info(f"[ai_search] 规则兜底打分（{'admin强制' if force_rule else 'LLM不可用'}）: {query[:30]}")
        cap = score_cap or SCORE_CAP
        if len(candidates) > cap:
            candidates = _cap_by_prescore(query, candidates, cond, cap)
        results = _rule_score_batch(query, candidates, cond)
        results.sort(key=lambda x: x["score"], reverse=True)
        return results, {"batch_failures": 0, "llm_score_ok": True, "mode": "rule"}

    # ===== 路径 B：LLM 只打 topic，region/type/time 规则化（默认主路径）=====
    cap = score_cap or SCORE_CAP
    if len(candidates) > cap:
        candidates = _cap_by_prescore(query, candidates, cond, cap)

    date_note = ""
    if date_relaxed:
        _, date_note = _lib_date_note()
    cond_note = _cond_note(cond)

    batches = [candidates[i:i + SCORING_CHUNK]
               for i in range(0, len(candidates), SCORING_CHUNK)]
    batch_results: List[Optional[List[Dict[str, Any]]]] = [None] * len(batches)
    batch_failures = 0

    logger.info(f"[ai_search] LLM-topic + 规则三维打分: {query[:30]}, 候选={len(candidates)}, 批次={len(batches)}")

    with ThreadPoolExecutor(max_workers=SCORE_WORKERS) as ex:
        futs = {ex.submit(_score_batch_single_topic, query, b, date_note, cond_note, cond): i
                for i, b in enumerate(batches)}
        for fut in as_completed(futs):
            i = futs[fut]
            try:
                batch_results[i] = fut.result()
            except Exception as e:  # noqa: BLE001
                batch_failures += 1
                logger.warning(f"[ai_search] topic 打分批次 {i + 1}/{len(batches)} 失败，规则降级: {e}")
                batch_results[i] = _rule_score_batch(query, batches[i], cond)

    results: List[Dict[str, Any]] = []
    for br in batch_results:
        results.extend(br or [])
    results.sort(key=lambda x: x["score"], reverse=True)
    return results, {"batch_failures": batch_failures,
                     "llm_score_ok": batch_failures == 0, "mode": "llm-topic"}


def _cap_by_prescore(query: str, candidates: List[Dict[str, Any]],
                     cond: Optional[Dict[str, Any]],
                     cap: int) -> List[Dict[str, Any]]:
    """按 cap 截断候选：标题前缀去重后，用混合预排（规则分 + 语义向量）取 Top cap。"""
    cands = _dedup_by_title_prefix(candidates)
    if len(cands) <= cap:
        return cands
    # 有语义向量时：规则分排前 70% + 语义补齐到 cap
    if any(c.get("_sim") is not None for c in cands):
        rule_scored = _rule_score_batch(query, cands, cond)
        rule_scored.sort(key=lambda x: x["score"], reverse=True)
        n_rule = max(1, int(cap * 0.7))
        pool: List[Dict[str, Any]] = []
        seen: set = set()
        for c in rule_scored[:n_rule]:
            c.pop("score", None); c.pop("reason", None)
            pool.append(c); seen.add(c["id"])
        for c in sorted(cands, key=lambda x: x.get("_sim", -1), reverse=True):
            if len(pool) >= cap:
                break
            if c["id"] not in seen:
                pool.append(c); seen.add(c["id"])
        logger.info(f"[ai_search] 混合预排: 规则{n_rule} + 语义补到{cap}")
        return pool
    # 无语义：纯规则分预排
    rule_scored = _rule_score_batch(query, cands, cond)
    rule_scored.sort(key=lambda x: x["score"], reverse=True)
    kept = rule_scored[:cap]
    for c in kept:
        c.pop("score", None); c.pop("reason", None)
    logger.info(f"[ai_search] 纯规则预排: {len(cands)}→{cap}")
    return kept


def _local_score(query: str, candidates: List[Dict[str, Any]],
                 cond: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """降级/粗排：本地关键词加权打分。
    优先使用 LLM 转译后的 keywords + synonyms，失败时用原始 query 分词。"""
    kws = _collect_kws(query, cond)
    out = []
    for c in candidates:
        text_blob = (c["title"] or "") + " " + (c.get("snippet") or "")
        text_lower = text_blob.lower()
        # 标题命中权重更高
        title_lower = (c.get("title") or "").lower()
        hits = sum(2 for k in kws if k.lower() in title_lower)
        hits += sum(1 for k in kws if k.lower() in text_lower and k.lower() not in title_lower)
        max_hits = len(kws) * 3  # 标题命中满分
        score = int(hits / max_hits * 90) if max_hits else 0
        out.append({**c, "score": score, "reason": "本地关键词匹配"})
    return sorted(out, key=lambda x: x["score"], reverse=True)


def _collect_kws(query: str, cond: Optional[Dict[str, Any]] = None) -> List[str]:
    """统一关键词收集：优先用 LLM 转译的 keywords + synonyms，失败时用原始 query 分词。"""
    if cond:
        kws = list(cond.get("keywords") or []) + list(cond.get("synonyms") or [])
    else:
        kws = _fallback_keywords(query)
    return [k for k in kws if len(k) >= 2][:12]


# ---------------------------------------------------------------- #
#  4.5 规则化打分（零 token 消耗，当有地区约束或完全不需要 LLM 时走这个分支）
# ---------------------------------------------------------------- #

def _rule_region_score(cond: Optional[Dict[str, Any]], region_code: Any) -> int:
    """地区维度规则打分：精确命中 100，同省/同大区 75~90，越界 0，未限定 100。"""
    if not cond:
        return 100
    prefixes = cond.get("region_prefixes")
    rc = str(cond.get("region_code") or "").strip()
    code = str(region_code or "").strip()

    # 邻接查询（X周边/附近）：邻市满分，核心城市本身降权，其余不相关
    core = str(cond.get("surround_core") or "").strip()
    if core:
        if not code:
            return 0
        core_prefix = str((CITY_NEIGHBORS.get(core) or {}).get("code") or "")
        if core_prefix and code.startswith(core_prefix):
            return 85    # 核心城市本身：用户要的是周边，略降权
        if prefixes and any(code.startswith(p) for p in prefixes):
            return 100   # 目标邻市
        return 0

    # 用户未限定地区 → 给满分（不扣分）
    if not prefixes and (not rc or len(rc) != 6):
        return 100

    # 有约束但候选无码 → 无法确认，判 0
    if not code:
        return 0

    # 大区前缀集合匹配：命中任一前缀即视为完全落在用户要的范围内 → 100
    if prefixes:
        if any(code == p or code.startswith(p) for p in prefixes):
            return 100
        return 0

    # 单一 region_code 匹配
    if rc.endswith("0000"):
        # 省级码 → 同省 90
        if code.startswith(rc[:2]):
            return 90
        return 0
    if rc.endswith("00"):
        # 市级码 → 只认同市；同省其他市不算命中（用户明确到市，不应被邻市结果污染）
        if code.startswith(rc[:4]):
            return 95
        return 0
    # 区县级 → 精确 100
    if code == rc:
        return 100
    if code.startswith(rc[:4]):
        return 90
    if code.startswith(rc[:2]):
        return 75
    return 0


def _rule_time_score(cond: Optional[Dict[str, Any]], publish_time: Any) -> int:
    """时间维度规则打分：区间内 100，超出 ≤7天 80，≤30天 50，明显超 0，未限定 100。"""
    if not cond:
        return 100
    df = cond.get("date_from")
    dt = cond.get("date_to")
    if not df and not dt:
        return 100
    if not publish_time:
        return 50  # 无发布时间，给中间分

    from datetime import datetime, timedelta
    try:
        pt = datetime.strptime(str(publish_time)[:10], "%Y-%m-%d")
    except ValueError:
        return 50

    score = 100

    if df:
        try:
            d0 = datetime.strptime(str(df), "%Y-%m-%d")
            delta = (d0 - pt).days  # 正值=发布早于起始日
            if delta > 0:
                if delta <= 7:
                    score = min(score, 80)
                elif delta <= 30:
                    score = min(score, 50)
                else:
                    score = min(score, 0)
        except ValueError:
            pass

    if dt:
        try:
            d1 = datetime.strptime(str(dt), "%Y-%m-%d")
            delta = (pt - d1).days  # 正值=发布晚于截止日
            if delta > 0:
                if delta <= 7:
                    score = min(score, 80)
                elif delta <= 30:
                    score = min(score, 50)
                else:
                    score = min(score, 0)
        except ValueError:
            pass

    return score


def _rule_type_score(cond: Optional[Dict[str, Any]], notice_type: Any,
                     procure_type: Any) -> int:
    """公告类型规则打分：精确匹配 100，模糊 80，未限定 100，不符 0。"""
    if not cond:
        return 100
    nt = str(cond.get("notice_type") or "").strip()
    pt = str(cond.get("procure_type") or "").strip()
    if not nt and not pt:
        return 100

    cand_nt = str(notice_type or "").strip()
    cand_pt = str(procure_type or "").strip()

    score = 100
    matched = False

    if nt:
        if cand_nt and nt in cand_nt:
            matched = True
        else:
            score = 0  # 用户明确指定了公告类型但不符 → 给 0

    if pt:
        if cand_pt and pt in cand_pt:
            matched = True
        else:
            score = min(score, 80 if nt else 0)  # 采招方式没匹配 → 扣到 80 或 0

    return score


def _rule_topic_score(query: str, cond: Optional[Dict[str, Any]],
                      cand: Dict[str, Any]) -> int:
    """主题维度规则打分：关键词命中 + 向量相似度动态融合。

    核心设计：关键词可信（kw≥50）时为主导 60:40；关键词一般（20-49）时各半；
    关键词很弱（<20）时向量拉主导 20:80——兜底场景（LLM 挂了，fallback_keywords 滑窗
    出来的词通常只弱命中 body）靠向量把分拉上去。

    纯语义命中（kw=0）门槛 65 比原 70 稍松：兜底时向量是唯一信号，过严会全空。"""
    if cond:
        core = [str(k) for k in (cond.get("keywords") or []) if len(str(k)) >= 2][:12]
        syn = [str(k) for k in (cond.get("synonyms") or []) if len(str(k)) >= 2][:12]
    else:
        core, syn = _fallback_keywords(query), []
    if not core:                       # 核心词为空（如已被周边清洗），退回同义词做主题词
        core, syn = syn, []

    text_blob = (cand.get("title") or "") + " " + (cand.get("snippet") or "")
    text_lower = text_blob.lower()
    title_lower = (cand.get("title") or "").lower()

    if core:
        title_hits = sum(2 for k in core if k.lower() in title_lower)
        body_hits = sum(1 for k in core if k.lower() in text_lower and k.lower() not in title_lower)
        syn_hits = sum(0.5 for k in syn if k.lower() in text_lower)   # 同义词只算半权
        max_hits = len(core) * 3
        kw_score = int(round((title_hits + body_hits + syn_hits) / max_hits * 100))
        kw_score = min(100, max(0, kw_score))
    else:
        kw_score = 0

    sim = cand.get("_sim")
    if sim is not None:
        try:
            sim_score = int(round(max(0.0, min(1.0, float(sim))) * 100))
            if kw_score == 0:
                # 纯语义命中（关键词 0）：门槛 65 比原 70 松（兜底时向量是唯一信号）
                return sim_score if sim_score >= 65 else 0
            # 动态权重：关键词越强越信关键词，关键词越弱越靠向量兜底
            if kw_score >= 50:
                w_kw, w_sim = 0.6, 0.4
            elif kw_score >= 20:
                w_kw, w_sim = 0.5, 0.5
            else:
                w_kw, w_sim = 0.2, 0.8   # kw<20 时向量拉主导，兜底关键！
            fused = kw_score * w_kw + sim_score * w_sim
            # 融合后分不低于 kw_score（不压低关键词已经命中的公告）
            return min(100, max(kw_score, int(round(fused))))
        except (TypeError, ValueError):
            pass
    return kw_score


def _rule_score_batch(query: str, batch: List[Dict[str, Any]],
                      cond: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """纯规则打分：region/type/time/topic 全确定性计算，零 token 零延迟。
    权重按用户意图动态取（cond.weights），未限定维度权重归零、不白送满分。"""
    wt, wr, wd, wm = _dim_weights(cond)
    out = []
    for c in batch:
        topic = _rule_topic_score(query, cond, c)   # 已含向量相似度，不再二次融合
        region = _rule_region_score(cond, c.get("region_code"))
        tp = _rule_type_score(cond, c.get("notice_type"), c.get("procure_type"))
        time_ = _rule_time_score(cond, c.get("publish_time"))

        total = wt * topic + wr * region + wd * tp + wm * time_
        total = int(round(total))

        # 硬性封顶
        if topic == 0:
            total = min(total, 25)
        has_region = bool(cond and (cond.get("region_code") or cond.get("region_prefixes")))
        if has_region and region == 0:
            total = min(total, 45)   # 地区明确不符：压到"辅助低档"，不占高相关

        total = max(0, min(100, total))
        reason = f"规则打分 topic={topic} region={region} type={tp} time={time_}"
        out.append({**c, "score": total, "reason": reason})
    return out


# 同形异义封顶：标题虽含触发词，但语义不是用户要的那类项目 → topic 压到上限以下，
# 避免"移动警务终端"霸占"运营商项目"的 Top10。豁免词出现在标题里则不压。
_AMBIGUOUS_TERMS: Dict[str, Tuple[Tuple[str, ...], int]] = {
    "移动": (("中国移动", "移动公司", "移动集团", "移动分公司", "移动通信集团"), 49),
    "联通": (("中国联通", "联通公司", "联通分公司", "联通集团"), 49),
    "电信": (("中国电信", "电信公司", "电信分公司", "电信集团"), 49),
    "铁塔": (("中国铁塔", "铁塔公司"), 49),
    "广电": (("中国广电", "广电网络", "广电集团"), 49),
}
# 泛通信配套（政务云/专线租赁/三线整治等）：完全不含品牌主体 → 不是运营商项目本身
_GENERIC_TELECOM_TERMS = ("专线租赁", "三线整治", "政务外网", "政务云", "租用云服务",
                          "云资源租赁", "云服务租赁", "智算资源", "卫星终端", "光缆整治", "线路整治")
_GENERIC_TELECOM_CAP = 55

# 智慧城市类：含"智慧XX"但语义是行业子系统，不是城市级平台 → 让位给真命中。
# 62 略高于展示线 60：能进页面但只能待在真命中（90+）后面，不被 FILL_MIN 整条丢掉。
_SMART_SUB_CAPS = {
    "智慧照明": 62, "智慧水务": 62, "智慧停车": 62, "智慧灯杆": 62, "智慧校园": 62,
    "智慧园区": 62, "智慧政务": 62, "智慧应急": 62, "智慧小区": 62, "智慧服务": 62,
    "智慧医疗": 62, "智慧教育": 62, "智慧安防": 62, "智慧交通": 62,
}
_SMART_GATING = ("智慧城市", "城市大脑", "智慧化")

# 关键词保底：标题命中用户原词（LLM 生成的 keywords）就给一个下限分，
# 抵消 LLM 打分波动，保证"标题就对得上"的项不会被泛领域项挤下去。
_KW_STOP = frozenset((
    "项目", "建设", "工程", "采购", "服务", "系统", "设备", "招标", "公告", "结果",
    "年度", "改造", "中标", "成交", "候选", "公示", "一期", "二期", "三期", "信息",
))
# 用户原词被 _inject_brand_keywords 换成全名后，词根会丢，这里补回（与 gt 对齐）
_TELECOM_ROOTS = ("通信", "移动", "联通", "电信", "铁塔", "广电", "运营商")
_SMART_ROOTS = ("智慧城市", "城市大脑", "智慧化", "数字化")


def _keyword_floor(cond: Optional[Dict[str, Any]], title: str) -> int:
    """标题命中 keywords → 75；命中品牌/机构全名 → 85；否则 0（不干预）。"""
    if not cond or not title:
        return 0
    kws = [str(w) for w in (cond.get("keywords") or []) if len(str(w)) >= 2]
    joined = " ".join(kws)
    if any(k in joined for k in ("运营商", "中国移动", "中国电信", "中国联通", "中国铁塔", "中国广电")):
        kws = kws + [r for r in _TELECOM_ROOTS if r not in joined]
    if any(k in joined for k in _SMART_GATING):
        kws = kws + [r for r in _SMART_ROOTS if r not in joined]
    if not kws:
        return 0
    hits = [w for w in kws if w not in _KW_STOP and w in title]
    # 运营商查询：品牌词根本身就是查询主体，"通信/移动/联通"单命中即可保底
    if any(k in joined for k in ("运营商", "中国移动", "中国电信", "中国联通", "中国铁塔", "中国广电")):
        if any(r in title for r in _TELECOM_ROOTS):
            return 85 if any(len(w) >= 4 and w in title for w in kws) else 75
    if not hits:
        return 0
    # 只命中一个短词不算数："幼儿园"+课桌椅采购 ≠ 食堂承包；至少两个词共现才保底
    if any(len(w) >= 4 for w in hits):
        return 85
    if len(set(hits)) >= 2:
        return 75
    return 0


def _disambig_topic(cond: Optional[Dict[str, Any]], title: str, topic: int) -> int:
    """同形异义/泛领域封顶。仅在查询本身指向对应主体时生效。"""
    if not cond or topic <= 0:
        return topic
    t = str(title or "")
    if not t:
        return topic
    kws = " ".join(str(w) for w in (cond.get("keywords") or []))

    # 1) 运营商类
    if any(k in kws for k in ("运营商", "中国移动", "中国电信", "中国联通",
                              "中国铁塔", "中国广电", "通信运营商")):
        for trigger, (exempt, cap) in _AMBIGUOUS_TERMS.items():
            if trigger in t and not any(e in t for e in exempt):
                if topic > cap:
                    return cap
        generic = any(g in t for g in _GENERIC_TELECOM_TERMS) or ("三线" in t and "整治" in t)
        if generic:
            if not any(b in t for b in ("中国移动", "中国电信", "中国联通", "中国铁塔", "中国广电")):
                if topic > _GENERIC_TELECOM_CAP:
                    return _GENERIC_TELECOM_CAP

    # 2) 智慧城市类
    if any(k in kws for k in _SMART_GATING):
        for trigger, cap in _SMART_SUB_CAPS.items():
            if trigger in t and topic > cap:
                return cap
    return topic


# 无字面证据封顶：标题+摘要里连一个查询词根都找不到，却靠模型"联想"拿高分，
# 通常是"沾边项目"。压到辅助低档，不让它占高分坑位（45 < MID_SCORE 60）。
NO_EVIDENCE_CAP = 45


def _evidence_terms(cond: Optional[Dict[str, Any]]) -> set:
    """从关键词/同义词派生证据词。长词拆 2-gram：'食堂承包' 拆出 '食堂'，
    避免复合词把 '食堂委托运营' 这种真命中判成无证据。"""
    out: set = set()
    if not cond:
        return out
    for w in list(cond.get("keywords") or []) + list(cond.get("synonyms") or []):
        w = str(w).strip()
        if len(w) < 2:
            continue
        if len(w) <= 3:
            out.add(w)
        else:
            for i in range(len(w) - 1):
                out.add(w[i:i + 2])
    return out


def _cap_without_evidence(terms: set, title: str, snippet: str, topic: int) -> int:
    """无任何字面证据 → topic 压到 NO_EVIDENCE_CAP；有证据不动。"""
    if not terms or topic <= NO_EVIDENCE_CAP:
        return topic
    blob = (title or "") + " " + (snippet or "")
    if any(t in blob for t in terms):
        return topic
    return NO_EVIDENCE_CAP


def _score_batch_single_topic(query: str, batch: List[Dict[str, Any]],
                              date_note: str, cond_note: str,
                              cond: Optional[Dict[str, Any]] = None
                              ) -> List[Dict[str, Any]]:
    """LLM 只打 topic 一维，region/type/time 用规则算出；权重按用户意图动态取。token 大幅减少。"""
    from app.services.llm import chat_json
    model_cfg = svc.get_model("search")
    prompt = """你是标讯相关性评分员。对每条候选公告，只给 topic（主题吻合度）一个维度 0~100 的整数。

刻度锚点（必须用连续刻度，不要只在两端取值）：
- 完全同一类项目 90~100（含用户指定主体的直接相关项目：如"三大运营商"→ 移动/电信/联通/铁塔的运营、拓展、合作、采购类项目，一律按此档）
- 同一业务领域 70~88
- 相关上下游/泛领域 45~65
- 只是地区/单位沾边、主题无关 10~40
- 完全不同 0~8

重要：同批主题相近的公告 topic 必须接近，请按吻合度给出有区分度的连续分数。
只输出 JSON：{"results":[{"id":1,"topic":82}]}"""

    items = [
        {"id": c["id"], "title": c["title"],
         "snippet": (c.get("snippet") or "")[:120]}
        for c in batch
    ]
    scores = chat_json(
        [
            {"role": "system", "content": prompt},
            {"role": "user", "content":
                f"用户检索意图：{query}{cond_note}{date_note}\n候选公告 JSON：\n"
                + json.dumps(items, ensure_ascii=False)},
        ],
        expect="array",
        json_mode=True,
        temperature=0,
        max_tokens=1200,
        timeout=60,
        tag="score-topic",
        model_override=model_cfg.get("model"),
        base_url_override=model_cfg.get("base_url"),
        api_key_override=model_cfg.get("api_key"),
    )
    by_id = {int(s["id"]): int(s.get("topic", 0))
             for s in scores if isinstance(s, dict) and s.get("id") is not None}
    wt, wr, wd, wm = _dim_weights(cond)
    ev_terms = _evidence_terms(cond)
    out = []
    for c in batch:
        _title = c.get("title") or ""
        topic = max(0, min(100, by_id.get(c["id"], 0)))
        topic = max(topic, _keyword_floor(cond, _title))   # 关键词保底：抵消 LLM 波动
        topic = _disambig_topic(cond, _title, topic)       # 同形异义封顶：最终裁量权
        topic = _cap_without_evidence(ev_terms, _title, c.get("snippet"), topic)  # 无证据封顶
        region = _rule_region_score(cond, c.get("region_code"))
        tp = _rule_type_score(cond, c.get("notice_type"), c.get("procure_type"))
        time_ = _rule_time_score(cond, c.get("publish_time"))

        total = wt * topic + wr * region + wd * tp + wm * time_

        # 语义融合：只加分不扣分；但仅当主题已及格（topic>=50）才允许抬升，
        # 避免"向量相似度高但主题不相关"的项被抬进高相关档
        sim = c.get("_sim")
        if sim is not None and topic >= 50:
            try:
                blended = 0.85 * total + 0.15 * max(0.0, min(1.0, float(sim))) * 100
                total = max(total, blended)
            except (TypeError, ValueError):
                pass
        total = int(round(total))

        if topic == 0:
            total = min(total, 25)
        has_region = bool(cond and (cond.get("region_code") or cond.get("region_prefixes")))
        if has_region and region == 0:
            total = min(total, 45)   # 地区明确不符：压到"辅助低档"，不占高相关

        total = max(0, min(100, total))
        reason = f"LLM-topic={topic} 规则-region={region}/type={tp}/time={time_}"
        out.append({**c, "score": total, "reason": reason})
    return out


# ---------------------------------------------------------------- #
#  5. 预算软过滤（budget 是 String(64)，只能在打分前过滤）
# ---------------------------------------------------------------- #

def _apply_budget_filter(cond: Dict[str, Any],
                         candidates: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], int]:
    bmin, bmax = cond.get("budget_min"), cond.get("budget_max")
    if bmin is None and bmax is None:
        return candidates, 0
    kept: List[Dict[str, Any]] = []
    dropped = 0
    for c in candidates:
        v = parse_budget_wan(c.get("budget"))
        if v is None or v <= 0:
            # 解析失败 或 budget="0.00"（库内未填预算，占多数）→ 视为未知，保留交打分层判断
            kept.append(c)
            continue
        if bmax is not None and v > float(bmax):
            dropped += 1
            continue
        if bmin is not None and v < float(bmin):
            dropped += 1
            continue
        kept.append(c)
    return kept, dropped


# ---------------------------------------------------------------- #
#  主流程
# ---------------------------------------------------------------- #

def _count_total(cond: Dict[str, Any], with_filters: bool = True) -> Optional[int]:
    """当前条件下的命中总数（status=1，不限 LIMIT）。

    with_filters=True（默认）：带地区/时间/类型强拦截 + 排除词，与返回结果同口径，
        前端「共 N 条」不再出现「说 200 条却只给 23 条」的错位。
    with_filters=False：仅关键词命中（旧口径，供诊断对比）。
    无关键词（纯最新兜底）返回 None。"""
    keywords = cond.get("keywords") or []
    if not keywords:
        return None
    # 与召回同口径：关键词 + 同义词（否则 COUNT 会小于实际候选，出现"说 5 条给 10 条"）
    all_words = list(keywords)
    for s in (cond.get("synonyms") or []):
        if s and s not in all_words:
            all_words.append(s)
    from app.database import SessionLocal
    db = SessionLocal()
    try:
        params: Dict[str, Any] = {}
        where: List[str] = ["b.status = 1"]
        cols = _ft_columns()
        expr: Optional[str] = None
        if cols:
            expr, _ = build_ft_query(all_words, "or")
        if cols and expr:
            mc = ", ".join(f"b.`{c}`" for c in cols)
            where.append(f"MATCH({mc}) AGAINST(:ft IN BOOLEAN MODE) > 0")
            params["ft"] = expr
        else:
            words = all_words[:10]
            likes = " OR ".join(
                f"(b.title LIKE :kw{i} OR b.content_text LIKE :kw{i})"
                for i in range(len(words)))
            where.append(f"({likes})")
            for i, kw in enumerate(words):
                params[f"kw{i}"] = f"%{kw}%"
        if with_filters:
            where.extend(_strong_filters(cond, params))
            where.extend(_exclude_where(cond, params))
        sql = text(f"SELECT COUNT(*) FROM bid_info b WHERE {' AND '.join(where)}")
        return int(db.execute(sql, params).scalar() or 0)
    except Exception:
        logger.warning("[ai_search] total_hits 统计失败", exc_info=True)
        return None
    finally:
        db.close()


def ai_search(query: str, limit: int = 120,
              score_cap: Optional[int] = None) -> Dict[str, Any]:
    """一次完整 AI 检索：转译 → 召回 → 预算过滤 → 打分 → 分档。

    items 返回全部打分结果（按分数降序，最多 limit 条）：前端默认只展示
    高相关（>=75），点「加载更多」按 60/40/20/0 分档逐级放宽，直到全部显示。
    最高分低于展示底线（FALLBACK_MIN_SCORE）视为真无关 → 返回空列表走空态。
    score_cap：送 LLM 打分的候选条数上限（None=60；对话场景传 24 更省）。
    带 Redis 缓存（TTL 300s），相同 query+limit 直接返回缓存结果。
    """
    # 缓存查询
    ck = cache_key("ai_search", query, str(limit), str(score_cap or ""))
    cached = cache_get(ck)
    if cached is not None:
        logger.debug(f"[ai_search] 结果缓存命中: {query[:30]}")
        cached["cost_ms"] = 0
        cached["cache_hit"] = True
        return cached

    t0 = time.time()
    cond, llm_translate_ok = translate_query(query)
    # 邻接查询（X周边/附近/周围）优先：把"周边"落成邻市前缀集合，核心城市降权
    sur = _detect_surrounding(query)
    if sur:
        core_city, core_code, near = sur
        cond = dict(cond)            # 复制，避免污染 translate 缓存对象
        cond["region_name"] = f"{core_city}周边"
        cond["region_prefixes"] = near
        cond["region_code"] = None
        cond["surround_core"] = core_city
        cond = _strip_surround_words(cond, core_city)
    else:
        # 大区/口语区域（华南/珠三角…）次优先：覆盖转译层可能误设的单省 region_code
        grp = _detect_region_group(query)
        if grp:
            cond["region_name"] = grp[0]
            cond["region_prefixes"] = grp[1]
            cond["region_code"] = None
    cond = _decompound_cond(dict(cond))   # 长词补字干，锁召回面（对抗转译词形漂移）
    candidates, date_relaxed, meta = search_candidates(cond, query)
    candidates, budget_dropped = _apply_budget_filter(cond, candidates)
    scored, score_diag = score_candidates(query, candidates, date_relaxed=date_relaxed,
                                          cond=cond, score_cap=score_cap)
    # 用户明确限定地区时，硬剔除地区不符的候选（宁缺毋滥，避免外地项补位污染结果）；
    # 仅当严格集非空时生效，防止召回/打分开小差导致整页空。
    if _has_region_constraint(cond):
        strict = [s for s in scored if _rule_region_score(cond, s.get("region_code")) > 0]
        if strict:
            scored = strict
    scored = _dedup_by_project(scored)   # 同一项目多条公告合并（招标/中标/更正）
    scored = _dedup_by_exact_title(scored)  # 同一条公告的多来源副本（标题完全相同）只留最高分
    # 否定意图的语义过滤（字面已由 SQL 拦掉，这里捞语义同类的"培训/实训"等）
    scored, neg_dropped = _negative_semantic_filter(scored, cond)

    # 兜底模式门槛降两档：全规则兜底 或 LLM 全挂（所有 batch 都降级），分数段通常 50~55
    display_min = MID_SCORE
    is_fallback_mode = score_diag.get("mode") == "rule" or score_diag.get("llm_score_ok") is False
    if is_fallback_mode:
        display_min = 53

    if scored:
        # 优先取 >= 门槛的项；不足一页时用 >= FILL_MIN 的次优项补齐。
        # 低分沾边项不硬凑满 10 条 —— 6 条准的比 10 条掺 4 条垃圾好。
        items_out: List[Dict[str, Any]] = [s for s in scored if s["score"] >= display_min][:limit]
        _chosen = {s.get("id") for s in items_out}
        for s in scored:
            if len(items_out) >= limit:
                break
            if s.get("id") in _chosen:
                continue
            if s["score"] < FILL_MIN and len(items_out) >= 3:
                continue
            items_out.append(s)
            _chosen.add(s.get("id"))
        fallback_used = scored[0]["score"] < HIGH_SCORE
    else:
        items_out = []
        fallback_used = True
    for _it in items_out:      # 不把内部字段 _sim 暴露给前端
        _it.pop("_sim", None)
    high_count = sum(1 for s in items_out if s["score"] >= HIGH_SCORE)
    mid_count = sum(1 for s in items_out if MID_SCORE <= s["score"] < HIGH_SCORE)
    lib_range, _ = _lib_date_note()
    total_hits = _count_total(cond)                        # 当前条件命中数（与结果同口径）
    keyword_total = _count_total(cond, with_filters=False)  # 仅关键词命中（诊断对比）

    result = {
        "items": items_out,
        "translated": dict(cond),
        "date_relaxed": date_relaxed,
        "candidate_count": len(candidates),
        "passed_count": len(items_out),
        "total_hits": total_hits,
        "cost_ms": int((time.time() - t0) * 1000),
        "high_count": high_count,
        "mid_count": mid_count,
        "fallback_used": fallback_used,
        "diagnostics": {
            "match_mode": meta["match_mode"],
            "relax_level": meta["relax_level"],
            "dropped_short": meta.get("dropped_short") or [],
            "budget_dropped": budget_dropped,
            "top_score": scored[0]["score"] if scored else 0,
            "keyword_total": keyword_total,
            "batch_failures": score_diag["batch_failures"],
            "library_date_range": lib_range,
            "llm_translate_ok": llm_translate_ok,
            "llm_score_ok": score_diag["llm_score_ok"],
            "score_mode": score_diag.get("mode", "legacy"),
            "semantic_enabled": bool(meta.get("semantic_enabled")),
            "semantic_added": meta.get("semantic_added", 0),
            "neg_dropped": neg_dropped,
        },
    }
    # 写入缓存（TTL 600s，减少同 query 反复计算导致的排序抖动）
    cache_set(ck, result, ttl=600)
    # 记录热门搜索（Redis sorted set，异步不阻塞主流程）
    _record_hot_search(query)
    return result


# ---------------------------------------------------------------- #
#  热门搜索（Redis sorted set）
# ---------------------------------------------------------------- #

_HOT_SEARCH_KEY = "search:hot"
_HOT_SEARCH_MAX = 200  # 最多保留 200 个词


def _record_hot_search(query: str) -> None:
    """把搜索词记入 Redis sorted set（ZINCRBY），失败静默。"""
    q = (query or "").strip()
    if not q or len(q) < 2:
        return
    try:
        from app.redis_client import get_redis
        r = get_redis()
        r.zincrby(_HOT_SEARCH_KEY, 1, q)
        # 保留 top N，避免集合无限膨胀
        r.zremrangebyrank(_HOT_SEARCH_KEY, 0, -_HOT_SEARCH_MAX - 1)
    except Exception as e:  # noqa: BLE001
        logger.debug(f"[ai_search] 记录热门搜索失败: {e}")


def get_hot_searches(limit: int = 10) -> list:
    """返回热门搜索词列表 [{"query": "...", "count": N}, ...]"""
    try:
        from app.redis_client import get_redis
        r = get_redis()
        # ZREVRANGE 按分数降序取 top N，WITHSCORES 返回分数
        items = r.zrevrange(_HOT_SEARCH_KEY, 0, limit - 1, withscores=True)
        return [{"query": q, "count": int(c)} for q, c in items]
    except Exception as e:  # noqa: BLE001
        logger.debug(f"[ai_search] 获取热门搜索失败: {e}")
        return []
