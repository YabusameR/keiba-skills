#!/usr/bin/env python3
"""前日の指数を、当日に終わったレースの結果で補正する。標準ライブラリのみ。DBと前日の指数には書き込まない。

  calib   --db DB --runs runs.csv --as-of D --out calib.json          指数1点の重みと、脚質から位置取りを読む精度を過去データから求める（月1回）
  adjust  --db DB --bias bias.json --calib calib.json --scores card.csv --race KEY --now 日時 --out adj.csv --log adjust.jsonl
          [--live live.csv --weather weather.csv --patrol patrol.csv --score-col 列名 --flags-out flags.csv]
  history --log adjust.jsonl [--race KEY]                             補正の履歴

live.csv（DBに未取り込みの当日の結果。全頭ぶん）: race_key,horse_no,finish_pos,corner_first,win_odds
weather.csv: observed_at,course_code,surface,kind,value,source     surface は turf/dirt/both、kind は 馬場状態/雨/風/クッション値/含水率
patrol.csv: race_key,horse_no,lane,run,source                      lane は 内/中/外、run は 伸びた/普通/止まった/不利/追わず
bias.json は keiba-track-bias-detector 1.1 以降の judge の出力。
"""
import argparse, bisect, collections, csv, datetime as dt, hashlib, json, math, pathlib, sqlite3, statistics as st, sys

JST = dt.timezone(dt.timedelta(hours=9))
PLACE = dict(zip([f"{i:02d}" for i in range(1, 11)], "札幌 函館 福島 新潟 東京 中山 中京 京都 阪神 小倉".split()))
JA = dict(turf="芝", dirt="ダート"); COMP = dict(draw="LANE_OFFSET", pos="PACE_SHIFT")
CAP1, CAP = 4.0, 5.0     # 1項目・合計の上限（点）。1点=タイム0.1%
MINR = 3                 # 当日の結果がこれより少なければ使わない
MINN = 8
PROOF = 2.0              # 過去データで「当日の前半が後半に効く」と認める強さ
SOFT = .5                # 雨の降り始め・同じ乾湿の中での変化より前のレースの重み
DONE = 10                # 発走からこの分数が過ぎるまでは、終わったレースとして使わない
OLD = 45                 # 馬場の情報がこの分数より古ければ注意
HARD = {"スロー", "大敗", "基準不足", "馬場差不足", "改修後1年以内", "斤量不明"}
WET = {"良": 0, "稍重": 0, "重": 1, "不良": 1}; GJ = dict(firm="良", good="稍重", yielding="重", soft="不良")
KIND = {"馬場状態", "雨", "風", "クッション値", "含水率"}; LANE = {"内": 1, "中": 0, "外": -1}; RUN = {"伸びた", "普通", "止まった", "不利", "追わず"}
OUT = {"scratched", "excluded", "excluded_at_start"}


def die(m): print(f"エラー: {m}", file=sys.stderr); sys.exit(2)
def rd(p):
    if not pathlib.Path(p).exists(): die(f"ファイルがない: {p}")
    with open(p, encoding="utf-8-sig", newline="") as f: return list(csv.DictReader(f))
def ts(s, w):
    try: t = dt.datetime.fromisoformat((s or "").strip().replace("/", "-"))
    except ValueError: die(f"{w}: 日時として読めない {s!r}")
    return t.astimezone(JST).replace(tzinfo=None) if t.tzinfo else t
def con(p):
    if not pathlib.Path(p).exists(): die(f"DBがない: {p}")
    d = sqlite3.connect(f"file:{pathlib.Path(p).resolve()}?mode=ro", uri=True); d.row_factory = sqlite3.Row; return d
def frame(no, n):
    if n <= 8: return no
    if n <= 16: s = 16 - n; return no if no <= s else s + (no - s + 1) // 2
    return bisect.bisect_left([0, 2, 4, 6, 8, 10, 12, 14 if n == 17 else 15], no)
