#!/usr/bin/env python3
"""出馬表と近走だけで、1レースの印と注意点を出す簡易予想。標準ライブラリのみ。勝率や期待値は出さない。

  python3 quick.py --card card.csv --past past.csv [--out quick.csv]

card.csv: race_date,course,surface,distance_m,class,horse_no,horse_name,weight[,jockey,odds]        1レース分、全頭
past.csv: horse_no,race_date,course,surface,distance_m,class,finish,runners,margin[,corner_first,weight,jockey,going]
  surface は 芝/ダート、class は 新馬/未勝利/1勝/2勝/3勝/OP/G3/G2/G1（地方・海外は空欄）、margin は勝ち馬との秒差（勝った馬は0）
"""
import argparse, csv, datetime as dt, pathlib, statistics as st, sys

LEVEL = dict(新馬=0, 未勝利=0, **{"1勝": 10, "2勝": 16, "3勝": 21, "OP": 25, "G3": 28, "G2": 31, "G1": 34})   # クラスの差（点。1点=タイム0.1%）
KG = 2.0          # 斤量1kgの点数
FLOOR = 30        # 1走の負けはこの点数まで
CLOSE = 3.0       # 1位と2位の差がこれ未満なら、本命の根拠が弱い
NEED = 2          # 評価に必要な、同じ芝ダの近走数
MARK = "◎○▲△△"
SF = {"芝": "芝", "ダート": "ダート", "ダ": "ダート"}


def die(m): print(f"エラー: {m}", file=sys.stderr); sys.exit(2)
def rd(p):
    if not pathlib.Path(p).exists(): die(f"ファイルがない: {p}")
    with open(p, encoding="utf-8-sig", newline="") as f: return [{k: (v or "").strip() for k, v in r.items() if k} for r in csv.DictReader(f)]
def day(s, w):
    try: return dt.date.fromisoformat(s.replace("/", "-"))
    except ValueError: die(f"{w}: 日付は YYYY-MM-DD（{s!r}）")
def num(s, w, f=float):
    if s in ("", "-", "—"): return None
    try: return f(s)
    except ValueError: die(f"{w}: 数字として読めない {s!r}")


def evaluate(C, P):
    """C: 出走馬、P: {馬番: [近走]}（新しい順）。印と理由を付ける"""
    r0 = C[0]; D, sf, dm = r0["date"], r0["sf"], r0["dm"]; out = []
    for h in C:
        v = [x for x in P.get(h["no"], []) if x["date"] < D][:5]; same = [x for x in v if x["sf"] == sf]; val, good, bad = [], [], []
        for x in same:
            if x["cls"] is None or x["mar"] is None or not x["fin"]: continue
            back = min(FLOOR, x["mar"] / (x["dm"] / 16.7) * 1000); w = x["w"] if x["w"] and h["w"] else None
            val.append(LEVEL[x["cls"]] - back + (KG * (w - h["w"]) if w else 0))
        s = st.fmean(sorted(val)[-3:]) if len(val) >= NEED else None
        near = [x for x in same if abs(x["dm"] - dm) <= 200 and x["fin"]]; L = v[0] if v else None; pos = [(x["c"] - 1) / (x["n"] - 1) for x in v if x["c"] and x["n"] and x["n"] > 1]; p = st.median(pos) if len(pos) >= 2 else None
        if near and sum(x["fin"] <= 3 for x in near) * 2 >= len(near) and len(near) >= 2: good.append(f"近い距離で{len(near)}走{sum(x['fin'] <= 3 for x in near)}回3着以内")
        if not near: bad.append("この芝ダ・近い距離の近走なし")
        if L:
            g = (D - L["date"]).days
            if g >= 180: bad.append(f"休み明け{g}日")
            if L["sf"] != sf: bad.append(f"前走は{L['sf']}")
            if L["cls"] and h["cls"] and LEVEL[h["cls"]] > LEVEL[L["cls"]]: bad.append(f"昇級・格上（{L['cls']}→{h['cls']}）")
            if L["cls"] and h["cls"] and LEVEL[h["cls"]] < LEVEL[L["cls"]]: good.append(f"相手が楽になる（{L['cls']}→{h['cls']}）")
            if L["jk"] and h["jk"] and L["jk"] != h["jk"]: bad.append(f"騎手変更（{L['jk']}→{h['jk']}。良し悪しは不明）")
        out.append(dict(h, score=s, runs=len(val), pos=p, good=good, bad=bad, why="" if s is not None else "近走なし" if not v else f"同じ芝ダの比べられる近走が{len(val)}走だけ"))
    front = [h for h in out if h["pos"] is not None and h["pos"] <= .15]; kn = sum(h["pos"] is not None for h in out); n = len(out)
    pace = "判断できない（位置取りの分からない馬が多い）" if kn < n * .7 else "前に行く馬が多く、速くなりやすい" if len(front) >= 3 else "前に行く馬が少なく、遅くなりやすい" if len(front) <= 1 else "平均的"
    if len(front) == 1 and kn >= n * .7: front[0]["good"].append("楽に前へ行ける可能性")
    q = sorted((h for h in out if h["score"] is not None), key=lambda h: -h["score"]); no = []
    if any(h["cls"] == "新馬" for h in out): no.append("新馬戦は過去走がない")
    if len(q) < n * .7: no.append(f"近走で比べられる馬が{n}頭中{len(q)}頭しかいない")
    for h in out: h["mark"] = ""
    if not no:
        for h, m in zip(q, MARK if n >= 8 else MARK[:3]): h["mark"] = m
    gap = q[0]["score"] - q[1]["score"] if len(q) > 1 else None; conf = "印なし" if no else "弱い（上位の差が小さい）" if gap < CLOSE else "ふつう"
    return out, pace, no, gap, conf


