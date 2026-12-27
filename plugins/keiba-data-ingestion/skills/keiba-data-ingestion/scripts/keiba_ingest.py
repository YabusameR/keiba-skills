#!/usr/bin/env python3
"""競馬データの取り込み。標準ライブラリのみ。

  init       --db DB
  load       --db DB --format target-result|jrdb-sed|canonical --file F [...]
  check      --db DB            DB全体の整合性検査（ERRORがあれば終了コード1）
  report     --db DB [--run N]  取り込みレポート(Markdown)
  quarantine --db DB [--resolve ID --note TEXT]

1入力行は必ず loaded / unchanged / duplicate / quarantined のどれか1つに数える。
"""
import argparse, collections, csv, datetime as dt, hashlib, io, json, pathlib, re, sqlite3, sys, unicodedata

VERSION = "1.4"
JST = dt.timezone(dt.timedelta(hours=9))
# 値が食い違ったときに残す側（小さいほど優先）
PRIORITY = {"jravan": 0, "jra": 0, "target": 1, "nar": 1, "jrdb": 2, "manual": 3, "web": 4}
NAMES = {"race_name", "horse_name", "jockey_name", "trainer_name", "class_code",
         "jockey_code", "trainer_code", "sire", "dam", "damsire", "trainer_area"}  # 表記・コード体系がソースごとに違うので比較しない

JV_COURSE = dict(zip([f"{i:02d}" for i in range(1, 11)],
                     "札幌 函館 福島 新潟 東京 中山 中京 京都 阪神 小倉".split()))
JV_COURSE.update(dict(zip([str(i) for i in range(30, 62)],
    "門別 北見 岩見沢 帯広 旭川 盛岡 水沢 上山 三条 足利 宇都宮 高崎 浦和 船橋 大井 川崎 金沢 笠松 "
    "名古屋 紀三井寺 園田 姫路 益田 福山 高知 佐賀 荒尾 中津 札幌(地) 函館(地) 新潟(地) 中京(地)".split())))
JV_COURSE["83"] = "帯広(ば)"
# JRDBの地方コードはJV-Dataと番号が違う（35: JRDB=大井 / JV=盛岡）
JRDB_NAR = {"21": "34", "22": "58", "23": "30", "24": "59", "25": "35", "26": "36", "27": "37", "28": "60",
            "29": "38", "30": "39", "31": "40", "32": "41", "33": "42", "34": "43", "35": "44", "36": "45",
            "37": "46", "38": "47", "39": "48", "40": "61", "41": "50", "42": "51", "43": "52", "44": "53",
            "45": "54", "46": "55", "47": "56", "48": "57"}
ABN = {"jv": dict(zip("01234567", ["normal", "scratched", "excluded_at_start", "excluded", "stopped",
                                   "disqualified", "remounted", "demoted"])),
       "jrdb": dict(zip("0123456", ["normal", "scratched", "excluded", "stopped", "disqualified",
                                    "demoted", "remounted"]))}
WEATHER = {"jv": dict(zip("123456", ["fine", "cloudy", "rain", "light_rain", "snow", "light_snow"])),
           "jrdb": dict(zip("123456", ["fine", "cloudy", "light_rain", "rain", "light_snow", "snow"]))}
WEATHER_JA = {"晴": "fine", "曇": "cloudy", "雨": "rain", "小雨": "light_rain", "雪": "snow", "小雪": "light_snow"}
GOING = dict(zip("1234", ["firm", "good", "yielding", "soft"]))
GOING_JA = {"良": "firm", "稍": "good", "稍重": "good", "重": "yielding", "不": "soft", "不良": "soft"}
SURFACE = {"芝": "turf", "ダ": "dirt", "ダート": "dirt", "障": "jump", "障害": "jump",
           "turf": "turf", "dirt": "dirt", "jump": "jump"}
BET = {"単勝": "win", "複勝": "place", "枠連": "bracket", "馬連": "quinella", "ワイド": "wide", "馬単": "exacta",
       "三連複": "trio", "3連複": "trio", "三連単": "trifecta", "3連単": "trifecta"}
LEGS = {"win": 1, "place": 1, "trio": 3, "trifecta": 3}
DNS = {"scratched", "excluded_at_start", "excluded"}


class Bad(Exception):
    """この行は隔離する"""
    def __init__(self, reason, detail=""):
        super().__init__(reason); self.reason, self.detail = reason, detail


def now(): return dt.datetime.now(JST).isoformat(timespec="seconds")
def nfkc(s): return unicodedata.normalize("NFKC", s or "").strip()


def num(s, name, scale=1, zero_null=False):
    """空なら None。数値でない値は握りつぶさず隔離する。"""
    t = nfkc(str(s) if s is not None else "").replace(" ", "").replace(",", "")
    if t in ("", "-", "--", "----"): return None
    if not re.fullmatch(r"[+-]?\d+(\.\d+)?", t): raise Bad("parse_error", f"{name}={s!r}")
    v = float(t) * scale
    if abs(v - round(v)) > 1e-6: raise Bad("parse_error", f"{name}={s!r} 想定より細かい桁")
    v = int(round(v))
    return None if zero_null and v == 0 else v


def need(v, name):
    if v is None: raise Bad("missing_required", name)
    return v


def b36(c, name):
    """旧仕様IDの回次・日次。TARGETは大文字、JRDBは小文字。"""
    c = nfkc(c)
    if re.fullmatch(r"\d{1,2}", c): return int(c)
    if re.fullmatch(r"[A-Za-z]", c): return int(c, 36)
    raise Bad("parse_error", f"{name}={c!r}")


def year4(yy): return (2000 if yy < 80 else 1900) + yy


def date(y, m, d):
    try: return dt.date(y, m, d).isoformat()
    except ValueError: raise Bad("invalid_date", f"{y}/{m}/{d}")


def parse_date(s):
    p = re.findall(r"\d+", nfkc(s))
    if len(p) == 1 and len(p[0]) == 8: p = [p[0][:4], p[0][4:6], p[0][6:]]
    if len(p) != 3 or len(p[0]) != 4: raise Bad("invalid_date", repr(s))
    return date(*map(int, p))


def parse_ts(s):
    try: t = dt.datetime.fromisoformat(nfkc(s).replace("/", "-"))
    except ValueError: raise Bad("invalid_timestamp", repr(s))
    if len(nfkc(s)) < 13: raise Bad("invalid_timestamp", f"{s!r} 時刻がない")
    if t.tzinfo: t = t.astimezone(JST).replace(tzinfo=None)
    return t.isoformat(timespec="seconds")


