"""
标题相似度引擎。
营销号的特点：实质内容一致、措辞/标点/顺序略有变化。

策略：四个互补的相似度 → 加权综合
- char_seq_ratio: SequenceMatcher，处理错别字、改标点
- token_jaccard:  词集 Jaccard，处理换序、增删少量词
- bigram_jaccard: 字符 bigram Jaccard，捕捉局部短语
- lcs_ratio:      最长公共子串占比，对"截取片段"鲁棒

不使用 jieba 等外部分词（环境装不上），改用一个简单的"中文 + 数字 + 英文"
分词启发式：对中文按 2~4 字滑动窗口切词（覆盖常见营销号短语）。
"""
from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher
from typing import Iterable


# ============== 文本预处理 ==============

# 营销号常见装饰词（去除以减少噪声）
STOPWORDS = {
    "【", "】", "(", ")", "（", "）", "[", "]", "!", "！", "?",
    "？", ",", "，", ".", "。", ":", "：", ";", "；", "'", "'",
    "\"", "\"", "、", "…", "—", "-", "_", "~", "/", "\\",
    " ", "\t", "\n", "\r",
    "#", "@", "$", "%", "^", "&", "*", "+", "=",
}

# 一些对营销号判断没用的填充词
NOISE_TERMS = {
    "原创", "转载", "高清", "完整版", "完整", "最新", "全集",
    "视频", "解说", "推荐", "热门", "今日", "刚刚", "速看",
    "突发", "现场", "曝光", "独家", "揭秘", "爆料", "速报",
    "字幕", "中字", "CC", "1080P", "4K", "HD",
}


def normalize_title(title: str) -> str:
    """基础归一化：去 HTML 实体残留、统一全角半角、去多余空白"""
    if not title:
        return ""
    t = unicodedata.normalize("NFKC", title)
    # 去掉常见的"全集 第X集"这类尾部
    t = re.sub(r'[\s_]+', ' ', t).strip()
    return t


def strip_noise(title: str) -> str:
    """去装饰符号 + 噪声词"""
    t = title
    for w in STOPWORDS:
        t = t.replace(w, " ")
    # 去掉噪声词（保留空格分词）
    for w in NOISE_TERMS:
        t = re.sub(rf'\b{re.escape(w)}\b', ' ', t, flags=re.IGNORECASE)
    t = re.sub(r'\s+', ' ', t).strip()
    return t


# ============== 分词 ==============

def _is_cjk(ch: str) -> bool:
    return '\u4e00' <= ch <= '\u9fff' or '\u3400' <= ch <= '\u4dbf'


def _cjk_runs(text: str) -> list[tuple[int, int]]:
    """返回所有连续 CJK 段"""
    runs = []
    start = None
    for i, ch in enumerate(text):
        if _is_cjk(ch):
            if start is None:
                start = i
        else:
            if start is not None:
                runs.append((start, i))
                start = None
    if start is not None:
        runs.append((start, len(text)))
    return runs


def tokenize(text: str) -> list[str]:
    """简易分词：
    - CJK 段：滑窗切 2/3/4 字
    - 英文/数字段：整体作为一个 token（>=2 字符）
    - 标点/空白作为分隔符
    """
    if not text:
        return []
    tokens: list[str] = []
    runs = _cjk_runs(text)
    for s, e in runs:
        seg = text[s:e]
        L = len(seg)
        for n in (2, 3, 4):
            for i in range(0, L - n + 1):
                tokens.append(seg[i:i+n])
    # 英文/数字段
    for m in re.finditer(r'[A-Za-z0-9]+', text):
        tok = m.group(0).lower()
        if len(tok) >= 2:
            tokens.append(tok)
    return tokens


# ============== 相似度算法 ==============

def char_seq_ratio(a: str, b: str) -> float:
    """字符级 SequenceMatcher，0~1"""
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def jaccard(a: Iterable, b: Iterable) -> float:
    sa, sb = set(a), set(b)
    if not sa and not sb:
        return 0.0
    inter = sa & sb
    union = sa | sb
    return len(inter) / len(union) if union else 0.0


