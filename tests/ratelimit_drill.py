#!/usr/bin/env python3
"""请求限额专项演练（仅用标准库 + 被测应用自身代码）。

覆盖需求要点：
  1. 源按 协议+主机+有效端口 归一化（默认端口等价、大小写/路径不影响）；
  2. 连接失败 / 超时也占额度；
  3. 滑动窗口：窗口外的旧账过期，额度恢复；
  4. 账本落库：重建 app（模拟重启）后窗口内尝试仍计入；
  5. 并发争用：多探针 / 多线程同时打同一源，成功发出的请求数恰好等于 N，
     超出的探针被“限额跳过”，其他源的探针不受影响；
  6. 跨源重定向：每一跳按目标源各占各的额度，被限额的那一跳不发出、
     历史里记录被限额的目标源。

被测对象用 Flask test client 驱动；HTTP 目标是本脚本起的两个
ThreadingHTTPServer（不同端口 = 不同源）。
"""
import http.server
import json
import os
import shutil
import socketserver
import sqlite3
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app
from app import ratelimit, repository as repo

PASS, FAIL = 0, 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, payload, headers=None):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # 客户端超时主动断开（慢端点场景），演练里属预期现象
            pass

    def do_GET(self):
        server = self.server
        if self.path.startswith("/ok"):
            server.hits += 1
            self._send(200, {"ok": True, "port": server.port})
        elif self.path.startswith("/slow"):
            server.hits += 1
            time.sleep(2.5)
            self._send(200, {"slow": True})
        elif self.path.startswith("/redirect"):
            # /redirect?to=<url>&times=n  支持跳转链
            server.hits += 1
            from urllib.parse import urlsplit, parse_qs
            q = parse_qs(urlsplit(self.path).query)
            target = q.get("to", [""])[0]
            times = int(q.get("times", ["1"])[0])
            if times > 1:
                base = target.split("?")[0]
                target = f"{base}?times={times - 1}"
            self._send(307, {"redirect": target}, {"Location": target})
        else:
            self._send(404, {"unknown": self.path})


class CountingServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, port):
        super().__init__(("127.0.0.1", port), _Handler)
        self.port = port
        self.hits = 0


def make_app(db_path, limit, window):
    app = create_app({
        "DB_PATH": db_path,
        "SAMPLE_BASE_URL": "http://127.0.0.1:8000",
        "SECRET_KEY": "t",
        "PROBE_TIMEOUT": 2.0,
        "RATE_LIMIT_MAX_REQUESTS": limit,
        "RATE_LIMIT_WINDOW_SECONDS": float(window),
    })
    return app


def reset_probes(app, specs):
    """每个场景开头重置探针与账本，保证场景间互不污染。"""
    with app.app_context():
        db = repo.get_db()
        db.execute("DELETE FROM probe")
        db.execute("DELETE FROM rate_limit_attempt")
        db.execute("DELETE FROM probe_run")
        db.commit()
        for i, spec in enumerate(specs):
            repo.add_probe(
                spec["name"], spec["url"],
                role=repo.ROLE_PRIMARY if i == 0 else repo.ROLE_STANDBY,
            )


def all_runs(app, since_id=0):
    with app.app_context():
        db = repo.get_db()
        return [dict(r) for r in db.execute(
            "SELECT * FROM probe_run WHERE id > ? ORDER BY id", (since_id,))]


def max_run_id(app):
    with app.app_context():
        row = repo.get_db().execute(
            "SELECT COALESCE(MAX(id), 0) AS m FROM probe_run").fetchone()
        return row["m"]


def attempt_count(app, source):
    with app.app_context():
        db = repo.get_db()
        row = db.execute(
            "SELECT COUNT(*) AS n FROM rate_limit_attempt WHERE source = ?",
            (source,),
        ).fetchone()
        return row["n"]


