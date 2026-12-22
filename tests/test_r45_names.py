"""(R45) 别的作品混进一部番：识别时核对名字、已经混进去的能自己冒出来、补齐不收不相干的。

生产依据（2026-12 只读副本，165 部番、4372 条种子）：『假面骑士MY-TH』在 #123『朱色假面』里、『有人提到我吗？』在 #146 里、
它的剧中剧在 #135 里。前者按罗马音搜、第一个放送日对得上的就绑；后两个是 Mikan 没收录时给了首页第一部。
"""
import asyncio
import json
from datetime import datetime

import httpx
import pytest
from sqlmodel import select

from core import alerts
from core import anime as A
from db.models import Anime, AnimeAlias, AnimeTorrent
from services import enrich as E
from sources.names import name_score
from sources.parse import candidate_names

H = "1b8119972c7de236399365b123db075bcc5cd7de"
REL = datetime(2026, 10, 12)
MASK = ["朱色假面", "朱色の仮面", "朱红的假面", "朱色的面具", "Shuiro no Kamen", "The Vermilion Mask"]


# ---------------- 像不像 ----------------

@pytest.mark.parametrize("raw,names,same", [
    # 认对的里最不像的几个
    ("[桜都字幕组] 关于同组的染谷同学是性感女优这件事。 / Onaji Zemi no Someya-san ga Sexy Joyuu Datta Hanashi. [04][1080P]",
     ["同一个研讨会的染谷同学是AV女优的事", "同じゼミの染谷さんがセクシー女優だった話。"], True),
    ("[ANi]  我是不才惡女 - 03 [1080P][Baha]", ["恶女不才，请多关照 ～雏宫蝶鼠换身传～", "我是不才恶女"], True),
    ("[LoliHouse] 海贼王 / One Piece - 1174 [WebRip 1080p]", ["航海王", "ONE PIECE", "海贼王"], True),
    ("[ANi] Tōgen Anki /  某译名 - 02 [1080P]", ["桃源暗鬼", "Tougen Anki", "Togen Anki"], True),
    # 混进去的
    ("[ANi] Kamen Rider MYTH /  假面騎士 MY-TH - 01 [1080P][Baha][WEB-DL][AAC AVC][CHT][MP4]", MASK, False),
    ("【喵萌奶茶屋】[有人提到我吗？ / Ore no Koto Nanka Itteta?][01][1080p][简日双语]",
     ["魔法少女育成计划 restart", "魔法少女育成計画restart", "Mahou Shoujo Ikusei Keikaku Restart"], False),
])
def test_name_score_separates_production_titles(raw, names, same):
    assert (name_score(candidate_names(raw), names) >= .35) is same


def test_name_score_ignores_season_marks_and_script():
    assert name_score(["轉生就是劍 第二季"], ["转生就是剑"]) == 1.0
    assert name_score([], ["x"]) == name_score(["x"], [""]) == 0.0


# ---------------- 识别 ----------------

def _subj(sid, cn, jp="", aka=(), date="2026-10-10", eps=12, typ=2):
    return {"id": sid, "type": typ, "name": jp or cn, "name_cn": cn, "date": date, "eps": eps, "total_episodes": eps,
            "infobox": [{"key": "别名", "value": [{"v": x} for x in aka]}]}


@pytest.fixture
def net(monkeypatch):
    """bgm + Mikan 的桩：search[词] = 条目列表；bridge = Mikan 按 hash 指向的条目 id。"""
    class Net:
        search: dict = {}
        bridge = None
        asked: list = []
    n = Net()
    n.search, n.asked = {}, []

    async def capped(client, method, url, **kw):
        if url.endswith("/search/subjects"):
            n.asked.append(kw["json"]["keyword"])
            return 200, json.dumps({"data": n.search.get(kw["json"]["keyword"], [])}).encode()
        sid = url.split("/v0/subjects/")[-1]
        d = {str(x["id"]): x for v in n.search.values() for x in v}.get(sid)
        return (200, json.dumps(d).encode()) if d else (404, b"")

    async def bridge(client, ih):
        return n.bridge
    monkeypatch.setattr(E, "_capped", capped)
    monkeypatch.setattr(E, "_mikan_bridge", bridge)
    return n


