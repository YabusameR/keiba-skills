#!/usr/bin/env python3
"""レース後の突き合わせ・原因の仕分け・改善案の管理。標準ライブラリのみ。DBには書き込まない。

  collect  --db DB --from D --to D --out cases.csv (--ledger l.jsonl | --bets bets.csv) [--gate log.jsonl --runs runs.csv --paddock report.csv --watch watch.csv --log pm.jsonl]
  record   --cases cases.csv --log pm.jsonl            仕分けを書き込んだ cases.csv を検査して記録に追記
  summary  --log pm.jsonl [--from D --to D --bank 円]
  backlog  add | verify | adopt | reject | list  --file backlog.jsonl

bets.csv（台帳がない場合）: race_key,bet_type,combination,odds,amount[,est_prob,bought_at,fun]
"""
import argparse, collections, csv, datetime as dt, hashlib, json, math, pathlib, random, re, sqlite3, statistics as st, sys

JST = dt.timezone(dt.timedelta(hours=9))
BET = {"単勝": "win", "複勝": "place", "馬連": "quinella", "ワイド": "wide", "馬単": "exacta", "三連複": "trio", "3連複": "trio", "三連単": "trifecta", "3連単": "trifecta"}
NAME = {v: k for k, v in reversed(BET.items())}
LEG = dict(win=1, place=1, quinella=2, wide=2, exacta=2, trio=3, trifecta=3)
OUT = {"scratched", "excluded", "excluded_at_start"}     # 返還になる
HARD = {"スロー", "大敗", "基準不足", "馬場差不足", "改修後1年以内", "斤量不明"}
GOING = dict(firm="良", good="稍重", **{"yielding": "重", "soft": "不良"})
TAGS = dict(ABILITY="能力負け", BIAS="トラックバイアス見誤り", REALTIME="リアルタイム補正不足", PRICE="オッズ過大評価（期待値誤算）", PADDOCK="パドック・返し馬見落とし", STAKING="資金配分・追いかけ買い",
            TRIP="不利・展開（レース中の出来事）", DATA="データ・入力の誤り", EXPECTED="想定内（手順どおり）", UNKNOWN="原因不明")
BLOCK = {"STAKING", "PRICE", "REALTIME", "PADDOCK", "DATA"}   # この印があれば「想定内」にできない
FILL = ["tags", "knowable", "evidence", "evidence_at"]
FORM, BELOW = -5, -12     # 指数の差（点）。普段どおり / 普段より下
CHASE = 1.5               # 負けた後の賭け金がこの倍率以上なら追い上げの疑い
MIN, OKN = (100, 20, 20), (500, 50, 50)   # 点数・的中・開催日
GAP = 28                  # 同じスキルの変更を続けて採用しない日数


def die(m): print(f"エラー: {m}", file=sys.stderr); sys.exit(2)
def day(s, w):
    try: return dt.date.fromisoformat(s).isoformat()
    except (ValueError, TypeError): die(f"{w}: 日付は YYYY-MM-DD（{s!r}）")
def ts(s, w):
    try: t = dt.datetime.fromisoformat(str(s).strip().replace("/", "-"))
    except ValueError: die(f"{w}: 日時として読めない {s!r}")
    return (t.astimezone(JST).replace(tzinfo=None) if t.tzinfo else t).isoformat(timespec="seconds")
def today(a): return day(a.now, "--now") if getattr(a, "now", None) else dt.datetime.now(JST).date().isoformat()
def rd(p):
    if not pathlib.Path(p).exists(): die(f"ファイルがない: {p}")
    with open(p, encoding="utf-8-sig", newline="") as f: return list(csv.DictReader(f))
def rj(p, must=True):
    if not pathlib.Path(p).exists():
        if must: die(f"ファイルがない: {p}")
        return []
    return [json.loads(l) for l in open(p, encoding="utf-8") if l.strip()]
def ap(p, rows):
    with open(p, "a", encoding="utf-8") as f: f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
def digest(r): return hashlib.sha256("\x1f".join(str(r[k]) for k in sorted(r) if k not in FILL + ["digest"]).encode()).hexdigest()[:16]
def flag(n, h, d): return "FAIL" if n < MIN[0] or h < MIN[1] or d < MIN[2] else "WARN" if n < OKN[0] or h < OKN[1] or d < OKN[2] else "PASS"
def pc(x): return "—" if x is None else f"{x:.0%}"
def combo(b, s):
    try: c = [int(x) for x in re.split(r"[-→]", str(s))]
    except ValueError: die(f"組番が読めない: {s!r}")
    if len(c) != LEG[b]: die(f"組番 {s} が {NAME[b]} に合わない")
    return tuple(c if b in ("exacta", "trifecta") else sorted(c))


