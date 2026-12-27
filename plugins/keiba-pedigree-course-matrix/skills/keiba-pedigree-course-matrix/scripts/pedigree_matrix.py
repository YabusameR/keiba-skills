#!/usr/bin/env python3
"""血統×条件の適性。標準ライブラリのみ。DBには書き込まない。

  fit       --db DB --runs runs.csv --as-of D --out ped.json [--lines lines.csv]
  matrix    --model ped.json [--name 種牡馬名] [--role sire|damsire|line] [--min-horses 30] --out matrix.csv
  card      --db DB --runs runs.csv --model ped.json --date D --out card.csv [--going turf=重 dirt=稍重]
  validate  --db DB --runs runs.csv --split D     D日より前で作り、D日以降の走りで効き目を測る

runs.csv は keiba-speed-index-calc の runs の出力。値の単位は指数と同じ点（1点=タイムの0.1%）。
勝率ではなく「その馬自身の水準と比べて、その条件で何点上下するか」を血統ごとに推定する。
"""
import argparse, collections, csv, datetime as dt, json, math, pathlib, sqlite3, statistics as st, sys

JA = {"turf": "芝", "dirt": "ダート"}
PLACE = dict(zip([f"{i:02d}" for i in range(1, 11)], "札幌 函館 福島 新潟 東京 中山 中京 京都 阪神 小倉".split()))
GOING = {"firm": "良", "good": "稍重", "yielding": "重・不良", "soft": "重・不良"}
GIN = {"良": "良", "稍重": "稍重", "重": "重・不良", "不良": "重・不良"}
DIMS = ["芝ダ", "距離", "馬場", "コース", "年齢", "初出走", "組合せ"]
STATIC = ["芝ダ", "距離", "馬場", "コース", "組合せ"]     # 条件替わりの計算に使うもの
RHO, CLIP = .3, 20                                         # 同じ馬の走りどうしの相関、外れ値の上限
SDX = 2.3                                                  # 誤差の割り増し。ほかの条件を確定値とみなす分だけ狭く出るため
MINH = 30                                                  # 得意・苦手と呼ぶのに必要な産駒数


def die(m): print(f"エラー: {m}", file=sys.stderr); sys.exit(2)
def day(s, w):
    try: return dt.date.fromisoformat(s)
    except ValueError: die(f"{w}: 日付は YYYY-MM-DD（{s!r}）")


def band(s, d):
    if s == "turf": return "〜1400" if d <= 1400 else "1500〜1800" if d <= 1800 else "1900〜2200" if d <= 2200 else "2300〜"
    return "〜1400" if d <= 1400 else "1500〜1800" if d <= 1800 else "1900〜"


def levels(surface, dist, course, layout, going, age, month, debut):
    s, b = JA[surface], band(surface, dist); c = PLACE.get(course, course) + ("外" if layout == "outer" else "")
    L = {"芝ダ": s, "距離": f"{s}{b}", "コース": f"{c}{s}", "初出走": "初出走" if debut else "2走目以降"}
    if going: L["馬場"] = f"{s}{going}"; L["組合せ"] = f"{c}{s}{b}・{going}"
    if age: L["年齢"] = "2歳" if age == 2 else ("3歳前半" if month <= 6 else "3歳後半") if age == 3 else f"{min(age, 6)}歳" + ("以上" if age >= 6 else "")
    return L