async def _id(names, ep=1, **kw):
    got = await E.resolve(names, REL, ep, H, **kw)
    return got and got["bangumi_id"]


async def test_unlike_candidate_needs_mikan_to_agree(net, cfg):
    """按罗马音搜到、放送日也对得上、名字却不像的：Mikan 按 hash 说的是同一个才绑，没说或说的是别的都不绑。"""
    names = ["Kamen Rider MYTH", "假面骑士 MY-TH"]
    net.search = {names[0]: [_subj(568525, *MASK[:2], MASK[2:])], "别处": [_subj(7, "完全无关的番")]}
    assert await _id(names) is None
    net.bridge = 7
    assert await _id(names) is None, "Mikan 指向另一个、名字也不像的条目"
    net.bridge = 568525
    assert await _id(names) == 568525, "两条互不相干的路说的是同一个：译名差得远的番靠它"
    net.bridge = None
    assert await _id(names, check_name=False) == 568525, "只列候选的调用方不核对"
    cfg(BGM_NAME_MATCH=0)
    assert await _id(names) == 568525, "下限设成 0 就是不核对"


async def test_mikan_answer_is_checked_too(net):
    """Mikan 单方面给的答案也要名字对得上（#146：它把没收录的种子指到了首页第一部）。"""
    net.search = {"别处": [_subj(418229, "魔法少女育成计划 restart"), _subj(8, "某中文名", aka=["Ore no Koto Nanka Itteta"])]}
    names = ["有人提到我吗？", "Ore no Koto Nanka Itteta?"]
    net.bridge = 418229
    assert await _id(names) is None
    assert await _id(names, ep=79) is None, "集号超出 30、先问 Mikan 的那条路同样核对"
    net.bridge = 8
    assert await _id(names) == await _id(names, ep=79) == 8, "别名里有这个罗马音"


async def test_search_takes_the_most_alike_not_the_first(net):
    net.search = {"幼女战记 2": [_subj(658254, "迷你幼女战记2", date="2026-10-08"), _subj(339515, "幼女战记 第二季")],
                  "海贼王": [_subj(311310, "海贼王女", date="2021-10-02"),
                             _subj(975, "航海王", "ONE PIECE", ["海贼王"], date="1999-10-20", eps=1191)]}
    assert await _id(["幼女战记 2"]) == 339515
    assert await _id(["海贼王"], ep=1174) == 975


async def test_different_work_does_not_join_the_existing_show(net, clean_tables):
    """端到端：『朱色假面』已在库里，来了一条『假面骑士 MY-TH』→ 另建一条待识别，番名对照也登记给它。"""
    from sources.base import ParsedItem
    raw = "[ANi] Kamen Rider MYTH /  假面騎士 MY-TH - 01 [1080P][Baha]"
    net.search = {n: [_subj(568525, *MASK[:2], MASK[2:])] for n in candidate_names(raw)}
    with clean_tables.get_session() as s:
        a = Anime(title="朱色假面", bangumi_id=568525, confirmed=True, quarter="26D")
        s.add(a); s.commit(); s.refresh(a)
        aid = a.id
    got = await A._resolve_anime(ParsedItem(
        info_hash=H, raw_title=raw, anime_title="假面骑士MY-TH", season=1, episode=1, quarter="26D", release_time=REL,
        download_url="http://x/y", source="ANi", site="nyaa", search_names=candidate_names(raw)))
    assert got != aid
    with clean_tables.get_session() as s:
        b = s.get(Anime, got)
        assert (b.bangumi_id, b.confirmed, b.confirm_reason) == (None, False, "unmatched")
        assert [x.anime_id for x in s.exec(select(AnimeAlias))] == [got]


