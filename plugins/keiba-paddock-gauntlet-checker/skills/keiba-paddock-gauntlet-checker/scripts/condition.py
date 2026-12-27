#!/usr/bin/env python3
"""パドック・返し馬の観測を記録し、変化を整理する。標準ライブラリのみ。DBには書き込まない。

  template --db DB --race KEY --out obs.csv      観測用紙を作る（オッズ・人気・騎手は載せない）
           または --race KEY --horses 16          DBなし
  lock     --file obs.csv --out obs.lock.json [--db DB]   観測を確定する。オッズを見る前に行う
  report   --locked obs.lock.json [--db DB | --weights w.csv] [--pre pre.csv] [--odds odds.csv] --out report.csv
  review   --db DB --locked *.lock.json          結果が出た後、自分の観測が役に立ったかを数える

空欄は「見ていない」。問題なしとは扱わない。
"""
import argparse, collections, csv, datetime as dt, hashlib, json, math, pathlib, re, sqlite3, statistics as st, sys

Q = (-2, 2)
FIELDS = {  # 列: (下限, 上限, 説明)
    "coat": (*Q, "毛ヅヤ"), "muscle": (*Q, "張り・肉付き"),
    "gait_early": (*Q, "歩様 前半の周回"), "gait_late": (*Q, "歩様 後半の周回"), "hind_early": (*Q, "トモの踏み込み 前半"), "hind_late": (*Q, "トモの踏み込み 後半"),
    "tension_early": (0, 4, "緊張 前半 0眠そう 1落ち着き 2適度 3高ぶり 4制御困難"), "tension_late": (0, 4, "緊張 後半"), "sweat_early": (0, 3, "汗 前半 0なし 1うっすら 2多い 3泡汗"), "sweat_late": (0, 3, "汗 後半"),
    "mount_tension": (0, 4, "騎乗直後の緊張"), "canter_tension": (0, 4, "返し馬の緊張"), "canter_settle": (*Q, "折り合い −2引っかかる 2指示どおり"), "canter_contact": (*Q, "手綱とのコンタクト"),
    "canter_form": (*Q, "フォーム"), "canter_spirit": (*Q, "気合い乗り −2覇気なし 2前向き")}
PADDOCK = [f for f in FIELDS if not f.startswith(("canter", "mount"))]; CANTER = [f for f in FIELDS if f.startswith("canter")]
HEAD = ["race_key", "horse_no", "horse_name", *FIELDS, "usual", "note"]
META = ["observer", "observed_at", "source", "odds_seen"]
MARKS = ["", "△", "▲", "○", "◎"]
BIG = 8          # 馬体重の増減を取り上げる幅（kg）
JA = dict(CALM_TO_FIRE="落ち着き→返し馬で気合い", LOOSENED="返し馬で動きがほぐれた", SETTLED="高ぶり→落ち着いた", OVER_EXCITED="高ぶりすぎ", PULLING_HARD="力み・引っかかり", EXHAUSTED_SWEAT="発汗と動きの低下",
          FLAT="覇気がない", GAIT_WORSE="歩様が悪化", GAIT_CONCERN="歩様に不安", SWEAT_ONLY="汗だけ（ほかは変化なし）", CANTER_UNSEEN="返し馬を見ていない", PADDOCK_UNSEEN="パドックを見ていない", MOUNT_UNSEEN="騎乗直後を見ていない", USUAL="この馬のいつもの様子")
PLUS, MINUS = {"CALM_TO_FIRE", "LOOSENED", "SETTLED"}, {"OVER_EXCITED", "PULLING_HARD", "EXHAUSTED_SWEAT", "FLAT", "GAIT_WORSE"}


def die(m): print(f"エラー: {m}", file=sys.stderr); sys.exit(2)
def rd(p):
    if not pathlib.Path(p).exists(): die(f"ファイルがない: {p}")
    with open(p, encoding="utf-8-sig", newline="") as f: return list(csv.DictReader(f))
def wr(p, rows):
    with open(p, "w", encoding="utf-8-sig", newline="") as f: w = csv.DictWriter(f, rows[0]); w.writeheader(); w.writerows(rows)