def xdraw(f): return 1 if f <= 3 else -1 if f >= 6 else 0
def top3(O):
    """オッズから3着以内に入る見込みを作る（keiba-track-bias-detector と同じ計算）"""
    if not all(O): return [3 / len(O)] * len(O)
    w = [(1 / o) ** .85 for o in O]; lo, hi = 0.0, 1e4
    for _ in range(60): c = (lo + hi) / 2; lo, hi = (c, hi) if sum(1 - math.exp(-c * x) for x in w) < 3 else (lo, c)
    return [1 - math.exp(-lo * x) for x in w]
def si(H, g):
    """H: [(見込み, 3着以内, {項目: 値})]"""
    q = [h for h in H if h[2][g] is not None]
    if len(q) < len(H) * .8: return None
    w = [p * (1 - p) for p, _, _ in q]; b = sum(a * h[2][g] for a, h in zip(w, q)) / sum(w); return sum((h[1] - h[0]) * (h[2][g] - b) for h in q), sum(a * (h[2][g] - b) ** 2 for a, h in zip(w, q))
def cell(r):
    m = r["distance_m"] or 0; return f"{r['layout'] or 'std'}|" + ("直線" if straight(r) else "〜1400" if m <= 1400 else "1500〜1800" if m <= 1800 else "1900〜")
def straight(r): return r["course_code"] == "04" and r["surface"] == "turf" and r["distance_m"] == 1000


def past(db, d):
    """馬ごとの、d より前の最初のコーナーの位置（0=先頭 1=最後方）"""
    G = collections.OrderedDict(); P = collections.defaultdict(list)
    for r in db.execute("SELECT race_key k,race_date d,horse_no no,horse_id id,corner1,corner2,corner3,corner4 FROM races JOIN results USING(race_key) JOIN entries USING(race_key,horse_no) WHERE data_state='final' AND abnormal NOT IN('scratched','excluded','excluded_at_start') AND race_date<? AND race_date>=? AND surface IN('turf','dirt') ORDER BY race_date,race_key", (d, (dt.date.fromisoformat(d) - dt.timedelta(1100)).isoformat())): G.setdefault((r["d"], r["k"]), []).append(r)
    for (day, k), v in G.items():
        for r in v:
            c = next((r[f"corner{i}"] for i in (1, 2, 3, 4) if r[f"corner{i}"]), None)
            if c and r["id"] and len(v) >= MINN: P[r["id"]].append((day, k, min(1, (c - 1) / (len(v) - 1))))
    return P
def expect(v): v = [x for *_, x in v[-5:]]; return 1 - 2 * st.median(v) if len(v) >= 2 else None


