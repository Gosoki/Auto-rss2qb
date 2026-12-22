"""Mikan（蜜柑计划）整合：① 全站 RSS 发现源（周更番，MikanSource）；② 季度剧场版/OVA 发现（catalog）。

① RSS 源：抓 Mikan Classic 全站 feed，产出标准条目交主流程（默认『待人工确认』）。噪声大，可在
   『订阅源』页给该组填字幕组白名单收窄（SourceGroup.subgroups）。
   info_hash 从剧集页链接（/Home/Episode/<hash>）取，与 nyaa 精确对齐去重。

② 季度剧场版/OVA：周更番走 RSS，剧场版/OVA 不适合，改用 Mikan 季度浏览页发现：
   /Home/BangumiCoverFlowByDayOfWeek?year=..&seasonStr=..  按放送星期分块 + 末尾『剧场版/OVA』桶。
   拿到番组 id → 详情页取 bgm.tv/subject/<id> → /RSS/Bangumi?bangumiId=<id> 取全部种子。
   季度/规范名一律由 bgm 定（识别用 bgm）；Mikan 只负责『发现有哪些』+『提供种子』。
"""
import html
import logging
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import asyncio

import feedparser
import httpx

import config
from services import fetch
from sources.base import (_HEX40_RE as _BASE_HEX40, ParsedItem, RssSource,
                          warn_if_not_a_feed)
from sources.parse import SEASON_CN, _is_skip_block, candidate_names, clip_title, parse_title, quarter_of

log = logging.getLogger("autorss")

# 季度浏览页里『非星期』块的标签关键词 → 视作剧场版/OVA 桶
_MOVIE_LABELS = ("剧场", "劇場", "OVA", "OAD", "OAV", "特别", "スペシャル", "SP")
_DOW_SPLIT_RE = re.compile(r'<div class="sk-bangumi" data-dayofweek="\d+">')
# 【只找起点，收尾用 str.find —— 别让正则去找 `</div>`】(R32)
# 原来是 `id="data-row-\d+"[^>]*>\s*(.*?)\s*</div>` 带 re.S：块里没有 `</div>` 时，
# **每一个** `id="data-row-` 起点都要让 `.*?` 一路扫到块尾才判失败，再退回下一个起点重来
# —— O(起点数 × 块长度)。实测（畸形块，块内无 `</div>`）：
#     2000 个起点 / 37 KB  →  2.57 秒
#     8000 个起点          →  24.4 秒
# 而页面大小仍在 `fetch.get_text` 的 16 MB 上限之内，两道现有的闸都不覆盖这种形状；
# `_parse_movie_bucket` 又是**跑在事件循环上的同步函数** —— 冻住期间 Web UI 不响应、
# qB 同步不跑、交付协程不动、看守协程探不了库。
#
# 【为什么不是把 `(.*?)` 收窄成 `([^<]*?)`】实测**没用**：外层每个起点仍要重试一遍
# （8000 起点上 24.4 秒 → 38.7 秒，反而更慢），而且它会让
# `<div id="data-row-5"><span>剧场版</span></div>` 这种带内层标签的写法从"取到"变成"取不到"。
# 改成"正则只找起点、`str.find` 找收尾"：两步都是线性，且捕获内容与旧写法**逐字相同**
# （包括内层标签那种），行为零变化。
_ROW_START_RE = re.compile(r'id="data-row-\d+"[^>]*>')
# 【href 到 title 之间限 512 个字符】写成 `[^>]*?` 时与上面是同一个形状：一串没有 > 也没有 title= 的
# `/Home/Bangumi/1" `，每个起点都扫到块尾才失败，平方增长（400 KB 卡 31 秒）。512 是结构上限不是业务阈值：
# 真实页 href 与 title 相隔 33 个字符，整个 <a> 标签最长 399 个；超过的那一条会取不到。
_BANGUMI_RE = re.compile(r'/Home/Bangumi/(\d+)"[^>]{0,512}?title="([^"]*)"')
_BGM_RE = re.compile(r'bgm\.tv/subject/(\d+)')
_HASH_FROM_LINK_RE = re.compile(r'/Home/Episode/([0-9a-f]{40})')
_HEX40_RE = _BASE_HEX40      # 复用 sources/base 里那一份，别各自留一个拷贝   # info_hash 校验（每条种子热路径，预编译）


def _hash_from_link(link: str) -> str:
    """从剧集页链接取 info_hash：优先 /Home/Episode/<40hex>，退回取末段。"""
    m = _HASH_FROM_LINK_RE.search(link or "")
    if m:
        return m.group(1)
    return (link or "").rstrip("/").rsplit("/", 1)[-1].strip().lower()


def _enclosure(entry) -> str:
    for enc in entry.get("enclosures", []) or []:
        if enc.get("href"):
            return enc["href"]
    for link in entry.get("links", []) or []:
        if link.get("rel") == "enclosure" and link.get("href"):
            return link["href"]
    return ""


