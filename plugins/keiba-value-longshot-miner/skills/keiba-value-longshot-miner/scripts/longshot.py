#!/usr/bin/env python3
"""市場の評価と根拠のずれから穴馬の候補を出す。標準ライブラリのみ。DBには書き込まない。

  fit     --db DB --runs runs.csv --as-of D --out longshot.json [--log log.jsonl]      根拠がオッズに織り込まれていないかを過去データで確かめる
  mine    --db DB --runs runs.csv --model longshot.json --date D --out cand.csv [--race KEY --odds odds.csv --gate gate.csv
          --sheet sheet.csv --human human.csv --pedigree ped.csv --bias bias.json --paddock report.csv --memo memo.csv --log log.jsonl --tickets-out t.csv --now 日時]
  review  --db DB --log log.jsonl --model longshot.json                                根拠ごとの成績（買わなかった候補も含む）

memo.csv: race_key,horse_no,factor,sign,detail,source     factor は 調教 / 厩舎 / 不利 / 気配、sign は + か -
"""
import argparse, collections, csv, datetime as dt, json, math, pathlib, sqlite3, statistics as st, sys

JST = dt.timezone(dt.timedelta(hours=9))
LOW, HIGH, DEEP = 10.0, 100.0, 50.0     # 穴馬とみなす単勝オッズ / 超穴として外す / 単勝の対象にしない
POPULAR = 5.0
STALE = 30
P_MIN = .03
DIV = 1.15                              # 市場よりこれだけ高く見積もれたら「ずれ」と呼ぶ
AXIS = .25                              # 軸候補に必要な3着以内の見込み
NEED = 300                              # 根拠を確かめるのに必要な頭数
EV_MIN = 1.10
HARD = {"スロー", "大敗", "基準不足", "馬場差不足", "改修後1年以内", "斤量不明"}
OUT = {"scratched", "excluded", "excluded_at_start"}
# 根拠: (系統, 説明)。同じ系統の根拠は、いくつあっても1つと数える
F = dict(INDEX=("能力", "指数の順位が人気より大幅に上"), LATE=("前走の内容", "前走は4着以下だが上がり2位以内"), CLOSE=("前走の内容", "前走は6着以下だが0.6秒差以内"), BACK=("条件", "好走している条件（芝ダ・距離）に戻る"), LONE=("展開", "前に行く馬が少なく、自分は前に行ける"),
         TY_LOSS=("前走の内容", "前走は不利な条件"), TY_UP=("能力", "近走の指数が上昇"), JOCKEY=("人", "騎手の腕が上がる乗り替わり"), TRAINER=("人", "人気以上に走らせている騎手・調教師"), PEDIGREE=("条件", "血統から見て今回の条件が合う"), TRACK=("馬場", "馬場の偏りに合う枠・位置"), PADDOCK=("状態", "パドック・返し馬の買いサイン"),
         WORKOUT=("状態", "調教"), STABLE=("人", "厩舎の情報"), TROUBLE=("前走の内容", "映像で確かめた不利"), LOOK=("状態", "気配のメモ"))
MEMO = {"調教": "WORKOUT", "厩舎": "STABLE", "不利": "TROUBLE", "気配": "LOOK"}
OWN = ["INDEX", "LATE", "CLOSE", "BACK", "LONE"]


def die(m): print(f"エラー: {m}", file=sys.stderr); sys.exit(2)
def day(s, w):
    try: return dt.date.fromisoformat(s).isoformat()
    except (ValueError, TypeError): die(f"{w}: 日付は YYYY-MM-DD（{s!r}）")
def ts(s, w):
    try: t = dt.datetime.fromisoformat(str(s).strip().replace("/", "-"))
    except ValueError: die(f"{w}: 日時として読めない {s!r}")
    return t.astimezone(JST).replace(tzinfo=None) if t.tzinfo else t
def rd(p):
    if not pathlib.Path(p).exists(): die(f"ファイルがない: {p}")
    with open(p, encoding="utf-8-sig", newline="") as f: return list(csv.DictReader(f))
def rj(p): return [json.loads(l) for l in open(p, encoding="utf-8") if l.strip()] if p and pathlib.Path(p).exists() else []
def con(p):
    if not pathlib.Path(p).exists(): die(f"DBがない: {p}")
    d = sqlite3.connect(f"file:{pathlib.Path(p).resolve()}?mode=ro", uri=True); d.row_factory = sqlite3.Row; return d