def token_jaccard(a: str, b: str) -> float:
    return jaccard(tokenize(a), tokenize(b))


def bigrams(s: str) -> set[str]:
    s = re.sub(r'\s+', '', s)
    if len(s) < 2:
        return {s} if s else set()
    return {s[i:i+2] for i in range(len(s) - 1)}


def bigram_jaccard(a: str, b: str) -> float:
    return jaccard(bigrams(a), bigrams(b))


def lcs_length(a: str, b: str) -> int:
    """最长公共子串长度（连续）"""
    if not a or not b:
        return 0
    m, n = len(a), len(b)
    if m * n > 400_000:  # 太长就别算了
        return 0
    dp = [0] * (n + 1)
    best = 0
    for i in range(1, m + 1):
        new = [0] * (n + 1)
        for j in range(1, n + 1):
            if a[i-1] == b[j-1]:
                new[j] = dp[j-1] + 1
                if new[j] > best:
                    best = new[j]
        dp = new
    return best


def lcs_ratio(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    L = lcs_length(a, b)
    return L / min(len(a), len(b))


# ============== 综合 ==============

def combined_similarity(query: str, candidate: str) -> dict:
    """综合相似度，返回分项 + 总分（0~1）"""
    q = normalize_title(query)
    c = normalize_title(candidate)
    # 先粗判：长度差异过大（< 30% 或 > 300%）直接低分
    la, lb = len(q), len(c)
    if la == 0 or lb == 0:
        return {"score": 0.0, "char": 0.0, "token": 0.0, "bigram": 0.0, "lcs": 0.0}
    if min(la, lb) / max(la, lb) < 0.25:
        return {"score": 0.0, "char": 0.0, "token": 0.0, "bigram": 0.0, "lcs": 0.0}

    # 去噪后再算一遍
    qn = strip_noise(q)
    cn = strip_noise(c)
    if not qn or not cn:
        return {"score": 0.0, "char": 0.0, "token": 0.0, "bigram": 0.0, "lcs": 0.0}

    cs = char_seq_ratio(qn, cn)
    tj = token_jaccard(qn, cn)
    bj = bigram_jaccard(qn, cn)
    lr = lcs_ratio(qn, cn)

    # 加权：bigram 权重最高（局部短语，对营销号改写鲁棒），
    #      然后是 char（全局序列），然后 token、lcs
    base = 0.45 * bj + 0.25 * cs + 0.20 * tj + 0.10 * lr

    # 子串覆盖：处理“用户输入一个片段标题”场景
    # 短查询的所有 bigram 是不是都被候选覆盖？
    q_bi = bigrams(qn)
    c_bi = bigrams(cn)
    coverage = (len(q_bi & c_bi) / len(q_bi)) if q_bi else 0.0
    containment = coverage  # 当查询较短时，coverage 接近 1 表示几乎完全包含

    # 如果查询是候选的子串（containment 接近 1 且 lr 较高）加分
    if coverage >= 0.85 and lr >= 0.5:
        score = max(base, 0.55 + 0.4 * lr)
    else:
        score = base

    return {
        "score": round(score, 4),
        "char": round(cs, 4),
        "token": round(tj, 4),
        "bigram": round(bj, 4),
        "lcs": round(lr, 4),
        "contain": round(containment, 4),
    }


def find_similar(
    query: str,
    candidates: list[tuple[str, str]],   # [(avid, title), ...]
    threshold: float = 0.55,
    top_k: int | None = None,
) -> list[dict]:
    """在候选标题中找出与 query 相似度 >= threshold 的项，按分数倒序"""
    out = []
    for avid, title in candidates:
        sim = combined_similarity(query, title)
        if sim["score"] >= threshold:
            out.append({"avid": avid, "title": title, **sim})
    out.sort(key=lambda x: x["score"], reverse=True)
    if top_k:
        out = out[:top_k]
    return out