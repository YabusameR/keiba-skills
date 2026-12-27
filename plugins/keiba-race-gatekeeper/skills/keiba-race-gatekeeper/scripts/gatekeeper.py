#!/usr/bin/env python3
"""勝負レースと見送りレースの仕分け。標準ライブラリのみ。DBには書き込まない。

  fit     --db DB --runs runs.csv --as-of D --out gate.json       市場と指数を組み合わせた勝率を作り、控除率に勝てるかを確かめる
  gate    --db DB --runs runs.csv --model gate.json --date D --out gate.csv [--odds odds.csv] [--flags flags.csv] [--log log.jsonl]
  review  --db DB --log log.jsonl                                  判定の記録と結果を突き合わせる

runs.csv は keiba-speed-index-calc の runs の出力。オッズは発走前のもの（DBの odds_snapshots か --odds）。
"""
import argparse, collections, csv, datetime as dt, hashlib, json, math, pathlib, random, sqlite3, statistics as st, sys

EV_MIN = 1.10      # 期待値の下限。1.00ではなく余裕を取る（勝率の見積もりには誤差があるため）
EV_A = 1.25
P_MIN = .03        # これ未満の勝率は誤差が大きく、期待値を信用しない
SMALL = 7          # 少頭数
FLAT = 5           # 指数1位と5位の差がこの点以内なら混戦
UNK = .30          # 指数の無い馬の支持率の合計がこれ以上なら情報不足
NOISE = 9.0        # 実質的な有力馬の数（勝率の散らばりから計算）
STALE = 30         # オッズの古さ（分）
HARD = {"スロー", "大敗", "基準不足", "馬場差不足", "改修後1年以内", "斤量不明"}
NEW = {"15", "701"}
JA = dict(JUMP="障害戦（指数の対象外）", NEWCOMER="新馬戦（過去走がない）", SMALL_FIELD="少頭数", DATA_THIN="指数の無い有力馬が多い", NO_EDGE_PROOF="市場に勝てる根拠が過去データで確認できていない", NO_ODDS="発走前オッズがない",
          ODDS_INCOMPLETE="オッズの無い馬がいる", STALE_ODDS="オッズが古い・時刻不明", NO_VALUE="期待値の基準を超える馬がいない", LOW_EV_FAVORITE="堅い1番人気に妙味がなく、ほかにも候補がない", FLAT_SPREAD="上位の指数が接近", HIGH_NOISE="有力馬が多く絞れない", LONGSHOT_ONLY="候補が勝率3%未満の馬だけ", DAILY_CAP="1日の上限を超えた分", LOCKED_PASS="一度見送りと決めたレース")
STRUCT = {"JUMP", "NEWCOMER", "SMALL_FIELD", "DATA_THIN"}


def die(m): print(f"エラー: {m}", file=sys.stderr); sys.exit(2)
def day(s, w):
    try: return dt.date.fromisoformat(s)
    except ValueError: die(f"{w}: 日付は YYYY-MM-DD（{s!r}）")
def rd(p):
    if not pathlib.Path(p).exists(): die(f"ファイルがない: {p}")
    with open(p, encoding="utf-8-sig", newline="") as f: return list(csv.DictReader(f))
def con(p):
    if not pathlib.Path(p).exists(): die(f"DBがない: {p}")
    d = sqlite3.connect(f"file:{pathlib.Path(p).resolve()}?mode=ro", uri=True); d.row_factory = sqlite3.Row; return d


def history(p):
    H = collections.defaultdict(list)
    for r in rd(p):
        if r["index"] and r["horse_id"] and not HARD & set(r["flags"].split("・")): H[r["horse_id"]].append((r["race_date"], r["surface"], float(r["index"])))
    for v in H.values(): v.sort()
    return H


def rating(H, h, d, surf, cw):
    """その日より前の、同じ芝ダの近5走のうち上位3回の平均。今回の斤量に直す"""
    v = [x for a, s, x in H.get(h, []) if a < d and s == surf][-5:]
    return st.fmean(sorted(v)[-3:]) - (2 * (cw - 55) if cw else 0) if v else None