def zone(m): m = m or 0; return 0 if m <= 1400 else 1 if m <= 1800 else 2


class Hist:
    """馬ごとの過去走。日付の順に足していき、対象日より前だけを見る"""
    def __init__(s, runs):
        s.H = collections.defaultdict(list); s.ix = {}
        for r in rd(runs):
            if r["index"] and r["horse_id"] and not HARD & set(r["flags"].split("・")): s.ix[(r["race_key"], int(r["horse_no"]))] = float(r["index"])
    def add(s, R):
        """R: 終わった1レースの全頭"""
        v = [r for r in R if r["ab"] not in OUT]; n = len(v); win = min((r["t"] for r in v if r["t"] and r["fin"] == 1), default=None); l3 = sorted(r["l3"] for r in v if r["l3"])
        for r in v:
            c = next((r[f"corner{i}"] for i in (1, 2, 3, 4) if r[f"corner{i}"]), None)
            if r["h"]: s.H[r["h"]].append(dict(k=r["k"], d=r["d"], s=r["s"], z=zone(r["m"]), fin=r["fin"], n=n, mar=(r["t"] - win) / 10 if r["t"] and win else None, l3r=1 + sum(x < r["l3"] for x in l3) if r["l3"] and len(l3) >= n * .8 else None, pos=min(1, (c - 1) / (n - 1)) if c and n > 1 else None, ix=s.ix.get((r["k"], r["no"]))))
    def look(s, V):
        """V: 出走馬。馬ごとの (指数, 前半の位置, 自前の根拠)"""
        out = []
        for r in V:
            v = s.H.get(r["h"], []); q = [x["ix"] for x in v if x["ix"] is not None and x["s"] == r["s"]][-5:]; p = [x["pos"] for x in v if x["pos"] is not None][-5:]; e = {}; L = v[-1] if v else None
            if L and L["fin"] and L["n"] >= 8:
                if L["fin"] >= 4 and L["l3r"] and L["l3r"] <= 2: e["LATE"] = f"前走{L['fin']}着、上がり{L['l3r']}位"
                if L["fin"] >= 6 and L["mar"] is not None and L["mar"] <= .6: e["CLOSE"] = f"前走{L['fin']}着だが{L['mar']:.1f}秒差"
            if L:
                me = (r["s"], zone(r["m"])); a = [x for x in v if (x["s"], x["z"]) == me and x["fin"]]; g = sum(x["fin"] <= 3 for x in a)
                if (L["s"], L["z"]) != me and len(a) >= 2 and g / len(a) >= .5: e["BACK"] = f"同じ条件で{len(a)}走{g}回3着以内、前走は別の条件"
            out.append([st.fmean(sorted(q)[-3:]) - (2 * (r["cw"] / 10 - 55) if r["cw"] else 0) if q else None, st.median(p) if len(p) >= 2 else None, e])
        kn = [x[1] for x in out if x[1] is not None]
        if len(kn) >= .7 * len(out) and sum(p <= .3 for p in kn) <= 2:
            for x in out:
                if x[1] is not None and x[1] <= .2: x[2]["LONE"] = f"近走の位置は前から{x[1]:.0%}、同型は{sum(p <= .3 for p in kn) - 1}頭"
        return out


def design(O, S):
    """市場の支持率と根拠を、モデルに入れる形にする"""
    s = sum(1 / o for o in O); k = [x for x, *_ in S if x is not None]; m = st.fmean(k) if k else 0; pop = [1 + sum(q < o for q in O) for o in O]; rk = [None if x is None else 1 + sum(y > x for y in k) for x, *_ in S]; R = []
    for i, (o, (x, p, e)) in enumerate(zip(O, S)):
        e = dict(e)
        if rk[i] and len(k) >= .7 * len(O) and pop[i] - rk[i] >= 4 and rk[i] <= 5: e["INDEX"] = f"指数{rk[i]}位、{pop[i]}番人気"
        R.append(dict(mk=math.log(1 / o / s), ix=0.0 if x is None else (x - m) / 10, noix=float(x is None), e=e, pop=pop[i], rk=rk[i]))
    return R


def prob(X, w):
    u = [sum(a * b for a, b in zip(x, w)) for x in X]; m = max(u); e = [math.exp(v - m) for v in u]; s = sum(e); return [v / s for v in e]


