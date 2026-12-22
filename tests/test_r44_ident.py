"""(R44) 识别线：三次元条目弃权、Mikan 桥不认首页、★ 番名、正片集数与首集号、拆番。

生产依据（2026-12 只读副本，165 部番）：
  · 『Kamen Rider MYTH』并进当季动画『朱色假面』(#123)，后者第 2~8 集一集没下；
  · Mikan 没收录的 hash 被 302 到首页，『有人提到我吗？』被绑到首页第一部（#146 / #135）；
  · 『魔法★探险家』的别名键只剩『魔法』；
  · 26 部番的总集数把 OP/ED 也数了进去。
"""
import json
from datetime import datetime

import httpx
import pytest
from sqlmodel import select

H = "1b8119972c7de236399365b123db075bcc5cd7de"
REL = datetime(2026, 10, 6)


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _resp(body):
    """出站请求走的是流式读取（限大小），桩也得给流。"""
    raw = body if isinstance(body, str) else json.dumps(body)
    return httpx.Response(200, stream=httpx.ByteStream(raw.encode()))


def _subj(sid, name, typ=2, date="2026-10-06", eps=12):
    return {"id": sid, "name": name, "name_cn": name, "type": typ, "date": date, "eps": eps, "total_episodes": eps}


async def _search(name, *subjects, episode=1):
    """拿这几个候选当 bgm 的搜索结果，返回 (命中的条目 id 或 None, 请求体)。"""
    from services import enrich as E
    sent = {}

    def handler(req):
        sent.update(json.loads(req.content))
        return _resp({"data": list(subjects)})
    async with _client(handler) as c:
        hit = await E._search_one(c, name, REL, REL, episode)
    return (hit[0]["id"] if hit else None), sent


# ---------------- 三次元条目弃权 ----------------

async def test_live_action_first_abstains():
    """#123 的原样：罗马音不校验名字重叠，只搜动画时第一个过闸的是同季的另一部动画。"""
    got, sent = await _search("Kamen Rider MYTH", _subj(639272, "假面骑士麦斯", 6), _subj(568525, "朱色假面"))
    assert got is None
    assert 6 in sent["filter"]["type"] and 2 in sent["filter"]["type"], "不把三次元一起搜回来就看不出该弃权"


async def test_anime_first_is_untouched():
    got, _ = await _search("朱色假面", _subj(568525, "朱色假面"), _subj(639272, "假面骑士麦斯", 6))
    assert got == 568525


async def test_same_name_anime_wins_over_live_action():
    """动画与同名真人版同季播出：三次元排在前面，也还是认同名的那部动画。"""
    got, _ = await _search("Liar Game", _subj(1, "LIAR GAME", 6), _subj(2, "LIAR  GAME"))
    assert got == 2


async def test_live_action_out_of_window_does_not_block():
    """几年前的真人版过不了日期闸，不算数。"""
    got, _ = await _search("欺诈游戏", _subj(1, "欺诈游戏", 6, date="2007-04-14"), _subj(2, "欺诈游戏 动画"))
    assert got == 2


# ---------------- Mikan 桥 ----------------

_EP_PAGE = '<p class="bangumi-title"><a href="/Home/Bangumi/3801#583" class="w-other-c">某番</a></p>'
_HOME = '<ul><li><a href="/Home/Bangumi/3799" class="an-text">首页第一部</a></li></ul>'


@pytest.mark.parametrize("page,want", [(_EP_PAGE, 515594), (_HOME, None)], ids=["剧集页", "被跳到首页"])
async def test_mikan_bridge_only_trusts_the_episode_page(page, want):
    from services import enrich as E

    def handler(req):
        return _resp(page if "/Episode/" in req.url.path else '<a href="https://bgm.tv/subject/515594">bgm</a>')
    async with _client(handler) as c:
        assert await E._mikan_bridge(c, H) == want


# ---------------- ★ ----------------

@pytest.mark.parametrize("raw,title", [
    ("[ANi] 魔法★探险家 - 03 [1080P][Baha][WEB-DL][AAC AVC][CHT][MP4]", "魔法★探险家"),
    ("[某组] ★10月新番★ 某番 - 03 [1080p]", "某番"),
])
def test_star_in_the_title_is_kept_promo_star_is_not(raw, title):
    from sources.parse import parse_title
    assert parse_title(raw)[1] == title


# ---------------- 正片集数与首集号 ----------------

@pytest.mark.parametrize("body,want", [
    ({"total": 12, "data": [{"sort": 13}]}, (12, 13)),
    ({"total": 12, "data": [{"sort": 0.5}]}, (12, None)),       # 不是 ≥1 的整数：不拿来当偏移
    ({"total": 0, "data": []}, (0, None)),
    ({"data": []}, None),
], ids=["续作从 13 起", "首集号不是整数", "还没列分集", "形状不对"])
async def test_main_eps_shapes(body, want):
    from services import enrich as E
    async with _client(lambda req: _resp(body)) as c:
        assert await E._fetch_main_eps(c, 1) == want


