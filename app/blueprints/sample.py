"""内置 HTTP 样例端点，供演练探测使用。"""
import time

from flask import Blueprint, jsonify, request

bp = Blueprint("sample", __name__, url_prefix="/sample")


@bp.get("/ok")
def ok():
    return jsonify(service="sample", endpoint="ok", message="healthy")


@bp.get("/slow")
def slow():
    time.sleep(8)  # 超过默认 4s 探测超时，用来制造超时样例
    return jsonify(service="sample", endpoint="slow")


@bp.get("/status/<int:code>")
def status(code):
    return jsonify(service="sample", endpoint=f"status-{code}"), code


@bp.get("/error")
def error():
    # 500 响应样例
    return jsonify(service="sample", endpoint="error"), 500


@bp.get("/redirect")
def redirect_sample():
    """302 跳转到 ?to= 指定的地址，用来演示跨源重定向的逐跳占额。

    只允许 http/https 目标，避免被当成开放重定向填成奇怪协议。
    """
    target = (request.args.get("to") or "").strip()
    if not (target.startswith("http://") or target.startswith("https://")):
        return jsonify(error="to 参数必须是 http/https 绝对地址"), 400
    # 用 307 保留 GET 语义；requests 默认跟随，每一跳各自占目标源额度
    return (
        jsonify(service="sample", endpoint="redirect", location=target),
        307,
        {"Location": target},
    )
