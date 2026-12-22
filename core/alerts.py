"""各类『只报不改』的巡检发现，以及用户对它们点的『知道了』。

【这个模块为什么存在】`core/anime.py` 里的各个 `suspect_*` 只回答"现在有哪些发现"，
而横幅文案长在 `pages/anime.py`、推送长在 `sweep_alerts`。要让"已读"同时在这三处生效，
就得有一个地方同时管住【判据 → 文案 → 已读过滤】。散在三处的话，"同一个决定只落一处"
（本项目第①号缺陷形状）是必然的：R35 的评审已经实测出一例 ——
已读只作用在仪表盘上时，手机每 6 小时照旧响一次。

【一条发现拆成两半】
  · `ident`（身份）—— 这是"哪一条发现"。变了＝另一条发现，本来就该重新显示。
  · `fact` （事实指纹）—— 这是"当时是什么情况"。与此刻逐字不等就**复活**，
    并且因为它是 `k=v;k=v` 的人话串，还能逐字段讲出"你读过之后，什么变了"。

【身份里为什么要带 created_at 而不是只用 id】SQLite 的整型主键是 rowid，模型里
`id: int | None = Field(primary_key=True)` 生成的是**不带 AUTOINCREMENT** 的
INTEGER PRIMARY KEY —— 删掉最大号那行之后 id 会被回收（实测：插 1/2/3、删 3、再插，
新行拿到的就是 3）。而"删掉一条番"在番剧表里是个现成的按钮。只按 id 认身份的话，
一条**全新的、完全不同的**发现会被上一条的已读静默吃掉 —— 那是"不可见"，
本项目最不能接受的一类。

【为什么用 created_at.isoformat() 而不是 .timestamp()】两个坑，R35 的评审都在真库上复现过：
  · `created_at` 是 `datetime.now()` 产的 **naive** 值，naive 的 `.timestamp()` 按**当前时区**
    解释。同一行同一个库，UTC / Asia/Shanghai / America/New_York 各算出一个不同的数 ——
    主机改一次时区、或迁到 TZ 不同的宿主上，数据一行没动而全部已读复活。
  · `int(...)` 截到整秒，而同秒是生产的真实形状（真库 100 部番只占 97 个不同的秒），
    于是"同秒删除+重建"会撞出逐字相同的身份。
  isoformat 带微秒、且就是库里存的那个字面量，两个坑都不沾。

【事实指纹里为什么全是原始位、没有展示串】`a_state` 那种三态串（追番中/已忽略/超期忽略·待确认）
**不是单射**：`(confirmed=0, rejected=0)` 与 `(0,1)` 都映成"超期忽略/待确认"，
而横幅尾巴那句「其中『X』已被忽略，它下面的集不会下载」只读 `rejected`。
用展示串当指纹，"那部番从待确认掉成超期忽略"（它下面的集从此一集都不会被下）这件真事
一个字都不动。所以指纹一律吃 `(confirmed, rejected)` 的原始两位。
`confirmed` 尤其不能漏：它在入库链路上是**自动**升的（见 core/anime 的自动升确认分支），
一对"待确认+待确认"的重复番被读过之后会被后台各自升成追番中 —— 那正是危险变真的一刻。
"""
import config
import logging
from datetime import datetime

from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from core import anime as _anime
from db import get_session
from db.models import AlertAck

log = logging.getLogger("autorss")

# 各类的键与人话名。加一类要同时在 `_BUILD` 里给出判据与构造式（产出 ident/fact/text），
# 下面 `scan()` 的断言会逼着你补齐。
KINDS = {"dup": "同一部番被拆成两条", "mva": "番剧与剧场版重号", "wrb": "绑定看着不对", "mix": "混进了别的作品",
         "ign": "超期忽略但还在更新", "rer": "同号新集被当成旧集", "two": "两套集号同时在下",
         "lag": "锁定源落后", "cont": "下一部分接着编号"}


def _tag(row_id, created_at) -> str:
    """一行的身份原子：`id@出生时刻`。理由见模块 docstring。"""
    return f"{row_id}@{created_at.isoformat() if created_at else '-'}"


