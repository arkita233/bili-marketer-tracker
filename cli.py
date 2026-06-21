"""
B站营销号记录器 — CLI 入口

用法示例：
    # 标题模式：用标题找出发布过类似标题的 UP 主
    python cli.py title "示例标题：某地突发新闻引发关注"

    # UID 模式：拿某 UP 主投稿，再用每个标题反查相似 UP 主
    python cli.py uid 123456

    # 列出已记录的营销号
    python cli.py list

    # 查看某营销号详情
    python cli.py show 123456

    # 搜索已记录
    python cli.py search "关键词"

    # 删除某营销号记录
    python cli.py delete 123456

    # 打备注
    python cli.py note 123456 "疑似营销号，标题高度雷同"

    # 统计
    python cli.py stats
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# 让 import 找得到同目录模块（双击 .py 也能跑）
import os
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from storage import Storage
from tracker import MarketerTracker


def cmd_title(args):
    t = MarketerTracker(args.db)
    r = t.track_by_title(
        title=args.title,
        threshold=args.threshold,
        search_pages=args.pages,
        auto_save=not args.dry_run,
    )
    print(t.format_result(r))
    print(f"\n✅ 本次{'保存' if not args.dry_run else '（dry-run，未保存）'} {len(r.saved_marketers)} 条记录")


def cmd_uid(args):
    t = MarketerTracker(args.db)
    r = t.track_by_uid(
        mid=args.uid,
        threshold=args.threshold,
        max_source_videos=args.max_source,
        search_pages=args.pages,
        auto_save=not args.dry_run,
    )
    print(t.format_result(r))
    print(f"\n✅ 本次{'保存' if not args.dry_run else '（dry-run，未保存）'} {len(r.saved_marketers)} 条记录")


def cmd_reverse(args):
    t = MarketerTracker(args.db)
    r = t.reverse_by_uid(
        mid=args.uid,
        threshold=args.threshold,
        max_source_videos=args.max_source,
        search_pages=args.pages,
        auto_save=not args.dry_run,
    )
    print(t.format_result(r))
    # 查一下这个 UID 当前的 reverse_count
    from storage import Storage
    s = Storage(args.db) if args.db else Storage()
    m = s.get_marketer(args.uid)
    rc = m.reverse_count if m else 0
    print(f"\n✅ mid={args.uid} 累计反查次数: {rc}")
    print(f"✅ 本次{'保存' if not args.dry_run else '（dry-run，未保存）'} {len(r.saved_marketers)} 条记录")


def cmd_list(args):
    s = Storage(args.db) if args.db else Storage()
    rows = s.list_marketers(sort=args.sort, descending=True, limit=args.limit)
    if not rows:
        print("还没有任何记录")
        return
    print(f"{'排名':<4} {'UID':<14} {'UP主':<20} {'命中次数':<8} {'最近命中':<20} {'样例标题'}")
    print("-" * 100)
    import time as _t
    for i, r in enumerate(rows, 1):
        last = _t.strftime("%Y-%m-%d %H:%M", _t.localtime(r.last_seen))
        sample = (r.sample_titles[0][:30] + "...") if r.sample_titles else ""
        name = r.name[:18] + ("..." if len(r.name) > 18 else "")
        print(f"{i:<4} {r.mid:<14} {name:<20} {r.hit_count:<8} {last:<20} {sample}")
    print(f"\n共 {len(rows)} 条")


def cmd_show(args):
    s = Storage(args.db) if args.db else Storage()
    r = s.get_marketer(args.uid)
    if not r:
        print(f"未找到 mid={args.uid} 的记录")
        return
    import time as _t
    print("=" * 60)
    print(f"👤 UP主: {r.name}")
    print(f"🆔 UID:   {r.mid}")
    print(f"🔗 空间:  {r.space_url}")
    print(f"📅 首次记录: {_t.strftime('%Y-%m-%d %H:%M', _t.localtime(r.first_seen))}")
    print(f"📅 最近记录: {_t.strftime('%Y-%m-%d %H:%M', _t.localtime(r.last_seen))}")
    print(f"🔢 命中次数: {r.hit_count}")
    if r.note:
        print(f"📝 备注: {r.note}")
    print(f"\n🎬 抽样标题 ({len(r.sample_titles)}):")
    for t in r.sample_titles:
        print(f"   - {t}")
    print(f"\n🎯 触发视频 ({len(r.trigger_videos)}):")
    for tv in r.trigger_videos[-15:]:
        print(f"   [{tv.get('similarity', 0):.2f}] {tv.get('title', '')[:60]}")
        print(f"        → {tv.get('url', '')}")
    print("=" * 60)


def cmd_search(args):
    s = Storage(args.db) if args.db else Storage()
    rows = s.search_marketers(args.keyword, limit=args.limit)
    if not rows:
        print(f"没有匹配 {args.keyword!r} 的记录")
        return
    print(f"🔎 关键词 {args.keyword!r} 找到 {len(rows)} 条：")
    for r in rows:
        print(f"   mid={r.mid:<14} @{r.name:<18} 命中{r.hit_count}次 — {r.space_url}")


def cmd_delete(args):
    s = Storage(args.db) if args.db else Storage()
    if s.delete_marketer(args.uid):
        print(f"✅ 已删除 mid={args.uid}")
    else:
        print(f"❌ mid={args.uid} 不存在")


def cmd_note(args):
    s = Storage(args.db) if args.db else Storage()
    if s.update_note(args.uid, args.text):
        print(f"✅ 已更新 mid={args.uid} 的备注")
    else:
        print(f"❌ mid={args.uid} 不存在")


def cmd_stats(args):
    s = Storage(args.db) if args.db else Storage()
    st = s.stats()
    print("📊 统计")
    print(f"   营销号总数: {st['marketers']}")
    print(f"   累计命中次数: {st['total_hits']}")
    print(f"   缓存视频: {st['cached_videos']}")
    print(f"   搜索日志: {st['search_logs']}")


def cmd_export(args):
    """导出营销号列表"""
    from exporter import save_export
    s = Storage(args.db) if args.db else Storage()
    # 根据 --filter 选择数据源
    if args.filter == "all":
        rows = s.list_marketers(sort="hit_count", descending=True, limit=10_000)
    elif args.filter == "high":
        rows = [r for r in s.list_marketers(sort="hit_count", descending=True, limit=10_000)
                if r.hit_count >= args.min_hits]
    elif args.filter == "recent":
        import time as _t
        cutoff = int(_t.time()) - args.recent_days * 86400
        rows = [r for r in s.list_marketers(sort="last_seen", descending=True, limit=10_000)
                if r.last_seen >= cutoff]
    else:
        rows = s.list_marketers(sort="hit_count", descending=True, limit=10_000)

    if args.out:
        path = save_export(rows, args.out, args.format)
        print(f"✅ 已导出 {len(rows)} 条到 {path}")
    else:
        # 输出到 stdout
        if args.format == "csv":
            from exporter import export_csv
            print(export_csv(rows), end="")
        else:
            from exporter import export_json
            print(export_json(rows), end="")


def cmd_logs(args):
    s = Storage(args.db) if args.db else Storage()
    logs = s.recent_logs(args.limit)
    if not logs:
        print("没有搜索日志")
        return
    import time as _t
    for lg in logs:
        ts = _t.strftime("%Y-%m-%d %H:%M:%S", _t.localtime(lg["ts"]))
        print(f"[{ts}] {lg['mode']:<6} | {lg['query'][:40]:<40} | 阈值 {lg['threshold']} | 命中 {lg['candidates']}")


def main():
    p = argparse.ArgumentParser(
        description="B站营销号记录器",
        formatter_class=argparse.RawTextHelpFormatter,
    )
    p.add_argument("--db", default=None, help="SQLite 数据库路径（默认 ./marketer.db）")

    sub = p.add_subparsers(dest="cmd", required=True)

    # title
    sp = sub.add_parser("title", help="标题模式：按标题搜索相似视频，记录 UP 主")
    sp.add_argument("title", help="要搜索的标题")
    sp.add_argument("--threshold", "-t", type=float, default=0.55,
                    help="相似度阈值 0~1，默认 0.55（越大越严格）")
    sp.add_argument("--pages", "-p", type=int, default=1,
                    help="搜索页数（每页~20 条），默认 1")
    sp.add_argument("--dry-run", action="store_true", help="只看不存")
    sp.set_defaults(func=cmd_title)

    # uid
    sp = sub.add_parser("uid", help="UID 模式：拿 UP 主投稿并反查相似标题的 UP 主")
    sp.add_argument("uid", help="UP 主 UID")
    sp.add_argument("--threshold", "-t", type=float, default=0.6,
                    help="相似度阈值，默认 0.6")
    sp.add_argument("--max-source", "-m", type=int, default=8,
                    help="最多用前 N 个源视频反查（B站搜索页推荐上限 8），默认 8")
    sp.add_argument("--pages", "-p", type=int, default=1,
                    help="每个源标题搜索页数，默认 1")
    sp.add_argument("--dry-run", action="store_true")
    sp.set_defaults(func=cmd_uid)

    # reverse (需求 #4)
    sp = sub.add_parser("reverse", help="以一个已存在的营销号 UID 为起点反查同款（reverse_count +1）")
    sp.add_argument("uid", help="营销号 UID")
    sp.add_argument("--threshold", "-t", type=float, default=0.6,
                    help="相似度阈值，默认 0.6")
    sp.add_argument("--max-source", "-m", type=int, default=8,
                    help="最多用前 N 个源视频反查，默认 8")
    sp.add_argument("--pages", "-p", type=int, default=1,
                    help="每个源标题搜索页数，默认 1")
    sp.add_argument("--dry-run", action="store_true")
    sp.set_defaults(func=cmd_reverse)

    # list
    sp = sub.add_parser("list", help="列出已记录的营销号")
    sp.add_argument("--sort", choices=["hit_count", "last_seen", "first_seen", "name"],
                    default="hit_count")
    sp.add_argument("--limit", "-n", type=int, default=50)
    sp.set_defaults(func=cmd_list)

    # show
    sp = sub.add_parser("show", help="查看某营销号详情")
    sp.add_argument("uid")
    sp.set_defaults(func=cmd_show)

    # search
    sp = sub.add_parser("search", help="搜索已记录的营销号")
    sp.add_argument("keyword")
    sp.add_argument("--limit", "-n", type=int, default=30)
    sp.set_defaults(func=cmd_search)

    # delete
    sp = sub.add_parser("delete", help="删除某营销号记录")
    sp.add_argument("uid")
    sp.set_defaults(func=cmd_delete)

    # note
    sp = sub.add_parser("note", help="为某营销号打备注")
    sp.add_argument("uid")
    sp.add_argument("text")
    sp.set_defaults(func=cmd_note)

    # stats
    sp = sub.add_parser("stats", help="查看统计")
    sp.set_defaults(func=cmd_stats)

    # logs
    sp = sub.add_parser("logs", help="查看最近搜索日志")
    sp.add_argument("--limit", "-n", type=int, default=20)
    sp.set_defaults(func=cmd_logs)

    # export
    sp = sub.add_parser("export", help="导出营销号列表")
    sp.add_argument("format", choices=["csv", "json"], help="导出格式")
    sp.add_argument("--out", "-o", default=None,
                    help="输出文件路径（默认输出到 stdout）")
    sp.add_argument("--filter", choices=["all", "high", "recent"], default="all",
                    help="筛选条件：all=全部 / high=高命中 / recent=最近命中")
    sp.add_argument("--min-hits", type=int, default=3,
                    help="--filter high 时生效，最低命中次数")
    sp.add_argument("--recent-days", type=int, default=7,
                    help="--filter recent 时生效，最近多少天内命中过")
    sp.set_defaults(func=cmd_export)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()