def calib(a):
    try: D = dt.date.fromisoformat(a.as_of).isoformat()
    except ValueError: die("--as-of は YYYY-MM-DD")
    db = con(a.db); H, G = collections.defaultdict(list), collections.defaultdict(list)
    for r in rd(a.runs):
        if r["race_date"] < D and r["horse_id"]: G[r["race_key"]].append(r)
    S = []
    for k, v in sorted(G.items(), key=lambda x: (x[1][0]["race_date"], x[0])):
        q = []
        for r in v: z = [x for d, s, x in H[r["horse_id"]] if s == r["surface"] and d < r["race_date"]][-5:]; q.append((st.fmean(sorted(z)[-3:]) if z else None, int(r["finish_pos"] or 99) == 1))
        q = [x for x in q if x[0] is not None]
        if len(q) >= max(5, len(v) * .7) and sum(w for _, w in q) == 1: S.append(q)
        for r in v:
            if r["index"] and not HARD & set(r["flags"].split("・")): H[r["horse_id"]].append((r["race_date"], r["surface"], float(r["index"])))
    if len(S) < 500: die(f"使えるレースが{len(S)}件しかない（500件以上必要）")
    b = 0.0
    for _ in range(20):
        g = h = 0.0
        for q in S:
            m = max(x for x, _ in q); e = [math.exp(b * (x - m)) for x, _ in q]; t = sum(e); u = sum(y * x for y, (x, _) in zip(e, q)) / t; g += next(x for x, w in q if w) - u; h += sum(y * (x - u) ** 2 for y, (x, _) in zip(e, q)) / t
        b += g / h
    z = b * math.sqrt(h); P = past(db, D); xy = []
    for v in P.values():
        for i in range(2, len(v)): xy.append((expect(v[:i]), 1 - 2 * v[i][2]))
    mx, my = (st.fmean(c) for c in zip(*xy)) if len(xy) >= 500 else (0, 0); sl = sum((x - mx) * (y - my) for x, y in xy) / sum((x - mx) ** 2 for x, _ in xy) if len(xy) >= 500 else None
    if z < 5 or b <= 0: die(f"指数と勝ち負けの関係が弱く、点数に直せない（強さ {z:.1f}）")
    pathlib.Path(a.out).write_text(json.dumps(dict(as_of=D, per_point=b, pos_slope=sl, races=len(S), pairs=len(xy))), encoding="utf-8")
    print(f"指数1点の重み {b:.3f}（{len(S)}レース、強さ {z:.0f}）\n過去の位置取りから今回の位置取りを読む精度 " + (f"{sl:.0%}（{len(xy)}走）" if sl is not None else f"求められない（{len(xy)}走。500以上必要）。PACE_SHIFT は 0 にする") + f"\n→ {a.out}")