def _bits(confirmed, rejected) -> str:
    """订阅态的**原始两位**。别换成展示串，理由见模块 docstring。"""
    return f"{int(bool(confirmed))}{int(bool(rejected))}"


def _eps_str(eps) -> str:
    """集号集合 → `1,2,3` 的排序串。

    【有意不做区间压缩】压缩（`1-8,12`）更短，但那是自己写的编码、要自己证单射；
    而这里的值只有几十个数，逗号串既单射又能直接念给用户听。
    """
    return ",".join(str(int(e)) for e in sorted(eps))


# ── 各类的 身份 / 事实 / 文案 ──────────────────────────────────────────────
# 文案放这里（而不是留在 pages/anime.py）是因为它要被用在三个地方：横幅、已读列表里的存档、
# 以及将来任何一处想说"这条发现是什么"的地方。留在页面里的话，已读列表就得抄第二遍。

def _dup(d: dict) -> dict:
    tail = ("；其中『%s』已被忽略，它下面的集不会下载"
            % (d["a_name"] if d["a_rejected"] else d["b_name"])
            if (d["a_rejected"] or d["b_rejected"]) else "")
    return {
        "kind": "dup",
        "ident": f"dup:{_tag(d['a'], d['a_born'])}+{_tag(d['b'], d['b_born'])}",
        # bgm：任一条改绑 ⇒「这对到底是不是同一部番」的结论作废（改绑正是横幅给的指引）
        # 订阅位：横幅尾巴那句话的全部依据，也是"两条都变追番中"这种新危险的唯一信号
        "fact": (f"abgm={d['a_bgm']};bbgm={d['b_bgm']};"
                 f"ast={_bits(d['a_confirmed'], d['a_rejected'])};"
                 f"bst={_bits(d['b_confirmed'], d['b_rejected'])}"),
        "text": (f"『{d['a_name']}』(#{d['a']}，bgm {d['a_bgm']}) 与 "
                 f"『{d['b_name']}』(#{d['b']}，bgm {d['b_bgm']}) 共用番名 "
                 f"「{'、'.join(d['shared'])}」，多半是同一部番被拆成了两条{tail}。"
                 "去详情页核对 bgm 绑定：把错的那条改绑成对的 bgm，身份守卫会自动把它们合并。"),
        "open": [d["a"], d["b"]],      # 指引是两条都要核对，两条都给入口
    }


def _mva(m: dict) -> dict:
    return {
        "kind": "mva",
        "ident": f"mva:{_tag(m['a'], m['a_born'])}+{_tag(m['m'], m['m_born'])}",
        # 【an/mn 有意不进指纹】它们随采集单调增长（真库 mn=3 与 23，每来一个新版本就变），
        # 进了指纹就是每采到一条种子让用户重新点一次『知道了』—— 用户点名说这不要。
        # 【ast 必须进】番剧那条从"超期忽略"变成"追番中"正是危险从纸面变成真的那一刻：
        # 两边会交付同一个 info_hash，qB 只收一次，两条记录都显示已交付而文件只落一个目录。
        "fact": f"bgm={m['bgm']};ast={_bits(m['a_confirmed'], m['a_rejected'])}",
        "text": (f"『{m['a_name']}』(bgm {m['bgm']}) 在番剧表(#{m['a']}，{m['a_state']}，"
                 f"{m['an']} 条种子)和剧场版(#{m['m']}，{m['mn']} 条)里各有一条记录。"
                 "剧场版那条通常才是对的。别去点『恢复订阅』——两边会交付同一个种子，"
                 "而 qB 只收一次：两条记录都会显示『已交付』，文件却只落在其中一个目录。"
                 "到番剧表打开这一条点『忽略本番』（剧场版那条留着），或确认它确实是电视版。"),
        "open": [m["a"]],              # 番剧表那条（要点『忽略本番』的是它），不是剧场版的 m["m"]
        # 仪表盘上『留番剧，忽略剧场版』/『留剧场版，忽略番剧』两个按钮要的（不进 ident / fact）
        "anime_id": m["a"], "movie_id": m["m"], "a_name": m.get("a_name"), "m_name": m.get("m_name"),
        # 仪表盘横幅只放这句短的，完整说明收进『完整说明』里（不进 ident / fact）
        "brief": (f"『{m['a_name']}』在番剧表(#{m['a']})和剧场版(#{m['m']})各有一条，剧场版那条通常才对："
                  "用下面两个按钮留一边。"),
    }