# ---------------------------------------------------------------- 突き合わせ
class DB:
    def __init__(s, p, lo, hi):
        if not pathlib.Path(p).exists(): die(f"DBがない: {p}")
        d = s.d = sqlite3.connect(f"file:{pathlib.Path(p).resolve()}?mode=ro", uri=True); d.row_factory = sqlite3.Row; q = (lo, hi)
        s.R = {r["race_key"]: r for r in d.execute("SELECT * FROM races WHERE race_date BETWEEN ? AND ?", q)}; s.H = collections.defaultdict(dict); s.P = collections.defaultdict(dict)
        for r in d.execute("SELECT e.race_key,e.horse_no,e.horse_id,e.horse_name,e.entry_status,s.data_state,s.finish_pos,s.abnormal,s.final_win_odds_x10 FROM races JOIN entries e USING(race_key) LEFT JOIN results s ON s.race_key=e.race_key AND s.horse_no=e.horse_no WHERE race_date BETWEEN ? AND ?", q): s.H[r["race_key"]][r["horse_no"]] = r
        for r in d.execute("SELECT p.* FROM races JOIN payouts p USING(race_key) WHERE race_date BETWEEN ? AND ? AND p.data_state='final' AND p.bet_type<>'bracket'", q): s.P[(r["race_key"], r["bet_type"])][combo(r["bet_type"], r["combination"])] = r["payout_yen"]
        s.G = collections.defaultdict(list)
        for r in d.execute("SELECT race_date,course_code,race_key,surface,status,observed_at,going FROM track_conditions WHERE race_date BETWEEN ? AND ? AND going IS NOT NULL ORDER BY observed_at", q): s.G[(r["race_date"], r["course_code"], r["surface"])].append(r)
    def final(s, k): return any(h["data_state"] == "final" for h in s.H.get(k, {}).values())
    def out(s, k, n): h = s.H[k].get(n); return h is not None and (h["entry_status"] in ("scratched", "excluded") or h["abnormal"] in OUT)
    def odds(s, k, n): h = s.H[k].get(n); return h["final_win_odds_x10"] / 10 if h and h["final_win_odds_x10"] else None
    def pay(s, k, b, c):
        """100円あたりの払戻。外れは0、分からなければ None（外れとみなさない）"""
        p = s.P.get((k, b))
        if p: return p.get(c, 0)
        if b == "win":
            w = [n for n, h in s.H[k].items() if h["finish_pos"] == 1]
            if len(w) == 1: return 0 if c[0] != w[0] else round(s.odds(k, w[0]) * 100) if s.odds(k, w[0]) else None
        return None
    def post(s, k): r = s.R[k]; return f"{r['race_date']}T{r['post_time']}:00" if r["post_time"] else ""
    def fav(s, k): v = [(s.odds(k, n), n) for n in s.H[k] if s.odds(k, n) and not s.out(k, n)]; return min(v)[1] if v else None
    def going(s, k, at):
        r = s.R[k]; v = [g for g in s.G.get((r["race_date"], r["course_code"], r["surface"]), []) if g["race_key"] in ("", k)]
        a = [g for g in v if g["status"] == "provisional" and at and g["observed_at"] <= at]; f = [g for g in v if g["status"] == "final"]; f = [g for g in f if g["race_key"] == k]   # 1日単位の確定値は、このレースの後の変化を含むので使わない
        return (a[-1]["going"] if a else None, f[-1]["going"] if f else None)


def load_bets(a):
    """→ race: dict(at, fun, T=[(券種, 組番, オッズ, 金額, 勝率)], settled, src)"""
    B = {}
    if a.ledger:
        for r in rj(a.ledger):
            if r["type"] == "bet": B[r["race"]] = dict(at=r.get("at", ""), fun=r["fun"], T=[(t[0], combo(t[0], t[1]), t[2], t[3], t[4] if len(t) > 4 else None) for t in r["tickets"]], settled=None, src="ledger")
            if r["type"] == "settle" and r["race"] in B: B[r["race"]]["settled"] = r["yen"]
    else:
        for i, r in enumerate(rd(a.bets), 2):
            b = BET.get(r["bet_type"].strip(), r["bet_type"].strip())
            if b not in LEG: die(f"{i}行目: 対応していない券種 {r['bet_type']}")
            try: o, s = float(r["odds"]) if r["odds"].strip() else None, int(r["amount"]); p = float(r["est_prob"]) if (r.get("est_prob") or "").strip() else None
            except ValueError: die(f"{i}行目: odds / amount / est_prob が読めない")
            if s <= 0: die(f"{i}行目: 金額 {s}")
            at = ts(r["bought_at"], f"{i}行目 bought_at") if (r.get("bought_at") or "").strip() else ""
            x = B.setdefault(r["race_key"].strip(), dict(at=at, fun=False, T=[], settled=None, src="csv")); x["T"].append((b, combo(b, r["combination"]), o, s, p)); x["at"] = max(x["at"], at); x["fun"] |= (r.get("fun") or "").strip().lower() in ("1", "true", "yes")
    return B