async def test_reidentify_does_not_search_with_the_wrong_binding(net, clean_tables):
    """绑错的番点『重新识别』：不拿错的那部的名字去搜（否则搜出来当然还是它）；认不出别的就保持绑定、只刷新资料。"""
    raw = "[ANi] Real Show Romaji /  真正的番 - 02 [1080P]"
    wrong = _subj(5, "绑错的番", "間違った番", eps=13)
    net.search = {"绑错的番": [wrong]}
    with clean_tables.get_session() as s:
        a = Anime(title="真正的番", bangumi_id=5, display_name="绑错的番", jp_name="間違った番", confirmed=True)
        s.add(a); s.commit(); s.refresh(a)
        s.add(AnimeTorrent(info_hash=H, anime_id=a.id, raw_title=raw, anime_title="真正的番", episode=2, release_time=REL))
        s.commit()
        aid = a.id
    assert await A.enrich_anime(aid)
    assert "绑错的番" not in net.asked and "間違った番" not in net.asked
    with clean_tables.get_session() as s:
        assert (s.get(Anime, aid).bangumi_id, s.get(Anime, aid).total_episodes) == (5, 13)
    net.search["真正的番"] = [_subj(6, "真正的番")]
    assert await A.enrich_anime(aid)
    with clean_tables.get_session() as s:
        a = s.get(Anime, aid)
        assert (a.bangumi_id, a.aka) == (6, "真正的番"), "别名跟着绑定走"


async def test_mikan_answer_in_the_same_series_counts(net):
    """『药师少女的独语』只登记在第一季的别名里，Mikan 指向第三季：和标题对得上的那条是同一个系列，算旁证。"""
    s1 = _subj(390, "药屋少女的呢喃", "薬屋のひとりごと", ["药师少女的独语"], date="2023-10-21", eps=24)
    net.search = {"药师少女的独语": [s1], "别处": [_subj(568, "药屋少女的呢喃 第三季", "薬屋のひとりごと 第3期")]}
    net.bridge = 568
    assert await _id(["药师少女的独语"], ep=49) == 568
    net.search["别处"] = [_subj(568, "完全无关的番")]
    assert await _id(["药师少女的独语"], ep=49) is None, "没有日期约束，名字认出的和 Mikan 说的不是一回事：不猜"


async def test_without_dates_the_season_must_be_told_apart(net):
    """集号在 30 以外就没有放送日可对：标题写了第几季、又只有一条是那一季的才认，否则留待识别。"""
    s1, s2 = _subj(1, "夜樱家大作战", date="2024-04-07"), _subj(2, "夜樱家大作战 第二季", date="2026-04-12")
    part2 = _subj(3, "夜樱家大作战 第二季 第2部分", date="2026-07-05")
    net.search = {"夜樱家大作战 第二季": [s1, s2], "夜樱家大作战": [s1, s2]}
    assert await _id(["夜樱家大作战 第二季"], ep=40) == 2
    net.search["夜樱家大作战 第二季"] = [s1]
    assert await _id(["夜樱家大作战 第二季"], ep=40) is None, "只搜到第一季"
    net.search["夜樱家大作战 第二季"] = [s1, s2, part2]
    assert await _id(["夜樱家大作战 第二季"], ep=40) is None, "同一季有两部分"
    net.bridge = 3
    assert await _id(["夜樱家大作战 第二季"], ep=40) == 3


async def test_passing_over_the_first_hit_asks_mikan(net):
    """bgm 排第一的名字不像、被越过了：它可能只是没登记这个译名，Mikan 说是它就是它。"""
    net.search = {"台湾译名": [_subj(1, "大陆译名"), _subj(2, "台湾译名 迷你剧场")]}
    assert await _id(["台湾译名"]) == 2
    net.bridge = 1
    assert await _id(["台湾译名"]) == 1


async def test_barely_alike_winner_is_checked_with_mikan(net, monkeypatch):
    """名字只是沾边的（0.44）：Mikan 说的是另一条就不按它绑；Mikan 没答上来，照旧按投票。"""
    near = _subj(675373, "出发吧，北极！")
    net.search = {"出发吧怪奇组": [near], "别处": [_subj(595106, "Let's Go 怪奇组"), _subj(9, "完全无关的番")]}
    assert await _id(["出发吧怪奇组"]) == 675373
    net.bridge = 595106
    assert await _id(["出发吧怪奇组"]) == 595106
    net.bridge = 9
    assert await _id(["出发吧怪奇组"]) is None
    asked = []

    async def bridge(client, ih):
        asked.append(ih)
    monkeypatch.setattr(E, "_mikan_bridge", bridge)
    net.search["葬送的芙莉莲"] = [_subj(4, "葬送的芙莉莲")]
    assert await _id(["葬送的芙莉莲"]) == 4 and not asked, "名字很像的不多问"


