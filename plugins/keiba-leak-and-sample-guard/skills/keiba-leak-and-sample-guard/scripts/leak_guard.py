#!/usr/bin/env python3
"""競馬バックテストのリーク検査と分母検査。標準ライブラリのみ。

  scan     FILE...                     SQL/Pythonを静的に検査（疑わしい書き方を探す）
  audit    --file features.csv         特徴量の表を検査（値の時点・分割・効きすぎる列）
  cutdb    --db A --out B --date D     D日より前の結果だけを残したDBのコピーを作る
  compare  --full A.csv --cut B.csv    2つのDBで作った特徴量が一致するか（リークの確認試験）
  bets     --file bets.csv --by 列     分母・偏り・回収率の検査
  split    --from D --to D ...         時系列の分割表を作る

終了コード: 0=PASS  1=FAIL  3=WARN  2=使い方の誤り
"""
import argparse, collections, csv, datetime as dt, json, math, pathlib, random, re, sqlite3, sys

CODE = {"PASS": 0, "WARN": 3, "FAIL": 1}
RANK = {"PASS": 0, "WARN": 1, "FAIL": 2}


def worst(xs): return max(xs, key=RANK.get, default="PASS")
def die(m): print(f"エラー: {m}", file=sys.stderr); sys.exit(2)


def read_csv(p):
    b = pathlib.Path(p).read_bytes()
    for enc in ("utf-8-sig", "cp932"):
        try: t = b.decode(enc); break
        except UnicodeDecodeError: pass
    else: die(f"{p}: UTF-8でもcp932でも読めない")
    rd = csv.DictReader(t.splitlines())
    rows = list(rd)
    if not rows: die(f"{p}: データ行がない")
    if any(None in r or None in r.values() for r in rows): die(f"{p}: 列数が見出しと合わない行がある")
    return rd.fieldnames, rows


def ts(s, what):
    s = (s or "").strip().replace("/", "-")
    try: return dt.datetime.fromisoformat(s).replace(tzinfo=None)
    except ValueError: die(f"{what}: 日時として読めない {s!r}（例 2026-12-27 または 2026-12-27T15:40）")


def show(finds, title, note=""):
    v = worst(f[0] for f in finds)
    print(f"# {title}: {v}\n")
    if note: print(note + "\n")
    for lv in ("FAIL", "WARN"):
        x = [f for f in finds if f[0] == lv]
        if x:
            print(f"## {lv} {len(x)}件")
            for _, rule, where, msg in x: print(f"- [{rule}] {where} — {msg}")
            print()
    if not finds: print("指摘なし")
    return CODE[v]