def form(H, h, d, surf, k):
    """普段の指数（このレースより前の近5走の平均、3走以上）と、このレースの指数。良い走りだけの平均にすると、どの馬も「普段より下」に見える"""
    v = [x for x in H.get(h, []) if x[0] < d and x[1] == surf and not x[4]][-5:]; me = next((x for x in H.get(h, []) if x[3] == k), None)
    return (st.fmean(x[2] for x in v) if len(v) >= 3 else None, me)


def collect(a):
    lo, hi = day(a.start, "--from"), day(a.end, "--to"); db = DB(a.db, lo, hi); B = load_bets(a); done = {r["race_key"] for r in rj(a.log, False) if r["type"] == "case"} if a.log else set()
    gl = collections.defaultdict(list); late = 0
    for r in rj(a.gate) if a.gate else []:
        k = r["race_key"]
        if k not in db.R: continue
        if db.post(k) and ts(r["at"], "gate log") >= db.post(k): late += 1; continue     # 発走後の判定は使わない
        gl[k].append(r)
    H = collections.defaultdict(list)
    for r in rd(a.runs) if a.runs else []:
        if r["index"] and r["horse_id"]: H[r["horse_id"]].append((r["race_date"], r["surface"], float(r["index"]), r["race_key"], bool(HARD & set(r["flags"].split("・")))))
    for v in H.values(): v.sort()
    pad = {(r["race_key"], int(r["horse_no"])): r for r in rd(a.paddock)} if a.paddock else None
    wat = {(r["race_key"], int(r["horse_no"])): r for r in rd(a.watch)} if a.watch else {}
    rows, wait, nopay, nb = [], [], [], []
    outside = [k for k in B if k not in db.R]; prev = {}
    for k, b in sorted(((k, b) for k, b in B.items() if k in db.R), key=lambda x: x[1]["at"] or db.post(x[0])):
        if k in done: continue
        if not db.final(k): wait.append(k); continue
        r = db.R[k]; d = r["race_date"]; sig, info, tk = [], [], []; stake = pay = refund = 0; bad = False; hit = 0; xs = xf = 0.0; hs = []
        for t, c, o, s, p in b["T"]:
            x = [n for n in c if n not in db.H[k]]
            if x: die(f"{k}: {x[0]}番は出馬表にいない。買い目かレースキーを確かめる")
            if any(db.out(k, n) for n in c): refund += s; tk.append([t, "-".join(map(str, c)), o, s, p, "返還", None]); continue
            y = db.pay(k, t, c)
            if y is None: bad = True; continue
            y = y * s // 100; stake += s; pay += y; hit += y > 0; hs += [n for n in c if n not in hs]; f = db.odds(k, c[0]) if t == "win" else None
            tk.append([t, "-".join(map(str, c)), o, s, p, y, f])
            if f and o:
                xs += s; xf += s * f / o
                if p and p * o >= 1.0 > p * f: sig.append(f"PRICE: {c[0]}番 購入時{o}倍→確定{f}倍。見積もり期待値が{p * o:.2f}→{p * f:.2f}に下がり、100%を割った")
                elif f < o * .8: sig.append(f"PRICE: {c[0]}番 購入時{o}倍→確定{f}倍（2割以上の下落）")
        if bad: nopay.append(k); continue
        if b["settled"] is not None:
            full = stake + refund
            if b["settled"] == full and pay + refund != full: nb.append(k); continue
            if b["settled"] != pay + refund: sig.append(f"DATA: 台帳の払戻{b['settled']:,}円と、確定払戻から計算した{pay + refund:,}円が合わない")
        elif b["src"] == "ledger": info.append("台帳が未精算")
        g = [x for x in gl.get(k, []) if not b["at"] or ts(x["at"], "gate log") <= ts(b["at"], "購入時刻")]; g = g[-1] if g else None
        if a.gate and not b["fun"] and (not g or g["verdict"] != "PLAY"): sig.append("STAKING: " + (f"判定が{g['verdict']}のレースを買った" if g else "判定の記録がないレースを買った"))
        if b["at"] and db.post(k) and b["at"] >= db.post(k): sig.append("DATA: 購入時刻が発走より後")
        q = prev.get(d)
        if b["src"] == "csv" and not b["fun"] and stake:
            if q and q[1] < q[0] and stake >= CHASE * q[0]: sig.append(f"STAKING: 直前の負けの後、{q[0]:,}円から{stake:,}円に増やした")
        if not b["fun"] and stake: prev[d] = (stake, pay)
        if 0 < pay < stake: sig.append(f"STAKING: 当たって{stake - pay:,}円の赤字（トリガミ）")
        g0, g1 = db.going(k, b["at"])
        if g0 and g1 and g0 != g1: sig.append(f"REALTIME: 馬場が購入時の{GOING[g0]}から{GOING[g1]}に変わっていた")
        for n in hs:
            h = db.H[k][n]; u, me = form(H, h["horse_id"], d, r["surface"], k); w = wat.get((k, n))
            if u is not None and me: x = me[2] - u; info.append(f"{n}番 {h['finish_pos'] or '着順なし'}着 指数{me[2]:.0f}（普段{u:.0f}、{x:+.0f}）: " + ("このレースの指数は信頼できず判断しない" if me[4] else "普段の力は出した" if x >= FORM else "普段より下" if x <= BELOW else "普段よりやや下"))
            else: info.append(f"{n}番 {h['finish_pos'] or '着順なし'}着")
            if w: info.append(f"{n}番 {w['call']}: {w['evidence']}")
            if pad is not None:
                z = pad.get((k, n)); v = (z or {}).get("signal", "")
                if not z: info.append(f"{n}番 パドックの記録なし")
                elif v.startswith("消し"): sig.append(f"PADDOCK: {n}番は発走前の記録で「{v}」だった")
                else: info.append(f"{n}番 パドック「{v}」")
        rows.append(dict(kind="返還" if not stake else "娯楽" if b["fun"] else "購入", race_key=k, race_date=d, race_name=r["race_name"] or "", post_at=db.post(k), verdict=g["verdict"] if g else "", tier=g["tier"] if g else "", reasons=g["reasons"] if g else "", stake=stake, payout=pay, refund=refund, hit=int(hit > 0),
                         est_ev="" if not tk or any(t[4] is None or t[2] is None for t in tk if t[5] != "返還") or not stake else f"{sum(t[3] * t[4] * t[2] for t in tk if t[5] != '返還') / stake:.3f}", closing=f"{xf / xs:.3f}" if xs else "", tickets=json.dumps(tk, ensure_ascii=False), signals=" ; ".join(sig), facts=" ; ".join(info), cand="", cand_return="", fav_return=""))
    for k, v in sorted(gl.items()):
        if k in B or k in done: continue
        if not db.final(k): wait.append(k); continue
        g = v[-1]; c = g.get("horse_no"); f = db.fav(k); r = db.R[k]; y = None if not c or db.out(k, c) else db.pay(k, "win", (c,)); z = db.pay(k, "win", (f,)) if f else None
        rows.append(dict(kind="見送り", race_key=k, race_date=r["race_date"], race_name=r["race_name"] or "", post_at=db.post(k), verdict=g["verdict"], tier=g["tier"], reasons=g["reasons"], stake=0, payout=0, refund=0, hit="", est_ev="", closing="", tickets="[]", signals="", facts="", cand=c or "", cand_return="" if y is None else y, fav_return="" if z is None else z))
    n = collections.Counter(r["kind"] for r in rows); print(f"{lo}〜{hi}: 購入 {n['購入']}レース / 娯楽枠 {n['娯楽']} / 全額返還 {n['返還']} / 買わなかった判定 {n['見送り']}" + (f" / 記録済みで省略 {len(done & (set(B) | set(gl)))}" if done else ""))
    for w, v in (("結果がまだ確定していない", wait), ("払戻が分からない（外れとはみなさない。DBに払戻を取り込む）", nopay), ("台帳の払戻が購入額と同じで、買わなかったとみなした", nb), ("期間外かDBにないレースの買い目", outside)):
        if v: print(f"- {w}: {len(v)}件 " + "、".join(v[:5]) + (" ほか" if len(v) > 5 else ""))
    if late: print(f"- 発走後に付いた判定の記録 {late}件は使っていない")
    if not rows: print("新しく仕分けるレースはない"); return
    for r in rows: r["digest"] = digest(r); r.update({f: "" for f in FILL})
    with open(a.out, "w", encoding="utf-8-sig", newline="") as f: w = csv.DictWriter(f, FILL_FIRST(rows[0])); w.writeheader(); w.writerows(rows)
    print(f"→ {a.out}\n次: 購入の全レース（当たりも外れも）に tags・knowable・evidence を書いて record。タグ: " + "、".join(f"{k}={v}" for k, v in TAGS.items()))


