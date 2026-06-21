"""
B站爬虫层：仅走两个 SSR / HTML 接口（不需要 WBI 签名、也不需登录 cookie）。
1) search.bilibili.com/all —— 按关键词搜索视频，返回 SSR 渲染的卡片列表
2) search.bilibili.com/all?keyword=uid:<mid> —— 拿指定 UP 主的推荐视频卡片

依赖：仅 Python stdlib + 已安装的 lxml
"""
from __future__ import annotations

import html as html_lib
import http.cookiejar
import json
import random
import re
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Iterable, Optional
from lxml import html as lxml_html

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


@dataclass
class VideoInfo:
    """统一视频数据结构（搜索页 SSR 都映射成这个）"""
    avid: str                # BV 号
    title: str               # 原始标题（含 HTML 实体已反转义）
    mid: str                 # UP 主 UID（字符串）
    author: str              # UP 主名
    url: str                 # 视频 URL
    space_url: str           # UP 主空间 URL
    duration: str = ""       # 时长，如 "08:11"
    play: Optional[int] = None
    pubdate: Optional[int] = None
    description: str = ""
    source: str = ""         # 来源标识：search / search_ssr


class BiliClient:
    """轻量 B站客户端：仅走搜索页 SSR，自动维护 cookie + 限速退避。

    不需要 WBI 签名（搜索页 SSR 是 HTML，不调 JSON API）。
    """

    def __init__(self, min_interval: float = 1.5):
        self.cj: http.cookiejar.CookieJar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cj)
        )
        self._last_request_ts = 0.0
        self.min_interval = min_interval
        self._home_visited = False
        # 抑制 stderr 噪音（urllib 在 4xx/5xx 会打 HTTPError 到 stderr）
        import logging
        logging.getLogger("urllib3").setLevel(logging.CRITICAL)
        # 预热：先访问主页拿基础 cookie
        try:
            self._warmup_home()
        except Exception:
            pass

    # ---------- 通用请求 ----------
    def _throttle(self):
        wait = self.min_interval - (time.time() - self._last_request_ts)
        if wait > 0:
            time.sleep(wait + random.uniform(0.1, 0.5))
        self._last_request_ts = time.time()

    def _warmup_home(self):
        """先访问主页拿 buvid3 等基础 cookie，绕过裸 urllib 的风控"""
        if self._home_visited:
            return
        self._throttle()
        try:
            req = urllib.request.Request(
                "https://www.bilibili.com/",
                headers={"User-Agent": USER_AGENT, "Accept-Language": "zh-CN,zh;q=0.9"},
            )
            with self.opener.open(req, timeout=15) as r:
                r.read(2048)
        except Exception:
            pass
        self._home_visited = True

    def get(self, url: str, referer: Optional[str] = None,
            retries: int = 3) -> Optional[bytes]:
        """带重试 + 限速的 GET，返回原始 bytes"""
        self._warmup_home()
        last_err = None
        for i in range(retries):
            self._throttle()
            req = urllib.request.Request(url, headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Referer": referer or "https://www.bilibili.com/",
            })
            try:
                with self.opener.open(req, timeout=20) as r:
                    data = r.read()
                    enc = r.headers.get("Content-Encoding", "").lower()
                    if enc == "gzip":
                        import gzip
                        data = gzip.decompress(data)
                    # brotli 直接跳过解压（保留原始字节）；HTML 解析影响不大
                    return data
            except urllib.error.HTTPError as e:
                last_err = e
                if e.code in (412, 418, 429):
                    # 风控 / 限流 — 长退避
                    time.sleep(8 + random.uniform(0, 5))
                elif e.code in (500, 502, 503):
                    time.sleep(2 + i)
                else:
                    time.sleep(1 + i)
            except Exception as e:
                last_err = e
                time.sleep(1 + i)
        return None

    def get_json(self, url: str, referer: Optional[str] = None,
                 retries: int = 3) -> Optional[dict]:
        data = self.get(url, referer=referer, retries=retries)
        if data is None:
            return None
        try:
            return json.loads(data)
        except Exception:
            return None

    # ---------- 搜索页（HTML 解析）----------
    def search_videos_by_keyword(
        self, keyword: str, page: int = 1, pages: int = 1
    ) -> list[VideoInfo]:
        """按关键词搜索视频，解析 SSR HTML 拿视频卡片。

        B站搜索结果每页约 20 条；最多抓 pages 页。
        """
        results: list[VideoInfo] = []
        for p in range(page, page + pages):
            url = (
                "https://search.bilibili.com/all?"
                + urllib.parse.urlencode({"keyword": keyword, "page": p})
            )
            body = self.get(url, referer="https://search.bilibili.com/")
            if body is None:
                continue
            try:
                tree = lxml_html.fromstring(body)
            except Exception:
                continue
            cards = tree.xpath(
                '//div[contains(@class, "bili-video-card") '
                'and not(contains(@class, "skeleton"))]'
            )
            for c in cards:
                v = self._parse_search_card(c)
                if v:
                    results.append(v)
        return results

    def _parse_search_card(self, card) -> Optional[VideoInfo]:
        try:
            # 标题
            tit_el = card.xpath('.//h3[contains(@class, "bili-video-card__info--tit")]')
            if not tit_el:
                return None
            title_raw = tit_el[0].get("title") or tit_el[0].text_content() or ""
            title = html_lib.unescape(title_raw).strip()

            # 视频链接 (BV/av)
            link = card.xpath(
                './/a[contains(@href, "/video/")]/@href'
            )
            avid = ""
            video_url = ""
            for href in link:
                m = re.search(r'/(BV[a-zA-Z0-9]+|av\d+)', href)
                if m:
                    avid = m.group(1)
                    video_url = "https://www.bilibili.com/video/" + avid
                    break
            if not avid:
                return None

            # UP 主链接 + 名
            owner_a = card.xpath(
                './/a[contains(@class, "bili-video-card__info--owner")]'
            )
            mid = ""
            author = ""
            space_url = ""
            if owner_a:
                href = owner_a[0].get("href", "")
                m = re.search(r'space\.bilibili\.com/(\d+)', href)
                if m:
                    mid = m.group(1)
                    space_url = f"https://space.bilibili.com/{mid}"
                name_el = owner_a[0].xpath(
                    './/span[contains(@class, "bili-video-card__info--author")]'
                )
                if name_el:
                    author = html_lib.unescape(
                        name_el[0].text_content() or ""
                    ).strip()

            # 时长
            dur_el = card.xpath(
                './/span[contains(@class, "bili-video-card__stats__duration")]'
            )
            duration = (dur_el[0].text_content() or "").strip() if dur_el else ""

            # 播放量（第一个 stats-item）
            play = None
            play_el = card.xpath(
                './/span[contains(@class, "bili-video-card__stats--item")]/span'
            )
            if play_el:
                txt = (play_el[0].text_content() or "").strip()
                play = _parse_count(txt)

            if not mid or not title:
                return None
            return VideoInfo(
                avid=avid, title=title, mid=mid, author=author,
                url=video_url, space_url=space_url,
                duration=duration, play=play, source="search",
            )
        except Exception:
            return None

    # ---------- 空间页（API）----------
    def get_user_videos(
        self, mid: str, max_pages: int = 1, ps: int = 30,
        order: str = "pubdate", keyword: str = "",
    ) -> list[VideoInfo]:
        """通过 B站 search SSR（uid:<mid>）拿指定 UP 主的前 8 个推荐视频卡片。

        实现：访问 https://search.bilibili.com/all?keyword=uid:<mid>，
        从 SSR HTML 里提取 B站默认返回的 UP 主推荐卡片（最多 8 个视频）。

        优势：绕过 x/space/wbi/arc/search API 的 -352 风控。
        限制：只能拿到 B站搜索默认推荐的前 8 个（按推荐算法），不能翻页/筛选。

        max_pages / ps 参数为兼容性保留，实际不使用。
        """
        import time as _t
        url = f"https://search.bilibili.com/all?keyword=uid%3A{mid}"
        html_bytes = self.get(
            url, referer="https://www.bilibili.com/",
            retries=2,
        )
        if not html_bytes:
            print(f"  [错误] 搜索页拉取失败：mid={mid}")
            return []
        try:
            html_text = html_bytes.decode('utf-8', errors='replace')
        except Exception:
            html_text = html_bytes.decode('gbk', errors='replace')

        results: list[VideoInfo] = []

        # 提取 UP 主卡片：含 <a href="//space.bilibili.com/<mid>" 的位置
        # 从那里开始抓取，直到遇到下一个 user-card 或超出 8 个视频
        pos = html_text.find(f'space.bilibili.com/{mid}')
        if pos < 0:
            # 退而求其次：找 UP 主昵称位置
            print(f"  [警告] 搜索页未找到 mid={mid} 的 UP 主卡片")
            return []

        # 抓取该卡片后续的视频链接（B站 SSR 默认渲染 8 个 video card）
        # 用 <a href="//www.bilibili.com/video/BV..."> 后面紧跟的 <h3 title="...">
        chunk = html_text[pos:pos + 30000]
        cards = re.findall(
            r'<a[^>]*?href="//www\.bilibili\.com/video/(BV[a-zA-Z0-9]{10})[^"]*"[^>]*?>.*?'
            r'<h3[^>]*?bili-video-card__info--tit[^>]*?title="([^"]+)"',
            chunk, re.DOTALL,
        )

        # 去重（同一 bvid 在 SSR 里通常出现 2 次：封面链接 + 标题链接）
        # B站 SSR 推荐 UP 主卡只占前 8 个 video card，多出的都是别的 UP 主混进来的
        seen: set[str] = set()
        for bvid, title_html in cards:
            if bvid in seen:
                continue
            seen.add(bvid)
            if len(results) >= 8:
                break  # 只取前 8 个（B站 UP 主卡片的推荐上限）
            title = html_lib.unescape(title_html).strip()
            results.append(VideoInfo(
                avid=bvid,
                title=title,
                mid=str(mid),
                author="",  # SSR 卡片里也有 UP 主名，但为简化留空，前端可补
                url=f"https://www.bilibili.com/video/{bvid}",
                space_url=f"https://space.bilibili.com/{mid}",
                duration="",
                play=0,
                pubdate=0,
                description="",
                source="search_ssr",
            ))

        # 也尝试从 user-name 标签里拿 UP 主昵称（作为 author 备选）
        author_match = re.search(
            r'<a class="user-name[^"]*"[^>]*?href="//space\.bilibili\.com/' + re.escape(str(mid)) +
            r'"[^>]*>([^<]+)<', html_text,
        )
        if author_match:
            author = html_lib.unescape(author_match.group(1)).strip()
            for v in results:
                v.author = author

        if not results:
            print(f"  [警告] 搜索页解析到 0 个视频：mid={mid}")
        else:
            print(f"  [搜索页] mid={mid} 拿到 {len(results)} 个视频 (author={results[0].author})")
        return results

    # ---------- UP 主基础信息 ----------
    def get_user_info(self, mid: str) -> Optional[dict]:
        """拿 UP 主基础信息（昵称、签名等），用于校对。
        如果已经抓过视频并知道 author 就不必调这个。
        """
        url = (
            f"https://api.bilibili.com/x/space/wbi/acc/info?"
            + urllib.parse.urlencode({"mid": mid})
        )
        data = self.get_json(url, referer=f"https://space.bilibili.com/{mid}/")
        if not data or data.get("code") != 0:
            return None
        return data.get("data") or {}


def _parse_count(text: str) -> Optional[int]:
    """把 "1.2万"、"2345" 这种播放量字符串解析成 int"""
    if not text:
        return None
    text = text.strip().replace(",", "").replace(" ", "")
    m = re.match(r'^([\d.]+)\s*(万|w|W|亿)?', text)
    if not m:
        return None
    try:
        n = float(m.group(1))
        unit = m.group(2)
        if unit and unit in ("万", "w", "W"):
            n *= 1e4
        elif unit == "亿":
            n *= 1e8
        return int(n)
    except Exception:
        return None