def make_key(year, course, kai, nichi, rno):
    if course not in JV_COURSE: raise Bad("unknown_course", course)
    if not kai or not nichi: raise Bad("missing_kai_nichi", f"回={kai} 日={nichi}")
    if not 1 <= rno <= 12: raise Bad("invalid_race_no", str(rno))
    return f"{year:04d}-{course}-{kai:02d}-{nichi:02d}-{rno:02d}"


def split_id(raw):
    """TARGET各仕様のレースID → dict。Excelで壊れたIDは復元せず例外にする。"""
    s = re.sub(r"^RX", "", nfkc(raw).strip('="\''), flags=re.I)
    if re.search(r"[eE]\+", s) or "." in s: raise Bad("race_id_damaged", f"{raw!r} 指数表記")
    if not re.fullmatch(r"[0-9A-Za-z]+", s): raise Bad("race_id_damaged", repr(raw))
    n, o = len(s), {}
    try:
        if n in (8, 10):
            o = dict(course=s[:2], year=year4(int(s[2:4])), kai=b36(s[4], "回"), nichi=b36(s[5], "日"), rno=int(s[6:8]))
        elif n in (16, 18):
            o = dict(date=date(int(s[:4]), int(s[4:6]), int(s[6:8])), year=int(s[:4]), course=s[8:10],
                     kai=int(s[10:12]), nichi=int(s[12:14]), rno=int(s[14:16]))
        elif n in (12, 14):  # 日付+場+R。回次・日次はracesから引く
            o = dict(date=date(int(s[:4]), int(s[4:6]), int(s[6:8])), course=s[8:10], rno=int(s[10:12]))
        else: raise Bad("race_id_damaged", f"{raw!r} {n}桁（先頭ゼロ落ちの可能性）")
        if n in (10, 14, 18): o["horse_no"] = int(s[-2:])
    except ValueError: raise Bad("race_id_damaged", repr(raw))
    return o


def horse_id(s):
    s = nfkc(s)
    if not s or not s.strip("0"): return None
    if re.fullmatch(r"name:\d{4}:.+", s): return s   # 登録番号の無いデータ用（生年:馬名）
    if not s.isdigit(): raise Bad("parse_error", f"血統登録番号={s!r}")
    if len(s) == 7: s = "0" + s                       # CSVを表計算で開いた際の先頭ゼロ落ち
    if len(s) == 8: s = str(year4(int(s[:2]))) + s[2:]
    if len(s) != 10: raise Bad("parse_error", f"血統登録番号={s!r}")
    return s


def weight_pair(w, d):
    """馬体重 0=取消等 / 999=計量不能 → NULL。増減999=計量不能 → NULL"""
    w = None if w in (0, 999) else w
    return w, (None if w is None or d in (999, -999) else d)


# ---------------------------------------------------------------- 各形式の行 → {table: [row]}
def target_layout(ncol, forced):
    if forced: return forced
    if ncol == 41: return "basic"
    if 42 <= ncol <= 44: return "basic+odds"
    if ncol == 48: return "full"
    if 49 <= ncol: return "full+odds"
    raise Bad("unexpected_column_count", f"{ncol}列（成績CSVは41列以上）")


def parse_target(c, ctx):
    if len(c) < 41: raise Bad("unexpected_column_count", f"{len(c)}列")
    c = [""] + c  # 仕様書のNo.に合わせて1始まり
    warn = []
    yy = need(num(c[1], "年"), "年")
    rd = date(year4(yy) if yy < 100 else yy, need(num(c[2], "月"), "月"), need(num(c[3], "日"), "日"))
    kai, nichi = b36(c[4], "回次"), b36(c[6], "日次")
    rno, hno = need(num(c[7], "R"), "R"), need(num(c[20], "馬番"), "馬番")
    name = nfkc(c[5])
    byname = next((k for k, v in JV_COURSE.items() if v.startswith(name)), None) if name else None
    try:
        i = split_id(c[41])
        got = (i["year"], i["kai"], i["nichi"], i["rno"], i.get("horse_no"), i.get("date", rd)) if "kai" in i else None
        if got != (int(rd[:4]), kai, nichi, rno, hno, rd):
            # 表計算は16桁目以降を0にする
            digits = nfkc(c[41])
            if len(digits) == 18 and digits.endswith("000"): raise Bad("race_id_damaged", c[41])
            raise Bad("race_id_mismatch", f"ID={c[41]} 列={rd} {kai}回{name}{nichi}日{rno}R 馬番{hno}")
        course = i["course"]
        if not JV_COURSE.get(course, "?").startswith(name):
            raise Bad("race_id_mismatch", f"ID={c[41]} 場所={name}")
    except Bad as e:
        if e.reason != "race_id_damaged" or not byname: raise
        course = byname
        warn.append(("race_id_rebuilt", f"壊れたID {c[41]!r} を年・場所・回次・日次・Rの列から復元"))
    key = make_key(int(rd[:4]), course, kai, nichi, rno)
    ab = ABN["jv"].get(nfkc(c[23]) or "0")
    if not ab: raise Bad("unknown_code", f"異常コード={c[23]}")
    fin = num(c[21], "確定着順", zero_null=True)
    t = num(c[26], "走破タイム", 10, True)
    clock = nfkc(c[27])
    if t and re.fullmatch(r"\d{4}", clock):
        if int(clock[0]) * 600 + int(clock[1:]) != t: raise Bad("time_mismatch", f"タイム={c[26]} 時計={clock}")
    surf = SURFACE.get(nfkc(c[10]))
    if not surf: raise Bad("unknown_code", f"芝・ダ={c[10]}")
    going = GOING_JA.get(nfkc(c[13]))
    if nfkc(c[13]) and not going: raise Bad("unknown_code", f"馬場状態={c[13]}")
    lay = ctx["layout"]
    jump, course_layout = track(c[11])
    odds = num(c[42 if lay == "basic+odds" else 49], "単勝オッズ", 10, True) if lay.endswith("odds") else None
    w, _ = weight_pair(num(c[34], "馬体重"), None)
    race = dict(race_key=key, race_date=rd, course_code=course, kai=kai, nichi=nichi, race_no=rno,
                race_name=nfkc(c[8]) or None, class_code=nfkc(c[9]) or None,
                surface="jump" if jump else surf, layout=course_layout,
                distance_m=num(c[12], "距離"), declared_runners=num(c[19], "頭数"))
    ent = dict(race_key=key, horse_no=hno, horse_id=horse_id(c[38]), horse_name=nfkc(c[14]), sex=nfkc(c[15]) or None,
               age=num(c[16], "年齢"), carried_weight_x10=num(c[18], "斤量", 10, True), jockey_name=nfkc(c[17]) or None,
               jockey_code=nfkc(c[39]) or None, trainer_name=nfkc(c[35]) or None, trainer_code=nfkc(c[40]) or None, trainer_area=nfkc(c[36]) or None,
               horse_weight=w, entry_status=status(ab))
    res = dict(race_key=key, horse_no=hno, finish_pos=fin, crossing_pos=num(c[22], "入線", zero_null=True), abnormal=ab,
               time_x10=t, last3f_x10=num(c[33], "上がり", 10, True), final_win_odds_x10=odds,
               final_popularity=num(c[25], "人気", zero_null=True),
               **{f"corner{n}": num(c[28 + n], f"{n}角", zero_null=True) for n in range(1, 5)})
    out = dict(races=[race], entries=[ent], results=[res])
    if lay.startswith("full") and ent["horse_id"] and nfkc(c[44]):
        out["pedigrees"] = [dict(horse_id=ent["horse_id"], sire=nfkc(c[44]), dam=nfkc(c[45]) or None, damsire=nfkc(c[46]) or None)]
    if going:
        out["track_conditions"] = [dict(race_date=rd, course_code=course, race_key=key, surface=race["surface"],
                                        status=ctx["cond_state"], observed_at=ctx["observed"], going=going, going_raw=nfkc(c[13]))]
    return out, warn