def FILL_FIRST(r): h = ["kind", "race_key", "race_date", "race_name", "hit", "stake", "payout", "signals", "facts", *FILL]; return h + [k for k in r if k not in h]


VAGUE = re.compile(r"運が?(悪|な|無)[かくいっ]*(た|ただけ)?|不運|ツキが?な[いかっ]*た?|ついてな[いかっ]*た?|惜し[いかっ]*た?|もう少し|あと少し|仕方な[いかっ]*た?|しょうがな[いかっ]*た?|たまたま|競馬だから|だけ|[。、．，!！\s]")
FAKEHIT = re.compile(r"的中相当|実質的?[にな]?的中|的中(と同じ|みたいなもの|扱い)|ほぼ的中|予想は(当た|合)って")


def record(a):
    R = rd(a.cases); old = {r["race_key"] for r in rj(a.log, False) if r["type"] == "case"}; E, out, at = [], [], dt.datetime.now(JST).isoformat(timespec="seconds")
    for i, r in enumerate(R, 2):
        k = r["race_key"]; bad = lambda m: E.append(f"{i}行目 {k}: {m}")
        if digest(r) != r["digest"]: bad("自動で作った列が書き換えられている。collect からやり直す"); continue
        if k in old: bad("記録済み"); continue
        x = dict(r, type="case", at=at)
        if r["kind"] == "購入":
            t = [s.strip() for s in re.split(r"[|,、]", r["tags"]) if s.strip()]; sg = {s.split(":")[0] for s in r["signals"].split(" ; ") if s}; ev = r["evidence"].strip(); x["tags"] = t
            if not t: bad("タグがない（当たったレースにも付ける。分からなければ UNKNOWN）"); continue
            if set(t) - set(TAGS): bad(f"知らないタグ {sorted(set(t) - set(TAGS))}"); continue
            if {"EXPECTED", "UNKNOWN"} & set(t) and len(t) > 1: bad("EXPECTED と UNKNOWN は単独で使う")
            if "EXPECTED" in t and sg & BLOCK: bad(f"{'・'.join(sorted(sg & BLOCK))} の印があるので「想定内」にできない")
            if "STAKING" in sg and "STAKING" not in t: bad("STAKING の印がある。STAKING を付ける")
            if FAKEHIT.search(ev): bad("外れを的中に準じて扱う書き方はしない。払戻が無ければ外れ")
            if len(VAGUE.sub("", ev)) < 6: bad("evidence が空か、「運が悪かった」「惜しかった」だけ。確かめられる事実を書く")
            if "EXPECTED" in t or "UNKNOWN" in t: x["knowable"] = ""
            elif r["knowable"].strip() not in ("事前", "事後"): bad("knowable は 事前（発走前に分かった）/ 事後（終わってから分かった）")
            elif r["knowable"].strip() == "事前":
                if not r["evidence_at"].strip(): bad("「事前」なら、その情報を見られた時刻を evidence_at に書く")
                elif r["post_at"] and ts(r["evidence_at"], f"{i}行目 evidence_at") >= r["post_at"]: bad("evidence_at が発走後。「事後」にする")
        out.append(x)
    if E: print("記録しなかった。直してからやり直す:\n" + "\n".join("- " + e for e in E[:30]), file=sys.stderr); sys.exit(1)
    ap(a.log, out); print(f"{len(out)}レースを記録した: {a.log}")


