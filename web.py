"""
Web 后端：纯 stdlib http.server + 简单 HTML 模板。

特性：
- ThreadingHTTPServer（并发）
- 路由分发：method + path
- 跑任务放后台线程，HTTP 立即返回 + 任务状态查询
- 内置 HTML/CSS（不依赖 Jinja2）
- 导出端点：/export/csv、/export/json
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import traceback
import urllib.parse
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional

# 让 import 找得到同目录模块（双击 .py 也能跑）
import os
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from exporter import export_csv, export_json, save_export  # noqa: E402
from similarity import find_similar  # noqa: E402
from storage import Storage, VideoHit  # noqa: E402
from tracker import MarketerTracker, CandidateHit  # noqa: E402


# ============== 后台任务管理 ==============

class JobManager:
    """简单的内存任务队列（重启即丢）"""

    def __init__(self):
        self.jobs: dict[str, dict] = {}
        self._lock = threading.Lock()

    def new_job(self, kind: str, payload: dict) -> str:
        with self._lock:
            jid = f"job_{int(time.time() * 1000)}_{len(self.jobs)}"
            self.jobs[jid] = {
                "id": jid,
                "kind": kind,
                "payload": payload,
                "status": "running",   # running / done / error
                "started_at": time.time(),
                "finished_at": None,
                "result": None,
                "error": None,
                "logs": [],
                "progress": {
                    "stage": "init",       # init / searching / matching / saving / done
                    "current": 0,
                    "total": 0,
                    "message": "等待开始…",
                },
            }
        # 启动线程执行
        t = threading.Thread(
            target=self._run_job, args=(jid, kind, payload),
            daemon=True, name=f"job-{jid}"
        )
        t.start()
        return jid

    def update_progress(self, jid: str, stage: str = None,
                        current: int = None, total: int = None,
                        message: str = None):
        """更新任务进度（线程安全）"""
        with self._lock:
            j = self.jobs.get(jid)
            if not j:
                return
            if stage is not None:
                j["progress"]["stage"] = stage
            if current is not None:
                j["progress"]["current"] = current
            if total is not None:
                j["progress"]["total"] = total
            if message is not None:
                j["progress"]["message"] = message

    def get_progress(self, jid: str) -> dict:
        with self._lock:
            j = self.jobs.get(jid)
            if not j:
                return {}
            return dict(j.get("progress", {}))

    def _append_log(self, jid: str, line: str):
        with self._lock:
            if jid in self.jobs:
                self.jobs[jid]["logs"].append(line)
                if len(self.jobs[jid]["logs"]) > 500:
                    self.jobs[jid]["logs"] = self.jobs[jid]["logs"][-500:]

    def _finish(self, jid: str, status: str, result: Any = None, error: str = None):
        with self._lock:
            if jid in self.jobs:
                j = self.jobs[jid]
                j["status"] = status
                j["finished_at"] = time.time()
                j["result"] = result
                j["error"] = error
                # 进度终态
                if status == "done":
                    # 统一从 result 里取保存数
                    saved = 0
                    if result:
                        saved = (result.get("saved_marketers_count")
                                 or len(result.get("saved_marketers", [])))
                    prev_total = j["progress"].get("total") or 1
                    j["progress"] = {
                        "stage": "done",
                        "current": prev_total,
                        "total": prev_total,
                        "message": f"✅ 完成：保存 {saved} 条营销号",
                    }
                elif status == "error":
                    j["progress"] = {
                        "stage": "error",
                        "current": 0,
                        "total": 0,
                        "message": f"❌ 失败：{(error or '')[:120]}",
                    }

    def get(self, jid: str) -> Optional[dict]:
        with self._lock:
            j = self.jobs.get(jid)
            if not j:
                return None
            return dict(j)  # copy

    def list_jobs(self, limit: int = 30) -> list[dict]:
        with self._lock:
            jobs = sorted(self.jobs.values(), key=lambda x: x["started_at"], reverse=True)
            return [dict(j) for j in jobs[:limit]]

    def _run_job(self, jid: str, kind: str, payload: dict):
        try:
            t = MarketerTracker()
            # === 进度包装器：包裝 client.search_videos_by_keyword 跟踪每页进度 ===
            _search_state = {"pages_done": 0, "pages_total": 0}
            _orig_search = t.client.search_videos_by_keyword

            def _wrapped_search(keyword, page=1, pages=1):
                # 累计 page 进度
                _search_state["pages_total"] = max(_search_state["pages_total"], pages)
                _search_state["pages_done"] = max(_search_state["pages_done"], page)
                self.update_progress(
                    jid,
                    stage="searching",
                    current=_search_state["pages_done"],
                    total=_search_state["pages_total"],
                    message=f"🔍 搜索 ({_search_state['pages_done']}/{_search_state['pages_total']}): {keyword[:30]}…",
                )
                result = _orig_search(keyword, page=page, pages=pages)
                _search_state["pages_done"] = max(_search_state["pages_done"], page)
                return result

            t.client.search_videos_by_keyword = _wrapped_search

            if kind == "title":
                pages_n = int(payload.get("pages", 3))
                # 进度分为 3 个阶段：搜索 + 匹配 + 保存
                # 用一个“虚拟总进度”表示：搜索 pages_n 页 + 1 (匹配) + 1 (保存)
                total_steps = pages_n + 2
                step = 0
                self.update_progress(jid, stage="searching", current=step, total=total_steps,
                                     message=f"🔍 开始搜索: {payload['title']!r}")
                r = t.track_by_title(
                    title=payload["title"],
                    threshold=float(payload.get("threshold", 0.55)),
                    search_pages=pages_n,
                    auto_save=True,
                )
                # 搜索阶段跳到完成
                step = pages_n
                self.update_progress(jid, stage="matching",
                                     current=step, total=total_steps,
                                     message=f"🎯 相似度匹配，保留 {len(r.candidates)} 条候选")
                # 保存阶段
                step += 1
                self.update_progress(jid, stage="saving",
                                     current=step, total=total_steps,
                                     message=f"💾 入库 {len(r.saved_marketers)} 条营销号")
                result = {
                    "mode": r.mode,
                    "query": r.query,
                    "threshold": r.threshold,
                    "run_id": r.run_id,
                    "notes": r.notes + [f"run_id={r.run_id}"],
                    "candidates": [
                        {
                            "similarity": c.similarity,
                            "mid": c.video.mid,
                            "name": c.video.author,
                            "title": c.matched_title,
                            "url": c.video.url,
                            "space_url": c.video.space_url,
                            "source_title": c.source_title,
                            "detail": c.detail,
                        }
                        for c in r.candidates
                    ],
                    "saved_marketers": r.saved_marketers,
                    "saved_marketers_count": len(r.saved_marketers),
                }
                self._finish(jid, "done", result=result)

            elif kind == "uid":
                # 走 tracker.track_by_uid，保证 run_id + 批量入库 + 去重逻辑一致
                max_src = int(payload.get("max_source", 8))
                pages_n = int(payload.get("pages", 1))
                threshold = float(payload.get("threshold", 0.6))

                # === 阶段 1: fetching ===
                self.update_progress(jid, stage="fetching", current=0, total=1,
                                     message=f"🔍 搜索页拿 UP 主 {payload['uid']} 的推荐视频…")
                src_videos = t.client.get_user_videos(payload["uid"])
                if not src_videos:
                    self._finish(jid, "error", error="该 UP 主无公开视频，或 B站搜索页拉取失败")
                    return
                src_videos = src_videos[:max_src]
                self.update_progress(
                    jid, stage="fetching", current=1, total=1,
                    message=f"✅ 拿到 {len(src_videos)} 个源视频",
                )

                # === 阶段 2: matching（包装 search 进度） ===
                total_search_calls = max_src * pages_n
                self.update_progress(
                    jid, stage="matching", current=0, total=total_search_calls,
                    message=f"🎯 准备反查 {max_src} 个源标题 × {pages_n} 页 = {total_search_calls} 次搜索",
                )
                _search_state["pages_total"] = total_search_calls
                _search_state["pages_done"] = 0

                # 包装 search_videos_by_keyword 实时更新进度
                _orig_search_2 = t.client.search_videos_by_keyword
                def _wrapped_uid_search(keyword, page=1, pages=1):
                    r = _orig_search_2(keyword, page=page, pages=pages)
                    _search_state["pages_done"] += 1
                    self.update_progress(
                        jid, stage="matching",
                        current=_search_state["pages_done"], total=total_search_calls,
                        message=f"🎯 搜索 [{_search_state['pages_done']}/{total_search_calls}]: {keyword[:25]}… → {len(r)} 条",
                    )
                    return r
                t.client.search_videos_by_keyword = _wrapped_uid_search

                # 调用 tracker（一致性）
                r = t.track_by_uid(
                    mid=payload["uid"],
                    threshold=threshold,
                    max_source_videos=max_src,
                    search_pages=pages_n,
                    auto_save=True,
                )
                t.client.search_videos_by_keyword = _orig_search_2

                # === 阶段 3: saving ===
                self.update_progress(
                    jid, stage="saving", current=1, total=1,
                    message=f"💾 已写入 {len(r.saved_marketers)} 条营销号记录到本地",
                )
                result = {
                    "mode": "uid",
                    "query": payload["uid"],
                    "name": payload.get("name"),
                    "threshold": threshold,
                    "run_id": r.run_id,
                    "notes": r.notes + [f"已写入 {len(r.saved_marketers)} 条营销号（run_id={r.run_id}）"],
                    "source_videos": [
                        {"avid": v.avid, "title": v.title, "mid": v.mid}
                        for v in src_videos
                    ],
                    "candidates": [
                        {
                            "similarity": c.similarity,
                            "mid": c.video.mid,
                            "name": c.video.author,
                            "title": c.matched_title,
                            "url": c.video.url,
                            "space_url": c.video.space_url,
                            "source_title": c.source_title,
                            "detail": c.detail,
                        }
                        for c in r.candidates
                    ],
                    "saved_marketers_count": len(r.saved_marketers),
                }
                self._finish(jid, "done", result=result)

            elif kind == "reverse":
                # 需求 #4：以某营销号 UID 为起点反查同款。先 increment_reverse_count +1。
                # 注：t 在 try 块开头已经从顶部 import 了 MarketerTracker。
                max_src = int(payload.get("max_source", 8))
                pages_n = int(payload.get("pages", 1))
                threshold = float(payload.get("threshold", 0.6))

                # === 阶段 0: 记录反查 ===
                self.update_progress(jid, stage="reverse", current=0, total=1,
                                     message=f"🔄 记录反查 mid={payload['uid']}…")
                new_rc = t.storage.increment_reverse_count(payload["uid"])
                t.storage.log_search("reverse", payload["uid"], threshold, 0, [], run_id="")

                # === 阶段 1: fetching（拿源视频） ===
                self.update_progress(jid, stage="fetching", current=0, total=1,
                                     message=f"🔍 拿 UP 主 {payload['uid']} 的推荐视频…")
                src_videos = t.client.get_user_videos(payload["uid"])
                if not src_videos:
                    self._finish(jid, "error", error="该 UP 主无公开视频，或 B站搜索页拉取失败")
                    return
                src_videos = src_videos[:max_src]
                self.update_progress(
                    jid, stage="fetching", current=1, total=1,
                    message=f"✅ 拿到 {len(src_videos)} 个源视频",
                )

                # === 阶段 2: matching（包装 search 进度，与 uid mode 一致） ===
                total_search_calls = max_src * pages_n
                self.update_progress(
                    jid, stage="matching", current=0, total=total_search_calls,
                    message=f"🎯 反查 {max_src} 个源标题 × {pages_n} 页 = {total_search_calls} 次搜索",
                )
                _search_state["pages_total"] = total_search_calls
                _search_state["pages_done"] = 0
                _orig_search_3 = t.client.search_videos_by_keyword
                def _wrapped_reverse_search(keyword, page=1, pages=1):
                    r = _orig_search_3(keyword, page=page, pages=pages)
                    _search_state["pages_done"] += 1
                    self.update_progress(
                        jid, stage="matching",
                        current=_search_state["pages_done"], total=total_search_calls,
                        message=f"🎯 反查 [{_search_state['pages_done']}/{total_search_calls}]: {keyword[:25]}… → {len(r)} 条",
                    )
                    return r
                t.client.search_videos_by_keyword = _wrapped_reverse_search

                # 直接调用 track_by_uid（skip reverse_by_uid 的多余 +1 / log）
                r = t.track_by_uid(
                    mid=payload["uid"],
                    threshold=threshold,
                    max_source_videos=max_src,
                    search_pages=pages_n,
                    auto_save=True,
                )
                t.client.search_videos_by_keyword = _orig_search_3

                # === 阶段 3: saving ===
                self.update_progress(
                    jid, stage="saving", current=1, total=1,
                    message=f"💾 已写入 {len(r.saved_marketers)} 条营销号",
                )
                # 反查又走了 track_by_uid，里面又调了一次 log_search("uid", ...)
                # 以及再写回了一批营销号（同一批矩阵号 hit_count +1，hit_bvs 添加新 BV）
                result = {
                    "mode": "reverse",
                    "query": payload["uid"],
                    "reverse_count": new_rc,
                    "candidates": [
                        {
                            "similarity": c.similarity,
                            "mid": c.video.mid,
                            "name": c.video.author,
                            "title": c.matched_title,
                            "url": c.video.url,
                            "space_url": c.video.space_url,
                            "source_title": c.source_title,
                            "detail": c.detail,
                        }
                        for c in r.candidates
                    ],
                    "saved_marketers_count": len(r.saved_marketers),
                    "notes": r.notes + [f"反查次数 → {new_rc}"],
                }
                self._finish(jid, "done", result=result)
            else:
                self._finish(jid, "error", error=f"unknown job kind: {kind}")
        except Exception as e:
            tb = traceback.format_exc()
            self._finish(jid, "error", error=str(e) + "\n" + tb)


JOBS = JobManager()


# ============== HTML 模板（最小化、不依赖 Jinja2）==============

_HTML_HEAD = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
  :root {{
    --bg: #0f1117; --panel: #1a1d27; --border: #2a2e3a; --text: #e6e8ee;
    --muted: #8a92a6; --accent: #ff6b9d; --accent2: #5dd9c1; --danger: #ff6464;
    --warn: #ffc857; --good: #5dd9c1; --link: #7db9ff;
  }}
  * {{ box-sizing: border-box; }}
  html, body {{ background: var(--bg); color: var(--text); margin: 0;
    font-family: -apple-system, "PingFang SC", "Microsoft YaHei", system-ui, sans-serif;
    font-size: 14px; line-height: 1.55; }}
  a {{ color: var(--link); text-decoration: none; }}
  a:hover {{ text-decoration: underline; }}
  .nav {{ background: var(--panel); border-bottom: 1px solid var(--border);
    padding: 12px 24px; display: flex; align-items: center; gap: 20px; }}
  .nav .brand {{ font-weight: 700; font-size: 16px; color: var(--accent); }}
  .nav a {{ color: var(--text); padding: 6px 12px; border-radius: 6px; }}
  .nav a:hover, .nav a.active {{ background: #252938; color: var(--accent2); }}
  .wrap {{ max-width: 1200px; margin: 0 auto; padding: 24px; }}
  h1, h2, h3 {{ color: var(--text); margin-top: 0; }}
  h1 {{ font-size: 22px; }}
  h2 {{ font-size: 18px; border-bottom: 1px solid var(--border); padding-bottom: 8px; }}
  .panel {{ background: var(--panel); border: 1px solid var(--border);
    border-radius: 10px; padding: 18px; margin-bottom: 16px; }}
  .stats {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; }}
  .stat {{ background: var(--panel); border: 1px solid var(--border); border-radius: 10px;
    padding: 16px; text-align: center; }}
  .stat .num {{ font-size: 26px; font-weight: 700; color: var(--accent2); }}
  .stat .lbl {{ color: var(--muted); font-size: 12px; margin-top: 4px; }}
  table {{ width: 100%; border-collapse: collapse; }}
  th, td {{ padding: 10px 12px; text-align: left; border-bottom: 1px solid var(--border); }}
  th {{ background: #252938; color: var(--muted); font-weight: 500; font-size: 12px;
    text-transform: uppercase; }}
  tr:hover td {{ background: #25293850; }}
  .badge {{ display: inline-block; padding: 2px 8px; border-radius: 4px; font-size: 11px; }}
  .badge.hot {{ background: #ff6b9d33; color: var(--accent); }}
  .badge.warm {{ background: #ffc85733; color: var(--warn); }}
  .badge.ok {{ background: #5dd9c133; color: var(--good); }}
  input[type=text], input[type=number], textarea, select {{
    background: #0f1117; color: var(--text); border: 1px solid var(--border);
    padding: 8px 12px; border-radius: 6px; font-size: 14px; width: 100%;
    font-family: inherit;
  }}
  textarea {{ min-height: 80px; resize: vertical; }}
  label {{ display: block; color: var(--muted); font-size: 12px; margin-bottom: 4px;
    text-transform: uppercase; }}
  .form-row {{ margin-bottom: 14px; }}
  button, .btn {{ background: var(--accent); color: #fff; border: none; padding: 8px 16px;
    border-radius: 6px; cursor: pointer; font-size: 14px; font-family: inherit;
    text-decoration: none; display: inline-block; }}
  button:hover {{ background: #ff5590; }}
  button.secondary {{ background: #2a2e3a; color: var(--text); }}
  button.secondary:hover {{ background: #353a4a; }}
  .row-flex {{ display: flex; gap: 12px; flex-wrap: wrap; align-items: end; }}
  .row-flex > * {{ flex: 1; min-width: 150px; }}
  .muted {{ color: var(--muted); }}
  .empty {{ padding: 40px; text-align: center; color: var(--muted); }}
  .title-cell {{ max-width: 400px; overflow: hidden; text-overflow: ellipsis;
    white-space: nowrap; }}
  details.title-details {{ cursor: pointer; }}
  details.title-details summary {{ padding: 4px 6px; border-radius: 4px;
    background: #252938; color: var(--text); list-style: none; user-select: none; }}
  details.title-details summary::-webkit-details-marker {{ display: none; }}
  details.title-details summary::before {{ content: "▸ "; color: var(--accent); transition: transform 0.15s;
    display: inline-block; }}
  details.title-details[open] summary::before {{ content: "▾ "; }}
  details.title-details summary:hover {{ background: #2f3548; }}
  details.title-details[open] summary {{ background: #2f3548; margin-bottom: 6px; }}
  .title-list {{ margin: 0; padding-left: 18px; max-height: 200px; overflow-y: auto;
    background: #0a0c12; border: 1px solid var(--border); border-radius: 4px; padding: 8px 8px 8px 24px; }}
  .title-list li {{ font-size: 13px; line-height: 1.6; padding: 2px 0;
    border-bottom: 1px solid #1a1d27; }}
  .title-list li:last-child {{ border-bottom: none; }}
  pre.logs {{ background: #0a0c12; border: 1px solid var(--border); border-radius: 6px;
    padding: 12px; max-height: 400px; overflow-y: auto; font-size: 12px;
    line-height: 1.5; white-space: pre-wrap; word-break: break-all; }}
  .tag {{ display: inline-block; padding: 1px 6px; border-radius: 3px; font-size: 10px;
    background: #2a2e3a; color: var(--muted); margin-right: 4px; }}
  .sim {{ display: inline-block; min-width: 38px; padding: 2px 6px; border-radius: 4px;
    text-align: center; font-weight: 700; font-size: 12px; }}
  .sim-high {{ background: #5dd9c133; color: var(--good); }}
  .sim-mid {{ background: #ffc85733; color: var(--warn); }}
  .sim-low {{ background: #2a2e3a; color: var(--muted); }}
  .flash {{ padding: 10px 14px; border-radius: 6px; margin-bottom: 14px; }}
  .flash.ok {{ background: #5dd9c133; color: var(--good); border: 1px solid #5dd9c166; }}
  .flash.err {{ background: #ff646433; color: var(--danger); border: 1px solid #ff646466; }}
  .pagination {{ display: flex; gap: 6px; align-items: center; margin-top: 16px;
    justify-content: center; }}
  .pagination a, .pagination span {{ padding: 6px 10px; border-radius: 4px;
    background: var(--panel); border: 1px solid var(--border); color: var(--text); }}
  .pagination a:hover {{ background: #252938; }}
  .pagination .current {{ background: var(--accent); color: #fff; border-color: var(--accent); }}
</style>
</head>
<body>
<div class="nav">
  <div class="brand">🛰 B站营销号记录器</div>
  <a href="/" class="{nav_home}">Dashboard</a>
  <a href="/list" class="{nav_list}">营销号列表</a>
  <a href="/graph" class="{nav_graph}">关系图谱</a>
  <a href="/run" class="{nav_run}">跑任务</a>
  <a href="/logs" class="{nav_logs}">搜索日志</a>
  <a href="/stats" class="{nav_stats}">统计</a>
  <div style="flex:1"></div>
  <a href="/export/csv" class="btn secondary">导出 CSV</a>
  <a href="/export/json" class="btn secondary">导出 JSON</a>
</div>
<div class="wrap">
{body}
</div>
<script>
// 需求 #4：所有页面通用的“以此 UID 反查同款”函数
async function reverseByUid(mid) {{
  if (!confirm('以 mid=' + mid + ' 为起点反查同款矩阵号？（reverse_count +1）')) return;
  const fd = new FormData();
  fd.append('uid', mid);
  // 沿用跑任务页面保存的参数
  try {{
    const saved = JSON.parse(localStorage.getItem('tracker_params') || '{{}}');
    fd.append('threshold', saved.threshold || '0.6');
    fd.append('max_source', '8');
    fd.append('pages', saved.pages || '1');
  }} catch(e) {{
    fd.append('threshold', '0.6');
    fd.append('max_source', '8');
    fd.append('pages', '1');
  }}
  const r = await fetch('/reverse', {{ method:'POST', body: fd }});
  const j = await r.json();
  if (j.job_id) location.href = '/job?id=' + j.job_id;
  else alert('提交失败：' + JSON.stringify(j));
}}
</script>
</body>
</html>
"""