def test_total_prefers_main_episode_count():
    """total_episodes 把 OP/ED 也算进去；问到了正片数就用正片数，没问到时退回 eps。"""
    from services import enrich as E
    meta = {"id": 1, "name": "x", "eps": 12, "total_episodes": 16}
    got = E._subject_to_info(1, meta, (13, 14))
    assert (got["total_episodes"], got["ep_start"], got["total_sure"]) == (13, 14, True)
    got = E._subject_to_info(1, meta, None)
    assert got["total_episodes"] == 12
    got = E._subject_to_info(1, {**meta, "eps": 0}, None)     # 集数写成「*」的番：只剩偏大的那个数，标成没把握
    assert (got["total_episodes"], got["total_sure"]) == (16, False)


def test_unsure_total_keeps_the_known_one(testdb):
    """没把握的总集数不覆盖同一条目已有的；换绑到别的条目时照写。"""
    from core import engine
    from db.models import Anime
    a = Anime(title="t", bangumi_id=1, total_episodes=12)
    engine.apply_bgm_meta(a, {"bangumi_id": 1, "total_episodes": 16, "total_sure": False})
    assert a.total_episodes == 12
    engine.apply_bgm_meta(a, {"bangumi_id": 2, "total_episodes": 16, "total_sure": False})
    assert a.total_episodes == 16


# ---------------- 拆番 ----------------

@pytest.fixture
def mixed(clean_tables):
    """『朱色假面』里混着『假面骑士MY-TH』：第 2 集被后者占了位置。返回 (番 id, {名字: 种子 id})。"""
    from db import get_session
    from db.models import Anime, AnimeAlias, AnimeTorrent
    with get_session() as s:
        a = Anime(title="朱色假面", quarter="26D", bangumi_id=568525, confirmed=True, total_episodes=12,
                  finished_at=datetime(2026, 12, 1))
        s.add(a)
        s.flush()
        s.add(AnimeAlias(title="朱色假面", season=1, anime_id=a.id))
        s.add(AnimeAlias(title="假面骑士MY-TH", season=1, anime_id=a.id))
        ids = {}
        for i, (key, title, ep, st) in enumerate([
                ("a1", "朱色假面", 1, "sent"), ("a2", "朱色假面", 2, "skipped"),
                ("m1", "假面骑士MY-TH", 1, "skipped"), ("m2", "假面骑士MY-TH", 2, "sent")]):
            t = AnimeTorrent(info_hash=f"{i:040x}", anime_id=a.id, source="ANi", anime_title=title,
                             raw_title=f"[ANi] {title} - {ep:02d}", episode=ep, status=st, foreign_season=key == "m1")
            s.add(t)
            s.flush()
            ids[key] = t.id
        s.commit()
        return a.id, ids


def _row(tid):
    from db import get_session
    from db.models import AnimeTorrent
    with get_session() as s:
        t = s.get(AnimeTorrent, tid)
        return t.anime_id, t.status, t.foreign_season


def test_split_moves_names_rows_and_frees_slots(mixed):
    from core import anime
    from db import get_session
    from db.models import Anime, AnimeAlias
    aid, ids = mixed
    res = anime.split_anime(aid, [("假面骑士MY-TH", 1)])
    assert (res["moved"], res["freed"], res["title"]) == (2, 1, "假面骑士MY-TH")
    new = res["id"]
    assert _row(ids["a2"]) == (aid, "pending", False), "本番第 2 集让出来了，要能自动下"
    assert _row(ids["a1"]) == (aid, "sent", False)
    assert _row(ids["m2"]) == (new, "sent", False)
    assert _row(ids["m1"]) == (new, "pending", False), "它在新番里也没有着落；『不属于本季』是对原来那部说的"
    with get_session() as s:
        b, a = s.get(Anime, new), s.get(Anime, aid)
        assert (b.confirmed, b.rejected, b.bangumi_id, b.quarter) == (False, False, None, "26D")
        assert a.finished_at is None and a.confirmed and a.bangumi_id == 568525
        owner = {al.title: al.anime_id for al in s.exec(select(AnimeAlias))}
    assert owner == {"朱色假面": aid, "假面骑士MY-TH": new}, "对照不跟着走的话，下一条种子又回到原来那部"


