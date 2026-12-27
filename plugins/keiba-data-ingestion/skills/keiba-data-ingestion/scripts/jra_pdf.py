#!/usr/bin/env python3
"""JRA公式「年度別全成績」PDF（1開催日1ファイル）を読み取り、取り込み用のCSVにする。

  python3 jra_pdf.py PDFまたはフォルダ ... --out 出力フォルダ [--db keiba.db]

pypdfium2 が必要（pip install pypdfium2）。PDFの自動ダウンロードはしない。
--db を付けると、続けて keiba_ingest.py で取り込む。検査に通らないレースは書き出さず、理由を errors.csv に残す。
"""
import argparse, collections, csv, pathlib, re, sqlite3, subprocess, sys, unicodedata

COURSE = dict(zip("札幌 函館 福島 新潟 東京 中山 中京 京都 阪神 小倉".split(), [f"{i:02d}" for i in range(1, 11)]))
CLASS = dict(新馬="15", 未勝利="11", **{"1勝": "23", "2勝": "43", "3勝": "67", "OP": "147", "G3": "163", "G2": "179", "G1": "195"})
RIGHT, LEFT = 411.0, 21.0      # 1ページに2レース。右側のレースの横位置のおよそのずれと、見出しの左端の基準
Z = lambda s: unicodedata.normalize("NFKC", s)


class Bad(Exception): pass


def pages(path):
    try: import pypdfium2 as P, pypdfium2.raw as R
    except ImportError: sys.exit("pypdfium2 が必要です: pip install pypdfium2")
    d = P.PdfDocument(str(path))
    for p in d:
        t, h, out = p.get_textpage(), p.get_height(), []
        for j in range(t.count_chars()):
            c = R.FPDFText_GetUnicode(t, j)
            if c in (0, 10, 13, 32): continue
            l, b, r, u = t.get_charbox(j); out.append((chr(c), l, h - (u + b) / 2))      # 文字、左端、縦の中心
        yield out


def lines(C, tol=2.6):
    """縦位置の近い文字をまとめる。桁区切りの読点は位置がずれるので先に除く"""
    out = []
    for c in sorted((c for c in C if c[0] != "，"), key=lambda c: c[2]):
        if out and c[2] - out[-1][0] <= tol: out[-1][1].append(c)
        else: out.append([c[2], [c]])
    return [(y, sorted(v, key=lambda c: c[1])) for y, v in out]


def text(C): return "".join(c[0] for c in sorted(C, key=lambda c: c[1]))
def box(C, x0, x1, y0, y1): return [c for c in C if x0 <= c[1] < x1 and y0 <= c[2] < y1]
def yen(s): return [int(x) for x in re.findall(r"(\d+)円", s)]


def order(C):
    """コーナー通過順の1ブロック → {馬番: 順位}。（ ）内は同じ順位。先頭の組だけは「・」の付いた馬（無ければ最初の馬）を1番手とする"""
    G, cur, num, inp, last, mark = [], [], "", False, 0, [c[1] for c in C if c[0] in "・*＊"]
    def end():
        nonlocal num
        if num: cur.append((int(num), last)); num = ""
    for ch, x, _ in sorted(C, key=lambda c: c[1]):
        if ch.isdigit():
            if not num: last = x
            num += Z(ch); continue
        if ch in "・*＊": continue
        end()
        if ch == "（": 
            if cur: G.append(cur); cur = []
            inp = True
        elif ch == "）": G.append(cur); cur = []; inp = False
        elif not inp and cur: G.append(cur); cur = []
    end()
    if cur: G.append(cur)
    P, n = {}, 1
    for i, g in enumerate(g for g in G if g):
        lead = None
        if i == 0 and len(g) > 1: lead = min(g, key=lambda h: min((abs(h[1] + 1.5 - m) for m in mark), default=0 if h is g[0] else 1))[0]
        for h, _ in g: P[h] = n if lead is None or h == lead else n + 1
        n += len(g)
    return P


