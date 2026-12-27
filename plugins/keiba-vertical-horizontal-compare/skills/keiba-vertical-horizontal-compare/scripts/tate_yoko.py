#!/usr/bin/env python3
"""タテ（自分の過去走）とヨコ（同じレースの相手）の比較。標準ライブラリのみ。DBには書き込まない。

  sheet  --db DB --model model.json --runs runs.csv --date D --out sheet.md --csv sheet.csv [--race KEY] [--notes notes.csv]
         対象日の出走馬の評価シート
  watch  --db DB --model model.json --runs runs.csv --from D --to D --out watch.csv [--notes notes.csv]
         終わったレースから「次走狙い」「次走疑い」を抜き出す

model.json と runs.csv は keiba-speed-index-calc の fit / runs の出力。
notes.csv（映像メモ）: race_key,horse_no,type,source,text   source が空の行は使わない。
"""
import argparse, collections, csv, datetime as dt, json, math, pathlib, sqlite3, statistics as st, sys

FRONT, BACK = .30, .60      # 最初のコーナーの位置（0=先頭 1=最後方）
PACE = 1.5                  # ペース偏差
BIAS_Z, BIAS_N = 2.5, 4     # 馬場の偏りと認める強さ、ほかに必要なレース数
UP = 5                      # 内容の上下とみなす指数差（0.5%）
CLOSE = 1.0                 # 大きく負けていないとみなす着差（秒）
RANK = {"新馬": 0, "未勝利": 0, "1勝": 1, "2勝": 2, "3勝": 3, "OP": 4, "G3": 5, "G2": 6, "G1": 7}
BAD = {"出遅れ", "不利", "進路なし", "外を回った", "折り合い", "落鉄", "故障"}
GOOD = {"内を通れた", "展開向いた", "楽逃げ"}
PLACE = dict(zip([f"{i:02d}" for i in range(1, 11)], "札幌 函館 福島 新潟 東京 中山 中京 京都 阪神 小倉".split()))
JA = {"turf": "芝", "dirt": "ダ"}


def die(m): print(f"エラー: {m}", file=sys.stderr); sys.exit(2)
def day(s, w):
    try: return dt.date.fromisoformat(s)
    except ValueError: die(f"{w}: 日付は YYYY-MM-DD（{s!r}）")
def num(s): return float(s) if s not in (None, "") else None


