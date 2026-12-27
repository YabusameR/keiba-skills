# スキーマ

定義の正本は `scripts/schema.sql`。ここでは意味と決まりだけを書く。

## レースキー

`YYYY-場-回-日-R`（例 `2026-06-05-08-11` = 2026年5回中山8日11R）。

- 場コードは JV-Data の2桁コードに統一する。JRDBの地方コードは取り込み時に変換される。
- ハイフンを入れてあるのは、数字だけの12桁だと「日付+場+R」のIDと区別できず、表計算で壊れることもあるため。
- `races` には `(race_date, course_code, race_no)` の一意制約もある。キーと日付のどちらかが壊れていれば衝突して見つかる。
- 回次・日次が無いレース（海外など）は対象外。0で埋めると別の日のレースが同じキーになる。

## 単位

`*_x10` は 0.1 単位の整数（`time_x10=1523` は 2分32秒3、`carried_weight_x10=570` は 57.0kg、`odds_x10=35` は 3.5倍）。
小数の誤差で一致判定が狂うのを避けるため。日時はすべて日本時間。値が無いときは 0 ではなく NULL。

## テーブル

| テーブル | 主キー | 外部キー | 内容 |
|---|---|---|---|
| pedigrees | horse_id | | 父・母・母父。馬ごとに1行 |
| races | race_key | | レースの条件 |
| entries | race_key, horse_no | races | 出走馬。取消・除外は `entry_status` |
| results | race_key, horse_no | entries | 着順・タイム・**確定**オッズ。`data_state` で速報と確定を区別 |
| payouts | race_key, bet_type, combination | races | 確定後の払戻 |
| odds_snapshots | race_key, bet_type, combination, observed_at, source | races | **確定前**オッズ。追記のみ |
| track_conditions | race_date, course_code, race_key, surface, status, observed_at, source | （race_keyがあれば取り込み時に確認） | 馬場・天候。暫定と確定は別の行 |
| ingest_runs | run_id | | 取り込み1回ごとの件数・ファイルのハッシュ・取得方法 |
| quarantine | id | ingest_runs | 隔離した行の原文と理由 |
| anomalies | id | ingest_runs | 保存したが要確認の値 |
| conflicts | id | ingest_runs | ソース間・再取り込み時の食い違い |

- `bet_type`: win / place / bracket / quinella / wide / exacta / trio / trifecta。日本語名でも渡せる。
- `combination`: 2桁を `-` でつなぐ。順番のない券種は小さい順にそろえ、馬単・三連単は着順どおり。枠連は枠番。
- `abnormal`: normal / scratched 出走取消 / excluded_at_start 発走除外 / excluded 競走除外 / stopped 競走中止 /
  disqualified 失格 / demoted 降着 / remounted 再騎乗。降着・再騎乗は着順がある。
- `going`: firm 良 / good 稍重 / yielding 重 / soft 不良。JRDBの細分（速良など）は `going_raw` に残る。
- `payouts` に無い組み合わせは「払戻0円」とは限らない。未取り込みの可能性があるので、レース単位で有無を確かめる。

## 値がいつ分かるか

バックテストで未来の情報を使わないための目安。

| 値 | 分かる時点 |
|---|---|
| 距離・斤量・騎手・馬番 | 出馬表の確定時（前日ごろ）。騎手変更は当日もある |
| 馬体重・増減 | 当日、発走の約1時間前以降 |
| track_conditions（provisional） | `observed_at` |
| odds_snapshots | `observed_at`。`time_is_approx=1` はおおよその時刻 |
| 取消・除外 | 発生時。成績ファイルから入れた場合、発生時刻は記録されない |
| results のすべて、payouts、track_conditions（final） | レース確定後 |

## ソースの優先順位

同じ項目が食い違ったときは jravan > target = nar > jrdb > manual > web の順に残す。
確定は速報より常に優先され、確定を速報で戻すことはない。空欄は、どのソースからでも補う。
名前・騎手コード・クラスはソースごとに表記が違うため比較しない（先に入った値が残る）。
同じソースの再取り込みは新しい値で更新し、前の値を `conflicts` に残す。
