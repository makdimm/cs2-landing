from fastapi import FastAPI, Request, Query, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
import sqlite3
import os
import re
import shutil
import asyncio
from urllib.parse import quote

app = FastAPI(title="CS2 HiddenAI")

DB_PATH = os.getenv("DB_PATH", "/db/cs_bot.db")
WORK_DB = "/tmp/cs_bot_copy.db"

REFRESH_INTERVAL = int(os.getenv("DB_REFRESH_SEC", "30"))

PHOTOS_ROOT = "photos"
PHOTOS_PLAYERS = os.path.join(PHOTOS_ROOT, "players")
os.makedirs(PHOTOS_PLAYERS, exist_ok=True)

app.mount("/photos", StaticFiles(directory=PHOTOS_ROOT), name="photos")

HL_DIR = os.path.join(PHOTOS_ROOT, "highlights")
os.makedirs(HL_DIR, exist_ok=True)
HL_ALLOW_IPS = {ip.strip() for ip in os.getenv("HL_ALLOW_IPS", "").split(",") if ip.strip()}
HL_MAX_BYTES = int(os.getenv("HL_MAX_MB", "80")) * 1024 * 1024


@app.post("/api/hl-upload")
async def hl_upload(request: Request, name: str = Query(...)):
    xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    ip = xff or (request.client.host if request.client else "")
    if HL_ALLOW_IPS and ip not in HL_ALLOW_IPS:
        raise HTTPException(status_code=403, detail=f"ip {ip} not allowed")
    if not name.lower().endswith(".mp4"):
        raise HTTPException(status_code=400, detail="mp4 only")
    data = await request.body()
    if len(data) > HL_MAX_BYTES:
        raise HTTPException(status_code=413, detail="too big")
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    with open(os.path.join(HL_DIR, safe), "wb") as fh:
        fh.write(data)
    return {"ok": True, "url": f"/photos/highlights/{safe}", "bytes": len(data)}


def find_player_photo(player_name):
    """Ищет фото игрока в photos/players/<ник>.<ext>, затем в photos/<ник>.<ext>.
    Возвращает URL для отдачи или None."""
    exts = (".jpg", ".jpeg", ".png", ".webp", ".JPG", ".JPEG", ".PNG", ".WEBP")
    for rel in (PHOTOS_PLAYERS, PHOTOS_ROOT):
        for ext in exts:
            path = os.path.join(rel, player_name + ext)
            if os.path.isfile(path):
                prefix = "/photos/players/" if rel == PHOTOS_PLAYERS else "/photos/"
                return prefix + quote(player_name + ext, safe="")
    return None

def init_db():
    if os.path.exists(DB_PATH):
        shutil.copy2(DB_PATH, WORK_DB)

init_db()


async def refresh_db_loop():
    """Фоновое обновление копии БД каждые REFRESH_INTERVAL секунд"""
    while True:
        await asyncio.sleep(REFRESH_INTERVAL)
        try:
            if os.path.exists(DB_PATH):
                shutil.copy2(DB_PATH, WORK_DB)
        except Exception:
            pass


@app.on_event("startup")
async def startup():
    asyncio.create_task(refresh_db_loop())

templates = Jinja2Templates(directory="templates")