# ---------------------------------------------------------------- 集計
def boot(v, q, reps=4000):
    """v: [(開催日, 購入, 払戻)]。開催日を単位に復元抽出した回収率の範囲"""
    D = collections.defaultdict(lambda: [0, 0])
    for d, s, p in v: D[d][0] += s; D[d][1] += p
    D = list(D.values()); R = random.Random(1); b = sorted((lambda z: sum(x[1] for x in z) / sum(x[0] for x in z))(R.choices(D, k=len(D))) for _ in range(reps)); return b[int(q * reps)], b[min(reps - 1, int((1 - q) * reps))]


def agg(v): s = sum(x[1] for x in v); h = sum(x[2] > 0 for x in v); d = len({x[0] for x in v}); return dict(n=len(v), h=h, d=d, s=s, p=sum(x[2] for x in v), roi=sum(x[2] for x in v) / s if s else None, f=flag(len(v), h, d))
def band(o): return "不明" if o is None else next(n for t, n in ((3, "3倍未満"), (5, "3〜5倍"), (10, "5〜10倍"), (20, "10〜20倍"), (50, "20〜50倍"), (1e9, "50倍以上")) if o < t)


def summary(a):
    C = [r for r in rj(a.log) if r["type"] == "case" and (not a.start or r["race_date"] >= day(a.start, "--from")) and (not a.end or r["race_date"] <= day(a.end, "--to"))]
    if not C: die("対象の記録がない")
    for r in C: r["stake"], r["payout"] = int(r["stake"]), int(r["payout"]); r["T"] = [t for t in json.loads(r["tickets"]) if t[5] != "返還"]
    C.sort(key=lambda r: (r["post_at"] or r["race_date"], r["race_key"])); B = [r for r in C if r["kind"] == "購入" and r["stake"]]; F = [r for r in C if r["kind"] == "娯楽" and r["stake"]]; P = [r for r in C if r["kind"] == "見送り"]
    ds = sorted({r["race_date"] for r in C}); print(f"# 事後検証 {ds[0]} 〜 {ds[-1]}（{len(ds)}開催日）\n\n## 収支\n")
    if B:
        T = [(r["race_date"], t[3], t[5], t) for r in B for t in r["T"]]; g = agg(T); cur = peak = dd = 0; run = mx = 0; w = 0
        for r in B:
            cur += r["payout"] - r["stake"]; peak = max(peak, cur); dd = max(dd, peak - cur); run = 0 if r["payout"] else run + 1; mx = max(mx, run); w += r["payout"] > 0
        print(f"- 購入 {len(B)}レース・{g['n']}点 / 総投資額 {g['s']:,}円 / 払戻 {g['p']:,}円 / 収支 {g['p'] - g['s']:+,}円\n- 回収率 {g['roi']:.1%}" + (lambda b: f"（95%範囲 {b[0]:.0%}〜{b[1]:.0%}）")(boot([x[:3] for x in T], .025)) * (g["f"] != "FAIL") + f" / 的中率 {w / len(B):.0%}（{w}/{len(B)}レース） / 当たったのに赤字 {sum(0 < r['payout'] < r['stake'] for r in B)}レース\n- 最大ドローダウン {dd:,}円" + (f"（資金{a.bank:,}円の{dd / a.bank:.0%}）" if a.bank else "") + f" / 最長の連続不的中 {mx}レース")
        print(f"- 分母: **{g['f']}**（{g['n']}点・的中{g['h']}・{g['d']}日）" + (" — 回収率が何%でも、実力とも不調とも言えない" if g["f"] == "FAIL" else ""))
        W = [t for r in B for t in r["T"] if t[0] == "win"]; q = [(r, [t for t in r["T"] if t[0] == "win" and t[4] is not None]) for r in B]; q = [(r, v) for r, v in q if v]
        if q:
            e = sum(sum(t[4] for t in v) for _, v in q); var = sum((lambda s: s * (1 - s))(min(1, sum(t[4] for t in v))) for _, v in q); h = sum(any(t[5] for t in v) for _, v in q); z = (h - e) / math.sqrt(var) if var > 0 else 0
            print(f"\n## 見積もりは合っていたか（単勝）\n\n- 見積もりどおりなら的中 {e:.1f}回、実際は {h}回（ずれ {z:+.1f}。±2以内は偶然の範囲" + ("）" if e >= 10 else "。見込みの的中が10回未満なので判断しない）"))
            if e >= 10 and z <= -2: print("- **勝率を高く見積もりすぎている疑い。** 配分ではなく、勝率の作り方（keiba-race-gatekeeper の fit）を見直す")
        c = [(t[3], t[2], t[6], t[4]) for t in W if t[2] and t[6]]
        if c:
            s = sum(x[0] for x in c); r_ = sum(x[0] * x[2] / x[1] for x in c) / s; y = [x for x in c if x[3] is not None]
            print(("" if q else "\n## オッズの動き（単勝）\n\n") + f"- 確定オッズは購入時の平均 {r_:.0%}（{len(c)}点）。払戻は確定オッズで決まる" + (f"\n- 見積もり期待値: 購入時 {sum(x[0] * x[3] * x[1] for x in y) / sum(x[0] for x in y):.2f} → 確定オッズで {sum(x[0] * x[3] * x[2] for x in y) / sum(x[0] for x in y):.2f}" if y else ""))
        print("\n## 判断の仕分け\n\n| タグ | 外れ | 当たり | 事前に分かった |\n|---|---|---|---|"); L = [r for r in B if not r["payout"]]; V = [r for r in B if r["payout"]]
        for k, n in TAGS.items():
            x, y = sum(k in r["tags"] for r in L), sum(k in r["tags"] for r in V)
            if x + y: print(f"| {n} | {x}（{pc(x / len(L) if L else None)}） | {y}（{pc(y / len(V) if V else None)}） | {sum(k in r['tags'] and r['knowable'] == '事前' for r in B) if k not in ('EXPECTED', 'UNKNOWN') else '—'} |")
        print("\n外れと当たりで割合が近いタグは、負けの原因とは言えない。直せるのは「事前に分かった」ものだけ。" + ("" if min(len(L), len(V)) >= 20 else f"外れ{len(L)}・当たり{len(V)}レースでは、割合の差はまだ読まない（両方20以上から）。"))
    else: print("- 購入なし")
    if F: g = agg([(r["race_date"], r["stake"], r["payout"]) for r in F]); print(f"\n娯楽枠（上の成績に含めない）: {g['n']}レース / {g['s']:,}円 → {g['p']:,}円（{g['p'] - g['s']:+,}円）")
    if P:
        print("\n## 買わなかったレース\n\n候補馬・1番人気の単勝を100円ずつ買ったと仮定した回収率（確定オッズ）。\n\n| 判定・理由 | レース | 候補あり | 候補が勝った | 候補の回収率 | 1番人気の回収率 | 分母 |\n|---|---|---|---|---|---|---|")
        S = collections.defaultdict(list)
        for r in P:
            S[f"{r['verdict']} 全体"].append(r)
            for x in r["reasons"].split("|"):
                if x: S[f"{r['verdict']}・{x}"].append(r)
        for k, v in sorted(S.items(), key=lambda x: (x[0].split("・")[0].split(" ")[0], "全体" not in x[0], -len(x[1]))):
            g = agg([(r["race_date"], 100, float(r["cand_return"])) for r in v if r["cand_return"] != ""]); f = [float(r["fav_return"]) / 100 for r in v if r["fav_return"] != ""]; print(f"| {k} | {len(v)} | {g['n']} | {g['h']} | {pc(g['roi'])} | {pc(st.fmean(f) if f else None)} | {g['f'] if g['n'] else '候補なし'} |")
        print("\n1レースごとの「取り逃がした」は数えない。見送りが間違いと言えるのは、分母がPASSで、候補の回収率が100%を超えると確かめられたときだけ。")
    if B: segs(B, P)


