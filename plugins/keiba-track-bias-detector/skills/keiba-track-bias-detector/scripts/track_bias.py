#!/usr/bin/env python3
"""枠と位置取りの有利不利を「いつもの値」と比べて判定する。標準ライブラリのみ。DBには書き込まない。

  judge   --db DB --date D [--course 06 --surface turf] [--events events.csv --going 06:turf=良 --variant v.csv --paths paths.csv] --out bias.md --json bias.json
          対象日の前日までの結果から、競馬場・芝ダごとに判定する
  horses  --db DB --from D --to D [--events events.csv] --out horses.csv        偏りに逆らって走った馬を抜き出す（レース後に使う）
  check   --db DB --as-of D                                                     日ごとの偏りが本当にあるか、次の日まで続くかを調べる

events.csv: date,course_code,surface,event,detail,source   event は 柵移動 / 芝張替 / 改修 / 砂入替 / 大雨 / エアレーション / 風
paths.csv（映像で確かめた直線の進路）: race_key,horse_no,lane,source   lane は 内 / 中 / 外
"""
import argparse, bisect, collections, csv, datetime as dt, json, math, pathlib, sqlite3, statistics as st, sys

PLACE = dict(zip([f"{i:02d}" for i in range(1, 11)], "札幌 函館 福島 新潟 東京 中山 中京 京都 阪神 小倉".split()))
JA = dict(turf="芝", dirt="ダート"); FAC = dict(draw=("内枠", "外枠"), pos=("前", "後ろ"))
WIN = dict(turf=1, dirt=7)      # 判定に使う直近の開催日数
Z, WEAK, MINR = 2.5, 1.5, 4     # 偏りと認める強さ / 兆し / 必要なレース数
MINN = 8                        # これより少ない頭数のレースは使わない
GAP = 14                        # 芝は、これより間が空いたら別の開催とみなす（日）
YEARS = 3                       # 日ごとの揺れと持続を測る期間
FRONT, BACK = .30, .60          # 最初のコーナーの位置（0=先頭 1=最後方）
CUT = {"turf": {"柵移動", "芝張替", "改修", "大雨"}, "dirt": {"改修", "砂入替"}}
EVENTS = {"柵移動", "芝張替", "改修", "砂入替", "大雨", "エアレーション", "風"}
RENOV = [("08", "turf", "2023-04-22"), ("08", "dirt", "2023-04-22"), ("09", "turf", "2025-03-01"), ("09", "dirt", "2025-03-01")]
GJ = dict(firm="良", good="稍重", yielding="重", soft="不良"); WET = {"良": 0, "稍重": 0, "重": 1, "不良": 1}
OUT = ("scratched", "excluded", "excluded_at_start")


def die(m): print(f"エラー: {m}", file=sys.stderr); sys.exit(2)
def day(s, w):
    try: return dt.date.fromisoformat(s).isoformat()
    except (ValueError, TypeError): die(f"{w}: 日付は YYYY-MM-DD（{s!r}）")
def ago(d, n): return (dt.date.fromisoformat(d) - dt.timedelta(n)).isoformat()
def diff(a, b): return (dt.date.fromisoformat(b) - dt.date.fromisoformat(a)).days
def rd(p):
    if not pathlib.Path(p).exists(): die(f"ファイルがない: {p}")
    with open(p, encoding="utf-8-sig", newline="") as f: return list(csv.DictReader(f))
def frame(no, n):
    """馬番と頭数から枠番を出す（枠番が取り込まれていないとき）"""
    if n <= 8: return no
    if n <= 16: s = 16 - n; return no if no <= s else s + (no - s + 1) // 2
    b = [0, 2, 4, 6, 8, 10, 12, 14 if n == 17 else 15]; return bisect.bisect_left(b, no)


def top3(O):
    """確定オッズから、3着以内に入る見込みを作る（合計3）。強い馬の好走を、枠や位置のおかげと取り違えないため"""
    if not all(O): return [3 / len(O)] * len(O)
    w = [(1 / o) ** .85 for o in O]; lo, hi = 0.0, 1e4
    for _ in range(60):
        c = (lo + hi) / 2; lo, hi = (c, hi) if sum(1 - math.exp(-c * x) for x in w) < 3 else (lo, c)
    return [1 - math.exp(-lo * x) for x in w]


