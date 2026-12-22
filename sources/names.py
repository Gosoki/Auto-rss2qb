"""番名像不像：标题里写的名字，和 bgm 条目（或另一批标题）的名字，是不是同一部作品。(R45)

【为什么单独要这一问】识别靠"搜 bgm，放送日对得上就取第一个"。纯罗马音的搜索词以前不核对名字，
同季恰好有别的番、而真正那部 bgm 没收或排在后面时，就绑到了毫不相干的番上；番名对照又只登记一次，
此后那个名字的每一集都落进去（真库 #123 / #135 / #146）。

2026-12 生产库 258 个番名对各自所绑条目（中文名 + 原名 + 别名）打分：认对的 255 个最低 0.39、其次 0.47，
混进去的 3 个是 0 / 0 / 0.29；任意错配 4.2 万对里到 0.4 的只有万分之四，都是同系列或译名真有重叠的。
分不开同一系列的不同作品（假面骑士 MY-TH × ZZZ 有 0.75）—— 那靠放送日和集号，不靠名字。
"""
import re
import unicodedata
from functools import lru_cache

from sources.parse import strip_season, t2s

_MARKS_RE = re.compile(r"[̀-ͯ]")          # 拉丁字母的附加符号（Tōgen → Togen）；假名的浊点不在这一段
_RUN_RE = re.compile(r"[a-z0-9]+|[^a-z0-9]+")


@lru_cache(maxsize=8192)
def _grams(name: str) -> frozenset:
    """名字切成片段：汉字假名两个一切，拉丁字母数字四个一切（两个一切的话，罗马音谁跟谁都有重叠）。季标记先剥掉。"""
    s = strip_season(name) or name
    s = unicodedata.normalize("NFKC", _MARKS_RE.sub("", unicodedata.normalize("NFKD", s)))
    s = re.sub(r"[\W_]+", "", t2s(s).casefold())
    out = set()
    for run in _RUN_RE.findall(s):
        k = 4 if run.isascii() else 2
        out |= {run[i:i + k] for i in range(max(1, len(run) - k + 1))}
    return frozenset(out or ({name} if name.strip() else ()))      # 纯符号的番名（『△』）：整串当一个片段


def name_score(ours, theirs) -> float:
    """两组名字里最像的那一对有多像（0..1，片段的 Dice 系数）。有一边是空的给 0。"""
    best = 0.0
    for a in ours:
        ga = _grams(a or "")
        for b in theirs:
            gb = _grams(b or "")
            if ga and gb:
                best = max(best, 2 * len(ga & gb) / (len(ga) + len(gb)))
    return best