def segs(B, P):
    S = collections.defaultdict(list)
    for r in B:
        for t in r["T"]: x = (r["race_date"], t[3], t[5]); S[f"券種={NAME[t[0]]}"].append(x); S[f"オッズ帯={band(t[2])}"].append(x); r["tier"] and S[f"ランク={r['tier']}"].append(x)
    m = len(S); print(f"\n## 見直しの候補（{m}区分を同時に見た分、範囲を広げてある）\n\n| 区分 | 点数 | 的中 | 日数 | 回収率 | 範囲 | 扱い |\n|---|---|---|---|---|---|---|")
    for k, v in sorted(S.items()):
        g = agg(v); lo = hi = None
        if g["f"] != "FAIL": lo, hi = boot([x[:3] for x in v], max(.025 / m, 1 / 4000))
        w = "分母不足 → 記録を続ける" if g["f"] == "FAIL" else "100%を下回る → 対象外にする案を backlog へ" if hi < 1 else "100%を上回る → 確かめる案を backlog へ" if lo > 1 and g["f"] == "PASS" else "差は言えない → 変えない"
        print(f"| {k} | {g['n']} | {g['h']} | {g['d']} | {g['roi']:.0%} | {pc(lo)}〜{pc(hi)} | {w} |")
    print("\nこの表は案を出すためのもの。同じデータで見つけて同じデータで確かめたことにはしない。基準は次の開催までに変えず、backlog に入れて別の期間で検証する。")