async def test_zero_threshold_means_the_old_flow(net, cfg):
    """下限 0 ＝不核对：没有日期约束时也照旧取第一个过闸的，不会因为"每条都算像"而分不出来。"""
    net.search = {"长番": [_subj(1, "长番"), _subj(2, "长番 剧场版")]}
    cfg(BGM_NAME_MATCH=0)
    assert await _id(["长番"], ep=45) == 1
    net.search = {"短名": [_subj(3, "别的作品")]}
    assert await _id(["短名"]) is None, "原来那道两个字都不重合就不要的粗筛还在"


async def test_hung_mikan_does_not_void_the_vote(net, monkeypatch):
    """已经投出结果、只是再问一次 Mikan 复核：它挂死时给取详情留出时间，沿用投票，不让整次识别超时作废。"""
    async def hang(client, ih):
        await asyncio.sleep(60)
    monkeypatch.setattr(E, "_mikan_bridge", hang)
    monkeypatch.setattr(E, "_RESOLVE_BUDGET", 20.3)
    net.search = {"台湾译名": [_subj(1, "大陆译名"), _subj(2, "台湾译名 迷你剧场")]}
    before = E.budget_timeouts()
    assert await _id(["台湾译名"]) == 2 and E.budget_timeouts() == before


async def test_subject_503_counts_as_bgm_down(net, monkeypatch):
    async def down(client, method, url, **kw):
        return 503, b""
    monkeypatch.setattr(E, "_capped", down)
    before = E.net_failures()
    assert await E._subject(None, 1) == {} and E.net_failures() == before + 1


def test_symbol_only_names_still_compare():
    assert name_score(["★☆"], ["★☆"]) == 1.0 and name_score(["★☆"], ["！？"]) == 0.0


async def test_reidentify_keeps_the_sequel(net, clean_tables):
    """真库 #150：绑着第三季，种子是全系列编号的第 60 集、标题没写第几季 —— 只凭名字搜到的第一季不能把它换掉。"""
    raw = "[X] 药屋少女的呢喃 / Kusuriya no Hitorigoto [60][1080p]"
    s1 = _subj(390, "药屋少女的呢喃", "Kusuriya no Hitorigoto", date="2023-10-21", eps=24)
    s3 = _subj(568, "药屋少女的呢喃 第三季", "薬屋のひとりごと 第3期")
    net.search = {"药屋少女的呢喃": [s1], "Kusuriya no Hitorigoto": [s1], "别处": [s3]}
    with clean_tables.get_session() as s:
        a = Anime(title="药屋少女的呢喃", season=3, bangumi_id=568, display_name="药屋少女的呢喃 第三季", confirmed=True)
        s.add(a); s.commit(); s.refresh(a)
        s.add(AnimeTorrent(info_hash=H, anime_id=a.id, raw_title=raw, anime_title="药屋少女的呢喃", episode=60, release_time=REL))
        s.commit()
        aid = a.id
    assert await A.enrich_anime(aid)
    with clean_tables.get_session() as s:
        assert s.get(Anime, aid).bangumi_id == 568


@pytest.mark.parametrize("raw,ep,bound,right,switched", [
    # 标题写着第二季，绑的是第一季
    ("[ANi] 花样少年少女 第二季 - 04 [1080P]", 4, _subj(1, "花样少年少女", date="2026-07-04"), _subj(2, "花样少年少女 第二季"), True),
    # 同系列的老作品：首播日差了十年
    ("[ANi] 名侦探光之美少女！ - 01 [1080P]", 1, _subj(1, "魔法使光之美少女！", date="2016-02-07"), _subj(2, "名侦探光之美少女！"), True),
    # 真库 #98：分割放送的两部分都写第四季、隔几个月，手上这条是哪部分不说明绑错了
    ("[ANi] 某番 第四季 - 01 [1080P]", 1, _subj(1, "某番 第四季", date="2026-04-05"), _subj(2, "某番 第四季 第2部分"), False),
])
async def test_reidentify_can_fix_the_wrong_season(net, clean_tables, raw, ep, bound, right, switched):
    net.search = {n: [right] for n in candidate_names(raw)} | {"别处": [bound]}
    with clean_tables.get_session() as s:
        a = Anime(title=candidate_names(raw)[0], bangumi_id=1, display_name=bound["name_cn"], air_date=bound["date"],
                  total_episodes=12, confirmed=True)
        s.add(a); s.commit(); s.refresh(a)
        s.add(AnimeTorrent(info_hash=H, anime_id=a.id, raw_title=raw, anime_title=a.title, episode=ep, release_time=REL))
        s.commit()
        aid = a.id
    assert await A.enrich_anime(aid)
    with clean_tables.get_session() as s:
        assert s.get(Anime, aid).bangumi_id == (2 if switched else 1)