def _wrb(w: dict) -> dict:
    eps = "、".join(str(e) for e in w["eps"])
    tot = f"共 {w['total']} 集" if w["total"] else "集数未知"
    return {
        "kind": "wrb",
        "ident": f"wrb:{_tag(w['id'], w['born'])}",
        # 【进指纹的是"触发集号的集合"，不是"坏种子条数"】同一集又来一个字幕组的版本
        # （条数 +1、集合不变）是常态噪声；出现一个**新的**坏集号才是新事实。
        # 【trigger_eps 覆盖两条判据】`_binding_looks_wrong_rows` 有两条：① 集号不可能属于这一季；
        # ② total_episodes==1 却收到多个正片集号。判据②命中时坏集号恒为空 ——
        # 光用坏集号的话，那一整类的指纹里没有任何随事实变化的量，**永远不会复活**。
        "fact": (f"bgm={w['bgm']};season={w['season']};"
                 f"eps={_eps_str(w['trigger_eps'])}"),
        "text": (f"『{w['name']}』(#{w['id']}，bgm {w['bgm']}，第 {w['season']} 季·{tot})"
                 f" 下面有 {w['bad']} 条种子的集号不可能属于所绑的这一季"
                 + (f"（如第 {eps} 集）" if eps else "")
                 + "——多半是 bgm 绑错了季。去详情页核对绑定；或者那批种子本就属于别的季："
                 + _anime.WRB_CLEANUP_HINT
                 + "标记不动文件，标完这条提示自然消失；在这之前，它们会一直占着集去重、挡住真正的本季集。"),
        "open": [w["id"]],
    }


def ign_eps_text(eps) -> str:
    return _anime.ep_ranges(eps)


def _ign(g: dict) -> dict:
    tot = f"共 {g['total']} 集" if g["total"] else "集数未知"
    tail = (f"——集号超出了它的总集数（{tot}），而在追的『{g.get('sibling')}』是同一个系列：多半是那一季的集"
            "被分到了这条记录（标题没写第几季、又用全系列编号），这些集不会被下载。去『"
            f"{g.get('sibling')}』的详情页点『自动补齐』补上。" if g["impossible"] else
            "——开播早于『开始使用日』被自动忽略了；要追就去『已忽略』页点『恢复订阅』。")
    return {
        "kind": "ign",
        # 一部番一条：点过『知道了』就一直收着，番停了更新自然消失；别的番新冒出来才重新提示。
        "ident": f"ign:{_tag(g['id'], g['born'])}",
        # 【st 必须进】那部番被恢复订阅（不再是超期忽略）又被打回来时该重新说一次；集号不进 —— 每周来一集就重报是噪音
        # 【imp 也进】(r38) 先是普通的"跨季连播"、点了知道了；之后别的季的集被分错到这条（Re:Zero 第四季的
        # 『- 85』落进第一季那条），性质变成"在追的那一季终集要漏" —— 指纹不变的话横幅不再出现。
        # 只在是"分错了记录"时才带这一项：普通的跨季连播指纹保持原样，已点过『知道了』的不会因为升级重新冒出来。
        "fact": f"bgm={g['bgm']};st={_bits(g['confirmed'], g['rejected'])}" + (";imp=1" if g["impossible"] else ""),
        "text": f"『{g['name']}』(#{g['id']}) 最近 {config.ANIME_IGNORED_AIRING_DAYS} 天还在收新集（第 {ign_eps_text(g['eps'])} 集）{tail}",
        "impossible": g["impossible"],
        "anime_id": g["id"],            # 横幅上『恢复订阅』按钮用；不进身份和指纹
    }