class Data:
    def __init__(s, a, lo, end):
        """end より前のレースだけを読む"""
        if not pathlib.Path(a.db).exists(): die(f"DBがない: {a.db}")
        d = s.db = sqlite3.connect(f"file:{pathlib.Path(a.db).resolve()}?mode=ro", uri=True); d.row_factory = sqlite3.Row; G = collections.OrderedDict()
        for r in d.execute("""SELECT r.race_key k,race_date d,course_code c,surface s,layout l,distance_m m,kai,nichi,race_name,e.horse_no no,frame_no fr,horse_id id,horse_name nm,finish_pos fin,time_x10 t,corner1,corner2,corner3,corner4,final_win_odds_x10 o
              FROM races r JOIN entries e USING(race_key) JOIN results x USING(race_key,horse_no) WHERE x.data_state='final' AND abnormal NOT IN(?,?,?) AND surface IN('turf','dirt') AND race_date>=? AND race_date<? ORDER BY race_date,r.race_key,horse_no""", (*OUT, lo, end)): G.setdefault(r["k"], []).append(r)
        s.R = []; s.cut = collections.defaultdict(list); s.note = collections.defaultdict(list); s.small = 0
        for k, v in G.items():
            if len(v) < MINN: s.small += 1; continue
            r = v[0]; n = len(v); mx = max(h["no"] for h in v); P = top3([h["o"] and h["o"] / 10 for h in v]); line = r["c"] == "04" and r["s"] == "turf" and r["m"] == 1000
            m = r["m"] or 0; band = "直線" if line else "〜1400" if m <= 1400 else "1500〜1800" if m <= 1800 else "1900〜"; win = min((h["t"] for h in v if h["t"] and h["fin"] == 1), default=None); H = []
            C = [next((h[f"corner{i}"] for i in (1, 2, 3, 4) if h[f"corner{i}"]), None) for h in v]; pos = not line and sum(c is not None for c in C) >= n * .8
            for h, p, c in zip(v, P, C):
                f = h["fr"] or frame(h["no"], mx); H.append(dict(no=h["no"], id=h["id"] or "", nm=h["nm"] or "", fin=h["fin"], hit=int(bool(h["fin"]) and h["fin"] <= 3), p=p, fr=f, c=c, mar=round((h["t"] - win) / 10, 1) if h["t"] and win else None, draw=1 if f <= 3 else -1 if f >= 6 else 0, pos=1 - 2 * (min(c, n) - 1) / (n - 1) if pos and c else None, rel=(min(c, n) - 1) / (n - 1) if pos and c else None))
            x = dict(k=k, d=r["d"], c=r["c"], s=r["s"], kai=r["kai"], nichi=r["nichi"], n=n, name=r["race_name"] or "", m=m, line=line, cell=(r["c"], r["s"], r["l"] or "std", band), H=H, SI={})
            for g in ("draw", "pos"):
                q = [h for h in H if h[g] is not None]
                if len(q) < n * .8: continue
                w = [h["p"] * (1 - h["p"]) for h in q]; b = sum(a_ * h[g] for a_, h in zip(w, q)) / sum(w); I = sum(a_ * (h[g] - b) ** 2 for a_, h in zip(w, q)); x["SI"][g] = (sum((h["hit"] - h["p"]) * (h[g] - b) for h in q), I)
            s.R.append(x)
        for c, f, t in RENOV: s.cut[(c, f)].append((t, "改修", "既定の一覧"))
        for i, r in enumerate(rd(a.events) if a.events else [], 2):
            if r["event"] not in EVENTS: die(f"events {i}行目: event は {'・'.join(sorted(EVENTS))}")
            if not (r.get("source") or "").strip(): die(f"events {i}行目: source（出どころ）が空")
            if r["surface"] not in JA: die(f"events {i}行目: surface は turf か dirt")
            t = day(r["date"], f"events {i}行目"); key = (r["course_code"], r["surface"]); (s.cut if r["event"] in CUT[r["surface"]] else s.note)[key].append((t, r["event"], f"{r['detail']}（{r['source']}）"))
        s.G = {}
        for r in d.execute("SELECT race_date,course_code,surface,going,count(*) n FROM track_conditions WHERE status='final' AND going IS NOT NULL AND race_date<? GROUP BY 1,2,3,4 ORDER BY n", (end,)): s.G[(r[0], r[1], r[2])] = GJ[r[3]]
        s.by = collections.defaultdict(lambda: collections.defaultdict(list))
        for x in s.R: s.by[(x["c"], x["s"])][x["d"]].append(x)

    def lastcut(s, key, d, kinds=None): return max((x for x in s.cut.get(key, []) if x[0] <= d and (kinds is None or x[1] in kinds)), default=None)


def tot(R, g, line=False):
    v = [x["SI"][g] for x in R if g in x["SI"] and x["line"] == line]; return sum(a for a, _ in v), sum(b for _, b in v), len(v)