class Data:
    def __init__(self, a, end):
        """end より前のレースだけを読む"""
        for p in (a.db, a.model, a.runs): pathlib.Path(p).exists() or die(f"ファイルがない: {p}")
        db = sqlite3.connect(f"file:{pathlib.Path(a.db).resolve()}?mode=ro", uri=True); db.row_factory = sqlite3.Row; self.db = db
        M = json.loads(pathlib.Path(a.model).read_text(encoding="utf-8")); self.cmap = M["class_map"]; self.as_of = M["as_of"]
        ix = {}
        with open(a.runs, encoding="utf-8-sig") as f:
            for r in csv.DictReader(f): ix[(r["race_key"], int(r["horse_no"]))] = r
        if not ix: die("runs.csv が空")
        self.R = {}
        for r in db.execute("""SELECT r.race_key,race_date,course_code,surface,distance_m,class_code,race_name,e.horse_no,horse_id,horse_name,carried_weight_x10 cw,
                jockey_name,s.finish_pos fin,time_x10 t,last3f_x10 l3,corner1,corner2,corner3,corner4,abnormal ab,final_popularity pop
                FROM races r JOIN entries e USING(race_key) JOIN results s USING(race_key,horse_no)
                WHERE s.data_state='final' AND race_date<? AND race_date>=? AND surface IN('turf','dirt') ORDER BY race_date,r.race_key,e.horse_no""", (end, M["since"])):
            x = self.R.setdefault(r["race_key"], dict(key=r["race_key"], date=r["race_date"], course=r["course_code"], surface=r["surface"], dist=r["distance_m"] or 0,
                                  cls=self.cmap.get((r["class_code"] or "").strip()), name=r["race_name"] or "", h=[]))
            c = [r[f"corner{i}"] for i in range(1, 5)]; q = ix.get((r["race_key"], r["horse_no"]), {})
            x["h"].append(dict(race=x, no=r["horse_no"], id=r["horse_id"], name=r["horse_name"] or "", cw=r["cw"] / 10 if r["cw"] else None, jockey=r["jockey_name"], fin=r["fin"],
                               t=r["t"] / 10 if r["t"] else None, l3=r["l3"] / 10 if r["l3"] else None, c0=next((y for y in c if y), None), c4=c[3], ab=r["ab"], pop=r["pop"],
                               ix=num(q.get("index")), pz=num(q.get("pace_z")), fl=[y for y in q.get("flags", "").split("・") if y], tags=[], why=[]))
        if not self.R: die("期間内に確定した成績がない")
        self.H = collections.defaultdict(list)
        for x in self.R.values():
            x["h"] = [h for h in x["h"] if h["ab"] not in ("scratched", "excluded", "excluded_at_start")]
            n = x["n"] = len(x["h"]); win = min((h["t"] for h in x["h"] if h["t"] and h["fin"] == 1), default=None)
            l3 = sorted(h["l3"] for h in x["h"] if h["l3"]); x["pz"] = next((h["pz"] for h in x["h"] if h["pz"] is not None), None)
            for h in x["h"]:
                h["mar"] = round(h["t"] - win, 1) if h["t"] and win else None
                h["l3r"] = 1 + sum(y < h["l3"] for y in l3) if h["l3"] else None
                h["pos"] = (h["c0"] - 1) / (n - 1) if h["c0"] and n > 1 else None
                h["pos4"] = (h["c4"] - 1) / (n - 1) if h["c4"] and n > 1 else None
                h["draw"] = (h["no"] - 1) / (max(y["no"] for y in x["h"]) - 1) if n > 1 else None
                if h["id"]: self.H[h["id"]].append(h)
        self.notes = collections.defaultdict(list); self.dropped = 0
        if a.notes:
            with open(a.notes, encoding="utf-8-sig") as f:
                for r in csv.DictReader(f):
                    if not (r.get("source") or "").strip(): self.dropped += 1; continue
                    if r["type"] not in BAD | GOOD: die(f"映像メモの type は {sorted(BAD | GOOD)} のどれか: {r['type']}")
                    self.notes[(r["race_key"], int(r["horse_no"]))].append(r)
        self.bias(); self.level(); [self.tag(h, i, v) for v in self.H.values() for i, h in enumerate(v)]

    def bias(self):
        """上位3頭の位置取りと枠が、同じ条件の普段とどれだけ違うか。その日のほかのレースだけで測る"""
        def band(x): return (x["surface"], 0 if x["dist"] <= 1400 else 1 if x["dist"] <= 1800 else 2)
        def top(x, k):
            v = [h[k] for h in x["h"] if h["fin"] and h["fin"] <= 3 and h[k] is not None]; return st.fmean(v) if len(v) >= 2 and x["n"] >= 8 else None
        for k, name in (("pos", "front"), ("draw", "inner")):
            g = collections.defaultdict(list); m = {}
            for x in self.R.values():
                m[x["key"]] = top(x, k)
                if m[x["key"]] is not None: g[band(x)].append(m[x["key"]])
            dev = {x["key"]: st.fmean(g[band(x)]) - m[x["key"]] for x in self.R.values() if m[x["key"]] is not None and len(g[band(x)]) >= 30}
            sd = st.pstdev(dev.values()) if len(dev) > 30 else None
            days = collections.defaultdict(list)
            for x in self.R.values():
                if x["key"] in dev: days[(x["date"], x["course"], x["surface"])].append(x["key"])
            for x in self.R.values():
                o = [dev[y] for y in days[(x["date"], x["course"], x["surface"])] if y != x["key"]]
                x[name] = st.fmean(o) * math.sqrt(len(o)) / sd if sd and len(o) >= BIAS_N else None
                x[name + "_n"] = len(o)

    def level(self):
        """相手の強さ: 出走馬がそのレースより前に出した指数（近3走の平均）の上位5頭平均。その後の成績も数える"""
        for v in self.H.values():
            for i, h in enumerate(v):
                p = [y["ix"] for y in v[:i] if y["ix"] is not None and "大敗" not in y["fl"]][-3:]; h["rate"] = st.fmean(p) if p else None
                nx = v[i + 1] if i + 1 < len(v) else None; h["next"] = nx["fin"] if nx else None
        g = collections.defaultdict(list)
        for x in self.R.values():
            v = sorted((h["rate"] for h in x["h"] if h.get("rate") is not None), reverse=True); x["lv"] = st.fmean(v[:5]) if len(v) >= 5 else None
            if x["lv"] is not None: g[(x["surface"], x["cls"])].append(x["lv"])
            q = [h.get("next") for h in x["h"] if h["fin"] and h["fin"] <= 5 and h.get("next")]; x["nx"] = (sum(y <= 3 for y in q), len(q))
        for x in self.R.values():
            v = g[(x["surface"], x["cls"])]; x["lvz"] = (x["lv"] - st.fmean(v)) / (st.pstdev(v) or 1) if x["lv"] is not None and len(v) >= 30 else None

    def tag(self, h, i, hist):
        x = h["race"]; T = h["tags"]; W = h["why"]
        def add(t, w): T.append(t); W.append(f"{t}: {w}")
        if not h["fin"]: return
        prev = [y for y in hist[:i] if y["race"]["surface"] == x["surface"] and y["ix"] is not None and "大敗" not in y["fl"]][-4:]
        h["self"] = st.fmean(y["ix"] for y in prev) if len(prev) >= 2 else None
        d = h["diff"] = h["ix"] - h["self"] if h["ix"] is not None and h["self"] is not None else None
        P = f"最初のコーナー{h['c0']}番手/{x['n']}頭" if h["c0"] else ""
        loss, gain = [], []
        if h["pos"] is not None and x["n"] >= 8:
            f, b = h["pos"] <= FRONT, h["pos"] >= BACK
            if x["pz"] is not None and x["pz"] >= PACE:
                if b: loss.append(f"スロー（偏差{x['pz']:+.1f}）を{P}から")
                if f: gain.append(f"スロー（偏差{x['pz']:+.1f}）を{P}で")
            if x["pz"] is not None and x["pz"] <= -PACE:
                if f: loss.append(f"ハイペース（偏差{x['pz']:+.1f}）を{P}で")
                if b: gain.append(f"ハイペース（偏差{x['pz']:+.1f}）を{P}から")
            z = x["front"]
            if z is not None and abs(z) >= BIAS_Z:
                s = f"同日ほか{x['front_n']}レースで{'前' if z > 0 else '後ろ'}が有利（{z:+.1f}）、{P}"
                if (z > 0 and b) or (z < 0 and f): loss.append(s)
                if (z > 0 and f) or (z < 0 and b): gain.append(s)
        z = x["inner"]
        if z is not None and abs(z) >= BIAS_Z and h["draw"] is not None and x["n"] >= 8:
            s = f"同日ほか{x['inner_n']}レースで{'内' if z > 0 else '外'}枠が有利（{z:+.1f}）、馬番{h['no']}/{x['n']}頭"
            if (z > 0 and h["draw"] >= .67) or (z < 0 and h["draw"] <= .33): loss.append(s)
            if (z > 0 and h["draw"] <= .33) or (z < 0 and h["draw"] >= .67): gain.append(s)
        for r in self.notes.get((x["key"], h["no"]), []): (loss if r["type"] in BAD else gain).append(f"映像メモ「{r['type']} {r['text']}」（{r['source']}）")
        close = h["mar"] is not None and h["mar"] <= CLOSE
        good = (d is not None and d >= 0) or (h["l3r"] is not None and h["l3r"] <= 3)
        if loss and h["fin"] > 1: add("LOSS_DISADVANTAGE", " / ".join(loss))
        if gain and h["fin"] <= 3: add("BIAS_BENEFIT", " / ".join(gain))
        if d is not None and d >= UP: add("CONTENT_UP", f"指数{h['ix']:.0f}、自分の近{len(prev)}走平均{h['self']:.0f}（{d:+.0f}）、{h['fin']}着")
        if d is not None and d <= -UP: add("CONTENT_DOWN", f"指数{h['ix']:.0f}、自分の近{len(prev)}走平均{h['self']:.0f}（{d:+.0f}）、{h['fin']}着")
        if h["l3r"] is not None and h["l3r"] <= 2 and h["fin"] >= 4 and x["n"] >= 8: add("LATE_CHARGE", f"上がり{h['l3r']}位（{h['l3']:.1f}秒）で{h['fin']}着")
        p = hist[i - 1]["race"]["cls"] if i else None
        if p and x["cls"] and RANK[x["cls"]] > RANK[p] and h["fin"] > 3: add("CLASS_UP_LOSS", f"{p}→{x['cls']}で{h['fin']}着、着差{h['mar']}秒")
        if x["lvz"] is not None and x["lvz"] >= 1 and h["fin"] > 3: add("STRONG_FIELD", f"相手の強さが同クラス平均より{x['lvz']:+.1f}偏差、{h['fin']}着")
        if x["lvz"] is not None and x["lvz"] <= -1 and h["fin"] <= 3: add("WEAK_FIELD", f"相手の強さが同クラス平均より{x['lvz']:+.1f}偏差、{h['fin']}着")
        # 結論: 助けられた事実と、内容の弱さ／強さの両方がそろったときだけ
        if "LOSS_DISADVANTAGE" in T and "BIAS_BENEFIT" not in T and h["fin"] >= 4 and not gain and close and good:
            add("NEXT_PLUS", f"逆の条件で{h['mar']}秒差、" + (f"指数は自分の平均{d:+.0f}" if d is not None and d >= 0 else f"上がり{h['l3r']}位"))
        if "BIAS_BENEFIT" in T and not loss and (d is None or d < UP): add("NEXT_DOUBT", "恩恵あり、" + ("指数の比較ができず内容の裏付けなし" if d is None else f"指数は自分の平均{d:+.0f}で上積みなし"))


