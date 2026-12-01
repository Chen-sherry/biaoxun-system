# -*- coding: utf-8 -*-
"""广东省政府采购网（gdgpo.czt.gd.gov.cn）采集客户端
=================================================

该站是 SPA + 网关签名，普通请求拿不到数据。签名算法逆向自
`/gpcms-center-web/static/js/app.*.js` 的 axios 拦截器：

    nsssjss   = RSA_PKCS1v15(pubkey, f"{url_path}$${ts_ms}")
    timeStamp = ts_ms
    sign      = MD5( SHA1( f"{ts_ms}_{url_path}_bosssoft_platform_095285" ) )

pubkey 来自 `/gpcms-center-web/static/config.js` 的 RSAPublicKey
（逗号分隔的 ASCII 码，拼接后是 DER 公钥的 base64）。

实测可用的接口（2026-11-29 验证）：
  列表  GET /gateway/gpcms/rest/web/v2/info/selectInfoForIndex
        params: siteId, channel(逗号分隔), currPage, pageSize,
                operationStartTime, operationEndTime, purchaseManner=!9, ...
        返回: data.total / data.rows[]
  详情  GET /gateway/gpcms/rest/web/v2/info/getInfoById?id=<noticeId>
        返回: data.content / noticeContent（正文 HTML）、purchaser、agency、
              regionCode、budget、bidCompany、successfulMoney、noticeTime …

站点参数（实测）：
  siteId  = cd64e06a-21a7-4620-aebc-0576bab7e07a
  采购公告 channel      = fca71be5-fc0c-45db-96af-f513e9abda9d   (~13 万条)
  中标成交结果 channel  = 95ff31f3-a1af-4bc4-b1a2-54c894476193   (~10 万条)
可通过环境变量 GDGPO_SITE_ID / GDGPO_CHANNELS 覆盖。
"""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import re
import time
from datetime import date
from typing import Any, Dict, List, Optional

import httpx

logger = logging.getLogger(__name__)

BASE = "https://gdgpo.czt.gd.gov.cn"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

LIST_PATH = "/rest/web/v2/info/selectInfoForIndex"
DETAIL_PATH = "/rest/web/v2/info/getInfoById"

_DEFAULT_SITE_ID = "cd64e06a-21a7-4620-aebc-0576bab7e07a"
_DEFAULT_CHANNELS = ["fca71be5-fc0c-45db-96af-f513e9abda9d"]
# 公告类型编码（实测）：00101 采购公告（2.6 万条）/ 00102 中标（成交）结果公告（2.4 万条）
# 不加类型过滤会混入大量「电子卖场」小额采购（A4 纸/复印机），无正文、无价值
_DEFAULT_NOTICE_TYPES = ["00101", "00102"]
_SALT = "bosssoft_platform_095285"

_pubkey_cache: Optional[Any] = None


def _site_id() -> str:
    return os.getenv("GDGPO_SITE_ID", _DEFAULT_SITE_ID).strip()


def _channel_ids() -> List[str]:
    raw = os.getenv("GDGPO_CHANNELS", "")
    if raw.strip():
        return [c.strip() for c in raw.split(",") if c.strip()]
    return list(_DEFAULT_CHANNELS)


def _load_pubkey():
    global _pubkey_cache
    if _pubkey_cache is not None:
        return _pubkey_cache
    from cryptography.hazmat.primitives.serialization import load_der_public_key

    r = httpx.get(f"{BASE}/gpcms-center-web/static/config.js",
                  headers={"User-Agent": UA}, timeout=20)
    r.raise_for_status()
    m = re.search(r"RSAPublicKey:\s*\n?\s*'([0-9,]+)'", r.text)
    if not m:
        raise RuntimeError("gdgpo: RSAPublicKey 未找到")
    pem = "".join(chr(int(x)) for x in m.group(1).split(",") if x)
    _pubkey_cache = load_der_public_key(base64.b64decode(pem))
    return _pubkey_cache


def _sign_headers(url_path: str) -> Dict[str, str]:
    from cryptography.hazmat.primitives.asymmetric import padding

    ts = int(time.time() * 1000)
    enc = _load_pubkey().encrypt(f"{url_path}$${ts}".encode(), padding.PKCS1v15())
    sign_src = f"{ts}_{url_path}_{_SALT}"
    sign = hashlib.md5(
        hashlib.sha1(sign_src.encode()).hexdigest().encode()).hexdigest()
    return {
        "nsssjss": base64.b64encode(enc).decode(),
        "timeStamp": str(ts),
        "sign": sign,
    }


def api_get(url_path: str, params: Dict[str, Any],
            timeout: float = 30.0) -> Optional[Dict[str, Any]]:
    headers = {"User-Agent": UA, "Referer": BASE + "/", "Origin": BASE}
    headers.update(_sign_headers(url_path))
    try:
        r = httpx.get(f"{BASE}/gateway/gpcms{url_path}", params=params,
                      headers=headers, timeout=timeout)
        r.raise_for_status()
        data = r.json()
        if str(data.get("code")) != "200":
            logger.warning("[gdgpo] %s code=%s msg=%s",
                           url_path, data.get("code"), str(data.get("msg"))[:120])
            return None
        return data
    except Exception as e:
        logger.warning("[gdgpo] %s 请求失败: %s", url_path, str(e)[:160])
        return None