def main():
    tmp = tempfile.mkdtemp(prefix="probe-rl-")
    db_path = os.path.join(tmp, "rl.db")
    s1 = CountingServer(9101)
    s2 = CountingServer(9102)
    threading.Thread(target=s1.serve_forever, daemon=True).start()
    threading.Thread(target=s2.serve_forever, daemon=True).start()
    u1 = "http://127.0.0.1:9101"
    u2 = "http://127.0.0.1:9102"
    src1 = ratelimit.source_key(u1 + "/ok")
    src2 = ratelimit.source_key(u2 + "/ok")
    try:
        print("== 场景 1：源归一化 = 协议+主机+有效端口 ==")
        check("默认端口被归一化",
              ratelimit.source_key("http://h/") == "http://h:80"
              and ratelimit.source_key("http://h:80/a") == "http://h:80"
              and ratelimit.source_key("https://h/") == "https://h:443")
        check("主机大小写不敏感、路径不参与源",
              ratelimit.source_key("http://HOST:8080/x?y=1") == "http://host:8080")
        check("不同端口是不同源",
              ratelimit.source_key(u1 + "/ok") != ratelimit.source_key(u2 + "/ok"))

        print("== 场景 2：连接失败也占额度 ==")
        app = make_app(db_path, limit=3, window=30)
        dead = "http://127.0.0.1:59999"  # 没有服务监听
        reset_probes(app, [
            {"name": "p-dead-1", "url": dead + "/a"},
            {"name": "p-dead-2", "url": dead + "/b"},
            {"name": "p-dead-3", "url": dead + "/c"},
            {"name": "p-dead-4", "url": dead + "/d"},
        ])
        app.test_client().post("/runs")
        runs = all_runs(app)
        failed = [r for r in runs if not r["ok"] and not r["rate_limited"]]
        limited = [r for r in runs if r["rate_limited"]]
        check("前 3 次连接失败照常发出并各自计数", len(failed) == 3,
              f"{len(failed)} 条失败")
        check("第 4 次未发出，被限额跳过", len(limited) == 1
              and limited[0]["probe_name"] == "p-dead-4",
              f"{len(limited)} 条限额")
        check("被限额记录里带目标源",
              limited and limited[0]["limited_source"]
              == ratelimit.source_key(dead))
        check("账本里该源恰好 3 条尝试（限额的一跳不写尝试）",
              attempt_count(app, ratelimit.source_key(dead)) == 3)

        print("== 场景 3：超时也占额度（成功/失败/超时一视同仁）==")
        # 上限设为 2：两次慢请求超时占满额度，第三个请求必须被限额
        app = make_app(db_path, limit=2, window=30)
        reset_probes(app, [
            {"name": "p-slow-1", "url": u1 + "/slow"},
            {"name": "p-slow-2", "url": u1 + "/slow"},
            {"name": "p-slow-3", "url": u1 + "/ok"},
        ])
        before = s1.hits
        marker = max_run_id(app)
        app.test_client().post("/runs")
        runs = all_runs(app, marker)
        timeouts = [r for r in runs if "Timeout" in (r["error"] or "")]
        check("两次慢请求均超时失败", len(timeouts) == 2,
              str([r["error"] for r in runs]))
        check("超时请求确实打到了服务器", s1.hits - before >= 2)
        check("第三次请求额度已被超时占满 -> 限额跳过",
              len([r for r in runs if r["rate_limited"]]) == 1
              and s1.hits - before == 2)  # 第三次根本没发，服务器收不到

        print("== 场景 4：滑动窗口过期后额度恢复 ==")
        app2 = make_app(db_path, limit=2, window=1)
        reset_probes(app2, [
            {"name": "p-w1", "url": u1 + "/ok"},
            {"name": "p-w2", "url": u1 + "/ok"},
            {"name": "p-w3", "url": u1 + "/ok"},
        ])
        marker = max_run_id(app2)
        app2.test_client().post("/runs")
        check("窗口内 2 次成功、第 3 次限额",
              len([r for r in all_runs(app2, marker) if r["rate_limited"]]) == 1)
        time.sleep(1.2)  # 等窗口滑过去
        reset_probes(app2, [{"name": "p-w-again", "url": u1 + "/ok"}])
        marker = max_run_id(app2)
        app2.test_client().post("/runs")
        latest = all_runs(app2, marker)[-1]
        check("窗口外旧账过期，新请求成功发出",
              latest["ok"] and not latest["rate_limited"], str(latest))

        print("== 场景 5：重启后窗口内尝试仍计入（账本落库）==")
        app3 = make_app(db_path, limit=4, window=30)
        reset_probes(app3, [
            {"name": "p-r1", "url": u1 + "/ok"},
            {"name": "p-r2", "url": u1 + "/ok"},
            {"name": "p-r3", "url": u1 + "/ok"},
        ])
        app3.test_client().post("/runs")
        check("重启前已用 3 次", attempt_count(app3, src1) == 3)
        # 用同一个 DB 文件重新 create_app，等价于进程重启（内存状态全空）。
        # 只重建探针配置、清空历史，刻意保留 rate_limit_attempt 账本。
        app3b = make_app(db_path, limit=4, window=30)
        with app3b.app_context():
            db = repo.get_db()
            db.execute("DELETE FROM probe")
            db.execute("DELETE FROM probe_run")
            db.commit()
            repo.add_probe("p-r4", u1 + "/ok", role=repo.ROLE_PRIMARY)
            repo.add_probe("p-r5", u1 + "/ok", role=repo.ROLE_STANDBY)
        check("重启后账本仍在（3 条窗口内尝试）", attempt_count(app3b, src1) == 3)
        marker = max_run_id(app3b)
        app3b.test_client().post("/runs")
        runs = all_runs(app3b, marker)
        check("重启后第 4 次仍占额度成功",
              runs[0]["ok"] and not runs[0]["rate_limited"])
        check("重启后第 5 次因窗口内累计达上限被限额",
              runs[1]["rate_limited"] and runs[1]["limited_source"] == src1,
              str(runs[1]))

        print("== 场景 6：并发争用同一源，成功发出的请求恰好 N 次 ==")
        app4 = make_app(db_path, limit=6, window=30)
        reset_probes(app4, [
            {"name": f"p-hot-{i}", "url": u1 + f"/ok?i={i}"}
            for i in range(10)
        ] + [
            # 另一源的探针，额度独立：它是否被限只取决于它自己源的用量，
            # 绝不允许出现 limited_source=src1 之外的串源
            {"name": "p-other", "url": u2 + "/ok"},
        ])
        marker = max_run_id(app4)
        client = app4.test_client()
        errors = []

        def fire():
            try:
                client.post("/runs")
            except Exception as exc:  # 真出错时记录，不让线程静默
                errors.append(repr(exc))

        threads = [threading.Thread(target=fire) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        check("并发巡检无异常", not errors, str(errors))
        runs = all_runs(app4, marker)
        limited_runs = [r for r in runs if r["rate_limited"]]
        # 8 轮 × 10 个同源探针 = 80 次尝试机会，上限 6：
        # 账本里 src1 成功发出的次数恰好 6，其余全部限额。
        check("成功发出的 src1 请求恰好等于上限 6",
              attempt_count(app4, src1) == 6,
              f"attempts={attempt_count(app4, src1)}")
        check("历史中所有限额记录的目标源都只可能是它自己的源（无串源）",
              all(r["limited_source"] in (src1, src2) for r in limited_runs)
              and len(limited_runs) > 0,
              f"limited={len(limited_runs)}")
        src1_limited = [r for r in limited_runs if r["limited_source"] == src1]
        check("src1 被限额的次数 = 尝试机会 - 上限 = 80 - 6 = 74",
              len(src1_limited) == 74, f"actual={len(src1_limited)}")
        other = [r for r in runs if r["probe_name"] == "p-other"]
        other_ok = [r for r in other if r["ok"]]
        other_limited = [r for r in other if r["rate_limited"]]
        check("其他源探针独立计数：成功 6 次（自身上限），另 2 次被自己源限额",
              len(other_ok) == 6 and len(other_limited) == 2
              and all(r["limited_source"] == src2 for r in other_limited),
              f"ok={len(other_ok)} limited={len(other_limited)}")
        check("其他源没有任何一条限额记录误指向 src1",
              all(r["limited_source"] != src1 for r in other_limited))
        check("其他源账本独立为 6 次，不受 src1 争用影响",
              attempt_count(app4, src2) == 6)

        print("== 场景 7：跨源重定向逐跳占额，被限额的一跳不发出 ==")
        app5 = make_app(db_path, limit=2, window=30)
        reset_probes(app5, [
            # 首跳 src1，307 跳到 src2
            {"name": "p-redir-1",
             "url": u1 + "/redirect?to=" + u2 + "/ok"},
            {"name": "p-redir-2",
             "url": u1 + "/redirect?to=" + u2 + "/ok"},
            {"name": "p-redir-3",
             "url": u1 + "/redirect?to=" + u2 + "/ok"},
        ])
        s1.hits = 0
        s2.hits = 0
        marker = max_run_id(app5)
        app5.test_client().post("/runs")
        runs = all_runs(app5, marker)
        check("前两次重定向完成：src1、src2 各占 2 次",
              attempt_count(app5, src1) == 2 and attempt_count(app5, src2) == 2,
              f"src1={attempt_count(app5, src1)} src2={attempt_count(app5, src2)}")
        check("两个源的服务器各收到 2 次请求", s1.hits == 2 and s2.hits == 2,
              f"s1={s1.hits} s2={s2.hits}")
        third = runs[2]
        check("第 3 次首跳即被限额（src1 先耗尽），探针停止",
              third["rate_limited"] and third["limited_source"] == src1
              and not third["ok"], str(third))
        # 把 src1 额度留足、只让 src2 耗尽：验证被限额的是“重定向后的那跳”
        reset_probes(app5, [
            {"name": "p-chain",
             "url": u1 + "/redirect?to=" + u2 + "/ok"},
        ])
        with app5.app_context():
            db = repo.get_db()
            # 人为把 src2 预先占满，src1 留空
            now = time.time()
            for _ in range(2):
                db.execute(
                    "INSERT INTO rate_limit_attempt (source, attempted_at) "
                    "VALUES (?, ?)", (src2, now))
            db.commit()
        s1.hits = 0
        s2.hits = 0
        marker = max_run_id(app5)
        app5.test_client().post("/runs")
        run = all_runs(app5, marker)[-1]
        check("首跳 src1 正常发出（服务器收到 1 次）", s1.hits == 1)
        check("重定向目标 src2 额度用尽，第二跳未发出（服务器 0 次）",
              s2.hits == 0 and run["rate_limited"]
              and run["limited_source"] == src2,
              f"s2={s2.hits} run={run['limited_source']}")
        check("src1 只占了首跳 1 次额度", attempt_count(app5, src1) == 1)

        print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
        return 1 if FAIL else 0
    finally:
        s1.shutdown()
        s2.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