# ------------------------------------------------------------------ scan
RULES = [  # (判定, 名前, 正規表現, 説明)
    ("FAIL", "future-row", r"\bLEAD\s*\(|\.shift\(\s*(?:periods\s*=\s*)?-\s*\d|\.diff\(\s*-\s*\d|\bnext_(?:race|finish|odds)|次走", "次の行・次走を参照している"),
    ("FAIL", "random-split", r"\btrain_test_split\s*\((?![^)]*shuffle\s*=\s*False)|\b(?:Stratified|Group|Repeated|StratifiedGroup)?KFold\s*\(|\bShuffleSplit\s*\(", "時系列を無視した分割。未来のレースで学習してしまう"),
    ("FAIL", "backfill", r"\.bfill\(|\.backfill\(|method\s*=\s*['\"]b(?:ack)?fill|direction\s*=\s*['\"](?:forward|nearest)", "欠損や結合を未来の値で埋めている"),
    ("FAIL", "centered-window", r"center\s*=\s*True|\bFOLLOWING\b", "移動窓が未来の行を含む"),
    ("WARN", "final-value", r"\bfinal_(?:win_odds|place_low|popularity)\w*|確定(?:単勝|複勝)?オッズ|\bpayout_yen\b|\bpayouts\b|払戻", "確定後の値。評価には使えるが、特徴量・買い目の条件には使えない"),
    ("WARN", "result-value", r"\bfinish_pos\b|\btime_x10\b|\blast3f\w*|\bcorner[1-4]\b|\bv_final_results\b|確定着順|上がり3F|通過順", "レース結果の値。対象レースより前の日のものに限られているか確認する"),
    ("WARN", "inclusive-date", r"(?:race_date|race_datetime|observed_at|日付)\w*[\]'\"]*\s*<=", "当日・同時刻を含む比較。対象レース自身や同日の結果が入る"),
    ("WARN", "final-going", r"status\s*=+\s*['\"]final['\"]", "確定の馬場状態。発走前の予想では provisional と観測時刻を使う"),
    ("WARN", "raw-odds-table", r"\bodds_snapshots\b", "発走時刻との比較が必要。v_prerace_odds なら発走前だけに絞られている"),
    ("WARN", "fit-before-split", r"\.fit_transform\s*\(|\.fit\s*\(\s*(?:df|X|data|all\w*)\s*[,)]", "分割前の全データで学習・標準化していないか確認する"),
    ("WARN", "whole-group-agg", r"groupby\([^)]*\)[^\n]*\.(?:transform|agg|mean|sum|count)\(|\.expanding\(|\.rolling\(|\.cum(?:sum|count|max|min)\(", "集計に対象レース自身・未来の行が入らないか確認する（shift(1) や日付条件）"),
    ("WARN", "encoder", r"TargetEncoder|target_encod|LeaveOneOutEncoder", "目的変数を使う符号化。学習期間の中だけで作る"),
    ("WARN", "current-time", r"\bCURRENT_DATE\b|\bCURRENT_TIMESTAMP\b|date\(\s*'now'|datetime\.now\(|date\.today\(", "実行日を基準にしている。過去のレースでは未来まで含む"),
]
DATEBOUND = re.compile(r"(?:race_date|race_datetime)\w*[\]'\"]*\s*<(?!=)|<\s*[\w.]*race_date", re.I)


def scan(a):
    F = []
    for p in a.files:
        try: text = pathlib.Path(p).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e: die(f"{p}: {e}")
        name = pathlib.Path(p).name
        bounded = bool(DATEBOUND.search(text))
        used_result = False
        for n, line in enumerate(text.splitlines(), 1):
            code = re.split(r"--\s|(?<!['\"])#\s", line, maxsplit=1)[0]
            ok = re.search(r"leak-ok:\s*(\S.*)", line)
            for lv, rule, rx, msg in RULES:
                if re.search(rx, code, re.I if rule not in ("random-split",) else 0):
                    if rule == "result-value": used_result = True
                    # 理由が書いてあっても消さない。FAILをWARNに下げて残す
                    if ok: F.append(("WARN", rule, f"{name}:{n}", f"{msg}（作者の説明: {ok[1].strip()}。説明が正しいか確認する）"))
                    else: F.append((lv, rule, f"{name}:{n}", msg))
        if used_result and not bounded:
            F.append(("FAIL", "no-date-bound", name, "結果の値を使っているのに「対象レースの日付より前」の条件が見当たらない"))
    return show(F, "静的検査", "書き方から疑わしい箇所を探すだけで、指摘なしはリークなしの証明ではない。cutdb と compare で確かめる。")


# ------------------------------------------------------------------ audit
BANNED = re.compile(r"final_|payout|払戻|確定|finish|着順|time_x10|走破|last3f|上がり|corner|通過|margin|着差|abnormal|crossing|next_|次走", re.I)
PAST = re.compile(r"prev|past|last_?\d*_?(?:race|avg|mean)|前走|過去|近\d走|平均|avg|mean|rate|率|hist", re.I)


def fnum(s):
    try:
        v = float(s); return v if math.isfinite(v) else None
    except (TypeError, ValueError): return None