def shrink(T, par, phi):
    """T: {区分: (S, I)} を親の値に寄せる。寄せ方は、区分どうしが本当にどれだけ違うかから決める"""
    e = [((S / I - par(k)), phi / I) for k, (S, I) in T.items() if I > 0]; w = [1 / v ** 2 for _, v in e]; t2 = max(0, sum(a * (d * d - v) for a, (d, v) in zip(w, e)) / sum(w)) if len(e) >= 4 else .02
    return {k: (par(k) + (t2 / (t2 + phi / I) if t2 else 0) * (S / I - par(k)), 1 / (1 / t2 + I / phi) if t2 else 0.0) for k, (S, I) in T.items() if I > 0}


class Base:
    """いつもの値。芝ダ → 競馬場 → 競馬場×内外×距離帯 の順に寄せる"""
    def __init__(s, R, g):
        s.g = g; R = [x for x in R if g in x["SI"]]; s.f = {}; s.t = {}; s.n = collections.Counter((x["c"], x["s"]) for x in R if not x["line"])
        for f in JA: S, I, n = tot([x for x in R if x["s"] == f], g); s.f[f] = S / I if I else 0.0
        s.phi = 1.0
        for _ in range(2):
            A, B = collections.defaultdict(lambda: [0, 0]), collections.defaultdict(lambda: [0, 0])
            for x in R:
                a, b = x["SI"][g]
                if not x["line"]: A[(x["c"], x["s"])][0] += a; A[(x["c"], x["s"])][1] += b
                B[x["cell"]][0] += a; B[x["cell"]][1] += b
            s.a = shrink(A, lambda k: s.f[k[1]], s.phi); s.b = shrink({k: v for k, v in B.items() if k[3] != "直線"}, lambda k: s.a[k[:2]][0], s.phi); s.b.update({k: (v[0] / v[1], s.phi / v[1]) for k, v in B.items() if k[3] == "直線" and v[1]})
            e = [(x["SI"][g][0] - s.of(x)[0] * x["SI"][g][1]) ** 2 / x["SI"][g][1] for x in R if x["SI"][g][1]]; s.phi = max(.3, st.fmean(e)) if len(e) >= 30 else 1.0
    def of(s, x): return s.b.get(x["cell"]) or s.a.get(x["cell"][:2]) or (s.f.get(x["s"], 0.0), .02)

    def dev(s, R, line=False):
        """いつもとの差（対数オッズ）、標準誤差、今の値、いつもの値、レース数"""
        v = [(x["SI"][s.g], s.of(x)) for x in R if s.g in x["SI"] and x["line"] == line]; I = sum(a[1] for a, _ in v)
        if not v or not I: return None
        S = sum(a[0] for a, _ in v); u = sum(a[1] * b[0] for a, b in v) / I; vu = sum(a[1] * b[1] for a, b in v) / I; return dict(d=S / I - u, se=math.sqrt(s.phi / I + vu), now=S / I, usual=u, n=len(v))


def pt(b, g): return 100 * .17 * b * (2 if g == "draw" else 4 / 3)   # 複勝率の差（ポイント）。複勝率約22%の馬で、内(1〜3枠)と外(6〜8枠)、前1/3と後ろ1/3を比べた値


def persist(D, B, f):
    """日ごとの偏りの大きさ（標準偏差）と、次の開催日まで残る割合"""
    e, pair = [], []
    for (c, s), dd in D.by.items():
        if s != f: continue
        last = None
        for d in sorted(dd):
            r = B.dev(dd[d]); cur = (r["d"], r["se"] ** 2, d) if r and r["n"] >= MINR else None
            if cur:
                e.append(cur)
                if last and diff(last[2], d) <= GAP and not any(last[2] < t[0] <= d for t in D.cut.get((c, s), [])): pair.append((last, cur))
            last = cur or last
    if len(e) < 30 or len(pair) < 20: return dict(sd=None, rho=None, z=None, days=len(e))
    w = [1 / v ** 2 for _, v, _ in e]; t2 = max(0, sum(a * (d * d - v) for a, (d, v, _) in zip(w, e)) / sum(w)); q = [(a[0] * b[0], a[1] * b[1]) for a, b in pair]; z = sum(x / v for x, v in q) / math.sqrt(sum(1 / v for _, v in q)); c1 = sum(x / v for x, v in q) / sum(1 / v for _, v in q)
    return dict(sd=math.sqrt(t2), rho=min(1, max(0, c1 / t2)) if t2 and z >= 2 else 0.0, z=z, days=len(e))


