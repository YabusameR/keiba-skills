# 検査の基準と対処

しきい値はこのスキルで決めた初期値で、公式の基準ではない。変えるときは `scripts/keiba_ingest.py` の `validate()` を直し、
理由を報告に書く。実データで警告が多すぎる・少なすぎると分かったら見直しを提案する。

## 隔離（保存しない。原文は quarantine に残る）

| reason | 条件 | まず疑うこと |
|---|---|---|
| duplicate_key_conflict | 同じファイルに同じ馬番などで内容の違う行。該当行をすべて隔離 | 速報と確定のファイルを結合した、2レースのIDが同じになった |
| race_id_mismatch | レースIDと年月日・場所・R・馬番の列が合わない | 列ずれ、手作業の編集 |
| race_id_damaged | 指数表記・桁不足で、他の列からも復元できない | Excelで保存した |
| race_key_collision | 同じ日・場・Rに別のキーのレースが登録済み | 回次・日次の誤り |
| finish_missing | 異常区分が正常なのに着順が無い | 発走前のデータを成績として入れた |
| finish_with_abnormal | 取消・除外・中止・失格なのに着順がある | `--codes` の指定違い |
| time_with_abnormal | 出走していないのにタイムがある | 同上 |
| time_mismatch | 秒と時計の2つのタイムが違う | 列ずれ |
| speed_implausible | 平均 11.0〜19.5 m/秒 の範囲外（ばんえい以外） | タイムの単位、距離の列 |
| carried_weight_range | 40.0〜75.0kg の範囲外（ばんえい以外） | 0.1kg単位の指定漏れ |
| missing_required | キーや、オッズ・暫定馬場の観測時刻が無い | 出力設定。時刻は後から作らない |
| final_odds_in_snapshot | 確定オッズを確定前の表に入れようとした | results.final_* へ入れ直す |
| observed_after_post | 発走時刻以降に観測したオッズ | 確定値の混入。発走時刻変更があれば races を先に直す |
| snapshot_rewrite | 同じ観測時刻のオッズ・馬場が前と違う値 | 時刻の付け間違い |
| race_or_entry_not_found, race_not_found | 親のレースや馬が未登録 | 取り込む順番、先に隔離された行 |
| record_length, unexpected_column_count | 固定長や列数が合わない | 形式の選び間違い、途中で切れたファイル |
| decode_error, parse_error, unknown_code, invalid_*, unknown_course, missing_kai_nichi | 文字・数値・コード・日付が読めない | detail に対象の列と値が出る |
| constraint | DBの制約に違反 | detail の制約名を schema.sql で確認 |

## 要確認（保存する。anomalies に残る）

| rule | 条件 | 扱い |
|---|---|---|
| horse_weight_jump | 増減が ±20kg 以上 | 実際に起こる値。別ソースと照合し、合えばそのまま |
| horse_weight_range | 330〜640kg の範囲外 | 同上 |
| carried_weight_unusual | 48.0〜65.0kg の範囲外 | 減量騎手や障害ならありうる |
| time_missing | 着順はあるがタイムが 0 か空。NULLで保存 | タイム指数の計算から外す |
| race_id_rebuilt | 壊れたIDを他の列から復元 | 元ファイルの再出力を勧める |

馬体重の増減が20kgの馬を隔離すると「大幅増減」の馬だけが分析から消えて偏るので、あえて保存する。

## DB全体（`check`）

ERROR（終了コード1。解決するまで分析に使わない）
- foreign_key / race_key_mismatch: 親子関係やキーの破損
- meeting_day_multi_date: 同じ回次・日次に2つの日付。開催の順延・代替の可能性もあるので日程を確認する
- win_payout_vs_finish: 単勝の払戻がある馬が1着でない
- snapshot_after_post: 後から発走時刻が登録され、発走後の観測と分かったオッズ

WARN（内容を見て判断し、報告に書く）
- runner_count: 頭数と登録馬数が合わない。隔離で馬が欠けたレースで出やすい
- finish_sequence: 着順の飛び・重複（同着を考慮済み）
- win_payout_vs_odds: 単勝払戻と確定オッズ×100円が違う（同着・特例、または別時点のオッズ）
- post_time_missing: 発走時刻が無く、オッズが発走前か判定できない。TARGETの成績CSVには発走時刻が無いので、別ソースで補う
- open_quarantine: 未解決の隔離

## 隔離の片付け方

1. `quarantine --db` の一覧を reason ごとに分け、共通の原因を探す。
2. 元データを出し直して取り込む。同じファイルをそのまま再処理した場合、前回分は自動で解決済みになる。
3. 新しいファイルで直した分や、対象外と決めた分は `--resolve ID --note "理由"` で閉じる。行は消えない。
