"""
导出模块：CSV / JSON
- CLI: python cli.py export csv/json [--out path]
- Web: GET /export?format=csv|json
"""
from __future__ import annotations

import csv
import io
import json
import os
import sys
import time
from pathlib import Path
from typing import Iterable, Optional

# 强制把当前文件所在目录加进 sys.path（不依赖 __file__，兼容所有环境）
def _add_self_to_path():
    # 策略 1: 用 __file__
    try:
        p = os.path.dirname(os.path.abspath(__file__))
        if p and p not in sys.path:
            sys.path.insert(0, p)
            return
    except Exception:
        pass
    # 策略 2: 用 cwd（Windows 双击运行时 cwd 就是脚本所在目录）
    try:
        p = os.getcwd()
        if p not in sys.path:
            sys.path.insert(0, p)
    except Exception:
        pass

_add_self_to_path()

from storage import Storage, MarketerRow


CSV_FIELDS = [
    "mid", "name", "space_url",
    "first_seen", "last_seen", "hit_count",
    "note",
    "first_seen_iso", "last_seen_iso",
    "sample_titles", "trigger_count",
]


def _to_iso(ts: int) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
    except Exception:
        return ""


def marketer_to_csv_row(r: MarketerRow) -> dict:
    return {
        "mid": r.mid,
        "name": r.name,
        "space_url": r.space_url,
        "first_seen": r.first_seen,
        "last_seen": r.last_seen,
        "hit_count": r.hit_count,
        "note": r.note or "",
        "first_seen_iso": _to_iso(r.first_seen),
        "last_seen_iso": _to_iso(r.last_seen),
        "sample_titles": " | ".join(r.sample_titles),
        "trigger_count": len(r.trigger_videos),
    }


def marketer_to_json_obj(r: MarketerRow) -> dict:
    return {
        "mid": r.mid,
        "name": r.name,
        "space_url": r.space_url,
        "first_seen": r.first_seen,
        "last_seen": r.last_seen,
        "first_seen_iso": _to_iso(r.first_seen),
        "last_seen_iso": _to_iso(r.last_seen),
        "hit_count": r.hit_count,
        "note": r.note or "",
        "sample_titles": r.sample_titles,
        "trigger_videos": r.trigger_videos,
    }


def export_csv(rows: Iterable[MarketerRow]) -> str:
    """导出为 CSV 字符串"""
    buf = io.StringIO()
    # 加 BOM 让 Excel 直接识别 UTF-8
    buf.write("\ufeff")
    writer = csv.DictWriter(buf, fieldnames=CSV_FIELDS, extrasaction="ignore")
    writer.writeheader()
    for r in rows:
        writer.writerow(marketer_to_csv_row(r))
    return buf.getvalue()


def export_json(rows: Iterable[MarketerRow], pretty: bool = True) -> str:
    """导出为 JSON 字符串"""
    objs = [marketer_to_json_obj(r) for r in rows]
    if pretty:
        return json.dumps(objs, ensure_ascii=False, indent=2)
    return json.dumps(objs, ensure_ascii=False)


def save_export(rows: Iterable[MarketerRow], out_path: str | Path,
                fmt: Optional[str] = None) -> Path:
    """导出到文件，fmt 自动从后缀推断。返回写入的文件路径。"""
    out_path = Path(out_path)
    rows = list(rows)
    if fmt is None:
        fmt = out_path.suffix.lstrip(".").lower() or "json"
    if fmt == "csv":
        text = export_csv(rows)
    elif fmt == "json":
        text = export_json(rows)
    else:
        raise ValueError(f"unsupported format: {fmt}")
    out_path.write_text(text, encoding="utf-8")
    return out_path


def export_logs_json(s: Storage, limit: int = 100) -> str:
    """导出最近 N 条搜索日志"""
    logs = s.recent_logs(limit)
    return json.dumps(logs, ensure_ascii=False, indent=2)


def export_videos_json(s: Storage) -> str:
    """导出缓存的视频索引"""
    cur = s._conn.execute("SELECT * FROM video_index ORDER BY fetched_at DESC")
    rows = [dict(r) for r in cur.fetchall()]
    return json.dumps(rows, ensure_ascii=False, indent=2)