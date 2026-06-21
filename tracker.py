"""
主流程编排：标题模式 / UID 模式。
"""
from __future__ import annotations

import sys
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Optional

# 让 import 找得到同目录模块（双击 .py 也能跑）
import os
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from crawler import BiliClient, VideoInfo
from similarity import combined_similarity, find_similar
from storage import Storage, VideoHit


@dataclass
class CandidateHit:
    """一次匹配命中的结果"""
    avid: str
    matched_title: str          # 搜索命中的相似标题
    source_title: str           # 触发本次匹配的原始标题
    similarity: float
    detail: dict
    video: VideoInfo


@dataclass
class TrackResult:
    """完整的一次任务结果"""
    mode: str                   # 'title' | 'uid'
    query: str                  # 用户原始输入
    threshold: float
    candidates: list[CandidateHit] = field(default_factory=list)
    saved_marketers: list[dict] = field(default_factory=list)  # 新建/更新的营销号
    source_videos: list[VideoInfo] = field(default_factory=list)  # 用于触发匹配的原始视频（UID 模式下使用）
    notes: list[str] = field(default_factory=list)
    run_id: str = ""             # 本次任务的唯一 ID（用于撤销）


class MarketerTracker:
    def __init__(self, db_path: str | None = None):
        self.client = BiliClient(min_interval=1.5)
        self.storage = Storage(db_path) if db_path else Storage()

    @staticmethod
    def _new_run_id() -> str:
        """生成本次任务的唯一 run_id（用于撤销）。"""
        import uuid
        return uuid.uuid4().hex[:16]

    # ============== 标题模式 ==============
    def track_by_title(
        self,
        title: str,
        threshold: float = 0.55,
        search_pages: int = 3,
        auto_save: bool = True,
    ) -> TrackResult:
        """用户给一个标题 → 搜索相似标题 → 记录所有出现过的 UP 主"""
        run_id = self._new_run_id()
        result = TrackResult(mode="title", query=title, threshold=threshold, run_id=run_id)
        print(f"🔍 正在搜索关键词: {title!r}")
        videos = self.client.search_videos_by_keyword(
            title, page=1, pages=search_pages
        )
        if not videos:
            result.notes.append("搜索无结果")
            self.storage.log_search("title", title, threshold, 0, [], run_id=run_id)
            return result

        # 拿搜索结果跟原标题比较（避免拿自己的标题再搜自己）
        cands = [(v.avid, v.title) for v in videos]
        matches = find_similar(title, cands, threshold=threshold)
        result.notes.append(f"搜索返回 {len(videos)} 条视频，过滤后命中 {len(matches)} 条")

        # 命中详情
        avid_to_video = {v.avid: v for v in videos}
        # 本轮（按标题 A）搜索中所有命中的 BV 号集合
        matched_bvs: list[str] = []
        for m in matches:
            if m["avid"] not in matched_bvs:
                matched_bvs.append(m["avid"])

        batch_hits: list[dict] = []
        for m in matches:
            v = avid_to_video.get(m["avid"])
            if v:
                result.candidates.append(CandidateHit(
                    avid=v.avid,
                    matched_title=v.title,
                    source_title=title,
                    similarity=m["score"],
                    detail=m,
                    video=v,
                ))
                if auto_save:
                    batch_hits.append({
                        "mid": v.mid,
                        "name": v.author,
                        "space_url": v.space_url,
                        "trigger_bvs": matched_bvs,    # 本轮命中的全部 BV（要求 #4）
                        "sample_title": v.title,
                        "trigger_video": {
                            "avid": v.avid,
                            "bv": v.avid,
                            "title": v.title,
                            "url": v.url,
                            "matched_query": title,
                            "similarity": m["score"],
                        },
                    })
                    # 视频也缓存进库
                    self.storage.upsert_video(VideoHit(
                        avid=v.avid, title=v.title, mid=v.mid, author=v.author,
                        url=v.url, duration=v.duration, play=v.play, pubdate=v.pubdate,
                    ))

        if auto_save and batch_hits:
            self.storage.upsert_marketer_hits_batch(batch_hits, run_id=run_id)
            for h in batch_hits:
                saved = self.storage.get_marketer(h["mid"])
                if saved:
                    result.saved_marketers.append(asdict(saved))

        self.storage.log_search("title", title, threshold, len(matches),
                                 [asdict(c) for c in result.candidates], run_id=run_id)
        return result

    # ============== UID 模式 ==============
    def track_by_uid(
        self,
        mid: str,
        name: Optional[str] = None,
        threshold: float = 0.6,
        max_source_videos: int = 8,
        search_pages: int = 1,
        auto_save: bool = True,
    ) -> TrackResult:
        """用户给一个 UP 主 UID → 拿其推荐视频 → 每个视频搜相似标题 → 记录

        拿投稿视频的策略：
        1) B站搜索页 SSR：访问 search.bilibili.com/all?keyword=uid:<mid>，
           提取 UP 主推荐的前 8 个视频卡片。
        （不需昵称，不需要空间 API，绕过 B站 -352 风控。）
        """
        run_id = self._new_run_id()
        result = TrackResult(mode="uid", query=mid, threshold=threshold, run_id=run_id)
        source_videos: list[VideoInfo] = []

        # 走搜索页 SSR 拿 UP 主推荐视频（8 个）
        print(f"🔎 走 B站搜索页 (uid:{mid}) 拿推荐视频...")
        source_videos = self.client.get_user_videos(mid)
        if not source_videos:
            result.notes.append(
                f"该 UID={mid} 在 B站搜索页无推荐视频（可能 UP 不存在 / 搜索页拉取失败）"
            )
            self.storage.log_search("uid", mid, threshold, 0, [], run_id=run_id)
            if auto_save:
                self._save_result(result)
            return result
        result.notes.append(f"搜索页拿到 {len(source_videos)} 个推荐视频")

        result.source_videos = source_videos

        # 需求 #4 确认：
        # - 每个源标题是一个独立搜索轮次，本轮命中多个 BV（按相似度阈值过虑）
        # - 一个 UP 主可能被多个源轮次同时命中 → hit_bvs 应去重累积本轮所有命中的 BV
        # - hit_count = hit_bvs 去重大小，同一 BV 不重复计
        # 按 mid 累计：mid -> {"trigger_bvs": set, "trigger_videos": list, "name", "space_url", "sample_title"}
        by_mid: dict[str, dict] = {}
        seen_mid: set[str] = set()  # 本轮命中过的 UP 主列表（用于 stats）

        for src in source_videos[:max_source_videos]:
            print(f"  └─ 用标题搜: {src.title[:40]}...")
            related = self.client.search_videos_by_keyword(
                src.title, page=1, pages=search_pages
            )
            if not related:
                continue
            cands = [(v.avid, v.title) for v in related]
            matches = find_similar(src.title, cands, threshold=threshold)
            avid_to_video = {v.avid: v for v in related}

            # 本轮（按 src 标题搜索）命中的所有 BV 号集合
            src_round_bvs: list[str] = []
            for m in matches:
                if m["avid"] not in src_round_bvs:
                    src_round_bvs.append(m["avid"])

            for m in matches:
                v = avid_to_video.get(m["avid"])
                if not v:
                    continue
                # 排除掉源 UP 主自己
                if v.mid == mid:
                    continue
                seen_mid.add(v.mid)
                result.candidates.append(CandidateHit(
                    avid=v.avid,
                    matched_title=v.title,
                    source_title=src.title,
                    similarity=m["score"],
                    detail=m,
                    video=v,
                ))
                if auto_save:
                    bucket = by_mid.setdefault(v.mid, {
                        "name": v.author,
                        "space_url": v.space_url,
                        "trigger_bvs": [],
                        "trigger_videos": [],
                        "sample_title": v.title,
                    })
                    # BV 去重累积
                    for bv in src_round_bvs:
                        if bv and bv not in bucket["trigger_bvs"]:
                            bucket["trigger_bvs"].append(bv)
                    tv = {
                        "bv": src.avid,                    # 触发本次命中的源视频 BV
                        "avid": v.avid,                    # 被命中 UP 主的视频 BV
                        "title": v.title,
                        "url": v.url,
                        "matched_query": src.title,
                        "similarity": m["score"],
                        "source_mid": mid,
                        "source_author": source_videos[0].author,
                    }
                    if tv not in bucket["trigger_videos"]:
                        bucket["trigger_videos"].append(tv)
                    self.storage.upsert_video(VideoHit(
                        avid=v.avid, title=v.title, mid=v.mid, author=v.author,
                        url=v.url, duration=v.duration, play=v.play, pubdate=v.pubdate,
                    ))

        # 一次性批量入库
        if auto_save and by_mid:
            batch_hits = []
            for mid_x, b in by_mid.items():
                batch_hits.append({
                    "mid": mid_x,
                    "name": b["name"],
                    "space_url": b["space_url"],
                    "trigger_bvs": b["trigger_bvs"],
                    "sample_title": b["sample_title"],
                    "trigger_video": b["trigger_videos"][0],  # 取采样
                })
            self.storage.upsert_marketer_hits_batch(batch_hits, run_id=run_id)
            for h in batch_hits:
                saved = self.storage.get_marketer(h["mid"])
                if saved:
                    result.saved_marketers.append(asdict(saved))

        result.notes.append(
            f"通过 {len(source_videos[:max_source_videos])} 个源标题，"
            f"命中 {len(seen_mid)} 个不同营销号"
        )
        self.storage.log_search("uid", mid, threshold, len(result.candidates),
                                 [asdict(c) for c in result.candidates], run_id=run_id)
        return result

    # ============== 以 UID 反查（需求 #4） ==============
    def reverse_by_uid(
        self,
        mid: str,
        threshold: float = 0.6,
        max_source_videos: int = 8,
        search_pages: int = 1,
        auto_save: bool = True,
    ) -> TrackResult:
        """以一个已存在的营销号 UID 作为起点反查同款。

        与 track_by_uid 差别：
        - 进去先调 increment_reverse_count(mid) +1
        - search_log mode = 'reverse'
        """
        # 1) 记一次反查（即使 mid 从未入库也会插占位行）
        new_count = self.storage.increment_reverse_count(mid)
        print(f"📈 mid={mid} 被反查次数 → {new_count}")

        # 2) 复用 track_by_uid 的逻辑
        result = self.track_by_uid(
            mid=mid,
            threshold=threshold,
            max_source_videos=max_source_videos,
            search_pages=search_pages,
            auto_save=auto_save,
        )
        result.mode = "reverse"
        result.query = mid
        # 记一条 reverse 模式日志（专门统计反查次数）
        self.storage.log_search(
            "reverse", mid, threshold, len(result.candidates),
            [asdict(c) for c in result.candidates],
        )
        return result

    # ============== 工具方法 ==============
    def format_result(self, r: TrackResult) -> str:
        lines = []
        lines.append("=" * 70)
        lines.append(f"📊 [{r.mode}] 模式 | 查询: {r.query}")
        lines.append(f"   阈值: {r.threshold}")
        if r.notes:
            for n in r.notes:
                lines.append(f"   ℹ️  {n}")
        if not r.candidates:
            lines.append("   （无候选）")
        else:
            lines.append(f"\n   🎯 命中 {len(r.candidates)} 条：")
            lines.append("   " + "-" * 66)
            seen_mid: set[str] = set()
            for c in r.candidates:
                if c.video.mid in seen_mid:
                    continue
                seen_mid.add(c.video.mid)
                lines.append(
                    f"   [{c.similarity:.2f}] @{c.video.author} (mid={c.video.mid})"
                )
                lines.append(
                    f"           📺 {c.matched_title}"
                )
                lines.append(
                    f"           🔗 {c.video.url}"
                )
                lines.append(
                    f"           👤 {c.video.space_url}"
                )
                lines.append("")
        lines.append("=" * 70)
        return "\n".join(lines)