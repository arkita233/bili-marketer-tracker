# B站营销号记录器 (bili-marketer-tracker)

> 自动识别 B站"标题党 / 矩阵号 / 营销号"的本地工具，附 Web 界面、关系图谱、数据导出与撤回机制。

[![Python](https://img.shields.io/badge/python-3.8%2B-blue)](https://www.python.org/) [![stdlib only](https://img.shields.io/badge/stdlib%20only-brightgreen)]() [![no FastAPI](https://img.shields.io/badge/no-FastAPI%2FFlask-orange)]()

---

## 目录

- [功能概览](#功能概览)
- [截图示意](#截图示意)
- [快速开始](#快速开始)
- [核心特性](#核心特性)
- [CLI 用法](#cli-用法)
- [Web 界面](#web-界面)
- [数据存储](#数据存储)
- [工作原理](#工作原理)
- [常见问题](#常见问题)
- [开发与扩展](#开发与扩展)
- [项目结构](#项目结构)
- [License](#license)

---

## 功能概览

| 模块 | 能力 |
|------|------|
| 🔍 **标题追踪** | 输入一个标题，自动找出所有发过相似标题的 UP 主（营销号候选） |
| 🆔 **UID 反查** | 输入一个 UP 主 UID，走 B站搜索页拿到该 UP 主推荐的前 8 个视频，再用每个标题反查同款矩阵号（不需要昵称） |
| 🔄 **以 UID 反查同款** | 在营销号列表/详情页一键以该 UID 为起点重新跑同款追踪（用于发现"这个号还在抄谁"） |
| 🕸 **关系图谱** | Canvas 力导向布局，节点=营销号、边=两营销号共同 BV 数，可拖拽 / 缩放 / 点击跳详情 |
| 💾 **参数持久化** | 阈值 / 页数存浏览器 localStorage，下次快速开始自动套用 |
| 🗑 **撤回机制** | 每个 run 唯一 ID，错搜一键撤销，精确还原数据库 |
| 📤 **数据导出** | CSV（带 UTF-8 BOM）/ JSON，支持按命中数 / 时间筛选 |
| 🌐 **Web 界面** | Dashboard / 列表 / 详情 / 跑任务 / 图谱 / 日志 / 统计，零依赖 stdlib |
| 💾 **本地 SQLite** | DB 文件缺失自动创建，单文件即可迁移 |

---

## 截图示意

```
┌────────────────────────────────────────┐
│ 📊 Dashboard                            │
│ ┌─────────┐ ┌─────────┐ ┌─────────┐    │
│ │ 营销号  │ │ 累计命中│ │ 搜索日志│    │
│ │   45    │ │   320   │ │   128   │    │
│ └─────────┘ └─────────┘ └─────────┘    │
│                                         │
│ 🚀 快速开始                             │
│ ┌──────────────┐ ┌──────────────┐     │
│ │ 📰 标题追踪  │ │ 🆔 UID 逆向  │     │
│ │ [_______]    │ │ [_______]    │     │
│ │ [追踪]       │ │ [反查]       │     │
│ └──────────────┘ └──────────────┘     │
└────────────────────────────────────────┘

┌────────────────────────────────────────┐
│ 🕸 关系图谱                              │
│  ┌────────────────────────────────┐     │
│  │   矩阵账号 A ─┬─ 矩阵账号 B    │     │
│  │              ├─ 矩阵账号 C      │     │
│  │              └─ 矩阵账号 D    │     │
│  │  矩阵账号 E                  │     │
│  │   │                           │     │
│  │   └── 矩阵账号 F                │     │
│  └────────────────────────────────┘     │
└────────────────────────────────────────┘
```

---

## 快速开始

### 1. 准备

仅依赖 Python 3.8+ 与 `lxml`（B站页面解析用）。不需要任何第三方 Web 框架。

```bash
# 克隆或下载
cd bili_marketer_tracker

# 验证环境
python3 --version     # ≥ 3.8
python3 -c "import lxml; print(lxml.__version__)"   # 应 ≥ 5.0
```

如果 `lxml` 没装：
```bash
pip install lxml
```

### 2. 命令行模式

```bash
# 最常用：搜一个标题，找出所有发过类似标题的 UP 主
python3 cli.py title "示例标题：某地突发新闻引发关注"

# UID 反查（推荐走这条路径）
python3 cli.py uid 123456

# 以某个已知营销号 UID 出发反查同款
python3 cli.py reverse 123456
```

### 3. Web 模式

```bash
python3 web.py
# 浏览器访问 http://localhost:8765
```

数据全部在本地 `marketer.db`，不会上传任何服务。

---

## 核心特性

### ✅ 未命中不入库
标题 / UID 模式下，如果反查找不到任何相似视频，原始 UP 主 / UID **不会被判断为营销号**，只会记一条搜索日志。

### ✅ DB 文件自动创建
`marketer.db` 在首次写入时自动创建，不需要手动初始化。

### ✅ 命中 BV 去重计数
- `hit_bvs`：唯一 BV 号集合，按 `avid` 去重（同一 BV 不重复）
- `hit_count = len(hit_bvs)` — 即"1 个 BV 算命中一次，同一个 BV 不重复计"
- 一次搜索（标题 A）命中的所有相似视频 BV → 发布这些 BV 的 UP 主 C/D 都收到这批 BV 作为本次命中凭据

### ✅ 一键撤回（按 run_id）
每次搜索有独立 `run_id`，撤回时**精确**移除该 run 贡献的 BV：
- 只移除"独占 BV"（其他 run 未贡献过）
- 多个 run 共享的 BV 保留，不影响其他次任务
- 自动清理关联的 `trigger_videos`、`search_log`

**适用场景**：发现某个标题污染了数据库？一键撤回这次搜索的整个影响。

### ✅ 关系图谱
- 节点 = 营销号（不画圆圈，只显示昵称）
- 边 = 两营销号共同 BV 数（细到 0.5px，但双层叠加保证可见）
- 拖拽 / 缩放 / 点击节点跳详情

### ✅ 参数持久化
跑任务页面（`/run`）的相似度阈值 / 搜索页数 → 一键"💾 保存"→ localStorage → 首页快速开始 / 列表反查按钮 / 详情反查按钮都自动沿用。

---

## CLI 用法

### `title` 标题模式

```bash
# 基本用法
python3 cli.py title "示例标题：某地突发新闻引发关注"

# 调阈值（越大越严格）+ 页数
python3 cli.py title "示例标题：某热门车型出现争议" --threshold 0.7 --pages 5

# 只看不存
python3 cli.py title "示例标题：某地发生突发事件" --dry-run

# 指定数据库
python3 cli.py --db /path/to/my.db title "示例标题"
```

| 参数 | 默认 | 说明 |
|------|------|------|
| `--threshold` `-t` | `0.55` | 相似度阈值 (0.2 ~ 0.95) |
| `--pages` `-p` | `1` | 搜索页数（每页 ~20 条） |
| `--dry-run` | - | 只看不存 |

### `uid` UID 模式

```bash
# 走 B站搜索页（uid:<mid>）拿到 UP 主推荐前 8 个视频，再每个标题反查
python3 cli.py uid 123456

# 调整参数
python3 cli.py uid 123456 --max-source 8 --pages 1 --threshold 0.6
```

| 参数 | 默认 | 说明 |
|------|------|------|
| `--threshold` `-t` | `0.6` | 相似度阈值 |
| `--max-source` `-m` | `8` | 使用源视频数（**B站搜索页推荐上限 8**） |
| `--pages` `-p` | `1` | 每个源标题搜索页数 |
| `--dry-run` | - | 只看不存 |

### `reverse` 以 UID 反查同款

```bash
# 以已知营销号 UID 为起点反查同款矩阵号（reverse_count +1）
python3 cli.py reverse 123456
```

适合："我已经知道这个号是营销号，它还在抄谁？"

### `list` 列出已记录营销号

```bash
# 默认按命中次数排序
python3 cli.py list

# 按最近命中 / 首次记录 / 昵称排序
python3 cli.py list --sort last_seen
python3 cli.py list --sort first_seen
python3 cli.py list --sort name

# 限制条数
python3 cli.py list --limit 50
```

### `show` 查看详情

```bash
python3 cli.py show 123456
# 输出：昵称、空间链接、首次/最近记录、命中次数、反查次数、触发视频列表、抽样标题
```

### `search` 搜索已记录

```bash
python3 cli.py search "关键词"
python3 cli.py search "另一个关键词"  # 匹配昵称/标题/mid
```

### `note` / `delete` 备注与删除

```bash
# 打备注
python3 cli.py note 123456 "典型矩阵号，每个视频重发 4 次"

# 删除
python3 cli.py delete 123456
```

### `stats` / `logs`

```bash
python3 cli.py stats       # 营销号总数 / 累计命中 / 缓存视频 / 日志数
python3 cli.py logs        # 最近 50 条搜索日志
```

### `export` 数据导出

```bash
# CSV（带 UTF-8 BOM，Excel 直接打开）
python3 cli.py export csv --out marketers.csv

# JSON
python3 cli.py export json --out marketers.json

# 筛选导出：仅高命中（≥ 5 次）
python3 cli.py export csv --filter high --min-hits 5 --out hot.csv

# 筛选导出：最近 7 天活跃
python3 cli.py export json --filter recent --recent-days 7 --out recent.json

# 输出到 stdout（管道友好）
python3 cli.py export csv > marketers.csv
python3 cli.py export json | jq '.[].mid'
```

---

## Web 界面

```bash
python3 web.py             # 默认 0.0.0.0:8765
python3 web.py --port 9000
```

### 页面导览

| 路径 | 功能 |
|------|------|
| `/` | **Dashboard**：核心统计 + 命中最多/最近命中 Top 5 + 📰标题快速开始 + 🆔UID 快速开始 |
| `/list` | 营销号列表（搜索/排序/分页），每行有"以该 UID 反查"按钮 |
| `/graph` | **关系图谱**：Canvas 力导向，节点=营销号，边=共同 BV 数 |
| `/show?mid=XXX` | 单个营销号详情：备注、命中 BV 号列表（去重）、触发视频、删除 |
| `/run` | 跑任务（标题模式/UID 模式），后台异步执行，可保存参数 |
| `/job?id=XXX` | 任务详情，结果实时刷新（运行中每 1.5s 自动 reload） |
| `/logs` | 搜索日志 + **可撤回运行列表**（一键撤回错搜） |
| `/stats` | 统计 + 导出入口 |
| `/export/csv` | 直接下载 CSV |
| `/export/json` | 直接下载 JSON |
| `/export/logs.json` | 下载完整搜索日志 |
| `/api/job?id=XXX` | JSON API：查任务状态 |
| `/api/runs` | JSON API：列出可撤回的运行 |
| `/api/graph?min_weight=N&max_nodes=M` | JSON API：图谱数据 |
| `/undo` | POST `{run_id}` 撤回一次搜索的所有影响 |

### 推荐工作流

1. **`/` Dashboard**：看整体统计，一眼判断健康度
2. **`/run` 标题模式**：输入一个争议标题 → 等任务完成 → 在 `/list` 看新增的矩阵号
3. **`/graph` 关系图谱**：发现两 UP 主是否共用 BV（互抄嫌疑）
4. **`/show?mid=XXX`**：单个矩阵号详情 → 点"反查"以它为起点再扫一遍
5. **`/logs`**：发现某次任务有问题（比如标题污染）→ 点"🗑 撤回"一键还原

### 参数持久化

跑任务页面（`/run`）修改阈值/页数后点"💾 保存本页参数到浏览器" → 之后所有入口都自动套用：
- 首页快速开始（标题/UID 两个按钮）
- 列表页"以该 UID 反查"按钮
- 详情页"反查"按钮

清除浏览器 localStorage 会重置。

---

## 数据存储

默认位置：`bili_marketer_tracker/marketer.db`

### 表结构（4 张）

**`marketers`** — 营销号主表

| 字段 | 类型 | 说明 |
|------|------|------|
| `mid` | TEXT PK | B站 UID |
| `name` | TEXT | 昵称 |
| `space_url` | TEXT | 空间链接 |
| `first_seen` / `last_seen` | INTEGER | 时间戳 |
| `hit_count` | INTEGER | 命中次数 = `len(hit_bvs)` |
| `reverse_count` | INTEGER | 被"以 UID 反查"调用的次数 |
| `hit_bvs` | TEXT (JSON) | 唯一 BV 集合（去重） |
| `sample_titles` | TEXT (JSON) | 抽样保存的标题 |
| `trigger_videos` | TEXT (JSON) | 触发它的来源视频（带 run_id） |
| `note` | TEXT | 用户备注 |

**`search_log`** — 搜索日志

| 字段 | 类型 | 说明 |
|------|------|------|
| `id` | INTEGER PK | 自增 |
| `run_id` | TEXT | 本次任务的唯一 ID（撤回用） |
| `ts` | INTEGER | 时间戳 |
| `mode` | TEXT | `title` / `uid` / `reverse` |
| `query` | TEXT | 用户输入 |
| `threshold` | REAL | 阈值 |
| `candidates` | INTEGER | 命中候选数 |
| `detail` | TEXT (JSON) | 详细候选列表 |
| `reverse_count` | INTEGER | 该 run 被反查的次数 |

**`marketer_bv_runs`** — BV 来源记录（撤回精确性的关键）

| 字段 | 类型 | 说明 |
|------|------|------|
| `mid` | TEXT | 营销号 UID |
| `bv` | TEXT | BV 号 |
| `run_id` | TEXT | 哪个 run 贡献的 |
| PK | (mid, bv, run_id) | 联合主键 |

**`video_index`** — 抓取过的视频缓存

### 备份/迁移

整个 `marketer.db` 就是一个 SQLite 文件，直接复制即可。

---

## 工作原理

```
┌────────────┐    ┌──────────────────────────┐    ┌──────────────┐
│  用户输入  │ →  │  B站 search.bilibili.com  │ →  │  SSR HTML    │
│  (title    │    │  /all?keyword=...        │    │  (无登录API) │
│   / uid)   │    └──────────────────────────┘    └──────┬───────┘
└────────────┘                                            │
                                                           ↓
                              ┌────────────────────────────┴────────────────────────┐
                              │  标题模式：按整个搜索返回的相似 BV 集合        │
                              │  UID 模式：按 uid:<mid> 拿推荐 8 个视频，       │
                              │           每个再按其标题搜相似 BV 集合        │
                              └────────────────────────────────────────────────────┘
                                                           │
                                                           ↓
                                                    ┌──────────────┐
                                                    │  相似度匹配  │
                                                    └──────┬───────┘
                                                           │
                                                           ↓
                              ┌────────────────────────────────────────────────────┐
                              │  按 mid 聚合 → 批量入库                             │
                              │  hit_bvs += 本轮 BV（去重）                       │
                              │  hit_count = len(hit_bvs)                         │
                              │  trigger_videos += 采样（带 run_id）              │
                              └────────────────────────────────────────────────────┘
```

### 标题相似度算法

`similarity.py` 实现，4 个互补维度加权：

| 维度 | 权重 | 说明 |
|------|------|------|
| **bigram Jaccard** | 45% | 局部短语重合度，对营销号改写最鲁棒 |
| **char SequenceMatcher** | 25% | 字符级全局序列相似度 |
| **token Jaccard** | 20% | 词级语义重合（自实现的 CJK 滑窗分词） |
| **LCS** | 10% | 最长公共子串占比 |

外加一个"短查询被长候选包含"的子串覆盖加成。

阈值建议：
- **0.55 ~ 0.65**：宽松，会召回一些同话题但不同表述的（"宁滥勿缺"）
- **0.70 ~ 0.80**：严格，基本只保留"换汤不换药"的洗稿

### 走搜索页 SSR 而非 API 的原因

B站 `x/space/wbi/arc/search` 接口对未登录用户返回 `-352` 风控错误，且 WBI 签名算法会不定期更新。
`search.bilibili.com/all` 是公开 SSR 页面，不需登录、也不需签名，**稳定可靠**。

---

## 常见问题

### 撤回后数据看起来变少了？

撤回某个 run 时，**只删除该 run 独占贡献的 BV**（其他 run 也贡献过同一 BV 的会保留）。
如果发现 hit_count 变 0，说明该 UP 主的所有 BV 都来自被撤回的那个 run。

### UID 模式为什么只搜 8 个视频？

B站搜索页 `uid:<mid>` 的 UP 主推荐区只展示前 8 个视频，这是 B站官方限制，不是工具限制。

### 阈值该选多少？

从 0.55 开始，看结果再调：
- 太多噪声 → 提高阈值（如 0.65）
- 漏掉同义改写 → 降低阈值（如 0.45）
- 推荐流程：先用 0.55 跑 → 看抽样命中 → 调阈值 → 再跑

### 进度条直接跳到 100%？

早期版本有这个问题。现在每个 mode 都按 `fetching / matching / saving` 三阶段分步推进，progress 平滑从 0 增长到 total。如果还出现，可能是浏览器没刷新（强制刷新 Ctrl+Shift+R）。

### DB 文件被标题污染怎么办？

1. 去 `/logs` 页面找到那次搜索的 run_id
2. 点"🗑 撤回"
3. 数据库自动还原（被该 run 独占贡献的 BV 全部清除）

或者 CLI：
```bash
# 先查 run_id
sqlite3 marketer.db "SELECT run_id, ts, mode, query FROM search_log ORDER BY id DESC LIMIT 10;"
# 然后通过 Web /logs 撤回（暂未提供 CLI undo 子命令）
```

---

## 开发与扩展

### 替换搜索引擎

`crawler.py` 内的 `BiliClient.search_videos_by_keyword()` 是所有搜索的入口。换成 Google / 微博 / 抖音只需替换这一个方法。

### 自定义相似度算法

`similarity.py` 的 `find_similar(query, candidates, threshold)` 接受任意 `(avid, title)` 列表 + 阈值，返回 `[{"avid", "score", "char", "token", "bigram", "lcs", "contain"}]` 列表。

### 数据库 schema 升级

在 `Storage.__init__` 的 `_ALTERS` 列表加 `ALTER TABLE ... ADD COLUMN ...`，老库首次启动会自动应用。

### 添加新的 mode

1. 在 `tracker.py` 加 `track_by_xxx()` 方法
2. 在 `web.py` 加 `/run/xxx` endpoint 和处理分支
3. 在 `cli.py` 加 `xxx` 子命令

---

## 项目结构

```
bili_marketer_tracker/
├── cli.py             # CLI 入口
├── web.py             # Web 后端（stdlib http.server）+ 内嵌 HTML/CSS/JS
├── tracker.py         # 主流程编排（title / uid / reverse）
├── crawler.py         # B站搜索页 HTML 解析
├── similarity.py      # 标题相似度算法（bigram + char + token + LCS）
├── storage.py         # SQLite 存储（4 张表 + 撤回机制）
├── exporter.py        # CSV / JSON 导出
├── README.md          # 本文档
├── requirements.txt    # 依赖（仅 lxml）
└── marketer.db        # 数据（首次运行时自动创建）
```

### 依赖

- Python 3.8+
- `lxml >= 5.0` — B站页面 HTML 解析
- 标准库：`urllib`, `sqlite3`, `http.server`, `difflib`, `re`, `json`, `uuid`

**不需要**：requests / flask / fastapi / Django / 任何 Web 框架

### 运行要求

- **纯本地**：不连接任何外部服务（除了 B站本身）
- **不需要登录**：工具用的全是 B站公开页面
- **限速**：默认 1.5 秒/请求，对单 IP 友好
- **不写数据到 B站**：纯爬虫 + 解析，不会发评论/点赞/上传

---

## 反爬说明

- 工具仅做 B站公开页面解析，不登录、不上传数据
- 自动维护 cookie jar，限速 1.5 秒/请求，对单 IP 友好
- 412 / 429 风控触发时会自动长退避（8 秒 + 抖动）
- 走的是 B站搜索页 SSR（公开页面），避开 API 风控

---

## 已知局限

- **Web 是纯本地 stdlib 实现**：没有用户系统、没有 HTTPS，**只在内网/本机用**
- **关系图谱节点数**：超过 200 时布局会很挤，建议用 `min_weight` 过滤弱关联
- **批量任务耗时长**：一次 uid 模式 + 8 个源视频 + 1 页搜索 ≈ 9 次请求，按 1.5 秒/请求 ≈ 15 秒
- **B站搜索结果有上限**：单关键词最多 ~50 个不同视频

---

## License

MIT — 随意使用，但请遵守 B站用户协议，不要用于商业爬虫或骚扰创作者。

---

## 致谢

- B站 WBI 签名算法研究：[SocialSisterYi/bilibili-API-collect](https://github.com/SocialSisterYi/bilibili-API-collect)
- 标题相似度参考：[difflib](https://docs.python.org/3/library/difflib.html) + 自实现 CJK 分词