def ahead(D, B, f, n, sd=None):
    """直近n開催日の偏りが次の開催日と同じ向きになる強さと、そのうち次の日に残る割合"""
    q = []; X = Y = 0.0
    for (c, s), dd in D.by.items():
        if s != f: continue
        v = sorted(dd)
        for i in range(1, len(v)):
            w = [v[i - 1]]
            for x in reversed(v[max(0, i - n):i - 1]):
                if diff(x, w[-1]) > (GAP if f == "turf" else 60): break
                w.append(x)
            if diff(w[0], v[i]) > GAP or any(w[-1] < t[0] <= v[i] for t in D.cut.get((c, s), [])): continue
            a, b = B.dev([y for x in w for y in dd[x]]), B.dev(dd[v[i]])
            if a and b and a["n"] >= MINR and b["n"] >= MINR:
                q.append((a["d"] * b["d"], (a["se"] * b["se"]) ** 2))
                if sd: x = a["d"] * sd ** 2 / (sd ** 2 + a["se"] ** 2); X += x * b["d"] / b["se"] ** 2; Y += x * x / b["se"] ** 2
    if len(q) < 20: return None, 0.0
    z = sum(x / v for x, v in q) / math.sqrt(sum(1 / v for _, v in q)); return z, min(1, max(0, X / Y)) if Y and z >= 2 else 0.0


def intraday(D, B, f, sd):
    """同じ日の先に終わったレースの偏りを足すと、後のレースの結果をよく説明できるようになるかの強さ"""
    if not sd: return None
    G = []
    for (c, s), dd in D.by.items():
        if s != f: continue
        for R in dd.values():
            P = J = g = 0.0; n = 0
            for x in R:
                if B.g not in x["SI"] or x["line"]: continue
                S, I = x["SI"][B.g]; r = S - B.of(x)[0] * I
                if n >= 3: m = P / (1 / sd ** 2 + J); g += (m * r - m * m * I / 2) / B.phi
                P += r / B.phi; J += I / B.phi; n += 1
            if n > 3: G.append(g)
    return st.fmean(G) / (st.stdev(G) / math.sqrt(len(G))) if len(G) >= 30 and st.stdev(G) else None


def window(D, key, d, going):
    """対象日の前の、比べてよい開催日を新しい順に選ぶ。使わなかった理由も返す"""
    c, f = key; why = []; days = [x for x in sorted(D.by[key], reverse=True) if x < d]; cut = D.lastcut(key, d); out = []; prev = d
    if cut:
        n = sum(x < cut[0] for x in days[:WIN[f]]); days = [x for x in days if x >= cut[0]]
        if n: why.append(f"RESET: {cut[0]} の{cut[1]}（{cut[2]}）より前は使わない")
    for x in days:
        if f == "turf" and diff(x, prev) > GAP: why.append(f"NEW_MEETING: 前の開催（{x}まで）から{diff(x, prev)}日空いたので引き継がない"); break
        g = D.G.get((x, c, f)); prev = x
        if going and g and WET[g] != WET[going]: why.append(f"WET_DIFF: {x} は{g}で、対象日の{going}と条件が違うので使わない"); continue
        out.append(x)
        if f == "dirt" and len(out) == WIN[f]: break
    return out, why


def groups(R, lab, order):
    G = collections.defaultdict(lambda: [0, 0, 0.0])
    for x in R:
        for h in x["H"]:
            k = lab(x, h)
            if k: G[k][0] += 1; G[k][1] += h["hit"]; G[k][2] += h["p"]
    return [(k, *G[k]) for k in order if G[k][0]]
def ldraw(x, h): return {1: "内（1〜3枠）", 0: "中（4・5枠）", -1: "外（6〜8枠）"}[h["draw"]]
def lpos(x, h): return None if h["rel"] is None else "前（先頭〜3割）" if h["rel"] <= FRONT else "後ろ（6割〜最後方）" if h["rel"] >= BACK else "中団"
def side(g, v): return FAC[g][0 if v > 0 else 1]


def verdict(g, r):
    if r is None or r["n"] < MINR: return "判定できない"
    z = r["d"] / r["se"]; r["z"] = z
    if abs(z) >= Z:
        turn = r["usual"] * r["now"] < 0 and abs(pt(r["usual"], g)) >= 1
        return f"偏りあり: いつもより{side(g, r['d'])}が有利" + (f"（普段の{side(g, r['usual'])}有利から逆転）" if turn else "")
    return f"弱い兆し（{side(g, r['d'])}寄り）。判断に使わない" if abs(z) >= WEAK else "いつもとの差は確認できない"


def baseline(D, d0, start):
    """いつもの値に使うレース: 直近の窓より前の1年。改修より前は使わない"""
    lo = ago(d0, 365 + 7); return [x for x in D.R if x["d"] >= lo and x["d"] < start.get((x["c"], x["s"]), d0) and not ((c := D.lastcut((x["c"], x["s"]), d0, {"改修"})) and x["d"] < c[0])]