def feats(R):
    """R: [(オッズ, 指数)] → 市場の支持率と説明変数"""
    s = sum(1 / o for o, _ in R); k = [x for _, x in R if x is not None]; m = st.fmean(k) if k else 0
    return [(math.log(1 / o / s), (x - m) / 10 if x is not None else 0.0, 1.0 if x is None else 0.0) for o, x in R]


def prob(F, w):
    u = [sum(a * b for a, b in zip(f, w)) for f in F]; m = max(u); e = [math.exp(x - m) for x in u]; s = sum(e); return [x / s for x in e]


def solve(A, b):
    n = len(b); M = [r[:] + [b[i]] for i, r in enumerate(A)]
    for i in range(n):
        p = max(range(i, n), key=lambda j: abs(M[j][i])); M[i], M[p] = M[p], M[i]
        for j in range(n):
            if j != i: f = M[j][i] / M[i][i]; M[j] = [x - f * y for x, y in zip(M[j], M[i])]
    return [M[i][n] / M[i][i] for i in range(n)]


def learn(S, use=(0, 1, 2)):
    """条件付きロジット。市場の支持率に、指数がどれだけ情報を足すか"""
    w = [1.0, 0.0, 0.0]; n = len(use)
    for _ in range(12):
        g = [0.0] * n; H = [[1e-3 * (i == j) for j in range(n)] for i in range(n)]
        for F, i in S:
            p = prob(F, w); mu = [sum(q * f[k] for q, f in zip(p, F)) for k in use]
            for a, k in enumerate(use):
                g[a] += F[i][k] - mu[a]
                for b, l in enumerate(use): H[a][b] += sum(q * f[k] * f[l] for q, f in zip(p, F)) - mu[a] * mu[b]
        d = solve(H, g)
        for a, k in enumerate(use): w[k] += d[a]
        if max(map(abs, d)) < 1e-6: break
    return w


def dataset(db, H, hi):
    G = collections.defaultdict(list)
    for r in db.execute("""SELECT r.race_key k,race_date d,surface,class_code c,horse_no no,horse_id h,carried_weight_x10 cw,finish_pos fin,final_win_odds_x10 o FROM races r JOIN entries e USING(race_key) JOIN results s USING(race_key,horse_no)
        WHERE s.data_state='final' AND abnormal NOT IN('scratched','excluded','excluded_at_start') AND surface IN('turf','dirt') AND race_date<? ORDER BY race_date,r.race_key,horse_no""", (hi,)): G[(r["d"], r["k"])].append(r)
    out = []
    for (d, k), v in G.items():
        w = [i for i, r in enumerate(v) if r["fin"] == 1]
        if len(v) <= SMALL or len(w) != 1 or not all(r["o"] for r in v) or (v[0]["c"] or "") in NEW: continue
        R = [(r["o"] / 10, rating(H, r["h"], d, r["surface"], r["cw"] / 10 if r["cw"] else None)) for r in v]
        if unknown(R) >= UNK: continue
        out.append((d, k, R, feats(R), w[0]))
    return out


def unknown(R): s = sum(1 / o for o, _ in R); return sum(1 / o for o, x in R if x is None) / s