# ---------------------------------------------------------------- 改善案
def fold(p):
    S = {}
    for r in rj(p, False):
        if r["type"] == "add": S[r["id"]] = dict(r, status="検証待ち", hist=[])
        else: S[r["id"]].update({k: v for k, v in r.items() if k in ("status", "note", "adopted_on", "tested")})
    return S


def backlog(a):
    S = fold(a.file); T = today(a)
    if a.act == "list":
        if not S: print("改善案はない"); return
        print("| # | 状態 | 対象 | 変更案 | 方向 | 根拠にした期間 | 検証 |\n|---|---|---|---|---|---|---|"); [print(f"| {i} | {r['status']} | {r['skill']} | {r['param']}: {r['old']} → {r['new']} | {r['direction']} | {r['seen'][0]}〜{r['seen'][1]} | {r.get('note', '—')} |") for i, r in S.items()]
        print("\n「採用」は使い始めたという意味で、良くなったと確かめたわけではない。" if any(r["status"].startswith("採用") for r in S.values()) else "\n「検証待ち」「検証済み」の案は、まだどの基準にも反映していない。"); return
    if a.act == "add":
        need(a, "skill param old new why direction seen_from seen_to"); s = [day(a.seen_from, "--seen-from"), day(a.seen_to, "--seen-to")]
        if a.direction not in ("厳しく", "緩く", "計算"): die("--direction は 厳しく（買う対象を減らす）/ 緩く（増やす・賭け金を上げる）/ 計算（指数や勝率の作り方）")
        if s[0] > s[1] or s[1] > T: die("--seen の期間がおかしい")
        for r in S.values():
            if (r["skill"], r["param"]) == (a.skill, a.param) and r["status"] in ("検証待ち", "検証済み"): die(f"同じ項目の案 #{r['id']} が残っている。結論を出してから次を足す")
        i = len(S) + 1; ap(a.file, [dict(type="add", id=i, date=T, skill=a.skill, param=a.param, old=a.old, new=a.new, why=a.why, direction=a.direction, seen=s)]); print(f"#{i} を検証待ちに入れた。検証には {s[0]}〜{s[1]} 以外の期間を使う。"); return
    r = S.get(a.id) or die(f"#{a.id} がない")
    if a.act == "reject": need(a, "why"); ap(a.file, [dict(type="reject", id=a.id, date=T, status="却下", note=a.why)]); print(f"#{a.id} を却下した"); return
    if a.act == "verify":
        if r["status"] != "検証待ち": die(f"#{a.id} は {r['status']}")
        if r["direction"] == "計算":
            need(a, "why eval_from eval_to"); p = [day(a.eval_from, "--eval-from"), day(a.eval_to, "--eval-to")]; ok, n = a.passed, f"{a.why}（{p[0]}〜{p[1]}、結果は自己申告）"
        else:
            need(a, "result"); J = json.loads(pathlib.Path(a.result).read_text(encoding="utf-8")) if pathlib.Path(a.result).exists() else die(f"ファイルがない: {a.result}"); p = J.get("period") or die("検証結果に期間がない。keiba-leak-and-sample-guard 1.1 以降の bets --json で作り直す")
            g = next((x for x in J["segments"] if x["segment"] == a.segment), None) or die(f"区分がない: {a.segment}（{'、'.join(x['segment'] for x in J['segments'][:8])}）"); f = [x for x in J["global_findings"] if x[0] == "FAIL"]
            ok = not f and (g["verdict"] == "採用候補" if r["direction"] == "緩く" else g["sample_flag"] != "FAIL" and g["ci"][1] < 1)
            n = f"{p[0]}〜{p[1]} {g['bets']}点 回収率{g['roi']:.0%} 分母{g['sample_flag']} {g['verdict']}" + (f"（{f[0][3]}）" if f else "")
        if p[0] <= r["seen"][1] and p[1] >= r["seen"][0]: die(f"検証期間 {p[0]}〜{p[1]} が、案の元になった期間 {r['seen'][0]}〜{r['seen'][1]} と重なる。別の期間で検証する")
        ap(a.file, [dict(type="verify", id=a.id, date=T, status="検証済み" if ok else "検証不合格", note=n)]); print(f"#{a.id}: {'検証済み' if ok else '検証不合格。基準は変えない'} — {n}"); sys.exit(0 if ok else 1)
    if a.act == "adopt":
        if r["status"] != "検証済み": die(f"#{a.id} は {r['status']}。検証済みの案だけ採用できる")
        if dt.date.fromisoformat(T).weekday() >= 5: die("土日には採用しない。開催の無い日に行う")
        for x in S.values():
            if x["skill"] == r["skill"] and x.get("adopted_on") and (dt.date.fromisoformat(T) - dt.date.fromisoformat(x["adopted_on"])).days < GAP: die(f"{r['skill']} は #{x['id']} を {x['adopted_on']} に採用したばかり。{GAP}日空けないと、どちらの効果か分からなくなる")
        ap(a.file, [dict(type="adopt", id=a.id, date=T, status="採用（効果は確認中）", adopted_on=T)]); print(f"#{a.id} を採用と記録した。{r['skill']} の {r['param']} を {r['old']} → {r['new']} に変えるのは手作業。変更日より前と後は分けて集計する。")