def judge(a):
    d0 = day(a.date, "--date"); D = Data(a, ago(d0, 365 * YEARS + 10), d0)
    if not D.R: die("対象日より前の確定成績がない")
    go = {}
    for r in D.db.execute("SELECT course_code,surface,going FROM track_conditions WHERE race_date=? AND status='provisional' AND going IS NOT NULL ORDER BY observed_at", (d0,)): go[(r[0], r[1])] = GJ[r[2]]
    for s in a.going or []:
        try: k, v = s.split("="); c, f = k.split(":"); WET[v]; JA[f]; go[(c, f)] = v
        except (ValueError, KeyError): die(f"--going は 06:turf=良 の形（{s!r}）")
    T = {(r[0], r[1]): (r[2], r[3]) for r in D.db.execute("SELECT course_code,surface,kai,nichi FROM races WHERE race_date=? AND surface IN('turf','dirt') GROUP BY 1,2", (d0,))}
    if a.course and not any(k[0] == a.course for k in T): T.update({(a.course, f): (None, None) for f in JA})
    T = {k: v for k, v in T.items() if (not a.course or k[0] == a.course) and (not a.surface or k[1] == a.surface)}
    if not T: die(f"{d0} の対象レースがない（番組が無ければ --course を渡す）")
    W = {k: window(D, k, d0, go.get(k)) for k in T}; start = {k: min(w[0]) for k, w in W.items() if w[0]}; R0 = baseline(D, d0, start); B = {g: Base(R0, g) for g in FAC}; L = {g: Base(D.R, g) for g in FAC}; P = {(g, f): persist(D, L[g], f) for g in FAC for f in {k[1] for k in T}}
    for (g, f), p in P.items(): p["rho"] = ahead(D, L[g], f, WIN[f], p["sd"])[1]     # 判定と同じ日数の窓で測り直す
    paths = collections.defaultdict(dict)
    for i, r in enumerate(rd(a.paths) if a.paths else [], 2):
        if r["lane"] not in ("内", "中", "外") or not (r.get("source") or "").strip(): die(f"paths {i}行目: lane は 内/中/外、source は必須")
        paths[r["race_key"]][int(r["horse_no"])] = r["lane"]
    var = collections.defaultdict(dict)
    for r in rd(a.variant) if a.variant else []:
        if r["variant_points"] and r["race_date"] < d0: var[(r["course_code"], r["surface"])][r["race_date"]] = float(r["variant_points"])
    IN = {(g, f): intraday(D, L[g], f, p["sd"]) for (g, f), p in P.items()}
    md = [f"# トラックバイアス判定 {d0}", "", "| 場・コース | 枠 | 位置取り | 使った日 |", "|---|---|---|---|"]; body, js = [], []
    for k in sorted(T):
        c, f = k; kai, ni = T[k]; ds, why = W[k]; R = [x for x in D.R if (x["c"], x["s"]) == k and x["d"] in ds] ; use = ds[:WIN[f]]; R1 = [x for x in R if x["d"] in use]; name = PLACE.get(c, c) + JA[f]; fl = list(why); res = {}
        if not go.get(k): fl.append("GOING_UNKNOWN: 対象日の馬場状態が不明。湿った日と乾いた日を分けていない")
        if go.get(k) == "不良": fl.append("HEAVY: 不良馬場。同じ条件の過去が少なく、判定は参考")
        if f == "turf" and not any(e[1] == "柵移動" for e in D.cut.get(k, [])): fl.append("RAIL_UNKNOWN: 柵の位置（A〜Dコース）の情報がない。コース替わり直後なら、この判定は使わない")
        if ni and ni <= 2 and f == "turf": fl.append(f"OPENING: 開催{ni}日目。この開催の結果がほとんどない")
        if ni and ni >= 7 and f == "turf": fl.append(f"LATE: 開催{ni}日目。芝の傷みが進む時期")
        for e in sorted(D.note.get(k, [])):
            if ago(d0, 60) <= e[0] <= d0: fl.append(f"NOTE: {e[0]} {e[1]} {e[2]}。向きの決めつけはせず、結果の数字で見る")
        if use and f == "dirt" and diff(use[-1], d0) > 60: fl.append(f"OLD: 一番古い日が{use[-1]}で、60日より前")
        if B["draw"].n[k] < 60: fl.append(f"BASE_THIN: いつもの値の元が{B['draw'].n[k]}レースしかなく、全場の平均に寄せてある")
        v = var.get(k, {}); u = [x for x in use if x in v]; h = [y for x, y in v.items() if x >= ago(d0, 730)]
        if u and len(h) >= 20:
            m = st.fmean(v[x] for x in u); q = sum(y < m for y in h) / len(h)
            if q <= .1 or q >= .9: fl.append(f"{'FAST: 高速馬場' if q <= .1 else 'SLOW: 時計のかかる馬場'}（馬場差{m:+.0f}点、この場の{'速い' if q <= .1 else '遅い'}ほうから1割以内）")
        cu = D.db.execute("SELECT cushion_value,moisture_goal,moisture_4c FROM track_conditions WHERE race_date=? AND course_code=? AND surface=? AND (cushion_value IS NOT NULL OR moisture_goal IS NOT NULL) ORDER BY observed_at DESC LIMIT 1", (d0, c, f)).fetchone()
        hist = {}
        for x in D.db.execute("SELECT race_date,avg(cushion_value) a,avg(moisture_goal) b FROM track_conditions WHERE race_date<? AND race_date>=? AND course_code=? AND surface=? GROUP BY 1", (d0, ago(d0, 1095), c, f)): hist[x[0]] = (x[1], x[2])
        for i, nm in enumerate(("クッション値", "ゴール前の含水率")):
            z = [x[i] for x in hist.values() if x[i] is not None]
            if cu and cu[i] is not None: q = sum(y < cu[i] for y in z) / len(z) if len(z) >= 20 else None; fl.append(f"MEASURED: {nm} {cu[i]}" + (f"（この場の過去{len(z)}日の中で下から{q:.0%}）" if q is not None else "（過去の測定が20日未満で、高い低いは言えない）"))
        if cu and cu[1] and cu[2] and abs(cu[1] - cu[2]) >= 3: fl.append(f"UNEVEN: ゴール前と4コーナーの含水率が{abs(cu[1] - cu[2]):.1f}違う")
        sec = [f"## {name}" + (f"（第{kai}回{ni}日目）" if kai else ""), ""]
        for g, t, lb, od in (("draw", "枠", ldraw, ("内（1〜3枠）", "中（4・5枠）", "外（6〜8枠）")), ("pos", "位置取り", lpos, ("前（先頭〜3割）", "中団", "後ろ（6割〜最後方）"))):
            r = B[g].dev(R1); p = P[(g, f)]; vd = verdict(g, r); us = B[g].a.get(k, (B[g].f[f], 0))[0]; res[g] = dict(verdict=vd, usual_pt=round(pt(us, g), 1), races=r["n"] if r else 0)
            res[g]["today"] = dict(usual=us, cells={"|".join(q[2:]): v[0] for q, v in B[g].b.items() if q[:2] == k}, phi=B[g].phi, day_sd=p["sd"], carry=0.0, intraday=IN[(g, f)], going=go.get(k))   # 当日の結果で更新するときの出発点
            sec += [f"### {t}: {vd}", "", f"- いつもの値: {side(g, us)}が {abs(pt(us, g)):.1f}ポイント有利" + ("（差はほとんどない）" if abs(pt(us, g)) < 1 else "")]
            if r:
                sh = p["sd"] ** 2 / (p["sd"] ** 2 + r["se"] ** 2) if p["sd"] is not None else None; nx = None if sh is None else r["d"] * sh * p["rho"]; res[g].update(now_pt=round(pt(r["now"], g), 1), dev_pt=round(pt(r["d"], g), 1), strength=round(r["d"] / r["se"], 2), carry_pt=None if nx is None else round(pt(nx, g), 1), log_odds=dict(usual=r["usual"], dev=r["d"], se=r["se"], day_sd=p["sd"], rho=p["rho"])); res[g]["today"]["carry"] = nx or 0.0
                sec += [f"- 直近{len(use)}開催日・{r['n']}レース: {side(g, r['now'])}が {abs(pt(r['now'], g)):.1f}ポイント有利（いつもとの差 {side(g, r['d'])}へ {abs(pt(r['d'], g)):.1f}、強さ {r['d'] / r['se']:+.1f}）", "- 次の開催日への見込み: " + ("過去の日数が足りず出せない" if nx is None else "この種の偏りが翌日まで続く根拠は、過去データで確認できていない" if not p["rho"] else f"差のうち {side(g, nx)}へ {abs(pt(nx, g)):.1f}ポイント分だけ残ると見る")]
            q = groups([x for x in R1 if not x["line"]], lb, od)
            if q: sec += ["", "| 区分 | 頭数 | 3着以内 | 複勝率 | オッズからの見込み |", "|---|---|---|---|---|"] + [f"| {n_} | {x} | {y} | {y / x:.0%} | {z / x:.0%} |" for n_, x, y, z in q]
            if f == "turf" and len(ds) > len(use):
                y = B[g].dev(R)
                if y: sec += ["", f"参考: この条件になってからの{len(ds)}開催日・{y['n']}レースでは、いつもとの差 {side(g, y['d'])}へ {abs(pt(y['d'], g)):.1f}ポイント（強さ {y['d'] / y['se']:+.1f}）"]
            sec.append("")
        ln = [x for x in R1 if x["line"]]
        if ln or (c == "04" and f == "turf"): fl.append("STRAIGHT_1000: 新潟の芝直線1000mは別に扱う。上の表には入れていない")
        if f == "turf":
            H = [x for x in D.R if (x["c"], x["s"]) == k and x["d"] not in ds and not ((z := D.lastcut(k, d0, {"改修"})) and x["d"] < z[0])]; E, Q = B["draw"].dev([x for x in H if x["nichi"] <= 4]), B["draw"].dev([x for x in H if x["nichi"] >= 5])
            if E and Q and min(E["n"], Q["n"]) >= 30: q = Q["now"] - E["now"]; z = q / math.hypot(E["se"], Q["se"]); sec += [f"例年の開催後半（5日目以降）は、前半に比べて{side('draw', q)}へ {abs(pt(q, 'draw')):.1f}ポイント動く（強さ {z:+.1f}{'' if abs(z) >= 2 else '。はっきりしない'}）", ""]
        pr = [(x, h) for x in R1 for h in x["H"] if h["no"] in paths.get(x["k"], {})]
        if pr:
            G = collections.defaultdict(lambda: [0, 0, 0.0])
            for x, h in pr: q = G[paths[x["k"]][h["no"]]]; q[0] += 1; q[1] += h["hit"]; q[2] += h["p"]
            sec += ["### 直線で通った場所（映像の記録）", "", "| 場所 | 頭数 | 3着以内 | 複勝率 | 見込み |", "|---|---|---|---|---|"] + [f"| {q} | {G[q][0]} | {G[q][1]} | {G[q][1] / G[q][0]:.0%} | {G[q][2] / G[q][0]:.0%} |" for q in ("内", "中", "外") if G[q][0]] + ["", "内を通った馬が少なく、内が悪いのか、避けているだけなのか分からない" if G["内"][0] < max(8, .15 * len(pr)) else f"内を通った馬は{G['内'][0]}頭。見込みとの差で判断する", ""]
        else: fl.append("PATH_UNCHECKED: 枠と、実際に通った場所は別。内が悪いのか、騎手が避けているだけかは映像で確かめていない")
        sec += ["### 注意", ""] + [f"- {x}" for x in fl] + [""]; body += sec
        md.append(f"| {name} | {res['draw']['verdict']} | {res['pos']['verdict']} | {'、'.join(use) or 'なし'} |"); js.append(dict(course=c, surface=f, date=d0, days=use, draw=res["draw"], pos=res["pos"], flags=fl))
    md += ["", f"{2 * len(T)}個の判定を同時に見ている。偏りが無くても、どれかが「偏りあり」になる確率は約{1 - .9876 ** (2 * len(T)):.0%}。", ""] + body
    pathlib.Path(a.out).write_text("\n".join(md), encoding="utf-8"); a.json and pathlib.Path(a.json).write_text(json.dumps(js, ensure_ascii=False, indent=1), encoding="utf-8"); print("\n".join(md[:5 + len(T) + 2]) + f"→ {a.out}")


