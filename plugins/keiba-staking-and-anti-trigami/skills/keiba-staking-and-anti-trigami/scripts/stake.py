#!/usr/bin/env python3
"""資金配分とトリガミの検査。標準ライブラリのみ。馬券の購入はしない。

  init    --bank 円 --ledger l.jsonl [--kelly 0.25 --race-cap 0.02 --day-cap 0.06 --fun-day 0]
  set     --ledger l.jsonl [--kelly 等 | --deposit 円]     上げる変更は翌日から、下げる変更はすぐ
  plan    --ledger l.jsonl --tickets t.csv --probs probs.csv --gate gate.csv --post 日時 --out plan.csv [--commit]
  spread  --tickets t.csv --budget 円 [--runners 頭数]     オッズ逆比で配分（勝率を使わない）
  check   --tickets t.csv --runners 頭数                   金額の入った買い目を検査
  settle  --ledger l.jsonl --race KEY --payout 円
  status  --ledger l.jsonl

tickets: race_key,bet_type,combination,odds,observed_at[,amount]   複勝・ワイドのodds は下限
"""
import argparse, collections, csv, datetime as dt, itertools, json, math, pathlib, sys

UNIT = 100
EV_MIN = 1.10
TRUST = .75        # 市場との差のうち、信じる割合。勝率の見積もりは高めに外れやすいため
FRESH = 10         # オッズの有効時間（分）
DRIFT = .9         # 締め切りまでにオッズが1割下がった場合も検査する
D2, D3 = .81, .65  # 2着・3着の確率を作るときの調整（強い馬ほど2・3着が過大になるのを抑える）
MAXN = 30
STOP = .7          # 資金が最高額のこの割合を下回ったら止める
JST = dt.timezone(dt.timedelta(hours=9))
BET = {"単勝": "win", "複勝": "place", "馬連": "quinella", "ワイド": "wide", "馬単": "exacta", "三連複": "trio", "3連複": "trio", "三連単": "trifecta", "3連単": "trifecta"}
NAME = {v: k for k, v in reversed(BET.items())}
LEG = dict(win=1, place=1, quinella=2, wide=2, exacta=2, trio=3, trifecta=3)
DEF = dict(kelly=.25, race_cap=.02, day_cap=.06, fun_day=0)


def die(m): print(f"エラー: {m}", file=sys.stderr); sys.exit(2)
def ts(s, w):
    try: t = dt.datetime.fromisoformat((s or "").strip().replace("/", "-"))
    except ValueError: die(f"{w}: 日時として読めない {s!r}")
    return t.astimezone(JST).replace(tzinfo=None) if t.tzinfo else t
def now(a): return ts(a.now, "--now") if a.now else dt.datetime.now(JST).replace(tzinfo=None)
def rd(p):
    if not pathlib.Path(p).exists(): die(f"ファイルがない: {p}")
    with open(p, encoding="utf-8-sig", newline="") as f: return list(csv.DictReader(f))


def tickets(p, amount=False):
    T, seen = [], set()
    for i, r in enumerate(rd(p), 2):
        b = BET.get(r["bet_type"].strip(), r["bet_type"].strip())
        if b not in LEG: die(f"{i}行目: 対応していない券種 {r['bet_type']}（枠連・WIN5は未対応）")
        try: c = [int(x) for x in r["combination"].replace("→", "-").split("-")]; o = float(r["odds"])
        except ValueError: die(f"{i}行目: 組番かオッズが読めない {r['combination']!r} {r['odds']!r}")
        if len(c) != LEG[b] or len(set(c)) != len(c): die(f"{i}行目: 組番 {r['combination']} が {NAME[b]} に合わない")
        if o < 1: die(f"{i}行目: オッズ {o}")
        if b not in ("exacta", "trifecta"): c.sort()
        k = (r["race_key"].strip(), b, tuple(c))
        if k in seen: die(f"{i}行目: 同じ買い目が重複 {NAME[b]} {r['combination']}")
        seen.add(k); t = dict(race=k[0], b=b, c=k[2], o=o, at=(r.get("observed_at") or "").strip(), s=0)
        if amount:
            try: t["s"] = int(r["amount"])
            except (KeyError, ValueError): die(f"{i}行目: amount が必要")
            if t["s"] <= 0 or t["s"] % UNIT: die(f"{i}行目: 金額は{UNIT}円単位")
        T.append(t)
    if not T: die("買い目がない")
    if len({t["race"] for t in T}) > 1: die("1回に1レースだけ渡す")
    if len(T) > MAXN: die(f"{len(T)}点は多すぎる（{MAXN}点まで）。先に絞る")
    return T


