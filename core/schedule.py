"""每日放送：在追的番通常周几、几点到，这一周到了没有。只读，纯展示，不影响任何下载判定。

【时刻从哪来】不用 bgm 的 air_weekday 当主判据：那是首播日的星期（电视台口径），深夜档差一天、
网络先行差得更多（生产 26D：落在放送日当天的只有三成，当天或次日也才八成）。用户要知道的是
"这一集什么时候能看到"，所以按库里【每集第一次有种子发布的时刻】推：取最近几集的"星期+时刻"里
离其它几个最近的那个（中位的一种，休播、补发一两次不会带偏）。
"""
from datetime import datetime, timedelta
from typing import NamedTuple

from sqlmodel import select

import config
from core import anime, engine
from db import get_session
from db.models import Anime, AnimeTorrent

_WEEK_MIN = 7 * 24 * 60
_WEEK = timedelta(days=7)
_RECENT_EPS = 4                     # 拿最近几集推"通常几点到"
_MIN_WAIT = timedelta(days=4)       # 按平时的时刻推出来离上一集不到这么久的，对应的其实就是上一集（它提前到了），下一集要到下周；
                                    # 上一集是晚到的不算：那这个时刻说的就是下一集
_MAX_WAIT = timedelta(days=10)      # 离上一集这么久还没新的就不再列进放送表：一周一集，多等三天已经很宽

# 一集此刻的样子（页面按它配文案与颜色）
DONE, DOWNLOADING, WAITING, LATE, UPCOMING = "done", "downloading", "waiting", "late", "upcoming"


class _Line(NamedTuple):
    """一部番的集数时间线。first：{集号: 第一次有种子的本地时刻}；order：按时刻排好的集号；rows：{集号: 种子行}。"""
    first: dict
    order: list
    rows: dict

    @property
    def newest(self) -> int:
        return max(self.order)

    @property
    def last_at(self) -> datetime:
        return self.first[self.order[-1]]


def _minute_of_week(t: datetime) -> int:
    return t.weekday() * 1440 + t.hour * 60 + t.minute


def _gap(a: int, b: int) -> int:
    """两个"周内分钟"在环上的距离（周日 23:50 与周一 00:10 差 20 分钟，不是一周）。"""
    d = abs(a - b) % _WEEK_MIN
    return min(d, _WEEK_MIN - d)


def usual_slot(times: list[datetime]) -> int | None:
    """这几集通常在一周里的第几分钟到：离其它各集最近的那一个。平手取最新一集的。"""
    mins = [_minute_of_week(t) for t in times]
    if not mins:
        return None
    return min(reversed(mins), key=lambda m: sum(_gap(m, x) for x in mins))


def _season_no(e: int, line: _Line, a) -> int | None:
    """库里的集号 e 是本季第几集；判不出返回 None。
    bgm 记着首集号的续作在入库时就折成了 1..T；折不动的（JOJO 从 2 起，见 anime._abs_off）减掉前面几集。
    其余整部都超出总集数的（字幕组的号与 bgm 对不上）从见过的第一集数起；两套号混着的不猜。"""
    total, lo, off = a.total_episodes or 0, min(line.order), anime._abs_off(a)
    if not total:
        return None
    if off and lo > off:
        return e - off
    if line.newest <= total:
        return e
    return e - lo + 1 if lo > total else None


def _state_of(rows) -> str:
    """同一集的若干种子行 → 这一集此刻的样子。"""
    have = [r for r in rows if r.status in engine.HAVE_STATUSES]
    if not have:
        # 删掉的（看完删、或换版本）也算到手过；其余是待下 / 失败 / 跳过，还在等
        return DONE if any(r.status == "deleted" for r in rows) else WAITING
    if any((r.qb_progress or 0) >= 1 for r in have):
        return DONE
    return DOWNLOADING if config.QB_SYNC_STATUS else DONE


def _timelines(animes) -> dict:
    """{番 id: _Line}。没有正集的番不在结果里。两套集号混着来的番（ANi 写 24、Nix-Raws 写 12）按季内号合成
    同一集，口径与缺集检查一致（core.anime._episode_sets 的 folds）。"""
    ids = [a.id for a in animes]
    if not ids:
        return {}
    with get_session() as s:
        rows = list(s.exec(select(
            AnimeTorrent.anime_id, AnimeTorrent.episode, AnimeTorrent.status, AnimeTorrent.site,
            AnimeTorrent.release_time, AnimeTorrent.created_at, AnimeTorrent.qb_progress,
            AnimeTorrent.foreign_season).where(AnimeTorrent.anime_id.in_(ids), AnimeTorrent.episode >= 1)))
    folds = anime._episode_sets(ids).folds
    wins = {a.id: a for a in animes}
    by: dict = {}
    for r in rows:
        if anime._counts_as_seen(wins[r.anime_id], r.episode, r.status, r.release_time, r.foreign_season):
            ep = int(anime._fold_ep(int(r.episode), folds.get(r.anime_id)))
            by.setdefault(r.anime_id, {}).setdefault(ep, []).append(r)
    out = {}
    for aid, eps in by.items():
        first = {e: min(engine.release_local(r.site, r.release_time) or r.created_at for r in rs)
                 for e, rs in eps.items()}
        # "最近几集"按发布时刻取而不是按集号：补档进来的旧集号发布时刻是老的，自然排不到后面
        out[aid] = _Line(first, sorted(first, key=lambda e: (first[e], e)), eps)
    return out


