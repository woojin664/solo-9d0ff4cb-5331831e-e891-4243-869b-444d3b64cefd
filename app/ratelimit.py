"""按 HTTP 源（协议 + 主机 + 有效端口）做滑动窗口请求限额。

设计要点：
- 窗口 30 秒、窗口内最大次数 N 均来自应用配置（环境变量注入）；
- 每一次真正发出的 HTTP 请求（含重定向后的每一跳）在发出前先 ``acquire``
  占一条额度，连接失败 / 超时也已经计数——额度在发之前就扣掉；
- 账本落在 SQLite 的 ``rate_limit_attempt`` 表而不是进程内存，
  因此服务重启后，仍在 30 秒窗口内的尝试继续计入；
- 所有并发巡检共用同一份额度：占额在一个 ``BEGIN IMMEDIATE`` 事务里
  完成“清旧账 → 计数 → 插入”，SQLite 写锁把并发占额串行化，
  不会有两个线程同时占到同一条额度。
"""
import sqlite3
import time
from urllib.parse import urlsplit

from flask import current_app

from .db import get_db

# 各协议的默认端口：URL 里没显式写端口时按默认端口归一化，
# 这样 http://h/ 与 http://h:80/ 是同一个源。
_DEFAULT_PORTS = {"http": 80, "https": 443}


class RateLimitExceeded(Exception):
    """某一跳的目标源额度已用完，请求根本没有发出。"""

    def __init__(self, source, limit, window_seconds, retry_after):
        super().__init__(
            f"源 {source} 在 {window_seconds} 秒内的请求已达上限 {limit}"
        )
        self.source = source
        self.limit = limit
        self.window_seconds = window_seconds
        self.retry_after = retry_after


def source_key(url):
    """把 URL 归一化为源标识：scheme://host:有效端口。

    主机名小写、去默认端口；非法 URL 回退为原始字符串，保证不会因为
    一个畸形地址中断整轮巡检。
    """
    try:
        parts = urlsplit(url)
        scheme = (parts.scheme or "").lower()
        host = (parts.hostname or "").lower()
        port = parts.port
        if port is None:
            port = _DEFAULT_PORTS.get(scheme)
        if not scheme or not host or port is None:
            return url
        return f"{scheme}://{host}:{port}"
    except ValueError:
        return url


def _window_seconds():
    return float(current_app.config["RATE_LIMIT_WINDOW_SECONDS"])


def _max_requests():
    return int(current_app.config["RATE_LIMIT_MAX_REQUESTS"])


def acquire(url):
    """为一次发往 ``url`` 所在源的请求占一条额度。

    成功（含占用后请求最终失败的情况）返回 None；额度用尽时抛出
    :class:`RateLimitExceeded`，调用方不得再发这次请求。
    """
    source = source_key(url)
    window = _window_seconds()
    limit = _max_requests()
    now = time.time()
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    try:
        # 先清掉窗口外的旧账（顺带控制表体积），再数窗口内还剩几条。
        db.execute(
            "DELETE FROM rate_limit_attempt WHERE attempted_at <= ?",
            (now - window,),
        )
        row = db.execute(
            "SELECT COUNT(*) AS n FROM rate_limit_attempt WHERE source = ?",
            (source,),
        ).fetchone()
        used = row["n"]
        if used >= limit:
            oldest = db.execute(
                "SELECT MIN(attempted_at) AS t FROM rate_limit_attempt "
                "WHERE source = ?",
                (source,),
            ).fetchone()["t"]
            db.rollback()
            retry_after = max(0.0, (oldest + window) - now) if oldest else window
            raise RateLimitExceeded(source, limit, window, retry_after)
        db.execute(
            "INSERT INTO rate_limit_attempt (source, attempted_at) VALUES (?, ?)",
            (source, now),
        )
        db.commit()
    except sqlite3.Error:
        db.rollback()
        raise


def usage_snapshot():
    """给巡检页展示当前各源在窗口内的已用额度（只读）。"""
    window = _window_seconds()
    limit = _max_requests()
    now = time.time()
    db = get_db()
    rows = db.execute(
        "SELECT source, COUNT(*) AS used, "
        "       ? - MAX(attempted_at) AS age_seconds "
        "FROM rate_limit_attempt WHERE attempted_at > ? "
        "GROUP BY source ORDER BY used DESC, source",
        (now, now - window),
    ).fetchall()
    return {
        "limit": limit,
        "window_seconds": int(window),
        "sources": [
            {
                "source": r["source"],
                "used": r["used"],
                "remaining": max(0, limit - r["used"]),
                "age_seconds": round(r["age_seconds"], 1),
            }
            for r in rows
        ],
    }