def _rer(g: dict) -> dict:
    eps = ign_eps_text(g["eps"])
    off = g.get("off_lock") or {}
    if off:
        # 锁了源、新来的又不是锁定组：标完旧行，这几集也不会自动下（flush 只下锁定组），不能再说"照常自动下"
        _off_eps = sorted({e for v in off.values() for e in v})
        after = ("就把旧的那几条标为『不属于本季』（文件不动，标完这条提示自然消失；"
                 "别直接删：删时选了『这一集不要了』就照样挡着）。"
                 f"这部番锁定了『{g['pref']}』，标完后新来的『{'、'.join(off)}』第 {ign_eps_text(_off_eps)} 集"
                 "不会自动下，标记时可以顺带下载。『不属于本季』是那一行右边的『非本季』按钮；旧的那几条右边没有『非本季』的，就在新来的那几条上")
    else:
        after = ("就把旧的那几条标为『不属于本季』（文件不动，标完这几集照常自动下、这条提示自然消失；"
                 "别直接删：删时选了『这一集不要了』就照样挡着）；『不属于本季』是那一行右边的『非本季』按钮；旧的那几条右边没有『非本季』的，就在新来的那几条上")
    return {
        "kind": "rer",
        "ident": f"rer:{_tag(g['id'], g['born'])}",
        # 进指纹的是出问题的集号集合：又有新的集撞上才重新提示，同一集多来几个版本不算
        "fact": f"eps={_eps_str(g['eps'])}",
        "text": (f"『{g['name']}』(#{g['id']}) 第 {eps} 集新来的种子（{'、'.join(g['groups'])}）"
                 f"比已经下好的那份晚了 {config.ANIME_RERELEASE_WEEKS} 周以上 —— 多半是新一季用季内编号、"
                 "标题又没写第几季，被当成了已下过的旧集，这几集不会下。去详情页看一眼：真是新一季，"
                 + after + "逐条点『下载』。只是很晚的重发版（比如 BD 版）就不用管。"),
        "open": [g["id"]],
        # 仪表盘横幅只放这句短的，完整说明收进『完整说明』里（不进 ident / fact；已读存档与推送仍用 text）
        "brief": (f"『{g['name']}』(#{g['id']}) 第 {eps} 集新来的种子比已下的那份晚 {config.ANIME_RERELEASE_WEEKS} 周以上，"
                  "多半是新一季被当成了旧集、不会下。去详情页把旧的那几条标为『不属于本季』（别删）。"),
    }


def _two(g: dict) -> dict:
    abs_r = _anime.ep_ranges(g["abs_eps"])
    in_r = _anime.ep_ranges(g["in_eps"])
    return {
        "kind": "two",
        "ident": f"two:{_tag(g['id'], g['born'])}",
        # 进指纹的是哪两个组：每周各来一集是常态，不该让人重新点『知道了』；换了一对组才是新事实
        "fact": "pair=" + "|".join(x.replace(";", ",").replace("=", "-") for x in (g["abs_src"], g["in_src"])),
        "text": (f"『{g['name']}』(#{g['id']}) 两套集号同时在下：{g['abs_src']} 用全系列编号（第 {abs_r} 集），"
                 f"{g['in_src']} 用季内编号（第 {in_r} 集）；按发布时间对，季内第 k 集就是全系列第 k+{g['offset']} 集，"
                 "同一集各下了一份到同一个目录。锁定其中一个组，以后每集就只下一份；已经下了的不动。"),
        "open": [g["id"]],
        "lock": [g["abs_src"], g["in_src"]],
        # 仪表盘上多部同时命中时合成一张卡、每部一行，行里只放这句短的（长说明在卡头说一次）
        "brief": (f"『{g['name']}』(#{g['id']})　{g['abs_src']} 第 {abs_r} 集 ／ "
                  f"{g['in_src']} 第 {in_r} 集（季内第 k 集＝全系列第 k+{g['offset']} 集）"),
    }