def test_split_is_not_retried_until_a_new_episode(mixed, cfg):
    """拆出来的番不会马上被后台再认一遍。"""
    import config
    from core import anime
    from db import get_session
    from db.models import Anime
    res = anime.split_anime(mixed[0], [("假面骑士MY-TH", 1)])
    with get_session() as s:
        assert s.get(Anime, res["id"]).enrich_tries >= config.REENRICH_MAX_TRIES


@pytest.mark.parametrize("keys", [[], [("没这个名字", 1)], [("朱色假面", 1), ("假面骑士MY-TH", 1)]],
                         ids=["没选", "不在这部番里", "全选"])
def test_split_refuses_nonsense(mixed, keys):
    from core import anime
    aid, ids = mixed
    assert anime.split_anime(aid, keys) is None
    assert _row(ids["m2"])[0] == aid


def test_split_takes_names_that_only_came_from_backfill(mixed):
    """补齐收进来的种子没登记过对照：拆出去时要补登记，否则那个番名的下一集又回到原来那部。"""
    from core import anime
    from db import get_session
    from db.models import AnimeAlias
    aid, ids = mixed
    with get_session() as s:
        s.delete(s.exec(select(AnimeAlias).where(AnimeAlias.title == "假面骑士MY-TH")).one())
        s.commit()
    new = anime.split_anime(aid, [("假面骑士MY-TH", 1)])["id"]
    with get_session() as s:
        assert s.exec(select(AnimeAlias.anime_id).where(AnimeAlias.title == "假面骑士MY-TH")).one() == new


def test_split_leaves_a_name_that_belongs_to_another_show(mixed):
    """这个番名后来已经登记给了别的番：只搬这里的旧种子，不动人家的对照，也不能撞唯一约束整个失败。"""
    from core import anime
    from db import get_session
    from db.models import Anime, AnimeAlias
    aid, ids = mixed
    with get_session() as s:
        c = Anime(title="假面骑士", quarter="26D")
        s.add(c)
        s.flush()
        al = s.exec(select(AnimeAlias).where(AnimeAlias.title == "假面骑士MY-TH")).one()
        al.anime_id = other = c.id
        s.add(al)
        s.commit()
    res = anime.split_anime(aid, [("假面骑士MY-TH", 1)])
    assert res["moved"] == 2 and _row(ids["m2"])[0] == res["id"]
    with get_session() as s:
        assert s.exec(select(AnimeAlias.anime_id).where(AnimeAlias.title == "假面骑士MY-TH")).one() == other


@pytest.mark.parametrize("policy,want", [("review", "review"), ("auto", "unmatched")])
def test_split_keeps_the_review_policy(mixed, policy, want):
    """只来自人工审核源的番名，拆出来认出 bgm 之后仍要人点头；标成 unmatched 的话后台会自动确认、直接开始下。"""
    from sqlmodel import delete

    from core import anime
    from db import get_session
    from db.models import Anime, AnimeTorrent, SourceGroup
    aid, ids = mixed
    with get_session() as s:
        s.exec(delete(SourceGroup))
        s.add(SourceGroup(name="某组", site="mikan", policy=policy, subgroups="ANi"))
        for t in s.exec(select(AnimeTorrent)):
            t.site = "mikan"
            s.add(t)
        s.commit()
    new = anime.split_anime(aid, [("假面骑士MY-TH", 1)])["id"]
    with get_session() as s:
        assert s.get(Anime, new).confirm_reason == want


def test_split_undoes_the_fold(mixed):
    """原来那部按自己的偏移折过集号：搬走的行要还原成标题里的号，那个偏移对另一部番不成立；
    而它占过的是折完的第 2 集，本番被挡住的第 2 集要照常放回来。"""
    from core import anime
    from db import get_session
    from db.models import Anime, AnimeTorrent
    aid, ids = mixed
    with get_session() as s:
        a, t = s.get(Anime, aid), s.get(AnimeTorrent, ids["m2"])
        a.ep_offset, t.raw_title = 12, "[ANi] 假面骑士MY-TH - 14"
        s.add(a), s.add(t)
        s.commit()
    anime.split_anime(aid, [("假面骑士MY-TH", 1)])
    with get_session() as s:
        assert s.get(AnimeTorrent, ids["m2"]).episode == 14
    assert _row(ids["a2"]) == (aid, "pending", False)


def test_names_in_lists_empty_aliases_too(mixed):
    from core import anime
    from db import get_session
    from db.models import AnimeAlias
    aid, _ = mixed
    with get_session() as s:
        s.add(AnimeAlias(title="假面騎士", season=1, anime_id=aid))
        s.commit()
    got = {d["key"][0]: (d["torrents"], d["have"], d["eps"]) for d in anime.names_in(aid)}
    assert got == {"朱色假面": (2, 1, [1, 2]), "假面骑士MY-TH": (2, 1, [1, 2]), "假面騎士": (0, 0, [])}
