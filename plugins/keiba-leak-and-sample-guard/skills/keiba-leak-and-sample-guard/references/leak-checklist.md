# リークのチェックリスト

どの値にも同じ質問をする: **「対象レースの買い目を決める瞬間に、この値はもう存在していたか？」**

## 1. 特徴量別

| 特徴量 | よくある混入 | 正しい作り方 |
|---|---|---|
| 騎手・厩舎の勝率 | 全期間や「今年の成績」をそのまま結合。対象レース自身の勝敗も入る | 対象日の前日までで、レースごとに計算する |
| コース・枠・脚質の傾向 | 全期間の集計表を過去のレースに当てはめる | 同上。集計表に「いつまでのデータか」を付ける |
| 種牡馬・母父の成績 | 現在の産駒成績を過去に使う | 同上。後にデビューした産駒が入りやすい |
| 過去走の着順・上がり | 並び順の誤りで今回や次走の値が入る。`shift(-1)`、`LEAD` | 日付順に並べ、`shift(1)` か `race_date <` |
| 近N走の平均 | 移動窓に今回の行が入る | `shift(1).rolling(N)` |
| スピード指数・基準タイム | 基準タイムや馬場差を全期間で計算 | 基準も対象日の前日までで作る。馬場差は過去走の指数にだけ使う |
| 脚質 | 今回の通過順から決めた脚質 | 過去走の通過順から予測する |
| オッズ・人気 | 確定オッズを使う | 観測時刻が買う時刻より前のもの（`v_prerace_odds`） |
| 馬場状態 | 確定の馬場を使う | `provisional` のうち、決める時刻までの最新 |
| 馬体重 | 前日予想の検証に当日の体重を使う | 前日予想では使わないか、前走の体重にする |
| 頭数 | 取消後の頭数を前日予想に使う | 出馬表の頭数。取消の影響は別に調べる |
| クラス・賞金・年齢 | 馬の現在のマスタから結合 | そのレースの出馬表に載った値 |
| JRDBのIDM | SED（レース後の評価）を使う | KYI（レース前の予想値）を使う |
| 前走からの間隔・乗り替わり | 次走の情報から逆算 | 前走の行だけから計算 |

## 2. 気づきにくいもの

- **欠けた行。** 結果が取れた馬だけで特徴量を作ると、中止・除外した馬が消える。「完走した」こと自体が未来の情報。
- **欠損の埋め方。** 全期間の平均で埋める、後ろの値で埋める（`bfill`）。学習期間の平均で埋める。
- **標準化・符号化。** 全データで `fit` してから分割する。分割してから学習側だけで `fit` する。
- **レース内の順位。** 発走前の値の順位なら問題ない。確定オッズや着順からの順位は不可。
- **条件の絞り込み。** 特徴量がきれいでも、「3着以内に人気薄が来たレース」のように結果で対象レースを選べばリーク。
- **買い目の選択。** 予想は発走前の値でも、「確定オッズ10倍以上を買う」とした時点で再現できない。
- **後から直ったデータ。** 降着や記録の訂正で、当時の表示と今のDBが違うことがある。
- **当日の前のレース。** 確定した時刻の記録がなければ使わない。

## 3. SQLの見どころ

```sql
-- 誤り: 対象レース自身と未来が入る
SELECT jockey_code, AVG(finish_pos = 1) FROM results JOIN entries USING (race_key, horse_no) GROUP BY jockey_code;

-- 正しい: レースごとに、前日までの1095日（約3年）で計算し、件数と最終日も残す
SELECT t.race_key, t.horse_no,
       COUNT(s.race_key)      AS jockey_rides,
       AVG(s.finish_pos = 1)  AS jockey_win_rate,
       MAX(r2.race_date)      AS as_of
FROM entries t
JOIN races r USING (race_key)
LEFT JOIN entries e2 ON e2.jockey_code = t.jockey_code
LEFT JOIN races  r2 ON r2.race_key = e2.race_key
     AND r2.race_date <  r.race_date
     AND r2.race_date >= date(r.race_date, '-1095 days')
LEFT JOIN results s ON s.race_key = r2.race_key AND s.horse_no = e2.horse_no
     AND s.abnormal NOT IN ('scratched','excluded','excluded_at_start')
WHERE r.race_date = :target_date
GROUP BY t.race_key, t.horse_no;
```

- 着順がNULLの中止・失格は、上のAVGでは分母から外れる。勝率として正しくは負けなので、
  `AVG(COALESCE(s.finish_pos, 99) = 1)` のように扱いを決めて書く。ただし LEFT JOIN で実績が無い行（`s.race_key IS NULL`）は除く。
- 窓関数は `ROWS BETWEEN n PRECEDING AND 1 PRECEDING`。`CURRENT ROW` で終わると今回が入る。
  騎手や厩舎のように同じ日に何度も出るものは、行の窓では当日の前のレースが入るので、日付条件で書く。
- `date('now')` を基準にした「直近1年」は、過去のレースでは未来になる。

## 4. Pythonの見どころ

```python
df = df.sort_values(["horse_id", "race_date"])
g = df.groupby("horse_id")["finish_pos"]
df["avg5_bad"] = g.transform(lambda s: s.rolling(5).mean())           # 今回の着順が入る
df["avg5"]     = g.transform(lambda s: s.shift(1).rolling(5).mean())  # 前走まで
```

`merge_asof` は `direction="backward"`（既定）で、同時刻を避けるなら `allow_exact_matches=False`。

## 5. 切断試験の読み方

- 値が変わった列は、対象日以降の結果を読んでいる。列名と例を手がかりに、結合と集計の日付条件を見る。
- 変わらなければ、**その日については**未来の結果に依存していない。複数の日で試す。
- 切断試験で見つからないもの: 確定オッズを学習時だけ使う、テスト期間を見て条件を選ぶ、当日の値が間に合ったかどうか。
  これらは audit の `as_of` と、手順1の聞き取りで確かめる。
- 当日の前のレースの結果を意図して使う特徴量も FAIL になる。確定時刻で絞れているかを個別に確かめる。

## 6. scan / audit の指摘

| 指摘 | 対応 |
|---|---|
| no-date-bound | 結果を使うのに日付条件が無い。まず直す |
| final-value, result-value | 用途を確かめる。評価や目的変数なら問題ない |
| inclusive-date | `<=` を `<` にする。分割期間の指定など、特徴量と無関係なら問題ない |
| too-good | その列だけで勝ち馬が当たりすぎる。目的変数の写しになっていないか調べる |
| missing-pattern | 勝敗で欠損率が違う。結果が決まってから埋まる列を疑う |
| as-of-late | 発走時刻以降の情報。該当行だけ消すのではなく、作り方を直す |
