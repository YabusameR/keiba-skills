#!/usr/bin/env python3
"""騎手・調教師・乗り替わりの評価。標準ライブラリのみ。DBには書き込まない。

  fit       --db DB --runs runs.csv --as-of D --out hf.json [--years 3] [--half-life 365]
  profile   --model hf.json [--role jockey|trainer|pair] [--name 名前] --out profile.csv
  card      --db DB --model hf.json --date D --out card.csv [--jockeys jockeys.csv] [--odds odds.csv]
  validate  --db DB --runs runs.csv --split D

2つの物差しを分けて出す（足し合わせない）。
  市場比   実際の好走数 ÷ オッズから見込まれる好走数。1より大きい=人気以上に走る、小さい=人気ほど走らない
  腕の差   同じ馬が別の騎手で走ったときと比べた指数の差（点）。runs.csv は keiba-speed-index-calc の runs の出力
"""
import argparse, bisect, collections, csv, datetime as dt, json, math, pathlib, sqlite3, statistics as st, sys

JA = {"turf": "芝", "dirt": "ダート"}
PLACE = dict(zip([f"{i:02d}" for i in range(1, 11)], "札幌 函館 福島 新潟 東京 中山 中京 京都 阪神 小倉".split()))
EAST, WEST = {"03", "04", "05", "06"}, {"07", "08", "09", "10"}
BANDS = [(5, "5倍未満"), (10, "5〜10倍"), (20, "10〜20倍"), (50, "20〜50倍"), (100, "50〜100倍"), (1e9, "100倍以上")]
KG = {"★": 4, "▲": 3, "△": 2, "◇": 2, "☆": 1}
DIMS = ["芝ダ", "競馬場", "距離", "オッズ帯", "遠征"]
MINR, OKR, MINH, OKH, MIND, OKD = 100, 500, 20, 50, 20, 50      # keiba-leak-and-sample-guard と同じ基準
STEP = 1.0                                                       # 強化・弱化とみなす腕の差（点）


def die(m): print(f"エラー: {m}", file=sys.stderr); sys.exit(2)
def day(s, w):
    try: return dt.date.fromisoformat(s)
    except ValueError: die(f"{w}: 日付は YYYY-MM-DD（{s!r}）")
def band(o): return next(n for t, n in BANDS if o < t)
def dist(d): return "〜1400" if d <= 1400 else "1500〜1800" if d <= 1800 else "1900〜"
def trip(area, c):
    home = {"美": EAST, "栗": WEST}.get(area)
    return None if home is None else "滞在・洋芝場" if c in ("01", "02") else "地元" if c in home else "遠征"
def dims(r): return {"芝ダ": JA[r["surface"]], "競馬場": PLACE.get(r["course"], r["course"]) + JA[r["surface"]], "距離": JA[r["surface"]] + dist(r["dist"]), "オッズ帯": band(r["odds"]) if r.get("odds") else None, "遠征": trip(r["area"], r["course"])}


def opendb(p):
    if not pathlib.Path(p).exists(): die(f"DBがない: {p}")
    db = sqlite3.connect(f"file:{pathlib.Path(p).resolve()}?mode=ro", uri=True); db.row_factory = sqlite3.Row
    if "trainer_area" not in [x[1] for x in db.execute("PRAGMA table_info(entries)")]: die("DBが古い。keiba-data-ingestion 1.3以降で開き直す（調教師の所属地は再取り込みで入る）")
    return db