def track(code):
    """トラックコード → (障害か, 内外)。TARGET(TrC): 0芝 1ダ 2,3障害 8芝外 / JV-Data(TrJ): 2桁、51以上が障害"""
    c = nfkc(code)
    if not c: return None, None
    if c not in ("0", "1", "2", "3", "8") and not (c.isdigit() and (10 <= int(c) <= 29 or 51 <= int(c) <= 59)):
        raise Bad("unknown_code", f"トラックコード={code}")
    n = int(c)
    return n in (2, 3) or n >= 51, "outer" if n in (8, 12, 18) else "std"


def status(ab): return "scratched" if ab == "scratched" else "excluded" if ab in DNS else "entered"


def parse_sed(b, ctx):
    if len(b) != 374: raise Bad("record_length", f"{len(b)}バイト（改行を除き374）")
    def f(pos, n, name="", raw=False):
        try: s = b[pos - 1:pos - 1 + n].decode("cp932")
        except UnicodeDecodeError: raise Bad("decode_error", name or f"{pos}バイト目")
        return s if raw else nfkc(s)
    jc = f(1, 2)
    course = jc if jc <= "10" else JRDB_NAR.get(jc)
    if not course: raise Bad("unknown_course", f"JRDB場コード={jc}")
    rd = parse_date(f(19, 8))
    yy = need(num(f(3, 2), "年"), "年")
    if year4(yy) != int(rd[:4]): raise Bad("race_id_mismatch", f"キー年={yy} 年月日={rd}")
    kai, nichi, rno = b36(f(5, 1), "回"), b36(f(6, 1), "日"), need(num(f(7, 2), "R"), "R")
    key, hno = make_key(int(rd[:4]), course, kai, nichi, rno), need(num(f(9, 2), "馬番"), "馬番")
    ab = ABN["jrdb"].get(f(143, 1) or "0")
    if not ab: raise Bad("unknown_code", f"異常区分={f(143, 1)}")
    surf = {"1": "turf", "2": "dirt", "3": "jump"}.get(f(67, 1))
    if not surf: raise Bad("unknown_code", f"芝ダ障害={f(67, 1)}")
    tm = f(144, 4)
    if tm.strip("0 ") and not re.fullmatch(r"\d{4}", tm): raise Bad("parse_error", f"タイム={tm!r}")
    t = int(tm[0]) * 600 + int(tm[1:]) if tm.strip("0 ") else None
    w, d = weight_pair(num(f(333, 3), "馬体重"), num(f(336, 3), "増減"))
    pt = f(371, 4)
    post = f"{pt[:2]}:{pt[2:]}" if re.fullmatch(r"([01]\d|2[0-3])[0-5]\d", pt) and pt != "0000" else None
    race = dict(race_key=key, race_date=rd, course_code=course, kai=kai, nichi=nichi, race_no=rno, race_name=f(81, 50) or None,
                surface=surf, layout="outer" if surf == "turf" and f(69, 1) == "2" else "std", distance_m=num(f(63, 4), "距離"), declared_runners=num(f(131, 2), "頭数"), post_time=post)
    ent = dict(race_key=key, horse_no=hno, horse_id=horse_id(f(11, 8)), horse_name=f(27, 36),
               carried_weight_x10=num(f(148, 3), "斤量", zero_null=True), jockey_code=f(323, 5) or None,
               trainer_code=f(328, 5) or None, horse_weight=w, horse_weight_diff=d, entry_status=status(ab))
    res = dict(race_key=key, horse_no=hno, finish_pos=num(f(141, 2), "着順", zero_null=True), abnormal=ab, time_x10=t,
               final_win_odds_x10=num(f(175, 6), "確定単勝", 10, True), final_popularity=num(f(181, 2), "人気", zero_null=True),
               final_place_low_x10=num(f(291, 6), "確定複勝下", 10, True))
    out = dict(races=[race], entries=[ent], results=[res])
    # 成績ファイルの中に「10時オッズ」（確定前）が混ざっている。確定オッズとは別テーブルへ
    for bet, pos in (("win", 297), ("place", 303)):
        o = num(f(pos, 6), "10時オッズ", 10, True)
        if o: out.setdefault("odds_snapshots", []).append(dict(race_key=key, bet_type=bet, combination=f"{hno:02d}",
                              observed_at=f"{rd}T10:00:00", time_is_approx=1, odds_x10=o))
    for bet, pos in (("win", 342), ("place", 349)):
        p = num(f(pos, 7), "払戻", zero_null=True)
        if p: out.setdefault("payouts", []).append(dict(race_key=key, bet_type=bet, combination=f"{hno:02d}", payout_yen=p))
    g, we = f(70, 2), f(339, 1)
    if g or we:
        if g and g[0] not in GOING: raise Bad("unknown_code", f"馬場状態={g}")
        out["track_conditions"] = [dict(race_date=rd, course_code=course, race_key=key, surface=surf, status=ctx["cond_state"],
                                        observed_at=ctx["observed"], going=GOING.get(g[:1]), going_raw=g, weather=WEATHER["jrdb"].get(we))]
    return out, []


CANON = {  # canonical形式で受け取る列（人が読む単位: kg・秒・倍）
    "pedigrees": "horse_id sire dam damsire",
    "races": "race_date race_name class_code surface track_code layout distance_m declared_runners post_time",
    "entries": "horse_no frame_no horse_id horse_name sex age carried_weight jockey_code jockey_name trainer_code "
               "trainer_name trainer_area horse_weight horse_weight_diff entry_status",
    "results": "horse_no finish_pos crossing_pos abnormal time last3f corner1 corner2 corner3 corner4 final_win_odds "
               "final_place_low final_popularity",
    "payouts": "bet_type combination payout_yen popularity",
    "odds_snapshots": "bet_type combination observed_at odds odds_high popularity odds_state",
    "track_conditions": "race_date course_code surface status observed_at going weather cushion_value moisture_goal moisture_4c"}