def fit(a):
    D = day(a.as_of, "--as-of").isoformat(); S = dataset(con(a.db), history(a.runs), D)
    if len(S) < 800: die(f"使えるレースが{len(S)}件しかない（800件以上必要。全頭の確定オッズと、過去走の指数がそろったレースだけを数える）")
    ds = sorted({s[0] for s in S}); cut = ds[int(len(ds) * .6)]; tr = [s for s in S if s[0] < cut]; te = [s for s in S if s[0] >= cut]
    w1, w0 = learn([(s[3], s[4]) for s in tr]), learn([(s[3], s[4]) for s in tr], (0,)); L = [math.log(prob(s[3], w1)[s[4]]) - math.log(prob(s[3], w0)[s[4]]) for s in te]; z = st.fmean(L) / (st.stdev(L) / math.sqrt(len(L)))
    day_ = collections.defaultdict(lambda: [0, 0.0]); n = hit = 0; er = 0.0
    for d, k, R, F, i in te:
        p = prob(F, w1)
        for j, ((o, _), q) in enumerate(zip(R, p)):
            if q >= P_MIN and q * o >= EV_MIN: n += 1; er += q * o; day_[d][0] += 1; day_[d][1] += o * (j == i); hit += j == i
    v = list(day_.values()); roi = sum(x[1] for x in v) / n if n else 0; rng = random.Random(1); lo = pv = None
    if n >= 100 and len(v) >= 20:
        b = sorted((lambda c: sum(x[1] for x in c) / sum(x[0] for x in c))(rng.choices(v, k=len(v))) for _ in range(4000)); lo = b[100]; pv = (sum(x <= 1 for x in b) + 1) / 4001
    info = z >= 2; proof = "確認" if info and n >= 500 and hit >= 50 and len(v) >= 50 and pv is not None and pv < .05 else "指数に情報はあるが、控除率に勝てる根拠は不足" if info else "指数が市場に情報を足していない"
    W = learn([(s[3], s[4]) for s in S]); M = dict(as_of=D, w=W, proof=proof, ok=proof == "確認", test=dict(races=len(te), z=z, bets=n, hits=hit, roi=roi, lo=lo, p=pv, exp=er / n if n else None))
    pathlib.Path(a.out).write_text(json.dumps(M, ensure_ascii=False), encoding="utf-8")
    print(f"# 勝率モデルの検証 {D}\n\n- 学習 {len(tr)}レース（〜{cut}の前日） / 確認 {len(te)}レース（{cut}〜）\n- 市場の重み {W[0]:.2f}、指数10点の重み {W[1]:+.2f}\n- 指数は市場に情報を足しているか: 強さ {z:+.1f}（2.0以上で「足している」）")
    print(f"- 期待値{EV_MIN:.2f}以上の馬を単勝で買った場合: {n}点 / 的中{hit} / 回収率 {roi:.0%}" + (f"（95%下限 {lo:.0%}） / 見込み {er / n:.0%}" if lo is not None else "（点数不足で範囲を出せない）") + f"\n\n**根拠: {proof}**")
    if not M["ok"]: print("この状態では PLAY を出さない。候補は HOLD とし、賭けずに記録して確かめる。")