def adjust(a):
    db = con(a.db); T = db.execute("SELECT * FROM races WHERE race_key=?", (a.race,)).fetchone() or die(f"レースがない: {a.race}")
    if T["surface"] not in JA: die("障害戦は対象外")
    now = ts(a.now, "--now") if a.now else dt.datetime.now(JST).replace(tzinfo=None); D, c, f = T["race_date"], T["course_code"], T["surface"]; name = PLACE.get(c, c) + JA[f]
    post = ts(f"{D}T{T['post_time']}", "発走時刻") if T["post_time"] else die("対象レースの発走時刻がDBにない")
    if now >= post: die("発走時刻を過ぎている。終わったレースの補正はしない")
    if now.date().isoformat() != D: die(f"{D} のレースは当日に補正する（--now {now.date()}）")
    B = next((x for x in json.loads(pathlib.Path(a.bias).read_text(encoding="utf-8")) if (x["course"], x["surface"], x["date"]) == (c, f, D)), None) if pathlib.Path(a.bias).exists() else die(f"ファイルがない: {a.bias}")
    if not B: die(f"{a.bias} に {D} {name} がない。ほかの場・芝ダ・日の値は流用しない")
    if "today" not in B["draw"]: die("bias.json が古い。keiba-track-bias-detector 1.1 以降の judge で作り直す")
    C = json.loads(pathlib.Path(a.calib).read_text(encoding="utf-8")) if pathlib.Path(a.calib).exists() else die(f"ファイルがない: {a.calib}")
    if C["as_of"] > D: die(f"calib の基準日 {C['as_of']} が対象日より後")
    info, flags = [], []; note = lambda t, m: flags.append((t, m))
    # 当日の、同じ場・芝ダの、すでに終わったレース
    L = collections.defaultdict(dict)
    for i, r in enumerate(rd(a.live) if a.live else [], 2):
        try: L[r["race_key"]][int(r["horse_no"])] = dict(fin=int(r["finish_pos"]) if r["finish_pos"].strip() else None, c=int(r["corner_first"]) if r["corner_first"].strip() else None, o=float(r["win_odds"]) if r["win_odds"].strip() else None)
        except ValueError: die(f"live {i}行目: 数字として読めない")
    R = []; skip = collections.Counter(); PR = {}
    for r in db.execute("SELECT * FROM races WHERE race_date=? ORDER BY race_no", (D,)):
        k = r["race_key"]
        if k == a.race: continue
        E = {h["horse_no"]: h for h in db.execute("SELECT e.*,s.finish_pos fin,s.abnormal ab,s.data_state ds,s.corner1,s.corner2,s.corner3,s.corner4,s.final_win_odds_x10 o FROM entries e LEFT JOIN results s USING(race_key,horse_no) WHERE race_key=?", (k,))}
        res = L.get(k) or {n: dict(fin=h["fin"], c=next((h[f"corner{i}"] for i in (1, 2, 3, 4) if h[f"corner{i}"]), None), o=h["o"] and h["o"] / 10) for n, h in E.items() if h["ds"] and h["ab"] not in OUT and h["entry_status"] == "entered"}
        if not res: continue
        if r["course_code"] != c or r["surface"] != f: skip["別の場・芝ダ"] += 1; continue
        t = ts(f"{D}T{r['post_time']}", "発走時刻") if r["post_time"] else None
        if t is None or t + dt.timedelta(minutes=DONE) > now: skip["終わっていない・時刻不明"] += 1; continue
        if straight(r) != straight(T): skip["直線1000m"] += 1; continue
        if len(res) < MINN: skip["7頭以下"] += 1; continue
        if k in L and len(res) < sum(h["entry_status"] == "entered" for h in E.values()): skip["全頭そろっていない"] += 1; continue
        if sum(x["fin"] is not None and x["fin"] <= 3 for x in res.values()) < 3: skip["着順がそろっていない"] += 1; continue
        mx = max(res); n = len(res); q = sorted(res); p = top3([res[i]["o"] for i in q])
        if not all(res[i]["o"] for i in q): info.append(f"{r['race_no']}Rはオッズがなく、馬の強さを考えに入れられない")
        PR[k] = dict(zip(q, p)); R.append(dict(k=k, no=r["race_no"], t=t, cell=cell(r), res=res, H=[(pp, int(bool(res[i]["fin"]) and res[i]["fin"] <= 3), dict(draw=xdraw((E[i]["frame_no"] if i in E else None) or frame(i, mx)), pos=None if straight(r) or not res[i]["c"] else 1 - 2 * min(1, (res[i]["c"] - 1) / (n - 1)))) for i, pp in zip(q, p)]))
    # 馬場と天気の変化
    W = []
    for i, r in enumerate(rd(a.weather) if a.weather else [], 2):
        if r["kind"] not in KIND: die(f"weather {i}行目: kind は {'・'.join(sorted(KIND))}")
        if not r["source"].strip(): die(f"weather {i}行目: source（出どころ）が空")
        if r["kind"] == "馬場状態" and r["value"] not in WET: die(f"weather {i}行目: 馬場状態は 良/稍重/重/不良")
        if r["kind"] == "雨" and r["value"] not in ("降り始め", "強まった", "弱まった", "止んだ"): die(f"weather {i}行目: 雨は 降り始め/強まった/弱まった/止んだ")
        t = ts(r["observed_at"], f"weather {i}行目")
        if r["course_code"] == c and r["surface"] in (f, "both") and t <= now and t.date().isoformat() == D: W.append((t, r["kind"], r["value"], r["source"]))
    for r in db.execute("SELECT observed_at,going FROM track_conditions WHERE race_date=? AND course_code=? AND surface=? AND status='provisional' AND going IS NOT NULL", (D, c, f)):
        t = ts(r[0], "track_conditions")
        if t <= now and t.date().isoformat() == D: W.append((t, "馬場状態", GJ[r[1]], "DB"))
    W.sort(key=lambda x: x[0]); g0 = B["draw"]["today"].get("going"); cur = g0; ev = []
    for t, kd, v, src in W:
        if kd == "馬場状態":
            if cur and v != cur: ev.append((t, 0.0 if WET[v] != WET[cur] else SOFT, f"{t:%H:%M} 馬場状態 {cur}→{v}（{src}）"))
            cur = v
        elif kd == "雨" and v in ("降り始め", "強まった"): ev.append((t, SOFT, f"{t:%H:%M} 雨 {v}（{src}）"))
        else: info.append(f"{t:%H:%M} {kd} {v}（{src}）。点数には使わない")
    if cur is None: note("CHECK", "GOING_UNKNOWN: 馬場状態が分からず、変化を調べられない")
    g_at = [t for t, kd, *_ in W if kd == "馬場状態"]; rain = [t for t, kd, v, _ in W if kd == "雨" and v in ("降り始め", "強まった")]
    if rain and (not g_at or g_at[-1] < rain[-1]): note("CHECK", "RAIN_PENDING: 雨の後、馬場状態の発表がまだない。発走直前にもう一度補正する")
    if W and (now - W[-1][0]).total_seconds() / 60 > OLD: info.append(f"馬場・天気の最後の情報は{(now - W[-1][0]).total_seconds() / 60:.0f}分前")
    def wt(t): w = 1.0; [w := w * k for u, k, _ in ev if u > t]; return w
    change = any(k == 0 for _, k, _ in ev); after = [x for x in R if wt(x["t"]) > 0]
    if change and len(after) < MINR: note("SKIP", f"TRACK_CHANGED: 馬場の乾湿が変わり、その後の結果が{len(after)}レースしかない。事前評価の前提が崩れている")
    # 映像: 内を避けているだけか、内を通って止まったか
    G = collections.defaultdict(lambda: [0, 0, 0.0, 0]); seen = set(); raced = {x["k"] for x in R}
    for i, r in enumerate(rd(a.patrol) if a.patrol else [], 2):
        if r["lane"] not in LANE or r["run"] not in RUN or not r["source"].strip(): die(f"patrol {i}行目: lane は 内/中/外、run は {'/'.join(sorted(RUN))}、source は必須")
        k, n = r["race_key"], int(r["horse_no"])
        if k not in raced or n not in PR[k] or r["run"] in ("不利", "追わず"): continue
        x = next(y for y in R if y["k"] == k)["res"][n]; q = G[r["lane"]]; q[0] += 1; q[1] += bool(x["fin"] and x["fin"] <= 3); q[2] += PR[k][n]; q[3] += r["run"] == "止まった"; seen.add(k)
    tot = sum(q[0] for q in G.values()); lane = None
    if tot:
        info.append("直線の進路（3着以内 / 見込み）: " + "、".join(f"{q} {G[q][1]}/{G[q][2]:.1f}（{G[q][0]}頭、止まった{G[q][3]}）" for q in ("内", "中", "外") if G[q][0]))
        if G["内"][0] < max(8, .15 * tot): lane = "few"
        else: v = G["内"][2] * .75; z = (G["内"][1] - G["内"][2]) / math.sqrt(v) if v else 0; lane = 1 if z >= 1 else -1 if z <= -1 else 0
    # 偏りの更新
    post_, comp = {}, {}
    for g in COMP:
        Q = B[g]["today"]; sd = Q["day_sd"]; it = Q["intraday"]; u = lambda x: Q["cells"].get(x["cell"], Q["usual"])
        def upd(w, carry):
            if not sd: return 0.0, 0.0, 0
            v = [(si(x["H"], g), u(x), w(x["t"])) for x in R]; v = [(q, b, y) for q, b, y in v if q and y > 0]
            if len(v) < MINR: v = []
            pr = 1 / sd ** 2 + sum(y * q[1] for q, _, y in v) / Q["phi"]; return (carry / sd ** 2 + sum(y * (q[0] - b * q[1]) for q, b, y in v) / Q["phi"]) / pr, 1 / math.sqrt(pr), len(v)
        d0, s0, n0 = upd(lambda t: 1.0, Q["carry"]); d1, s1, n1 = upd(wt, 0.0 if change else Q["carry"]); proven = it is not None and it >= PROOF
        if not proven: d0u, d1u = (Q["carry"],) * 2 if not change else (Q["carry"], 0.0)
        else: d0u, d1u = d0, d1
        if g == "pos" and C["pos_slope"] is None: d0u = d1u = 0.0
        post_[g] = dict(before=d0u, after=d1u, sd=s1, n=n1, seen=d1, proven=proven, intraday=it, carry=Q["carry"], usual=Q["usual"])
    if lane in (1, -1) and post_["draw"]["after"] * lane < 0: note("CHECK", f"LANE_CONFLICT: 枠の結果と、内を通った馬の{'伸び' if lane > 0 else '止まり方'}が食い違う。LANE_OFFSET を 0 にした"); post_["draw"].update(before=0.0, after=0.0)
    if abs(post_["draw"]["after"]) > .05 and lane is None: info.append("進路は映像で確かめていない。枠の偏りの原因（内が悪い／避けているだけ）は分からない")
    if lane == "few": info.append(f"内を通った馬が{G['内'][0]}頭と少なく、内が悪いのか避けているだけか分からない")
    # 馬ごとの補正
    P = past(db, D); X = []; sc = {int(r["horse_no"]): r for r in rd(a.scores) if r["race_key"] == a.race}
    if not sc: die(f"{a.scores} に {a.race} がない")
    col = a.score_col or next((x for x in ("raw_score", "index_top3avg", "index") if x in next(iter(sc.values()))), None) or die("指数の列が分からない。--score-col で渡す")
    E = [h for h in db.execute("SELECT * FROM entries WHERE race_key=? ORDER BY horse_no", (a.race,))]; mx = max(h["horse_no"] for h in E)
    for h in E:
        n = h["horse_no"]
        if h["entry_status"] != "entered": continue
        if n not in sc: note("CHECK", f"NO_SCORE: {n}番の事前の指数がない"); continue
        e = None if straight(T) else expect(P.get(h["horse_id"], [])); X.append(dict(no=n, name=h["horse_name"] or "", raw=float(sc[n][col]) if sc[n][col].strip() else None, draw=xdraw(h["frame_no"] or frame(n, mx)), pos=None if e is None else e * (C["pos_slope"] or 0)))
    if len(X) < 2: die("補正できる馬がいない")
    cen = {g: st.fmean([x[g] for x in X if x[g] is not None] or [0]) for g in COMP}; k = 1 / C["per_point"]; clip = lambda v, m: max(-m, min(m, v))
    for x in X:
        z = {g: 0 if x[g] is None else (x[g] - cen[g]) * k for g in COMP}; b = {g: clip(post_[g]["before"] * z[g], CAP1) for g in COMP}; e = {g: clip(post_[g]["after"] * z[g], CAP1) for g in COMP}; s = sum(e.values()); q = clip(s, CAP); m = q / s if s else 1
        x["cap"] = m < 1 or any(abs(post_[g]["after"] * z[g]) > CAP1 for g in COMP); x["LANE_OFFSET"], x["PACE_SHIFT"] = round(b["draw"], 1), round(b["pos"], 1); x["adj"] = round(q, 1); x["WEATHER_LAG"] = round(x["adj"] - x["LANE_OFFSET"] - x["PACE_SHIFT"], 1) if ev else 0.0
        if not ev: x["PACE_SHIFT"] = round(x["adj"] - x["LANE_OFFSET"], 1)
        for q in ("LANE_OFFSET", "PACE_SHIFT", "WEATHER_LAG", "adj"): x[q] += 0.0     # -0.0 を 0.0 にする
        x["score"] = None if x["raw"] is None else round(x["raw"] + x["adj"], 1); x["sd"] = math.sqrt(sum((post_[g]["sd"] * z[g]) ** 2 for g in COMP if post_[g]["after"]))
    for a_, b_ in (("raw", "rank0"), ("score", "rank1")):
        for x in X: x[b_] = None if x[a_] is None else 1 + sum(y[a_] is not None and y[a_] > x[a_] for y in X)
    top0 = [x for x in X if x["rank0"] == 1]; top1 = [x for x in X if x["rank1"] == 1]
    if top0 and {x["no"] for x in top0} != {x["no"] for x in top1}:
        p, q = top0[0], top1[0]; note("CHECK", f"TOP_CHANGED: 指数1位が{p['no']}番から{q['no']}番に替わった（補正後の差 {q['score'] - p['score']:.1f}点）")
        if p["rank1"] >= 4: note("SKIP", f"VIEW_BROKEN: 事前の1位（{p['no']}番）が補正後{p['rank1']}位。事前評価を前提にした買い方はできない")
    if any(x["cap"] for x in X): note("CHECK", f"CAPPED: 上限（1項目{CAP1:.0f}点・合計{CAP:.0f}点）に当たった馬がいる。補正が大きすぎるときは、補正より見送りを考える")
    if any(x["pos"] is None for x in X) and post_["pos"]["after"]: info.append("位置取りを読めない馬（過去2走未満など）: " + "、".join(f"{x['no']}番" for x in X if x["pos"] is None) + "。PACE_SHIFT は 0")
    st_ = "見送り推奨" if any(t == "SKIP" for t, _ in flags) else "要再確認" if flags else "補正なし" if not any(x["adj"] for x in X) else "補正あり"
    old = [json.loads(l) for l in open(a.log, encoding="utf-8")] if pathlib.Path(a.log).exists() else []; prev = [r for r in old if r["race_key"] == a.race]; raw = {str(x["no"]): x["raw"] for x in X}
    if prev and any(prev[0]["raw"].get(n) != v for n, v in raw.items() if n in prev[0]["raw"]): die("事前の指数が、最初に記録したものと違う。前日の指数を上書きしない（作り直した指数を使うなら、別の --log に分ける）")
    if prev and ts(prev[-1]["at"], "log") > now: die("記録より前の時刻では補正できない")
    lab = lambda g, v: f"{'内枠' if v > 0 else '外枠'}" if g == "draw" else f"{'前' if v > 0 else '後ろ'}"
    print(f"# 当日補正 {name}{T['race_no']}R（{now:%H:%M}時点、第{len(prev) + 1}版）: {st_}\n\n使ったレース: " + ("、".join(f"{x['no']}R" + (f"（重み{wt(x['t']):.1f}）" if wt(x["t"]) < 1 else "") for x in R) or "なし") + ("\n使わなかったレース: " + "、".join(f"{q} {v}" for q, v in skip.items()) if skip else "") + "\n")
    for g, q in post_.items():
        j = "枠" if g == "draw" else "位置取り"
        if q["n"] == 0: m = f"当日の結果が{MINR}レース未満で使えない" + (f"。前日からの見込み（{lab(g, q['carry'])}寄り）だけを使う" if q["after"] else "")
        elif not q["proven"]: m = f"当日は{lab(g, q['seen'])}寄りに見えるが、当日の前半が後半に効く根拠が過去データにないので、点数は動かさない"
        else: m = f"いつもより{lab(g, q['after'])}が有利（{q['n']}レース、強さ {abs(q['after']) / q['sd']:.1f}）" if q["after"] else "0にした"
        print(f"- {COMP[g]}（{j}）: {m}")
    print("- WEATHER_LAG: " + ("、".join(e for *_, e in ev) + "。その前の結果の重みを下げた" if ev else "変化の記録なし"))
    [print(f"- **{'見送り推奨' if t == 'SKIP' else '要再確認'}** {m}") for t, m in flags]; [print(f"- {m}") for m in info]
    f1 = lambda v: "—" if v is None else f"{v:.1f}"; print("\n| 馬番 | 馬名 | raw_score | LANE_OFFSET | PACE_SHIFT | WEATHER_LAG | adjusted_score | 順位 |\n|---|---|---|---|---|---|---|---|")
    X.sort(key=lambda x: (x["rank1"] or 99, x["no"]))
    for x in X: print(f"| {x['no']} | {x['name']} | {f1(x['raw'])} | {x['LANE_OFFSET']:+.1f} | {x['PACE_SHIFT']:+.1f} | {x['WEATHER_LAG']:+.1f} | {f1(x['score'])} | {x['rank0'] or '—'}→{x['rank1'] or '—'} |")
    with open(a.out, "w", encoding="utf-8-sig", newline="") as fo:
        w = csv.writer(fo); w.writerow("race_key horse_no horse_name raw_score LANE_OFFSET PACE_SHIFT WEATHER_LAG adjusted_score raw_rank adjusted_rank uncertainty capped status flags adjusted_at".split()); w.writerows([a.race, x["no"], x["name"], f1(x["raw"]).replace("—", ""), x["LANE_OFFSET"], x["PACE_SHIFT"], x["WEATHER_LAG"], f1(x["score"]).replace("—", ""), x["rank0"] or "", x["rank1"] or "", f"{x['sd']:.1f}", int(x["cap"]), st_, "|".join(m.split(":")[0] for _, m in flags), now.isoformat(timespec="minutes")] for x in sorted(X, key=lambda x: x["no"]))
    if a.flags_out:
        with open(a.flags_out, "w", encoding="utf-8-sig", newline="") as fo: w = csv.writer(fo); w.writerow("race_key horse_no flag source".split()); w.writerows([a.race, x["no"], f"当日補正{x['adj']:+.1f}点", f"{now:%H:%M} 時点の{len(R)}レース"] for x in X if abs(x["adj"]) >= 1)
    h = lambda p: hashlib.sha256(pathlib.Path(p).read_bytes()).hexdigest()[:12] if p else ""
    with open(a.log, "a", encoding="utf-8") as fo: fo.write(json.dumps(dict(at=now.isoformat(timespec="seconds"), race_key=a.race, version=len(prev) + 1, status=st_, flags=[m for _, m in flags], used=[x["k"] for x in R], going=cur, bias=post_, raw=raw, parts={str(x["no"]): [x["LANE_OFFSET"], x["PACE_SHIFT"], x["WEATHER_LAG"]] for x in X}, adjusted={str(x["no"]): x["score"] for x in X}, inputs={q: h(getattr(a, q)) for q in ("bias", "calib", "scores", "live", "weather", "patrol")}), ensure_ascii=False) + "\n")