def load(db, runs, end):
    for p in (db, runs): pathlib.Path(p).exists() or die(f"ファイルがない: {p}")
    con = sqlite3.connect(f"file:{pathlib.Path(db).resolve()}?mode=ro", uri=True)
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name='pedigrees'").fetchone(): die("血統の表がない。keiba-data-ingestion 1.2以降で、TARGETのフルセット出力か血統のCSVを取り込む")
    P = {h: (s, d) for h, s, d in con.execute("SELECT horse_id,sire,damsire FROM pedigrees")}
    if not P: die("pedigrees が空。TARGETの成績CSVをフルセット出力で取り込む")
    A = {(k, n): a for k, n, a in con.execute("SELECT race_key,horse_no,age FROM entries")}
    first = dict(con.execute("SELECT e.horse_id,min(r.race_date) FROM entries e JOIN races r USING(race_key) WHERE e.horse_id IS NOT NULL AND entry_status='entered' GROUP BY 1"))
    out, nop = [], 0
    with open(runs, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            if r["race_date"] >= end or not r["index"] or not r["horse_id"]: continue
            if r["horse_id"] not in P: nop += 1; continue
            a = A.get((r["race_key"], int(r["horse_no"])))
            # DBの期間より前にデビューした馬を初出走と数えないよう、2〜3歳だけを対象にする
            deb = first.get(r["horse_id"]) == r["race_date"] and a in (2, 3)
            out.append(dict(h=r["horse_id"], date=r["race_date"], y=float(r["index"]), key=r["race_key"],
                            L=levels(r["surface"], int(r["distance_m"]), r["course_code"], r["layout"], GOING.get(r["going"]), a, int(r["race_date"][5:7]), deb)))
    return con, P, sorted(out, key=lambda r: (r["date"], r["key"], r["h"])), nop


def fit_model(R, P, lines, iters=10):
    if len(R) < 2000: die(f"使える走りが{len(R)}件しかない（2000件以上必要）")
    roles = (["line"] if lines else []) + ["sire", "damsire"]
    who = {h: dict(line=lines.get(s), sire=s, damsire=d) for h, (s, d) in P.items()}
    F = [(ro, di) for di in DIMS for ro in roles]
    for r in R: r["e"] = 0.0; r["g"] = 0.0
    G = {}; U = {f: {} for f in F}; mu = st.fmean(r["y"] for r in R); M = {ro: {} for ro in ("sire", "damsire")}
    byh = collections.defaultdict(list)
    for r in R: byh[r["h"]].append(r)
    grp = {}
    for ro, di in F:
        q = collections.defaultdict(lambda: collections.defaultdict(list))
        for r in R:
            w = who[r["h"]][ro]
            if w and di in r["L"]: q[(w, r["L"][di])][r["h"]].append(r)
        grp[(ro, di)] = q
    ability = {h: mu for h in byh}; vh = 60.0; ve = 60.0
    for it in range(iters):
        # 馬自身の水準。走りが少ない馬は父・母父の平均に寄せる
        raw = {h: (st.fmean(r["y"] - r["e"] - r["g"] for r in v), len(v)) for h, v in byh.items()}
        for ro in M:
            q = collections.defaultdict(list); other = "damsire" if ro == "sire" else "sire"
            for h, (m, n) in raw.items():
                if who[h][ro]: q[who[h][ro]].append(m - mu - M[other].get(who[h][other], (0,))[0])
            M[ro] = eb(q)
        pri = {h: mu + sum(M[ro].get(who[h][ro], (0,))[0] for ro in M) for h in byh}
        mu += st.fmean(raw[h][0] - pri[h] for h in raw)
        ve = sum((r["y"] - r["e"] - r["g"] - raw[r["h"]][0]) ** 2 for r in R) / max(1, len(R) - len(byh))
        vh = max(1, st.pvariance([raw[h][0] - pri[h] for h in raw]) - st.fmean(ve / n for _, n in raw.values()))
        ability = {h: (m * n / ve + pri[h] / vh) / (n / ve + 1 / vh) for h, (m, n) in raw.items()}
        for di in DIMS:   # 全体に共通する条件の差（血統と無関係）
            q = collections.defaultdict(list)
            for r in R:
                if di in r["L"]: q[r["L"][di]].append(r["y"] - ability[r["h"]] - r["e"] - r["g"] + G.get((di, r["L"][di]), 0))
            new = {(di, l): sum(v) / (len(v) + 50) for l, v in q.items()}
            for r in R:
                if di in r["L"]: k = (di, r["L"][di]); r["g"] += new[k] - G.get(k, 0)
            G.update(new)
        for f in F:
            old = U[f]
            q = {k: [(sum(max(-CLIP, min(CLIP, r["y"] - ability[r["h"]] - r["g"] - r["e"] + old.get(k, (0,))[0])) for r in v) / len(v), len(v)) for v in hs.values()] for k, hs in grp[f].items()}
            U[f] = eb2(q)
            for k, hs in grp[f].items():
                d = U[f][k][0] - old.get(k, (0,))[0]
                if d:
                    for v in hs.values():
                        for r in v: r["e"] += d
    return dict(mu=mu, vh=vh, ve=ve, M=M, U=U, G=G, roles=roles, who=who, ability=ability, runs=len(R), horses=len(byh))


def eb(q):
    """産駒の平均を、産駒の少ない血統ほど全体（0）に寄せる"""
    return {k: (m, sd, n) for k, (m, sd, n, _) in eb2({k: [(x, 3) for x in v] for k, v in q.items()}).items()}


def eb2(q):
    """経験ベイズ。血統間の本当のばらつき tau2 をデータから求め、無ければ全部0になる。"""
    S = {}
    for k, v in q.items():
        w = [1 / (RHO + (1 - RHO) / n) for _, n in v]; W = sum(w); m = sum(a * b for a, (b, _) in zip(w, v)) / W
        S[k] = (m, W, sum(a * (b - m) ** 2 for a, (b, _) in zip(w, v)), len(v), sum(n for _, n in v))
    df = sum(s[3] - 1 for s in S.values()); W = sum(s[1] for s in S.values())
    if df < 20: return {k: (0.0, 0.0, s[3], s[4]) for k, s in S.items()}
    s2 = sum(s[2] for s in S.values()) / df
    c = W - sum(s[1] ** 2 for s in S.values()) / W; g = sum(s[1] * s[0] for s in S.values()) / W
    t2 = max(0, (sum(s[1] * (s[0] - g) ** 2 for s in S.values()) - (len(S) - 1) * s2) / c) if c > 0 else 0
    return {k: (0.0, 0.0, s[3], s[4]) if t2 < 1e-3 else (s[1] * s[0] / (s[1] + s2 / t2), SDX * math.sqrt(s2 / (s[1] + s2 / t2)), s[3], s[4]) for k, s in S.items()}


def label(m, sd, n):
    if n < MINH: return "産駒不足"
    if sd <= 0: return "差なし"
    z = m / sd
    return "得意" if m >= 1 and z >= 2 else "苦手" if m <= -1 and z <= -2 else "やや得意" if m >= .5 and z >= 1.3 else "やや苦手" if m <= -.5 and z <= -1.3 else "差なし"


def total(U, ro, w, di, l):
    """「芝1900〜2200」なら、芝の効き目と距離の効き目の合計。片方だけ見ると、芝が苦手な血統を得意と読み違える"""
    x = U.get((ro, di, w, l)); s = "芝" if "芝" in l else "ダート" if "ダート" in l else None
    if not x or di in ("芝ダ", "年齢", "初出走") or not s: return x
    q = [x] + [y for y in [U.get((ro, "芝ダ", w, s))] if y]
    if di == "組合せ":
        c, g = l.split("・", 1); pl, b = c.split(s, 1); q += [y for y in (U.get((ro, "距離", w, s + b)), U.get((ro, "コース", w, pl + s)), U.get((ro, "馬場", w, s + g))) if y]
    return [sum(y[0] for y in q), math.sqrt(sum(y[1] ** 2 for y in q)), x[2], x[3]]


def attenuate(x, same): return x * 3 / (3 + same)   # 本人の実績が増えるほど血統を引っ込める


def fit(a):
    D = day(a.as_of, "--as-of").isoformat(); con, P, R, nop = load(a.db, a.runs, D); lines = {}
    if a.lines:
        with open(a.lines, encoding="utf-8-sig") as f: lines = {r["sire"].strip(): r["line"].strip() for r in csv.DictReader(f) if r["line"].strip()}
    m = fit_model(R, P, lines)
    J = dict(as_of=D, since=R[0]["date"], mu=m["mu"], vh=m["vh"], ve=m["ve"], roles=m["roles"], lines=lines, runs=m["runs"], horses=m["horses"],
             M={k: v for k, v in m["M"].items()}, U=[[ro, di, w, l, *v] for (ro, di), q in m["U"].items() for (w, l), v in q.items()], G=[[*k, v] for k, v in m["G"].items()])
    pathlib.Path(a.out).write_text(json.dumps(J, ensure_ascii=False), encoding="utf-8")
    print(f"# 血統モデル {D}（{R[0]['date']} 〜 前日まで）\n\n- {m['runs']}走 / {m['horses']}頭 / 種牡馬 {len(m['M']['sire'])} / 母父 {len(m['M']['damsire'])}（血統不明で除外 {nop}走）")
    print(f"- 馬の能力のばらつき ±{math.sqrt(m['vh']):.1f}点、1走ごとのばらつき ±{math.sqrt(m['ve']):.1f}点\n\n## 条件ごとの血統の効き目（±は血統間の標準的な差。0は「データからは差を確認できない」）\n")
    print("| 条件 | " + " | ".join({"line": "系統", "sire": "父", "damsire": "母父"}[r] for r in m["roles"]) + " |\n|" + "---|" * (len(m["roles"]) + 1))
    for di in DIMS:
        v = []
        for ro in m["roles"]:
            q = [x for x in m["U"][(ro, di)].values() if x[2] >= MINH]; v.append(f"±{math.sqrt(st.fmean(x[0] ** 2 + x[1] ** 2 for x in q)):.1f}" if q else "—")
        print(f"| {di} | " + " | ".join(v) + " |")
    if nop > len(R) * .1: print(f"\nWARN: 血統の分からない走りが {nop / (nop + len(R)):.0%} ある")


def getm(p):
    J = json.loads(pathlib.Path(p).read_text(encoding="utf-8")); J["U"] = {(r, d, w, l): v for r, d, w, l, *v in J["U"]}; return J


def matrix(a):
    J = getm(a.model); rows = []
    for (ro, di, w, l), (m, sd, n, k) in J["U"].items():
        if ro != a.role or (a.name and w != a.name) or (n < a.min_horses and not a.name): continue
        t = total(J["U"], ro, w, di, l)
        rows.append(dict(role=ro, name=w, dimension=di, level=l, total=f"{t[0]:+.1f}", sd=f"{t[1]:.1f}", own_part=f"{m:+.1f}", horses=n, runs=k, label=label(t[0], t[1], n)))
    if not rows: die("該当する血統がない（名前の表記と --role を確認）")
    rows.sort(key=lambda r: (r["name"], DIMS.index(r["dimension"]), -float(r["total"])))
    with open(a.out, "w", newline="", encoding="utf-8-sig") as f: w = csv.DictWriter(f, rows[0]); w.writeheader(); w.writerows(rows)
    print(f"{len(rows)}行: {a.out}")
    if a.name:
        print(f"\n# {a.name}（{a.role}）\n\n| 条件 | 効き目（合計） | 誤差 | うちこの条件の分 | 産駒 | 走数 | 判定 |\n|---|---|---|---|---|---|---|")
        for r in rows:
            if r["dimension"] != "組合せ" or abs(float(r["own_part"])) >= .5: print(f"| {r['level']} | {r['total']} | ±{r['sd']} | {r['own_part']} | {r['horses']} | {r['runs']} | {r['label']} |")


def score(U, roles, who, L, dims):
    m = v = 0; d = []
    for di in dims:
        if di not in L: continue
        for ro in roles:
            x = U.get((ro, di, who.get(ro), L[di]))
            if x: m += x[0]; v += x[1] ** 2; d.append((ro, di, L[di], *x))
    return m, math.sqrt(v), d


def card(a):
    J = getm(a.model); D = day(a.date, "--date").isoformat()
    if J["as_of"] > D: die(f"モデルの基準日 {J['as_of']} が対象日 {D} より後。未来の結果が入る（fit --as-of {D} で作り直す）")
    go = {}
    for x in a.going or []:
        s, _, g = x.partition("=")
        if s not in JA or g not in GIN: die(f"--going は turf=重 のように書く（良・稍重・重・不良）: {x}")
        go[s] = GIN[g]
    con, P, R, _ = load(a.db, a.runs, D); H = collections.defaultdict(list); [H[r["h"]].append(r) for r in R]; con.row_factory = sqlite3.Row; out = []
    started = {r[0] for r in con.execute("SELECT DISTINCT horse_id FROM entries e JOIN races r USING(race_key) WHERE race_date<? AND entry_status='entered'", (D,))}
    for r in con.execute("SELECT r.*,e.horse_no,e.horse_id,e.horse_name,e.age FROM races r JOIN entries e USING(race_key) WHERE race_date=? AND entry_status='entered' AND surface IN('turf','dirt') ORDER BY race_key,horse_no", (D,)):
        h = r["horse_id"]; s, d = P.get(h, (None, None)); w = dict(line=J["lines"].get(s), sire=s, damsire=d); v = H.get(h, []); g = go.get(r["surface"])
        L = levels(r["surface"], r["distance_m"], r["course_code"], r["layout"], g, r["age"], int(D[5:7]), h not in started); sc = lambda L, di: score(J["U"], J["roles"], w, L, di)
        fl, cm = [], []; row = dict(race_key=r["race_key"], horse_no=r["horse_no"], horse_id=h or "", horse_name=r["horse_name"] or "", sire=s or "", damsire=d or "")
        if not s: fl.append("血統不明")
        m, sd, det = sc(L, STATIC); past = [sc(x["L"], STATIC)[0] for x in v[-5:]]
        # 過去走の条件での値を引く。いつもと同じ条件なら0に近く、すでに指数に入っている分を二重に数えない
        shift = m - st.fmean(past) if s and past else None
        same = [x for x in v if x["L"]["距離"] == L["距離"]]; ns = sum(x["L"]["芝ダ"] == L["芝ダ"] for x in v)
        if shift is not None: shift = attenuate(shift, len(same))
        pm = sum(J["M"][ro].get(w[ro], (0,))[0] for ro in ("sire", "damsire")) if s else None
        gm = sum(x[2] for x in J["G"] if L.get(x[0]) == x[1])
        n = max((x[5] for x in det if x[0] == "sire" and x[1] == "芝ダ"), default=0)
        if s and n < MINH: fl.append(f"父の産駒不足（{n}頭）")
        if g is None: fl.append("馬場状態の指定なし")
        if v:
            if not ns: cm.append(f"{'芝' if L['芝ダ'] == 'ダート' else 'ダート'}→{L['芝ダ']}替わり")
            elif not same: cm.append(f"{L['距離']}は初めて")
            if len(same) >= 2 and len(v) > len(same) and shift is not None:
                dv = st.fmean(x["y"] for x in same) - st.fmean(x["y"] for x in v if x not in same)
                if (dv <= -5 and m >= 1) or (dv >= 5 and m <= -1): fl.append(f"血統と実績が食い違い（{L['距離']}の実績は他の条件より{dv:+.0f}点。実績を優先）")
        else: cm.append("過去走なし" if h not in started else "指数のある過去走なし")
        lab = []
        for ro in J["roles"]:
            for di in ("芝ダ", "距離", "馬場", "コース"):
                t = total(J["U"], ro, w[ro], di, L[di]) if di in L else None
                if t and label(*t[:3]) not in ("差なし", "産駒不足"): lab.append(f"{ {'sire': '父', 'damsire': '母父', 'line': '系統'}[ro] } {L[di]}: {label(*t[:3])}（{t[0]:+.1f}±{t[1]:.1f}、{t[2]}頭）")
        wet = None
        if s: q = {k: sum((J["U"].get((ro, "馬場", w[ro], L["芝ダ"] + k)) or (0,))[0] for ro in J["roles"]) for k in ("良", "重・不良")}; wet = q["重・不良"] - q["良"]
        f = lambda x: "" if x is None else f"{x:+.1f}"
        row.update(condition_score=f(m if s else None), score_sd=f"{sd:.1f}" if s else "", shift_from_past=f(shift), wet_shift=f(wet), own_runs=len(v), own_runs_same_distance=len(same),
                   prior_index="" if v or not s else f"{J['mu'] + pm + m + gm:.1f}", prior_sd="" if v or not s else f"{math.sqrt(J['vh'] + sd ** 2):.1f}",
                   use="効く" if s and (not v or not same) else "参考" if s and len(same) < 3 else "ほぼ不要" if s else "不可", labels=" / ".join(lab), comments="、".join(cm), flags="、".join(fl), as_of=v[-1]["date"] if v else "")
        out.append(row)
    if not out: die(f"{D} の平地の出馬表がない")
    with open(a.out, "w", newline="", encoding="utf-8-sig") as f: x = csv.DictWriter(f, out[0]); x.writeheader(); x.writerows(out)
    print(f"{len(out)}頭: {a.out}\n血統の使いどころ: " + "、".join(f"{k} {n}頭" for k, n in collections.Counter(r["use"] for r in out).items()) + "\nshift_from_past は指数とは別の列。検証（validate）なしに指数へ足さない。")


def validate(a):
    S = day(a.split, "--split").isoformat(); _, P, R, _ = load(a.db, a.runs, "9999"); tr = [r for r in R if r["date"] < S]; te = [r for r in R if r["date"] >= S]
    if len(te) < 500: die(f"{S} 以降の走りが{len(te)}件しかない（500件以上必要）")
    m = fit_model(tr, P, {}); U = {(ro, di, w, l): v for (ro, di), q in m["U"].items() for (w, l), v in q.items()}
    H = collections.defaultdict(list); [H[r["h"]].append(r) for r in tr]; g = lambda L: sum(m["G"].get((d, l), 0) for d, l in L.items()); Q = collections.defaultdict(list)
    for r in te:
        w = m["who"][r["h"]]; v = H.get(r["h"])
        s = score(U, m["roles"], w, r["L"], STATIC)[0]
        if v:   # card の shift_from_past と同じ計算。比べる相手は、本人の近5走の平均（走りが少なければ全体平均に寄せる）
            q = v[-5:]; s = attenuate(s - st.fmean(score(U, m["roles"], w, x["L"], STATIC)[0] for x in q), sum(x["L"]["距離"] == r["L"]["距離"] for x in v))
            base = (sum(x["y"] - g(x["L"]) for x in q) + m["mu"]) / (len(q) + 1); Q["芝ダ替わり" if all(x["L"]["芝ダ"] != r["L"]["芝ダ"] for x in v) else "距離が初めて" if all(x["L"]["距離"] != r["L"]["距離"] for x in v) else "経験のある条件"].append((r["y"] - base - g(r["L"]), s))
        else: Q["過去走なし"].append((r["y"] - m["mu"] - g(r["L"]), s + sum(m["M"][ro].get(w[ro], (0,))[0] for ro in m["M"])))
    print(f"# 血統の効き目の検証（{S} より前で学習、以降の {len(te)}走で確認）\n\n| 場面 | 走数 | 誤差 血統なし | 誤差 血統あり | 相関 | 傾き | 判定 |\n|---|---|---|---|---|---|---|"); bad = []
    for k in ("過去走なし", "芝ダ替わり", "距離が初めて", "経験のある条件"):
        v = Q.get(k, [])
        if len(v) < 200: print(f"| {k} | {len(v)} | — | — | — | — | 件数不足 |"); bad.append(k); continue
        y, s = [x[0] for x in v], [x[1] for x in v]; my, ms = st.fmean(y), st.fmean(s); vs = sum((x - ms) ** 2 for x in s)
        e0 = math.sqrt(st.fmean((x - my) ** 2 for x in y)); b = sum((p - my) * (q - ms) for p, q in zip(y, s)) / vs if vs > 1e-6 else 0
        e1 = math.sqrt(st.fmean((p - my - q + ms) ** 2 for p, q in zip(y, s))); c = b * math.sqrt(vs / len(v)) / e0; ok = c * math.sqrt(len(v)) > 2.5 and e1 < e0 and .5 <= b <= 1.8
        if not ok: bad.append(k)
        print(f"| {k} | {len(v)} | {e0:.2f} | {e1:.2f} | {c:+.3f} | {b:.2f} | {'効き目あり' if ok else '確認できない'} |")
    print(f"\n判定: {'WARN — ' + '、'.join(bad) + ' では血統の値を使わない' if bad else 'PASS'}\n傾き1.0なら値の大きさが適切。0.5未満は大げさ、0付近は無関係。")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter); s = p.add_subparsers(dest="cmd", required=True)
    q = s.add_parser("fit"); [q.add_argument(x, required=True) for x in ("--db", "--runs", "--as-of", "--out")]; q.add_argument("--lines", help="sire,line のCSV")
    q = s.add_parser("matrix"); q.add_argument("--model", required=True); q.add_argument("--out", required=True); q.add_argument("--name"); q.add_argument("--role", choices=["sire", "damsire", "line"], default="sire"); q.add_argument("--min-horses", type=int, default=MINH)
    q = s.add_parser("card"); [q.add_argument(x, required=True) for x in ("--db", "--runs", "--model", "--date", "--out")]; q.add_argument("--going", nargs="+")
    q = s.add_parser("validate"); [q.add_argument(x, required=True) for x in ("--db", "--runs", "--split")]
    a = p.parse_args(); globals()[a.cmd](a)


if __name__ == "__main__": main()