def horses(a):
    lo, hi = day(a.start, "--from"), day(a.end, "--to"); D = Data(a, ago(lo, 365 + 30), (dt.date.fromisoformat(hi) + dt.timedelta(1)).isoformat()); out = []; n = 0
    for k in sorted(D.by):
        for d in sorted(x for x in D.by[k] if lo <= x <= hi):
            ds, _ = window(D, k, d, D.G.get((d, *k))); ds = [d] + ds[:WIN[k[1]] - 1]; R = [x for q in ds for x in D.by[k][q]]; B = {g: Base(baseline(D, d, {k: min(ds)}), g) for g in FAC}
            for x in D.by[k][d]:
                if x["line"]: continue
                O = [y for y in R if y["k"] != x["k"]]; V = {g: B[g].dev(O) for g in FAC}; V = {g: v for g, v in V.items() if v and v["n"] >= MINR and abs(v["d"] / v["se"]) >= Z}
                for h in x["H"]:
                    n += 1; bad = [(g, v) for g, v in V.items() if (g == "draw" and h["draw"] * v["d"] < 0) or (g == "pos" and h["rel"] is not None and ((v["d"] > 0 and h["rel"] >= BACK) or (v["d"] < 0 and h["rel"] <= FRONT)))]; good = [g for g, v in V.items() if (g == "draw" and h["draw"] * v["d"] > 0) or (g == "pos" and h["rel"] is not None and ((v["d"] > 0 and h["rel"] <= FRONT) or (v["d"] < 0 and h["rel"] >= BACK)))]
                    if bad and not good and h["fin"]: out.append(dict(race_key=x["k"], race_date=d, place=PLACE.get(k[0], k[0]) + JA[k[1]], distance_m=x["m"], horse_no=h["no"], horse_id=h["id"], horse_name=h["nm"], finish_pos=h["fin"], margin="" if h["mar"] is None else h["mar"], frame=h["fr"], corner_first=h["c"] or "", against=" / ".join(f"{side(g, v['d'])}が有利な中、" + (f"{h['fr']}枠" if g == "draw" else f"最初のコーナー{h['c']}番手/{x['n']}頭") for g, v in bad), strength=" / ".join(f"{v['d'] / v['se']:+.1f}（ほか{v['n']}レース）" for _, v in bad), call="候補" if h["fin"] <= 3 or (h["mar"] is not None and h["mar"] <= 1.0) else "参考（負けが大きい）"))
    if not out: print(f"{n}頭を見て、偏りに逆らって走った馬はいない（偏りありの日がない）"); return
    with open(a.out, "w", encoding="utf-8-sig", newline="") as f: w = csv.DictWriter(f, out[0]); w.writeheader(); w.writerows(out)
    print(f"{n}頭中 {len(out)}頭（候補 {sum(r['call'] == '候補' for r in out)}頭）: {a.out}\n次走で狙えるかは、内容（指数・着差・相手）と合わせて keiba-vertical-horizontal-compare で決める")