def ts(s, w):
    try: t = dt.datetime.fromisoformat(s.strip().replace("/", "-"))
    except ValueError: die(f"{w}: 日時として読めない {s!r}（例 2026-12-27T15:20）")
    return t.astimezone(dt.timezone(dt.timedelta(hours=9))).replace(tzinfo=None) if t.tzinfo else t
def con(p):
    if not pathlib.Path(p).exists(): die(f"DBがない: {p}")
    d = sqlite3.connect(f"file:{pathlib.Path(p).resolve()}?mode=ro", uri=True); d.row_factory = sqlite3.Row; return d


def template(a):
    if a.db: H = [(r["horse_no"], r["horse_name"] or "") for r in con(a.db).execute("SELECT horse_no,horse_name FROM entries WHERE race_key=? AND entry_status='entered' ORDER BY horse_no", (a.race,))]
    else: H = [(i, "") for i in range(1, (a.horses or 0) + 1)]
    if not H: die("出走馬がない（--race を確認するか --horses で頭数を渡す）")
    if pathlib.Path(a.out).exists(): die(f"すでにある: {a.out}（書きかけを消さないため上書きしない）")
    wr(a.out, [dict.fromkeys(HEAD, "") | dict.fromkeys(META, "") | dict(race_key=a.race, horse_no=n, horse_name=m) for n, m in H])
    print(f"{len(H)}頭の観測用紙: {a.out}\n見ていない項目は空欄のまま。observer（見た人）・observed_at（日時）・source（現地／中継など）・odds_seen（yes/no）は、記入した馬に必要")
    for k, (l, h, t) in FIELDS.items(): print(f"- {k}: {l}〜{h} {t}")