def load(card, past):
    C, P = [], {}
    for i, r in enumerate(rd(card), 2):
        w = f"card {i}行目"
        if r["class"] and r["class"] not in LEVEL: die(f"{w}: class は {'/'.join(LEVEL)}")
        if r["surface"] not in SF: die(f"{w}: surface は 芝 / ダート（障害は対象外）")
        C.append(dict(no=num(r["horse_no"], w, int), nm=r["horse_name"], date=day(r["race_date"], w), course=r["course"], sf=SF[r["surface"]], dm=num(r["distance_m"], w, int), cls=r["class"] or None, w=num(r["weight"], w), jk=r.get("jockey", ""), o=num(r.get("odds", ""), w)))
    if not C or None in [h["no"] for h in C]: die("card に馬番のない行がある")
    if len({(h["date"], h["course"], h["sf"], h["dm"]) for h in C}) > 1: die("1回に1レースだけ渡す")
    if len({h["no"] for h in C}) != len(C): die("馬番が重複")
    late = 0
    for i, r in enumerate(rd(past), 2):
        w = f"past {i}行目"; n = num(r["horse_no"], w, int); d = day(r["race_date"], w)
        if n not in {h["no"] for h in C}: die(f"{w}: 馬番{n}は出馬表にいない")
        if d >= C[0]["date"]: late += 1; continue
        if r["class"] and r["class"] not in LEVEL: die(f"{w}: class は {'/'.join(LEVEL)}（地方・海外は空欄）")
        m = num(r["margin"], w)
        if m is not None and m < 0: m = 0.0
        P.setdefault(n, []).append(dict(date=d, sf=SF.get(r["surface"], "障害"), dm=num(r["distance_m"], w, int) or 1600, cls=r["class"] or None, fin=num(r["finish"], w, int), n=num(r["runners"], w, int), mar=m, c=num(r.get("corner_first", ""), w, int), w=num(r.get("weight", ""), w), jk=r.get("jockey", "")))
    for v in P.values(): v.sort(key=lambda x: x["date"], reverse=True)
    return C, P, late


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter); p.add_argument("--card", required=True); p.add_argument("--past", required=True); p.add_argument("--out"); a = p.parse_args()
    C, P, late = load(a.card, a.past); R, pace, no, gap, conf = evaluate(C, P); r = C[0]
    print(f"# 簡易予想 {r['date']} {r['course']}{r['sf']}{r['dm']}m {r['cls'] or 'クラス不明'} {len(C)}頭\n\n- 本命の根拠: {conf}" + (f"（1位と2位の差 {gap:.1f}点）" if gap is not None else "") + f"\n- 展開: {pace}")
    for x in no: print(f"- **印を付けない**: {x}")
    if late: print(f"- 対象日以降の成績 {late}件は使っていない")
    print("\n| 印 | 馬番 | 馬名 | 近走の評価 | 使った走数 | 良い材料 | 不安・不明 |\n|---|---|---|---|---|---|---|"); rk = {m: i for i, m in enumerate("◎○▲△")}
    R.sort(key=lambda h: (rk.get(h["mark"], 9), -(h["score"] if h["score"] is not None else -99), h["no"]))
    for h in R: print(f"| {h['mark']} | {h['no']} | {h['nm']} | " + (f"{h['score']:+.1f}" if h["score"] is not None else f"— {h['why']}") + f" | {h['runs']} | {'、'.join(h['good']) or '—'} | {'、'.join(h['bad']) or '—'} |")
    if all(h["o"] for h in C) and not no:
        top = next(h for h in R if h["mark"] == "◎"); k = 1 + sum(h["o"] < top["o"] for h in C); print(f"\n◎は{k}番人気（{top['o']}倍）。" + ("市場と同じ見方。" if k == 1 else "市場は別の馬を上に見ている。こちらが知らない材料がある可能性を先に考える。" if k >= 4 else ""))
    print("\n過去データで確かめた予想ではない。当たりやすさ、回収率、買う価値があるかは分からない。")
    if a.out:
        with open(a.out, "w", encoding="utf-8-sig", newline="") as f: w = csv.writer(f); w.writerow("mark horse_no horse_name score runs_used good bad".split()); w.writerows([h["mark"], h["no"], h["nm"], "" if h["score"] is None else f"{h['score']:.1f}", h["runs"], " / ".join(h["good"]), " / ".join(h["bad"] + ([h["why"]] if h["why"] else []))] for h in R)


if __name__ == "__main__": main()