def race(C):
    """1レース分の文字 → 取り込み用の行"""
    L = lines(C, 3.6); hd = None
    for i, (y, v) in enumerate(L):
        m = re.match(r"\d{5}(\d+)月(\d+)日(.*?)[（(](\d{4})年(\d+)(\D+?)[）)]第(\d+)日第(\d+)競走", Z(text([c for c in v if c[1] < 250])))
        if m: hd = (y, m); break
    if not hd: raise Bad("見出しが読めない")
    x0 = min(c[1] for c in C if abs(c[2] - hd[0]) < 4 and c[0].isdigit()); C = [(c, x - x0 + LEFT, y) for c, x, y in C]     # 見出しの左端で横位置を合わせる
    y0, m = hd; mo, da, cond, yr, kai, place, ni, no = m.groups()
    if place not in COURSE: raise Bad(f"競馬場 {place!r}")
    key = f"{yr}-{COURSE[place]}-{int(kai):02d}-{int(ni):02d}-{int(no):02d}"; date = f"{yr}-{int(mo):02d}-{int(da):02d}"
    try:
        stop = min(c[2] for c in C if c[0] == "売" and c[1] < 30 and c[2] > y0 + 60)
        dist = int(re.sub(r"\D", "", Z(text(box(C, 377, 402, y0 - 5, y0 + 5)))))
        title = Z(text(box(C, 246, 361, y0 - 6, y0 + 5))); trk = Z(text(box(C, 340, 421, y0 + 5, y0 + 16))); trk = trk[trk.rfind("("):]
        pt = re.search(r"発走(\d+)時(\d+)分", Z(text(box(C, 19, 75, y0 + 5, y0 + 16)))); post = f"{int(pt[1]):02d}:{pt[2]}"
    except (ValueError, TypeError): raise Bad("距離・発走時刻・表の位置が読めない")
    jump = "障害" in title or "障害" in trk; surf = "jump" if jump else "dirt" if "ダート" in trk else "turf" if "芝" in trk else None
    if not surf: raise Bad(f"芝ダートが読めない {trk!r}")
    R = []
    for y in sorted({round(c[2], 1) for c in box(C, 110, 122, y0 + 25, stop) if c[0] in "牡牝" or not c[0].isprintable() or c[0] in "騸騙セせ"}):
        if R and y - R[-1] < 5: continue
        if re.search(r"\d", text(box(C, 28, 38.5, y - 3.6, y + 3.6))): R.append(y)
    if not R: raise Bad("馬の行がない")
    info = "".join(Z(text(v)) for yy, v in lines(box(C, 19, 330, y0 + 14, R[0] - 5))); g = re.search(r"\((G[I]+|L)\)", title.replace("Ｊ・", ""))
    q = re.search(r"新馬|未勝利|[123]勝クラス", title) or re.search(r"[123]勝クラス", info); cls = {"GI": "G1", "GII": "G2", "GIII": "G3", "L": "OP"}[g[1]] if g else q[0].replace("クラス", "") if q else "OP"
    wx = re.search(r"(小雨|小雪|晴|曇|雨|雪)", cond); go = re.search(r"(不良|稍重|重|良)", cond)
    rows, pos, last, prev, warn = [], 0, None, 0, []
    for i, y in enumerate(R):
        b = lambda x0, x1, up=3.6, dn=3.6: Z(text(box(C, x0, x1, y - up, y + dn))); d = lambda s: re.sub(r"\D", "", s)
        n = d(b(28, 38.5)); fr = d(b(19, 28)); sa = b(110, 122); nm = re.sub(r"[^\wー・’'．.]", "", b(48, 110)).strip("."); mk = b(148, 156.5)
        sex = "牡" if "牡" in sa else "牝" if "牝" in sa else "せん"; age = d(sa); w = b(131, 140 if re.search(r"[▲△☆◇★▽]", mk) else 149, 4, 5)
        w = re.search(r"\d\d(\.5)?", w.replace(" ", "")); hw = d(b(309, 321)); sg = re.search(r"([+\-−±])(\d*)", b(320.5, 336)); tz = b(336, 383); od = re.search(r"\d+\.\d", b(383, 402.5))
        t = re.search(r"(?:(\d):)?(\d\d)\.(\d)", tz); st_ = next((v for k, v in {"取消": "scratched", "除外": "excluded", "中止": "stopped", "失格": "disqualified"}.items() if k in tz), "normal")
        if st_ == "excluded": st_ = "excluded_at_start"
        if not (n and nm and age and w): raise Bad(f"{i + 1}行目の馬が読めない（馬番{n!r} 馬名{nm!r} 年齢{age!r} 斤量{w and w[0]!r}）")
        if st_ == "normal":
            if t: tm = int(t[1] or 0) * 600 + int(t[2]) * 10 + int(t[3])
            elif "〃" in tz and last: tm = last
            else: raise Bad(f"{n}番のタイムが読めない {tz!r}")
            if last and tm < last: warn.append(f"{n}番のタイムが前の馬より速い（降着の可能性）")
            prev += 1; pos = pos if "同着" in tz else prev; last = tm
        rows.append(dict(no=int(n), fr=fr, nm=nm, sex=sex, age=int(age), w=w[0], hw=hw, dw="" if not hw or not sg else "0" if sg[1] == "±" else ("-" if sg[1] in "-−" else "") + sg[2], jk=re.sub(r"\W", "", b(156.5, 193)), tr=re.sub(r"\W", "", b(235, 263.5)), st=st_, fin=pos if st_ == "normal" else "", t=tm / 10 if st_ == "normal" else "", o=float(od[0]) if od else None))
    run = [r for r in rows if r["st"] not in ("scratched", "excluded_at_start")]; hc = re.search(r"\((\d+)頭\)", Z("".join(text(v) for _, v in lines(box(C, 40, 110, R[0], stop)))))
    if not hc or int(hc[1]) != len(run): raise Bad(f"頭数が合わない（表示{hc and hc[1]}、読み取り{len(run)}）")
    if len({r["no"] for r in rows}) != len(rows): raise Bad("馬番が重複")
    if not all(r["o"] for r in run): raise Bad("オッズが読めない馬がいる")
    s = sum(1 / r["o"] for r in run)
    if not 1.05 < s < 1.45: warn.append(f"オッズの逆数の合計が{s:.2f}（普段は1.25前後）")
    for r in run: r["pop"] = 1 + sum(x["o"] < r["o"] for x in run)
    # 払戻
    pay, F = [], {k: [r["no"] for r in run if r["fin"] == k] for k in (1, 2, 3)}; V = {}; band = ""
    for y, v in lines([c for c in C if c[2] > stop and c[1] >= 44], 2.6):
        s = Z(text(v))
        if "票数" in s: break
        if ":" in s: continue
        a, b_, c_ = (Z(text([c for c in v if lo <= c[1] < hi])) for lo, hi in ((44, 139), (139, 298), (298, 421)))
        if s.startswith("単勝"): V["win"], V["place"], V["bracket"] = yen(a), yen(b_), yen(c_); band = "-".join(f"{int(x):02d}" for x in sum(re.findall(r"\((\d)\D(\d)\)", c_), ())) if len(re.findall(r"\(\d\D\d\)", c_)) == 1 else ""
        elif s.startswith("馬連"): k = s.find("馬単"); V["quinella"], V["exacta"] = yen(s[:k]), yen(s[k:])
        elif s.startswith("ワイド"): V["wide"] = yen(s)
        elif s.startswith("3連複"): k = s.find("3連単"); V["trio"], V["trifecta"] = yen(s[3:k]), yen(s[k + 3:])
    if all(len(F[k]) == 1 for k in F) or (len(run) < 3 and len(F[1]) == len(F[2]) == 1):
        A, B, D = (F[k][0] if F[k] else None for k in (1, 2, 3)); u = lambda *x: "-".join(f"{q:02d}" for q in x)
        exp = dict(win=[u(A)], place=[u(q) for q in (A, B, D)][:len(V.get("place", []))], quinella=[u(*sorted((A, B)))], exacta=[u(A, B)], wide=[u(*sorted(q)) for q in ((A, B), (A, D), (B, D))], trio=[u(*sorted((A, B, D)))], trifecta=[u(A, B, D)], bracket=[band] if band else [])
        for k, cs in exp.items():
            v = V.get(k, [])
            if len(v) == len(cs): pay += [(k, c, p) for c, p in zip(cs, v)]
            elif v: warn.append(f"{k} の払戻が{len(v)}件あり、組番を決められない")
        if V.get("win") and abs(V["win"][0] - run[0]["o"] * 100) > 10: raise Bad(f"単勝の払戻{V['win'][0]}円と勝ち馬のオッズ{run[0]['o']}倍が合わない")
    else: warn.append("同着があり、払戻の組番を決められないので払戻を書き出さない")
    if not pay: warn.append("払戻なし")
    # 通過順
    cy = [c[2] for c in C if c[0] == "「" and 60 < c[1] < 72 and c[2] > stop]; K = []
    if cy:
        end = min([c[2] for c in C if c[0] in "市勝" and c[1] < 70 and c[2] > cy[0] + 8 and (c[0] == "勝" and c[1] < 30 or c[0] == "市")] + [cy[0] + 45]); rowsy = []
        for y in sorted(c[2] for c in C if (60 <= c[1] < 69 or 228 <= c[1] < 238) and cy[0] + 3 < c[2] < end - 1 and (c[0].isdigit() or not c[0].isprintable())):
            if not rowsy or y - rowsy[-1] > 4: rowsy.append(y)
        for y in rowsy:
            for x0, x1, la, lb in ((70, 226, 60, 69), (239, 421, 228, 238)):
                if text(box(C, la, lb, y - 3, y + 3)): K.append(order(box(C, x0, x1, y - 5, y + 5)))
        ok = {r["no"] for r in run}; fin = {r["no"] for r in run if r["fin"]}
        for q in K:
            if not set(q) <= ok or (len(q) < len(fin) - 1): warn.append("通過順の一部を読めず、空欄にした"); K = []; break
    elif not (COURSE[place] == "04" and dist == 1000): warn.append("通過順なし")
    K = K[-4:]
    for r in rows: r["c"] = {4 - len(K) + i + 1: q.get(r["no"], "") for i, q in enumerate(K)}
    base = dict(race_key=key)
    return dict(key=key, warn=warn, races=[dict(base, race_date=date, race_name=re.sub(r"^\d+歳(以上)?", lambda m: m[0], title), class_code=CLASS[cls], surface=surf, layout="outer" if surf == "turf" and "外" in trk else "std", distance_m=dist, declared_runners=len(rows), post_time=post)],
                entries=[dict(base, horse_no=r["no"], frame_no=r["fr"], horse_id=f"name:{int(yr) - r['age']}:{r['nm']}", horse_name=r["nm"], sex=r["sex"], age=r["age"], carried_weight=r["w"], jockey_name=r["jk"], trainer_name=r["tr"], horse_weight=r["hw"], horse_weight_diff=r["dw"], entry_status="entered" if r in run else "scratched" if r["st"] == "scratched" else "excluded") for r in rows],
                results=[dict(base, horse_no=r["no"], finish_pos=r["fin"], abnormal=dict(normal="0", scratched="1", excluded_at_start="2", stopped="4", disqualified="5")[r["st"]], time=r["t"], **{f"corner{i}": r["c"].get(i, "") for i in range(1, 5)}, final_win_odds=r["o"] or "", final_popularity=r.get("pop", "")) for r in rows],
                payouts=[dict(base, bet_type=k, combination=c, payout_yen=p) for k, c, p in pay], track_conditions=[dict(base, race_date=date, course_code=COURSE[place], surface=surf, status="final", going=go[0] if go else "", weather=wx[0] if wx else "")])