def get_db():
    conn = sqlite3.connect(WORK_DB, timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def get_last_game_dates(conn, limit=8):
    rows = conn.execute(
        "SELECT DISTINCT match_date FROM matches ORDER BY match_date DESC LIMIT ?",
        (limit,)
    ).fetchall()
    return sorted([r[0] for r in rows])


def get_player_last_dates(conn, player_name, limit=8):
    """Последние N игровых дней КОНКРЕТНОГО игрока (персонально)."""
    rows = conn.execute(
        "SELECT DISTINCT m.match_date FROM player_stats ps JOIN matches m ON ps.match_id=m.id "
        "WHERE ps.player_name = ? ORDER BY m.match_date DESC LIMIT ?",
        (player_name, limit)
    ).fetchall()
    return sorted([r[0] for r in rows])


PLAYER_LAST8_IN = (
    "m.match_date IN ("
    "SELECT DISTINCT m2.match_date FROM player_stats ps2 JOIN matches m2 ON ps2.match_id=m2.id "
    "WHERE ps2.player_name = ps.player_name ORDER BY m2.match_date DESC LIMIT 8)"
)

# То же окно, но по ДЕМО-таблицам (demo_player_stats/demo_matches) — для флеш-метрик.
DEMO_PLAYER_LAST8_IN = (
    "dm.match_date IN ("
    "SELECT DISTINCT dm2.match_date FROM demo_player_stats dps2 "
    "JOIN demo_matches dm2 ON dps2.demo_match_id=dm2.id "
    "WHERE dps2.player_name = dps.player_name ORDER BY dm2.match_date DESC LIMIT 8)"
)


def estimate_day_maps(conn, match_date):
    match_ids = conn.execute(
        "SELECT id, score_a, score_b FROM matches WHERE match_date=?",
        (match_date,)
    ).fetchall()
    total_maps = 0
    for match in match_ids:
        sa, sb = match["score_a"], match["score_b"]
        total_kills = conn.execute(
            "SELECT COALESCE(SUM(kills),0) FROM player_stats WHERE match_id=?",
            (match["id"],)
        ).fetchone()[0]
        series_maps = sa + sb if (sa is not None and sb is not None and sa <= 3 and sb <= 3 and sa + sb > 0) else 0
        # Защита (18.09.2026): счёт серии сверяем с киллами — одна карта даёт 130+ убийств.
        # Если счёт серии обещает больше карт, чем подтверждают убийства, считаем по киллам.
        if series_maps and (total_kills <= 0 or total_kills / series_maps >= 130):
            total_maps += series_maps
            continue
        total_maps += max(1, round(total_kills / 150.0))
    return total_maps


# ── Клатч-бонус в медальный рейтинг (вариант 1, только со следующей игры) ──
# Применяется ТОЛЬКО к игровым дням >= CLUTCH_BONUS_FROM. Прошлые дни не пересчитываются.
CLUTCH_BONUS_FROM = "2026-11-10"
CLUTCH_BONUS_PER_POINT = 0.04  # очков за очко клатча (1v1=1 ... 1v5=5)


def _clutch_bonus(day, clutch_points):
    """Бонус к медальному рейтингу за клатчи. До CLUTCH_BONUS_FROM — 0.0."""
    if str(day) < CLUTCH_BONUS_FROM:
        return 0.0
    return CLUTCH_BONUS_PER_POINT * float(clutch_points or 0)


def get_rating3_map():
    """{player: Rating 3.0} за последние 8 игровых дней игрока (см. rating3.py).
    Учитывает ручные override из таблицы r3_override (как в боте) — по нику."""
    conn = get_db()
    try:
        from rating3 import compute_rating3
        r3 = compute_rating3(conn)
        try:
            rows = conn.execute("SELECT game_date, nick, r3 FROM r3_override").fetchall()
        except Exception:
            rows = []
        for row in rows:
            nick = row["nick"]
            if nick in r3:
                r3[nick] = round(float(row["r3"]), 3)
            else:
                r3[nick] = round(float(row["r3"]), 3)
        return r3
    except Exception:
        return {}
    finally:
        conn.close()


def get_kd_rating(limit=20):
    conn = get_db()
    sql = f"""
        SELECT ps.player_name,
               COUNT(DISTINCT m.match_date) AS games,
               ROUND(CAST(SUM(ps.kills) AS REAL) / MAX(SUM(ps.deaths), 1), 2) AS kd,
               ROUND(AVG(ps.adr), 1) AS adr,
               SUM(ps.kills) AS kills, SUM(ps.deaths) AS deaths
        FROM player_stats ps
        JOIN matches m ON ps.match_id = m.id
        WHERE {PLAYER_LAST8_IN}
        GROUP BY ps.player_name
        ORDER BY CASE WHEN games >= 3 THEN 0 ELSE 1 END, kd DESC LIMIT ?
    """
    rows = conn.execute(sql, (limit,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_hs_rating(limit=20):
    conn = get_db()
    sql = f"""
        SELECT ps.player_name,
               COUNT(DISTINCT m.match_date) AS games,
               ROUND(AVG(ps.hs_percent), 1) AS hs,
               SUM(ps.kills) AS kills, SUM(ps.deaths) AS deaths,
               ROUND(AVG(ps.kd), 2) AS kd
        FROM player_stats ps
        JOIN matches m ON ps.match_id = m.id
        WHERE {PLAYER_LAST8_IN}
        GROUP BY ps.player_name
        ORDER BY CASE WHEN games >= 3 THEN 0 ELSE 1 END, hs DESC LIMIT ?
    """
    rows = conn.execute(sql, (limit,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_winrate_stats(limit=20, min_days=1, last_n=8):
    """Винрейт по последним N игровым дням КАЖДОГО игрока (персонально)."""
    conn = get_db()
    player_rows = conn.execute("SELECT DISTINCT player_name FROM player_stats").fetchall()
    out = []
    for pr in player_rows:
        name = pr["player_name"]
        dates = get_player_last_dates(conn, name, last_n)
        if not dates:
            continue
        placeholders = ','.join('?' * len(dates))

        matches = conn.execute(f"""
            SELECT m.id, m.match_date, m.winner, m.score_a, m.score_b
            FROM matches m
            WHERE m.match_date IN ({placeholders})
            ORDER BY m.match_date, m.id
        """, dates).fetchall()

        day_winners = {}
        for d in dates:
            day_matches = [r for r in matches if r["match_date"] == d]
            winner = compute_day_winner(day_matches)
            if winner is None:
                a_rounds = sum(r["score_a"] or 0 for r in day_matches)
                b_rounds = sum(r["score_b"] or 0 for r in day_matches)
                winner = "Team A" if a_rounds >= b_rounds else "Team B"
            day_winners[d] = winner

        rows = conn.execute(f"""
            SELECT DISTINCT ps.team, m.match_date
            FROM player_stats ps
            JOIN matches m ON ps.match_id=m.id
            WHERE ps.player_name = ? AND m.match_date IN ({placeholders})
        """, (name, *dates)).fetchall()

        seq = []
        played = won = 0
        for d in dates:
            row = next((r for r in rows if r["match_date"] == d), None)
            if row is None:
                continue
            w = (row["team"] == day_winners[d])
            seq.append(w)
            played += 1
            if w:
                won += 1

        if played < min_days:
            continue
        lost = played - won
        wr = round(won * 100.0 / played, 1)
        bar = "".join("W" if v else "L" for v in seq)
        out.append({"name": name, "played": played, "won": won, "lost": lost, "wr": wr, "bar": bar})

    conn.close()
    out.sort(key=lambda x: (0 if x["played"] >= 3 else 1, -x["wr"], -x["played"]))
    return out[:limit]


def _match_map_wins(m):
    """Сколько КАРТ взяла каждая команда в одной ссылке (матче).

    Ссылка-серия (bo3/bo5): score — это уже выигранные карты (0:3, 2:1).
    Ссылка на одну карту: score — это раунды (13:8) → карту берёт победитель.
    """
    sa = float(m["score_a"] or 0)
    sb = float(m["score_b"] or 0)
    if max(sa, sb) >= 10:  # похоже на раунды одной карты
        return (1.0, 0.0) if sa > sb else (0.0, 1.0)
    return sa, sb


def compute_day_winner(matches_) -> str | None:
    """Победитель игрового дня — серия до 3 побед (best-of-5).

    Сколько бы ссылок ни прислали за раз — это ОДИН игровой день, максимум 5 карт.
    Побеждает команда, которая ПЕРВОЙ забрала 3 карты. Карты, доигранные уже после
    этого («просто добегать»), на победителя дня НЕ влияют (в статистику игроков идут).

    Пример: ссылка 1 — 0:3 (команда B забрала 3 карты → день выигран), ссылки 2 и 3 —
    по одной карте команде A. Итог дня — Team B.
    """
    if not matches_:
        return None
    maps_a = maps_b = 0.0
    rounds_a = rounds_b = 0.0
    for m in matches_:
        ma, mb = _match_map_wins(m)
        maps_a += ma
        maps_b += mb
        rounds_a += float(m["score_a"] or 0)
        rounds_b += float(m["score_b"] or 0)
        # кто первым взял 3 карты — тот и выиграл день
        if maps_a >= 3 and maps_a > maps_b:
            return "Team A"
        if maps_b >= 3 and maps_b > maps_a:
            return "Team B"
    if maps_a > maps_b:
        return "Team A"
    if maps_b > maps_a:
        return "Team B"
    if rounds_a > rounds_b:
        return "Team A"
    if rounds_b > rounds_a:
        return "Team B"
    return None


def get_day_stats(limit=8):
    """Статы по игровым дням. limit=8 (последние 8 дней) для отображения; limit=None — вся история."""
    conn = get_db()
    if limit:
        days = conn.execute(
            "SELECT DISTINCT match_date FROM matches ORDER BY match_date DESC LIMIT ?",
            (limit,),
        ).fetchall()
    else:
        days = conn.execute(
            "SELECT DISTINCT match_date FROM matches ORDER BY match_date DESC"
        ).fetchall()
    result = []
    from rating3 import compute_rating3_dates
    for d in days:
        day = d[0]
        players = conn.execute(f"""
            SELECT ps.player_name,
                   SUM(ps.kills) AS kills, SUM(ps.deaths) AS deaths, SUM(ps.assists) AS assists,
                   ROUND(CAST(SUM(ps.kills) AS REAL) / MAX(SUM(ps.deaths), 1), 2) AS kd,
                   ROUND(AVG(ps.adr), 1) AS adr, ROUND(AVG(ps.hs_percent), 1) AS hs,
                   SUM(ps.plus_minus) AS pm, COUNT(DISTINCT ps.match_id) AS matches
            FROM player_stats ps JOIN matches m ON ps.match_id=m.id
            WHERE m.match_date=?
            GROUP BY ps.player_name ORDER BY kd DESC
        """, (day,)).fetchall()
        # Rating 3.0 ИМЕННО этого дня (как в get_mvp_evp); сортировка — по нему, фолбэк — K/D
        day_r3 = compute_rating3_dates(conn, {day})
        match_count = conn.execute("SELECT COUNT(*) FROM matches WHERE match_date=?", (day,)).fetchone()[0]
        plist = []
        for p in players:
            pd = dict(p)
            pd["rating3"] = day_r3.get(pd["player_name"])
            plist.append(pd)
        plist.sort(key=lambda x: (x["rating3"] is None, -(x["rating3"] or 0), -(x["kd"] or 0)))
        result.append({
            "date": day,
            "matches": match_count,
            "players": plist
        })
    conn.close()
    return result


def get_mvp_evp(limit=8):
    """MVP/EVP по игровым дням. limit=8 (последние 8 дней) для отображения; limit=None — вся история."""
    conn = get_db()
    if limit:
        days = conn.execute(
            "SELECT DISTINCT match_date FROM matches ORDER BY match_date DESC LIMIT ?",
            (limit,),
        ).fetchall()
    else:
        days = conn.execute("SELECT DISTINCT match_date FROM matches ORDER BY match_date DESC").fetchall()
    result = []
    from rating3 import compute_rating3_dates
    for d in days:
        day = d[0]
        matches_ = conn.execute(
            "SELECT winner, score_a, score_b FROM matches WHERE match_date=? ORDER BY id", (day,)
        ).fetchall()
        if not matches_:
            continue

        winner_team = compute_day_winner(matches_)
        if winner_team is None:
            ka = conn.execute("""
                SELECT COALESCE(SUM(ps.kills),0) FROM player_stats ps
                JOIN matches m ON ps.match_id=m.id WHERE m.match_date=? AND ps.team='Team A'
            """, (day,)).fetchone()[0]
            kb = conn.execute("""
                SELECT COALESCE(SUM(ps.kills),0) FROM player_stats ps
                JOIN matches m ON ps.match_id=m.id WHERE m.match_date=? AND ps.team='Team B'
            """, (day,)).fetchone()[0]
            winner_team = "Team A" if ka >= kb else "Team B"

        total_maps = estimate_day_maps(conn, day)
        # Rating 3.0 ИМЕННО этого дня (как медальный score); фолбэк — R2.0 + клатч-бонус
        day_r3 = compute_rating3_dates(conn, {day})

        players = conn.execute(f"""
            SELECT ps.player_name, ps.team,
                   SUM(ps.kills) AS kills, SUM(ps.deaths) AS deaths, SUM(ps.assists) AS assists,
                   ROUND(AVG(ps.adr),1) AS adr,
                   SUM(COALESCE(ps.fk,0) - COALESCE(ps.fd,0)) AS entries,
                   SUM(COALESCE(ps.clutch_1v5,0)*5+COALESCE(ps.clutch_1v4,0)*4+COALESCE(ps.clutch_1v3,0)*3+COALESCE(ps.clutch_1v2,0)*2+COALESCE(ps.clutch_1v1,0)) AS clutch_score,
                   SUM(COALESCE(ps.multikill_5k,0)*5+COALESCE(ps.multikill_4k,0)*4+COALESCE(ps.multikill_3k,0)*3+COALESCE(ps.multikill_2k,0)*2) AS multi_score,
                   SUM(COALESCE(ps.plus_minus,0)) AS pm
            FROM player_stats ps JOIN matches m ON ps.match_id=m.id
            WHERE m.match_date=?
            GROUP BY ps.player_name
        """, (day,)).fetchall()

        if len(players) < 4:
            continue

        rounds = total_maps * 26
        rated = []
        for p in players:
            kd = round(p["kills"] / max(p["deaths"], 1), 2)
            kpr = p["kills"] / rounds if rounds else 0
            dpr = p["deaths"] / rounds if rounds else 0
            apr = p["assists"] / rounds if rounds else 0
            ar = p["adr"] or 70
            r20 = (0.864 * kpr - 0.533 * dpr + 0.102 * apr + 0.0032 * ar + 0.061) * 2.0
            r3 = day_r3.get(p["player_name"])
            # MVP/EVP/ушастая — по Rating 3.0 дня; фолбэк — R2.0 + клатч-бонус
            score = r3 if r3 is not None else (r20 + _clutch_bonus(day, p["clutch_score"]))
            rated.append({
                "name": p["player_name"], "team": p["team"][-1],
                "kills": p["kills"], "deaths": p["deaths"], "kd": kd,
                "adr": p["adr"], "rating3": r3,
                "rating20": round(r20, 3),
                "_score": score
            })

        winners = [p for p in rated if p["team"] == winner_team[-1]]
        if not winners:
            continue

        mvp = max(winners, key=lambda x: x["_score"])
        worst = min(rated, key=lambda x: x["_score"])
        rest = sorted([p for p in rated if p["name"] != mvp["name"]], key=lambda x: x["_score"], reverse=True)
        for p in rated:
            p.pop("_score", None)
        result.append({
            "date": day, "maps": total_maps, "winner": winner_team[-1],
            "mvp": mvp,
            "evp": rest[:3],
            "worst": {
                "name": worst["name"],
                "team": worst["team"],
                "kills": worst["kills"],
                "deaths": worst["deaths"],
                "kd": worst["kd"],
                "adr": worst["adr"],
                "rating3": worst["rating3"],
            }
        })
    conn.close()
    return result


def get_medals_stats():
    """Медали за всю историю: читаем накопительную таблицу medal_history.
    Если таблицы нет или она пуста — падаем в прежний расчёт по дням."""
    conn = get_db()
    try:
        has_table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='medal_history'"
        ).fetchone()
        rows = []
        if has_table:
            rows = conn.execute(
                "SELECT match_date, player_name, medal, kd, adr FROM medal_history"
            ).fetchall()
    except Exception:
        rows = []
    finally:
        conn.close()

    if not rows:
        return _get_medals_stats_computed()

    stats = {}
    for r in rows:
        name = r["player_name"]
        st = stats.setdefault(name, {
            "player_name": name, "mvp_count": 0, "evp_count": 0, "worst_count": 0,
            "medals_total": 0, "_kd_sum": 0.0, "_adr_sum": 0.0,
            "_medal_days": 0,
        })
        medal = (r["medal"] or "").upper()
        if medal == "MVP":
            st["mvp_count"] += 1
        elif medal == "EVP":
            st["evp_count"] += 1
        elif medal == "WORST":
            st["worst_count"] += 1
        if medal in ("MVP", "EVP"):
            st["medals_total"] += 1
            st["_kd_sum"] += float(r["kd"] or 0)
            st["_adr_sum"] += float(r["adr"] or 0)
            st["_medal_days"] += 1

    conn = get_db()
    games_rows = conn.execute("""
        SELECT ps.player_name, COUNT(DISTINCT m.match_date) AS games
        FROM player_stats ps
        JOIN matches m ON ps.match_id = m.id
        GROUP BY ps.player_name
    """).fetchall()
    games_map = {row["player_name"]: row["games"] for row in games_rows}
    conn.close()

    out = []
    for name, st in stats.items():
        md = st["_medal_days"] or 1
        out.append({
            "player_name": name,
            "mvp_count": st["mvp_count"],
            "evp_count": st["evp_count"],
            "worst_count": st["worst_count"],
            "medals_total": st["medals_total"],
            "avg_kd": round(st["_kd_sum"] / md, 2),
            "avg_adr": round(st["_adr_sum"] / md, 1),
            "games": games_map.get(name, 0),
        })

    out.sort(key=lambda x: (-x["medals_total"], -x["mvp_count"], -x["avg_kd"], x["player_name"]))
    return out


def _get_medals_stats_computed():
    mvp_evp_days = get_mvp_evp(limit=None)
    if not mvp_evp_days:
        return []

    medal_stats = {}

    for day in mvp_evp_days:
        mvp = day.get("mvp")
        if mvp and mvp.get("name"):
            name = mvp["name"]
            stats = medal_stats.setdefault(name, {
                "player_name": name,
                "mvp_count": 0,
                "evp_count": 0,
                "worst_count": 0,
                "medals_total": 0,
                "_kd_sum": 0.0,
                "_adr_sum": 0.0,
                "_medal_days": 0,
            })
            stats["mvp_count"] += 1
            stats["medals_total"] += 1
            stats["_kd_sum"] += float(mvp.get("kd") or 0)
            stats["_adr_sum"] += float(mvp.get("adr") or 0)
            stats["_medal_days"] += 1

        for evp in day.get("evp", []):
            if not evp or not evp.get("name"):
                continue
            name = evp["name"]
            stats = medal_stats.setdefault(name, {
                "player_name": name,
                "mvp_count": 0,
                "evp_count": 0,
                "worst_count": 0,
                "medals_total": 0,
                "_kd_sum": 0.0,
                "_adr_sum": 0.0,
                "_medal_days": 0,
            })
            stats["evp_count"] += 1
            stats["medals_total"] += 1
            stats["_kd_sum"] += float(evp.get("kd") or 0)
            stats["_adr_sum"] += float(evp.get("adr") or 0)
            stats["_medal_days"] += 1

        worst = day.get("worst")
        if worst and worst.get("name"):
            name = worst["name"]
            stats = medal_stats.setdefault(name, {
                "player_name": name,
                "mvp_count": 0,
                "evp_count": 0,
                "worst_count": 0,
                "medals_total": 0,
                "_kd_sum": 0.0,
                "_adr_sum": 0.0,
                "_medal_days": 0,
            })
            stats["worst_count"] += 1

    if not medal_stats:
        return []

    conn = get_db()
    games_rows = conn.execute("""
        SELECT ps.player_name, COUNT(DISTINCT m.match_date) AS games
        FROM player_stats ps
        JOIN matches m ON ps.match_id = m.id
        GROUP BY ps.player_name
    """).fetchall()

    games_map = {row["player_name"]: row["games"] for row in games_rows}

    out = []
    for name, stats in medal_stats.items():
        medal_days = stats["_medal_days"] or 1
        out.append({
            "player_name": name,
            "mvp_count": stats["mvp_count"],
            "evp_count": stats["evp_count"],
            "worst_count": stats["worst_count"],
            "medals_total": stats["medals_total"],
            "avg_kd": round(stats["_kd_sum"] / medal_days, 2),
            "avg_adr": round(stats["_adr_sum"] / medal_days, 1),
            "games": games_map.get(name, 0),
        })

    conn.close()

    out.sort(key=lambda x: (-x["medals_total"], -x["mvp_count"], -x["avg_kd"], x["player_name"]))
    return out


def get_clutch_rating(limit=20):
    """Клатчи за последние 8 игровых дней КАЖДОГО игрока.

    Отдаём и СУММЫ (за весь период), и СРЕДНЕЕ ЗА ИГРОВОЙ ДЕНЬ:
    сумма ÷ число игровых дней игрока. Сортировка — по очкам в день.
    """
    conn = get_db()
    sql = f"""
        SELECT ps.player_name,
               COUNT(DISTINCT m.match_date) AS games,
               SUM(COALESCE(ps.clutch_1v5, 0)) AS c5,
               SUM(COALESCE(ps.clutch_1v4, 0)) AS c4,
               SUM(COALESCE(ps.clutch_1v3, 0)) AS c3,
               SUM(COALESCE(ps.clutch_1v2, 0)) AS c2,
               SUM(COALESCE(ps.clutch_1v1, 0)) AS c1,
               SUM(COALESCE(ps.clutch_1v5,0) + COALESCE(ps.clutch_1v4,0) + COALESCE(ps.clutch_1v3,0) + COALESCE(ps.clutch_1v2,0) + COALESCE(ps.clutch_1v1,0)) AS total,
               SUM(COALESCE(ps.clutch_1v5,0)*5 + COALESCE(ps.clutch_1v4,0)*4 + COALESCE(ps.clutch_1v3,0)*3 + COALESCE(ps.clutch_1v2,0)*2 + COALESCE(ps.clutch_1v1,0)) AS score
        FROM player_stats ps
        JOIN matches m ON ps.match_id = m.id
        WHERE {PLAYER_LAST8_IN}
        GROUP BY ps.player_name
        HAVING total > 0
        ORDER BY CASE WHEN games >= 3 THEN 0 ELSE 1 END, (CAST(score AS REAL) / games) DESC
        LIMIT ?
    """
    rows = conn.execute(sql, (limit,)).fetchall()
    conn.close()
    out = []
    for r in rows:
        d = dict(r)
        days = d["games"] or 1
        d["score_per_day"] = round(d["score"] / days, 2)
        d["total_per_day"] = round(d["total"] / days, 2)
        out.append(d)
    return out


def get_flash_stats(limit=50):
    """Флеш-активность за последние 8 игровых дней КАЖДОГО игрока (demo_player_stats).

    Метрики: флеш-ассисты (flash_assists), ослеплённое время в секундах
    (flash_duration) и число ослеплённых врагов (flash_count); по аналогии —
    тимфлеши: ослеплённые тиммейты (flash_team_count) и их суммарное время
    (flash_team_duration) — суммы и на игровой день.
    Сортировка — по среднему числу флеш-ассистов на игровой день (assists/day),
    а не по общему количеству флеш-ассистов.
    Данные накапливаются с будущих импортов демок (бэкфилла нет).
    """
    conn = get_db()
    try:
        sql = f"""
            SELECT dps.player_name,
                   COUNT(DISTINCT dm.match_date) AS games,
                   SUM(COALESCE(dps.flash_assists, 0)) AS flash_assists,
                   SUM(COALESCE(dps.flash_duration, 0)) AS flash_duration,
                   SUM(COALESCE(dps.flash_count, 0)) AS flash_count,
                   SUM(COALESCE(dps.flash_team_count, 0)) AS flash_team_count,
                   SUM(COALESCE(dps.flash_team_duration, 0)) AS flash_team_duration
            FROM demo_player_stats dps
            JOIN demo_matches dm ON dps.demo_match_id = dm.id
            WHERE dm.match_date IS NOT NULL AND {DEMO_PLAYER_LAST8_IN}
            GROUP BY dps.player_name
            ORDER BY CASE WHEN games >= 3 THEN 0 ELSE 1 END,
                     (CAST(SUM(COALESCE(dps.flash_assists, 0)) AS REAL)
                      / MAX(COUNT(DISTINCT dm.match_date), 1)) DESC,
                     flash_duration DESC, dps.player_name
            LIMIT ?
        """
        rows = conn.execute(sql, (limit,)).fetchall()
    except sqlite3.OperationalError:
        rows = []
    conn.close()
    out = []
    for r in rows:
        d = dict(r)
        days = d["games"] or 1
        d["assists_per_day"] = round(d["flash_assists"] / days, 2)
        d["duration_per_day"] = round((d["flash_duration"] or 0) / days, 1)
        d["blinded_per_day"] = round(d["flash_count"] / days, 2)
        d["team_blinded_per_day"] = round((d["flash_team_count"] or 0) / days, 2)
        d["team_duration_per_day"] = round((d["flash_team_duration"] or 0) / days, 1)
        out.append(d)
    return out


def get_entry_rating(limit=20):
    """Статистика по энтри за последние 8 игровых дней КАЖДОГО игрока: first kills / first deaths / разница."""
    conn = get_db()
    sql = f"""
        SELECT ps.player_name,
               COUNT(DISTINCT m.match_date) AS games,
               SUM(COALESCE(ps.fk, 0)) AS fk,
               SUM(COALESCE(ps.fd, 0)) AS fd,
               SUM(COALESCE(ps.fk, 0)) - SUM(COALESCE(ps.fd, 0)) AS diff,
               ROUND(CAST(SUM(COALESCE(ps.fk, 0)) AS REAL) / MAX(COUNT(DISTINCT m.match_date), 1), 2) AS fk_avg,
               ROUND(CAST(SUM(COALESCE(ps.fd, 0)) AS REAL) / MAX(COUNT(DISTINCT m.match_date), 1), 2) AS fd_avg
        FROM player_stats ps
        JOIN matches m ON ps.match_id = m.id
        WHERE {PLAYER_LAST8_IN}
        GROUP BY ps.player_name
        ORDER BY CASE WHEN games >= 3 THEN 0 ELSE 1 END, diff DESC, ps.player_name
        LIMIT ?
    """
    rows = conn.execute(sql, (limit,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_demo_stats(limit=50):
    """Демо-метрики (csda) ЗА ПОСЛЕДНИЕ 8 ИГРОВЫХ ДНЕЙ КАЖДОГО ИГРОКА + свинг (WPA)."""
    conn = get_db()
    try:
        rows = conn.execute("""
            SELECT dps.player_name,
                   dm.id AS mid,
                   dm.match_date AS match_date,
                   dps.rating2, dps.kast, dps.adr, dps.hs_percent,
                   dps.util_dmg_per_round, dps.kills, dps.deaths,
                   dps.first_kills, dps.trade_kills,
                   (COALESCE(dps.clutch_won_1v1,0)+COALESCE(dps.clutch_won_1v2,0)
                    +COALESCE(dps.clutch_won_1v3,0)+COALESCE(dps.clutch_won_1v4,0)
                    +COALESCE(dps.clutch_won_1v5,0)) AS clutches,
                   COALESCE(dps.swing,0) AS swing,
                   COALESCE(dps.swing_rounds,0) AS swing_rounds
            FROM demo_player_stats dps
            JOIN demo_matches dm ON dps.demo_match_id = dm.id
            WHERE dm.match_date IS NOT NULL
        """).fetchall()
    except sqlite3.OperationalError:
        rows = []
    try:
        from rating3 import compute_rating3
        r3map = compute_rating3(conn)   # Rating 3.0 по пулу (последние 8 дней)
    except Exception:
        r3map = {}
    conn.close()

    from collections import defaultdict
    by_player = defaultdict(lambda: defaultdict(list))
    for r in rows:
        by_player[r["player_name"]][r["match_date"]].append(r)

    def _avg(sel, key):
        vals = [r[key] for r in sel if r[key] is not None]
        return round(sum(vals) / len(vals), 2) if vals else None

    out = []
    for player, bydate in by_player.items():
        dates = sorted(bydate.keys())[-8:]          # последние 8 игровых дней игрока
        sel = [r for d in dates for r in bydate[d]]
        swing = sum(r["swing"] for r in sel)
        swing_rounds = sum(r["swing_rounds"] for r in sel)
        r2 = _avg(sel, "rating2")
        spr = round(swing / swing_rounds, 3) if swing_rounds else None
        rating3 = r3map.get(player, r2)   # Rating 3.0 (см. rating3.py)
        out.append({
            "player_name": player,
            "maps": len({r["mid"] for r in sel}),
            "rating2": r2,
            "rating3": rating3,
            "kast": _avg(sel, "kast"),
            "adr": _avg(sel, "adr"),
            "hs": _avg(sel, "hs_percent"),
            "util_pr": _avg(sel, "util_dmg_per_round"),
            "kills": sum(r["kills"] for r in sel),
            "deaths": sum(r["deaths"] for r in sel),
            "first_kills": sum(r["first_kills"] for r in sel),
            "trade_kills": sum(r["trade_kills"] for r in sel),
            "clutches": sum(r["clutches"] for r in sel),
            "swing": round(swing, 2),
            "swing_per_round": spr,
        })
    # игроки с >=3 мап впереди, затем по Rating 3.0
    out = [x for x in out if x["maps"] >= 9]        # отсекаем малый объём: менее 9 карт
    out.sort(key=lambda x: (x["maps"] < 3, -(x["rating3"] or 0)))
    return out[:limit]


def get_player_card(player_name):
    """Данные карточки игрока: агрегаты ЗА ПОСЛЕДНИЕ 8 ИГРОВЫХ ДНЕЙ ИГРОКА, разбивка по дням, медали (за всё время)."""
    conn = get_db()
    dates = get_player_last_dates(conn, player_name, 8)
    if not dates:
        conn.close()
        return None
    placeholders = ",".join("?" for _ in dates)
    row = conn.execute(f"""
        SELECT COUNT(DISTINCT m.match_date) AS days,
               COUNT(*) AS matches,
               SUM(ps.kills) AS kills, SUM(ps.deaths) AS deaths, SUM(ps.assists) AS assists,
               ROUND(AVG(ps.adr), 1) AS adr, ROUND(AVG(ps.hs_percent), 1) AS hs,
               SUM(COALESCE(ps.fk, 0)) AS fk, SUM(COALESCE(ps.fd, 0)) AS fd,
               SUM(COALESCE(ps.plus_minus, 0)) AS pm,
               SUM(COALESCE(ps.clutch_1v5,0)) AS c5, SUM(COALESCE(ps.clutch_1v4,0)) AS c4,
               SUM(COALESCE(ps.clutch_1v3,0)) AS c3, SUM(COALESCE(ps.clutch_1v2,0)) AS c2,
               SUM(COALESCE(ps.clutch_1v1,0)) AS c1,
               SUM(COALESCE(ps.multikill_5k,0)) AS mk5, SUM(COALESCE(ps.multikill_4k,0)) AS mk4,
               SUM(COALESCE(ps.multikill_3k,0)) AS mk3, SUM(COALESCE(ps.multikill_2k,0)) AS mk2
        FROM player_stats ps JOIN matches m ON ps.match_id = m.id
        WHERE ps.player_name = ? AND m.match_date IN ({placeholders})
    """, (player_name, *dates)).fetchone()

    if not row or not row["matches"]:
        conn.close()
        return None

    totals = dict(row)
    totals["kd"] = round((totals["kills"] or 0) / max(totals["deaths"] or 0, 1), 2)
    totals["clutch_score"] = (totals["c5"] or 0) * 5 + (totals["c4"] or 0) * 4 + (totals["c3"] or 0) * 3 + (totals["c2"] or 0) * 2 + (totals["c1"] or 0)

    days = conn.execute("""
        SELECT m.match_date AS date,
               SUM(ps.kills) AS kills, SUM(ps.deaths) AS deaths,
               ROUND(AVG(ps.adr), 1) AS adr, ROUND(AVG(ps.hs_percent), 1) AS hs,
               SUM(COALESCE(ps.fk,0)) AS fk, SUM(COALESCE(ps.fd,0)) AS fd,
               SUM(COALESCE(ps.plus_minus,0)) AS pm,
               SUM(COALESCE(ps.clutch_1v5,0)*5 + COALESCE(ps.clutch_1v4,0)*4 + COALESCE(ps.clutch_1v3,0)*3 + COALESCE(ps.clutch_1v2,0)*2 + COALESCE(ps.clutch_1v1,0)) AS clutch_score
        FROM player_stats ps JOIN matches m ON ps.match_id = m.id
        WHERE ps.player_name = ?
        GROUP BY m.match_date ORDER BY m.match_date DESC LIMIT 8
    """, (player_name,)).fetchall()
    by_day = []
    for d in days:
        dd = dict(d)
        dd["kd"] = round((dd["kills"] or 0) / max(dd["deaths"] or 0, 1), 2)
        by_day.append(dd)
    conn.close()

    medals = {"mvp": 0, "evp": 0, "worst": 0}
    for day in get_mvp_evp():
        mvp = day.get("mvp") or {}
        if mvp.get("name") == player_name:
            medals["mvp"] += 1
        for e in day.get("evp", []):
            if (e or {}).get("name") == player_name:
                medals["evp"] += 1
        w = day.get("worst") or {}
        if w.get("name") == player_name:
            medals["worst"] += 1

    return {"name": player_name, "totals": totals, "by_day": by_day, "medals": medals,
            "photo": find_player_photo(player_name)}


# ── API endpoints ──

@app.get("/api/kd")
def api_kd():
    return get_kd_rating()

@app.get("/api/hs")
def api_hs():
    return get_hs_rating()

@app.get("/api/winrate")
def api_winrate():
    return get_winrate_stats()

@app.get("/api/days")
def api_days(all: bool = False):
    """По умолчанию — последние 8 игровых дней (как на сайте). all=1 — вся история."""
    return get_day_stats(limit=None if all else 8)

@app.get("/api/mvp-evp")
def api_mvp_evp(all: bool = False):
    """По умолчанию — последние 8 игровых дней (как на сайте). all=1 — вся история."""
    return get_mvp_evp(limit=None if all else 8)

@app.get("/api/medals")
def api_medals():
    return get_medals_stats()

@app.get("/api/clutches")
def api_clutches():
    return get_clutch_rating()

@app.get("/api/entry")
def api_entry():
    return get_entry_rating()

@app.get("/api/flash")
def api_flash():
    """Флеш-активность (флеш-ассисты, ослеплённое время, ослеплено врагов)."""
    return get_flash_stats()

@app.get("/api/demo")
def api_demo():
    """Метрики из демок (csda): Rating 2.0, KAST, ADR, utility, trades, clutches."""
    return get_demo_stats()

@app.get("/api/player/{player_name}")
def api_player(player_name: str):
    card = get_player_card(player_name)
    if not card:
        return {"error": "not found"}
    return card

@app.get("/api/matches")
def api_matches():
    conn = get_db()
    rows = conn.execute("""
        SELECT m.*,
               (SELECT COUNT(*) FROM player_stats ps WHERE ps.match_id = m.id) AS players
        FROM matches m ORDER BY m.id DESC LIMIT 10
    """).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@app.get("/api/last-mvp")
def api_last_mvp():
    """MVP/EVP только за последний игровой день"""
    all_mvp = get_mvp_evp()
    return all_mvp[0] if all_mvp else {}


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    mvp_data = get_mvp_evp()
    last_day = mvp_data[0] if mvp_data else None
    mvp_photo = None
    if last_day and last_day.get("mvp"):
        mvp_photo = find_player_photo(last_day["mvp"]["name"])
    return templates.TemplateResponse("index.html", {
        "request": request,
        "last_day": last_day,
        "mvp_photo": mvp_photo
    })


def get_recent_matches():
    conn = get_db()
    rows = conn.execute("""
        SELECT m.*,
               (SELECT COUNT(*) FROM player_stats ps WHERE ps.match_id = m.id) AS players
        FROM matches m ORDER BY m.id DESC LIMIT 10
    """).fetchall()
    conn.close()
    return [dict(r) for r in rows]