def load(db, lo, hi, runs=None):
    ix = {}
    if runs:
        if not pathlib.Path(runs).exists(): die(f"ファイルがない: {runs}")
        with open(runs, encoding="utf-8-sig") as f: ix = {(r["race_key"], int(r["horse_no"])): float(r["index"]) for r in csv.DictReader(f) if r["index"]}
    pay = {(k, int(c)): p for k, c, p in db.execute("SELECT race_key,combination,payout_yen FROM payouts WHERE bet_type='place' AND data_state='final'")}; pk = {k for k, _ in pay}
    G = collections.defaultdict(list)
    for r in db.execute("""SELECT r.race_key k,race_date d,course_code course,surface,distance_m dist,e.horse_no no,horse_id h,e.source src,coalesce(nullif(jockey_code,''),jockey_name) j,jockey_name jn,
            coalesce(nullif(trainer_code,''),trainer_name) t,trainer_name tn,trainer_area area,finish_pos fin,abnormal ab,final_win_odds_x10 o
            FROM races r JOIN entries e USING(race_key) JOIN results s USING(race_key,horse_no) WHERE s.data_state='final' AND race_date>=? AND race_date<? AND surface IN('turf','dirt') AND distance_m>0""", (lo, hi)):
        if r["ab"] in ("scratched", "excluded", "excluded_at_start"): continue
        x = dict(r); x["odds"] = r["o"] / 10 if r["o"] else None; x["ix"] = ix.get((r["k"], r["no"])); G[r["k"]].append(x)
    out = []; skip = 0
    for k, v in G.items():
        n = len(v); ok = n >= 5 and all(x["odds"] for x in v); s = sum(1 / x["odds"] for x in v) if ok else 0; skip += not ok
        for x in v:
            x["n"] = n; x["p"] = 1 / x["odds"] / s if ok else None; x["win"] = x["fin"] == 1; x["top"] = bool(x["fin"]) and x["fin"] <= (3 if n >= 8 else 2)
            x["ppay"] = pay.get((k, x["no"]), 0) if k in pk else None; x["L"] = dims(x); out.append(x)
    out.sort(key=lambda x: (x["d"], x["k"], x["no"])); return out, skip