# ---------------- 已经混进去的 ----------------

def _show(db, rows, aka=MASK, **kw):
    """rows：(番名, 标题里的另一个名字, 集号, 状态)"""
    with db.get_session() as s:
        a = Anime(**{"title": "朱色假面", "display_name": "朱色假面", "bangumi_id": 568525, "confirmed": True,
                     "quarter": "26D", "aka": "\n".join(aka) if aka else None, **kw})
        s.add(a); s.commit(); s.refresh(a)
        for name in dict.fromkeys(r[0] for r in rows):
            s.add(AnimeAlias(title=name, season=1, anime_id=a.id))
        for i, (name, other, ep, st) in enumerate(rows):
            s.add(AnimeTorrent(info_hash=f"{a.id:04x}{i:036x}", anime_id=a.id, source="ANi", anime_title=name, season=1,
                               raw_title=f"[ANi] {other} /  {name} - {ep:02d} [1080P]", episode=ep, status=st))
        s.commit()
        return a.id


MIXED = [("朱色假面", "Shuiro no Kamen", 1, "sent"), ("朱色假面", "Shuiro no Kamen", 2, "skipped"),
         ("朱色假面", "Shuiro no Kamen", 3, "pending"), ("朱色假面", "Shuiro no Kamen", 4, "sent"),
         ("假面骑士MY-TH", "Kamen Rider MYTH", 1, "skipped"), ("假面骑士MY-TH", "Kamen Rider MYTH", 2, "sent"),
         ("假面骑士MY-TH", "Kamen Rider MYTH", 3, "sent")]


def test_mixed_show_is_found_and_split_clears_it(clean_tables):
    aid = _show(clean_tables, MIXED)
    (m,) = A.suspect_mixed_works()
    assert (m["id"], m["keys"], m["eps"], m["lost"]) == (aid, [("假面骑士MY-TH", 1)], [1, 2, 3], [2, 3])
    (f,) = [x for x in alerts.view()["live"] if x["kind"] == "mix"]
    assert "『假面骑士MY-TH』" in f["text"] and "第 2～3 集被它们占着位置" in f["text"]
    assert "被占的集会放回待下" in f["text"] and f["after"]
    A.split_anime(f["open"][0], f["keys"])
    assert A.suspect_mixed_works() == []


@pytest.mark.parametrize("rows,ignored,says", [
    (MIXED, True, "分成两部，本番忽略着，被占的集要等恢复订阅才会下；"),
    ([MIXED[0], *MIXED[5:]], False, "分成两部；"),           # 没有集被占着
])
def test_split_does_not_promise_what_will_not_happen(clean_tables, rows, ignored, says):
    _show(clean_tables, rows, rejected=ignored)
    (f,) = [x for x in alerts.view()["live"] if x["kind"] == "mix"]
    assert says in f["text"] and "放回待下" not in f["text"] + f["after"]


def test_foreign_season_copy_is_not_holding_a_place(clean_tables):
    """混进来的那份已判成"不属于这一季"：它本来就不占位置，横幅不能说本番的集被它占着。"""
    aid = _show(clean_tables, MIXED)
    with clean_tables.get_session() as s:
        for t in s.exec(select(AnimeTorrent).where(AnimeTorrent.anime_title == "假面骑士MY-TH")):
            t.foreign_season = True
            s.add(t)
        s.commit()
    (m,) = A.suspect_mixed_works()
    assert (m["id"], m["lost"]) == (aid, [])