def history(a):
    if not pathlib.Path(a.log).exists(): die(f"記録がない: {a.log}")
    for r in (json.loads(l) for l in open(a.log, encoding="utf-8")):
        if a.race and r["race_key"] != a.race: continue
        t = lambda d: min((n for n, v in d.items() if v is not None), key=lambda n: -d[n], default="—"); print(f"{r['at'][:16]} {r['race_key']} 第{r['version']}版 {r['status']} 使用{len(r['used'])}レース 1位 {t(r['raw'])}番→{t(r['adjusted'])}番 最大の補正 {max(abs(sum(p)) for p in r['parts'].values()):.1f}点" + (f" {' / '.join(m.split(':')[0] for m in r['flags'])}" if r["flags"] else ""))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter); s = p.add_subparsers(dest="cmd", required=True)
    q = s.add_parser("calib"); [q.add_argument(x, required=True) for x in ("--db", "--runs", "--as-of", "--out")]
    q = s.add_parser("adjust"); [q.add_argument(x, required=True) for x in ("--db", "--bias", "--calib", "--scores", "--race", "--out", "--log")]; [q.add_argument(x) for x in ("--now", "--live", "--weather", "--patrol", "--score-col", "--flags-out")]
    q = s.add_parser("history"); q.add_argument("--log", required=True); q.add_argument("--race")
    a = p.parse_args(); globals()[a.cmd](a)


if __name__ == "__main__": main()
