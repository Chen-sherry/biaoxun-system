# -*- coding: utf-8 -*-
"""
向量语义召回服务
=================
- 用阿里云 DashScope 兼容模式 text-embedding-v3（1024 维）把文本向量化
- 向量存 MySQL `bid_embedding` 表（float32 二进制），进程内 numpy 矩阵缓存（TTL 600s）
- 6900+ 条全量余弦用 numpy 暴力算，毫秒级，无需额外向量库
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Dict, Iterable, List, Optional, Tuple

import numpy as np

from app.config import settings

logger = logging.getLogger(__name__)

_EMB_MODEL = "text-embedding-v3"
_DIM = 1024
_EMB_URL = (settings.alibaba_base_url
            or "https://dashscope.aliyuncs.com/compatible-mode/v1").rstrip("/") + "/embeddings"

_CACHE: Dict[str, object] = {"t": 0.0, "ids": None, "mat": None, "pos": {}}
_TTL = 600
_LOCK = threading.Lock()

_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS bid_embedding (
    bid_id     BIGINT       NOT NULL,
    model      VARCHAR(64)  NOT NULL DEFAULT 'text-embedding-v3',
    dim        INT          NOT NULL DEFAULT 1024,
    vec        LONGBLOB     NOT NULL,
    updated_at DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (bid_id),
    KEY idx_model (model)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""


def _norm(arr) -> np.ndarray:
    a = np.asarray(arr, dtype=np.float32)
    n = np.linalg.norm(a, axis=-1, keepdims=True)
    n[n == 0] = 1.0
    return a / n


def encode_texts(texts: List[str], batch: int = 10) -> List[List[float]]:
    """调用 embedding 接口，返回与输入同序的向量列表。失败抛异常。"""
    import httpx
    key = settings.alibaba_api_key
    if not key:
        raise RuntimeError("未配置 ALIBABA_API_KEY，无法做语义召回")
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    out: List[List[float]] = []
    with httpx.Client(timeout=30) as cli:
        for i in range(0, len(texts), batch):
            chunk = texts[i:i + batch]
            body = {"model": _EMB_MODEL, "input": chunk, "encoding_format": "float"}
            r = cli.post(_EMB_URL, headers=headers, json=body)
            r.raise_for_status()
            data = sorted(r.json()["data"], key=lambda d: d.get("index", 0))
            out.extend(d["embedding"] for d in data)
    return out


def encode_query(text: str) -> np.ndarray:
    """把查询串编码成归一化向量（float32, dim）。"""
    return _norm(encode_texts([text])[0])


def _load_matrix() -> None:
    """把 bid_embedding 全量载入内存矩阵（带 TTL 缓存）。"""
    now = time.time()
    with _LOCK:
        if _CACHE["mat"] is not None and now - float(_CACHE["t"]) < _TTL:
            return
        try:
            from app.database import SessionLocal
            from sqlalchemy import text
            db = SessionLocal()
            try:
                rows = db.execute(
                    text("SELECT bid_id, vec FROM bid_embedding WHERE model = :m"),
                    {"m": _EMB_MODEL},
                ).fetchall()
            finally:
                db.close()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[embedding] 载入向量矩阵失败（表可能未建）: {e}")
            _CACHE.update(t=now, ids=np.array([], dtype=np.int64), mat=None, pos={})
            return
        if not rows:
            _CACHE.update(t=now, ids=np.array([], dtype=np.int64), mat=None, pos={})
            return
        ids = np.array([int(r[0]) for r in rows], dtype=np.int64)
        mat = np.vstack([np.frombuffer(r[1], dtype=np.float32) for r in rows])
        mat = _norm(mat)  # 防御：确保每行归一化
        _CACHE.update(t=now, ids=ids, mat=mat, pos={int(v): k for k, v in enumerate(ids)})
        logger.info(f"[embedding] 向量矩阵载入完成: {len(ids)} 条, dim={mat.shape[1]}")


def semantic_recall(query: str, top_n: int = 60,
                    extra_ids: Optional[Iterable[int]] = None
                    ) -> Tuple[List[int], Dict[int, float]]:
    """语义召回。返回 (按相似度降序的 topN bid_id, {bid_id: 相似度})。
    extra_ids：额外需要计算相似度的候选 id（用于给关键词候选补 _sim）。"""
    _load_matrix()
    mat = _CACHE["mat"]
    ids = _CACHE["ids"]
    if mat is None or ids is None or len(ids) == 0:
        return [], {}
    qv = encode_query(query)
    sims = mat @ qv  # 已归一化 → 点积即余弦
    n = len(ids)
    k = min(top_n, n)
    idx = np.argpartition(-sims, k - 1)[:k]
    idx = idx[np.argsort(-sims[idx])]
    ordered = [int(ids[i]) for i in idx]
    result: Dict[int, float] = {int(ids[i]): float(sims[i]) for i in idx}
    if extra_ids:
        pos = _CACHE["pos"]  # type: ignore[assignment]
        for b in extra_ids:
            p = pos.get(int(b))
            if p is not None:
                result[int(b)] = float(sims[p])
    return ordered, result


def similarity_to_text(probe: str, ids: Iterable[int]) -> Dict[int, float]:
    """计算一段文本（如否定词"培训"）与指定标讯向量的余弦相似度。
    用于否定意图的语义过滤：字面不含该词、但语义同类的公告也能被识别。
    矩阵未建/接口失败时返回空字典，调用方按"不过滤"降级。"""
    _load_matrix()
    mat = _CACHE["mat"]
    ids_arr = _CACHE["ids"]
    if mat is None or ids_arr is None or len(ids_arr) == 0:
        return {}
    try:
        pv = encode_query(probe)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[embedding] 否定词向量化失败: {e}")
        return {}
    sims = mat @ pv
    pos = _CACHE["pos"]  # type: ignore[assignment]
    out: Dict[int, float] = {}
    for b in ids:
        p = pos.get(int(b))
        if p is not None:
            out[int(b)] = float(sims[p])
    return out


def build_embeddings(rebuild: bool = False, limit: int = 0) -> int:
    """为 bid_info 生成/更新向量（供爬虫清洗提取后增量调用，也可脚本全量重建）。
    rebuild=False 只补「尚未建向量」的标讯（增量）；返回本次处理条数。"""
    from app.database import SessionLocal
    from sqlalchemy import text

    db = SessionLocal()
    try:
        db.execute(text(_CREATE_TABLE_SQL))
        db.commit()
        if rebuild:
            sql = ("SELECT id, title, LEFT(COALESCE(content_text,''),600) AS body "
                   "FROM bid_info WHERE status=1")
        else:
            sql = ("SELECT b.id, b.title, LEFT(COALESCE(b.content_text,''),600) AS body "
                   "FROM bid_info b LEFT JOIN bid_embedding e ON e.bid_id=b.id "
                   "WHERE b.status=1 AND e.bid_id IS NULL")
        if limit:
            sql += f" LIMIT {int(limit)}"
        rows = db.execute(text(sql)).fetchall()
        if not rows:
            return 0

        total = 0
        for i in range(0, len(rows), 10):
            chunk = rows[i:i + 10]
            texts = [(r[1] or "") + "\n" + (r[2] or "") for r in chunk]
            normed = _norm(encode_texts(texts))
            for r, v in zip(chunk, normed):
                db.execute(
                    text("INSERT INTO bid_embedding (bid_id, model, dim, vec) "
                         "VALUES (:id, :m, :d, :v) "
                         "ON DUPLICATE KEY UPDATE model=VALUES(model), dim=VALUES(dim), "
                         "vec=VALUES(vec), updated_at=CURRENT_TIMESTAMP"),
                    {"id": int(r[0]), "m": _EMB_MODEL, "d": _DIM,
                     "v": np.asarray(v, dtype=np.float32).tobytes()},
                )
            db.commit()
            total += len(chunk)
        invalidate_cache()
        return total
    finally:
        db.close()


def invalidate_cache() -> None:
    """建立/更新向量后调用，让新数据立即生效。"""
    with _LOCK:
        _CACHE.update(t=0.0, ids=None, mat=None, pos={})