def audit(a):
    cols, rows = read_csv(a.file)
    for c in ("race_key", a.time, a.target):
        if c not in cols: die(f"列がない: {c}（--time / --target で指定できる）")
    F = []
    asof = [c for c in cols if c == "as_of" or c.endswith("__as_of")]
    skip = {"race_key", "horse_no", "horse_id", a.time, a.target, "split"} | set(asof) | set(a.ignore)
    feats = [c for c in cols if c not in skip]
    for r in rows: r["_t"] = ts(r[a.time], a.time)
    if any(re.fullmatch(r"\d{4}-\d\d-\d\d", r[a.time].strip().replace("/", "-")) for r in rows):
        F.append(("WARN", "no-post-time", a.time, "発走時刻がない行がある。当日の値が発走前か判定できない（日付の0時として厳しめに比較）"))
    for c in feats:
        if BANNED.search(c):
            F.append(("WARN" if PAST.search(c) else "FAIL", "column-name", c, "結果・確定値を思わせる列名" + ("（過去走の集計なら元の日付条件を確認）" if PAST.search(c) else "。特徴量から外す")))
    if not asof:
        F.append(("WARN", "no-as-of", "全列", "各値の元データの最新時刻（as_of 列）がなく、時点を値から確認できない"))
    for c in asof:
        late = [r for r in rows if r[c].strip() and ts(r[c], c) >= r["_t"]]
        blank = sum(not r[c].strip() for r in rows)
        if late: F.append(("FAIL", "as-of-late", c, f"{len(late)}/{len(rows)}行で発走時刻以降の情報。例 {late[0]['race_key']}: {late[0][c]} ≥ {late[0][a.time]}"))
        if blank: F.append(("WARN", "as-of-blank", c, f"{blank}行で空欄（過去データなしの馬なら正常）"))
    if "split" in cols:
        by, rng = collections.defaultdict(set), {}
        for r in rows:
            by[r["race_key"]].add(r["split"])
            lo, hi = rng.get(r["split"], (r["_t"].date(),) * 2)
            rng[r["split"]] = (min(lo, r["_t"].date()), max(hi, r["_t"].date()))
        x = [k for k, v in by.items() if len(v) > 1]
        if x: F.append(("FAIL", "race-in-two-splits", "split", f"{len(x)}レースが複数の分割にまたがる。例 {x[0]}"))
        order = [s for s in ("train", "valid", "test") if s in rng]
        for p, q in zip(order, order[1:]):
            if rng[p][1] >= rng[q][0]: F.append(("FAIL", "split-order", f"{p}→{q}", f"{p}の最終日 {rng[p][1]} が {q}の初日 {rng[q][0]} 以降"))
        odd = set(rng) - {"train", "valid", "test"}
        if odd: F.append(("WARN", "split-name", "split", f"順序を確認できない分割名: {sorted(odd)}"))
    # 1列だけで勝ち馬を当てすぎる列を探す
    races = collections.defaultdict(list)
    for r in rows: races[r["race_key"]].append(r)
    good = [g for g in races.values() if len(g) >= 5 and sum(fnum(r[a.target]) == 1 for r in g) == 1]
    for c in feats:
        for sign, word in ((1, "最大"), (-1, "最小")):
            n = hit = 0
            for g in good:
                v = [(sign * x, fnum(r[a.target])) for r in g if (x := fnum(r[c])) is not None]
                if len(v) < 5: continue
                m = max(x for x, _ in v); top = [t for x, t in v if x == m]
                if len(top) == 1: n += 1; hit += top[0] == 1
            if n >= a.min_races and hit / n > a.max_top1:
                F.append(("FAIL" if hit / n > 0.8 else "WARN", "too-good", c, f"レース内で{word}の馬が {hit/n:.0%} 勝っている（{n}レース）。1番人気でも3割台なので、結果の混入を疑う"))
        w = [r for r in rows if fnum(r[a.target]) == 1]; l = [r for r in rows if fnum(r[a.target]) == 0]
        if len(w) >= 100 and len(l) >= 100:
            d = sum(not r[c].strip() for r in w) / len(w) - sum(not r[c].strip() for r in l) / len(l)
            if abs(d) > 0.2: F.append(("WARN", "missing-pattern", c, f"欠損率が勝ち馬と他馬で {abs(d):.0%} 違う。結果が決まってから埋まる列の疑い"))
    if len(good) < a.min_races:
        F.append(("WARN", "few-races", a.target, f"1着馬が1頭のレースが{len(good)}件しかなく、効きすぎる列の検査ができない（{a.min_races}件必要）"))
    return show(F, "特徴量の検査", f"{len(rows)}行 / {len(races)}レース / 特徴量 {len(feats)}列")