def render(title: str, body: str, active: str = "") -> str:
    nav = {
        "nav_home": "active" if active == "home" else "",
        "nav_list": "active" if active == "list" else "",
        "nav_graph": "active" if active == "graph" else "",
        "nav_run": "active" if active == "run" else "",
        "nav_logs": "active" if active == "logs" else "",
        "nav_stats": "active" if active == "stats" else "",
    }
    return _HTML_HEAD.format(title=title, body=body, **nav)


def esc(s: Any) -> str:
    if s is None:
        return ""
    return (str(s)
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;"))


def sim_class(score: float) -> str:
    if score >= 0.8:
        return "sim sim-high"
    if score >= 0.55:
        return "sim sim-mid"
    return "sim sim-low"


# ============== 路由 ==============

class Handler(BaseHTTPRequestHandler):
    server_version = "BiliMarketerTracker/1.0"

    def log_message(self, format: str, *args):
        # 把请求日志写到 stderr，不刷屏
        sys.stderr.write(f"[{time.strftime('%H:%M:%S')}] {self.address_string()} {format % args}\n")

    # ---- 通用辅助 ----
    def _send(self, status: int, body: bytes,
              content_type: str = "text/html; charset=utf-8",
              extra_headers: Optional[dict] = None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, obj: Any):
        body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _read_form(self) -> dict:
        """解析 application/x-www-form-urlencoded 或 multipart/form-data"""
        ct = self.headers.get("Content-Type", "")
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b""
        if "application/x-www-form-urlencoded" in ct:
            return dict(urllib.parse.parse_qsl(raw.decode("utf-8")))
        elif "multipart/form-data" in ct:
            # 简单 multipart 解析：仅用于小表单
            boundary = ct.split("boundary=")[-1].split(";")[0].strip()
            parts = raw.split(f"--{boundary}".encode())
            form = {}
            for part in parts:
                if b"Content-Disposition" not in part:
                    continue
                # 提取 name 和 value
                m = re.search(rb'name="([^"]+)"', part)
                if not m:
                    continue
                name = m.group(1).decode()
                # value 在两个 \r\n\r\n 之间
                idx = part.find(b"\r\n\r\n")
                if idx < 0:
                    continue
                value = part[idx + 4:].rstrip(b"\r\n").rstrip(b"--").strip()
                form[name] = value.decode("utf-8", errors="ignore")
            return form
        return {}

    # ---- GET 路由 ----
    def do_GET(self):
        try:
            url = urllib.parse.urlparse(self.path)
            path = url.path.rstrip("/") or "/"
            qs = dict(urllib.parse.parse_qsl(url.query))

            # API
            if path == "/api/job":
                return self._json(200, JOBS.get(qs.get("id", "")) or {"error": "not found"})
            if path == "/api/jobs":
                return self._json(200, {"jobs": JOBS.list_jobs(limit=int(qs.get("limit", 20)))})
            if path == "/api/progress":
                jid = qs.get("id", "")
                job = JOBS.get(jid)
                if not job:
                    return self._json(404, {"error": "not found"})
                # 返回状态 + 进度 + 最新若干行 log
                return self._json(200, {
                    "id": jid,
                    "status": job["status"],
                    "progress": job.get("progress", {}),
                    "logs_tail": job.get("logs", [])[-10:],
                    "started_at": job["started_at"],
                    "finished_at": job.get("finished_at"),
                })

            # 导出
            if path == "/export/csv":
                return self._export_file("csv")
            if path == "/export/json":
                return self._export_file("json")
            if path == "/export/logs.json":
                s = Storage()
                body = json.dumps(s.recent_logs(int(qs.get("limit", 100))),
                                  ensure_ascii=False, indent=2).encode("utf-8")
                return self._send(200, body, "application/json; charset=utf-8",
                                  {"Content-Disposition": 'attachment; filename="search_logs.json"'})

            # 页面
            if path == "/" or path == "":
                return self._page_home()
            if path == "/list":
                return self._page_list(qs)
            if path == "/show":
                return self._page_show(qs)
            if path == "/run":
                return self._page_run(qs)
            if path == "/logs":
                return self._page_logs(qs)
            if path == "/stats":
                return self._page_stats()
            if path == "/job":
                return self._page_job(qs)
            if path == "/graph":
                return self._page_graph(qs)
            if path == "/api/graph":
                return self._api_graph(qs)
            if path == "/api/runs":
                # 列出最近可撤回的任务
                s = Storage()
                runs = s.list_runs(limit=int(qs.get("limit", "20")))
                return self._json(200, {"runs": runs})
            if path == "/search":
                return self._page_list({**qs, "q": qs.get("q", "")})

            return self._send(404, b"not found", "text/plain")
        except Exception as e:
            tb = traceback.format_exc()
            self._send(500, f"server error:\n{tb}".encode(), "text/plain")

    # ---- POST 路由 ----
    def do_POST(self):
        try:
            url = urllib.parse.urlparse(self.path)
            path = url.path.rstrip("/") or "/"

            if path == "/run/title":
                form = self._read_form()
                jid = JOBS.new_job("title", {
                    "title": form.get("title", "").strip(),
                    "threshold": form.get("threshold", "0.55"),
                    "pages": form.get("pages", "1"),
                })
                return self._json(200, {"job_id": jid})

            if path == "/run/uid":
                form = self._read_form()
                jid = JOBS.new_job("uid", {
                    "uid": form.get("uid", "").strip(),
                    "name": form.get("name", "").strip() or None,
                    "threshold": form.get("threshold", "0.6"),
                    "max_source": form.get("max_source", "8"),
                    "pages": form.get("pages", "1"),
                })
                return self._json(200, {"job_id": jid})

            # 需求 #4：以某营销号 UID 为起点反查同款
            if path == "/reverse":
                form = self._read_form()
                jid = JOBS.new_job("reverse", {
                    "uid": form.get("uid", "").strip(),
                    "threshold": form.get("threshold", "0.6"),
                    "max_source": form.get("max_source", "8"),
                    "pages": form.get("pages", "1"),
                })
                return self._json(200, {"job_id": jid})

            if path == "/note":
                form = self._read_form()
                s = Storage()
                ok = s.update_note(form.get("mid", ""), form.get("note", ""))
                return self._json(200, {"ok": ok})

            if path == "/delete":
                form = self._read_form()
                s = Storage()
                ok = s.delete_marketer(form.get("mid", ""))
                return self._json(200, {"ok": ok})

            if path == "/undo":
                # 撤回一次搜索任务（按 run_id）
                form = self._read_form()
                s = Storage()
                run_id = form.get("run_id", "").strip()
                if not run_id:
                    return self._json(400, {"ok": False, "error": "missing run_id"})
                result = s.undo_run(run_id)
                return self._json(200, {"ok": True, **result})

            return self._send(404, b"not found", "text/plain")
        except Exception as e:
            tb = traceback.format_exc()
            self._send(500, f"server error:\n{tb}".encode(), "text/plain")

    # ---- 各页面渲染 ----
    def _page_home(self):
        s = Storage()
        st = s.stats()
        # 最近命中的 5 个 UP 主
        recent = s.list_marketers(sort="last_seen", descending=True, limit=5)
        # 命中最多的 5 个
        hot = s.list_marketers(sort="hit_count", descending=True, limit=5)

        body = f"""
<h1>📊 Dashboard</h1>

<div class="stats">
  <div class="stat"><div class="num">{st['marketers']}</div><div class="lbl">营销号总数</div></div>
  <div class="stat"><div class="num">{st['total_hits']}</div><div class="lbl">累计命中次数</div></div>
  <div class="stat"><div class="num">{st['cached_videos']}</div><div class="lbl">缓存视频</div></div>
  <div class="stat"><div class="num">{st['search_logs']}</div><div class="lbl">搜索日志</div></div>
</div>

<div class="row-flex" style="margin-top: 20px;">
  <div class="panel" style="flex:1; min-width: 400px;">
    <h2>🔥 命中最多 Top 5</h2>
    {self._render_marketer_table(hot, show_note=False, show_titles=False)}
  </div>
  <div class="panel" style="flex:1; min-width: 400px;">
    <h2>🕐 最近命中 Top 5</h2>
    {self._render_marketer_table(recent, show_note=False, show_titles=False)}
  </div>
</div>

<div class="panel">
  <h2>🚀 快速开始</h2>
  <p class="muted">填写标题或 UID，点击追踪。本页参数会沿用跑任务页面保存的设置（相似度阈值、页数）。</p>

  <div class="row-flex">
    <form action="/run/title" method="post" id="quickFormTitle" style="flex:1;">
      <h3 class="muted">📰 按标题追踪</h3>
      <div class="form-row">
        <input type="text" name="title" placeholder="例如：示例标题片段" required>
      </div>
      <button type="submit">开始追踪</button>
      <span class="muted" id="quickStatusTitle"></span>
    </form>

    <form action="/run/uid" method="post" id="quickFormUid" style="flex:1;">
      <h3 class="muted">🆔 按 UID 逆向查询</h3>
      <div class="form-row">
        <input type="text" name="uid" placeholder="例如：123456" required>
      </div>
      <input type="hidden" name="max_source" value="8">
      <input type="hidden" name="pages" value="1">
      <button type="submit">开始反查</button>
      <span class="muted" id="quickStatusUid"></span>
    </form>
  </div>

  <p class="muted" style="margin-top:8px;">
    完整参数 → <a href="/run">跑任务页面</a> &nbsp;·&nbsp;
    所有营销号 → <a href="/list">列表页</a> &nbsp;·&nbsp;
    关系图谱 → <a href="/graph">/graph</a>
  </p>
</div>

<script>
// 合并后的快速开始处理函数
function wireQuickForm(formId, statusId, endpoint, defaultThreshold) {{
  const form = document.getElementById(formId);
  if (!form) return;
  form.onsubmit = async (e) => {{
    e.preventDefault();
    const fd = new FormData(form);
    // 从 localStorage 加载保存的参数——未保存时使用与 /run 页一致默认值
    try {{
      const saved = JSON.parse(localStorage.getItem('tracker_params') || '{{}}');
      fd.set('threshold', saved.threshold || defaultThreshold);
      fd.set('pages', saved.pages || '1');
    }} catch (e) {{
      fd.set('threshold', defaultThreshold);
      fd.set('pages', '1');
    }}
    const status = document.getElementById(statusId);
    status.textContent = '提交中…';
    const r = await fetch(endpoint, {{ method: 'POST', body: fd }});
    const j = await r.json();
    if (j.job_id) {{
      location.href = '/job?id=' + j.job_id;
    }} else {{
      status.textContent = '提交失败';
    }}
  }};
}}
wireQuickForm('quickFormTitle', 'quickStatusTitle', '/run/title', '0.55');
wireQuickForm('quickFormUid', 'quickStatusUid', '/run/uid', '0.6');
</script>
"""
        self._send(200, render("Dashboard", body, active="home").encode("utf-8"))

    def _render_marketer_table(self, rows, show_note: bool = True, show_titles: bool = True) -> str:
        if not rows:
            return '<div class="empty">暂无数据</div>'
        html = ['<table><thead><tr>',
                '<th>#</th><th>UID</th><th>UP主</th><th>命中</th><th>反查</th><th>最近</th>',
                ('<th>备注</th>' if show_note else ''),
                ('<th>样例标题</th>' if show_titles else ''),
                '<th></th>',
                '</tr></thead><tbody>']
        import time as _t
        for i, r in enumerate(rows, 1):
            last = _t.strftime("%m-%d %H:%M", _t.localtime(r.last_seen))
            cls = "hot" if r.hit_count >= 5 else ("warm" if r.hit_count >= 2 else "ok")
            titles = r.sample_titles or []
            preview = esc(titles[0])[:50] + ("…" if titles and len(titles[0]) > 50 else "") if titles else '<span class="muted">无</span>'
            count = len(titles)
            # 展开按钮 + 隐藏列表
            if count > 0:
                expand_id = f"ex_{i}_{abs(hash(r.mid)) % 100000}"
                titles_items = "".join(f"<li>{esc(t)}</li>" for t in titles)
                title_cell = (
                    f'<details class="title-details">'
                    f'<summary>{preview} <span class="muted">· {count} 条</span></summary>'
                    f'<ul class="title-list">{titles_items}</ul>'
                    f'</details>'
                )
            else:
                title_cell = '<span class="muted">无</span>'
            # 需求 #4：每个营销号旁加"以该 UID 反查"按钮
            rev_btn = (
                f'<button class="secondary mini" onclick="reverseByUid(\'{esc(r.mid)}\')" '
                f'title="以该 UID 反查同款">🔄 反查</button>'
            )
            html.append(f'<tr>'
                        f'<td>{i}</td>'
                        f'<td><a href="/show?mid={esc(r.mid)}">{esc(r.mid)}</a></td>'
                        f'<td>{esc(r.name)}</td>'
                        f'<td><span class="badge {cls}">{r.hit_count}</span></td>'
                        f'<td><span class="badge">{r.reverse_count}</span></td>'
                        f'<td class="muted">{last}</td>'
                        f'{(f"<td>{esc(r.note)}</td>" if show_note else "")}'
                        f'{(f"<td>{title_cell}</td>" if show_titles else "")}'
                        f'<td><a href="{esc(r.space_url)}" target="_blank">↗</a> {rev_btn}</td>'
                        f'</tr>')
        html.append('</tbody></table>')
        return "".join(html)

    def _page_list(self, qs: dict):
        s = Storage()
        sort = qs.get("sort", "hit_count")
        page = max(1, int(qs.get("page", "1")))
        per_page = 30
        offset = (page - 1) * per_page

        keyword = qs.get("q", "").strip()
        if keyword:
            all_rows = s.search_marketers(keyword, limit=1000)
            total = len(all_rows)
            rows = all_rows[offset:offset + per_page]
            title = f"🔎 搜索 {esc(keyword)}"
        else:
            all_rows = s.list_marketers(sort=sort, descending=True, limit=1000)
            total = len(all_rows)
            rows = all_rows[offset:offset + per_page]
            title = f"📋 营销号列表 ({total})"

        # 排序链接
        def sort_link(col: str, label: str) -> str:
            arrow = " ↓" if sort == col else ""
            new_qs = dict(qs)
            new_qs["sort"] = col
            new_qs.pop("page", None)
            return f'<a href="/list?{urllib.parse.urlencode(new_qs)}">{label}{arrow}</a>'

        # 分页
        total_pages = max(1, (total + per_page - 1) // per_page)
        page_links = []
        if total_pages > 1:
            for p in range(max(1, page - 3), min(total_pages, page + 3) + 1):
                q = dict(qs); q["page"] = p
                cls = "current" if p == page else ""
                page_links.append(
                    f'<a href="/list?{urllib.parse.urlencode(q)}" class="{cls}">{p}</a>'
                )

        body = f"""
<h1>{title}</h1>

<form method="get" action="/list" style="margin-bottom: 14px;">
  <div class="row-flex">
    <input type="text" name="q" value="{esc(keyword)}" placeholder="搜索 UID / 昵称 / 标题片段…">
    <button type="submit">搜索</button>
    <a href="/list" class="btn secondary">清除</a>
  </div>
</form>

<div class="panel">
  {self._render_marketer_table(rows)}
  <div class="pagination">
    {''.join(page_links) if page_links else '<span class="muted">仅 1 页</span>'}
    <span class="muted">· 共 {total} 条 · 每页 {per_page}</span>
  </div>
</div>
"""
        self._send(200, render("营销号列表", body, active="list").encode("utf-8"))

    def _page_show(self, qs: dict):
        s = Storage()
        mid = qs.get("mid", "")
        r = s.get_marketer(mid)
        if not r:
            self._send(404, render("未找到", '<div class="panel empty">未找到该 UP 主</div>').encode("utf-8"))
            return
        import time as _t
        first = _t.strftime("%Y-%m-%d %H:%M:%S", _t.localtime(r.first_seen))
        last = _t.strftime("%Y-%m-%d %H:%M:%S", _t.localtime(r.last_seen))

        # 触发视频
        trigger_rows = []
        for tv in r.trigger_videos:
            sim = tv.get("similarity", 0)
            cls = sim_class(sim)
            title = esc(tv.get("title", ""))[:80]
            url = esc(tv.get("url", ""))
            trigger_rows.append(
                f'<tr><td><span class="{cls}">{sim:.2f}</span></td>'
                f'<td>{esc(tv.get("matched_query", ""))[:50]}</td>'
                f'<td class="title-cell">{title}</td>'
                f'<td><a href="{url}" target="_blank">打开</a></td></tr>'
            )

        body = f"""
<h1>👤 {esc(r.name)}</h1>

<div class="panel">
  <div class="row-flex">
    <div style="flex:2">
      <div><span class="muted">UID:</span> <code>{esc(r.mid)}</code></div>
      <div><span class="muted">空间:</span> <a href="{esc(r.space_url)}" target="_blank">{esc(r.space_url)}</a></div>
      <div><span class="muted">首次记录:</span> {first}</div>
      <div><span class="muted">最近记录:</span> {last}</div>
      <div><span class="muted">命中次数:</span> <span class="badge hot">{r.hit_count}</span></div>
      <div><span class="muted">反查次数:</span> <span class="badge">{r.reverse_count}</span></div>
    </div>
    <div style="flex:3">
      <form action="/note" method="post" id="noteForm">
        <label>备注</label>
        <textarea name="note">{esc(r.note)}</textarea>
        <input type="hidden" name="mid" value="{esc(r.mid)}">
        <button type="submit" style="margin-top:6px;">保存备注</button>
      </form>
    </div>
  </div>
</div>

<div class="panel">
  <h2>🎯 命中 BV 号（去重，{len(r.hit_bvs)} 个）</h2>
  <p class="muted">被本 UP 主使用 / 在本 UP 主身上检索出的 BV 号列表。同一个 BV 号只列一次。</p>
  <ul class="title-list">
    {"".join(f'<li><a href="https://www.bilibili.com/video/{esc(bv)}" target="_blank">{esc(bv)}</a></li>' for bv in r.hit_bvs) or '<li class="muted">无</li>'}
  </ul>
</div>

<div class="panel">
  <h2>🎬 抽样标题 ({len(r.sample_titles)})</h2>
  <ul>
    {"".join(f"<li>{esc(t)}</li>" for t in r.sample_titles) or '<li class="muted">无</li>'}
  </ul>
</div>

<div class="panel">
  <h2>🎯 触发视频 ({len(r.trigger_videos)})</h2>
  <table>
    <thead><tr><th>相似度</th><th>触发查询</th><th>标题</th><th></th></tr></thead>
    <tbody>
      {"".join(trigger_rows) or '<tr><td colspan="4" class="empty">无</td></tr>'}
    </tbody>
  </table>
</div>

<div class="panel">
  <button class="secondary" onclick="reverseByUid('{esc(r.mid)}')">🔄 以该 UID 反查同款（reverse_count +1）</button>
  <button class="secondary" onclick="delMarketer('{esc(r.mid)}')">🗑 删除该记录</button>
  <a href="/list" class="btn secondary">返回列表</a>
</div>

<script>
document.getElementById('noteForm').onsubmit = async (e) => {{
  e.preventDefault();
  const fd = new FormData(e.target);
  const r = await fetch('/note', {{ method:'POST', body: fd }});
  const j = await r.json();
  alert(j.ok ? '已保存' : '保存失败');
}};
async function delMarketer(mid) {{
  if (!confirm('确认删除 mid=' + mid + '？')) return;
  const fd = new FormData();
  fd.append('mid', mid);
  const r = await fetch('/delete', {{ method:'POST', body: fd }});
  const j = await r.json();
  if (j.ok) location.href = '/list';
  else alert('删除失败');
}}
async function reverseByUid(mid) {{
  if (!confirm('以 mid=' + mid + ' 为起点反查同款矩阵号？（reverse_count +1）')) return;
  const fd = new FormData();
  fd.append('uid', mid);
  // 沿用跑任务页面保存的参数
  try {{
    const saved = JSON.parse(localStorage.getItem('tracker_params') || '{{}}');
    fd.append('threshold', saved.threshold || '0.6');
    fd.append('max_source', '8');
    fd.append('pages', saved.pages || '1');
  }} catch(e) {{
    fd.append('threshold', '0.6');
    fd.append('max_source', '8');
    fd.append('pages', '1');
  }}
  const r = await fetch('/reverse', {{ method:'POST', body: fd }});
  const j = await r.json();
  if (j.job_id) location.href = '/job?id=' + j.job_id;
  else alert('提交失败：' + JSON.stringify(j));
}}
</script>
"""
        self._send(200, render(r.name, body).encode("utf-8"))

    def _page_run(self, qs: dict):
        body = f"""
<h1>🚀 跑任务</h1>

<div class="panel">
  <h2>📰 标题模式</h2>
  <p class="muted">输入一个标题，自动找出所有发过类似标题的 UP 主并入库。</p>
  <form id="formTitle">
    <div class="form-row">
      <label>标题</label>
      <input type="text" name="title" placeholder="例如：示例标题片段" required>
    </div>
    <div class="row-flex">
      <div>
        <label>相似度阈值 (0~1)</label>
        <input type="number" id="inp_threshold_title" name="threshold" value="0.55" step="0.05" min="0.2" max="0.95">
      </div>
      <div>
        <label>搜索页数 (每页~20 条)</label>
        <input type="number" id="inp_pages_title" name="pages" value="1" min="1" max="5">
      </div>
      <div style="flex:0">
        <label>&nbsp;</label>
        <button type="submit">开始追踪</button>
      </div>
    </div>
  </form>
</div>

<div class="panel">
  <h2>🆔 UID 模式</h2>
  <p class="muted">给一个 UP 主 UID，通过 B站搜索页拿到该 UP 主推荐的前 8 个视频，再用每个标题反查"同款矩阵号"。</p>
  <p class="muted">ℹ️ 源视频数锁死为 <b>8</b>（B站搜索页推荐上限），反查页数随上面“搜索页数”。</p>
  <form id="formUid">
    <div class="form-row">
      <label>UP 主 UID</label>
      <input type="text" name="uid" placeholder="例如：123456" required>
    </div>
    <div class="row-flex" style="margin-top: 10px;">
      <div>
        <label>相似度阈值</label>
        <input type="number" id="inp_threshold_uid" name="threshold" value="0.6" step="0.05" min="0.2" max="0.95">
      </div>
      <div style="flex:0">
        <label>&nbsp;</label>
        <button type="submit">开始追踪</button>
      </div>
    </div>
    <input type="hidden" name="max_source" value="8">
    <input type="hidden" id="inp_pages_uid" name="pages" value="1">
  </form>
</div>

<div class="panel">
  <h2>💾 保存参数</h2>
  <p class="muted">点下面的按钮，将本页（标题模式/UID模式/反查都用）的相似度阈值与搜索页数永久保存在浏览器中。首页的快速开始与列表页的“以该 UID 反查”会沿用这些参数。</p>
  <button type="button" onclick="saveParams()" class="primary">💾 保存本页参数到浏览器</button>
  <span class="muted" id="savedHint"></span>
</div>

<script>
// 加载保存的参数 → 预填表单
function loadParams() {{
  try {{
    const saved = JSON.parse(localStorage.getItem('tracker_params') || '{{}}');
    if (saved.threshold) {{
      ['inp_threshold_title','inp_threshold_uid'].forEach(id => {{
        const el = document.getElementById(id);
        if (el) el.value = saved.threshold;
      }});
    }}
    if (saved.pages) {{
      ['inp_pages_title','inp_pages_uid'].forEach(id => {{
        const el = document.getElementById(id);
        if (el) el.value = saved.pages;
      }});
    }}
    const hint = document.getElementById('savedHint');
    if (hint && (saved.threshold || saved.pages)) {{
      const ts = saved.saved_at ? new Date(saved.saved_at*1000).toLocaleString() : '';
      hint.textContent = `已加载上次的保存参数（${{ts}}）：阈值=${{saved.threshold ?? '-'}}, 页数=${{saved.pages ?? '-'}}`;
    }}
  }} catch (e) {{ console.warn('loadParams:', e); }}
}}
function saveParams() {{
  const t = document.getElementById('inp_threshold_title').value;
  const p = document.getElementById('inp_pages_title').value;
  localStorage.setItem('tracker_params', JSON.stringify({{
    threshold: t, pages: p, saved_at: Math.floor(Date.now()/1000),
  }}));
  const hint = document.getElementById('savedHint');
  hint.textContent = '✅ 已保存！首页快速开始与反查按钮会沿用。';
  setTimeout(() => loadParams(), 50);
}}
loadParams();

async function submitForm(form, url) {{
  form.onsubmit = async (e) => {{
    e.preventDefault();
    const fd = new FormData(form);
    const btn = form.querySelector('button[type=submit]');
    btn.disabled = true; btn.textContent = '提交中…';
    try {{
      const r = await fetch(url, {{ method:'POST', body: fd }});
      const j = await r.json();
      if (j.job_id) location.href = '/job?id=' + j.job_id;
      else {{ alert('提交失败'); btn.disabled = false; btn.textContent = '开始追踪'; }}
    }} catch(err) {{
      alert('提交出错：' + err); btn.disabled = false; btn.textContent = '开始追踪';
    }}
  }};
}}
submitForm(document.getElementById('formTitle'), '/run/title');
submitForm(document.getElementById('formUid'), '/run/uid');
</script>
"""
        self._send(200, render("跑任务", body, active="run").encode("utf-8"))

    def _page_logs(self, qs: dict):
        s = Storage()
        logs = s.recent_logs(50)
        runs = s.list_runs(limit=20)
        import time as _t
        rows = []
        for lg in logs:
            ts = _t.strftime("%Y-%m-%d %H:%M:%S", _t.localtime(lg["ts"]))
            q = esc(lg['query'])[:50]
            detail_obj = json.loads(lg['detail']) if lg['detail'] else []
            preview = ""
            if detail_obj and isinstance(detail_obj, list) and detail_obj:
                first = detail_obj[0]
                if isinstance(first, dict):
                    nm = first.get('video', {}).get('author') or first.get('name', '')
                    preview = f"<span class='muted'>{esc(nm)} 等 {len(detail_obj)} 条</span>"
            run_id_tag = f'<span class="muted" title="run_id"> #{esc(lg.get("run_id", "")[:8])}</span>' if lg.get('run_id') else ''
            rows.append(
                f'<tr><td class="muted">{ts}</td><td>{esc(lg["mode"])}</td>'
                f'<td>{q} {run_id_tag}</td><td>{lg["threshold"]}</td>'
                f'<td><span class="badge ok">{lg["candidates"]}</span></td>'
                f'<td>{preview}</td></tr>'
            )

        # 可撤销运行列表
        run_rows = []
        for r in runs:
            ts = _t.strftime("%Y-%m-%d %H:%M:%S", _t.localtime(r["ts"]))
            q = esc(r['query'])[:50]
            run_rows.append(
                f'<tr><td class="muted">{ts}</td><td>{esc(r["mode"])}</td>'
                f'<td>{q}</td><td><span class="badge ok">{r["candidates"]}</span></td>'
                f'<td><code class="muted">{esc(r["run_id"][:10])}…</code></td>'
                f'<td><button class="secondary" onclick="undoRun(\'{esc(r["run_id"])}\')">🗑 撤回</button></td></tr>'
            )

        body = f"""
<h1>🕓 搜索日志 (最近 50 条)</h1>
<div class="panel">
  <h2>🔄 可撤回的运行（防止误操作）</h2>
  <p class="muted">点击“撤回”会从所有营销号中移除本次 run_id 贡献的 hit_bvs / trigger_videos，并重新计算 hit_count。安全用于清理被污染的标题。</p>
  <table>
    <thead><tr><th>时间</th><th>模式</th><th>查询</th><th>命中</th><th>run_id</th><th>操作</th></tr></thead>
    <tbody>{"".join(run_rows) or '<tr><td colspan="6" class="empty">暂无</td></tr>'}</tbody>
  </table>
</div>

<div class="panel">
  <h2>📜 详细日志</h2>
  <table>
    <thead><tr><th>时间</th><th>模式</th><th>查询</th><th>阈值</th><th>命中</th><th>样例</th></tr></thead>
    <tbody>{"".join(rows) or '<tr><td colspan="6" class="empty">暂无</td></tr>'}</tbody>
  </table>
</div>
<p><a href="/export/logs.json" class="btn secondary">下载完整 JSON</a></p>

<script>
async function undoRun(runId){{
  if (!confirm('确认撤回 run_id=' + runId.slice(0, 10) + '… ?\\n这会从所有营销号里移除该次任务贡献的 BV 与 hit_count。')) return;
  const fd = new FormData();
  fd.append('run_id', runId);
  const r = await fetch('/undo', {{ method:'POST', body: fd }});
  const j = await r.json();
  if (j.ok) {{
    alert('已撤回：\\n' + JSON.stringify(j, null, 2));
    location.reload();
  }} else {{
    alert('撤回失败：' + (j.error || JSON.stringify(j)));
  }}
}}
</script>
"""
        self._send(200, render("搜索日志", body, active="logs").encode("utf-8"))

    def _page_stats(self):
        s = Storage()
        st = s.stats()
        body = f"""
<h1>📊 统计</h1>
<div class="stats">
  <div class="stat"><div class="num">{st['marketers']}</div><div class="lbl">营销号总数</div></div>
  <div class="stat"><div class="num">{st['total_hits']}</div><div class="lbl">累计命中次数</div></div>
  <div class="stat"><div class="num">{st['cached_videos']}</div><div class="lbl">缓存视频</div></div>
  <div class="stat"><div class="num">{st['search_logs']}</div><div class="lbl">搜索日志</div></div>
</div>

<div class="panel" style="margin-top:20px;">
  <h2>📤 数据导出</h2>
  <p>
    <a href="/export/csv" class="btn">导出全部为 CSV</a>
    <a href="/export/json" class="btn">导出全部为 JSON</a>
    <a href="/export/logs.json" class="btn secondary">导出搜索日志 JSON</a>
  </p>
  <p class="muted">CSV 包含 UTF-8 BOM，Excel 可直接打开。</p>
</div>

<div class="panel">
  <h2>🛠 维护</h2>
  <p class="muted">数据库位置：<code>{esc(str(Path(_HERE) / "marketer.db"))}</code></p>
  <p><a href="/list" class="btn secondary">查看营销号列表</a> · <a href="/run" class="btn secondary">跑任务</a></p>
</div>
"""
        self._send(200, render("统计", body, active="stats").encode("utf-8"))

    # ============== 图谱页面 ==============
    def _page_graph(self, qs: dict):
        """营销号图谱：节点=营销号，边=共同 BV 数，节点大小=hit_count。"""
        min_w = max(1, int(qs.get("min_weight", "1")))
        max_n = max(10, min(300, int(qs.get("max_nodes", "80"))))
        body = f"""
<h1>🕸 营销号关系图谱</h1>
<div class="panel">
  <p class="muted">节点 = 营销号（大小 ∝ hit_count，被命中次数越多节点越大）；边 = 两营销号之间 hit_bvs 交集大小（共同 BV 越多说明两账号相关性越强）。</p>
  <div class="row-flex" style="margin-bottom:10px;">
    <div>
      <label>最小边权重（≥多少个共同 BV 才连边）</label>
      <input type="number" id="minWeight" value="{min_w}" min="1" max="20" style="width:80px">
    </div>
    <div>
      <label>最多显示节点数</label>
      <input type="number" id="maxNodes" value="{max_n}" min="10" max="300" style="width:80px">
    </div>
    <div>
      <label>&nbsp;</label>
      <button onclick="reloadGraph()">重载</button>
    </div>
    <div style="flex:0; align-self:flex-end; margin-bottom:6px;">
      <span id="stats" class="muted"></span>
    </div>
  </div>
  <canvas id="graph" width="1600" height="900" style="width:100%; max-width:1600px; height:80vh; border:1px solid #2a2f3a; background:#0e1116; border-radius:8px; cursor:grab;"></canvas>
  <p class="muted" style="margin-top:8px;">
    💡 <b>鼠标拖拽</b>节点可手动布局；<b>滚轮</b>缩放；<b>点击节点</b>跳转到该营销号详情页。<br>
    未入库或 hit_bvs 为空的营销号（老数据）不参与连边，但节点仍会显示。
  </p>
</div>

<script>
const canvas = document.getElementById('graph');
const ctx = canvas.getContext('2d');
let W = canvas.width, H = canvas.height;
let nodes = [], edges = [], adj = {{}};   // 邻接表：nodeId -> [edgeIdx, ...]
let pos = [], vel = [];                    // 位置 / 速度
let dragging = null, dragOffset = {{x:0, y:0}};
let scale = 1, offsetX = 0, offsetY = 0;
let hoverNode = null;

function resize() {{
  const rect = canvas.getBoundingClientRect();
  // devicePixelRatio 锐化
  const dpr = window.devicePixelRatio || 1;
  W = rect.width; H = rect.height;
  canvas.width = W * dpr; canvas.height = H * dpr;
  canvas.style.width = W + 'px'; canvas.style.height = H + 'px';
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
}}
window.addEventListener('resize', resize);
resize();

async function reloadGraph() {{
  const minW = document.getElementById('minWeight').value || 1;
  const maxN = document.getElementById('maxNodes').value || 80;
  const r = await fetch(`/api/graph?min_weight=${{minW}}&max_nodes=${{maxN}}`);
  const j = await r.json();
  nodes = j.nodes; edges = j.edges;
  document.getElementById('stats').textContent =
    `节点 ${{nodes.length}} 个，边 ${{edges.length}} 条（阈值≥${{minW}}）`;
  // 初始位置：环形 + 抖动
  pos = []; vel = [];
  const cx = W / 2, cy = H / 2;
  const R = Math.min(W, H) * 0.35;
  nodes.forEach((n, i) => {{
    const ang = (i / Math.max(1, nodes.length)) * Math.PI * 2;
    pos.push({{
      x: cx + R * Math.cos(ang) + (Math.random() - 0.5) * 40,
      y: cy + R * Math.sin(ang) + (Math.random() - 0.5) * 40,
    }});
    vel.push({{x: 0, y: 0}});
  }});
  // 邻接表
  adj = {{}};
  edges.forEach((e, i) => {{
    (adj[e.source] = adj[e.source] || []).push(i);
    (adj[e.target] = adj[e.target] || []).push(i);
  }});
  scale = 1; offsetX = 0; offsetY = 0;
  tick();
}}

// 简易 force-directed: 排斥 + 弹簧
function tick() {{
  const cx = W / 2, cy = H / 2;
  const k = 0.04;            // 弹簧系数
  const rep = 1200;          // 排斥常数
  const damping = 0.85;
  // 重心力
  for (let i = 0; i < nodes.length; i++) {{
    const dx = cx - pos[i].x, dy = cy - pos[i].y;
    vel[i].x += dx * 0.0008;
    vel[i].y += dy * 0.0008;
  }}
  // 排斥
  for (let i = 0; i < nodes.length; i++) {{
    for (let j = i + 1; j < nodes.length; j++) {{
      const dx = pos[i].x - pos[j].x;
      const dy = pos[i].y - pos[j].y;
      let d2 = dx*dx + dy*dy + 0.01;
      if (d2 > 40000) continue;  // 远距离不排斥
      const f = rep / d2;
      const d = Math.sqrt(d2);
      vel[i].x += (dx/d) * f * 0.02;
      vel[i].y += (dy/d) * f * 0.02;
      vel[j].x -= (dx/d) * f * 0.02;
      vel[j].y -= (dy/d) * f * 0.02;
    }}
  }}
  // 弹簧
  edges.forEach((e) => {{
    const a = nodes.findIndex(n => n.id === e.source);
    const b = nodes.findIndex(n => n.id === e.target);
    if (a < 0 || b < 0) return;
    const dx = pos[b].x - pos[a].x;
    const dy = pos[b].y - pos[a].y;
    const d = Math.sqrt(dx*dx + dy*dy) + 0.01;
    const ideal = 60 + e.weight * 18;
    const f = (d - ideal) * k;
    vel[a].x += (dx/d) * f;
    vel[a].y += (dy/d) * f;
    vel[b].x -= (dx/d) * f;
    vel[b].y -= (dy/d) * f;
  }});
  // 积分
  for (let i = 0; i < nodes.length; i++) {{
    if (dragging === i) continue;
    pos[i].x += vel[i].x;
    pos[i].y += vel[i].y;
    vel[i].x *= damping;
    vel[i].y *= damping;
    // 边界
    pos[i].x = Math.max(20, Math.min(W - 20, pos[i].x));
    pos[i].y = Math.max(20, Math.min(H - 20, pos[i].y));
  }}
  draw();
  requestAnimationFrame(tick);
}}

function nodeRadius(n) {{
  // 节点半径 12 ~ 36，与 hit_count 对数映射
  return Math.min(36, 12 + Math.log2(1 + n.weight) * 4);
}}

function draw() {{
  ctx.clearRect(0, 0, W, H);
  // 边：最细但清晰可见（0.7px 柔和颜色 + 0.2px 亮蓝叠加）
  edges.forEach((e) => {{
    const a = nodes.findIndex(n => n.id === e.source);
    const b = nodes.findIndex(n => n.id === e.target);
    if (a < 0 || b < 0) return;
    const x1 = pos[a].x, y1 = pos[a].y;
    const x2 = pos[b].x, y2 = pos[b].y;
    // 底层柔和细线
    ctx.strokeStyle = `rgba(120, 200, 255, ${{Math.min(0.6, 0.15 + e.weight * 0.08)}})`;
    ctx.lineWidth = 0.7;
    ctx.beginPath();
    ctx.moveTo(x1, y1); ctx.lineTo(x2, y2);
    ctx.stroke();
    // 叠加亮蓝细线（让颜色在不同背景下都能看见）
    ctx.strokeStyle = `rgba(160, 220, 255, ${{Math.min(0.8, 0.25 + e.weight * 0.1)}})`;
    ctx.lineWidth = 0.5;
    ctx.beginPath();
    ctx.moveTo(x1, y1); ctx.lineTo(x2, y2);
    ctx.stroke();
    // 边权重
    const mx = (x1 + x2) / 2, my = (y1 + y2) / 2;
    // 文字加背景框使权重可读
    const wText = '×' + e.weight;
    ctx.font = '11px sans-serif';
    const tw = ctx.measureText(wText).width + 8;
    ctx.fillStyle = 'rgba(0,0,0,0.55)';
    ctx.fillRect(mx - tw/2, my - 12, tw, 16);
    ctx.fillStyle = '#9be0ff';
    ctx.textAlign = 'center';
    ctx.fillText(wText, mx, my - 1);
  }});
  // 节点：只显示昵称（不画圆圈）
  nodes.forEach((n, i) => {{
    const isHover = (hoverNode === i);
    const fontSize = isHover ? 15 : 13;
    let label = n.name || n.id;
    if (label.length > 14) label = label.slice(0, 13) + '…';
    // 昵称颜色（hover / 反查过 / 普通）
    let color;
    if (isHover) color = '#ffcc66';
    else if (n.reverse_count > 0) color = '#9bf0bb';
    else color = '#c8e4ff';
    // 节点下画一个非常淡的圆点表示位置（hover 时才显现）
    if (isHover) {{
      ctx.beginPath();
      ctx.arc(pos[i].x, pos[i].y, 4, 0, Math.PI * 2);
      ctx.fillStyle = 'rgba(255, 204, 102, 0.9)';
      ctx.fill();
    }}
    // 昵称主体
    ctx.font = (isHover ? 'bold ' : '') + fontSize + 'px sans-serif';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    // 加文字描边使深色背景下也能看清
    ctx.lineWidth = 3;
    ctx.strokeStyle = 'rgba(14, 17, 22, 0.95)';
    ctx.strokeText(label, pos[i].x, pos[i].y);
    ctx.fillStyle = color;
    ctx.fillText(label, pos[i].x, pos[i].y);
    // hit_count 标识：颜色较暗，较小
    ctx.font = '10px sans-serif';
    ctx.lineWidth = 2;
    ctx.strokeStyle = 'rgba(14, 17, 22, 0.9)';
    const sub = `×${{n.weight}}`;
    ctx.strokeText(sub, pos[i].x, pos[i].y + 12);
    ctx.fillStyle = 'rgba(200, 220, 255, 0.6)';
    ctx.fillText(sub, pos[i].x, pos[i].y + 12);
  }});
}}

// 鼠标事件
function nodeAt(x, y) {{
  // 文字节点：水平接一个文字宽度的盒子，上下各 10px
  ctx.font = '13px sans-serif';
  for (let i = nodes.length - 1; i >= 0; i--) {{
    const label = nodes[i].name || nodes[i].id;
    const tw = ctx.measureText(label.length > 14 ? label.slice(0,13)+'…' : label).width;
    const halfW = tw / 2 + 4;
    const halfH = 12;
    if (x >= pos[i].x - halfW && x <= pos[i].x + halfW &&
        y >= pos[i].y - halfH && y <= pos[i].y + halfH + 12) {{
      return i;
    }}
  }}
  return -1;
}}
canvas.addEventListener('mousedown', (e) => {{
  const rect = canvas.getBoundingClientRect();
  const x = e.clientX - rect.left, y = e.clientY - rect.top;
  const i = nodeAt(x, y);
  if (i >= 0) {{
    dragging = i;
    dragOffset.x = pos[i].x - x; dragOffset.y = pos[i].y - y;
    vel[i].x = vel[i].y = 0;
  }}
}});
canvas.addEventListener('mousemove', (e) => {{
  const rect = canvas.getBoundingClientRect();
  const x = e.clientX - rect.left, y = e.clientY - rect.top;
  if (dragging !== null) {{
    pos[dragging].x = x + dragOffset.x;
    pos[dragging].y = y + dragOffset.y;
  }} else {{
    const i = nodeAt(x, y);
    if (i !== hoverNode) {{
      hoverNode = i;
      canvas.style.cursor = i >= 0 ? 'pointer' : 'grab';
      draw();
    }}
  }}
}});
canvas.addEventListener('mouseup', (e) => {{
  if (dragging !== null) {{
    const rect = canvas.getBoundingClientRect();
    const x = e.clientX - rect.left, y = e.clientY - rect.top;
    const i = nodeAt(x, y);
    // 如果没拖动（位移 < 5px）则视为点击
    const dx = pos[dragging].x - (x + dragOffset.x);
    const dy = pos[dragging].y - (y + dragOffset.y);
    if (Math.sqrt(dx*dx + dy*dy) < 5 && i === dragging) {{
      location.href = '/show?mid=' + nodes[dragging].id;
    }}
    dragging = null;
  }}
}});
canvas.addEventListener('mouseleave', () => {{ dragging = null; hoverNode = null; canvas.style.cursor = 'grab'; draw(); }});
canvas.addEventListener('wheel', (e) => {{
  e.preventDefault();
  // 简单缩放：以鼠标为中心
  const rect = canvas.getBoundingClientRect();
  const mx = e.clientX - rect.left, my = e.clientY - rect.top;
  const oldScale = scale;
  scale *= (e.deltaY < 0 ? 1.1 : 0.9);
  scale = Math.max(0.3, Math.min(3, scale));
  offsetX = mx - (mx - offsetX) * (scale / oldScale);
  offsetY = my - (my - offsetY) * (scale / oldScale);
}});

reloadGraph();
</script>
"""
        self._send(200, render("图谱", body, active="graph").encode("utf-8"))

    def _api_graph(self, qs: dict):
        """返回图谱 JSON。"""
        s = Storage()
        min_w = max(1, int(qs.get("min_weight", "1")))
        max_n = max(10, min(300, int(qs.get("max_nodes", "80"))))
        data = s.compute_graph(min_edge_weight=min_w, max_nodes=max_n)
        return self._json(200, data)

    def _page_job(self, qs: dict):
        jid = qs.get("id", "")
        job = JOBS.get(jid)
        if not job:
            self._send(404, render("Job not found",
                                    '<div class="panel empty">任务不存在</div>').encode("utf-8"))
            return
        result = job.get("result") or {}
        progress = job.get("progress", {})
        cands = result.get("candidates", [])
        cands_html = ""
        if cands:
            cand_rows = []
            seen = set()
            for c in cands:
                if c["mid"] in seen:
                    continue
                seen.add(c["mid"])
                sim = c.get("similarity", 0)
                cand_rows.append(
                    f'<tr><td><span class="{sim_class(sim)}">{sim:.2f}</span></td>'
                    f'<td><a href="/show?mid={esc(c["mid"])}">{esc(c["name"])}</a></td>'
                    f'<td class="muted">{esc(c["mid"])}</td>'
                    f'<td class="title-cell">{esc(c["title"])[:80]}</td>'
                    f'<td><a href="{esc(c["url"])}" target="_blank">↗</a></td>'
                    f'<td><a href="{esc(c["space_url"])}" target="_blank">空间</a></td></tr>'
                )
            cands_html = f"""
<h3>🎯 命中候选 ({len(seen)} 个不同 UP 主)</h3>
<table>
  <thead><tr><th>相似度</th><th>UP 主</th><th>UID</th><th>标题</th><th></th><th></th></tr></thead>
  <tbody>{"".join(cand_rows)}</tbody>
</table>
"""
        elif job["status"] == "running":
            cands_html = '<div class="empty">⏳ 任务进行中，命中结果会在完成后显示…</div>'
        elif job["status"] == "error":
            cands_html = '<div class="empty">❌ 任务失败，未生成命中结果</div>'
        else:
            cands_html = '<div class="empty">暂无候选（可能阈值过高或源视频无重复）</div>'

        # UID 模式下额外显示源视频列表（证明任务跑了搜索）
        src_html = ""
        src_videos = result.get("source_videos", [])
        if src_videos:
            src_rows = []
            for v in src_videos:
                src_rows.append(
                    f'<tr><td class="muted">{esc(v["avid"])}</td>'
                    f'<td class="title-cell">{esc(v["title"])[:80]}</td></tr>'
                )
            src_html = f"""
<div class="panel">
  <h3>🎬 拉取的源视频 ({len(src_videos)})</h3>
  <p class="muted">UID 模式：用每个源视频标题反查相似标题，找到发布同一选题的其他 UP 主。</p>
  <table>
    <thead><tr><th>BV 号</th><th>标题</th></tr></thead>
    <tbody>{"".join(src_rows)}</tbody>
  </table>
</div>
"""

        status_badge = {
            "running": '<span class="badge warm">运行中</span>',
            "done": '<span class="badge ok">已完成</span>',
            "error": '<span class="badge hot">出错</span>',
        }.get(job["status"], job["status"])

        # 进度条 HTML
        pct = 0
        cur = progress.get("current", 0)
        tot = progress.get("total", 0)
        if tot and tot > 0:
            pct = int(min(100, cur * 100 / tot))
        elif progress.get("stage") == "done":
            pct = 100
        elif progress.get("stage") == "error":
            pct = 0
        stage_label = {
            "init": "初始化", "fetching": "拉取源", "searching": "搜索中",
            "matching": "匹配中", "saving": "保存中", "done": "完成", "error": "错误",
        }.get(progress.get("stage", ""), progress.get("stage", ""))

        progress_html = f'''
<div id="progressBox" class="panel">
  <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
    <div><strong>📍 {esc(stage_label)}</strong> <span class="muted">· {esc(progress.get("message", ""))}</span></div>
    <div class="muted" id="progressPct">{pct}%</div>
  </div>
  <div style="background:#0a0c12; border:1px solid var(--border); border-radius:6px; height:18px; overflow:hidden;">
    <div id="progressBar" style="background:linear-gradient(90deg, var(--accent), var(--accent2));
      height:100%; width:{pct}%; transition: width 0.3s;"></div>
  </div>
  <div class="muted" style="margin-top:6px; font-size:12px;" id="progressDetail">
    {cur}/{tot}
  </div>
</div>
'''

        import time as _t
        started = _t.strftime("%Y-%m-%d %H:%M:%S", _t.localtime(job["started_at"]))
        finished = ""
        if job["finished_at"]:
            finished = _t.strftime("%Y-%m-%d %H:%M:%S", _t.localtime(job["finished_at"]))
            elapsed = int(job["finished_at"] - job["started_at"])
            finished += f' <span class="muted">(用时 {elapsed}s)</span>'

        err_html = ""
        if job.get("error"):
            err_html = f'<div class="flash err"><pre>{esc(job["error"])}</pre></div>'

        body = f"""
<h1>📡 任务 #{esc(jid)} {status_badge}</h1>

<div class="panel">
  <div class="row-flex">
    <div><span class="muted">类型:</span> {esc(result.get("mode", job["kind"]))}</div>
    <div><span class="muted">查询:</span> {esc(result.get("query", job["payload"]))}</div>
    <div><span class="muted">阈值:</span> {esc(result.get("threshold", "-"))}</div>
    <div><span class="muted">开始:</span> {started}</div>
    <div><span class="muted">结束:</span> {finished}</div>
    <div><span class="muted">保存:</span> {result.get("saved_marketers_count", 0)} 条</div>
  </div>
  {"".join(f'<div class="muted">ℹ️ {esc(n)}</div>' for n in result.get("notes", []))}
</div>

{progress_html}

{err_html}

{src_html}

<div class="panel">
  {cands_html}
</div>

<div class="panel">
  <a href="/list" class="btn secondary">查看完整列表</a>
  <a href="/run" class="btn secondary">再跑一个</a>
</div>

<script>
  const STATUS = "{job['status']}";
  const JID = "{jid}";
  const STAGE_LABELS = {{
    'init': '初始化', 'fetching': '拉取源', 'searching': '搜索中',
    'matching': '匹配中', 'saving': '保存中', 'done': '完成', 'error': '错误'
  }};

  function renderProgress(p) {{
    const cur = p.current || 0;
    const tot = p.total || 0;
    const stage = p.stage || '';
    const msg = p.message || '';
    let pct;
    if (tot > 0) pct = Math.min(100, Math.floor((cur / tot) * 100));
    else if (stage === 'done') pct = 100;
    else if (stage === 'error') pct = 0;
    else pct = 5;  // 未知进度
    const bar = document.getElementById('progressBar');
    const pctEl = document.getElementById('progressPct');
    const detail = document.getElementById('progressDetail');
    const header = document.getElementById('progressHeader');
    if (bar) bar.style.width = pct + '%';
    if (pctEl) pctEl.textContent = pct + '%';
    if (detail) detail.textContent = tot > 0 ? (cur + '/' + tot) : (msg || '初始化中…');
    if (header) {{
      const label = STAGE_LABELS[stage] || stage || '运行中';
      header.innerHTML = '<strong>📍 ' + label + '</strong> <span class="muted">· ' + msg + '</span>';
    }}
  }}

  if (STATUS === 'running') {{
    let stop = false;
    const tick = async () => {{
      if (stop) return;
      try {{
        const r = await fetch('/api/progress?id=' + JID, {{ cache: 'no-store' }});
        if (!r.ok) throw new Error('HTTP ' + r.status);
        const j = await r.json();
        renderProgress(j.progress || {{}});
        if (j.status === 'done' || j.status === 'error') {{
          stop = true;
          setTimeout(() => location.reload(), 800);
          return;
        }}
      }} catch(e) {{
        console.error('progress poll failed:', e);
      }}
      setTimeout(tick, 500);  // 0.5s 轮询 更及时
    }};
    tick();
  }} else if (STATUS === 'error') {{
    // error 状态：进度条显示 0% + 错误 message
    renderProgress({{ stage: 'error', current: 0, total: 0, message: '出错，请看上方错误详情' }});
  }}
</script>
"""
        self._send(200, render(f"任务 {jid}", body).encode("utf-8"))

    # ---- 导出 ----
    def _export_file(self, fmt: str):
        s = Storage()
        rows = s.list_marketers(sort="hit_count", descending=True, limit=10_000)
        if fmt == "csv":
            body = export_csv(rows).encode("utf-8")
            ct = "text/csv; charset=utf-8"
            filename = f"marketers_{int(time.time())}.csv"
        else:
            body = export_json(rows).encode("utf-8")
            ct = "application/json; charset=utf-8"
            filename = f"marketers_{int(time.time())}.json"
        self._send(200, body, ct, {
            "Content-Disposition": f'attachment; filename="{filename}"'
        })


# ============== 启动 ==============

def run(host: str = "0.0.0.0", port: int = 8765):
    addr = (host, port)
    httpd = ThreadingHTTPServer(addr, Handler)
    print(f"🌐 Web 服务已启动: http://{host}:{port}")
    print(f"   按 Ctrl+C 停止")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n👋 停止服务")
        httpd.shutdown()


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", "-p", type=int, default=8765)
    args = p.parse_args()
    run(args.host, args.port)