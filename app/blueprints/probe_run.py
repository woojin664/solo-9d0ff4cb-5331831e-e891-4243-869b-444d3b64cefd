"""按当前配置执行探测并查看历史结果。"""
from flask import Blueprint, flash, redirect, render_template, url_for

from .. import prober, ratelimit, repository as repo

bp = Blueprint("run", __name__, url_prefix="/runs")


@bp.get("")
def history():
    return render_template(
        "runs.html",
        probes=repo.list_probes(),
        runs=repo.recent_runs(),
        version=repo.get_version(),
        quota=ratelimit.usage_snapshot(),
    )


@bp.post("")
def run_now():
    results = prober.probe_all()
    ok_count = sum(1 for r in results if r["ok"])
    limited = [r for r in results if r["rate_limited"]]
    if limited:
        names = "、".join(f"「{r['name']}」(源 {r['limited_source']})" for r in limited)
        flash(
            f"本轮探测完成：{ok_count}/{len(results)} 台探针返回 2xx；"
            f"{len(limited)} 台因目标源额度用尽被限额跳过：{names}，"
            "其余探针照常检查，结果见下方历史。",
            "info",
        )
    else:
        flash(
            f"本轮探测完成：{ok_count}/{len(results)} 台探针返回 2xx，"
            "结果已记录，见下方历史。",
            "success" if ok_count == len(results) else "info",
        )
    return redirect(url_for("run.history"))