def solve(A, b=None):
    n = len(A); M = [r[:] + [float(i == j) for j in range(n)] for i, r in enumerate(A)]
    for i in range(n):
        p = max(range(i, n), key=lambda j: abs(M[j][i])); M[i], M[p] = M[p], M[i]; d = M[i][i]; M[i] = [x / d for x in M[i]]
        for j in range(n):
            if j != i and M[j][i]: f = M[j][i]; M[j] = [x - f * y for x, y in zip(M[j], M[i])]
    return [r[n:] for r in M]


def learn(S, n, use=None):
    """条件付きロジット。根拠の重みは 0 に寄せる（標準偏差0.3の事前分布）。戻り値は重みと標準誤差"""
    use = use or list(range(n)); w = [1.0] + [0.0] * (n - 1); m = len(use)
    for _ in range(15):
        g = [-w[k] / .09 if k >= 3 else 0.0 for k in use]; H = [[(1 / .09 if use[i] >= 3 else 1e-3) * (i == j) for j in range(m)] for i in range(m)]
        for X, i in S:
            p = prob(X, w); act = [a for a, k in enumerate(use) if any(x[k] for x in X)]; mu = {a: sum(q * x[use[a]] for q, x in zip(p, X)) for a in act}
            for a in act:
                g[a] += X[i][use[a]] - mu[a]
                for b in act:
                    if b <= a: h = sum(q * x[use[a]] * x[use[b]] for q, x in zip(p, X)) - mu[a] * mu[b]; H[a][b] += h; H[b][a] += h * (a != b)
        V = solve(H); dl = [sum(V[a][b] * g[b] for b in range(m)) for a in range(m)]
        for a, k in enumerate(use): w[k] += dl[a]
        if max(map(abs, dl)) < 1e-6: break
    se = [0.0] * n
    for a, k in enumerate(use): se[k] = math.sqrt(V[a][a])
    return w, se


SQL = """SELECT r.race_key k,race_date d,course_code c,surface s,distance_m m,class_code cl,post_time pt,e.horse_no no,frame_no fr,horse_id h,horse_name nm,carried_weight_x10 cw,entry_status es,x.finish_pos fin,x.abnormal ab,x.time_x10 t,x.last3f_x10 l3,x.corner1,x.corner2,x.corner3,x.corner4,x.final_win_odds_x10 o
  FROM races r JOIN entries e USING(race_key) JOIN results x USING(race_key,horse_no) WHERE x.data_state='final' AND surface IN('turf','dirt') AND race_date<? ORDER BY race_date,r.race_key,e.horse_no"""


def races(db, end):
    G = collections.OrderedDict()
    for r in db.execute(SQL, (end,)): G.setdefault(r["k"], []).append(r)
    return G