def calib(R):
    """オッズから見込まれる勝率・複勝圏率。人気薄ほど売れすぎる偏りも、実際の成績から込みで求める"""
    C = {}
    for g in ("少", "中", "多"):
        v = sorted((x for x in R if x["p"] and grp(x["n"]) == g), key=lambda x: x["p"])
        if len(v) < 400: continue
        b = min(25, len(v) // 100); q = [v[i * len(v) // b:(i + 1) * len(v) // b] for i in range(b)]
        C[g] = dict(x=[st.fmean(math.log(y["p"]) for y in z) for z in q], w=mono([st.fmean(y["win"] for y in z) for z in q]), t=mono([st.fmean(y["top"] for y in z) for z in q]))
    return C


def grp(n): return "少" if n < 8 else "中" if n < 13 else "多"
def mono(v):
    b = []
    for x in v:
        b.append([x, 1])
        while len(b) > 1 and b[-2][0] > b[-1][0]: q = b.pop(); b[-1] = [(b[-1][0] * b[-1][1] + q[0] * q[1]) / (b[-1][1] + q[1]), b[-1][1] + q[1]]
    return [max(1e-4, x) for x, n in b for _ in range(n)]
def expect(C, n, p):
    c = C.get(grp(n))
    if not c: return None
    z = math.log(p); i = min(max(bisect.bisect(c["x"], z), 1), len(c["x"]) - 1); a = min(1, max(0, (z - c["x"][i - 1]) / (c["x"][i] - c["x"][i - 1] or 1)))
    return [c[k][i - 1] + a * (c[k][i] - c[k][i - 1]) for k in ("w", "t")]


def shrink(S):
    """S: 名前→(実数, 見込み, 分散, 中心)。中心のまわりの本当のばらつきをデータから求め、点数の少ない人ほど中心へ寄せる"""
    E2 = sum(e * e for _, e, _, _ in S.values()); t = max(0, sum((o - e * c) ** 2 - v for o, e, v, c in S.values()) / E2) if E2 else 0
    out = {}
    for k, (o, e, v, c) in S.items():
        if t < 1e-6 or not e: out[k] = (c, 0.0); continue
        s2 = v / e / e; w = t / (t + s2); out[k] = (c + w * (o / e - c), math.sqrt(t * s2 / (t + s2)))
    return out


def market(R, C, asof, hl):
    for x in R:
        e = expect(C, x["n"], x["p"]) if x["p"] else None; x["ew"], x["et"] = e or (None, None); x["wt"] = .5 ** ((asof - dt.date.fromisoformat(x["d"])).days / hl)
    U = [x for x in R if x["et"]]; T = {}
    for ro, key in (("jockey", lambda x: x["j"]), ("trainer", lambda x: x["t"]), ("pair", lambda x: f"{x['j']}×{x['t']}" if x["j"] and x["t"] else None)):
        g = collections.defaultdict(list)
        for x in U:
            if key(x): g[key(x)].append(x)
        def agg(v, c, o, e): return (sum(x["wt"] * x[o] for x in v), sum(x["wt"] * x[e] for x in v), sum(x["wt"] ** 2 * x[e] * (1 - x[e]) for x in v), c)
        P = shrink({k: agg(v, 1, "top", "et") for k, v in g.items()}); W = shrink({k: agg(v, 1, "win", "ew") for k, v in g.items()})
        T[ro] = {(k, "全体", "全体"): (v, P[k], W[k]) for k, v in g.items()}
        if ro == "pair": continue
        for di in DIMS:
            q = {}
            for k, v in g.items():
                h = collections.defaultdict(list); [h[x["L"][di]].append(x) for x in v if x["L"][di]]
                for l, z in h.items(): q[(k, di, l)] = z
            # 条件別は、本人の全体の値を出発点にする
            p2 = shrink({k: agg(v, P[k[0]][0], "top", "et") for k, v in q.items()}); w2 = shrink({k: agg(v, W[k[0]][0], "win", "ew") for k, v in q.items()})
            for k, v in q.items(): T[ro][k] = (v, (p2[k][0], math.hypot(p2[k][1], P[k[0]][1]), p2[k][0] - P[k[0]][0], p2[k][1]), (w2[k][0], math.hypot(w2[k][1], W[k[0]][1])))
    return T


def skill(R, iters=25):
    """腕の差。指数 = 馬の水準 + 騎手。同じ馬に別の騎手が乗った走りから推定する"""
    U = [x for x in R if x["ix"] is not None and x["h"] and x["j"]]
    if len(U) < 2000: return {}, {}, 0
    H, J = collections.defaultdict(list), collections.defaultdict(list)
    for x in U: H[x["h"]].append(x)
    U = [x for v in H.values() if len(v) >= 2 for x in v]; H = {k: v for k, v in H.items() if len(v) >= 2}
    for x in U: J[x["j"]].append(x)
    e = dict.fromkeys(J, 0.0); mu = st.fmean(x["ix"] for x in U)
    for _ in range(iters):
        raw = {h: st.fmean(x["ix"] - e[x["j"]] for x in v) for h, v in H.items()}; ve = sum((x["ix"] - e[x["j"]] - raw[x["h"]]) ** 2 for x in U) / max(1, len(U) - len(H))
        S = {}
        for j, v in J.items():
            r = [max(-20, min(20, x["ix"] - raw[x["h"]])) for x in v]; info = sum(1 - 1 / len(H[x["h"]]) for x in v)
            S[j] = (st.fmean(r), max(info, .5))
        W = sum(n for _, n in S.values()); g = sum(m * n for m, n in S.values()) / W; t = max(0, (sum(n * (m - g) ** 2 for m, n in S.values()) - (len(S) - 1) * ve) / W)
        e = {j: (m - g) * t / (t + ve / n) if t > 1e-4 else 0.0 for j, (m, n) in S.items()}
    return e, {j: math.sqrt(t * (ve / n) / (t + ve / n)) if t > 1e-4 else 0.0 for j, (_, n) in S.items()}, math.sqrt(t)


def flag(v):
    h = sum(x["top"] for x in v); d = len({x["d"] for x in v})
    return "FAIL" if len(v) < MINR or h < MINH or d < MIND else "WARN" if len(v) < OKR or h < OKH or d < OKD else "PASS"


def verdict(f, p, w):
    if f == "FAIL": return "分母不足"
    if len(p) == 4:   # 条件別: 本人の全体の値と違うときだけ名前を付ける
        d, s = p[2], p[3]; z = d / s if s > 0 else 0
        return "全体と同じ" if abs(z) < 1.3 or abs(d) < .03 else ("" if abs(z) >= 2 else "やや") + ("得意" if d > 0 else "不得意")
    if p[1] <= 0: return "差なし"
    z = (p[0] - 1) / p[1]
    if z <= -2 and p[0] <= .97 and w[0] <= 1: return "割引き"
    if z >= 2 and p[0] >= 1.03 and w[0] >= 1: return "加点"
    return "やや割引き" if z <= -1.3 and p[0] <= .97 else "やや加点" if z >= 1.3 and p[0] >= 1.03 else "差なし"


def build(R, asof, hl):
    C = calib(R)
    if not C: die("全頭の確定単勝オッズがそろったレースが足りない。TARGETの成績CSVをオッズ付きで取り込む")
    T = market(R, C, asof, hl); sk, se, sd = skill(R); nm = {"jockey": {}, "trainer": {}}; rec = (asof - dt.timedelta(365)).isoformat(); M = {}
    for x in R: nm["jockey"][x["j"]] = x["jn"] or x["j"]; nm["trainer"][x["t"]] = x["tn"] or x["t"]
    for ro, q in T.items():
        for (k, di, l), (v, p, w) in q.items():
            f = flag(v); ip = [x for x in v if x["ppay"] is not None]; a, b = [x for x in v if x["d"] >= rec], [x for x in v if x["d"] < rec]; r = lambda z: sum(x["top"] for x in z) / sum(x["et"] for x in z) if len(z) >= 50 else None
            M.setdefault(ro, []).append(dict(id=k, name=nm[ro].get(k, k) if ro != "pair" else "×".join(nm[r2].get(i, i) for r2, i in zip(("jockey", "trainer"), k.split("×", 1))), dim=di, level=l, n=len(v), days=len({x["d"] for x in v}), wins=sum(x["win"] for x in v), tops=sum(x["top"] for x in v),
                 win_roi=sum(x["odds"] for x in v if x["win"]) / len(v), place_roi=sum(x["ppay"] for x in ip) / len(ip) / 100 if len(ip) >= 100 else None, ae=p[0], ae_sd=p[1], ae_win=w[0], recent=r(a), before=r(b), sample=f, verdict=verdict(f, p, w)))
    Bn = collections.defaultdict(list); [Bn[band(x["odds"])].append(x) for x in R if x["odds"]]
    return dict(as_of=asof.isoformat(), since=R[0]["d"], C=C, M=M, skill=sk, skill_sd=se, tau=sd, names=nm, bands={b: dict(n=len(v), win=st.fmean(x["win"] for x in v), top=st.fmean(x["top"] for x in v), roi=sum(x["odds"] for x in v if x["win"]) / len(v)) for b, v in Bn.items()})


def fit(a):
    D = day(a.as_of, "--as-of"); lo = (D - dt.timedelta(365 * a.years)).isoformat(); db = opendb(a.db); R, skip = load(db, lo, D.isoformat(), a.runs)
    if len(R) < 2000: die(f"走りが{len(R)}件しかない（2000件以上必要）")
    M = build(R, D, a.half_life); pathlib.Path(a.out).write_text(json.dumps(M, ensure_ascii=False), encoding="utf-8")
    print(f"# 騎手・調教師モデル {D}（{R[0]['d']} 〜 前日まで、重みは{a.half_life}日で半分）\n\n- {len(R)}走 / 騎手 {len(M['names']['jockey'])} / 調教師 {len(M['names']['trainer'])}（オッズ不足・少頭数で市場比から除いたレース {skip}）")
    print(f"- 腕の差の広がり: ±{M['tau']:.1f}点（0なら騎手による差をデータから確認できない）\n\n## オッズ帯の土台（騎手に関係なく、全馬の成績）\n\n| オッズ帯 | 走数 | 勝率 | 複勝圏 | 単勝回収率 |\n|---|---|---|---|---|")
    for _, b in BANDS:
        if b in M["bands"]: v = M["bands"][b]; print(f"| {b} | {v['n']} | {v['win']:.1%} | {v['top']:.1%} | {v['roi']:.0%} |")
    print("\n## 判定の内訳（全体）\n")
    for ro, j in (("jockey", "騎手"), ("trainer", "調教師")): print(f"- {j}: " + "、".join(f"{k} {n}" for k, n in collections.Counter(x["verdict"] for x in M["M"].get(ro, []) if x["dim"] == "全体").most_common()))
    src = collections.Counter(x["src"] for x in R)
    if len(src) > 1: print(f"\nWARN: 出走表の出所が混ざっている {dict(src)}。騎手コードは出所ごとに違うため、同じ人が2人に分かれている可能性がある")


def getm(p): return json.loads(pathlib.Path(p).read_text(encoding="utf-8"))
f1 = lambda x, s=".2f": "" if x is None else format(x, s)
def save(p, rows):
    if not rows: die("出力する行がない（名前の表記を確認）")
    with open(p, "w", newline="", encoding="utf-8-sig") as f: w = csv.DictWriter(f, rows[0]); w.writeheader(); w.writerows(rows)


def profile(a):
    M = getm(a.model); rows = []
    for x in M["M"].get(a.role, []):
        if a.name and a.name not in (x["name"], x["id"]): continue
        if not a.name and (x["sample"] == "FAIL"): continue
        dr = None if None in (x["recent"], x["before"]) else x["recent"] - x["before"]
        rows.append(dict(id=x["id"], name=x["name"], dimension=x["dim"], level=x["level"], runs=x["n"], days=x["days"], wins=x["wins"], top3=x["tops"], win_roi=f1(x["win_roi"], ".0%"), place_roi=f1(x["place_roi"], ".0%"), market_ratio=f1(x["ae"]), error=f1(x["ae_sd"]), market_ratio_win=f1(x["ae_win"]),
                         recent_1y_raw=f1(x["recent"]), before_raw=f1(x["before"]), drift="大きい" if dr is not None and abs(dr) >= .25 else "", sample=x["sample"], verdict=x["verdict"], skill_points=f1(M["skill"].get(x["id"]), "+.1f") if a.role == "jockey" and x["dim"] == "全体" else ""))
    rows.sort(key=lambda r: (r["id"], (["全体"] + DIMS).index(r["dimension"]), r["level"])); save(a.out, rows); print(f"{len(rows)}行: {a.out}")
    if a.name:
        print("\n| 条件 | 騎乗・出走 | 単勝回収率 | 複勝回収率 | 市場比（誤差） | 分母 | 判定 |\n|---|---|---|---|---|---|---|")
        for r in rows: print(f"| {r['level']} | {r['runs']} | {r['win_roi']} | {r['place_roi'] or '—'} | {r['market_ratio']}（±{r['error']}） | {r['sample']} | {r['verdict']} |")


def card(a):
    M = getm(a.model); D = day(a.date, "--date").isoformat()
    if M["as_of"] > D: die(f"モデルの基準日 {M['as_of']} が対象日 {D} より後。未来の結果が入る（fit --as-of {D} で作り直す）")
    db = opendb(a.db); K = {(ro, x["id"], x["dim"], x["level"]): x for ro in M["M"] for x in M["M"][ro]}; info = collections.defaultdict(list); od = {}
    if a.jockeys:
        with open(a.jockeys, encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                if r.get("mark") and r["mark"] not in KG: die(f"減量の印は {''.join(KG)} のどれか: {r['mark']}")
                info[r["jockey_code"]].append(r)
    who = lambda j, d: next((r for r in info.get(j, []) if (r.get("from") or "") <= d <= (r.get("to") or "9999")), {})
    for k, no, o in db.execute("SELECT race_key,CAST(combination AS INTEGER),odds_x10 FROM v_prerace_odds WHERE bet_type='win' AND substr(post_at,1,10)=? ORDER BY observed_at", (D,)): od[(k, no)] = o / 10
    if a.odds:
        with open(a.odds, encoding="utf-8-sig") as f: od.update({(r["race_key"], int(r["horse_no"])): float(r["odds"]) for r in csv.DictReader(f) if r["odds"]})
    T = [dict(r) for r in db.execute("""SELECT r.race_key k,course_code course,surface,distance_m dist,horse_no no,horse_id h,horse_name hn,coalesce(nullif(jockey_code,''),jockey_name) j,jockey_name jn,coalesce(nullif(trainer_code,''),trainer_name) t,trainer_name tn,trainer_area area,carried_weight_x10 cw
        FROM races r JOIN entries e USING(race_key) WHERE race_date=? AND entry_status='entered' AND surface IN('turf','dirt') ORDER BY race_key,horse_no""", (D,))]
    if not T: die(f"{D} の平地の出馬表がない")
    today = collections.defaultdict(list); [today[r["j"]].append(r) for r in T if r["j"]]; H = collections.defaultdict(list)
    for r in db.execute("""SELECT horse_id h,race_date d,r.race_key k,coalesce(nullif(jockey_code,''),jockey_name) j,jockey_name jn,carried_weight_x10 cw,s.finish_pos fin,s.abnormal ab FROM entries e JOIN races r USING(race_key) JOIN results s USING(race_key,horse_no)
        WHERE race_date<? AND horse_id IS NOT NULL AND abnormal NOT IN('scratched','excluded','excluded_at_start') ORDER BY race_date""", (D,)): H[r["h"]].append(dict(r))
    out = []; R2 = lambda j: next((x["n"] for x in [K.get(("jockey", j, "全体", "全体"))] if x), 0)
    for r in T:
        v = H.get(r["h"], []); L = v[-1] if v else None; tags, why = [], []; o = od.get((r["k"], r["no"])); r["odds"] = o; ld = dims(r); now, sk = who(r["j"], D), M["skill"]; df = None
        if not r["j"]: tags.append("JOCKEY_UNKNOWN")
        elif not L: tags.append("NO_HISTORY")
        elif L["j"] == r["j"]: tags.append("CONTINUE"); why.append(f"前走と同じ騎手（この馬に過去{sum(x['j'] == r['j'] for x in v)}回騎乗）")
        else:
            a1, b1 = sk.get(r["j"]), sk.get(L["j"]); p = f"{L['jn'] or L['j']}→{r['jn'] or r['j']}"
            if a1 is None or b1 is None or min(R2(r["j"]), R2(L["j"])) < MINR: tags.append("CHANGE_UNKNOWN"); why.append(f"{p}: 騎乗数が{MINR}未満の騎手がいて腕の差を比べられない")
            else:
                df = a1 - b1; e = math.hypot(M["skill_sd"][r["j"]], M["skill_sd"][L["j"]]); t = "UPGRADE" if df >= STEP and df >= 1.3 * e else "DOWNGRADE" if df <= -STEP and -df >= 1.3 * e else "LATERAL"
                tags.append(t); why.append(f"{p}: 腕の差 {df:+.1f}点（誤差±{e:.1f}）")
            w = [x for x in v if x["j"] == r["j"]]
            if w: tags.append("REUNION"); why.append(f"この馬に過去{len(w)}回騎乗（着順 {'・'.join(str(x['fin'] or '着外') for x in w[-3:])}）")
            else: tags.append("FIRST_RIDE")
            q = today.get(L["j"], [])
            s = [x for x in q if x["k"] == r["k"]]
            if s: tags.append("PREV_JOCKEY_ON_RIVAL"); why.append(f"前走の騎手は同じレースの{s[0]['no']}番に騎乗（理由はデータから分からない）")
            elif any(x["course"] != r["course"] for x in q): tags.append("PREV_JOCKEY_ELSEWHERE"); why.append("前走の騎手は別の競馬場で騎乗")
            elif not q: tags.append("PREV_JOCKEY_ABSENT"); why.append("前走の騎手はこの日の騎乗なし")
        kg = KG.get(now.get("mark"), 0); old = KG.get(who(L["j"], L["d"]).get("mark"), 0) if L else 0
        if kg and now.get("applies", "") != "0": tags.append("WEIGHT_RELIEF"); why.append(f"減量騎手 {now['mark']}（一般競走なら{kg}kg減。今回の斤量に反映済みか、特別・ハンデ戦でないかを確認）" + (f"。前走も{old}kg減の騎手" if old else ""))
        if now.get("kind"): tags.append("KIND_" + {"外国人": "FOREIGN", "地方": "NAR"}.get(now["kind"], "OTHER")); why.append(f"区分: {now['kind']}")
        if ld["遠征"] == "遠征": tags.append("AWAY"); why.append(f"{r['area']}所属が{PLACE.get(r['course'], r['course'])}へ遠征")
        ev = []
        for ro, i, j in (("jockey", r["j"], "騎手"), ("trainer", r["t"], "調教師")):
            for di, l in [("全体", "全体")] + [(d, ld[d]) for d in DIMS]:
                x = K.get((ro, i, di, l)) if l else None
                if x and x["verdict"] not in ("差なし", "分母不足", "全体と同じ"): ev.append(f"{j}{'' if di == '全体' else '・' + l}: {x['verdict']}{'条件' if di != '全体' else ''}（市場比{x['ae']:.2f}±{x['ae_sd']:.2f}、{x['n']}走、分母{x['sample']}）")
        J, Tr, Pa = K.get(("jockey", r["j"], "全体", "全体")), K.get(("trainer", r["t"], "全体", "全体")), K.get(("pair", f"{r['j']}×{r['t']}", "全体", "全体"))
        g = lambda x, k: "" if not x else x[k] if isinstance(x[k], (int, str)) else f"{x[k]:.2f}"
        out.append(dict(race_key=r["k"], horse_no=r["no"], horse_id=r["h"] or "", horse_name=r["hn"] or "", jockey=r["jn"] or r["j"] or "", trainer=r["tn"] or r["t"] or "", odds="" if o is None else o, odds_band=ld["オッズ帯"] or "", jockey_market=g(J, "ae"), jockey_sample=g(J, "sample") or "FAIL", jockey_verdict=g(J, "verdict") or "分母不足",
                        trainer_market=g(Tr, "ae"), trainer_sample=g(Tr, "sample") or "FAIL", trainer_verdict=g(Tr, "verdict") or "分母不足", pair_runs=g(Pa, "n") or 0, pair_verdict=g(Pa, "verdict") or "分母不足", skill_change=f1(df, "+.1f"), change_tags="|".join(tags), change_reason=" / ".join(why), adjustments=" / ".join(ev), as_of=L["d"] if L else ""))
    save(a.out, out); print(f"{len(out)}頭: {a.out}\n" + "、".join(f"{k} {n}" for k, n in collections.Counter(t for r in out for t in r["change_tags"].split("|")).most_common()))
    if not od: print("注意: 発走前のオッズがない。オッズ帯別の評価は出ていない（--odds か odds_snapshots）")
    if not info: print("注意: 騎手の区分表（--jockeys）がない。減量・外国人騎手は判定していない")


def validate(a):
    S = day(a.split, "--split"); db = opendb(a.db); A, _ = load(db, "0000", "9999", a.runs); tr = [x for x in A if x["d"] < S.isoformat()]; te = [x for x in A if x["d"] >= S.isoformat()]
    if len(tr) < 2000 or len(te) < 2000: die(f"学習{len(tr)}走・確認{len(te)}走。どちらも2000走以上必要")
    M = build(tr, S, 365); K = {(ro, x["id"]): x for ro in ("jockey", "trainer") for x in M["M"].get(ro, []) if x["dim"] == "全体"}; bad = []
    print(f"# 検証（{S} より前で作成、以降の {len(te)}走で確認）\n\n## 市場比\n\n| 区分 | 走数 | 予想した市場比 | 実際の市場比（誤差） | 単勝回収率 |\n|---|---|---|---|---|")
    for x in te:
        e = expect(M["C"], x["n"], x["p"]) if x["p"] else None; x["et"] = e[1] if e else None
    for ro, key, j in (("jockey", "j", "騎手"), ("trainer", "t", "調教師")):
        res = {}
        for lb, vs in (("割引き", ("割引き", "やや割引き")), ("差なし", ("差なし",)), ("加点", ("加点", "やや加点"))):
            v = [x for x in te if x["et"] and (y := K.get((ro, x[key]))) and y["verdict"] in vs]
            if len(v) < 200: print(f"| {j}・{lb} | {len(v)} | — | 件数不足 | — |"); continue
            E = sum(x["et"] for x in v); res[lb] = (sum(x["top"] for x in v) / E, math.sqrt(sum(x["et"] * (1 - x["et"]) for x in v)) / E)
            print(f"| {j}・{lb} | {len(v)} | {sum(K[(ro, x[key])]['ae'] * x['et'] for x in v) / E:.2f} | {res[lb][0]:.2f}（±{res[lb][1]:.2f}） | {sum(x['odds'] for x in v if x['win']) / len(v):.0%} |")
        ok = any(res.get(l) and s * (res[l][0] - 1) > 2 * res[l][1] for l, s in (("割引き", -1), ("加点", 1))) and all(s * (res[l][0] - 1) > 0 for l, s in (("割引き", -1), ("加点", 1)) if l in res)
        if not ok: bad.append(f"{j}の市場比")
    last = {}; q = []
    for x in A:
        if x["ix"] is None or not x["h"]: continue
        p = last.get(x["h"])
        if p and x["d"] >= S.isoformat() and p["j"] != x["j"] and p["j"] in M["skill"] and x["j"] in M["skill"]: q.append((M["skill"][x["j"]] - M["skill"][p["j"]], x["ix"] - p["ix"]))
        last[x["h"]] = x
    print("\n## 乗り替わり（腕の差と、指数の実際の変化）\n")
    if len(q) >= 300 and (sx := st.pstdev(x for x, _ in q)) > .05:
        c = st.correlation(*zip(*q)); b = c * st.pstdev(y for _, y in q) / sx; ok = c * math.sqrt(len(q)) > 2.5 and .4 <= b <= 2; print(f"- 乗り替わり {len(q)}件 / 相関 {c:+.3f} / 傾き {b:.2f} → {'効き目あり' if ok else '確認できない'}")
        if not ok: bad.append("乗り替わりの腕の差")
    else: print(f"- 乗り替わり {len(q)}件 → 確認できない（腕の差が見つからないか、件数不足）"); bad.append("乗り替わりの腕の差")
    print(f"\n判定: {'WARN — 確認できないもの: ' + '、'.join(bad) + '。評価に使わない' if bad else 'PASS'}")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter); s = p.add_subparsers(dest="cmd", required=True)
    q = s.add_parser("fit"); [q.add_argument(x, required=True) for x in ("--db", "--runs", "--as-of", "--out")]; q.add_argument("--years", type=int, default=3); q.add_argument("--half-life", type=int, default=365)
    q = s.add_parser("profile"); q.add_argument("--model", required=True); q.add_argument("--out", required=True); q.add_argument("--name"); q.add_argument("--role", choices=["jockey", "trainer", "pair"], default="jockey")
    q = s.add_parser("card"); [q.add_argument(x, required=True) for x in ("--db", "--model", "--date", "--out")]; q.add_argument("--jockeys", help="jockey_code,kind,mark,from,to のCSV"); q.add_argument("--odds", help="race_key,horse_no,odds のCSV（発走前）")
    q = s.add_parser("validate"); [q.add_argument(x, required=True) for x in ("--db", "--runs", "--split")]
    a = p.parse_args(); globals()[a.cmd](a)


if __name__ == "__main__": main()
