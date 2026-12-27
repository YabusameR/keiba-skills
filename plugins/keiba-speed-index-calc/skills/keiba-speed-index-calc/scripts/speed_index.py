#!/usr/bin/env python3
"""スピード指数。標準ライブラリのみ。keiba-data-ingestion のDBを読む（書き込みはしない）。

  fit    --db DB --as-of D --out model.json [--variant-log v.csv]   基準タイム・クラス差・馬場差を推定
  runs   --db DB --model model.json --out runs.csv                 過去走の指数（分析用）
  card   --db DB --model model.json --date D --out card.csv        対象日の出走馬の指数
  scale  --file x.csv --col 列=提供元/名前/pre --out y.csv          外部指数をレース内の偏差値と順位にする

--as-of の日より前の結果だけを使う。目盛り: 1点 = タイムの0.1%。80点 = 基準クラスの上位3頭の平均的な走り。
"""
import argparse, collections, csv, datetime as dt, json, math, pathlib, re, sqlite3, statistics as st, sys

VERSION = "1.0"
REF_WEIGHT = 55.0
SPRINT, SMALL = 1200, 8           # 芝の短距離、少頭数
SLOW = 1.5                        # ペース偏差（標準偏差の何倍か）
FAR = 30                          # 上位3頭の平均から何点下を「大敗」とするか
MIN_BASE, OK_BASE = 10, 30        # 基準タイムのレース数
CLASSES = ["新馬", "未勝利", "1勝", "2勝", "3勝", "OP", "G3", "G2", "G1"]
CODE = {"7": "未勝利", "11": "未勝利", "15": "新馬", "19": "1勝", "23": "1勝", "39": "2勝", "43": "2勝", "63": "3勝", "67": "3勝",
        "131": "OP", "147": "OP", "163": "G3", "179": "G2", "195": "G1",                         # TARGET
        "701": "新馬", "702": "未勝利", "703": "未勝利", "005": "1勝", "010": "2勝", "016": "3勝", "999": "OP"}  # JV-Data
RENOV = [("08", "turf", "2023-04-22"), ("08", "dirt", "2023-04-22"), ("09", "turf", "2025-03-01"), ("09", "dirt", "2025-03-01")]


def die(m): print(f"エラー: {m}", file=sys.stderr); sys.exit(2)
def day(s, w):
    try: return dt.date.fromisoformat(s)
    except ValueError: die(f"{w}: 日付は YYYY-MM-DD で書く（{s!r}）")


def opendb(p):
    if not pathlib.Path(p).exists(): die(f"DBがない: {p}")
    db = sqlite3.connect(f"file:{pathlib.Path(p).resolve()}?mode=ro", uri=True); db.row_factory = sqlite3.Row
    have = {r[0] for r in db.execute("SELECT name FROM sqlite_master")}
    if not {"races", "entries", "results", "track_conditions"} <= have: die("keiba-data-ingestion のDBではない")
    if "layout" not in [r[1] for r in db.execute("PRAGMA table_info(races)")]:
        die("DBが古い（内外の列がなく、障害戦が平地に混ざっている）。keiba-data-ingestion 1.1以降で作り直す")
    return db