def week_schedule(now: datetime | None = None) -> dict:
    """本周（周一到周日）的放送表。

    返回 {"today": 0~6, "days": [{"date", "items": [...]} × 7]}；item：
      anime_id / name / cover / at（到的时刻；没到的是预计时刻）/ episode（到了的那一集；没到的是下一集的号）
      / state（见上）/ progress（正在下时 0~1）/ last（这一集是不是最后一集）。
    只列在追的、还在更新的番：已经到了最后一集、这周也没有新到的不列（播完了）；离上一集超过 _MAX_WAIT 的也不列
    （休播或播完了 bgm 却多记一两集，番剧表的卡片上写着"晚了几天"，放送表不重复报）。
    """
    now = now or datetime.now()
    late_after = timedelta(hours=config.ANIME_SCHEDULE_LATE_H)
    start = datetime(now.year, now.month, now.day) - timedelta(days=now.weekday())
    end = start + _WEEK
    out = {"today": now.weekday(),
           "days": [{"date": (start + timedelta(days=i)).date(), "items": []} for i in range(7)]}
    with get_session() as s:
        # 先按"最近入过库"圈出候选番：放送表只关心还在更新的，老番的几千行种子不必拉
        recent = {i for i in s.exec(select(AnimeTorrent.anime_id).where(
            AnimeTorrent.created_at >= start - _MAX_WAIT - timedelta(days=2)).distinct()) if i}
        animes = list(s.exec(select(Anime).options(anime._NO_SUMMARY).where(
            *anime.subscribed_where(), Anime.id.in_(recent)))) if recent else []
    lines = _timelines(animes)
    for a in animes:
        ln = lines.get(a.id)
        if ln is None:
            continue
        total = a.total_episodes or 0
        base = {"anime_id": a.id, "name": anime.display_of(a), "cover": a.cover_url}
        came = [e for e in ln.order if start <= ln.first[e] < end]
        if came:
            # 一周里来了两集（连播、补发）：放最后来的那一集，另一集在『新入库』里看得到
            e = came[-1]
            st = _state_of(ln.rows[e])
            out["days"][(ln.first[e] - start).days]["items"].append({
                **base, "at": ln.first[e], "episode": e, "state": st,
                "last": (_season_no(e, ln, a) or 0) >= total > 0,
                "progress": max(((r.qb_progress or 0) for r in ln.rows[e] if r.status in engine.HAVE_STATUSES),
                                default=0) if st == DOWNLOADING else None})
            continue
        no = _season_no(ln.newest, ln, a)
        if no is not None and no >= total:
            continue                      # 最后一集已经到过了，这周没有新的是正常的
        due = start + timedelta(minutes=usual_slot([ln.first[e] for e in ln.order[-_RECENT_EPS:]]))
        gap = due - ln.last_at
        late_last = len(ln.order) > 1 and ln.last_at - ln.first[ln.order[-2]] > _WEEK + timedelta(days=1)
        if gap > _MAX_WAIT or (gap < _MIN_WAIT and not late_last):
            continue
        out["days"][due.weekday()]["items"].append({
            **base, "at": due, "episode": ln.newest + 1, "last": no is not None and no + 1 >= total,
            "state": LATE if now - due > late_after else UPCOMING, "progress": None})
    for d in out["days"]:
        d["items"].sort(key=lambda x: (x["at"], x["anime_id"]))
    return out


def card_notes(animes, now: datetime | None = None) -> dict:
    """番剧表卡片上番名下面那一行小字：{番 id: (文案, 是不是该留意)}。

    · 还在更新：『下集约 周三 22:30』；过了预计时刻一天以上：『第 11 集晚了 6 天』（要留意：休播、断更、漏收都长这样，
      缺集提示要再等两周余量才出，这里先让人看见）；
    · 静默超过『断更提醒』天数再加一周：『6 周没更新』；播完了、判过已下齐的、没在追的：不写。
    起算点用【见过的】最大集号（含没下的）：被锁定源挡住的那一集已经有种子了，不能说成没人发。"""
    now = now or datetime.now()
    tracked = [a for a in animes if anime.is_subscribed(a) and a.finished_at is None]
    lines = _timelines(tracked)
    out = {}
    for a in tracked:
        ln = lines.get(a.id)
        if ln is None:
            continue
        no = _season_no(ln.newest, ln, a)
        if no is not None and no >= a.total_episodes:
            continue
        quiet = now - ln.last_at
        due = ln.last_at + _WEEK
        if quiet > _WEEK + timedelta(days=max(7, config.ANIME_IDLE_DAYS)):
            out[a.id] = (f"{quiet.days // 7} 周没更新", False)
        elif now - due >= timedelta(days=1):
            out[a.id] = (f"第 {ln.newest + 1} 集晚了 {(now - due).days} 天", True)
        else:
            day = "今天" if due.date() == now.date() else "一二三四五六日"[due.weekday()]
            out[a.id] = (f"下集约 {day if day == '今天' else '周' + day} {due:%H:%M}", False)
    return out