def fit(a):
    D = day(a.as_of, "--as-of"); db = con(a.db); H = Hist(a.runs); ext = collections.defaultdict(lambda: collections.defaultdict(dict)); S = []; pend = []; cd = None
    for r in rj(a.log):
        for q in r["factors"]: ext[r["race_key"]][r["horse_no"]].update({q: 1} if q not in OWN else {})
    names = OWN + sorted({q for v in ext.values() for x in v.values() for q in x}); cnt = collections.Counter(); n0 = 0
    for k, R in races(db, D).items():
        if R[0]["d"] != cd: [H.add(x) for x in pend]; pend = []; cd = R[0]["d"]
        pend.append(R); V = [r for r in R if r["ab"] not in OUT]; w = [i for i, r in enumerate(V) if r["fin"] == 1]
        if len(V) < 8 or len(w) != 1 or not all(r["o"] for r in V): continue
        n0 += 1; P = H.look(V)
        if sum(x[0] is not None for x in P) < .7 * len(V): continue
        O = [r["o"] / 10 for r in V]; X = []
        for r, z in zip(V, design(O, P)):
            e = {**z["e"], **ext[k][r["no"]]}; X.append([z["mk"], z["ix"], z["noix"]] + [float(q in e) for q in names]); [cnt.update([q]) for q in e]
        S.append((R[0]["d"], X, w[0], O))
    if len(S) < 1500: die(f"使えるレースが{len(S)}件（{n0}件中）しかない。1500件以上必要（全頭の確定オッズと、7割以上の馬の指数）")
    n = 3 + len(names); T = [(X, i) for _, X, i, _ in S]; W, E = learn(T, n); cut = S[int(len(S) * .6)][0]; tr = [(X, i) for d, X, i, _ in S if d < cut]; te = [s for s in S if s[0] >= cut]; W1, _ = learn(tr, n); W2, _ = learn([(X, i) for _, X, i, _ in te], n); mkt, _ = learn(T, n, [0])
    fac = {}; m = len(names)
    for j, q in enumerate(names, 3):
        z = W[j] / E[j] if E[j] else 0; pv = .5 * math.erfc(z / math.sqrt(2)); ok = cnt[q] >= NEED and pv * m < .05 and W1[j] > 0 and W2[j] > 0
        fac[q] = dict(w=W[j] if ok else 0.0, est=W[j], se=E[j], z=z, n=cnt[q], ok=ok)
    zi = W[1] / E[1]; ok_ix = zi >= 3 and W1[1] > 0 and W2[1] > 0; keep = [0, 1, 2] if ok_ix else [0]; use = keep + [j for j, q in enumerate(names, 3) if fac[q]["ok"]]; Wf, _ = learn(T, n, use); Wt, _ = learn(tr, n, use); [fac[q].update(w=Wf[j]) for j, q in enumerate(names, 3) if fac[q]["ok"]]
    b = [0, 0, 0.0]; B = collections.defaultdict(lambda: [0, 0.0]); bd = collections.defaultdict(lambda: [0, 0, 0.0, 0.0])
    for d, X, i, O in S:
        for t, (o, q) in enumerate(zip(O, prob(X, mkt))): x = bd["100倍以上" if o >= 100 else "50〜100倍" if o >= 50 else "20〜50倍" if o >= 20 else "10〜20倍" if o >= 10 else "5〜10倍" if o >= 5 else "5倍未満"]; x[0] += 1; x[1] += t == i; x[2] += o * (t == i); x[3] += q
    for d, X, i, O in te:
        for t, (o, p) in enumerate(zip(O, prob(X, Wt))):
            if LOW <= o < DEEP and p >= P_MIN and p * o >= EV_MIN: b[0] += 1; b[1] += t == i; b[2] += o * (t == i); B[d][0] += 1; B[d][1] += o * (t == i)
    import random
    v = list(B.values()); lo = None
    if b[0] >= 100 and len(v) >= 20: R = random.Random(1); lo = sorted((lambda c: sum(x[1] for x in c) / sum(x[0] for x in c))(R.choices(v, k=len(v))) for _ in range(4000))[200]
    proof = bool(lo and lo > 1 and b[0] >= 500 and b[1] >= 50 and len(v) >= 50)
    pathlib.Path(a.out).write_text(json.dumps(dict(as_of=D, base=[Wf[0], Wf[1], Wf[2]], market=mkt[0], index_ok=ok_ix, factors=fac, proof=proof, test=dict(bets=b[0], hits=b[1], roi=b[2] / b[0] if b[0] else None, lo=lo)), ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"# 根拠の検証（{D}より前の{len(S)}レース）\n\n## 単勝オッズ帯ごとの回収率（全部買った場合）\n\n| オッズ帯 | 頭数 | 勝ち | 回収率 |\n|---|---|---|---|"); [print(f"| {q} | {bd[q][0]} | {bd[q][1]} | {bd[q][2] / bd[q][0]:.0%} |") for q in ("5倍未満", "5〜10倍", "10〜20倍", "20〜50倍", "50〜100倍", "100倍以上") if bd[q][0]]
    print(f"\n## 根拠は、オッズに織り込まれていないか\n\n指数そのもの: 10点の差で勝ちやすさ {math.exp(W[1]):.2f}倍（強さ {zi:+.1f}）→ {'使う' if ok_ix else 'オッズに織り込み済み。使わない'}\n\n| 根拠 | 系統 | 頭数 | オッズの割に勝つ倍率 | 強さ | 判定 |\n|---|---|---|---|---|---|")
    for q in names: x = fac[q]; print(f"| {F[q][1]} | {F[q][0]} | {x['n']} | {math.exp(x['est']):.2f}倍 | {x['z']:+.1f} | {'確認' if x['ok'] or (q == 'INDEX' and ok_ix) else '頭数不足' if x['n'] < NEED else '織り込み済み・根拠なし'} |")
    print(f"\n## 穴馬（{LOW:.0f}〜{DEEP:.0f}倍）で期待値{EV_MIN:.2f}以上と見積もった馬の単勝（後ろ4割の期間）\n\n{b[0]}点 / 的中{b[1]} / 回収率 " + (f"{b[2] / b[0]:.0%}" if b[0] else "—") + (f"（95%下限 {lo:.0%}）" if lo else "") + f"\n\n**期待値を名乗れるか: {'はい' if proof else 'いいえ。見積もりは参考にとどめ、期待値1.0超えとは言わない'}**")


def mine(a):
    D = day(a.date, "--date"); M = json.loads(pathlib.Path(a.model).read_text(encoding="utf-8")) if pathlib.Path(a.model).exists() else die(f"モデルがない: {a.model}")
    if M["as_of"] > D: die(f"モデルの基準日 {M['as_of']} が対象日 {D} より後。未来の結果が入る")
    db = con(a.db); H = Hist(a.runs); [H.add(R) for R in races(db, D).values()]; now = ts(a.now, "--now") if a.now else dt.datetime.now(JST).replace(tzinfo=None); G = collections.defaultdict(list); od = {}
    for r in db.execute("SELECT r.race_key k,course_code c,surface s,distance_m m,race_name rn,post_time pt,e.horse_no no,frame_no fr,horse_id h,horse_name nm,carried_weight_x10 cw FROM races r JOIN entries e USING(race_key) WHERE race_date=? AND entry_status='entered' AND surface IN('turf','dirt') ORDER BY race_key,horse_no", (D,)):
        if not a.race or r["k"] == a.race: G[r["k"]].append(r)
    if not G: die(f"{D} の対象レースがない")
    for k, n, o, t in db.execute("SELECT race_key,CAST(combination AS INTEGER),odds_x10,observed_at FROM v_prerace_odds WHERE bet_type='win' AND substr(post_at,1,10)=? ORDER BY observed_at", (D,)):
        if ts(t, "odds") <= now: od[(k, n)] = (o / 10, ts(t, "odds"))
    for i, r in enumerate(rd(a.odds) if a.odds else [], 2):
        if r["odds"].strip(): od[(r["race_key"], int(r["horse_no"]))] = (float(r["odds"]), ts(r["observed_at"], f"odds {i}行目") if (r.get("observed_at") or "").strip() else None)
    key = lambda r: (r["race_key"], int(r["horse_no"])); P, Q = collections.defaultdict(dict), collections.defaultdict(list); seen = collections.defaultdict(set)   # プラスの根拠、不安、見た系統
    for r in rd(a.sheet) if a.sheet else []:
        k = key(r); t = r["last_tags"].split("|"); seen[k].add("前走の内容")
        if "NEXT_PLUS" in t or "LOSS_DISADVANTAGE" in t: P[k]["TY_LOSS"] = r["evidence"]
        if "CONTENT_UP" in t: P[k]["TY_UP"] = "近走で指数が自分の平均を上回った"
        if "NEXT_DOUBT" in t: Q[k].append("前走は恩恵があり、内容の上積みなし")
        elif "BIAS_BENEFIT" in t: Q[k].append("前走は有利な条件")
        if "CONTENT_DOWN" in t: Q[k].append("前走の内容が低下")
    for r in rd(a.human) if a.human else []:
        k = key(r); t = r["change_tags"].split("|"); seen[k].add("人")
        if "UPGRADE" in t: P[k]["JOCKEY"] = f"騎手の腕の差 {r['skill_change']}点"
        if "DOWNGRADE" in t: Q[k].append(f"騎手の腕が下がる（{r['skill_change']}点）")
        for w, lb in (("jockey", "騎手"), ("trainer", "調教師")):
            try: v = float(r[w + "_market"])
            except ValueError: continue
            if r[w + "_verdict"] not in ("差なし", "分母不足", "全体と同じ") and r[w + "_sample"] != "FAIL": (P[k].update(TRAINER=f"{lb}の市場比{v:.2f}") if v > 1 else Q[k].append(f"{lb}は人気ほど走っていない（市場比{v:.2f}）"))
    for r in rd(a.pedigree) if a.pedigree else []:
        k = key(r); s = r["shift_from_past"] or ""
        if r["use"] == "効く": seen[k].add("条件")
        if r["use"] == "効く" and s and float(s) >= 2: P[k]["PEDIGREE"] = f"今回の条件で{s}点"
        if r["use"] == "効く" and s and float(s) <= -2: Q[k].append(f"血統は今回の条件に合わない（{s}点）")
    for r in rd(a.paddock) if a.paddock else []:
        k = key(r); seen[k].add("状態")
        if r["signal"].startswith("買い"): P[k]["PADDOCK"] = r["reasons"] or "買いサイン"
        if r["signal"].startswith("消し"): Q[k].append(f"パドック: {r['reasons'] or '消しサイン'}")
    for i, r in enumerate(rd(a.memo) if a.memo else [], 2):
        if r["factor"] not in MEMO or r["sign"] not in "+-" or not r["sign"] or not r["source"].strip() or not r["detail"].strip(): die(f"memo {i}行目: factor は {'/'.join(MEMO)}、sign は + か -、detail と source は必須")
        k = key(r); f = MEMO[r["factor"]]; seen[k].add(F[f][0]); (P[k].update({f: f"{r['detail']}（{r['source']}）"}) if r["sign"] == "+" else Q[k].append(f"{r['factor']}: {r['detail']}（{r['source']}）"))
    BJ = {(x["course"], x["surface"]): x for x in (json.loads(pathlib.Path(a.bias).read_text(encoding="utf-8")) if a.bias else []) if x["date"] == D}; GA = {r["race_key"]: r["verdict"] for r in rd(a.gate)} if a.gate else {}; out, bad, lg, TK, md = [], [], [], [], []
    for k, V in G.items():
        r0 = V[0]; post = ts(f"{D}T{r0['pt']}", "発走時刻") if r0["pt"] else None; O = [od.get((k, r["no"]), (None, None)) for r in V]
        if post and now >= post: md.append(f"- {k}: 発走時刻を過ぎているので出さない"); continue
        if len(V) < 8 or not all(o for o, _ in O): md.append(f"- {k}: " + ("7頭以下で対象外" if len(V) < 8 else "全頭のオッズがそろっていない")); continue
        if any(t and post and t >= post for _, t in O): die(f"{k}: 発走時刻以降のオッズが渡された")
        L = H.look(V); Z = design([o for o, _ in O], L); B = BJ.get((r0["c"], r0["s"])); fac = M["factors"]
        if sum(z["rk"] is None for z in Z) > .3 * len(V): md.append(f"- {k}: 指数の無い馬が3割を超え、比べられない"); continue
        if B:
            for r, l in zip(V, L):
                seen[(k, r["no"])].add("馬場")
                for g, x in (("draw", None if not r["fr"] else 1 if r["fr"] <= 3 else -1 if r["fr"] >= 6 else 0), ("pos", None if l[1] is None else 1 if l[1] <= .3 else -1 if l[1] >= .6 else 0)):
                    d = B[g].get("dev_pt")
                    if x and d and B[g]["verdict"].startswith("偏りあり"): (P[(k, r["no"])].update(TRACK=B[g]["verdict"]) if x * d > 0 else Q[(k, r["no"])].append("馬場の偏りと逆の" + ("枠" if g == "draw" else "位置取り")))
        X = []
        for r, z in zip(V, Z): z["e"] = {**z["e"], **P[(k, r["no"])]}; X.append([z["mk"], z["ix"], z["noix"]] + [float(q in z["e"]) for q in fac])
        w = M["base"] + [fac[q]["w"] for q in fac]; p = prob(X, w); m = prob([[x[0]] for x in X], [M["market"]]); lo, hi = 0.0, 1e4
        for _ in range(60): c = (lo + hi) / 2; lo, hi = (c, hi) if sum(1 - math.exp(-c * y ** .85) for y in p) < 3 else (lo, c)
        stale = [t for _, t in O if t is None or (post or now) - t > dt.timedelta(minutes=STALE) and now - t > dt.timedelta(minutes=STALE)]; C = []
        for r, z, (o, t), pp, mm in zip(V, Z, O, p, m):
            kk = (k, r["no"]); E = z["e"]; fam = sorted({F[q][0] for q in E}); ok = [q for q in E if fac.get(q, {}).get("ok") or (q == "INDEX" and M["index_ok"])]; dv = pp / mm; p3 = 1 - math.exp(-lo * pp ** .85); neg = Q[kk]; fl = []
            if E: lg.append(dict(type="cand", at=now.isoformat(timespec="seconds"), race_key=k, horse_no=r["no"], odds=o, factors=sorted(E), divergence=round(dv, 3), p=round(pp, 5), role=None))
            if o < POPULAR and (dv <= .9 or len(neg) >= 2): bad.append(dict(race_key=k, no=r["no"], nm=r["nm"] or "", o=o, dv=dv, why=neg + ([f"指数{z['rk']}位、{z['pop']}番人気"] if z["rk"] and z["rk"] - z["pop"] >= 3 else [])))
            if o < LOW or not E: continue
            role = "—"
            if o >= HIGH: fl.append("TOO_DEEP: 100倍以上。根拠があっても候補にしない")
            elif len(fam) < 2: fl.append("SINGLE_FAMILY: 根拠が1系統だけ")
            elif len(neg) >= len(fam): fl.append("CONTRADICTED: 不安材料が根拠と同じかそれ以上")
            else:
                role = "HIMO"
                if ok and dv >= DIV and pp >= P_MIN and o < DEEP and not stale:
                    role = "WIN_SHOT"
                    if p3 >= AXIS and "能力" in fam and not neg: role = "AXIS_CANDIDATE"
            if role != "—":
                if not ok: fl.append("UNVERIFIED: オッズに織り込まれていないと確かめた根拠がない")
                elif dv < DIV: fl.append("PRICED_IN: 根拠はあるが、市場の評価との差が小さい")
                if role != "HIMO" and not M["proof"]: fl.append("NO_EDGE_PROOF: 控除率に勝てる根拠は過去データで確認できていない")
                if "状態" not in seen[kk]: fl.append("NO_CONDITION: 調教・気配を見ていない")
                if not B: fl.append("NO_TRACK: 馬場の偏りを確かめていない")
                if "前走の内容" in fam and not ({"TROUBLE"} & set(E)): fl.append("NO_VIDEO: 前走の不利は映像で確かめていない")
                if stale: fl.append(f"STALE_ODDS: オッズが{STALE}分より古いか時刻不明。判定は仮")
                if GA.get(k) not in (None, "PLAY"): fl.append(f"GATE_{GA[k]}: 勝負レースではない")
                C.append(dict(no=r["no"], o=o, role=role))
            if E and lg and lg[-1]["horse_no"] == r["no"]: lg[-1]["role"] = role
            out.append(dict(race_key=k, horse_no=r["no"], horse_name=r["nm"] or "", odds=o, popularity=z["pop"], role=role, families=len(fam), verified=len(ok), divergence=f"{dv:.2f}", est_win=f"{pp:.1%}", est_top3=f"{p3:.0%}", est_ev=f"{pp * o:.2f}" if M["proof"] else "", evidence=" / ".join(f"[{F[q][0]}{'・確認' if q in ok else ''}] {F[q][1]}: {v}" for q, v in E.items()), concerns=" / ".join(neg), flags=" / ".join(fl)))
        ax = [r["no"] for r, (o, _) in zip(V, O) if o < LOW and not any(b["race_key"] == k and b["no"] == r["no"] for b in bad)]; ax = sorted(ax, key=lambda n: od[(k, n)][0])[:2]
        for c in C:
            c["no"] = int(c["no"])
            if c["role"] in ("WIN_SHOT", "AXIS_CANDIDATE"): TK.append([k, "単勝", c["no"], c["o"], (od[(k, c["no"])][1] or now).isoformat(timespec="minutes") if od[(k, c["no"])][1] else ""])
            for n in ax: TK.append([k, "ワイド", "-".join(map(str, sorted((n, c["no"])))), "", ""])
    out.sort(key=lambda r: (["AXIS_CANDIDATE", "WIN_SHOT", "HIMO", "—"].index(r["role"]), -r["verified"], -float(r["divergence"]))); n = collections.Counter(r["role"] for r in out)
    print(f"# 穴馬の候補 {D}（{now:%H:%M}時点）\n\n期待値を名乗れるか: {'はい（過去データで確認済み）' if M['proof'] else 'いいえ。est_ev は出さない'} / 確認済みの根拠: {'、'.join(F[q][1] for q, x in M['factors'].items() if x['ok']) or 'なし'}{'、指数' if M['index_ok'] else ''}\n軸候補 {n['AXIS_CANDIDATE']} / 単勝の妙味 {n['WIN_SHOT']} / ヒモ {n['HIMO']} / 候補にしない {n['—']}\n")
    for r in [r for r in out if r["role"] != "—"][:15]: print(f"**{r['race_key']} {r['horse_no']} {r['horse_name']}** {r['odds']}倍（{r['popularity']}番人気）— {r['role']}、根拠{r['families']}系統（確認済み{r['verified']}）、市場との差 {r['divergence']}倍、勝率の見積もり{r['est_win']}\n- 根拠: {r['evidence']}\n" + (f"- 不安: {r['concerns']}\n" if r["concerns"] else "") + (f"- 注意: {r['flags']}\n" if r["flags"] else ""))
    if not any(r["role"] != "—" for r in out): print("候補なし。無理に探さない。\n")
    if bad: print("## 売れすぎの疑いがある人気馬\n"); [print(f"- {b['race_key']} {b['no']} {b['nm']} {b['o']}倍: 市場との差 {b['dv']:.2f}倍" + (f"。{'、'.join(b['why'])}" if b["why"] else "")) for b in bad]
    if md: print("\n## 対象にしなかったレース\n"); [print(x) for x in md]
    H0 = "race_key horse_no horse_name odds popularity role families verified divergence est_win est_top3 est_ev evidence concerns flags".split()
    with open(a.out, "w", encoding="utf-8-sig", newline="") as f: w = csv.DictWriter(f, H0); w.writeheader(); w.writerows(out)
    if a.tickets_out:
        with open(a.tickets_out, "w", encoding="utf-8-sig", newline="") as f: w = csv.writer(f); w.writerow("race_key bet_type combination odds observed_at".split()); w.writerows(TK)
    if a.log:
        with open(a.log, "a", encoding="utf-8") as f: f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in lg)