KEYCOLS = "race_key race_id year course_code kai nichi race_no".split()


def canon_key(r, ctx, required=True):
    if nfkc(r.get("race_key")):
        m = re.fullmatch(r"(\d{4})-(\w\w)-(\d\d)-(\d\d)-(\d\d)", nfkc(r["race_key"]))
        if not m: raise Bad("invalid_race_key", f"{r['race_key']!r}（数字だけのIDは race_id 列へ）")
        return make_key(int(m[1]), m[2], int(m[3]), int(m[4]), int(m[5])), None
    if nfkc(r.get("race_id")):
        i = split_id(r["race_id"])
        if ctx["codes"] == "jrdb" and i["course"] > "10":
            i["course"] = JRDB_NAR.get(i["course"], "?")
        if "kai" in i: return make_key(i["year"], i["course"], i["kai"], i["nichi"], i["rno"]), i
        q = ctx["db"].execute("SELECT race_key FROM races WHERE race_date=? AND course_code=? AND race_no=?",
                              (i["date"], i["course"], i["rno"])).fetchone()
        if not q: raise Bad("race_not_found", f"{r['race_id']}: 日付+場+Rに合うレースが未登録")
        return q[0], i
    if nfkc(r.get("kai")):
        y = nfkc(r.get("year")) or parse_date(r.get("race_date", ""))[:4]
        co = nfkc(r.get("course_code")).zfill(2)
        if ctx["codes"] == "jrdb" and co > "10": co = JRDB_NAR.get(co, "?")
        return make_key(int(y), co, need(num(r["kai"], "kai"), "kai"), need(num(r.get("nichi"), "nichi"), "nichi"),
                        need(num(r.get("race_no"), "race_no"), "race_no")), None
    if required: raise Bad("missing_required", "race_key / race_id / year+course_code+kai+nichi+race_no")
    return "", None


def lookup(maps, v, name):
    v = nfkc(v)
    if not v: return None
    for m in maps:
        if v in m: return m[v]
        if v in m.values(): return v
    raise Bad("unknown_code", f"{name}={v}")


def unit(v, name, u):
    """u: 指定なし=人が読む単位 / x10=0.1単位の整数 / mssd=分1桁+秒2桁+1/10秒"""
    s = nfkc(v)
    if u == "mssd":
        if not s.strip("0"): return None
        if not re.fullmatch(r"\d{4}", s): raise Bad("parse_error", f"{name}={v!r}")
        return int(s[0]) * 600 + int(s[1:])
    m = re.fullmatch(r"(\d+)[:.](\d\d)[.](\d)", s)
    if m and name == "time": return int(m[1]) * 600 + int(m[2]) * 10 + int(m[3])
    return num(s, name, 1 if u == "x10" else 10, True)


def combo(s, bet):
    p = [int(x) for x in re.findall(r"\d+", nfkc(s))]
    if len(p) != LEGS.get(bet, 2) or not all(1 <= x <= 28 for x in p):
        raise Bad("parse_error", f"組番={s!r}（{bet}。馬番は - で区切る）")
    if bet not in ("exacta", "trifecta"): p.sort()
    return "-".join(f"{x:02d}" for x in p)


def id_kinds(db):
    """DBに入っている馬の見分け方。True=生年と馬名、False=登録番号"""
    return {bool(r[0]) for t in ("entries", "pedigrees") for r in db.execute(f"SELECT DISTINCT horse_id LIKE 'name:%' FROM {t} WHERE horse_id IS NOT NULL")}


def parse_canon(r, ctx):
    tb, sysm, U = ctx["table"], ctx["codes"], ctx["units"]
    g = lambda k: r.get(k) or ""
    txt = lambda k: nfkc(g(k)) or None
    warn = []
    if tb == "pedigrees":
        return {tb: [dict(horse_id=need(horse_id(g("horse_id")), "horse_id"), sire=need(txt("sire"), "sire"), dam=txt("dam"), damsire=txt("damsire"))]}, warn
    if tb == "track_conditions":
        key, _ = canon_key(r, ctx, False)
        st = nfkc(g("status")) or ("provisional" if ctx["state"] == "preliminary" else None)
        if st not in ("provisional", "final"): raise Bad("missing_required", "status（provisional / final）")
        if st == "provisional" and not txt("observed_at"): raise Bad("missing_required", "暫定馬場の observed_at")
        rd = parse_date(g("race_date"))
        co = nfkc(g("course_code")).zfill(2)
        if sysm == "jrdb" and co > "10": co = JRDB_NAR.get(co, "?")
        if co not in JV_COURSE: raise Bad("unknown_course", co)
        def real(k):
            if not txt(k): return None
            try: return float(txt(k))
            except ValueError: raise Bad("parse_error", f"{k}={g(k)!r}")
        gr = nfkc(g("going"))
        row = dict(race_date=rd, course_code=co, race_key=key, surface=need(lookup([SURFACE], g("surface"), "surface"), "surface"), status=st,
                   observed_at=parse_ts(g("observed_at")) if txt("observed_at") else "",
                   going=lookup([GOING_JA], GOING.get(gr[:1], gr) if gr.isdigit() else gr, "going"), going_raw=gr or None,
                   weather=lookup([WEATHER_JA, WEATHER[sysm]], g("weather"), "weather"),
                   **{k: real(k) for k in ("cushion_value", "moisture_goal", "moisture_4c")})
        return {tb: [row]}, warn
    key, i = canon_key(r, ctx)
    row = dict(race_key=key)
    y, co, kai, nichi, rno = key.split("-")
    if tb == "races":
        rd = parse_date(g("race_date")) if txt("race_date") else (i or {}).get("date")
        if need(rd, "race_date")[:4] != y: raise Bad("race_id_mismatch", f"{key} と {rd}")
        jump, lay = track(g("track_code"))
        if txt("layout"):
            if txt("layout") not in ("std", "outer"): raise Bad("unknown_code", f"layout={g('layout')}（std / outer）")
            lay = txt("layout")
        pt = nfkc(g("post_time"))
        if pt and not re.fullmatch(r"([01]?\d|2[0-3]):?[0-5]\d", pt): raise Bad("parse_error", f"post_time={pt}")
        pt = pt.replace(":", "").zfill(4) if pt else ""
        row.update(race_date=rd, course_code=co, kai=int(kai), nichi=int(nichi), race_no=int(rno), race_name=txt("race_name"),
                   class_code=txt("class_code"), surface="jump" if jump else lookup([SURFACE], g("surface"), "surface"), layout=lay,
                   distance_m=num(g("distance_m"), "distance_m"), declared_runners=num(g("declared_runners"), "declared_runners"),
                   post_time=f"{pt[:2]}:{pt[2:]}" if pt else None)
    elif tb in ("entries", "results"):
        h = num(g("horse_no"), "horse_no") or (i or {}).get("horse_no")
        row["horse_no"] = need(h, "horse_no")
        if tb == "entries":
            w, d = weight_pair(num(g("horse_weight"), "horse_weight"), num(g("horse_weight_diff"), "horse_weight_diff"))
            row.update(frame_no=num(g("frame_no"), "frame_no", zero_null=True), horse_id=horse_id(g("horse_id")), age=num(g("age"), "age"),
                       carried_weight_x10=unit(g("carried_weight"), "carried_weight", U.get("carried_weight")),
                       horse_weight=w, horse_weight_diff=d, entry_status=nfkc(g("entry_status")) or None,
                       **{k: txt(k) for k in ("horse_name", "sex", "jockey_code", "jockey_name", "trainer_code", "trainer_name", "trainer_area")})
            if row["entry_status"] not in (None, "entered", "scratched", "excluded"): raise Bad("unknown_code", f"entry_status={row['entry_status']}")
        else:
            row.update(finish_pos=num(g("finish_pos"), "finish_pos", zero_null=True), crossing_pos=num(g("crossing_pos"), "crossing_pos", zero_null=True),
                       abnormal=lookup([ABN[sysm]], g("abnormal"), "abnormal") or "normal", time_x10=unit(g("time"), "time", U.get("time")),
                       last3f_x10=unit(g("last3f"), "last3f", U.get("last3f")),
                       final_win_odds_x10=unit(g("final_win_odds"), "final_win_odds", U.get("final_win_odds")),
                       final_place_low_x10=unit(g("final_place_low"), "final_place_low", U.get("final_place_low")),
                       final_popularity=num(g("final_popularity"), "final_popularity", zero_null=True),
                       **{f"corner{n}": num(g(f"corner{n}"), f"corner{n}", zero_null=True) for n in range(1, 5)})
    else:
        bet = need(lookup([BET], g("bet_type"), "bet_type"), "bet_type")
        row.update(bet_type=bet, combination=combo(g("combination"), bet), popularity=num(g("popularity"), "popularity", zero_null=True))
        if tb == "payouts": row["payout_yen"] = need(num(g("payout_yen"), "payout_yen"), "payout_yen")
        else:
            if nfkc(g("odds_state")) in ("確定", "final", "4", "5"):
                raise Bad("final_odds_in_snapshot", "確定オッズは results.final_* へ")
            if not txt("observed_at"): raise Bad("missing_required", "observed_at（時刻の無いオッズは確定前と証明できない）")
            row.update(observed_at=parse_ts(g("observed_at")), odds_x10=need(unit(g("odds"), "odds", U.get("odds")), "odds"),
                       odds_high_x10=unit(g("odds_high"), "odds_high", U.get("odds_high")))
    return {tb: [row]}, warn