def lock(a):
    if pathlib.Path(a.out).exists(): die(f"すでに確定済み: {a.out}（書き換えない。見直した分は別のファイルで確定する）")
    out, seen = [], set()
    for i, r in enumerate(rd(a.file), 2):
        v = {}
        for k, (l, h, _) in FIELDS.items():
            s = (r.get(k) or "").strip()
            if not s: continue
            if not re.fullmatch(r"[+-]?\d", s) or not l <= int(s) <= h: die(f"{i}行目 {k}={s!r}: {l}〜{h} の整数か空欄")
            v[k] = int(s)
        if not v and not (r.get("note") or "").strip(): continue
        for k in META:
            if not (r.get(k) or "").strip(): die(f"{i}行目 馬番{r.get('horse_no')}: {k} が空欄")
        if r["odds_seen"].lower() not in ("yes", "no"): die(f"{i}行目 odds_seen は yes か no")
        if r.get("usual", "").strip() not in ("", "いつも", "違う"): die(f"{i}行目 usual は いつも / 違う / 空欄")
        key = (r["race_key"].strip(), int(r["horse_no"]), r["observer"].strip())
        if key in seen: die(f"{i}行目: 同じ馬・同じ観測者の行が重複")
        seen.add(key); out.append(dict(race_key=key[0], horse_no=key[1], horse_name=r.get("horse_name", ""), v=v, usual=r.get("usual", "").strip(), note=r.get("note", "").strip(), observer=key[2], observed_at=ts(r["observed_at"], f"{i}行目").isoformat(), source=r["source"].strip(), odds_seen=r["odds_seen"].lower() == "yes"))
    if not out: die("記入された馬がない")
    if a.db:
        P = {r[0]: f"{r[1]}T{r[2]}:00" for r in con(a.db).execute("SELECT race_key,race_date,post_time FROM races WHERE post_time IS NOT NULL")}
        for r in out:
            r["late"] = r["observed_at"] >= P[r["race_key"]] if r["race_key"] in P else None
    J = dict(locked_at=dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).isoformat(timespec="seconds"), rows=out); J["sha256"] = digest(out)
    pathlib.Path(a.out).write_text(json.dumps(J, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{len(out)}頭の観測を確定: {a.out}（{J['locked_at']}）\nオッズを見てよいのはここから。先にオッズを見た行 {sum(r['odds_seen'] for r in out)}件")
    if any(r.get("late") for r in out): print(f"注意: 発走時刻以降の観測 {sum(bool(r.get('late')) for r in out)}件。結果を知っている可能性があり、判断にも集計にも使わない")


def digest(r): return hashlib.sha256(json.dumps(r, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
def getlock(p):
    if not pathlib.Path(p).exists(): die(f"ファイルがない: {p}")
    J = json.loads(pathlib.Path(p).read_text(encoding="utf-8"))
    if digest(J["rows"]) != J["sha256"]: die(f"{p}: 確定後に書き換えられている。使わない")
    return J["rows"]


def judge(r):
    g = r["v"].get; T, W = [], []
    def add(t, w): T.append(t); W.append(f"{JA[t]}: {w}")
    ps, cs = any(k in r["v"] for k in PADDOCK), any(k in r["v"] for k in CANTER)
    tl = g("tension_late", g("tension_early")); te = g("tension_early"); gl = g("gait_late", g("gait_early")); ge = g("gait_early"); sw = g("sweat_late", g("sweat_early")); ct, se, sp, fo = g("canter_tension"), g("canter_settle"), g("canter_spirit"), g("canter_form")
    if not ps: T.append("PADDOCK_UNSEEN")
    if g("mount_tension") is None: T.append("MOUNT_UNSEEN")
    if not cs: T.append("CANTER_UNSEEN")
    if tl is not None and tl <= 2 and sp is not None and sp >= 1 and (se is not None and se >= 0) and (ct is None or ct <= 3): add("CALM_TO_FIRE", f"パドックの緊張{tl} → 返し馬の気合い{sp:+d}、折り合い{se:+d}")
    if gl is not None and gl <= 0 and fo is not None and fo >= 1 and fo - gl >= 2: add("LOOSENED", f"歩様{gl:+d} → 返し馬のフォーム{fo:+d}")
    hi = max((x for x in (te, tl, g("mount_tension")) if x is not None), default=None)
    if hi is not None and hi >= 3 and ct is not None and ct <= 2 and (se is None or se >= 0): add("SETTLED", f"緊張{hi} → 返し馬{ct}")
    if hi is not None and hi >= 3 and "SETTLED" not in T and (hi == 4 or (te is not None and tl is not None and tl > te) or (ct is not None and ct >= 3)): add("OVER_EXCITED", "緊張の推移 " + "→".join(str(x) for x in (te, g("tension_late"), g("mount_tension"), ct) if x is not None))
    if se is not None and se <= -1 and (se == -2 or (ct or 0) >= 3 or (g("canter_contact") or 0) <= -1): add("PULLING_HARD", f"返し馬の折り合い{se:+d}" + (f"、緊張{ct}" if ct is not None else ""))
    drop = ge is not None and g("gait_late") is not None and g("gait_late") < ge
    if sw is not None and sw >= 2: add("EXHAUSTED_SWEAT", f"汗{sw}と" + ("歩様の低下" if drop else f"気合い{sp:+d}")) if drop or (sp is not None and sp <= -1) else add("SWEAT_ONLY", f"汗{sw}")
    if sp is not None and sp <= -1 and (tl is None or tl <= 1): add("FLAT", f"返し馬の気合い{sp:+d}")
    if drop and ge - g("gait_late") >= 2 or (gl is not None and gl <= -2): add("GAIT_WORSE", "歩様 " + "→".join(f"{x:+d}" for x in (ge, g("gait_late")) if x is not None))
    elif (gl is not None and gl <= -1) or (fo is not None and fo <= -1): add("GAIT_CONCERN", f"歩様{gl if gl is None else format(gl, '+d')}、返し馬のフォーム{fo if fo is None else format(fo, '+d')}".replace("None", "未観測"))
    if r["usual"] == "いつも" and {"OVER_EXCITED", "EXHAUSTED_SWEAT", "PULLING_HARD", "FLAT"} & set(T): add("USUAL", "高ぶり・汗・力み・おとなしさは普段からと記録")
    cal = lambda x: None if x is None else {0: -1, 1: .5, 2: 1, 3: -1, 4: -2}[x]
    parts = {"馬体": [g("coat"), g("muscle")], "動き": [gl, g("hind_late", g("hind_early"))], "気持ち": [cal(tl), cal(g("mount_tension"))], "返し馬": [se, g("canter_contact"), fo, sp]}
    P = {k: st.fmean(x for x in v if x is not None) for k, v in parts.items() if any(x is not None for x in v)}
    cov = len(r["v"]) / len(FIELDS); score = st.fmean(P.values()) if len(P) >= 3 and cov >= .5 else None   # 見ていない部分を平均で埋めない
    neg = MINUS & set(T); neg = {t for t in neg if t == "GAIT_WORSE"} if "USUAL" in T else neg; pos = PLUS & set(T)
    if r.get("late"): s = "対象外（発走後の記録）"
    elif "GAIT_WORSE" in neg: s = "要再確認（歩様）"
    elif neg and pos: s = "要再確認（良い面と悪い面）"
    elif neg: s = "消しサイン" if cs else "要再確認（返し馬未確認）"
    elif "GAIT_CONCERN" in T: s = "要再確認（歩様）"
    elif pos and score is not None and score >= .8 and cs: s = "買いサイン"
    elif not cs: s = "判断保留（返し馬未確認）"
    else: s = "材料なし"
    return T, W, P, score, cov, s


def weight(d, v):
    if d is None: return "増減不明"
    if abs(d) < BIG: return f"{d:+d}kg: 小さな変化"
    m, t = v.get("muscle"), max((v.get(k, 0) for k in ("tension_late", "mount_tension")), default=0); gl = v.get("gait_late", v.get("gait_early"))
    if m is None: return f"{d:+d}kg: 張りを見ておらず判断できない"
    if d > 0: return f"{d:+d}kg: " + ("張りがあり動きも良い → 充実・成長の見方" if m >= 1 and (gl or 0) >= 0 else "張りに欠ける → 余裕残りの見方" if m <= -1 else "どちらとも言えない")
    return f"{d:+d}kg: " + ("張りがなく細い → 減りすぎの見方" + ("（高ぶりもあり）" if t >= 3 else "") if m <= -1 else "張りを保つ → 絞れた見方" if m >= 1 else "どちらとも言えない")


def report(a):
    R = getlock(a.locked); W, pre, od = {}, {}, {}
    if a.db:
        for k in {r["race_key"] for r in R}:
            for x in con(a.db).execute("SELECT horse_no,horse_weight_diff FROM entries WHERE race_key=?", (k,)): W[(k, x[0])] = x[1]
    if a.weights: W.update({(r["race_key"], int(r["horse_no"])): int(r["diff"]) for r in rd(a.weights) if r["diff"].strip()})
    if a.pre:
        for r in rd(a.pre):
            if r["mark"].strip() not in MARKS: die(f"事前の印は ◎○▲△ か空欄: {r['mark']}")
            pre[(r["race_key"], int(r["horse_no"]))] = r["mark"].strip()
    if a.odds: od = {(r["race_key"], int(r["horse_no"])): float(r["odds"]) for r in rd(a.odds) if r["odds"].strip()}
    out = []
    for r in R:
        k = (r["race_key"], r["horse_no"]); T, why, P, sc, cov, s = judge(r); old = pre.get(k); new, rs = old, ""
        if a.pre:
            i = MARKS.index(old or ""); j = i
            if s.startswith(("買い", "消し")):
                if r["odds_seen"]: rs = "オッズを見た後の観測なので印は動かさない"
                elif s.startswith("買い"): j = min(i + 1, 4 if i >= 3 else 3); rs = "1段階上げる" if j != i else "これ以上は上げない"   # ◎にできるのは事前に○以上の馬だけ
                else: j = max(i - 1, 0); rs = "1段階下げる" if j != i else "もともと印なし"
            else: rs = "動かさない"
            new = MARKS[j]
        out.append(dict(race_key=k[0], horse_no=k[1], horse_name=r["horse_name"], signal=s, score="" if sc is None else f"{sc:+.1f}", coverage=f"{cov:.0%}", parts=" ".join(f"{n}{x:+.1f}" for n, x in P.items()), tags="|".join(T), reasons=" / ".join(why), weight=weight(W.get(k), r["v"]),
                        unseen="、".join(FIELDS[f][2].split(" ")[0] + (f" {FIELDS[f][2].split(' ')[1]}" if f.endswith(("early", "late")) else "") for f in FIELDS if f not in r["v"]), blind="いいえ" if r["odds_seen"] else "はい", mark_before="" if old is None else old or "無印", mark_after="" if not a.pre else new or "無印", mark_reason=rs, odds=od.get(k, ""), note=r["note"], observer=r["observer"], source=r["source"], observed_at=r["observed_at"]))
    wr(a.out, out); print(f"{len(out)}頭: {a.out}\n" + "、".join(f"{k} {n}" for k, n in collections.Counter(x["signal"] for x in out).items()))
    n = sum("CANTER_UNSEEN" in x["tags"] for x in out)
    if n: print(f"返し馬を見ていない馬 {n}頭。買い・消しの判断はしない")


def review(a):
    db = con(a.db); G = collections.defaultdict(list)
    for r in db.execute("SELECT race_key,horse_no,finish_pos,final_win_odds_x10 o FROM results WHERE data_state='final' AND abnormal NOT IN('scratched','excluded','excluded_at_start')"): G[r[0]].append(r)
    X, by = [], {}
    for k, v in G.items():
        if len(v) < 5 or not all(r["o"] for r in v): continue
        s = sum(1 / r["o"] for r in v)
        for r in v: q = (1 / r["o"] / s, bool(r["finish_pos"]) and r["finish_pos"] <= (3 if len(v) >= 8 else 2), r["o"] / 10, r["finish_pos"] == 1); X.append(q); by[(k, r["horse_no"])] = q
    if len(X) < 1000: die("オッズと成績のそろった走りが1000件以上必要（見込みを作るため）")
    X.sort(); b = max(5, min(25, len(X) // 200)); B = [X[i * len(X) // b:(i + 1) * len(X) // b] for i in range(b)]; cut = [z[-1][0] for z in B]; ex = [st.fmean(q[1] for q in z) for z in B]
    exp = lambda p: ex[next((i for i, c in enumerate(cut) if p <= c), b - 1)]
    S = collections.defaultdict(list); n = skip = miss = 0; done = set()
    for f in a.locked:
        for r in getlock(f):
            n += 1; q = by.get((r["race_key"], r["horse_no"])); key = (r["race_key"], r["horse_no"], r["observer"])
            if r["odds_seen"] or r.get("late") or key in done: skip += 1; continue
            if not q: miss += 1; continue
            done.add(key); T, _, _, _, _, s = judge(r); S["印: " + s.split("（")[0]].append(q); [S[JA[t]].append(q) for t in T if t in PLUS | MINUS | {"SWEAT_ONLY", "GAIT_CONCERN"}]
    print(f"# 観測の振り返り\n\n記録 {n}件 / 集計 {n - skip - miss}件（オッズを見た後・発走後・重複で除外 {skip}、結果なし {miss}）\n\n| 区分 | 件数 | 複勝圏 | 人気からの見込み | 市場比 | 判定 |\n|---|---|---|---|---|---|")
    m = sum(len(v) >= 100 for v in S.values()) or 1; lim = st.NormalDist().inv_cdf(1 - .025 / m)   # 区分が多いほど厳しくする
    for k, v in sorted(S.items()):
        t, e = sum(q[1] for q in v), sum(exp(q[0]) for q in v); sd = math.sqrt(sum(exp(q[0]) * (1 - exp(q[0])) for q in v)); z = (t - e) / sd if sd else 0
        print(f"| {k} | {len(v)} | {t} | {e:.1f} | {t / e if e else 0:.2f} | {'分母不足' if len(v) < 100 or t < 20 else '見込みより上' if z >= lim else '見込みより下' if z <= -lim else '差を確認できない'} |")
    print(f"\n「分母不足」「差を確認できない」の区分は、まだ当てになると言えない。判定は、並べた区分の数に合わせて厳しくしてある（基準 ±{lim:.1f}）。")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter); s = p.add_subparsers(dest="cmd", required=True)
    q = s.add_parser("template"); q.add_argument("--db"); q.add_argument("--race", required=True); q.add_argument("--horses", type=int); q.add_argument("--out", required=True)
    q = s.add_parser("lock"); q.add_argument("--file", required=True); q.add_argument("--out", required=True); q.add_argument("--db")
    q = s.add_parser("report"); q.add_argument("--locked", required=True); q.add_argument("--out", required=True); [q.add_argument(x) for x in ("--db", "--weights", "--pre", "--odds")]
    q = s.add_parser("review"); q.add_argument("--db", required=True); q.add_argument("--locked", nargs="+", required=True)
    a = p.parse_args(); globals()[a.cmd](a)


if __name__ == "__main__": main()
