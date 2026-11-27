"""Rating 3.0 — наша аппроксимация рейтинга HLTV 3.0.

HLTV 3.0 (лето 2025) = Rating 2.1 с поправкой на экономику + метрика Round Swing.
Шесть под-рейтингов: Kills, Damage, Survival, KAST, Multi-Kills, Round Swing.

Здесь для каждого игрока за последние 8 ИГРОВЫХ ДНЕЙ считаются 6 под-рейтингов,
нормируются к среднему по пулу (=1.0) и смешиваются с весами W. Итог имеет
средний ≈ 1.00 по пулу и сравним с шкалой HLTV.

Экономика: киллы взвешиваются по эквипу сторон в раунде (antieco-килл стоит
дешевле). Точные веса HLTV не публикует — это наша прозрачная модель.
"""
import sqlite3
from collections import defaultdict
import statistics as st

# --- параметры модели (наши; уточняются при подборе β) ---
# flash — 7-й под-рейтинг (флеш-ассисты/раунд, нормирован к среднему по пулу).
# Итог делится на сумму весов (нормировка на 1.0).
W = {"kills": 0.28, "dmg": 0.18, "surv": 0.10, "kast": 0.14, "multi": 0.10,
     "swing": 0.20, "flash": 0.06}
W_SUM = sum(W.values())
S_SWING = 13.0          # масштаб свинга (п.п./раунд → безразмерный индекс)
ECO_FLOOR = 0.25        # вес antieco-килла (эквип жертвы << эквипа убийцы)

# Флеш-под-оценка входит в Rating 3.0 ТОЛЬКО для игр с этой даты и позже.
# Для более ранних дней fpar=0 (Rating 3.0 считается как до флеш-фичи) —
# флеш-данные прошлых демок на рейтинг/медали не влияют.
FLASH_FROM = "2026-11-27"


def _f(row, key):
    """Поле строки или 0 (нет колонки / NULL — до бэкфилла флеш-данных)."""
    try:
        v = row[key]
    except (IndexError, KeyError):
        return 0
    return v or 0


def _side_maps(conn):
    """(match_id, round) -> {'A': side, 'B': side} через дельты счёта."""
    rounds = defaultdict(list)
    for r in conn.execute(
        "SELECT demo_match_id, number, winner_side, score_a, score_b, equip_a, equip_b "
        "FROM demo_rounds ORDER BY demo_match_id, number"
    ):
        rounds[r["demo_match_id"]].append(r)
    side_map, equip = {}, {}
    for mid, rs in rounds.items():
        pa = pb = 0
        a_side = None
        for r in rs:
            ws = r["winner_side"]
            if r["score_a"] > pa:
                a_side = ws
            elif r["score_b"] > pb:
                a_side = "3" if ws == "2" else "2"
            pa, pb = r["score_a"], r["score_b"]
            if a_side:
                side_map[(mid, r["number"])] = {"A": a_side,
                                                "B": ("3" if a_side == "2" else "2")}
            equip[(mid, r["number"])] = {"A": r["equip_a"], "B": r["equip_b"]}
    return side_map, equip


def _eco_weighted_kills(conn):
    """Сумма эко-взвешенных киллов по игрокам."""
    side_map, equip = _side_maps(conn)

    def team_by_side(mid, rn, side):
        m = side_map.get((mid, rn))
        if not m:
            return None
        return "A" if m["A"] == side else "B"

    out = defaultdict(float)
    for k in conn.execute(
        "SELECT demo_match_id, round_number, killer, victim_side, killer_side FROM demo_kills"
    ):
        mid, rn = k["demo_match_id"], k["round_number"]
        vteam = team_by_side(mid, rn, k["victim_side"])
        kteam = team_by_side(mid, rn, k["killer_side"])
        if not vteam or not kteam:
            out[k["killer"]] += 1.0
            continue
        ev, ek = equip[(mid, rn)][vteam], equip[(mid, rn)][kteam]
        if not ev or not ek:
            out[k["killer"]] += 1.0
            continue
        ratio = min(ev, ek) / max(ev, ek)
        out[k["killer"]] += ECO_FLOOR + (1 - ECO_FLOOR) * ratio
    return out


def _agg(sel, ekills, flash_on=True, flash_from=None):
    R = sum(x["rounds"] for x in sel) or 1
    kills = sum(x["kills"] for x in sel)
    deaths = sum(x["deaths"] for x in sel)
    kast = sum(x["kast"] * x["rounds"] for x in sel) / R
    adr = sum(x["adr"] * x["rounds"] for x in sel) / R
    sw = sum(x["swing"] for x in sel)
    swr = sum(x["swing_rounds"] for x in sel)
    m2 = sum(x["multi_2k"] for x in sel)
    m3 = sum(x["multi_3k"] for x in sel)
    m4 = sum(x["multi_4k"] for x in sel)
    m5 = sum(x["multi_5k"] for x in sel)
    singles = kills - (2 * m2 + 3 * m3 + 4 * m4 + 5 * m5)
    mk = (singles + 4 * m2 + 9 * m3 + 16 * m4 + 25 * m5) / R / 1.277
    if flash_on:
        src = sel if flash_from is None else [x for x in sel if x["match_date"] >= flash_from]
        flash_assists = sum(_f(x, "flash_assists") for x in src)
    else:
        flash_assists = 0
    return {"ekpr": ekills / R, "adr": adr, "surv": (R - deaths) / R,
            "kast": kast, "mk": mk, "swpr": (sw / swr if swr else 0.0),
            "fpar": flash_assists / R}