def check(a):
    d0 = day(a.as_of, "--as-of"); D = Data(a, ago(d0, 365 * YEARS + 10), d0); print(f"# 日ごとの偏りは実在し、続くか（{d0}より前の約{YEARS}年、{len(D.R)}レース）\n\n| 芝ダ | 種類 | 開催日 | 日ごとの揺れ | 次の開催日と同じ向きか | 残る割合 | 読み方 |\n|---|---|---|---|---|---|---|")
    for g, t in (("draw", "枠"), ("pos", "位置取り")):
        B = Base(D.R, g)
        for f in JA: p = persist(D, B, f); print(f"| {JA[f]} | {t} | {p['days']} | " + ("— | — | — | 日数不足 |" if p["sd"] is None else f"±{pt(p['sd'], g):.1f}ポイント | 強さ {p['z']:+.1f} | {p['rho']:.0%} | {'続く。次の日の予想に使える' if p['rho'] else '続く根拠なし。前日の結果で翌日の予想を動かさない'} |"))
    print("\n## 何日分を見るのがよいか（直近n開催日の偏りが、次の開催日と同じ向きになる強さ）\n\n| 芝ダ | 種類 | 1日 | 2日 | 4日 | 7日 |\n|---|---|---|---|---|---|")
    for g, t in (("draw", "枠"), ("pos", "位置取り")):
        B = Base(D.R, g)
        for f in JA: print(f"| {JA[f]} | {t} | " + " | ".join("—" if z is None else f"{z:+.1f}" for z, _ in (ahead(D, B, f, n) for n in (1, 2, 4, 7))) + " |")
    print("\n2.0以上なら続く根拠がある。日数どうしの差が1程度なら、どちらが良いとも言えない。初期設定は芝1日・ダート7日。")
    print("\n## 当日の前半の結果は、同じ日の後半に効くか\n\n| 芝ダ | 枠 | 位置取り |\n|---|---|---|"); U = {g: Base(D.R, g) for g in FAC}
    for f in JA: print(f"| {JA[f]} | " + " | ".join("—" if z is None else f"{z:+.1f}" + ("（効く）" if z >= 2 else "（根拠なし）") for z in (intraday(D, U[g], f, persist(D, U[g], f)["sd"]) for g in FAC)) + " |")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter); s = p.add_subparsers(dest="cmd", required=True)
    q = s.add_parser("judge"); [q.add_argument(x, required=True) for x in ("--db", "--date", "--out")]; [q.add_argument(x) for x in ("--course", "--events", "--variant", "--paths", "--json")]; q.add_argument("--surface", choices=list(JA)); q.add_argument("--going", nargs="+")
    q = s.add_parser("horses"); [q.add_argument(x, required=True) for x in ("--db", "--out")]; q.add_argument("--from", dest="start", required=True); q.add_argument("--to", dest="end", required=True); q.add_argument("--events")
    q = s.add_parser("check"); q.add_argument("--db", required=True); q.add_argument("--as-of", required=True); q.add_argument("--events")
    a = p.parse_args(); globals()[a.cmd](a)


if __name__ == "__main__": main()