def _lag(g: dict) -> dict:
    fb, no_kw = config.ANIME_LOCK_FALLBACK_DAYS, g.get("kw_missed") or []
    said = []
    if fb > 0:
        if g["why"]:
            said.append(_anime.lock_fallback_blocked_text(g["why"]))
        elif set(g["eps"]) - set(no_kw):
            said.append(f"锁定组停更满 {fb} 天、核对无误的会自动用别的组补一份")
        if no_kw:
            said.append(f"第 {_anime.ep_ranges(no_kw)} 集别的组没有『{g['kw']}』版本，不会自动补")
    tail = "；".join(said) + "。" if said else ""
    return {
        "kind": "lag",
        "ident": f"lag:{_tag(g['id'], g['born'])}",
        # 进指纹的只有锁的是哪个组：别的组每周来一集、锁定组跟上一两集都是常态，不该让人重新点『知道了』；
        # 锁定组追上了这条自然消失，改锁了别的组才是新事实。集号、被挡原因都不进（原因里有"有源在失败"这种一轮内的瞬态）
        "fact": "lock=" + (g["lock"] or "").replace(";", ",").replace("=", "-"),
        "text": (f"『{g['name']}』(#{g['id']}) 锁定的下载源『{g['lock']}』停在{_anime.lock_at_text(g)}，"
                 f"{'、'.join(g['groups'])} 已经发了第 {_anime.ep_ranges(g['eps'])} 集，这几集一集都没下。"
                 f"{tail}去详情页可以『只补这几集』（用别的组补上、不改锁），或『改回按优先级』。"),
        "open": [g["id"]],
        # 此刻被挡的集里最早的首次入库时刻。不进指纹（锁定组跟上一集、仍落后不该复活），
        # 只给 view() 判"标已读时那批集都下上了、现在挡着的全是之后才来的"——那是新的一次落后
        "since": g.get("since"),
    }


def _cont(g: dict) -> dict:
    return {
        "kind": "cont",
        "ident": f"cont:{_tag(g['id'], g['born'])}",
        # 只有"从第几集接上来"进指纹：之后每周来一集是常态，不该让人每周重新点『知道了』
        "fact": f"first={g['first']}",
        "text": (f"『{g['name']}』(#{g['id']}) 播到第 {g['last']} 集停了 {g['weeks']} 周，又来了第 {_anime.ep_ranges(g['eps'])} 集"
                 f"（bgm 记的是共 {g['total']} 集）：多半是分段放送的下一部分，字幕组接着原来的号往下数。"
                 f"新集照常自动下，但会和前半季放在同一个目录（{g['quarter'] or '未分季'}），"
                 "这里显示的评分、总集数也还是前半季的。中间漏了集、停更了照样会提醒。"),
        "open": [g["id"]],
    }


def _mix(g: dict) -> dict:
    names = "、".join(f"『{t}』" + (f"（第{n}季）" if n > 1 else "") for t, n in g["keys"])
    eps = f"第 {_anime.ep_ranges(g['eps'])} 集，" if g["eps"] else ""
    lost = (f"本番第 {_anime.ep_ranges(g['lost'])} 集被它们占着位置，因此一直没下。" if g["lost"] else "")
    # 拆完以后本番会怎样：忽略着的番不会自动下，别许诺"放回待下"
    after = ("" if not g["lost"] else "本番忽略着，被占的集要等恢复订阅才会下" if g["ignored"] else "被占的集会放回待下")
    return {
        "kind": "mix",
        "ident": f"mix:{_tag(g['id'], g['born'])}",
        # 又混进来一个别的名字才是新事实；每周多一集不是
        "fact": "names=" + "/".join(f"{t}#{n}" for t, n in g["keys"]).replace(";", ",").replace("=", "-"),
        "text": (f"『{g['name']}』(#{g['id']}) 里混着另一部作品{names}（{'、'.join(g['groups'])}，{eps}{g['torrents']} 条种子）："
                 f"名字和所绑的 bgm 条目对不上，别名里也没有。{lost}"
                 f"点『拆出去』分成两部{after and '，' + after}；其实是同一部、只是译名不同，就点『知道了』。"),
        "open": [g["id"]],
        "keys": g["keys"],
        "after": after,
    }