def need(a, ks):
    m = [k for k in ks.split() if not getattr(a, k)]
    if m: die("必要な引数がない: " + " ".join("--" + k.replace("_", "-") for k in m))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter); s = p.add_subparsers(dest="cmd", required=True)
    q = s.add_parser("collect"); [q.add_argument(x, required=True) for x in ("--db", "--out")]; q.add_argument("--from", dest="start", required=True); q.add_argument("--to", dest="end", required=True); g = q.add_mutually_exclusive_group(required=True); g.add_argument("--ledger"); g.add_argument("--bets"); [q.add_argument(x) for x in ("--gate", "--runs", "--paddock", "--watch", "--log")]
    q = s.add_parser("record"); q.add_argument("--cases", required=True); q.add_argument("--log", required=True)
    q = s.add_parser("summary"); q.add_argument("--log", required=True); q.add_argument("--from", dest="start"); q.add_argument("--to", dest="end"); q.add_argument("--bank", type=int)
    q = s.add_parser("backlog"); q.add_argument("act", choices=["add", "verify", "adopt", "reject", "list"]); q.add_argument("--file", required=True); q.add_argument("--id", type=int); q.add_argument("--segment", default="全体"); q.add_argument("--passed", action="store_true"); [q.add_argument(x) for x in ("--skill", "--param", "--old", "--new", "--why", "--direction", "--seen-from", "--seen-to", "--result", "--eval-from", "--eval-to", "--now")]
    a = p.parse_args(); globals()[a.cmd](a)


if __name__ == "__main__": main()