@pytest.mark.parametrize("rows,kw", [
    # 另一种译名，bgm 别名里没有，但标题里写着同一个罗马音
    ([("朱色假面", "Shuiro no Kamen", 1, "sent"), ("丹红脸谱", "Shuiro no Kamen", 2, "sent")], {}),
    # 只有一个番名、跟条目怎么都对不上：译名差得远（人工绑的），不是混进来的
    ([("丹红脸谱", "Tanhong", 1, "sent")], {}),
    ([("丹红脸谱", "Tanhong", 1, "sent"), ("又一个译名", "Youyi", 2, "sent")], {}),
    (MIXED, {"aka": None}),            # 还没问到别名：没有依据，不报
    (MIXED, {"bangumi_id": None}),
])
def test_not_mixed(clean_tables, rows, kw):
    _show(clean_tables, rows, **kw)
    assert A.suspect_mixed_works() == []


def test_zero_turns_the_patrol_off(clean_tables, cfg):
    _show(clean_tables, MIXED)
    cfg(BGM_NAME_MATCH=0)
    assert A.suspect_mixed_works() == []


async def test_mixed_show_is_pushed_until_acknowledged(clean_tables, monkeypatch):
    _show(clean_tables, MIXED)
    sent = []

    async def push(ev, msg, **kw):
        sent.append(msg)
        if "混着另一部作品" in msg:
            slots.append((kw["key"], kw["cooldown"]))
        return True
    slots = []
    monkeypatch.setattr(A, "notify_event", push)
    await A.sweep_alerts()
    assert len([m for m in sent if "混着另一部作品" in m]) == 1
    assert slots[0][1] == A.config.ALERT_REPEAT_DAYS * 86400 and "假面骑士MY-TH" in slots[0][0], "没变的事按天算，又混进新名字才立刻再说"
    (f,) = alerts.unread("mix")
    alerts.ack(f["ident"], f["kind"], f["fact"], f["text"])
    sent.clear()
    await A.sweep_alerts()
    assert not [m for m in sent if "混着另一部作品" in m] and alerts.unread("mix") == []


async def test_fill_aka_covers_ignored_shows_and_gives_up_when_bgm_is_down(clean_tables, monkeypatch):
    ids = [_show(clean_tables, [], aka=None, bangumi_id=i, rejected=i == 1) for i in range(1, 7)]
    asked, answer = [], {}

    async def names_of(bid):
        asked.append(bid)
        return answer.get(bid)
    monkeypatch.setattr(E, "names_of", names_of)
    monkeypatch.setattr(A, "_aka_asked", {})
    assert await A.fill_aka() == 0 and asked == [6, 5, 4], "接连三次拿不到就收手"
    asked.clear()
    answer = {1: "甲\n乙", 2: "丙", 3: "丁"}
    assert await A.fill_aka() == 3 and asked == [3, 2, 1], "刚问过的隔一天再问；已忽略的也补"
    with clean_tables.get_session() as s:
        assert s.get(Anime, ids[0]).aka == "甲\n乙"


# ---------------- 补齐 ----------------

async def test_backfill_drops_unrelated_search_results(clean_tables, monkeypatch, cfg):
    """站内搜索按词匹配，搜回来的常有不相干的作品：两种补齐都不收。"""
    import sources
    from sources.base import ParsedItem
    aid = _show(clean_tables, MIXED[:2])

    def item(n, title, ep):
        return ParsedItem(info_hash=f"{n:040x}", raw_title=f"[ANi] {title} - {ep:02d}", anime_title=title, season=1,
                          episode=float(ep), quarter="26D", release_time=REL, download_url=f"https://x/{n}", source="ANi",
                          site="nyaa", search_names=[title])

    class Stub:
        def __init__(self, *a, **kw): pass

        async def fetch(self, content_cache=None):
            return [item(1, "朱色假面", 5), item(2, "假面舞会杀人事件", 6)]
    for site in list(sources.SEARCH_URL):
        monkeypatch.setitem(sources.SOURCES, site, Stub)
    cfg(ANIME_BACKFILL_EXTRA_EPS=0, ANIME_BACKFILL_PREAIR_DAYS=0)
    res = await A.backfill_source(aid)
    assert (res["ingested"], res["unlike"]) == (1, 1)
