"""按当前配置发起 HTTP 探测，带按源的请求限额。"""
import time

import requests
from requests.adapters import HTTPAdapter

from flask import current_app

from . import ratelimit, repository as repo

SAMPLE_PATHS = ("/sample/ok", "/sample/slow", "/sample/status/503")


class RateLimitAdapter(HTTPAdapter):
    """在每个 HTTP 事务真正发出前先占额度。

    requests 跟随重定向时，每一跳都会重新调用一次 ``send``，
    因此初始请求和重定向后的每一跳都会各自占一条额度；
    某一跳额度用尽时抛出 :class:`RateLimitExceeded`，这一跳不会发出，
    上层据此停止该探针。
    """

    def send(self, request, *args, **kwargs):
        ratelimit.acquire(request.url)
        return super().send(request, *args, **kwargs)


def _limited_session():
    # 不传 max_redirects：沿用 requests 默认跳转上限（30）。
    session = requests.Session()
    adapter = RateLimitAdapter()
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def probe_once(probe):
    """对单台探针发 GET，返回结果字典并落一条历史。

    任何一跳（含重定向）目标源额度用尽时，不再发这一跳，记一条
    “被限额跳过”的历史，ok=False、rate_limited=True；连接失败 / 超时
    也照常计数，因为额度在请求发出前就已经占用。
    """
    timeout = current_app.config["PROBE_TIMEOUT"]
    start = time.monotonic()
    ok = False
    status_code = None
    error = None
    rate_limited = False
    limited_source = None
    try:
        resp = _limited_session().get(probe["url"], timeout=timeout)
        status_code = resp.status_code
        ok = resp.ok
    except ratelimit.RateLimitExceeded as exc:
        rate_limited = True
        limited_source = exc.source
        error = (
            f"RateLimitExceeded: 目标源 {exc.source} 在 "
            f"{exc.window_seconds:g} 秒内请求已达上限 {exc.limit}，"
            f"本跳未发出，该探针停止后续检查"
        )
    except requests.RequestException as exc:
        # 额度已在发出前占用：失败/超时同样消耗了一次尝试。
        error = f"{type(exc).__name__}: {exc}"
    elapsed_ms = int((time.monotonic() - start) * 1000)

    repo.record_run(
        probe, ok, status_code, elapsed_ms, error,
        rate_limited=rate_limited, limited_source=limited_source,
    )
    return {
        "name": probe["name"],
        "role": probe["role"],
        "url": probe["url"],
        "ok": ok,
        "status_code": status_code,
        "elapsed_ms": elapsed_ms,
        "error": error,
        "rate_limited": rate_limited,
        "limited_source": limited_source,
    }


def probe_all():
    """按当前资源配置逐台探测，主探针排在最前。

    某台探针因额度用尽被跳过时只停止它自己，其余探针继续检查。
    """
    results = []
    for probe in repo.list_probes():
        results.append(probe_once(dict(probe)))
    return results