def hit(b, c, o, n):
    if b == "win": return o[0] == c[0]
    if b == "place": return n >= 5 and c[0] in o[:3 if n >= 8 else 2]
    if b == "quinella": return set(c) == set(o[:2])
    if b == "exacta": return c == o[:2]
    if b == "wide": return n >= 4 and set(c) <= set(o)
    if b == "trio": return set(c) == set(o)
    return c == o


def outcomes(T, H, P=None):
    """1〜3着の全パターンを数え、当たる買い目の組ごとに確率をまとめる"""
    n = len(H); G = collections.defaultdict(float); S = {k: sum(P[h] ** e for h in H) for k, e in ((2, D2), (3, D3))} if P else None
    for o in itertools.permutations(H, min(3, n)):
        p = 1.0
        if P:
            p = P[o[0]] * P[o[1]] ** D2 / (S[2] - P[o[0]] ** D2)
            if n > 2: p *= P[o[2]] ** D3 / (S[3] - P[o[0]] ** D3 - P[o[1]] ** D3)
        G[tuple(i for i, t in enumerate(T) if hit(t["b"], t["c"], o, n))] += p
    return G


def summary(T, G, probs):
    tot = sum(t["s"] for t in T); pay = lambda f: {k: sum(math.floor(T[i]["s"] / UNIT * T[i]["o"] * f * 10 + 1e-9) * 10 for i in k if T[i]["s"]) for k in G}
    A = pay(1); win = {k: v for k, v in A.items() if v > 0}; B = pay(DRIFT); bw = [B[k] for k in win]
    R = dict(total=tot, lo=min(win.values(), default=0), hi=max(win.values(), default=0), drift=min(bw, default=0), dead=[i for i, t in enumerate(T) if t["s"] and not any(i in k for k in G)])
    if probs: R.update(ph=sum(G[k] for k in win), pt=sum(G[k] for k, v in win.items() if v < tot), ev=sum(G[k] * v for k, v in win.items()) / tot if tot else 0)
    return R


def growth(T, G, bank):
    """資金の対数の期待値が一番増える買い目に、100円ずつ足していく（同時に買う複数の券のケリー基準）"""
    s = [0] * len(T); tot = 0; O = [t["o"] for t in T]; W = {k: bank for k in G}
    def val(X): return sum(p * math.log(X[k]) for k, p in G.items())
    cur = val(W)
    while True:
        best = None
        for i in range(len(T)):
            X = {k: x - UNIT + (UNIT * O[i] if i in k else 0) for k, x in W.items()}
            if min(X.values()) <= 0: continue
            v = val(X)
            if v > cur + 1e-12 and (best is None or v > best[0]): best = (v, i, X)
        if not best: return s
        cur, i, W = best; s[i] += UNIT; tot += UNIT
        if tot >= bank * .9: return s