def gate(a):
    M = json.loads(pathlib.Path(a.model).read_text(encoding="utf-8")) if pathlib.Path(a.model).exists() else die(f"モデルがない: {a.model}"); D = day(a.date, "--date").isoformat()
    if M["as_of"] > D: die(f"モデルの基準日 {M['as_of']} が対象日 {D} より後。未来の結果が入る（fit --as-of {D} で作り直す）")
    db, H = con(a.db), history(a.runs); G = collections.defaultdict(list); od, at = {}, {}
    for r in db.execute("SELECT r.*,e.horse_no no,e.horse_id h,e.horse_name hn,e.carried_weight_x10 cw FROM races r JOIN entries e USING(race_key) WHERE race_date=? AND entry_status='entered' ORDER BY race_key,horse_no", (D,)): G[r["race_key"]].append(r)
    if not G: die(f"{D} の出馬表がない")
    for r in db.execute("SELECT race_key,CAST(combination AS INTEGER) c,odds_x10,observed_at FROM v_prerace_odds WHERE bet_type='win' AND substr(post_at,1,10)=? ORDER BY observed_at", (D,)): od[(r[0], r[1])] = r[2] / 10; at[r[0]] = r[3]
    if a.odds:
        for r in rd(a.odds):
            if r["odds"].strip(): od[(r["race_key"], int(r["horse_no"]))] = float(r["odds"]); at[r["race_key"]] = (r.get("observed_at") or "").strip()
    fl = collections.defaultdict(list)
    if a.flags:
        for r in rd(a.flags):
            if not (r.get("source") or "").strip(): die("flags.csv: source（根拠の出どころ）が空の行がある")
            fl[r["race_key"]].append(f"{r['horse_no']}番 {r['flag']}（{r['source']}）")
    old = {}
    if a.log and pathlib.Path(a.log).exists():
        for l in open(a.log, encoding="utf-8"): r = json.loads(l); old.setdefault(r["race_key"], []).append(r)
    out, PR = [], []
    for k, v in G.items():
        r0 = v[0]; n = len(v); why, c = [], []; note = []; X = [rating(H, r["h"], D, r["surface"], r["cw"] / 10 if r["cw"] else None) for r in v]; O = [od.get((k, r["no"])) for r in v]; fav = pf = None; ev = []; nc = None
        if r0["surface"] == "jump": why.append("JUMP")
        elif (r0["class_code"] or "") in NEW or all(x is None for x in X): why.append("NEWCOMER")
        if n <= SMALL: why.append("SMALL_FIELD")
        t = sorted((x for x in X if x is not None), reverse=True); sp = t[0] - t[4] if len(t) >= 5 else None
        if "JUMP" not in why and "NEWCOMER" not in why:
            if not any(O):
                why.append("NO_ODDS")
                if sum(x is None for x in X) / n >= .4: why.append("DATA_THIN")
            elif not all(O): why.append("ODDS_INCOMPLETE")
            else:
                R = list(zip(O, X))
                if unknown(R) >= UNK: why.append("DATA_THIN")
                P = prob(feats(R), M["w"]); PR += [dict(race_key=k, horse_no=v[i]["no"], win_prob=f"{P[i]:.5f}", win_odds=O[i], observed_at=at.get(k, "")) for i in range(n)]; nc = math.exp(-sum(p * math.log(p) for p in P)); f = min(range(n), key=lambda i: O[i]); fav, pf = O[f], P[f]
                ev = sorted(((P[i] * O[i], i) for i in range(n)), reverse=True); good = [(e, i) for e, i in ev if e >= EV_MIN]; c = [(e, i) for e, i in good if P[i] >= P_MIN]
                if not c: why.append("LONGSHOT_ONLY" if good else "LOW_EV_FAVORITE" if fav < 2.5 else "NO_VALUE")
                if nc >= NOISE: why.append("HIGH_NOISE")
                if pf * fav < .75 and n > SMALL: note.append(f"1番人気（{v[f]['no']}番 {fav}倍）は見積もり期待値{pf * fav:.2f}で売れすぎの可能性")
        if sp is not None and sp <= FLAT: why.append("FLAT_SPREAD")
        if at.get(k) is not None or any(O):
            try: s = r0["post_time"] and (dt.datetime.fromisoformat(f"{D}T{r0['post_time']}") - dt.datetime.fromisoformat(at[k])).total_seconds() / 60
            except (ValueError, KeyError): s = None
            if s is None or s > STALE: why.append("STALE_ODDS")
            if s is not None and s <= 0: die(f"{k}: 発走時刻以降のオッズが渡された。発走前の判断には使えない")
        W = set(why); lock = [x for x in old.get(k, []) if x["verdict"] == "PASS"]; best = None
        if c: e, i = c[0]; best = dict(no=v[i]["no"], name=v[i]["hn"] or "", odds=O[i], p=P[i], ev=e, floor=math.ceil(EV_MIN / P[i] * 10) / 10)
        if W & STRUCT or W & {"NO_VALUE", "LOW_EV_FAVORITE", "LONGSHOT_ONLY"}: ver = "PASS"
        elif W & {"NO_ODDS", "ODDS_INCOMPLETE", "STALE_ODDS", "HIGH_NOISE", "FLAT_SPREAD"}: ver = "HOLD"
        else: ver = "PLAY"
        if ver == "PLAY" and not M["ok"]: ver = "HOLD"
        if ver != "PASS" and not M["ok"]: why.append("NO_EDGE_PROOF")
        if ver != "PASS" and lock and (W & {"NO_ODDS"} or lock[-1].get("odds_hash") == ohash(O)): ver = "PASS"; why.append("LOCKED_PASS")   # 新しいオッズなしに、見送りを取り消さない
        g = (best["p"] * math.log(1 + (best["ev"] - 1)) + (1 - best["p"]) * math.log(1 - (best["ev"] - 1) / (best["odds"] - 1))) * 1000 if best and best["odds"] > best["ev"] else 0
        cond = []
        if ver == "HOLD":
            if W & {"NO_ODDS", "ODDS_INCOMPLETE", "STALE_ODDS"}: cond.append(f"発走{STALE}分前以降の全頭のオッズで判定し直す")
            if best: cond.append(f"{best['no']}番が{best['floor']}倍以上のまま")
            if "HIGH_NOISE" in W or "FLAT_SPREAD" in W: cond.append("絞れる材料（出典のあるもの）が増えない限り見送り")
            if not M["ok"]: cond.append("賭けずに記録だけ取る")
        out.append(dict(race_key=k, race_name=r0["race_name"] or "", post_time=r0["post_time"] or "", runners=n, verdict=ver, tier="", priority=round(g, 2) if ver != "PASS" else 0, reasons="|".join(why), reason_text="、".join(JA[x] for x in why), conditions=" / ".join(cond), candidate="" if not best else f"{best['no']} {best['name']}".strip(),
                        odds="" if not best else best["odds"], win_prob="" if not best else f"{best['p']:.1%}", ev="" if not best else f"{best['ev']:.2f}", floor_odds="" if not best else best["floor"], favorite_odds=fav or "", favorite_ev="" if pf is None else f"{pf * fav:.2f}", index_gap_1_5="" if sp is None else f"{sp:.1f}", contenders="" if nc is None else f"{nc:.1f}",
                        notes=" / ".join(note + fl[k]), odds_at=at.get(k, ""), _h=ohash(O), _ev=best["ev"] if best else 0, _no=best["no"] if best else None))
    pl = sorted((r for r in out if r["verdict"] == "PLAY"), key=lambda r: -r["priority"]); used = {k for k, x in old.items() if x[-1]["verdict"] == "PLAY" and x[-1]["date"] == D} - {r["race_key"] for r in pl}
    for i, r in enumerate(pl):
        if i + len(used) >= a.max_play: r["verdict"] = "HOLD"; r["reasons"] = "|".join(filter(None, [r["reasons"], "DAILY_CAP"])); r["reason_text"] = "、".join(filter(None, [r["reason_text"], JA["DAILY_CAP"]])); r["conditions"] = "今日は見送る"
    for r in out: r["tier"] = "見送り" if r["verdict"] == "PASS" else "C" if r["verdict"] == "HOLD" else "A" if r["_ev"] >= EV_A else "B"
    out.sort(key=lambda r: (["PLAY", "HOLD", "PASS"].index(r["verdict"]), -r["priority"], r["race_key"]))
    if a.log:
        with open(a.log, "a", encoding="utf-8") as f:
            for r in out: f.write(json.dumps(dict(at=dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).isoformat(timespec="seconds"), date=D, race_key=r["race_key"], verdict=r["verdict"], tier=r["tier"], reasons=r["reasons"], horse_no=r["_no"], odds=r["odds"], ev=r["ev"], odds_hash=r["_h"], proof=M["proof"]), ensure_ascii=False) + "\n")
    with open(a.out, "w", encoding="utf-8-sig", newline="") as f: w = csv.DictWriter(f, [c for c in out[0] if c[0] != "_"], extrasaction="ignore"); w.writeheader(); w.writerows(out)
    if a.probs and PR:
        with open(a.probs, "w", encoding="utf-8-sig", newline="") as f: w = csv.DictWriter(f, PR[0]); w.writeheader(); w.writerows(PR)
    C = collections.Counter(r["verdict"] for r in out); print(f"{D}: " + "、".join(f"{x} {C[x]}" for x in ("PLAY", "HOLD", "PASS")) + f" / 全{len(out)}レース → {a.out}\n根拠: {M['proof']}\n見送り・保留の理由: " + "、".join(f"{k} {n}" for k, n in collections.Counter(t for r in out for t in r["reasons"].split("|") if t).most_common()))
    if not C["PLAY"]: print("今日は勝負レースなし。無理に探さない。")