def load_races(db, lo, hi, cmap):
    """lo以上hi未満の確定した平地レース"""
    going = {}
    for r in db.execute("SELECT race_key, going FROM track_conditions WHERE status='final' AND race_key<>'' AND going IS NOT NULL"
                        " ORDER BY CASE source WHEN 'jrdb' THEN 1 ELSE 0 END DESC"): going[r[0]] = r[1]
    R = {}
    for r in db.execute("""SELECT r.race_key,race_date,course_code,surface,layout,distance_m,class_code,race_no,e.horse_no,horse_id,horse_name,
            e.age,carried_weight_x10 cw,finish_pos fin,time_x10 t,last3f_x10 l3,abnormal
            FROM races r JOIN entries e USING(race_key) JOIN results s USING(race_key,horse_no)
            WHERE s.data_state='final' AND race_date>=? AND race_date<? AND surface IN('turf','dirt') AND distance_m>0""", (lo, hi)):
        x = R.setdefault(r["race_key"], dict(key=r["race_key"], date=r["race_date"], course=r["course_code"], surface=r["surface"], layout=r["layout"] or "std",
                         dist=r["distance_m"], no=r["race_no"], going=going.get(r["race_key"]), cls=cmap.get((r["class_code"] or "").strip()), code=r["class_code"], h=[]))
        x["h"].append(dict(no=r["horse_no"], id=r["horse_id"], name=r["horse_name"], age=r["age"], cw=r["cw"] / 10 if r["cw"] else None,
                           fin=r["fin"], t=r["t"] / 10 if r["t"] else None, l3=r["l3"] / 10 if r["l3"] else None, ab=r["abnormal"]))
    out = []
    for x in R.values():
        ages = [h["age"] for h in x["h"] if h["age"]]
        x["age"] = "?" if not ages else "2歳" if max(ages) == 2 else "3歳" if max(ages) == 3 else "古馬"
        x["n"] = sum(h["ab"] not in ("scratched", "excluded", "excluded_at_start") for h in x["h"])
        top = [h for h in x["h"] if h["t"] and h["fin"] and h["fin"] <= 3 and h["ab"] == "normal"]
        if len(top) < 2: continue
        x["z"] = st.fmean(pts(h["t"], h["cw"]) for h in top)
        x["share"] = st.fmean(h["l3"] / h["t"] for h in top) * 1000 if x["dist"] > 1000 and all(h["l3"] for h in top) else None
        x["bk"] = f"{x['course']}|{x['surface']}|{x['dist']}|{x['layout']}"
        x["ck"] = f"{x['surface']}|{x['cls'] or '不明'}|{x['age']}"
        out.append(x)
    return sorted(out, key=lambda x: (x["date"], x["key"]))


WT = 2.0   # 1kg = 0.2%（芝1600mで約0.19秒）
def pts(t, cw): return 1000 * math.log(t) - (WT * (cw - REF_WEIGHT) if cw else 0)


def tmean(v):
    """上下10%を除いた平均"""
    v = sorted(v); k = len(v) // 10
    return st.fmean(v[k:len(v) - k] if k else v)


def renov(a):
    R = list(RENOV)
    if a.renovations:
        with open(a.renovations, encoding="utf-8-sig") as f:
            R = [(r["course_code"], r["surface"], day(r["reopened"], "reopened").isoformat()) for r in csv.DictReader(f)]
    return R


def after_renov(R, x_course, x_surface, asof):
    d = [r[2] for r in R if r[0] == x_course and r[1] == x_surface and r[2] < asof]
    return max(d) if d else None