def review(a):
    M = json.loads(pathlib.Path(a.model).read_text(encoding="utf-8")); db = con(a.db); L = {(r["race_key"], r["horse_no"]): r for r in rj(a.log)}
    if not L: die(f"記録がない: {a.log}")
    R = collections.defaultdict(dict); S = collections.defaultdict(list); late = wait = 0
    for r in db.execute("SELECT race_key k,race_date d,post_time pt,horse_no no,finish_pos fin,final_win_odds_x10 o FROM races JOIN results USING(race_key) WHERE data_state='final' AND abnormal NOT IN('scratched','excluded','excluded_at_start')"): R[r["k"]][r["no"]] = r
    for (k, n), r in L.items():
        x = R.get(k, {}).get(n)
        if not x or not x["o"]: wait += 1; continue
        if x["pt"] and r["at"][:16] >= f"{x['d']}T{x['pt']}": late += 1; continue
        O = [y["o"] / 10 for y in R[k].values() if y["o"]]; s = sum((1 / o) ** M["market"] for o in O); e = (10 / x["o"]) ** M["market"] / s; v = (x["d"], e, x["fin"] == 1, x["o"] / 10 * (x["fin"] == 1)); S[("役割", r["role"] or "人気馬など")].append(v); [S[("根拠", F[q][1])].append(v) for q in r["factors"]]
    print(f"# 候補の振り返り\n\n{len(L)}頭（結果待ち {wait}、発走後の記録で除外 {late}）\n\n| 区分 | 頭数 | 勝ち | オッズからの見込み | 見込みとの比 | 単勝回収率 | 分母 |\n|---|---|---|---|---|---|---|")
    for (a_, b_), v in sorted(S.items()): h = sum(x[2] for x in v); e = sum(x[1] for x in v); d = len({x[0] for x in v}); print(f"| {a_}: {b_} | {len(v)} | {h} | {e:.1f} | {h / e:.2f} | {st.fmean(x[3] for x in v):.0%} | {'FAIL' if len(v) < 100 or h < 20 or d < 20 else 'WARN' if len(v) < 500 or h < 50 or d < 50 else 'PASS'} |")
    print("\n分母がFAILの行は、比が何倍でも判断に使わない。根拠を確認済みにするかは、fit に --log を渡して決める。")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter); s = p.add_subparsers(dest="cmd", required=True)
    q = s.add_parser("fit"); [q.add_argument(x, required=True) for x in ("--db", "--runs", "--as-of", "--out")]; q.add_argument("--log")
    q = s.add_parser("mine"); [q.add_argument(x, required=True) for x in ("--db", "--runs", "--model", "--date", "--out")]; [q.add_argument(x) for x in ("--race", "--odds", "--gate", "--sheet", "--human", "--pedigree", "--bias", "--paddock", "--memo", "--log", "--tickets-out", "--now")]
    q = s.add_parser("review"); [q.add_argument(x, required=True) for x in ("--db", "--log", "--model")]
    a = p.parse_args(); globals()[a.cmd](a)


if __name__ == "__main__": main()