def compute_rating3(conn):
    """{player: rating3} за последние 8 игровых дней игрока. Средний по пулу ≈ 1.0."""
    side_map, _ = _side_maps(conn)
    ekills = _eco_weighted_kills(conn)
    rows = conn.execute(
        "SELECT dps.*, dm.match_date FROM demo_player_stats dps "
        "JOIN demo_matches dm ON dps.demo_match_id = dm.id WHERE dm.match_date IS NOT NULL"
    ).fetchall()
    by = defaultdict(lambda: defaultdict(list))
    for r in rows:
        by[r["player_name"]][r["match_date"]].append(r)

    use_flash = bool(rows) and max(r["match_date"] for r in rows) >= FLASH_FROM
    agg = {}
    for p, bd in by.items():
        sel = [x for d in sorted(bd)[-8:] for x in bd[d]]
        agg[p] = _agg(sel, ekills[p], flash_on=use_flash, flash_from=FLASH_FROM)
    if not agg:
        return {}
    mean = {k: (st.mean(a[k] for a in agg.values()) or 1.0) for k in
            ("ekpr", "adr", "surv", "kast", "mk", "swpr", "fpar")}

    def _idx(a):
        return {
            "kills": a["ekpr"] / mean["ekpr"],
            "dmg": a["adr"] / mean["adr"],
            "surv": a["surv"] / mean["surv"],
            "kast": a["kast"] / mean["kast"],
            "multi": a["mk"] / mean["mk"],
            "swing": 1 + (a["swpr"] - mean["swpr"]) / S_SWING,
            "flash": a["fpar"] / mean["fpar"],
        }

    return {p: round(sum(W[k] * v for k, v in _idx(a).items()) / W_SUM, 3)
            for p, a in agg.items()}


# ── Вариант «за конкретные игровые дни» (для MVP/EVP/ушастой дня) ──
# Дневные номинации считаются по Rating 3.0 ИМЕННО этого дня, а не по 8-дневному
# агрегату игрока. Нормировка — по среднему среди игроков, попавших в эти дни.

def _side_maps_ids(conn, match_ids):
    rounds = defaultdict(list)
    for r in conn.execute(
        "SELECT demo_match_id, number, winner_side, score_a, score_b, equip_a, equip_b "
        "FROM demo_rounds"
    ):
        if r["demo_match_id"] in match_ids:
            rounds[r["demo_match_id"]].append(r)
    side_map, equip = {}, {}
    for mid, rs in rounds.items():
        pa = pb = 0
        a_side = None
        for r in rs:
            ws = r["winner_side"]
            if r["score_a"] > pa:
                a_side = ws
            elif r["score_b"] > pb:
                a_side = "3" if ws == "2" else "2"
            pa, pb = r["score_a"], r["score_b"]
            if a_side:
                side_map[(mid, r["number"])] = {"A": a_side,
                                                "B": ("3" if a_side == "2" else "2")}
            equip[(mid, r["number"])] = {"A": r["equip_a"], "B": r["equip_b"]}
    return side_map, equip


def _eco_kills_ids(conn, match_ids):
    side_map, equip = _side_maps_ids(conn, match_ids)

    def team_by_side(mid, rn, side):
        m = side_map.get((mid, rn))
        return ("A" if m["A"] == side else "B") if m else None

    out = defaultdict(float)
    for k in conn.execute(
        "SELECT demo_match_id, round_number, killer, victim_side, killer_side FROM demo_kills"
    ):
        mid, rn = k["demo_match_id"], k["round_number"]
        if mid not in match_ids:
            continue
        vteam = team_by_side(mid, rn, k["victim_side"])
        kteam = team_by_side(mid, rn, k["killer_side"])
        if not vteam or not kteam:
            out[k["killer"]] += 1.0
            continue
        ev, ek = equip[(mid, rn)][vteam], equip[(mid, rn)][kteam]
        if not ev or not ek:
            out[k["killer"]] += 1.0
            continue
        ratio = min(ev, ek) / max(ev, ek)
        out[k["killer"]] += ECO_FLOOR + (1 - ECO_FLOOR) * ratio
    return out


def compute_rating3_dates(conn, dates):
    """{player: rating3} по демо-данным за указанные игровые дни. Средний ≈ 1.0."""
    dates = set(dates)
    use_flash = bool(dates) and max(dates) >= FLASH_FROM
    mids = set()
    for r in conn.execute("SELECT id, match_date FROM demo_matches WHERE match_date IS NOT NULL"):
        if r["match_date"] in dates:
            mids.add(r["id"])
    if not mids:
        return {}
    ekills = _eco_kills_ids(conn, mids)
    by = defaultdict(list)
    for r in conn.execute("SELECT * FROM demo_player_stats"):
        if r["demo_match_id"] in mids:
            by[r["player_name"]].append(r)
    agg = {p: _agg(sel, ekills[p], flash_on=use_flash) for p, sel in by.items()}
    if not agg:
        return {}
    mean = {k: (st.mean(a[k] for a in agg.values()) or 1.0) for k in
            ("ekpr", "adr", "surv", "kast", "mk", "swpr", "fpar")}

    def _idx(a):
        return {
            "kills": a["ekpr"] / mean["ekpr"],
            "dmg": a["adr"] / mean["adr"],
            "surv": a["surv"] / mean["surv"],
            "kast": a["kast"] / mean["kast"],
            "multi": a["mk"] / mean["mk"],
            "swing": 1 + (a["swpr"] - mean["swpr"]) / S_SWING,
            "flash": a["fpar"] / mean["fpar"],
        }
    return {p: round(sum(W[k] * v for k, v in _idx(a).items()) / W_SUM, 3)
            for p, a in agg.items()}