def read(path):
    D, E, n = [], [], None; rail = None
    for C in pages(path):
        for off in (0, RIGHT):
            H = [(c, x - off, y) for c, x, y in C if 15 <= x - off < 421]
            if not re.search(r"\d{5}\d*月", Z("".join(text(v) for _, v in lines(H, 3.6)))): continue
            try: D.append(race(H))
            except Bad as e: E.append((path.name, len(D) + len(E) + 1, str(e)))
        a = Z("".join(text(v) for _, v in lines(C, 3.6))); m = re.search(r"出走頭数(\d+)頭", a)
        if m: n = int(m[1]); q = re.search(r"芝([A-D])コース", a); rail = q and q[1]
    if n is not None and not E and n != sum(1 for r in D for h in r["results"] if h["abnormal"] not in ("1", "2")): E.append((path.name, 0, f"1日の出走頭数が合わない（表示{n}頭）"))
    return D, E, rail


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter); p.add_argument("pdf", nargs="+"); p.add_argument("--out", required=True); p.add_argument("--db"); a = p.parse_args()
    F = sorted({f for x in map(pathlib.Path, a.pdf) for f in (x.rglob("*.pdf") if x.is_dir() else [x])}); T = collections.defaultdict(list); E, W, RL = [], [], []
    if not F or not all(f.exists() for f in F): sys.exit("PDFがない: " + "、".join(str(f) for f in F if not f.exists()))
    for f in F:
        D, e, rail = read(f); E += e
        if not D: E.append((f.name, 0, "成績表として読めるレースがない")); continue
        for r in D: [T[k].extend(r[k]) for k in ("races", "entries", "results", "payouts", "track_conditions")]; W += [(f.name, r["key"], w) for w in r["warn"]]
        if rail: RL.append((D[0]["races"][0]["race_date"], D[0]["key"][5:7], D[0]["key"][8:10], rail))
        print(f"{f.name}: {len(D)}レース {sum(len(r['entries']) for r in D)}頭 払戻{sum(len(r['payouts']) for r in D)}件" + (f" 芝{rail}コース" if rail else "") + (f" **読めない {len(e)}件**" if e else ""))
    o = pathlib.Path(a.out); o.mkdir(parents=True, exist_ok=True)
    def wr(n, h, v):
        with open(o / n, "w", encoding="utf-8-sig", newline="") as fo: w = csv.writer(fo); w.writerow(h); w.writerows(v)
    for k, v in T.items():
        if v: wr(k + ".csv", list(v[0]), [list(r.values()) for r in v])
    wr("errors.csv", ["file", "race", "reason"], E); wr("warnings.csv", ["file", "race_key", "reason"], W); RL.sort(key=lambda r: (r[1], r[0])); wr("rail.csv", ["race_date", "course_code", "kai", "turf_course"], RL)
    wr("events.csv", "date course_code surface event detail source".split(), [(y[0], y[1], "turf", "柵移動", f"{x[3]}→{y[3]}", "JRA年度別全成績PDF") for x, y in zip(RL, RL[1:]) if x[1] == y[1] and x[3] != y[3]])
    print(f"\n合計 {len(T['races'])}レース / 注意 {len(W)}件（warnings.csv） / 読めなかった {len(E)}件（errors.csv）→ {o}")
    if a.db and T["races"]:
        S = pathlib.Path(__file__).with_name("keiba_ingest.py")
        if pathlib.Path(a.db).exists():
            c = sqlite3.connect(f"file:{pathlib.Path(a.db).resolve()}?mode=ro", uri=True); mix = any(c.execute(f"SELECT 1 FROM {t} WHERE horse_id IS NOT NULL AND horse_id NOT LIKE 'name:%' LIMIT 1").fetchone() for t in ("entries", "pedigrees")); c.close()
            if mix: q = pathlib.Path(a.db); a.db = str(q.with_name(q.stem + "_jrapdf" + q.suffix)); print(f"\n**{q.name} にはTARGETなど登録番号付きのデータが入っているので、{a.db} に分けて保存する。** 指数や予想では、このファイルを指定する")
        if not pathlib.Path(a.db).exists(): subprocess.run([sys.executable, S, "init", "--db", a.db], check=True)
        for k in ("races", "entries", "results", "payouts", "track_conditions"):
            if T[k]: print(f"\n== {k}"); subprocess.run([sys.executable, S, "load", "--db", a.db, "--format", "canonical", "--table", k, "--source", "jra", "--file", str(o / f"{k}.csv")], check=True)
        sys.exit(subprocess.run([sys.executable, S, "check", "--db", a.db]).returncode or bool(E))
    sys.exit(bool(E))


if __name__ == "__main__": main()
