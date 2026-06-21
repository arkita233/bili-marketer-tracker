"""
本地存储层：SQLite，记录"营销号候选"信息 + 触发来源视频。
设计要点：
- 同一 UP 主 (mid) 只存一行（聚合所有触发事件 + 计数）
- 触发事件保留完整痕迹，方便回溯
- 用 JSON 字段存标题集合，避免频繁建表
"""
from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional


DB_PATH_DEFAULT = Path(__file__).parent / "marketer.db"


SCHEMA = """
CREATE TABLE IF NOT EXISTS marketers (
    mid           TEXT PRIMARY KEY,          -- B站 UID (字符串存，防精度丢失)
    name          TEXT NOT NULL,            -- 当前用户名
    space_url     TEXT NOT NULL,            -- 空间链接
    first_seen    INTEGER NOT NULL,         -- 首次记录时间戳
    last_seen     INTEGER NOT NULL,         -- 最近一次出现时间戳
    hit_count     INTEGER NOT NULL DEFAULT 1, -- 被命中的次数
    sample_titles TEXT NOT NULL DEFAULT '[]', -- JSON list[str]，抽样保存的标题
    trigger_videos TEXT NOT NULL DEFAULT '[]', -- JSON list[dict]，触发它的来源视频
    hit_bvs       TEXT NOT NULL DEFAULT '[]', -- JSON list[str]，命中它的 BV 号（去重）
    reverse_count INTEGER NOT NULL DEFAULT 0, -- 被“以此 UID 反查”调用的次数
    note          TEXT DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_marketers_last_seen ON marketers(last_seen DESC);
CREATE INDEX IF NOT EXISTS idx_marketers_hit_count ON marketers(hit_count DESC);

CREATE TABLE IF NOT EXISTS search_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT NOT NULL DEFAULT '',   -- 本次任务的唯一 ID（撤回时用）
    ts          INTEGER NOT NULL,
    mode        TEXT NOT NULL,              -- 'title' | 'uid' | 'reverse'
    query       TEXT NOT NULL,              -- 原始输入
    threshold   REAL NOT NULL,
    candidates  INTEGER NOT NULL,           -- 命中候选数
    detail      TEXT NOT NULL DEFAULT '[]', -- JSON，本次匹配详情
    reverse_count INTEGER NOT NULL DEFAULT 0 -- 记录“以此 UID 反查”的次数（仅 reverse 模式填充）
);

CREATE INDEX IF NOT EXISTS idx_search_log_run_id ON search_log(run_id);

CREATE TABLE IF NOT EXISTS marketer_bv_runs (
    mid       TEXT NOT NULL,
    bv        TEXT NOT NULL,
    run_id    TEXT NOT NULL,
    PRIMARY KEY (mid, bv, run_id)
);

CREATE INDEX IF NOT EXISTS idx_bvr_run ON marketer_bv_runs(run_id);

CREATE TABLE IF NOT EXISTS video_index (
    avid        TEXT PRIMARY KEY,           -- 视频 av id
    title       TEXT NOT NULL,
    mid         TEXT NOT NULL,
    author      TEXT NOT NULL,
    url         TEXT NOT NULL,
    duration    TEXT,
    play        INTEGER,
    pubdate     INTEGER,
    fetched_at  INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_video_mid ON video_index(mid);
CREATE INDEX IF NOT EXISTS idx_video_title ON video_index(title);
"""


@dataclass
class VideoHit:
    avid: str
    title: str
    mid: str
    author: str
    url: str
    duration: str = ""
    play: Optional[int] = None
    pubdate: Optional[int] = None


@dataclass
class MarketerRow:
    mid: str
    name: str
    space_url: str
    first_seen: int
    last_seen: int
    hit_count: int
    sample_titles: list = field(default_factory=list)
    trigger_videos: list = field(default_factory=list)
    note: str = ""
    hit_bvs: list = field(default_factory=list)            # 命中该营销号的 BV 列表（去重）
    reverse_count: int = 0                                 # 被“以此 UID 反查”调用过几次