# ---------------- ① 全站 RSS 发现源 ----------------

class MikanSource(RssSource):
    """Mikan 的 RSS 源。除了下面这几样，全部逻辑在 RssSource 里（见那里的说明）。"""

    site = "mikan"
    # Mikan 的 pubDate 【不带时区】（实为北京时间 UTC+8），而 feedparser 一律按 GMT 解释。
    # 这条知识以前存在 core/engine.py 的 _SITE_TZ 字典里——那是全项目唯一一处
    # "新增一个源时漏改了不会报错、只是发布时间整天错"的地方，现在收回源自己身上。
    TZ = timezone(timedelta(hours=8))

    def __init__(self, name: str = "Mikan", rss_url: str = "",
                 policy: str = "review", priority: int = 0, subgroups: list | None = None,
                 title_filter: list | None = None):
        # 只为一件事覆写：rss_url 留空时回落到全站 Classic feed（nyaa 没有这个概念）。
        #
        # 【与 nyaa 的不对称是有意的，但要提醒】nyaa 的空 feed 是个事故（拼不出用户名 → 全站
        # firehose），所以那边直接 raise；而 Mikan 的全站 feed 是一个【正当配置】——
        # 本项目默认种入的 Mikan 组用的就是它，配的是 review 策略（人工确认后才下）。
        # 真正危险的组合是"空 feed + auto 策略"：那等于自动下载整个 Mikan。
        # UI 两道闸已经不让存空 feed 了，这里是给直接改库/老数据留的一句提醒。
        if not rss_url and policy == "auto":
            log.warning("源组『%s』没填 feed，将订阅 Mikan 全站，而策略是【自动下载】——"
                        "这几乎肯定不是你想要的，去『订阅源』页填上 feed 或改成人工审核", name)
        super().__init__(name, rss_url or config.MIKAN_RSS_URL, policy, priority,
                         subgroups, title_filter)

    def _hash_of(self, entry) -> str:
        return _hash_from_link(entry.get("link", ""))

    def _url_of(self, entry) -> str:
        return _enclosure(entry)


# ---------------- ② 季度剧场版/OVA 发现（catalog） ----------------

def make_client() -> httpx.AsyncClient:
    """给编排层用的共享 client（一次发现批量复用连接 + 代理设置）。"""
    # 传 MIKAN_BASE：自建 Mikan 镜像常写成局域网 IP，PROXY_SKIP_INTERNAL 靠它认出来
    return httpx.AsyncClient(**config.http_client_kwargs(url=config.MIKAN_BASE))


def mikan_search_url(query: str) -> str:
    """Mikan 搜索 RSS：/RSS/Search?searchstr=<关键词>。补齐(backfill)用；返回 /Home/Episode/<hash>
    格式，MikanSource._parse / _hash_from_link 直接吃。"""
    return f"{config.MIKAN_BASE}/RSS/Search?searchstr={quote(query)}"


def season_cn(quarter_letter: str) -> str:
    """季度字母 A/B/C/D → Mikan 季名 冬/春/夏/秋。"""
    return SEASON_CN.get(quarter_letter, "")


def _parse_movie_bucket(htm: str) -> list[tuple[str, str, str]]:
    """从季度浏览页 HTML 抽剧场版/OVA 块：返回 [(mikan_id, 展示名, 桶标签)]。

    只认标签命中 _MOVIE_LABELS 的块（剧场版/OVA），跳过 7 个星期块。
    """
    out, seen = [], set()
    for blk in _DOW_SPLIT_RE.split(htm)[1:]:
        label = _row_label(blk)
        if not any(k in label for k in _MOVIE_LABELS):
            continue
        for m in _BANGUMI_RE.finditer(blk):
            mid = m.group(1)
            if mid not in seen:
                seen.add(mid)
                out.append((mid, html.unescape(m.group(2)).strip(), label))
    return out


def _row_label(blk: str) -> str:
    """块里第一个 `id="data-row-N"` 元素的文本（取不到回空串）。理由见 `_ROW_START_RE`。"""
    m = _ROW_START_RE.search(blk)
    if not m:
        return ""
    end = blk.find("</div>", m.end())
    if end < 0:
        return ""
    return html.unescape(blk[m.end():end]).strip()


async def discover_movie_bucket(client, year: int, season_letter: str) -> list[tuple[str, str, str]]:
    """某季度（year + A/B/C/D）Mikan 剧场版/OVA 桶：[(mikan_id, 展示名, 桶标签)]。"""
    scn = season_cn(season_letter)
    if not scn:
        return []
    url = (f"{config.MIKAN_BASE}/Home/BangumiCoverFlowByDayOfWeek"
           f"?year={year}&seasonStr={quote(scn)}")
    htm = await fetch.get_text(client, url, gzip_ok=True)
    return _parse_movie_bucket(htm)