# ---------------------------------------------------------------- DB
PK = {"pedigrees": ["horse_id"], "races": ["race_key"], "entries": ["race_key", "horse_no"], "results": ["race_key", "horse_no"],
      "payouts": ["race_key", "bet_type", "combination"],
      "odds_snapshots": ["race_key", "bet_type", "combination", "observed_at", "source"],
      "track_conditions": ["race_date", "course_code", "race_key", "surface", "status", "observed_at", "source"]}
ORDER = list(PK)


def validate(tables):
    """行単位の検査。壊れている=Bad、怪しい=警告リスト。基準は references/validation-rules.md"""
    w = []
    r = (tables.get("results") or [None])[0]
    e = (tables.get("entries") or [None])[0]
    c = (tables.get("races") or [None])[0]
    if e:
        if not 1 <= e["horse_no"] <= 28: raise Bad("invalid_horse_no", str(e["horse_no"]))
        hw, hd, cw = e.get("horse_weight"), e.get("horse_weight_diff"), e.get("carried_weight_x10")
        banei = e["race_key"][5:7] in ("33", "83")
        if hw and not banei and not 330 <= hw <= 640: w.append(("horse_weight_range", f"{hw}kg"))
        if hd is not None and abs(hd) >= 20: w.append(("horse_weight_jump", f"{hd:+d}kg"))
        if cw and not banei:
            if not 400 <= cw <= 750: raise Bad("carried_weight_range", f"{cw/10}kg（単位違いの可能性）")
            if not 480 <= cw <= 650: w.append(("carried_weight_unusual", f"{cw/10}kg"))
    if r:
        ab, fin, t = r["abnormal"], r.get("finish_pos"), r.get("time_x10")
        if ab in DNS | {"stopped", "disqualified"}:
            if fin: raise Bad("finish_with_abnormal", f"{ab}なのに着順{fin}")
        elif not fin: raise Bad("finish_missing", "異常区分が正常なのに着順がない（発走前の出力か、列ずれ）")
        if ab in DNS and t: raise Bad("time_with_abnormal", f"{ab}なのにタイムあり")
        if fin and not t: w.append(("time_missing", f"{fin}着でタイム0/空 → NULLで保存"))
        dist = c and c.get("distance_m")
        if t and dist and not 11.0 <= dist / (t / 10) <= 19.5 and r["race_key"][5:7] not in ("33", "83"):
            raise Bad("speed_implausible", f"{dist}m を {t/10}秒")
    return w