# ------------------------------------------------------------------ cutdb / compare
def cutdb(a):
    d = ts(a.date, "--date").date().isoformat()
    if not pathlib.Path(a.db).exists(): die(f"DBがない: {a.db}")
    if pathlib.Path(a.out).exists(): die(f"すでにある: {a.out}（上書きしない）")
    src = sqlite3.connect(f"file:{pathlib.Path(a.db).resolve()}?mode=ro", uri=True)
    db = sqlite3.connect(a.out); src.backup(db); src.close()
    have = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    miss = {"races", "entries", "results", "payouts", "odds_snapshots", "track_conditions"} - have
    if miss: db.close(); pathlib.Path(a.out).unlink(); die(f"keiba-data-ingestion のDBではない（ない表: {sorted(miss)}）")
    late = "SELECT race_key FROM races WHERE race_date >= ?"
    out = {}
    for t, w in (("results", f"race_key IN ({late})"), ("payouts", f"race_key IN ({late})"),
                 ("odds_snapshots", f"race_key IN ({late}) AND observed_at >= (SELECT race_date||'T'||coalesce(post_time,'00:00')||':00' FROM races r WHERE r.race_key=odds_snapshots.race_key)"),
                 ("track_conditions", "race_date >= ? AND status='final'"),
                 ("entries", "race_key IN (SELECT race_key FROM races WHERE race_date > ?)"),
                 ("odds_snapshots ", "race_key IN (SELECT race_key FROM races WHERE race_date > ?)"),
                 ("track_conditions ", "race_date > ?"), ("races", "race_date > ?")):
        out[t.strip()] = out.get(t.strip(), 0) + db.execute(f"DELETE FROM {t} WHERE {w}", (d,)).rowcount
    # 原文や食い違いの記録からも結果が読めるので空にする
    for t in ("quarantine", "conflicts", "anomalies"):
        if t in have: db.execute(f"DELETE FROM {t}")
    db.commit(); db.execute("VACUUM"); db.close()
    print(f"作成: {a.out}\n{d} の出馬表と発走前の情報は残し、{d} 以降の結果・払戻・確定馬場と、翌日以降のレースを消した")
    print("削除: " + ", ".join(f"{k} {v}行" for k, v in out.items()))
    print(f"このDBで {d} のレースの特徴量を作り、元のDBで作ったものと compare で比べる")
    return 0


def compare(a):
    c1, r1 = read_csv(a.full); c2, r2 = read_csv(a.cut)
    keys = a.key
    for k in keys:
        if k not in c1 or k not in c2: die(f"キー列がない: {k}")
    F = []
    if set(c1) != set(c2): F.append(("FAIL", "columns", "見出し", f"片方だけの列: {sorted(set(c1) ^ set(c2))}"))
    def idx(rows, name):
        d = {tuple(r[k] for k in keys): r for r in rows}
        if len(d) != len(rows): die(f"{name}: キーが重複している。--key を確認")
        return d
    A, B = idx(r1, a.full), idx(r2, a.cut)
    both = A.keys() & B.keys()
    if not both: die("共通の行がない。同じレースの特徴量を渡しているか確認")
    only = len(A.keys() ^ B.keys())
    if only: F.append(("WARN", "rows", "行", f"片方にしかない行 {only}件（対象日のレースだけに絞ってから比べる）"))
    for c in [c for c in c1 if c in c2 and c not in keys]:
        bad = []
        for k in both:
            x, y = A[k][c].strip(), B[k][c].strip()
            fx, fy = fnum(x), fnum(y)
            same = math.isclose(fx, fy, rel_tol=1e-6, abs_tol=1e-9) if fx is not None and fy is not None else x == y
            if not same: bad.append((k, x, y))
        if bad:
            k, x, y = sorted(bad)[0]
            F.append(("FAIL", "leak-confirmed", c, f"{len(bad)}/{len(both)}行で値が変わる。例 {'/'.join(k)}: 全データ {x or '空'} → 切断後 {y or '空'}。当日以降の結果に依存している"))
    return show(F, "切断比較", f"共通 {len(both)}行。対象日以降の結果を消しても値が同じなら、その日の特徴量は未来の結果に依存していない。")


# ------------------------------------------------------------------ bets
def drawdown(days):
    cum = peak = dd = 0
    for _, s, p in days:
        cum += p - s; peak = max(peak, cum); dd = max(dd, peak - cum)
    return dd