_BUILD = {"dup": (_anime.suspect_duplicate_anime, _dup),
          "mva": (_anime.suspect_movie_as_anime, _mva),
          "wrb": (_anime.suspect_wrong_binding, _wrb),
          "mix": (_anime.suspect_mixed_works, _mix),
          "ign": (_anime.suspect_ignored_airing, _ign),
          "rer": (_anime.suspect_rerelease_collision, _rer),
          "two": (_anime.suspect_two_numberings, _two),
          "lag": (_anime.suspect_lock_lag, _lag),
          "cont": (_anime.suspect_continued_season, _cont)}


def scan() -> list[dict]:
    """跑各类判据，返回统一形状的发现列表（**不**过滤已读）。只读。

    每条：{kind, ident, fact, text}（ign 另带 `impossible`；two 另带 `lock`：横幅上『只下 X』的两个组；mix 另带 `keys`：『拆出去』要拆的番名、`after`：拆完本番会怎样；其余各类另带 `open`：横幅上
    『打开详情』按钮要打开的番剧 id 列表，每个 id 都以 `#id` 出现在自己的 text 里）。
    `open` 不进 ident / fact，已读记录不受它影响。顺序固定（dup → mva → wrb → mix → ign → rer），
    前三类与横幅原来的顺序一致。
    """
    assert set(_BUILD) == set(KINDS), "加了一类却没给全 判据/构造式/人话名"
    out = []
    for kind in ("dup", "mva", "wrb", "mix", "ign", "rer", "two", "lag", "cont"):
        find, build = _BUILD[kind]
        for raw in find():
            out.append(build(raw))
    return out


def ident_of_wrb(w: dict) -> str:
    """一条『绑定看着不对』的身份。给 `anime.sweep_alerts` 的推送过滤用 —— 它只有这一类。"""
    return _wrb(w)["ident"]


def fact_of_wrb(w: dict) -> str:
    """同上，事实指纹。"""
    return _wrb(w)["fact"]


def unread(kind: str) -> list[dict]:
    """某一类里还没点过『知道了』的发现。给 `anime.sweep_alerts` 的推送用：已读对横幅和推送要一起生效。"""
    find, build = _BUILD[kind]
    return [f for f in map(build, find()) if not is_acked(f["ident"], f["fact"])]


def is_acked(ident: str, fact: str) -> bool:
    """这一条是不是"读过了、而且事实没变"。复活（事实变了）返回 False —— 该重新说一次。"""
    with get_session() as s:
        row = s.exec(select(AlertAck).where(AlertAck.ident == ident)).first()
    return row is not None and row.fact == fact


def _acks() -> dict:
    with get_session() as s:
        return {r.ident: r for r in s.exec(select(AlertAck))}


def view() -> dict:
    """仪表盘要的全部东西：{live, acked}。

    · `live`  —— 此刻要显示的发现。已读且事实没变的不在里面；事实变了的**在**里面，
                 并带上 `revived`（逐字段的"你读过之后变了什么"）。
    · `acked` —— 已读记录 + 它此刻还成不成立（`state`: fresh / gone），给『已读的提示』列表用。

    【这里一个字都不写库】它挂在仪表盘的同步构建路径上（每次渲染跑一遍；r37 #21 起不跟 30 秒定时器）。
    在渲染路径上写库是本项目明令不做的事；而且渲染时顺手清理会把用户正在看的那一行
    删在他眼皮底下。已读记录的清理只由用户在列表里手动做。
    """
    found = scan()
    acks = _acks()
    live, seen = [], set()
    for f in found:
        seen.add(f["ident"])
        r = acks.get(f["ident"])
        if r is None:
            live.append({**f, "revived": None})
        elif r.fact == f["fact"]:
            if not (f.get("since") and r.created_at and r.created_at < f["since"]):
                continue                                # 读过了、事实没变 → 收起来
            # 锁定源落后：指纹只有锁的组，追上后再落后指纹不变；但此刻挡着的集全是标已读之后才入库的，是新的一次落后
            live.append({**f, "revived": {"at": r.created_at, "changed": [
                ("被挡住的集", "标已读时那几集后来都下上了", "又有新的集被挡住")]}})
        else:
            live.append({**f, "revived": {"at": r.created_at,
                                          "changed": fact_diff(r.fact, f["fact"])}})
    acked = [{"id": r.id, "kind": r.kind, "ident": r.ident, "summary": r.summary,
              "at": r.created_at, "state": "fresh" if r.ident in seen else "gone"}
             for r in sorted(acks.values(), key=lambda x: x.created_at, reverse=True)]
    return {"live": live, "acked": acked}