def fetch_list(page: int = 1, page_size: int = 20,
               days_back: int = 3) -> List[Dict[str, Any]]:
    """拉一页公告列表（采购公告 + 中标结果，多类型合并）→ raw dict 列表。"""
    site_id = _site_id()
    channels = _channel_ids()
    if not site_id or not channels:
        logger.info("[gdgpo] 未配置 siteId/channel，跳过采集")
        return []

    today = date.today()
    start = date.fromordinal(today.toordinal() - max(0, days_back - 1))

    results: List[Dict[str, Any]] = []
    seen: set = set()
    for nt in _DEFAULT_NOTICE_TYPES:
        for ch in channels:
            params = {
                "title": "", "region": "", "siteId": site_id, "channel": ch,
                "currPage": page, "pageSize": page_size, "noticeType": nt,
                "regionCode": "", "cityOrArea": "", "purchaseManner": "",
                "openTenderCode": "", "purchaser": "", "agency": "",
                "purchaseNature": "",
                "operationStartTime": f"{start.isoformat()} 00:00:00",
                "operationEndTime": f"{today.isoformat()} 23:59:59",
                "verifyCode": "", "subChannel": "false",
            }
            data = api_get(LIST_PATH, params)
            if not data:
                continue
            rows = ((data.get("data") or {}).get("rows")) or []
            for row in rows:
                raw = _row_to_raw(row, nt)
                if raw and raw["external_id"] not in seen:
                    seen.add(raw["external_id"])
                    results.append(raw)
    return results


def fetch_detail(info_id: str) -> Dict[str, Any]:
    """拉详情（正文 HTML + 结构化字段）。失败返回 {}。"""
    if not info_id:
        return {}
    data = api_get(DETAIL_PATH, {"id": info_id})
    return ((data or {}).get("data") or {})


def _row_to_raw(row: Dict[str, Any], notice_type_code: str = "") -> Optional[Dict[str, Any]]:
    title = (row.get("title") or "").strip()
    if not title:
        return None
    notice_id = row.get("noticeId") or row.get("id")
    # 原站类型码 → 字典类型名（00101 采购公告 / 00102 中标成交结果公告）
    type_name = None
    if notice_type_code == "00101":
        type_name = "招标公告"
    elif notice_type_code == "00102":
        type_name = "成交公告" if "成交" in title else "中标公告"
    return {
        "external_id": str(notice_id or row.get("id") or title[:32]),
        "title": title[:200],
        "source_url": (f"{BASE}/maincms-web/articleGd?type=notice&id={notice_id}"
                       if notice_id else None),
        "publish_time": row.get("noticeTime") or row.get("publishTime"),
        "tenderee": row.get("purchaser") or row.get("author"),
        "agency": row.get("agency"),
        "region_code": row.get("regionCode"),
        "region_name": row.get("regionName"),
        "budget": row.get("budget"),
        "winner_unit": row.get("bidCompany") or row.get("supplierName"),
        "win_amount": row.get("successfulMoney"),
        "notice_type_name": type_name,
        "content": "",
        "content_text": "",
    }


def enrich_detail(raw: Dict[str, Any]) -> Dict[str, Any]:
    """用详情接口补齐正文与结构化字段（只填空，不覆盖列表已有值）。"""
    ans = fetch_detail(str(raw.get("external_id") or ""))
    if not ans:
        return raw
    content = ans.get("content") or ans.get("noticeContent") or ""
    if content:
        raw["content"] = content
    for src_key, dst_key in (
        ("purchaser", "tenderee"), ("agency", "agency"),
        ("regionCode", "region_code"), ("regionName", "region_name"), ("budget", "budget"),
        ("bidCompany", "winner_unit"), ("supplierName", "winner_unit"),
        ("successfulMoney", "win_amount"), ("openTenderTime", "deadline"),
        ("noticeTime", "publish_time"),
    ):
        v = ans.get(src_key)
        if v and not raw.get(dst_key):
            raw[dst_key] = v
    return raw


def selftest() -> Dict[str, Any]:
    out: Dict[str, Any] = {"base": BASE}
    try:
        _load_pubkey()
        out["pubkey"] = "ok"
    except Exception as e:
        out["pubkey"] = f"fail: {e}"
        return out
    rows = fetch_list(page=1, page_size=2)
    out["list_ok"] = len(rows) > 0
    out["sample"] = [r.get("title", "")[:40] for r in rows[:2]]
    if rows:
        d = fetch_detail(str(rows[0].get("external_id")))
        out["detail_ok"] = bool(d)
        out["detail_content_len"] = len(str(d.get("content") or d.get("noticeContent") or ""))
    return out


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    print(selftest())