def boot(days, reps, rng):
    """開催日を単位に復元抽出。同じ日の馬券は互いに独立とみなせないため。"""
    pairs, k = [(s, p) for _, s, p in days], len(days)
    out = []
    for _ in range(reps):
        z = rng.choices(pairs, k=k)
        s = sum(x[0] for x in z); out.append(sum(x[1] for x in z) / s)
    out.sort(); return out


def bets(a):
    cols, rows = read_csv(a.file)
    for c in ["race_date", "race_key", "stake", "payout"] + a.by:
        if c not in cols: die(f"列がない: {c}")
    G, before, refund = [], 0, 0
    start = ts(a.eval_from, "--eval-from").date() if a.eval_from else None
    for i, r in enumerate(rows, 2):
        s, p = fnum(r["stake"]), fnum(r["payout"])
        if s is None or p is None or s <= 0 or p < 0: die(f"{i}行目: stake / payout が不正（外れは payout=0 と書く。空欄を外れとみなさない）")
        r["_d"] = ts(r["race_date"], f"{i}行目 race_date").date()
        r["_s"], r["_p"] = s, p
        if r.get("refunded", "").strip() in ("1", "true", "TRUE"): refund += 1; continue
        if start and r["_d"] < start: before += 1; continue
        G.append(r)
    if a.eval_to:
        end = ts(a.eval_to, "--eval-to").date(); G = [r for r in G if r["_d"] <= end]
    if not G: die("評価対象の馬券がない")
    glob = []
    if not start: glob.append(("WARN", "eval-period", "期間", "--eval-from がない。条件を決めるのに使った期間が混ざっている可能性があり、回収率を実力とは言えない"))
    if a.tried is None: glob.append(("WARN", "tried-unknown", "試行数", "試した条件の数（--tried）が不明。表に出ている数だけで補正した"))
    if a.selected_by == "final-odds": glob.append(("FAIL", "final-odds-selection", "選び方", "確定オッズで買い目を選んでいる。発走前には分からないので再現できない"))
    if a.selected_by == "unknown": glob.append(("WARN", "selection-unknown", "選び方", "買い目の条件に使ったオッズの時点が不明（--selected-by）"))
    if a.reused_test: glob.append(("FAIL", "test-reused", "期間", "この評価期間を見て条件を直している。新しい期間で評価し直すまで採用しない"))
    dflt = {"min_bets": 100, "min_hits": 20, "min_days": 20, "ok_bets": 500, "ok_hits": 50, "ok_days": 50}
    ch = {k: getattr(a, k) for k, v in dflt.items() if getattr(a, k) != v}
    if ch: glob.append(("WARN", "threshold-changed", "基準", f"既定値から変更: {ch}（既定 { {k: dflt[k] for k in ch} }）"))
    seg = collections.defaultdict(list)
    for r in G: seg[" / ".join(f"{c}={r[c]}" for c in a.by) or "全体"].append(r)
    m = max(len(seg), a.tried or 0)
    rng, out = random.Random(a.seed), []
    for name, g in seg.items():
        by = collections.defaultdict(lambda: [0, 0])
        for r in g: by[r["_d"]][0] += r["_s"]; by[r["_d"]][1] += r["_p"]
        days = [(d, *by[d]) for d in sorted(by)]
        n, S, P = len(g), sum(r["_s"] for r in g), sum(r["_p"] for r in g)
        hits = sorted((r["_p"] for r in g if r["_p"] > 0), reverse=True)
        h, roi = len(hits), P / S
        why, flag = [], []
        for v, lo, ok, w in ((n, a.min_bets, a.ok_bets, "点数"), (h, a.min_hits, a.ok_hits, "的中"), (len(days), a.min_days, a.ok_days, "開催日")):
            if v < lo: flag.append("FAIL"); why.append(f"{w}{v}<{lo}")
            elif v < ok: flag.append("WARN"); why.append(f"{w}{v}<{ok}")
        if h == n and n >= 10: flag.append("FAIL"); why.append("全部的中（外れ馬券が抜けている疑い）")
        flag = worst(flag)
        top = hits[0] / P if P else 0
        ex = (P - sum(hits[:3])) / S
        yr = collections.defaultdict(lambda: [0, 0])
        for d, s, p in days: yr[d.year][0] += s; yr[d.year][1] += p
        yrs = {y: p / s for y, (s, p) in sorted(yr.items())}
        bias = []
        if P and top > 0.2: bias.append(f"最高配当1本が払戻の{top:.0%}")
        if roi > 1 and ex <= 1: bias.append(f"上位3本を除くと{ex:.0%}")
        if P and max(p for _, _, p in days) / P > 0.2: bias.append("1日の払戻が全体の20%超")
        if len(yrs) > 1 and roi > 1 and sum(v > 1 for v in yrs.values()) <= len(yrs) / 2: bias.append("100%超の年が半分以下")
        lo = hi = pv = None
        if flag != "FAIL":
            b = boot(days, a.reps, rng); lo, hi = b[int(.025 * a.reps)], b[int(.975 * a.reps) - 1]
            pv = (sum(x <= 1 for x in b) + 1) / (a.reps + 1)
        out.append(dict(segment=name, sample_flag=flag, reasons=why, bias=bias, bets=n, hits=h, days=len(days), roi=roi, ci=[lo, hi], p=pv,
                        roi_ex_top3=ex, top_share=top, max_drawdown=drawdown(days), stake=S, years=yrs))
    # Holm補正: たくさん試した中の一番良いものは、偶然でも高く見える
    prev = 0
    for i, o in enumerate(sorted((o for o in out if o["p"] is not None), key=lambda o: o["p"])):
        prev = o["p_adj"] = min(1, max(prev, o["p"] * (m - i)))
    gv = worst(g[0] for g in glob)
    for o in out:
        ok = o["sample_flag"] == "PASS" and o["roi"] > 1 and o.get("p_adj", 1) < .05 and not o["bias"]
        o["verdict"] = ("分母不足（採用不可）" if o["sample_flag"] == "FAIL" else "100%超の根拠なし" if o["roi"] <= 1 else
                        "採用候補" if ok and gv == "PASS" else "数値は良いが前提に問題" if ok else "参考値（要警戒）")
    out.sort(key=lambda o: (RANK[o["sample_flag"]], -o["roi"]))
    v = worst([gv] + [o["sample_flag"] for o in out] + ["WARN" for o in out if o["bias"]])
    print(f"# 分母・回収率の検査: {v}\n")
    print(f"- 評価 {min(r['_d'] for r in G)} 〜 {max(r['_d'] for r in G)} / {len(G)}点（評価期間より前を除外 {before}点、返還を除外 {refund}点）")
    print(f"- 補正に使った試行数 {m} / 分母の判定 " + "、".join(f"{k} {sum(o['sample_flag'] == k for o in out)}" for k in CODE))
    for lv, rule, _, msg in glob: print(f"- **{lv}** [{rule}] {msg}")
    pc = lambda x: "—" if x is None else f"{x:.0%}"
    print("\n| 条件 | 分母 | 結論 | 点数 | 的中 | 日数 | 回収率 | 95%範囲 | 補正p | 上位3本除く | 最大DD |\n|---|---|---|---|---|---|---|---|---|---|---|")
    for o in out[:a.top]:
        print(f"| {o['segment']} | {o['sample_flag']} | {o['verdict']} | {o['bets']} | {o['hits']} | {o['days']} | {pc(o['roi'])} | {pc(o['ci'][0])}〜{pc(o['ci'][1])} | "
              f"{'—' if o['p'] is None else format(o['p_adj'], '.3f')} | {pc(o['roi_ex_top3'])} | {o['max_drawdown']:,.0f} |")
    if len(out) > a.top: print(f"\nほか {len(out) - a.top} 条件（--json に全件）")
    print("\n## 採用しない条件と理由")
    ng = [o for o in out if o["verdict"] != "採用候補"]
    for o in ng[:a.top]: print(f"- {o['segment']}: {o['verdict']}" + (f" — {'、'.join(o['reasons'] + o['bias'])}" if o["reasons"] + o["bias"] else ""))
    if not ng: print("- なし")
    if a.json:
        for o in out: o["years"] = {str(k): x for k, x in o["years"].items()}
        pathlib.Path(a.json).write_text(json.dumps(dict(status=v, tried=m, period=[str(min(r["_d"] for r in G)), str(max(r["_d"] for r in G))], selected_by=a.selected_by, global_findings=glob, segments=out), ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"\n全件: {a.json}")
    return CODE[v]


# ------------------------------------------------------------------ split
def addm(d, m):
    y, mo = divmod(d.year * 12 + d.month - 1 + m, 12); return dt.date(y, mo + 1, 1)


def split(a):
    s, e = ts(a.start, "--from").date(), ts(a.end, "--to").date()
    if s.day != 1: die("--from は月初にする")
    if min(a.train, a.test, a.valid + 1, a.final + 1) < 1: die("月数は正の数にする")
    day = dt.timedelta(1); stop = addm(dt.date(e.year, e.month, 1), 1 if (e + day).day == 1 else 0)  # 端数の月は使わない
    last = addm(stop, -a.final); rows, i = [], 0
    while True:
        t0 = s if a.expanding else addm(s, i * a.test)
        v0 = addm(s, a.train + i * a.test); x0 = addm(v0, a.valid); x1 = addm(x0, a.test)
        if x1 > last: break
        i += 1
        rows.append([i, t0, v0 - day * (1 + a.gap), v0 if a.valid else "", x0 - day * (1 + a.gap) if a.valid else "", x0, x1 - day])
    if not rows: die("期間が短く、1回分も作れない")
    w = csv.writer(sys.stdout)
    w.writerow("fold train_from train_to valid_from valid_to test_from test_to".split()); w.writerows(rows)
    if a.final: w.writerow(["final", s, last - day * (1 + a.gap), "", "", last, stop - day])
    print(f"# {len(rows)}回。" + (f"final は条件が全部決まってから1回だけ使う。" if a.final else "最後まで触らない期間（--final）がない。"), file=sys.stderr)
    return 0


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    s = p.add_subparsers(dest="cmd", required=True)
    q = s.add_parser("scan"); q.add_argument("files", nargs="+")
    q = s.add_parser("audit"); q.add_argument("--file", required=True); q.add_argument("--time", default="race_datetime")
    q.add_argument("--target", default="is_win", help="1着=1、それ以外=0 の列"); q.add_argument("--ignore", nargs="*", default=[], help="特徴量ではない列")
    q.add_argument("--max-top1", type=float, default=.5); q.add_argument("--min-races", type=int, default=100)
    q = s.add_parser("cutdb"); q.add_argument("--db", required=True); q.add_argument("--out", required=True); q.add_argument("--date", required=True)
    q = s.add_parser("compare"); q.add_argument("--full", required=True); q.add_argument("--cut", required=True)
    q.add_argument("--key", nargs="+", default=["race_key", "horse_no"])
    q = s.add_parser("bets"); q.add_argument("--file", required=True); q.add_argument("--by", nargs="*", default=[])
    q.add_argument("--eval-from"); q.add_argument("--eval-to"); q.add_argument("--tried", type=int, help="捨てたものも含め、試した条件の総数")
    q.add_argument("--selected-by", choices=["snapshot", "final-odds", "no-odds", "unknown"], default="unknown", help="買い目を選ぶのに使ったオッズ")
    q.add_argument("--reused-test", action="store_true", help="評価期間の結果を見て条件を直した")
    for k, v in (("min-bets", 100), ("min-hits", 20), ("min-days", 20), ("ok-bets", 500), ("ok-hits", 50), ("ok-days", 50), ("reps", 10000), ("seed", 1), ("top", 30)):
        q.add_argument("--" + k, type=int, default=v)
    q.add_argument("--json")
    q = s.add_parser("split"); q.add_argument("--from", dest="start", required=True); q.add_argument("--to", dest="end", required=True)
    for k, v in (("train", 36), ("valid", 6), ("test", 6), ("final", 6)): q.add_argument("--" + k, type=int, default=v, help="月数")
    q.add_argument("--gap", type=int, default=0, help="境目に空ける日数"); q.add_argument("--expanding", action="store_true", help="学習開始を固定する")
    a = p.parse_args()
    sys.exit(globals()[a.cmd](a))


if __name__ == "__main__": main()