def fit_cap(T, cap):
    """上限に収まるよう同じ割合で減らす"""
    tot = sum(t["s"] for t in T)
    if tot > cap:
        for t in T: t["s"] = int(t["s"] * cap / tot // UNIT * UNIT)


def equal(T, budget):
    """どれが当たっても払戻が近くなるように配る（オッズ逆比）。最低払戻が一番高くなるように端数を足す"""
    inv = sum(1 / t["o"] for t in T); u = budget // UNIT
    if u < len(T): die(f"予算{budget}円では{len(T)}点を100円ずつ買えない")
    for t in T: t["s"] = max(1, math.floor(u / t["o"] / inv)) * UNIT
    while sum(t["s"] for t in T) > u * UNIT: max((t for t in T if t["s"] > UNIT), key=lambda t: t["s"] * t["o"])["s"] -= UNIT
    while sum(t["s"] for t in T) < u * UNIT:
        m = min(T, key=lambda t: t["s"] * t["o"]); m["s"] += UNIT
    return 1 / inv


def show(T, R, flags, status, extra=()):
    print(f"## 判定: {status}\n"); [print(f"- {x}") for x in list(extra) + flags]
    if R["total"]:
        print(f"\n| 券種 | 組番 | オッズ | 金額 | 的中時の払戻 |\n|---|---|---|---|---|")
        for t in T:
            if t["s"]: print(f"| {NAME[t['b']]} | {('→' if t['b'] in ('exacta', 'trifecta') else '-').join(map(str, t['c']))} | {t['o']} | {t['s']:,}円 | {int(t['s'] * t['o']):,}円 |")
        print(f"\n購入 {R['total']:,}円 / 的中時の払戻 最低 {R['lo']:,}円（{R['lo'] / R['total']:.0%}）〜 最高 {R['hi']:,}円（{R['hi'] / R['total']:.0%}）")
        if "ph" in R: print(f"見積もり: どれか当たる {R['ph']:.0%} / 外れて{R['total']:,}円を失う {1 - R['ph']:.0%} / 期待回収率 {R['ev']:.0%}")


def trig(R, strict=True):
    f = []
    if R["dead"]: f.append("DEAD_TICKET: どの着順でも払戻のない買い目がある")
    if R["total"] and R["lo"] < R["total"]: f.append(f"TRIGAMI: 当たっても {R['total'] - R['lo']:,}円の赤字になる場合がある" + (f"（確率 {R['pt']:.1%}）" if "pt" in R else ""))
    elif R["total"] and R["drift"] < R["total"]: f.append("DRIFT_RISK: オッズが1割下がるとトリガミになる")
    return f


# ---------------------------------------------------------------- 台帳
def read(p):
    if not pathlib.Path(p).exists(): die(f"台帳がない: {p}（先に init）")
    return [json.loads(l) for l in open(p, encoding="utf-8")]
def write(p, r):
    with open(p, "a", encoding="utf-8") as f: f.write(json.dumps(r, ensure_ascii=False) + "\n")


def state(L, d):
    """d日の朝の資金を基準にする。その日の勝ち負けで賭け金の基準を上げない"""
    pol = dict(DEF); am = cur = peak = 0; used = fun = lost = 0; open_ = {}; streak = 0; res = {}
    for r in L:
        if r["type"] in ("init", "set"): pol.update({k: v for k, v in r.items() if k in DEF and r["eff"] <= d})
        x = 0
        if r["type"] == "init" or (r["type"] == "deposit" and r["eff"] <= d): x = r["yen"]
        if r["type"] == "bet":
            open_[r["race"]] = r; x = -r["yen"] if not r["fun"] else 0
            if r["date"] == d: used += 0 if r["fun"] else r["yen"]; fun += r["yen"] if r["fun"] else 0
        if r["type"] == "settle":
            b = open_.pop(r["race"]); x = r["yen"] if not b["fun"] else 0; streak = 0 if r["yen"] >= b["yen"] else streak + 1
        cur += x
        if r["type"] in ("init", "deposit", "settle"): peak = max(peak + (x if r["type"] == "deposit" else 0), cur)
        if r["date"] < d or r["type"] in ("init", "deposit"): am += x
    return dict(pol=pol, base=max(0, min(am, cur + used)), cur=cur, peak=peak, used=used, fun=fun, open=open_, streak=streak, stop=peak and cur + sum(b["yen"] for b in open_.values() if not b["fun"]) < STOP * peak)


def init(a):
    if pathlib.Path(a.ledger).exists(): die(f"台帳がすでにある: {a.ledger}（作り直して上限を戻すことはできない。変更は set）")
    if a.bank < 10000: die("資金は10,000円以上（1レース上限2%で100円単位の配分ができないため）")
    lim(a); write(a.ledger, dict(type="init", date=now(a).date().isoformat(), eff=now(a).date().isoformat(), yen=a.bank, kelly=a.kelly, race_cap=a.race_cap, day_cap=a.day_cap, fun_day=a.fun_day)); status(a)


def lim(a):
    for k, hi in (("kelly", .5), ("race_cap", .05), ("day_cap", .15)):
        v = getattr(a, k)
        if v is not None and not 0 < v <= hi: die(f"{k} は 0より大きく {hi} 以下")


def set_(a):
    L = read(a.ledger); lim(a); d = now(a).date(); P = state(L, "9999")["pol"]; tm = (d + dt.timedelta(1)).isoformat()
    for k in DEF:
        v = getattr(a, k)
        if v is not None and v != P[k]: up = v > P[k]; write(a.ledger, {"type": "set", "date": d.isoformat(), "eff": tm if up else d.isoformat(), k: v}); print(f"{k}: {P[k]} → {v}（{'明日から' if up else '今すぐ'}）")
    if a.deposit:
        if a.deposit < 0: die("deposit は正の額")
        write(a.ledger, dict(type="deposit", date=d.isoformat(), eff=tm, yen=a.deposit)); print(f"入金 {a.deposit:,}円は明日の資金から数える")


def status(a):
    d = now(a).date().isoformat(); S = state(read(a.ledger), d); P = S["pol"]
    print(f"{d} 朝の資金 {S['base']:,}円 / 現在 {S['cur']:,}円 / 最高 {S['peak']:,}円\n1レース上限 {cap(S['base'], P['race_cap']):,}円 / 1日上限 {cap(S['base'], P['day_cap']):,}円（残り {max(0, cap(S['base'], P['day_cap']) - S['used']):,}円） / ケリー係数 {P['kelly']} / 娯楽枠 残り {max(0, P['fun_day'] - S['fun']):,}円\n連敗 {S['streak']}（配分には影響しない） / 結果待ち {len(S['open'])}レース")
    if S["stop"]: print(f"**停止**: 資金が最高額の{STOP:.0%}を下回った。根拠を確かめ直すまで新しい計画は作らない")


def cap(b, r): return int(b * r // UNIT * UNIT)


def plan(a):
    T = tickets(a.tickets); race = T[0]["race"]; t0 = now(a); d = t0.date().isoformat(); L = read(a.ledger); S = state(L, d); P0 = S["pol"]; post = ts(a.post, "--post"); info, fl = [], []
    def rej(m): show(T, dict(total=0), [m], "REJECT"); sys.exit(1)
    if t0 >= post: rej("AFTER_POST: 発走時刻を過ぎている")
    if race in S["open"] or any(r["type"] == "bet" and r["race"] == race for r in L): rej("ALREADY_BET: このレースはすでに記録済み。買い足しはしない")
    if not a.fun and S["stop"]: rej(f"DRAWDOWN_STOP: 資金が最高額の{STOP:.0%}を下回っている。keiba-race-gatekeeper の fit からやり直す")
    age = [None if not t["at"] else (t0 - ts(t["at"], "observed_at")).total_seconds() / 60 for t in T]
    if any(x is not None and x < -1 for x in age): die("オッズの時刻が現在より後")
    stale = any(x is None or x > FRESH for x in age)
    pr = {int(r["horse_no"]): (float(r["win_prob"]), float(r["win_odds"])) for r in rd(a.probs) if r["race_key"] == race}
    if len(pr) < 5: rej("NO_PROBS: このレースの見積もり勝率がない（gatekeeper の gate --probs）")
    if not .97 < sum(p for p, _ in pr.values()) < 1.03: die("見積もり勝率の合計が1にならない（取消馬が混ざっていないか、全頭あるか確認）")
    g = next((r for r in rd(a.gate) if r["race_key"] == race), None)
    if not a.fun and (not g or g["verdict"] != "PLAY"): rej(f"GATE_{(g or {}).get('verdict') or 'MISSING'}: 勝負レースではない。買うなら娯楽枠（--fun）で分ける")
    s = sum(1 / o for _, o in pr.values()); Q = {h: (1 / o / s) + TRUST * (p - 1 / o / s) for h, (p, o) in pr.items()}; H = sorted(Q)
    bad = [t for t in T if not set(t["c"]) <= set(H)]
    for t in bad: info.append(f"除外: {NAME[t['b']]} {'-'.join(map(str, t['c']))} — 出走しない馬を含む")
    T = [t for t in T if t not in bad]; keep = []
    for t in T:
        if t["b"] == "win" and abs(t["o"] / pr[t["c"][0]][1] - 1) > .2: fl.append(f"ODDS_MOVED: {t['c'][0]}番の単勝が判定時の{pr[t['c'][0]][1]}倍から{t['o']}倍に動いた。gate からやり直す")
    G = outcomes(T, H, Q) if T else {}
    for i, t in enumerate(T):
        t["p"] = sum(p for k, p in G.items() if i in k); t["ev"] = t["p"] * t["o"]
        if t["ev"] >= EV_MIN: keep.append(t)
        else: info.append(f"除外: {NAME[t['b']]} {'-'.join(map(str, t['c']))} {t['o']}倍 — 期待値{t['ev']:.2f}（{EV_MIN}未満）")
    if not keep:
        [print(f"- {x}") for x in info]; rej("NO_VALUE: 期待値の基準を超える買い目がない。見送る")
    T = keep; rc, dc = (cap(S["base"], P0["race_cap"]), max(0, cap(S["base"], P0["day_cap"]) - S["used"])) if not a.fun else (P0["fun_day"], max(0, P0["fun_day"] - S["fun"])); lim_ = min(rc, dc)
    if lim_ < UNIT: rej("DAY_CAP: 今日の上限に達している" if S["used"] or S["fun"] else "CAP_TOO_SMALL: 上限が100円に満たない")
    while T:
        G = outcomes(T, H, Q); un = any(t["b"] != "win" for t in T); k = P0["kelly"] * (.5 if un else 1)
        for t, x in zip(T, growth(T, G, S["base"] * k)): t["s"] = x
        want = sum(t["s"] for t in T); fit_cap(T, lim_); z = [t for t in T if not t["s"]]
        if z and len(z) < len(T):
            for t in z: info.append(f"除外: {NAME[t['b']]} {'-'.join(map(str, t['c']))} — 配分が100円に満たない")
            T = [t for t in T if t["s"]]; continue
        R = summary(T, G, True)
        if a.allow_trigami or not R["total"] or R["lo"] >= R["total"]: break
        w = min(T, key=lambda t: t["s"] * t["o"]); info.append(f"除外: {NAME[w['b']]} {'-'.join(map(str, w['c']))} {w['o']}倍 — 当たっても購入総額に届かない"); T.remove(w)
    if not T or not R["total"]: [print(f"- {x}") for x in info]; rej("TOO_SMALL: 優位が小さく、適切な金額が100円に満たない。見送る")
    if want > lim_: info.append(f"計算上は{want:,}円だが、上限{lim_:,}円に抑えた")
    if un: fl.append("UNPROVEN_TYPE: 根拠の確認は単勝だけで行っている。単勝以外を含むため、金額を半分にした")
    fl += trig(R)
    if a.fun: fl.append("FUN: 娯楽枠。成績の集計とは分ける")
    if stale: fl.append(f"STALE_ODDS: オッズが{FRESH}分より古いか時刻不明。金額は仮で、このまま確定できない")
    st_ = "REJECT（仮の計算）" if stale or any(x.startswith("ODDS_MOVED") for x in fl) else "TRIGAMI_WARN" if any(x.startswith(("TRIGAMI", "DRIFT", "DEAD")) for x in fl) else "OK"
    show(T, R, fl, st_, info)
    with open(a.out, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f); w.writerow("race_key bet_type combination odds observed_at amount est_prob ev status".split()); w.writerows([race, NAME[t["b"]], "-".join(map(str, t["c"])), t["o"], t["at"], t["s"], f"{t['p']:.4f}", f"{t['ev']:.2f}", st_] for t in T)
    if a.commit:
        if st_.startswith("REJECT"): die("仮の計算は確定できない")
        write(a.ledger, dict(type="bet", date=d, at=t0.isoformat(timespec="seconds"), race=race, yen=R["total"], fun=a.fun, status=st_, tickets=[[t["b"], "-".join(map(str, t["c"])), t["o"], t["s"], round(t["p"], 4)] for t in T])); print("\n台帳に記録した。購入は自分で行う。買わなかった場合は settle --payout に同じ額を入れて戻す。")


def spread(a):
    T = tickets(a.tickets); syn = equal(T, a.budget); H = field(T, a.runners); R = summary(T, outcomes(T, H), False); f = trig(R); st_ = "REJECT" if syn < 1 else "TRIGAMI_WARN" if f else "OK"
    if syn < 1: f.insert(0, "合成オッズが1倍未満。どう配分してもトリガミになる。点数を減らす")
    show(T, R, f, st_, [f"合成オッズ {syn:.2f}倍（全部をまとめて1つの馬券とみなした倍率。複数同時に当たる券種では目安）", "勝率を使っていないので、得かどうかは分からない"]); sys.exit(1 if st_ == "REJECT" else 0)


def check(a):
    T = tickets(a.tickets, True); R = summary(T, outcomes(T, field(T, a.runners)), False); f = trig(R); n = 0
    for t in T:
        if t["s"] * t["o"] < R["total"]: n += 1; f.append(f"{NAME[t['b']]} {'-'.join(map(str, t['c']))}: 単独で当たると {int(t['s'] * t['o']):,}円（購入 {R['total']:,}円）")
    st_ = "REJECT" if R["dead"] or (R["total"] and R["hi"] < R["total"]) else "TRIGAMI_WARN" if any(x.startswith(("TRIGAMI", "DRIFT")) for x in f) else "OK"; show(T, R, f, st_); sys.exit(1 if st_ == "REJECT" else 0)


def field(T, n):
    m = max(x for t in T for x in t["c"]); n = n or max(m, 8)
    if m > n: die(f"馬番{m}が頭数{n}より大きい（取消があるときは --runners に最大の馬番を渡す）")
    return list(range(1, n + 1))


def settle(a):
    L = read(a.ledger); S = state(L, "9999")
    if a.race not in S["open"]: die("結果待ちの記録がない")
    if a.payout < 0: die("payout は0以上")
    write(a.ledger, dict(type="settle", date=now(a).date().isoformat(), race=a.race, yen=a.payout)); b = S["open"][a.race]["yen"]; print(f"{a.race}: 購入 {b:,}円 / 払戻 {a.payout:,}円 / 収支 {a.payout - b:+,}円\n今日の上限とケリー係数は変わらない。"); status(a)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter); s = p.add_subparsers(dest="cmd", required=True); A = {}
    for c in ("init", "set", "plan", "spread", "check", "settle", "status"):
        q = A[c] = s.add_parser(c); q.add_argument("--now", help="テスト用の現在日時")
        if c not in ("spread", "check"): q.add_argument("--ledger", required=True)
        if c in ("plan", "spread", "check"): q.add_argument("--tickets", required=True)
        if c in ("spread", "check"): q.add_argument("--runners", type=int)
        if c in ("init", "set"):
            for k, v in DEF.items(): q.add_argument("--" + k.replace("_", "-"), type=int if k == "fun_day" else float, default=v if c == "init" else None)
    A["init"].add_argument("--bank", type=int, required=True); A["set"].add_argument("--deposit", type=int); A["spread"].add_argument("--budget", type=int, required=True)
    for x in ("--probs", "--gate", "--post", "--out"): A["plan"].add_argument(x, required=True)
    A["plan"].add_argument("--commit", action="store_true"); A["plan"].add_argument("--fun", action="store_true"); A["plan"].add_argument("--allow-trigami", action="store_true")
    A["settle"].add_argument("--race", required=True); A["settle"].add_argument("--payout", type=int, required=True)
    a = p.parse_args(); globals()["set_" if a.cmd == "set" else a.cmd](a)


if __name__ == "__main__": main()