async def fetch_detail(client, mikan_id: str) -> int | None:
    """Mikan 番组详情页 → bgm_id（取不到返回 None）。剧场版只需 bgm 精确联动键，不接字幕组白名单。"""
    htm = await fetch.get_text(client, f"{config.MIKAN_BASE}/Home/Bangumi/{mikan_id}", gzip_ok=True)
    bm = _BGM_RE.search(htm)
    return int(bm.group(1)) if bm else None


async def fetch_bangumi_torrents(client, mikan_id: str) -> list[ParsedItem]:
    """某 Mikan 番组的全部种子（各版本/字幕组）→ ParsedItem 列表。

    剧场版/OVA 常无规范集号，episode 允许 -1/-2；不做批量/字幕组过滤（剧场版逐版本人工挑着下）。
    """
    url = f"{config.MIKAN_BASE}/RSS/Bangumi?bangumiId={mikan_id}"
    content = await fetch.get_bytes(client, url, gzip_ok=True)   # 带上限+总超时，理由同 RssSource.fetch
    # 【解析丢线程，同 RssSource.fetch】Mikan 的 /RSS/Bangumi 返回该番组【全部历史种子】，
    # 长寿番组实测 3.2MB / 4193 条：feedparser + 逐条 parse_title 是纯 CPU 的同步代码，
    # 连续占住事件循环好几秒（980KB/4000 条这个量级实测就已经 1.45 秒）。
    # 剧场版整年扫描会对桶里每一部都调它，累计起来页面整段没反应。
    return await asyncio.to_thread(_parse_bangumi_feed, content, mikan_id)


_TWO_BLOCKS_RE = re.compile(r"^\s*[\[【]([^\]】]*)[\]】]\s*[\[【]([^\]】]*)[\]】]")


def _movie_group(raw_title: str, group: str) -> str:
    """剧场版标题最前面是『4K』『合集』这类标签时，字幕组写在第二块：『[4K][DBD-Raws][名侦探柯南…]』。
    只在这条路径修来源名：剧场版的来源只用来显示和分组。番剧那边不能照搬 —— 没写组名的『[4K][某番] - 03』
    会把番名当成组名吃掉，番名为空的种子直接被丢。"""
    m = _TWO_BLOCKS_RE.match(raw_title)
    return m.group(2).strip() if m and m.group(2).strip() and _is_skip_block(m.group(1)) else group


def _parse_bangumi_feed(content: bytes, mikan_id: str) -> list[ParsedItem]:
    """把番组 feed 解析成 ParsedItem 列表。**纯 CPU、不碰 DB**，故可整段丢线程。"""
    feed = feedparser.parse(content)
    # 【与 RssSource.fetch 同口径，判据只此一份】这是本文件的【第三条】RSS 解析路径——
    # 番剧那两条已经合并进 RssSource，它因为语义不同（剧场版不过滤、允许 -1/-2 集号）留在这里，
    # 所以那次合并修好的几件事要手动同步过来。判据一旦各写各的就一定会再漂一次，
    # 故抽成 base.warn_if_not_a_feed（"bozo 不够、要连 version 一起看"的理由写在那里）。
    warn_if_not_a_feed(feed, f"Mikan 番组 {mikan_id} 的种子 Feed")
    items: list[ParsedItem] = []
    for entry in feed.entries:
        try:
            raw_title = clip_title(entry.title)   # 第三方标题，先截长（理由见 parse.clip_title）
            info_hash = (_hash_from_link(entry.get("link", "")) or "").strip().lower()
            if not _HEX40_RE.fullmatch(info_hash):
                continue
            group, anime_title, season, episode = parse_title(raw_title)
            group = _movie_group(raw_title, group)
            download_url = _enclosure(entry)
            if not download_url:
                continue
            release_time = None
            pp = entry.get("published_parsed")
            if pp:
                release_time = datetime(*pp[:6])
            quarter = quarter_of(release_time) if release_time else ""
            items.append(ParsedItem(
                info_hash=info_hash,
                raw_title=raw_title,
                anime_title=anime_title,
                season=season,
                episode=episode,
                quarter=quarter,
                release_time=release_time,
                download_url=download_url,
                source=group or "Mikan",
                site="mikan",
                priority=0,          # 剧场版逐版本人工挑，不参与优先级选择（policy 不落 MovieTorrent，故不设）
                search_names=candidate_names(raw_title),
            ))
        except Exception as e:
            # 【兜底自己不能再抛】同 RssSource._parse：条目畸形到连 .get 都没有时，
            # 处理器自己炸掉，异常逃出去掀翻整轮扫描——而这个 except 的全部意义就是别让一条坏条目连累其余。
            try:
                what = str(entry.get("title", "?"))[:80]
            except Exception:
                what = repr(entry)[:80]
            log.error("Mikan 剧场版种子解析失败: %s: %s - %s", type(e).__name__, e, what)
    return items