def fit(a):
    db = opendb(a.db); asof = day(a.as_of, "--as-of"); global WT
    WT = a.weight_points
    lo = asof.replace(year=asof.year - a.years, day=min(asof.day, 28)).isoformat()
    cmap = dict(CODE)
    if a.classes:
        with open(a.classes, encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                if r["class"] not in CLASSES: die(f"クラス名は {CLASSES} のどれか: {r['class']}")
                cmap[r["class_code"]] = r["class"]
    RN = renov(a)
    R = [x for x in load_races(db, lo, asof.isoformat(), cmap) if not ((d := after_renov(RN, x["course"], x["surface"], asof.isoformat())) and x["date"] < d)]
    if len(R) < 100: die(f"使えるレースが{len(R)}件しかない（100件以上必要）。期間 {lo}〜 と取り込み状況を確認")
    # ペース: 上がり3Fが走破タイムに占める割合を、同じコースの普段と比べる。＋なら前半が遅い
    g = collections.defaultdict(list)
    for x in R:
        if x["share"]: g[x["bk"]].append(x["share"])
    pace = {k: (st.median(v), max(1.4826 * st.median(abs(y - st.median(v)) for y in v), .5)) for k, v in g.items() if len(v) >= 20}
    for x in R:
        p = pace.get(x["bk"]); x["pz"] = (p[0] - x["share"]) / p[1] if p and x["share"] else None
    # 馬場差の単位: 同じ日・場・芝ダ。途中で馬場状態が変わり、両側に3レース以上あれば分ける
    g = collections.defaultdict(list)
    for x in R: g[(x["date"], x["course"], x["surface"])].append(x)
    for k, v in g.items():
        c = collections.Counter(x["going"] for x in v)
        ok = len(c) > 1 and None not in c and min(c.values()) >= 3
        for x in v: x["sk"] = "|".join(k) + (f"|{x['going']}" if ok else ""); x["mixed"] = len(c) > 1 and not ok
    use = [x for x in R if x["pz"] is None or abs(x["pz"]) < SLOW]
    B, C, V, prior = {}, collections.defaultdict(float), collections.defaultdict(float), {}
    by = lambda f, v: (lambda q: ([q[f(x)].append(x) for x in v], q)[1])(collections.defaultdict(list))
    ub, uc, us = by(lambda x: x["bk"], use), by(lambda x: x["ck"], use), by(lambda x: x["sk"], use)
    sgo = {k: collections.Counter(x["going"] for x in v).most_common(1)[0][0] for k, v in by(lambda x: x["sk"], R).items()}
    ref = {s: max((k for k in uc if k.startswith(s + "|") and "不明" not in k), key=lambda k: (k.endswith("|1勝|古馬"), len(uc[k])), default=max((k for k in uc if k.startswith(s + "|")), key=lambda k: len(uc[k]), default=None)) for s in ("turf", "dirt")}
    K = 1.0
    for it in range(a.iters):
        for k, v in ub.items(): B[k] = tmean([x["z"] - C[x["ck"]] - V[x["sk"]] for x in v])
        for k, v in uc.items(): C[k] = tmean([x["z"] - B[x["bk"]] - V[x["sk"]] for x in v])
        for s, k in ref.items():
            if k:
                c0 = C[k]
                for j in uc:
                    if j.startswith(s + "|"): C[j] -= c0
        res = {k: [x["z"] - B[x["bk"]] - C[x["ck"]] for x in v] for k, v in us.items()}
        q = collections.defaultdict(list)
        for k, v in res.items():
            if len(v) >= 3: q[(k.split("|")[2], sgo[k])].append(st.median(v))
        prior = {k: st.median(v) for k, v in q.items() if len(v) >= 5}
        w = [(len(v) - 1, st.variance(v)) for v in res.values() if len(v) >= 3]
        if w:
            e = sum(n * s for n, s in w) / sum(n for n, _ in w)
            dv = [st.fmean(v) - prior.get((k.split("|")[2], sgo[k]), 0) for k, v in res.items() if len(v) >= 3]
            nb = st.harmonic_mean([len(v) for v in res.values() if len(v) >= 3])
            K = min(5, max(.3, e / max(st.pvariance(dv) - e / nb, 1)))
        for k in sgo:
            v = res.get(k, []); p = prior.get((k.split("|")[2], sgo[k]), 0)
            V[k] = (sum(v) + K * p) / (len(v) + K)
        # 良馬場の普段を0にそろえる
        q = collections.defaultdict(list)
        for k in V:
            if sgo[k] == "firm" and len(res.get(k, [])) >= 3: q[tuple(k.split("|")[1:3])].append(V[k])
        sh = {k: st.median(v) for k, v in q.items() if len(v) >= 5}
        for k in V: V[k] -= sh.get(tuple(k.split("|")[1:3]), 0)
    # 各レースの馬場差は、そのレース自身を除いて計算する（自分の速さで自分を補正しない）
    for x in R:
        o = [y["z"] - B[y["bk"]] - C[y["ck"]] for y in us.get(x["sk"], []) if y is not x and y["bk"] in B]
        p = prior.get((x["surface"], x["going"])); x["vn"] = len(o)
        x["v"] = (sum(o) + K * (p or 0)) / (len(o) + K) if o else p
    # スローで失われた時間をデータから見積もる（速いペースは直さない）
    d = [(max(0, x["pz"]), x["z"] - B[x["bk"]] - C.get(x["ck"], 0) - x["v"]) for x in R if x["pz"] is not None and x["bk"] in B and x["v"] is not None and x["ck"] in C]
    beta = {}
    for s in ("turf", "dirt"):
        e = [y for y, x in zip(d, [x for x in R if x["pz"] is not None and x["bk"] in B and x["v"] is not None and x["ck"] in C]) if x["surface"] == s]
        m = st.fmean(p for p, _ in e) if e else 0; my = st.fmean(r for _, r in e) if e else 0; vv = sum((p - m) ** 2 for p, _ in e)
        beta[s] = max(0, min(10, sum((p - m) * (r - my) for p, r in e) / vv)) if len(e) >= 200 and vv else 0
    base = {k: dict(b=B[k], n=len(v)) for k, v in ub.items()}
    races = {}
    for x in R:
        fl = []
        if x["pz"] is None: fl.append("ペース不明")
        elif x["pz"] >= SLOW: fl.append("スロー")
        elif x["pz"] <= -SLOW: fl.append("ハイペース")
        if x["n"] <= SMALL: fl.append("少頭数")
        if x["surface"] == "turf" and x["dist"] <= SPRINT: fl.append("芝短距離")
        rd = after_renov(RN, x["course"], x["surface"], x["date"] + "~")
        if rd and (dt.date.fromisoformat(x["date"]) - dt.date.fromisoformat(rd)).days < 365: fl.append("改修後1年以内")
        if base.get(x["bk"], {"n": 0})["n"] < OK_BASE: fl.append("基準不足")
        if x["vn"] < 3: fl.append("馬場差不足")
        if x["mixed"]: fl.append("馬場変化")
        if x["cls"] is None: fl.append("クラス不明")
        races[x["key"]] = dict(v=x["v"], vn=x["vn"], pz=x["pz"], top=x["z"], flags=fl)
    M = dict(version=VERSION, as_of=asof.isoformat(), since=lo, weight_points=WT, shrink=K, base=base, cls={k: dict(c=C[k], n=len(v)) for k, v in uc.items()},
             ref_class=ref, prior={f"{s}|{g}": v for (s, g), v in prior.items()}, beta=beta, races=races, renovations=RN, class_map=cmap)
    pathlib.Path(a.out).write_text(json.dumps(M, ensure_ascii=False), encoding="utf-8")
    if a.variant_log:
        with open(a.variant_log, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f); w.writerow("race_date course_code surface going races_used variant_points sec_per_1600m source".split())
            for k in sorted(V):
                p = k.split("|"); n = len(us.get(k, [])); s1600 = (1.6 * 60 if p[2] == "turf" else 1.63 * 60) * V[k] / 1000
                w.writerow([*p[:3], sgo[k] or "", n, f"{V[k]:.1f}", f"{s1600:+.2f}", "当日の結果" if n >= 3 else "当日＋馬場状態別の普段" if n else "馬場状態別の普段のみ"])
    # ---- レポート
    thin = [k for k, v in base.items() if v["n"] < OK_BASE]; warn = []
    unk = collections.Counter(x["code"] or "(空欄)" for x in R if x["cls"] is None)
    print(f"# 指数モデル {asof}（{lo} 〜 前日まで）\n\n- レース {len(R)}（推定に使用 {len(use)}、ペースが極端で除外 {len(R) - len(use)}）")
    print(f"- コース {len(base)}（{OK_BASE}レース未満 {len(thin)}、うち{MIN_BASE}未満は指数を出さない {sum(base[k]['n'] < MIN_BASE for k in thin)}）")
    print("\n## 馬場状態別の普段の馬場差（＋は時計がかかる）\n\n| | 良 | 稍重 | 重 | 不良 |\n|---|---|---|---|---|")
    for s, j in (("turf", "芝"), ("dirt", "ダート")): print(f"| {j} | " + " | ".join(f"{prior[(s, g)]:+.1f}" if (s, g) in prior else "—" for g in ("firm", "good", "yielding", "soft")) + " |")
    print("\n## クラス差（基準クラスとの差。＋は速い）\n\n| 芝ダ | 年齢 | " + " | ".join(CLASSES) + " |\n|" + "---|" * (len(CLASSES) + 2))
    for s, j in (("turf", "芝"), ("dirt", "ダ")):
        for ag in ("2歳", "3歳", "古馬"):
            v = [M["cls"].get(f"{s}|{c}|{ag}") for c in CLASSES]
            if any(v): print(f"| {j} | {ag} | " + " | ".join(f"{-y['c']:+.0f} ({y['n']})" if y else "—" for y in v) + " |")
            q = [(c, -y["c"]) for c, y in zip(CLASSES[1:6], v[1:6]) if y and y["n"] >= OK_BASE]
            warn += [f"{j}{ag}: {c2}が{c1}より遅い（{y2:+.1f} < {y1:+.1f}）。クラス対応かデータを確認" for (c1, y1), (c2, y2) in zip(q, q[1:]) if y2 < y1 - 1]
    if unk: warn.append(f"クラス不明 {sum(unk.values())}レース: {dict(unk.most_common(8))}。--classes で対応表を渡す")
    if not pace: warn.append("上がり3Fがなく、ペースを判定できない（JRDBのSEDだけのDBなど）。スローの警告が出ない")
    if any(x["going"] is None for x in R): warn.append(f"確定の馬場状態がないレース {sum(x['going'] is None for x in R)}件")
    if len(thin) > len(base) / 2: warn.append("半分以上のコースで基準タイムのレース数が不足")
    print(f"\n## 判定: {'WARN' if warn else 'PASS'}"); [print(f"- {w}") for w in warn]


def load_model(p):
    global WT
    M = json.loads(pathlib.Path(p).read_text(encoding="utf-8")); WT = M["weight_points"]; return M


def index_runs(db, M):
    out = []
    for x in load_races(db, M["since"], M["as_of"], M["class_map"]):
        r, b = M["races"].get(x["key"]), M["base"].get(x["bk"])
        if not r: continue
        ok = b and b["n"] >= MIN_BASE
        for h in x["h"]:
            if not h["t"] or not h["fin"]: continue
            f = list(r["flags"])
            if h["cw"] is None: f.append("斤量不明")
            raw = 80 - (1000 * math.log(h["t"]) - b["b"]) if ok else None
            cor = 80 - (pts(h["t"], h["cw"]) - b["b"] - r["v"]) if ok and r["v"] is not None else None
            if r["top"] is not None and pts(h["t"], h["cw"]) - r["top"] > FAR: f.append("大敗")
            slow = max(0, r["pz"] or 0) * M["beta"][x["surface"]]
            out.append(dict(race_key=x["key"], race_date=x["date"], course_code=x["course"], surface=x["surface"], distance_m=x["dist"], layout=x["layout"], going=x["going"] or "",
                            horse_no=h["no"], horse_id=h["id"] or "", horse_name=h["name"] or "", finish_pos=h["fin"], carried_weight=h["cw"], raw_unadjusted=raw,
                            track_variant=r["v"], index=cor, index_slow_adj=None if cor is None else cor + slow, pace_z=r["pz"], flags=f))
    return out


def fmt(v): return "" if v is None else f"{v:.1f}" if isinstance(v, float) else "・".join(v) if isinstance(v, list) else v


def write(p, rows):
    if not rows: die("出力する行がない")
    with open(p, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, rows[0].keys()); w.writeheader(); w.writerows({k: fmt(v) for k, v in r.items()} for r in rows)


def runs(a):
    R = index_runs(opendb(a.db), load_model(a.model)); write(a.out, R)
    n = sum(r["index"] is None for r in R); print(f"{len(R)}走を出力（指数なし {n}走）: {a.out}")


# 平均に入れない／信頼度を下げる印。芝短距離・少頭数は多すぎるので弱い印にする
HARD = {"スロー", "大敗", "基準不足", "馬場差不足", "改修後1年以内", "斤量不明"}


def card(a):
    db, M = opendb(a.db), load_model(a.model); D = day(a.date, "--date").isoformat()
    if M["as_of"] > D: die(f"モデルの基準日 {M['as_of']} が対象日 {D} より後。未来の結果が入るので使えない（--as-of {D} で作り直す）")
    if (day(D, "") - day(M["as_of"], "")).days > 31: print(f"注意: モデルが古い（{M['as_of']}）", file=sys.stderr)
    H = collections.defaultdict(list)
    for r in index_runs(db, M):
        if r["horse_id"] and r["index"] is not None: H[r["horse_id"]].append(r)
    G = collections.defaultdict(list)
    for r in db.execute("SELECT r.*,e.horse_no,e.horse_id,e.horse_name,e.carried_weight_x10 cw FROM races r JOIN entries e USING(race_key) WHERE race_date=? AND entry_status='entered' AND surface IN('turf','dirt') ORDER BY race_key,horse_no", (D,)): G[r["race_key"]].append(r)
    if not G: die(f"{D} の平地の出馬表がない")
    out = []
    for k, hs in G.items():
        r0 = hs[0]; rf = []
        if len(hs) <= SMALL: rf.append("少頭数")
        if r0["surface"] == "turf" and (r0["distance_m"] or 9999) <= SPRINT: rf.append("芝短距離")
        rd = after_renov(M["renovations"], r0["course_code"], r0["surface"], D + "~")
        if rd and (day(D, "") - day(rd, "")).days < 365: rf.append("改修後1年以内")
        rs = []
        for h in hs:
            v = sorted(H.get(h["horse_id"], []), key=lambda r: r["race_date"], reverse=True)
            same = [r for r in v if r["surface"] == r0["surface"]][:5]; f = []
            if not v: f.append("過去走なし")
            elif not same: f.append("同じ芝ダの経験なし")
            cw = h["cw"] / 10 if h["cw"] else None
            if cw is None: f.append("今回の斤量不明")
            adj = lambda r: r["index"] - (WT * (cw - REF_WEIGHT) if cw else 0)   # 今回の斤量で走ったときの値
            good = [r for r in same if not HARD & set(r["flags"])]
            avg = st.fmean(sorted((adj(r) for r in good), reverse=True)[:3]) if good else None
            if same and not good: f.append("信頼できる走りなし")
            elif 0 < len(good) < 3: f.append(f"信頼できる走り{len(good)}回")
            far = [r for r in good if abs(r["distance_m"] - (r0["distance_m"] or 0)) <= 200]
            if good and not far: f.append("近い距離の経験なし")
            if same and (day(D, "") - day(same[0]["race_date"], "")).days > 180: f.append("半年以上の休み明け")
            conf = "C" if len(good) < 2 else "A" if len(good) >= 3 and far and not rf else "B"
            rs.append(dict(race_key=k, horse_no=h["horse_no"], horse_id=h["horse_id"] or "", horse_name=h["horse_name"] or "", carried_weight=cw, index_top3avg=avg,
                           index_last=adj(same[0]) if same else None, index_max=max(map(adj, good)) if good else None, runs_used=len(good), runs_same_surface=len(same),
                           rank=None, gap_to_top=None, confidence=conf, horse_flags=f, race_flags=rf, last_run_flags=same[0]["flags"] if same else [], as_of=v[0]["race_date"] if v else ""))
        q = sorted((r for r in rs if r["index_top3avg"] is not None), key=lambda r: -r["index_top3avg"])
        for r in q: r["rank"] = 1 + sum(y["index_top3avg"] > r["index_top3avg"] + 1e-9 for y in q); r["gap_to_top"] = r["index_top3avg"] - q[0]["index_top3avg"]
        out += rs
    write(a.out, out)
    print(f"{len(G)}レース {len(out)}頭を出力: {a.out}\n信頼度 " + "、".join(f"{k} {sum(r['confidence'] == k for r in out)}頭" for k in "ABC") + "\n指数は過去の走破タイムの評価で、勝率ではない。展開・不利・適性は入っていない。")


def scale(a):
    with open(a.file, encoding="utf-8-sig") as f: rows = list(csv.DictReader(f))
    if not rows or "race_key" not in rows[0]: die("race_key 列が必要")
    S = []
    for c in a.col:
        m = re.fullmatch(r"([^=]+)=([^/]+)/([^/]+)/(pre|post)(/low)?", c)
        if not m: die(f"--col は 列=提供元/名前/pre か post（小さいほど良い指数は末尾に /low）: {c}")
        if m[1] not in rows[0]: die(f"列がない: {m[1]}")
        if m[4] == "post": die(f"{m[2]} {m[3]} はレース後に決まる値。対象レースの予想には使えない（過去走の評価として別に扱う）")
        S.append((m[1], f"{m[2]} {m[3]}", -1 if m[5] else 1))
    G = collections.defaultdict(list)
    for r in rows: G[r["race_key"]].append(r)
    for g in G.values():
        for c, name, sg in S:
            v = {}
            for i, r in enumerate(g):
                try: v[i] = sg * float(r[c])
                except ValueError:
                    if r[c].strip(): die(f"{c}: 数値でない {r[c]!r}")
            sd = st.pstdev(v.values()) if len(v) >= 5 else 0
            for i, r in enumerate(g):
                r[f"{c}_dev"] = f"{50 + 10 * (v[i] - st.fmean(v.values())) / sd:.1f}" if sd and i in v else ""
                r[f"{c}_rank"] = 1 + sum(y > v[i] for y in v.values()) if i in v else ""
    write(a.out, rows)
    print("出力: " + a.out + "\n" + "\n".join(f"- {c}: {n}" for c, n, _ in S) + "\n偏差値はレース内での位置。レースが違えば比べられない。合計・平均の列は作っていない。")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter); s = p.add_subparsers(dest="cmd", required=True)
    q = s.add_parser("fit"); q.add_argument("--db", required=True); q.add_argument("--as-of", required=True); q.add_argument("--out", required=True)
    q.add_argument("--years", type=int, default=3); q.add_argument("--variant-log"); q.add_argument("--classes", help="class_code,class のCSV")
    q.add_argument("--renovations", help="course_code,surface,reopened のCSV"); q.add_argument("--weight-points", type=float, default=2.0, help="斤量1kgの点数"); q.add_argument("--iters", type=int, default=25)
    q = s.add_parser("runs"); q.add_argument("--db", required=True); q.add_argument("--model", required=True); q.add_argument("--out", required=True)
    q = s.add_parser("card"); q.add_argument("--db", required=True); q.add_argument("--model", required=True); q.add_argument("--date", required=True); q.add_argument("--out", required=True)
    q = s.add_parser("scale"); q.add_argument("--file", required=True); q.add_argument("--col", nargs="+", required=True); q.add_argument("--out", required=True)
    a = p.parse_args(); globals()[a.cmd](a)


if __name__ == "__main__": main()