class Storage:
    # 轻量迁移：为已存在的库补上新列。
    _ALTERS = [
        "ALTER TABLE marketers ADD COLUMN hit_bvs TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE marketers ADD COLUMN reverse_count INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE search_log ADD COLUMN reverse_count INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE search_log ADD COLUMN run_id TEXT NOT NULL DEFAULT ''",
    ]

    def __init__(self, db_path: Path | str = DB_PATH_DEFAULT):
        # DB 文件缺失时自动创建空 db（满足需求 #2）
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        # 对旧库补列
        for sql in self._ALTERS:
            try:
                self._conn.execute(sql)
            except sqlite3.OperationalError:
                # 列已存在则跳过
                pass
        self._conn.commit()
        # 老库迁移：重算 hit_count = len(hit_bvs)（需求 #4 确认后的计数口径变更）
        self._recompute_hit_counts()

    def _recompute_hit_counts(self):
        """一次性的迁移：
        1) trigger_videos 按 avid 去重（同 BV 不重复）
        2) hit_count = len(hit_bvs)
        """
        cur = self._conn.execute("SELECT mid, hit_count, hit_bvs, trigger_videos FROM marketers")
        updates_count = []
        updates_tv = []
        for row in cur.fetchall():
            try:
                bvs = json.loads(row["hit_bvs"]) if row["hit_bvs"] else []
            except Exception:
                bvs = []
            try:
                tvs = json.loads(row["trigger_videos"]) if row["trigger_videos"] else []
            except Exception:
                tvs = []
            # 按 avid 去重 trigger_videos
            seen: set[str] = set()
            deduped = []
            for tv in tvs:
                av = (tv or {}).get("avid") or ""
                if av and av not in seen:
                    seen.add(av)
                    deduped.append(tv)
            if len(deduped) != len(tvs):
                updates_tv.append((json.dumps(deduped, ensure_ascii=False), row["mid"]))
            new_count = len(bvs)
            if row["hit_count"] != new_count:
                updates_count.append((new_count, row["mid"]))
        if updates_tv:
            self._conn.executemany(
                "UPDATE marketers SET trigger_videos = ? WHERE mid = ?", updates_tv
            )
        if updates_count:
            self._conn.executemany(
                "UPDATE marketers SET hit_count = ? WHERE mid = ?", updates_count
            )
        if updates_tv or updates_count:
            self._conn.commit()

    def close(self):
        try:
            self._conn.close()
        except Exception:
            pass

    # ---------- marketer 操作 ----------
    def upsert_marketer_hit(
        self,
        mid: str,
        name: str,
        space_url: str,
        trigger_video: dict,
        sample_title: Optional[str] = None,
        run_id: str = "",
    ) -> MarketerRow:
        """记录一次命中。如果是新 UP 主则插入，否则更新计数与时间。

        计数规则（需求 #4 最终确认版）：
        - hit_bvs：唯一 BV 号集合。只记“匹配到的目标视频 BV”（avid），“源 BV”（bv）仅保留在 trigger_videos 里。
        - trigger_video 字典会注入 run_id（如果提供了），便于以后撤销
        """
        # 注入 run_id
        if run_id and "run_id" not in trigger_video:
            trigger_video = dict(trigger_video)
            trigger_video["run_id"] = run_id

        now = int(time.time())
        cur = self._conn.execute("SELECT * FROM marketers WHERE mid = ?", (mid,))
        row = cur.fetchone()
        # 本次要记录的“匹配到的目标 BV”（仅 avid 字段，不回退到 bv）
        new_avid = trigger_video.get("avid")

        if row is None:
            sample_titles = []
            if sample_title:
                sample_titles.append(sample_title)
            trigger_videos = [trigger_video]
            hit_bvs: list[str] = []
            if new_avid and new_avid not in hit_bvs:
                hit_bvs.append(new_avid)
            self._conn.execute(
                """
                INSERT INTO marketers
                    (mid, name, space_url, first_seen, last_seen, hit_count,
                     sample_titles, trigger_videos, hit_bvs)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    mid, name, space_url, now, now,
                    len(hit_bvs),                                  # hit_count = BV 去重大小
                    json.dumps(sample_titles, ensure_ascii=False),
                    json.dumps(trigger_videos, ensure_ascii=False),
                    json.dumps(hit_bvs, ensure_ascii=False),
                ),
            )
        else:
            sample_titles = json.loads(row["sample_titles"])
            trigger_videos = json.loads(row["trigger_videos"])
            hit_bvs = json.loads(row["hit_bvs"]) if row["hit_bvs"] else []
            if sample_title and sample_title not in sample_titles:
                sample_titles.append(sample_title)
                sample_titles = sample_titles[-20:]
            # 按 avid 去重追加 trigger_video（同一被命中视频只记一次）
            existing_avids = {(t.get("avid") or "") for t in trigger_videos}
            new_av = trigger_video.get("avid") or ""
            if new_av and new_av not in existing_avids:
                trigger_videos.append(trigger_video)
                trigger_videos = trigger_videos[-50:]
            # BV 去重追加（仅按 avid / bv 同一个键）
            if new_avid and new_avid not in hit_bvs:
                hit_bvs.append(new_avid)
            self._conn.execute(
                """
                UPDATE marketers
                SET name = ?, space_url = ?, last_seen = ?,
                    hit_count = ?,                       -- 直接重算 = len(hit_bvs)
                    sample_titles = ?, trigger_videos = ?, hit_bvs = ?
                WHERE mid = ?
                """,
                (
                    name, space_url, now,
                    len(hit_bvs),
                    json.dumps(sample_titles, ensure_ascii=False),
                    json.dumps(trigger_videos, ensure_ascii=False),
                    json.dumps(hit_bvs, ensure_ascii=False),
                    mid,
                ),
            )
        self._conn.commit()
        return self.get_marketer(mid)  # type: ignore

    def upsert_marketer_hits_batch(
        self,
        hits: list[dict],
        run_id: str = "",
    ) -> None:
        """批量入库一次搜索产生的命中结果。

        每个 hit 字典：
          {
              "mid": str,
              "name": str,
              "space_url": str,
              "trigger_bvs": list[str],      # 本轮搜索命中的所有 BV 号（去重调用方负责）
              "sample_title": Optional[str],
              "trigger_video": dict,         # 采样用的 trigger_video（写 trigger_videos）
              "source_mid": Optional[str],
          }

        计数规则（同 upsert_marketer_hit）：
        - hit_bvs += trigger_bvs（去重）
        - hit_count = len(hit_bvs)（重算）
        - trigger_videos：按 avid 去重（同一被命中视频只记一次）
        - run_id 会写入每个 trigger_video 字典，用于“撤回该 run”
        """
        now = int(time.time())
        # 按 mid 合并：同一 mid 同一轮可能多个 trigger_video / 多组 BV
        agg: dict[str, dict] = {}
        for h in hits:
            mid = h["mid"]
            if mid not in agg:
                agg[mid] = {
                    "name": h.get("name", ""),
                    "space_url": h.get("space_url", ""),
                    "trigger_videos": [],
                    "seen_avids": set(),         # 本批去重
                    "hit_bvs_new": [],
                    "sample_title": h.get("sample_title"),
                }
            tv = h.get("trigger_video") or {}
            # 注入 run_id 到 trigger_video，便于以后撤销
            if run_id and "run_id" not in tv:
                tv = dict(tv); tv["run_id"] = run_id
            avid = tv.get("avid")
            if avid and avid not in agg[mid]["seen_avids"]:
                agg[mid]["seen_avids"].add(avid)
                agg[mid]["trigger_videos"].append(tv)
            for bv in h.get("trigger_bvs") or []:
                if bv and bv not in agg[mid]["hit_bvs_new"]:
                    agg[mid]["hit_bvs_new"].append(bv)
            if not agg[mid]["sample_title"] and h.get("sample_title"):
                agg[mid]["sample_title"] = h["sample_title"]

        for mid, data in agg.items():
            cur = self._conn.execute("SELECT * FROM marketers WHERE mid = ?", (mid,))
            row = cur.fetchone()
            trigger_videos_new = data["trigger_videos"]
            new_bvs = data["hit_bvs_new"]
            sample_title = data["sample_title"]

            if row is None:
                sample_titles = []
                if sample_title:
                    sample_titles.append(sample_title)
                trigger_videos = list(trigger_videos_new)
                hit_bvs = list(new_bvs)
                self._conn.execute(
                    """
                    INSERT INTO marketers
                        (mid, name, space_url, first_seen, last_seen, hit_count,
                         sample_titles, trigger_videos, hit_bvs)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        mid, data["name"], data["space_url"], now, now,
                        len(hit_bvs),
                        json.dumps(sample_titles, ensure_ascii=False),
                        json.dumps(trigger_videos, ensure_ascii=False),
                        json.dumps(hit_bvs, ensure_ascii=False),
                    ),
                )
                if run_id:
                    rows_bvr = [(mid, bv, run_id) for bv in new_bvs]
                    self._conn.executemany(
                        "INSERT OR IGNORE INTO marketer_bv_runs (mid, bv, run_id) VALUES (?, ?, ?)",
                        rows_bvr,
                    )
            else:
                sample_titles = json.loads(row["sample_titles"])
                trigger_videos = json.loads(row["trigger_videos"])
                hit_bvs = json.loads(row["hit_bvs"]) if row["hit_bvs"] else []
                if sample_title and sample_title not in sample_titles:
                    sample_titles.append(sample_title)
                    sample_titles = sample_titles[-20:]
                # 按 avid 去重追加
                existing_avids = {(t.get("avid") or "") for t in trigger_videos}
                for tv in trigger_videos_new:
                    av = tv.get("avid") or ""
                    if av and av not in existing_avids:
                        trigger_videos.append(tv)
                        existing_avids.add(av)
                        trigger_videos = trigger_videos[-50:]
                for bv in new_bvs:
                    if bv not in hit_bvs:
                        hit_bvs.append(bv)
                self._conn.execute(
                    """
                    UPDATE marketers
                    SET name = ?, space_url = ?, last_seen = ?,
                        hit_count = ?,
                        sample_titles = ?, trigger_videos = ?, hit_bvs = ?
                    WHERE mid = ?
                    """,
                    (
                        data["name"], data["space_url"], now,
                        len(hit_bvs),
                        json.dumps(sample_titles, ensure_ascii=False),
                        json.dumps(trigger_videos, ensure_ascii=False),
                        json.dumps(hit_bvs, ensure_ascii=False),
                        mid,
                    ),
                )
                # 记录本次 run 为该 UP 主贡献的 BV（用于后续撤销）
                if run_id:
                    rows_bvr = [
                        (mid, bv, run_id)
                        for bv in new_bvs
                    ]
                    self._conn.executemany(
                        "INSERT OR IGNORE INTO marketer_bv_runs (mid, bv, run_id) VALUES (?, ?, ?)",
                        rows_bvr,
                    )
        self._conn.commit()

    def get_marketer(self, mid: str) -> Optional[MarketerRow]:
        cur = self._conn.execute("SELECT * FROM marketers WHERE mid = ?", (mid,))
        row = cur.fetchone()
        if row is None:
            return None
        return MarketerRow(
            mid=row["mid"],
            name=row["name"],
            space_url=row["space_url"],
            first_seen=row["first_seen"],
            last_seen=row["last_seen"],
            hit_count=row["hit_count"],
            sample_titles=json.loads(row["sample_titles"]),
            trigger_videos=json.loads(row["trigger_videos"]),
            note=row["note"] or "",
            hit_bvs=json.loads(row["hit_bvs"]) if row["hit_bvs"] else [],
            reverse_count=row["reverse_count"] if "reverse_count" in row.keys() else 0,
        )

    def list_marketers(
        self,
        sort: str = "hit_count",
        descending: bool = True,
        limit: int = 100,
    ) -> list[MarketerRow]:
        sort_col = {
            "hit_count": "hit_count",
            "last_seen": "last_seen",
            "first_seen": "first_seen",
            "name": "name",
        }.get(sort, "hit_count")
        order = "DESC" if descending else "ASC"
        cur = self._conn.execute(
            f"SELECT * FROM marketers ORDER BY {sort_col} {order} LIMIT ?",
            (limit,),
        )
        return [self._row_to_marketer(r) for r in cur.fetchall()]

    # ---------- 图谱数据 ----------
    def compute_graph(self, min_edge_weight: int = 1, max_nodes: int = 200) -> dict:
        """构造图谱数据：
        - nodes: 营销号列表，每节点带 hit_count 作为节点“权重”
        - edges: 两个营销号之间的“共同 BV”数（>= min_edge_weight 才连边）
                共同 BV = 两个营销号 hit_bvs 集合的交集大小
        返回：{"nodes": [{"id": mid, "name": ..., "weight": hit_count, "hit_count": hit_count,
                          "reverse_count": ..., "hit_bvs": [...]}, ...],
               "edges": [{"source": mid_a, "target": mid_b, "weight": N}, ...]}
        限制节点数量 max_nodes（按 hit_count 排序取前 N），防止布局崩。
        """
        rows = self.list_marketers(sort="hit_count", descending=True, limit=max_nodes)
        # id -> index 映射
        idx: dict[str, int] = {}
        for i, r in enumerate(rows):
            idx[r.mid] = i

        nodes = [
            {
                "id": r.mid,
                "name": r.name or f"mid={r.mid}",
                "weight": r.hit_count,
                "hit_count": r.hit_count,
                "reverse_count": r.reverse_count,
                "space_url": r.space_url,
                "hit_bvs_count": len(r.hit_bvs),
            }
            for r in rows
        ]

        # 交集计算：BVs in hit_bvs 交集越大 → 两者越可能“同源/同类型”
        bvs_list = [set(r.hit_bvs) for r in rows]
        edges = []
        for i in range(len(rows)):
            si = bvs_list[i]
            if not si:
                continue
            for j in range(i + 1, len(rows)):
                sj = bvs_list[j]
                if not sj:
                    continue
                common = si & sj
                if len(common) >= min_edge_weight:
                    edges.append({
                        "source": rows[i].mid,
                        "target": rows[j].mid,
                        "weight": len(common),
                    })

        return {"nodes": nodes, "edges": edges}

    def search_marketers(self, keyword: str, limit: int = 50) -> list[MarketerRow]:
        like = f"%{keyword}%"
        cur = self._conn.execute(
            """
            SELECT * FROM marketers
            WHERE name LIKE ? OR sample_titles LIKE ? OR mid LIKE ?
            ORDER BY hit_count DESC LIMIT ?
            """,
            (like, like, like, limit),
        )
        return [self._row_to_marketer(r) for r in cur.fetchall()]

    def delete_marketer(self, mid: str) -> bool:
        cur = self._conn.execute("DELETE FROM marketers WHERE mid = ?", (mid,))
        self._conn.commit()
        return cur.rowcount > 0

    def update_note(self, mid: str, note: str) -> bool:
        cur = self._conn.execute(
            "UPDATE marketers SET note = ? WHERE mid = ?", (note, mid)
        )
        self._conn.commit()
        return cur.rowcount > 0

    def increment_reverse_count(self, mid: str) -> int:
        """给该 UID 的 reverse_count 加一，返回新值。如果 mid 不在 marketers 表则新建为 0。
        用于需求 #4：在营销号列表里按“以此 UID 反查”按钮后调用。
        """
        # 确保 mid 存在（即使从未入库过也会插一行占位）
        cur = self._conn.execute("SELECT mid FROM marketers WHERE mid = ?", (mid,))
        if cur.fetchone() is None:
            now = int(time.time())
            self._conn.execute(
                """
                INSERT INTO marketers (mid, name, space_url, first_seen, last_seen,
                                       hit_count, sample_titles, trigger_videos, hit_bvs,
                                       reverse_count)
                VALUES (?, '', ?, ?, ?, 0, '[]', '[]', '[]', 1)
                """,
                (mid, f"https://space.bilibili.com/{mid}", now, now),
            )
        else:
            self._conn.execute(
                "UPDATE marketers SET reverse_count = reverse_count + 1 WHERE mid = ?",
                (mid,),
            )
        self._conn.commit()
        cur = self._conn.execute("SELECT reverse_count FROM marketers WHERE mid = ?", (mid,))
        return int(cur.fetchone()[0])

    def undo_run(self, run_id: str) -> dict:
        """撤回一次指定 run 的所有入库效果。

        逻辑（精确语义）：
        1) 从 marketer_bv_runs 表查该 run 贡献的所有 (mid, bv)
        2) 对每个 UP 主：
           - 检查 hit_bvs 中的每个 bv 是否还有其他 run 贡献
           - 只有"只有这个 run 贡献"的 bv 才从 hit_bvs 移除
           - trigger_videos 里含该 run_id 的项全部移除
           - 重新计算 hit_count = len(hit_bvs)
        3) 删除该 run 的 marketer_bv_runs + search_log 行

        返回：{"removed_logs": int, "affected_marketers": int, "removed_bvs": int, "removed_trigger_videos": int}
        """
        if not run_id:
            return {"removed_logs": 0, "affected_marketers": 0}

        # 1. 查该 run 的 bv 贡献
        cur = self._conn.execute(
            "SELECT mid, bv FROM marketer_bv_runs WHERE run_id = ?", (run_id,)
        )
        bv_contrib: dict[str, set[str]] = {}
        for row in cur.fetchall():
            bv_contrib.setdefault(row["mid"], set()).add(row["bv"])

        affected = 0
        removed_bvs_total = 0
        removed_tvs_total = 0
        for mid, run_bvs in bv_contrib.items():
            # 查询该 mid 所有 (bv, run_id) 对
            cur2 = self._conn.execute(
                "SELECT bv, run_id FROM marketer_bv_runs WHERE mid = ?", (mid,)
            )
            bv_owners: dict[str, set[str]] = {}
            for row in cur2.fetchall():
                bv_owners.setdefault(row["bv"], set()).add(row["run_id"])

            cur = self._conn.execute(
                "SELECT trigger_videos, hit_bvs FROM marketers WHERE mid = ?", (mid,)
            )
            row = cur.fetchone()
            if not row:
                continue
            try:
                tvs = json.loads(row["trigger_videos"]) if row["trigger_videos"] else []
            except Exception:
                tvs = []
            try:
                bvs = json.loads(row["hit_bvs"]) if row["hit_bvs"] else []
            except Exception:
                bvs = []

            # 只移除"该 BV 在其他 run 不存在"的那部分（即真正只由本 run 贡献）
            exclusive_bvs = {
                bv for bv in run_bvs
                if bv_owners.get(bv, set()) <= {run_id}
            }
            new_bvs = [b for b in bvs if b not in exclusive_bvs]
            removed_bvs_total += len(bvs) - len(new_bvs)

            new_tvs = [tv for tv in tvs if (tv or {}).get("run_id") != run_id]
            removed_tvs_total += len(tvs) - len(new_tvs)

            if not new_tvs and not new_bvs:
                self._conn.execute("DELETE FROM marketers WHERE mid = ?", (mid,))
            else:
                self._conn.execute(
                    "UPDATE marketers SET trigger_videos = ?, hit_bvs = ?, hit_count = ? WHERE mid = ?",
                    (
                        json.dumps(new_tvs, ensure_ascii=False),
                        json.dumps(new_bvs, ensure_ascii=False),
                        len(new_bvs),
                        mid,
                    ),
                )
            affected += 1

        # 2. 清理关联表 + 日志
        self._conn.execute("DELETE FROM marketer_bv_runs WHERE run_id = ?", (run_id,))
        cur = self._conn.execute("DELETE FROM search_log WHERE run_id = ?", (run_id,))
        removed_logs = cur.rowcount
        self._conn.commit()
        return {
            "removed_logs": removed_logs,
            "affected_marketers": affected,
            "removed_bvs": removed_bvs_total,
            "removed_trigger_videos": removed_tvs_total,
        }

    def stats(self) -> dict:
        total = self._conn.execute("SELECT COUNT(*) FROM marketers").fetchone()[0]
        hits = self._conn.execute(
            "SELECT COALESCE(SUM(hit_count), 0) FROM marketers"
        ).fetchone()[0]
        videos = self._conn.execute("SELECT COUNT(*) FROM video_index").fetchone()[0]
        logs = self._conn.execute("SELECT COUNT(*) FROM search_log").fetchone()[0]
        return {
            "marketers": total,
            "total_hits": hits,
            "cached_videos": videos,
            "search_logs": logs,
        }

    # ---------- search log ----------
    def log_search(
        self,
        mode: str,
        query: str,
        threshold: float,
        candidates: int,
        detail: list,
        run_id: str = "",
    ) -> int:
        cur = self._conn.execute(
            """
            INSERT INTO search_log (run_id, ts, mode, query, threshold, candidates, detail)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id, int(time.time()), mode, query, threshold, candidates,
                json.dumps(detail, ensure_ascii=False),
            ),
        )
        self._conn.commit()
        return int(cur.lastrowid)

    def list_runs(self, limit: int = 30) -> list[dict]:
        """列出最近的运行记录（可被撤回）。"""
        cur = self._conn.execute(
            "SELECT run_id, MIN(ts) as ts, COUNT(*) as log_count, MAX(mode) as mode, MAX(query) as query, MAX(candidates) as candidates "
            "FROM search_log WHERE run_id != '' "
            "GROUP BY run_id ORDER BY ts DESC LIMIT ?",
            (limit,),
        )
        return [dict(r) for r in cur.fetchall()]

    def recent_logs(self, limit: int = 20) -> list[dict]:
        cur = self._conn.execute(
            "SELECT * FROM search_log ORDER BY id DESC LIMIT ?", (limit,)
        )
        return [dict(r) for r in cur.fetchall()]

    # ---------- video index ----------
    def upsert_video(self, v: VideoHit) -> None:
        self._conn.execute(
            """
            INSERT INTO video_index (avid, title, mid, author, url, duration, play, pubdate, fetched_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(avid) DO UPDATE SET
                title = excluded.title,
                mid = excluded.mid,
                author = excluded.author,
                url = excluded.url,
                duration = excluded.duration,
                play = excluded.play,
                pubdate = excluded.pubdate,
                fetched_at = excluded.fetched_at
            """,
            (
                v.avid, v.title, v.mid, v.author, v.url,
                v.duration, v.play, v.pubdate, int(time.time()),
            ),
        )
        self._conn.commit()

    def upsert_videos(self, videos: Iterable[VideoHit]) -> None:
        for v in videos:
            self.upsert_video(v)

    # ---------- helpers ----------
    @staticmethod
    def _row_to_marketer(r: sqlite3.Row) -> MarketerRow:
        return MarketerRow(
            mid=r["mid"],
            name=r["name"],
            space_url=r["space_url"],
            first_seen=r["first_seen"],
            last_seen=r["last_seen"],
            hit_count=r["hit_count"],
            sample_titles=json.loads(r["sample_titles"]),
            trigger_videos=json.loads(r["trigger_videos"]),
            note=r["note"] or "",
            hit_bvs=json.loads(r["hit_bvs"]) if r["hit_bvs"] else [],
            reverse_count=r["reverse_count"] if "reverse_count" in r.keys() else 0,
        )