def style(v):
    p = [(h["pos"], h["c0"]) for h in v if h["pos"] is not None][-5:]
    if len(p) < 2: return "不明", None
    m = st.median(x for x, _ in p)
    return ("逃げ" if sum(c == 1 for _, c in p) * 2 >= len(p) else "先行" if m <= .35 else "差し" if m <= .65 else "追込"), m


def f1(v, s="+.1f"): return "—" if v is None else format(v, s)


def line(h):
    x = h["race"]
    return (f"{x['date']} {PLACE.get(x['course'], x['course'])}{JA[x['surface']]}{x['dist']} {x['cls'] or '不明'} {h['fin'] or h['ab']}着/{x['n']}頭 着差{f1(h['mar'], '.1f')} "
            f"位置{h['c0'] or '—'}→{h['c4'] or '—'} 上がり{h['l3r'] or '—'}位 指数{f1(h['ix'], '.0f')} 相手{f1(x['lvz'])} ペース{f1(x['pz'])}")


def checkdate(X, d):
    if X.as_of > d: die(f"指数モデルの基準日 {X.as_of} が対象日 {d} より後。未来の結果が入る（fit --as-of {d} で作り直す）")


def sheet(a):
    D = day(a.date, "--date").isoformat(); X = Data(a, D); checkdate(X, D)
    G = collections.defaultdict(list)
    for r in X.db.execute("""SELECT r.*,e.horse_no,e.horse_id,e.horse_name,e.carried_weight_x10 cw,e.jockey_name FROM races r JOIN entries e USING(race_key)
            WHERE race_date=? AND entry_status='entered' AND surface IN('turf','dirt') ORDER BY race_key,horse_no""", (D,)):
        if not a.race or r["race_key"] == a.race: G[r["race_key"]].append(r)
    if not G: die(f"{D} の対象レースがない")
    md, rows = [f"# タテ・ヨコ比較 {D}", ""], []
    if X.dropped: md += [f"> 映像メモ {X.dropped}件は出典がないため使っていない", ""]
    for k, hs in G.items():
        r0 = hs[0]; cls = X.cmap.get((r0["class_code"] or "").strip()); n = len(hs); mx = max(h["horse_no"] for h in hs); E = []
        for h in hs:
            v = X.H.get(h["horse_id"], []); s, m = style(v); same = [y for y in v if y["race"]["surface"] == r0["surface"]]
            ok = [y["ix"] for y in same if y["ix"] is not None and "大敗" not in y["fl"]][-5:]
            E.append(dict(h=h, v=v, st=s, sp=m, draw=(h["horse_no"] - 1) / (mx - 1) if mx > 1 else 0, rate=st.fmean(sorted(ok, reverse=True)[:3]) if ok else None))
        cnt = collections.Counter(e["st"] for e in E); kn = n - cnt["不明"]; fr = cnt["逃げ"] + cnt["先行"]
        pace = "判断できない（脚質不明が多い）" if kn < n * .6 else "速くなりやすい" if cnt["逃げ"] >= 3 or (cnt["逃げ"] >= 2 and fr >= kn / 2) else "遅くなりやすい" if cnt["逃げ"] == 0 or (cnt["逃げ"] == 1 and fr <= kn / 4) else "平均的"
        rt = sorted((e["rate"] for e in E if e["rate"] is not None), reverse=True)
        md += [f"## {k} {r0['race_name'] or ''}（{JA[r0['surface']]}{r0['distance_m']}・{cls or 'クラス不明'}・{n}頭）", "", "### ヨコ: メンバー構成", "",
               "- 脚質: " + "、".join(f"{s} {cnt[s]}" for s in ("逃げ", "先行", "差し", "追込", "不明") if cnt[s]), f"- 想定ペース: {pace}（脚質の頭数からの目安）",
               f"- 指数の幅: 1位 {f1(rt[0] if rt else None, '.0f')} / 5位 {f1(rt[4] if len(rt) > 4 else None, '.0f')} / 比較できる馬 {len(rt)}頭", ""]
        duel = []
        ids = {e["h"]["horse_id"]: e for e in E if e["h"]["horse_id"]}
        for x in reversed(list(X.R.values())):
            q = sorted((h for h in x["h"] if h["id"] in ids and h["mar"] is not None and h["fin"]), key=lambda h: h["fin"])
            if len(q) >= 2: duel.append(f"- {x['date']} {PLACE.get(x['course'], x['course'])}{JA[x['surface']]}{x['dist']}: " + " ＞ ".join(f"{h['name']}（{h['fin']}着 +{h['mar']:.1f}秒 {h['cw'] or '—'}kg）" for h in q))
        md += ["直接対決（新しい順）:", ""] + (duel[:6] or ["- なし"]) + ["", "### 馬別", ""]
        for e in E:
            h, v = e["h"], e["v"]; L = v[-1] if v else None; ch = []; cost = []
            if L:
                lr = L["race"]; gap = (day(D, "") - day(lr["date"], "")).days; ch.append("連闘" if gap <= 8 else f"中{gap // 7 - 1}週" if gap < 180 else f"休み明け{gap}日")
                if cls and lr["cls"] and RANK[cls] != RANK[lr["cls"]]: ch.append(f"{'昇級・格上' if RANK[cls] > RANK[lr['cls']] else '相手弱化'}（{lr['cls']}→{cls}）")
                if lr["surface"] != r0["surface"]: ch.append(f"{JA[lr['surface']]}→{JA[r0['surface']]}")
                if abs((r0["distance_m"] or 0) - lr["dist"]) >= 200: ch.append(f"距離{lr['dist']}→{r0['distance_m']}")
                cw = h["cw"] / 10 if h["cw"] else None
                if cw and L["cw"] and abs(cw - L["cw"]) >= 1: ch.append(f"斤量{cw - L['cw']:+.1f}kg")
                if h["jockey_name"] and L["jockey"] and h["jockey_name"] != L["jockey"]: ch.append("騎手変更")
            if e["st"] in ("逃げ", "先行"):
                ins = [o for o in E if o["st"] in ("逃げ", "先行") and o["h"]["horse_no"] < h["horse_no"]]
                if e["draw"] >= .6 and len(ins) >= 2: cost.append(f"外から前を取る負担（内に先行型{len(ins)}頭）")
                elif e["draw"] <= .3 and not ins: cost.append("内から前を取りやすい")
            elif e["st"] in ("差し", "追込") and e["draw"] <= .2: cost.append("内枠の差し型（包まれるおそれ。実際に起きるかは不明）")
            rk = 1 + sum(o["rate"] is not None and o["rate"] > e["rate"] for o in E) if e["rate"] is not None else None
            rec = v[-3:]; tg = [t for y in rec for t in y["tags"]]; call = "過去走なし・評価不能" if not v else "材料なし"
            if L:
                if "NEXT_PLUS" in L["tags"]: call = "次走狙い"
                elif "NEXT_DOUBT" in L["tags"]: call = "次走疑い"
                elif "BIAS_BENEFIT" in L["tags"]: call = "恩恵あり・内容も上昇" if "CONTENT_UP" in L["tags"] else "恩恵あり"
                elif "CONTENT_UP" in L["tags"]: call = "内容上昇"
                elif "CONTENT_DOWN" in L["tags"]: call = "内容低下"
            md += [f"**{h['horse_no']} {h['horse_name'] or ''}** — {call}", "", f"- ヨコ: 指数{f1(e['rate'], '.0f')}（{rk or '—'}位）/ {e['st']}" + (f" / {'、'.join(cost)}" if cost else ""),
                   f"- 今回の変化: {'、'.join(ch) or 'なし'}"] + [z for i, y in enumerate(reversed(rec), 1) for z in [f"- タテ{i}: {line(y)}"] + [f"  - {w}" for w in y["why"]]] + [""]
            rows.append(dict(race_key=k, horse_no=h["horse_no"], horse_id=h["horse_id"] or "", horse_name=h["horse_name"] or "", call=call, index_top3avg=f1(e["rate"], ".1f").replace("—", ""),
                             index_rank=rk or "", style=e["st"], position_note="、".join(cost), changes="、".join(ch), last_finish=(L or {}).get("fin") or "", last_margin="" if not L or L["mar"] is None else L["mar"],
                             last_tags="|".join(L["tags"]) if L else "", last3_tags="|".join(dict.fromkeys(tg)), evidence=" ; ".join(L["why"]) if L else "", as_of=L["race"]["date"] if L else ""))
    pathlib.Path(a.out).write_text("\n".join(md), encoding="utf-8"); save(a.csv, rows)
    print(f"{len(G)}レース {len(rows)}頭: {a.out}, {a.csv}\n" + "、".join(f"{k} {n}" for k, n in collections.Counter(r["call"] for r in rows).most_common()))