FACT_LABEL = {"abgm": "左边那条绑的 bgm", "bbgm": "右边那条绑的 bgm",
              "ast": "左边那条的订阅状态", "bst": "右边那条的订阅状态",
              "bgm": "绑的 bgm", "season": "季号", "eps": "出问题的集号", "st": "订阅状态",
              "imp": "是不是别的季的集被分到了这条", "pair": "两套编号的组", "lock": "锁定的下载源",
              "first": "接上来的第一集"}
_BITS_CN = {"00": "待确认", "01": "超期忽略", "10": "追番中", "11": "已忽略"}


def fact_diff(old: str, new: str) -> list:
    """两串事实指纹的逐字段差 → [(人话字段名, 旧值, 新值), …]。

    指纹是 `k=v;k=v` 的人话串（值里不会出现 `;` 与 `=`），就是为了这一步能直接讲给用户听。
    """
    def _parse(x):
        return dict(p.split("=", 1) for p in x.split(";") if "=" in p)

    o, n = _parse(old), _parse(new)
    out = []
    for k, v in n.items():
        if o.get(k) == v:
            continue
        cn = _BITS_CN.get if k in ("ast", "bst", "st") else (lambda x, d=None: d)
        out.append((FACT_LABEL.get(k, k),
                    cn(o.get(k), o.get(k, "（当时没有这一项）")) or o.get(k, "（当时没有这一项）"),
                    cn(v, v) or v))
    return out


def ack(ident: str, kind: str, fact: str, summary: str) -> None:
    """记下"这一条我读过了"。重复点收敛成一条（upsert）。

    并发：两个标签页同时点同一条会撞 `uq_alert_ack_ident`，捕获后回滚、就此收手即可
    （同款撞车在 `config.load_from_db` 里有先例；那边要拿读回来的值才重跑一次，这里不用）。
    """
    with get_session() as s:
        row = s.exec(select(AlertAck).where(AlertAck.ident == ident)).first()
        if row is None:
            row = AlertAck(ident=ident, kind=kind, fact=fact, summary=summary)
        else:
            row.kind, row.fact, row.summary = kind, fact, summary
            row.created_at = datetime.now()
        s.add(row)
        try:
            s.commit()
        except IntegrityError:
            s.rollback()            # 另一个标签页刚插进去；它写的和我们要写的是同一条，就此收手
            log.info("这条告警已读记录刚被另一处写下了，不重复写 - %.60s", ident)


def unack(ident: str) -> bool:
    """取消已读：这条发现立刻回到仪表盘。返回是否真的删掉了一行。"""
    with get_session() as s:
        row = s.exec(select(AlertAck).where(AlertAck.ident == ident)).first()
        if row is None:
            return False
        s.delete(row)
        s.commit()
    return True


def drop_gone() -> int:
    """清掉"已经不成立了"的已读记录（判据不再命中的那些）。返回清掉几条。

    【只由用户手动触发，不做自动清理】自动删会撞两件事：① 判据是每次渲染都跑一遍的，
    而巡检与页面之间隔着真实的网络往返，"此刻扫不到"不等于"它不存在了"；
    ② 用户刚点下的『知道了』可能在他还没松手时就被后台删掉，只留一个绿色 toast。
    """
    alive = {f["ident"] for f in scan()}
    with get_session() as s:
        rows = [r for r in s.exec(select(AlertAck)) if r.ident not in alive]
        for r in rows:
            s.delete(r)
        if rows:
            s.commit()
    return len(rows)