def ohash(O): return hashlib.sha256(json.dumps(O).encode()).hexdigest()[:12] if any(O) else ""


def review(a):
    db = con(a.db); L = {}
    if not pathlib.Path(a.log).exists(): die(f"記録がない: {a.log}")
    for l in open(a.log, encoding="utf-8"): r = json.loads(l); L[r["race_key"]] = r     # 最後の判定
    G = collections.defaultdict(dict)
    for r in db.execute("""SELECT r.race_key k,race_date d,post_time t,horse_no no,finish_pos fin,final_win_odds_x10 o FROM races r JOIN results USING(race_key) WHERE data_state='final' AND abnormal NOT IN('scratched','excluded','excluded_at_start')"""): G[r["k"]][r["no"]] = r
    S = collections.defaultdict(list); late = miss = 0
    for k, r in L.items():
        g = G.get(k)
        if not g: miss += 1; continue
        x = next(iter(g.values()))
        if x["t"] and r["at"][:16] >= f"{x['d']}T{x['t']}" and not a.allow_late: late += 1; continue
        fv = min((y for y in g.values() if y["o"]), key=lambda y: y["o"], default=None)
        p = g.get(r["horse_no"]) if r["horse_no"] else None; S[r["tier"]].append((x["d"], p["o"] / 10 * (p["fin"] == 1) if p and p["o"] else None, fv["o"] / 10 * (fv["fin"] == 1) if fv else None))
    print(f"# 判定の振り返り\n\n記録 {len(L)}レース（結果待ち {miss}、発走後の記録で除外 {late}）\n\n| ランク | レース | 候補馬の単勝 点数 | 的中 | 回収率 | 1番人気の単勝回収率 | 分母 |\n|---|---|---|---|---|---|---|")
    for t in ("A", "B", "C", "見送り"):
        v = S.get(t, []); b = [x[1] for x in v if x[1] is not None]; f = [x[2] for x in v if x[2] is not None]; h = sum(y > 0 for y in b); dn = len({x[0] for x in v if x[1] is not None})
        print(f"| {t} | {len(v)} | {len(b)} | {h} | {f'{st.fmean(b):.0%}' if b else '—'} | {f'{st.fmean(f):.0%}' if f else '—'} | {'FAIL' if len(b) < 100 or h < 20 or dn < 20 else 'WARN' if len(b) < 500 or h < 50 or dn < 50 else 'PASS'} |")
    print("\n分母がFAILのランクは、回収率が何%でも判断に使わない。基準の変更は keiba-leak-and-sample-guard の bets で検証してから。")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter); s = p.add_subparsers(dest="cmd", required=True)
    q = s.add_parser("fit"); [q.add_argument(x, required=True) for x in ("--db", "--runs", "--as-of", "--out")]
    q = s.add_parser("gate"); [q.add_argument(x, required=True) for x in ("--db", "--runs", "--model", "--date", "--out")]; q.add_argument("--odds", help="race_key,horse_no,odds,observed_at"); q.add_argument("--flags", help="race_key,horse_no,flag,source"); q.add_argument("--log"); q.add_argument("--probs", help="全頭の見積もり勝率を書き出す（資金配分スキル用）"); q.add_argument("--max-play", type=int, default=3, help="1日の勝負レースの上限")
    q = s.add_parser("review"); q.add_argument("--db", required=True); q.add_argument("--log", required=True); q.add_argument("--allow-late", action="store_true", help="過去日の再現テスト用。実績としては使わない")
    a = p.parse_args(); globals()[a.cmd](a)


if __name__ == "__main__": main()