def upsert(db, tb, row, run, src, state):
    """戻り値: 変更があれば True。食い違いは conflicts に必ず残す。"""
    row = {k: v for k, v in row.items() if v is not None}
    row["source"] = src
    if tb in ("results", "payouts"): row["data_state"] = state
    where = " AND ".join(f"{k}=?" for k in PK[tb])
    kv = [row[k] for k in PK[tb]]
    cur = db.execute(f"SELECT * FROM {tb} WHERE {where}", kv)
    old = cur.fetchone()
    if old is None:
        row["run_id"] = run
        db.execute(f"INSERT INTO {tb} ({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))
        return True
    old = dict(zip([d[0] for d in cur.description], old))
    def log(k, act): db.execute("INSERT INTO conflicts VALUES (NULL,?,?,?,?,?,?,?,?,?)", (run, tb, "|".join(map(str, kv)), k,
                                str(old[k]), old["source"], str(row[k]), src, act))
    diff = [k for k in row if k not in PK[tb] + ["source", "data_state"] and old[k] is not None and str(old[k]) != str(row[k])
            and not (k in NAMES and old["source"] != src)]
    if tb in ("odds_snapshots", "track_conditions"):  # 観測記録は書き換えない
        if diff: raise Bad("snapshot_rewrite", f"同じ観測時刻で値が違う: {', '.join(diff)}")
        win = False
    elif old.get("data_state") == "final" and row.get("data_state") == "preliminary": win = False
    elif old.get("data_state") == "preliminary" and row.get("data_state") == "final": win = True
    else: win = PRIORITY[src] <= PRIORITY[old["source"]]
    upd = {k: row[k] for k in row if k not in PK[tb] + ["source", "data_state"] and old[k] is None}
    if tb == "entries" and "entry_status" in diff and old["entry_status"] == "entered":
        win_status = True   # 取消・除外は後から判明する。どのソースでも前進は認める
    else: win_status = False
    if "horse_weight" in diff and not win: upd.pop("horse_weight_diff", None)  # 体重と増減を別ソースで混ぜない
    for k in diff:
        if win or (k == "entry_status" and win_status):
            log(k, "replaced"); upd[k] = row[k]
        else: log(k, "kept_old")
    if win and "data_state" in row and old["data_state"] != row["data_state"]: upd["data_state"] = row["data_state"]
    if not upd: return False
    if win: upd["source"] = src
    upd["run_id"] = run
    db.execute(f"UPDATE {tb} SET {','.join(k + '=?' for k in upd)} WHERE {where}", list(upd.values()) + kv)
    return True


def connect(p, create=False):
    if not create and not pathlib.Path(p).exists(): sys.exit(f"DBがありません: {p}（先に init）")
    db = sqlite3.connect(p, isolation_level=None)
    db.execute("PRAGMA foreign_keys=ON")
    have = db.execute("SELECT count(*) FROM sqlite_master WHERE name='races'").fetchone()[0]
    db.executescript((pathlib.Path(__file__).parent / "schema.sql").read_text(encoding="utf-8"))  # 足りない表だけ作られる
    if have and "layout" not in [x[1] for x in db.execute("PRAGMA table_info(races)")]:
        db.execute("ALTER TABLE races ADD COLUMN layout TEXT CHECK (layout IN ('std','outer'))")
        print("注意: 1.0で作ったDBに内外の列を足した。1.0はTARGETの障害戦を平地として保存していたので、"
              "成績CSVを取り込んだDBは作り直すこと", file=sys.stderr)
    if "trainer_area" not in [x[1] for x in db.execute("PRAGMA table_info(entries)")]:
        db.execute("ALTER TABLE entries ADD COLUMN trainer_area TEXT")
    return db


def read_lines(data, fmt):
    """(行番号, bytes) と文字コード。文字化けを ? に置き換えて続行することはしない。"""
    if fmt == "jrdb-sed":
        ls = data.split(b"\n")
        return "cp932", [(n, l.rstrip(b"\r")) for n, l in enumerate(ls, 1) if l.strip(b"\r\x1a ")]
    for enc in ("utf-8-sig", "cp932"):
        try: data.decode(enc); return enc, None
        except UnicodeDecodeError: pass
    return "cp932(一部破損)", None


def load(a):
    db = connect(a.db)
    data = pathlib.Path(a.file).read_bytes()
    fmt = a.format
    src = {"target-result": "target", "jrdb-sed": "jrdb"}.get(fmt) or a.source
    if not src or src not in PRIORITY: sys.exit("canonical では --source が必要: " + " ".join(PRIORITY))
    if fmt == "canonical" and a.table not in CANON: sys.exit("canonical では --table が必要: " + " ".join(CANON))
    if src == "web" and not a.acquired_via: sys.exit("web では --acquired-via に取得元URL・規約の確認結果・取得間隔を書く")
    if a.state == "preliminary" and fmt != "canonical" and not a.observed_at: sys.exit("速報の取り込みには --observed-at が必要")
    mp = json.loads(pathlib.Path(a.map).read_text(encoding="utf-8")) if a.map else {}
    if a.table == "odds_snapshots": a.state = "preliminary"  # 確定前専用テーブル
    ctx = dict(db=db, table=a.table, codes=a.codes, units=mp.get("units", {}), state=a.state,
               cond_state="final" if a.state == "final" else "provisional", observed="")
    if a.observed_at and a.state == "preliminary":
        try: ctx["observed"] = parse_ts(a.observed_at)
        except Bad as e: sys.exit(f"--observed-at: {e.detail}")

    enc, recs = read_lines(data, fmt)
    items = []  # (line_no, raw_text, rec or Bad)
    if fmt == "jrdb-sed":
        items = [(n, l.hex() if _undec(l) else l.decode("cp932"), l) for n, l in recs]
    else:
        delim = "\t" if a.tsv else ","
        if "破損" in enc:
            good = []
            for n, l in enumerate(data.split(b"\n"), 1):
                if not l.strip(): continue
                if _undec(l): items.append((n, l.hex(), Bad("decode_error", "cp932/UTF-8のどちらでも読めない（rawは16進）")))
                else: good.append((n, l.decode("cp932").rstrip("\r")))
            parsed = [(n, next(csv.reader([l], delimiter=delim))) for n, l in good]
        else:
            rd = csv.reader(io.StringIO(data.decode(enc), newline=""), delimiter=delim)
            parsed = [(rd.line_num, r) for r in rd if any(x.strip() for x in r)]
        if fmt == "target-result":
            if parsed and not nfkc(parsed[0][1][0]).isdigit() and nfkc(parsed[0][1][0]) in ("年", "西暦"): parsed = parsed[1:]
            if parsed:
                cnt = collections.Counter(len(r) for _, r in parsed)
                width = cnt.most_common(1)[0][0]
                try: ctx["layout"] = target_layout(width, a.layout)
                except Bad as e: sys.exit(f"中止: {e.detail}。成績CSVの出力形式か確認してください（DBは変更していません）")
                items += [(n, ",".join(r), r if len(r) == width else Bad("unexpected_column_count", f"{len(r)}列（他の行は{width}列）"))
                          for n, r in parsed]
        elif parsed:
            hdr = [mp.get("columns", {}).get(h.strip(), h.strip()) for h in parsed[0][1]]
            known = set(CANON[a.table].split()) | set(KEYCOLS)
            unk = [h for h in hdr if h not in known]
            if unk: print(f"注意: 使わない列 {unk}", file=sys.stderr)
            dup = [h for h, n in collections.Counter(hdr).items() if n > 1 and h in known]
            if dup or not set(hdr) & known: sys.exit(f"中止: 見出しが対応しません（重複={dup}）。--map で列名を指定してください")
            items += [(n, ",".join(r), dict(zip(hdr, r)) if len(r) == len(hdr) else Bad("unexpected_column_count", f"{len(r)}列（見出しは{len(hdr)}列）"))
                      for n, r in parsed[1:]]
    if not items: sys.exit("中止: データ行がありません（DBは変更していません）")
    items.sort(key=lambda x: x[0])

    parser = {"target-result": parse_target, "jrdb-sed": parse_sed, "canonical": parse_canon}[fmt]
    counts, reasons, rows, bad = collections.Counter(), collections.Counter(), [], []
    for n, raw, rec in items:
        try:
            if isinstance(rec, Bad): raise rec
            tables, warn = parser(rec, ctx)
            warn += validate(tables)
            main = a.table if fmt == "canonical" else "entries"
            pk = tuple(tables[main][0].get(k, "") for k in PK[main])
            rows.append((n, raw, tables, warn, pk))
        except Bad as e: bad.append((n, e.reason, e.detail, raw))
    # 馬の見分け方が違うデータ（登録番号 / 生年と馬名）を1つのDBに混ぜない。過去走がつながらなくなるため
    kinds = {str(h).startswith("name:") for r in rows for t in ("entries", "pedigrees") for x in r[2].get(t, []) if (h := x.get("horse_id"))}
    have = id_kinds(db)
    if len(kinds | have) > 1:
        sys.exit("中止: 馬の見分け方が違うデータは同じDBに混ぜられません（DBは変更していません）。\n"
                 "JRA公式の成績PDFは生年と馬名、TARGET・JRDBは登録番号で馬を見分けます。別の --db を指定してください")
    # 同一ファイル内の重複: 中身も同じ→duplicate、中身が違う→どちらが正しいか決められないので全部隔離
    group = collections.defaultdict(list)
    for r in rows: group[r[4]].append(r)
    keep = []
    for g in group.values():
        if len(g) > 1 and any(x[2] != g[0][2] for x in g):
            bad += [(x[0], "duplicate_key_conflict", f"行 {[y[0] for y in g]} が同じキーで内容が違う", x[1]) for x in g]
        else: keep.append(g[0]); counts["duplicate"] += len(g) - 1
    keep.sort(key=lambda x: x[0])

    db.execute("BEGIN IMMEDIATE")
    try:
        sha = hashlib.sha256(data).hexdigest()
        run = db.execute("INSERT INTO ingest_runs (started_at,source,target_table,file_name,file_sha256,encoding,data_state,"
                         "script_version,acquired_via) VALUES (?,?,?,?,?,?,?,?,?)",
                         (now(), src, a.table or fmt, pathlib.Path(a.file).name, sha, enc, a.state, VERSION, a.acquired_via)).lastrowid
        db.execute("UPDATE quarantine SET resolved_at=?, resolution=? WHERE resolved_at IS NULL AND run_id IN "
                   "(SELECT run_id FROM ingest_runs WHERE file_sha256=? AND run_id<>? AND source=? AND target_table=?)",
                   (now(), f"同じファイルを run {run} で再処理", sha, run, src, a.table or fmt))
        for n, raw, tables, warn, _ in keep:
            db.execute("SAVEPOINT r")
            try:
                ch = False
                for tb in ORDER:
                    for row in tables.get(tb, []):
                        if tb == "odds_snapshots" and not row.get("time_is_approx"):
                            p = db.execute("SELECT race_date||'T'||post_time||':00' FROM races WHERE race_key=?", (row["race_key"],)).fetchone()
                            if p and p[0] and row["observed_at"] >= p[0]:
                                raise Bad("observed_after_post", f"観測 {row['observed_at']} / 発走 {p[0]}")
                        if tb == "track_conditions" and row["race_key"] and not db.execute(
                                "SELECT 1 FROM races WHERE race_key=?", (row["race_key"],)).fetchone():
                            raise Bad("race_not_found", row["race_key"])
                        ch |= upsert(db, tb, row, run, src, a.state)
                for rule, det in warn:
                    t0 = next(iter(tables.values()))[0]
                    ex = db.execute("SELECT 1 FROM anomalies WHERE race_key IS ? AND horse_no IS ? AND rule=? AND detail=?",
                                    (t0.get("race_key"), (tables.get("entries") or tables.get("results") or [{}])[0].get("horse_no"), rule, det)).fetchone()
                    if not ex: db.execute("INSERT INTO anomalies VALUES (NULL,?,?,?,?,?)", (run, t0.get("race_key"),
                               (tables.get("entries") or tables.get("results") or [{}])[0].get("horse_no"), rule, det))
                counts["loaded" if ch else "unchanged"] += 1
            except (Bad, sqlite3.IntegrityError) as e:
                db.execute("ROLLBACK TO r")
                if isinstance(e, Bad): bad.append((n, e.reason, e.detail, raw))
                else:
                    m = str(e)
                    why = ("race_or_entry_not_found" if "FOREIGN KEY" in m else
                           "race_key_collision" if "races.race_date" in m else "constraint")
                    bad.append((n, why, m, raw))
            db.execute("RELEASE r")
        for n, why, det, raw in sorted(bad):
            db.execute("INSERT INTO quarantine (run_id,line_no,reason,detail,raw) VALUES (?,?,?,?,?)", (run, n, why, det, raw))
        db.execute("UPDATE ingest_runs SET rows_read=?,rows_loaded=?,rows_unchanged=?,rows_duplicate=?,rows_quarantined=? WHERE run_id=?",
                   (len(items), counts["loaded"], counts["unchanged"], counts["duplicate"], len(bad), run))
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK"); raise
    print(report(db, run))


def _undec(b):
    try: b.decode("cp932"); return False
    except UnicodeDecodeError: return True


def report(db, run=None):
    run = run or db.execute("SELECT max(run_id) FROM ingest_runs").fetchone()[0]
    cur = db.execute("SELECT * FROM ingest_runs WHERE run_id=?", (run,))
    v = cur.fetchone()
    if not v: return "取り込み履歴がありません"
    r = dict(zip([d[0] for d in cur.description], v))
    L = [f"# 取り込みレポート run {run}", "",
         f"- ファイル: {r['file_name']}（{r['source']} / {r['target_table']} / {r['encoding']} / {r['data_state']}）",
         f"- 実行: {r['started_at']}  sha256: {r['file_sha256'][:12]}"]
    if r["acquired_via"]: L.append(f"- 取得方法: {r['acquired_via']}")
    L += ["", "| 読込 | 保存 | 変更なし | 完全重複 | 隔離 |", "|---|---|---|---|---|",
          f"| {r['rows_read']} | {r['rows_loaded']} | {r['rows_unchanged']} | {r['rows_duplicate']} | {r['rows_quarantined']} |"]
    for title, q in (("隔離", "SELECT line_no||'行目', reason, detail FROM quarantine WHERE run_id=? ORDER BY line_no"),
                     ("要確認（保存済み）", "SELECT race_key||' 馬番'||coalesce(horse_no,'-'), rule, detail FROM anomalies WHERE run_id=?"),
                     ("値の食い違い", "SELECT table_name||' '||row_key, column_name, old_source||':'||old_value||' / '||new_source||':'||new_value||' → '||action FROM conflicts WHERE run_id=?")):
        x = db.execute(q, (run,)).fetchall()
        L += ["", f"## {title}: {len(x)}件"]
        if x: L += [f"- {k} × {n}" for k, n in collections.Counter(y[1] for y in x).most_common()] + [""]
        L += [f"- {y[0]} — {y[1]}: {y[2]}" for y in x[:20]]
        if len(x) > 20: L.append(f"- ほか {len(x) - 20} 件（DBに全件あり）")
    return "\n".join(L)


def check(db):
    E, W = [], []
    for x in db.execute("PRAGMA foreign_key_check"): E.append(("foreign_key", str(x)))
    for k, rd, co, ka, ni, rn in db.execute("SELECT race_key,race_date,course_code,kai,nichi,race_no FROM races"):
        if k != f"{rd[:4]}-{co}-{ka:02d}-{ni:02d}-{rn:02d}": E.append(("race_key_mismatch", k))
    for k, n in db.execute("SELECT substr(race_key,1,13), count(DISTINCT race_date) FROM races GROUP BY 1 HAVING count(DISTINCT race_date)>1"):
        E.append(("meeting_day_multi_date", f"{k}: 同じ回次・日次に{n}日分（開催代替なら確認して許容）"))
    pos, ent = collections.defaultdict(list), collections.Counter()
    for k, f in db.execute("SELECT race_key, finish_pos FROM results WHERE data_state='final'"): pos[k].append(f)
    for k, n in db.execute("SELECT race_key, count(*) FROM entries GROUP BY 1"): ent[k] = n
    for k, ps in pos.items():
        d = db.execute("SELECT declared_runners FROM races WHERE race_key=?", (k,)).fetchone()[0]
        started = db.execute("SELECT count(*) FROM entries WHERE race_key=? AND entry_status='entered'", (k,)).fetchone()[0]
        if d and d not in (ent[k], started): W.append(("runner_count", f"{k}: 頭数{d} に対し登録{ent[k]}・出走{started}"))
        s = sorted(p for p in ps if p)
        if s != [1 + sum(q < p for q in s) for p in s]: W.append(("finish_sequence", f"{k}: 着順 {s}（同着以外の飛び・重複）"))
    for k, c in db.execute("SELECT p.race_key, p.combination FROM payouts p JOIN results r ON r.race_key=p.race_key AND "
                           "r.horse_no=CAST(p.combination AS INTEGER) WHERE p.bet_type='win' AND p.payout_yen>0 AND coalesce(r.finish_pos,0)<>1"):
        E.append(("win_payout_vs_finish", f"{k}: 単勝払戻が馬番{c}だが1着ではない"))
    for k, h, y, o in db.execute("SELECT p.race_key,r.horse_no,p.payout_yen,r.final_win_odds_x10 FROM payouts p JOIN results r ON r.race_key=p.race_key "
                              "AND r.horse_no=CAST(p.combination AS INTEGER) WHERE p.bet_type='win' AND r.finish_pos=1 AND r.final_win_odds_x10 IS NOT NULL"):
        if y != o * 10: W.append(("win_payout_vs_odds", f"{k} 馬番{h}: 払戻{y}円 / 確定オッズ{o/10}"))
    for k, h in db.execute("SELECT o.race_key,o.combination FROM odds_snapshots o JOIN races r USING(race_key) WHERE o.time_is_approx=0 "
                           "AND r.post_time IS NOT NULL AND o.observed_at>=r.race_date||'T'||r.post_time||':00'"):
        E.append(("snapshot_after_post", f"{k} {h}"))
    n = db.execute("SELECT count(DISTINCT race_key) FROM odds_snapshots JOIN races USING(race_key) WHERE post_time IS NULL").fetchone()[0]
    if n: W.append(("post_time_missing", f"発走時刻が無く、オッズが発走前か判定できないレース {n}件"))
    q = db.execute("SELECT count(*) FROM quarantine WHERE resolved_at IS NULL").fetchone()[0]
    if q: W.append(("open_quarantine", f"未解決の隔離 {q}件"))
    for lv, xs in (("ERROR", E), ("WARN", W)):
        for r, d in xs[:50]: print(f"{lv} {r}: {d}")
        if len(xs) > 50: print(f"{lv} ほか {len(xs) - 50}件")
    print(f"検査: ERROR {len(E)} / WARN {len(W)} / races {db.execute('SELECT count(*) FROM races').fetchone()[0]}"
          f" / entries {sum(ent.values())} / results {sum(map(len, pos.values()))}(確定)")
    return 1 if E else 0


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    s = p.add_subparsers(dest="cmd", required=True)
    for c in ("init", "load", "check", "report", "quarantine"):
        q = s.add_parser(c); q.add_argument("--db", required=True)
        if c == "load":
            q.add_argument("--format", required=True, choices=["target-result", "jrdb-sed", "canonical"])
            q.add_argument("--file", required=True)
            q.add_argument("--table", help="canonicalの保存先"); q.add_argument("--source", help="canonicalの出所")
            q.add_argument("--map", help='列名対応JSON {"columns":{"元":"標準"},"units":{"odds":"x10"}}')
            q.add_argument("--codes", choices=["jv", "jrdb"], default="jv", help="場・異常区分・天候のコード体系")
            q.add_argument("--state", choices=["final", "preliminary"], default="final")
            q.add_argument("--observed-at", help="速報を取得した日時(JST)")
            q.add_argument("--layout", choices=["basic", "basic+odds", "full", "full+odds"])
            q.add_argument("--tsv", action="store_true"); q.add_argument("--acquired-via")
        if c == "report": q.add_argument("--run", type=int)
        if c == "quarantine": q.add_argument("--resolve", type=int); q.add_argument("--note")
    a = p.parse_args()
    if a.cmd == "init": connect(a.db, True); print(f"作成済み: {a.db}")
    elif a.cmd == "load": load(a)
    elif a.cmd == "check": sys.exit(check(connect(a.db)))
    elif a.cmd == "report": print(report(connect(a.db), a.run))
    else:
        db = connect(a.db)
        if a.resolve:
            if not a.note: sys.exit("--note に対応内容を書く")
            n = db.execute("UPDATE quarantine SET resolved_at=?,resolution=? WHERE id=? AND resolved_at IS NULL", (now(), a.note, a.resolve)).rowcount
            print(f"解決済みに変更: {n}件")
        else:
            for x in db.execute("SELECT q.id,r.file_name,q.line_no,q.reason,q.detail FROM quarantine q JOIN ingest_runs r USING(run_id) WHERE q.resolved_at IS NULL"):
                print(*x, sep=" | ")


if __name__ == "__main__": main()