def save(p, rows):
    with open(p, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, rows[0].keys()); w.writeheader(); w.writerows(rows)


def watch(a):
    s, e = day(a.start, "--from"), day(a.end, "--to"); X = Data(a, (e + dt.timedelta(1)).isoformat())
    if X.as_of <= e.isoformat(): die(f"指数モデルの基準日 {X.as_of} が古く、{e} までの指数がない（fit --as-of {e + dt.timedelta(1)}）")
    rows = []; tot = 0
    for x in X.R.values():
        if x["date"] < s.isoformat(): continue
        for h in x["h"]:
            tot += 1
            for t, c in (("NEXT_PLUS", "次走狙い"), ("NEXT_DOUBT", "次走疑い")):
                if t in h["tags"]:
                    rows.append(dict(call=c, race_key=x["key"], race_date=x["date"], race_class=x["cls"] or "", surface=x["surface"], distance_m=x["dist"], horse_no=h["no"], horse_id=h["id"] or "", horse_name=h["name"],
                                     finish_pos=h["fin"], margin=h["mar"], corner_first=h["c0"] or "", corner4=h["c4"] or "", last3f_rank=h["l3r"] or "", index=f1(h["ix"], ".1f"), self_diff=f1(h["diff"]), tags="|".join(h["tags"]), evidence=" ; ".join(h["why"])))
    if not rows: print(f"{tot}頭を見て該当なし"); return
    save(a.out, sorted(rows, key=lambda r: (r["call"], r["race_key"], r["horse_no"])))
    print(f"{tot}頭中 " + "、".join(f"{k} {n}頭" for k, n in collections.Counter(r["call"] for r in rows).items()) + f": {a.out}")
    if X.dropped: print(f"映像メモ {X.dropped}件は出典がないため使っていない")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter); s = p.add_subparsers(dest="cmd", required=True)
    for c in ("sheet", "watch"):
        q = s.add_parser(c)
        for o in ("db", "model", "runs", "out"): q.add_argument("--" + o, required=True)
        q.add_argument("--notes")
        if c == "sheet": q.add_argument("--date", required=True); q.add_argument("--csv", required=True); q.add_argument("--race")
        else: q.add_argument("--from", dest="start", required=True); q.add_argument("--to", dest="end", required=True)
    a = p.parse_args(); globals()[a.cmd](a)


if __name__ == "__main__": main()
