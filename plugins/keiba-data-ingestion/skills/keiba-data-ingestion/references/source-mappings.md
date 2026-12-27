# ソース別の対応表

確認日 2026-12-27。仕様は変わるので、列数やレコード長が合わないときは公式の仕様書を見直す。

## 目次
1. 役割分担 / 2. コードの違い / 3. TARGET成績CSV / 4. JRDB SED / 5. canonical形式 / 6. JV-Data・地方競馬DATA / 7. 馬場・映像 / 8. 文字コードと桁落ち / 9. 利用条件

## 1. 役割分担

| 情報 | 第一候補 | 補助 |
|---|---|---|
| 中央の出馬表・着順・払戻・オッズ | JRA-VAN DataLab.（TARGET経由も可） | JRDB |
| 時系列オッズ | JRA-VAN DataLab. | JRDB SEDの10時オッズ（おおよそ） |
| JRDB独自の指数・馬体・パドック評価 | JRDB | 代わりになるものは無い。このスキーマには入れず、別テーブルにする |
| 地方 | 地方競馬DATA | JRDB、地方競馬情報サイトのデータダウンロード機能 |
| クッション値・含水率 | JRAの発表 | 手入力 |
| 不利・位置取りなどの映像メモ | 自分で見たメモ | 事実の列には入れない |

## 2. 同じ番号で意味が違うコード

取り違えてもエラーにならず、間違ったまま集計されるので最も注意する。スクリプトが変換するが、`canonical` では `--codes` の指定が必要。

| 値 | 異常区分 JV/TARGET | 異常区分 JRDB | 天候 JV | 天候 JRDB |
|---|---|---|---|---|
| 1 | 出走取消 | 取消 | 晴 | 晴 |
| 2 | 発走除外 | 除外 | 曇 | 曇 |
| 3 | **競走除外** | **中止** | 雨 | 小雨 |
| 4 | **競走中止** | **失格** | 小雨 | 雨 |
| 5 | 失格 | 降着 | 雪 | 小雪 |
| 6 | 落馬再騎乗 | 再騎乗 | 小雪 | 雪 |
| 7 | 降着 | — | — | — |

除外は返還、中止は返還なし（不的中）なので、3の取り違えは回収率を直接狂わせる。

**場コード**: 中央の01〜10は共通。地方は番号がずれる（35 は JV=盛岡、JRDB=大井）。
**馬場状態**: JVは1〜4（良・稍重・重・不良）。JRDBは10/20/30/40の2桁で、下1桁は速い・遅いの細分。

## 3. TARGET 成績CSV（`--format target-result`）

見出し行なし。列の番号は公式ヘルプの No.。

| No. | 項目 | 保存先 |
|---|---|---|
| 1-7 | 年(下2桁)・月・日・回次・場所・日次・R | race_key, race_date |
| 8, 9 | レース名・クラスコード | races |
| 10-13 | 芝ダ・トラックコード(0芝・1ダ・2と3障害・8芝外回り)・距離・馬場状態 | races, track_conditions(final) |
| 14-20 | 馬名・性別・年齢・騎手・斤量・頭数・馬番 | entries, races.declared_runners |
| 21-23 | 確定着順・入線着順・異常コード | results |
| 25-27 | 人気・走破タイム(秒)・走破時計(分秒) | results。26と27は一致するか照合 |
| 29-33 | 通過順×4・上がり3F | results |
| 34 | 馬体重 | entries |
| 36 | 調教師の所属地（美・栗・招・無） | entries.trainer_area |
| 38-40 | 血統登録番号(8桁)・騎手コード・調教師コード | entries。8桁は世紀を補って10桁に |
| 41 | レースID(10桁か18桁) | 1〜7・20列と照合 |
| 44-46（フルセットだけ） | 父・母・母の父 | pedigrees |
| 42か49 | 確定単勝オッズ（0.0は取消や票数なし→NULL） | results.final_win_odds_x10 |

列数で配置が変わる: 41=基本、42-44=基本+オッズ、48=フルセット、49以上=フルセット+オッズ。
自動判定が違うときは `--layout` で指定する。TARGET側でオッズ出力の設定を確かめるのが確実。
53列目以降の前走データは使わない（前走は自分のDBから引くほうが、時点の管理ができる）。

**レースIDの種類**: 8/10桁=場+年2桁+回+日+R(+馬番)、16/18桁=年月日+場+回+日+R(+馬番)、12/14桁=年月日+場+R(+馬番)。
8/10桁の回次・日次は1桁で、10以上はA,B…（TARGETは大文字、JRDBは小文字）。
12/14桁には回次・日次が無いので、`races` に登録済みのレースにだけ結びつく。先頭に `RX` が付くこともある。

配当CSV・本日集計CSVなど他の出力は横長で列が多い。スクリプトは未対応なので、公式ヘルプの仕様で払戻部分を
「1行=1組み合わせ」に直して `canonical --table payouts` で入れる。

**トラックコードは2種類ある。** TARGETの成績CSVは1桁の独自コード（TrC）、JV-Dataは2桁（TrJ。51以上が障害、12と18が外回り）。
桁数で見分けて、障害は `surface=jump`、外回りは `layout=outer` にそろえる。
京都・新潟・阪神の芝には、内と外で同じ距離のコースがあるので、タイムを比べるときは layout も分ける。

## 4. JRDB 成績データ SED（`--format jrdb-sed`）

固定長376バイト（改行2を含む）、cp932。位置は**バイト単位**なので、文字列にしてから切り出すと全角のところでずれる。
配布ファイルは圧縮されているので、展開した .txt を渡す。

| 位置 | 長さ | 項目 | 注意 |
|---|---|---|---|
| 1 / 3 / 5 / 6 / 7 / 9 | 2/2/1/1/2/2 | 場・年・回・日・R・馬番 | 日は16進の小文字 |
| 11 / 19 / 27 | 8/8/36 | 血統登録番号・年月日・馬名 | |
| 63 / 67 / 69 / 70 | 4/1/1/2 | 距離・芝ダ障害・内外・馬場状態 | 内外 2=外 |
| 81 / 131 | 50/2 | レース名・頭数 | |
| 141 / 143 / 144 / 148 | 2/1/4/3 | 着順・異常区分・タイム(分+秒3桁)・斤量(0.1kg) | |
| 175 / 181 / 291 | 6/2/6 | 確定単勝・人気・確定複勝(下) | results へ |
| **297 / 303** | 6/6 | **10時単勝・10時複勝** | 確定前。odds_snapshots へ（時刻はおおよそ） |
| 323 / 328 | 5/5 | 騎手・調教師コード | JV-Dataのコードとは別物 |
| 333 / 336 / 339 | 3/3/1 | 馬体重・増減・天候 | |
| 342 / 349 | 7/7 | 単勝・複勝の払戻 | payouts へ |
| 371 | 4 | 発走時間 | races.post_time |

SEDは1つのファイルに確定前（10時）と確定後のオッズが同居している。まとめて「オッズ」列に入れない。
IDM・指数などの列、KYI（前日の競走馬データ）など他のファイルは未対応。入れる場合は公式の仕様書の位置で切り出し、
`entries` に合う項目だけ canonical にする。SEDのIDMはレース後の評価、KYIのIDMはレース前の予想値なので混ぜない。

## 5. canonical形式

1行目は標準の列名。どの表でも `race_key`、`race_id`（TARGETの各仕様）、または `year,course_code,kai,nichi,race_no` でレースを示す。

| 表 | 列（*は必須） |
|---|---|
| pedigrees | horse_id*, sire*, dam, damsire（レースを示す列は不要） |
| races | race_date*, race_name, class_code, surface, track_code, layout, distance_m, declared_runners, post_time |
| entries | horse_no*, frame_no, horse_id, horse_name, sex, age, carried_weight, jockey_code, jockey_name, trainer_code, trainer_name, trainer_area, horse_weight, horse_weight_diff, entry_status |
| results | horse_no*, finish_pos, crossing_pos, abnormal, time, last3f, corner1-4, final_win_odds, final_place_low, final_popularity |
| payouts | bet_type*, combination*, payout_yen*, popularity |
| odds_snapshots | bet_type*, combination*, observed_at*, odds*, odds_high, popularity, odds_state |
| track_conditions | race_date*, course_code*, surface*, status*, observed_at(暫定は必須), going, weather, cushion_value, moisture_goal, moisture_4c |

値は人が読む単位（57.0、`2:32.3` か 152.3、3.5倍）。違うときは map で指定する。

```json
{"columns": {"umaban": "horse_no", "kakutei_chakujun": "finish_pos", "soha_time": "time"},
 "units":   {"time": "mssd", "final_win_odds": "x10", "carried_weight": "x10"}}
```

`x10`=0.1単位の整数（0035→3.5）、`mssd`=分1桁+秒2桁+1/10秒（2323→2分32秒3）。
速報なら `--state preliminary`。`odds_state` 列に「確定」とある行は odds_snapshots に入らず隔離される。

## 6. JV-Data・地方競馬DATA

JV-Linkの生データはWindowsで取得する。PC-KEIBA Database や JVLinkToSQLite などでDBにしてから、
必要な列をCSVに出して canonical で入れる。地方競馬DATAをPC-KEIBAで入れた場合、表の構造は中央とほぼ同じで、
名前の先頭が `jvd_` から `nvd_` に変わる。`--source` は中央が jravan、地方が nar。

- **データ区分**: 成績は 3〜6=速報、7=確定(月曜)。払戻は 1=速報、2=確定(月曜)。速報は `--state preliminary` で入れる。
  9=レース中止、0=削除は取り込まず、件数を報告する。
- **オッズの区分**: 1=中間、2=前日最終、3=最終、4=確定、5=確定(月曜)。発表時刻があるのは中間だけ。
  odds_snapshots に入れるのは時刻のある行だけ。2は取得日時の記録があればそれを使う。4・5は results.final_* へ。
- **特別な値**: 馬体重 000=取消、999=計量不能。増減999=計量不能。どちらもNULLになる。
- 単位は生のままなら斤量・オッズが `x10`、走破タイムが `mssd`。ツールが変換済みの場合もあるので、1着馬の値を見て確かめる。
- 地方は一部の開催が欠けることがある。開催日程とレース数を突き合わせる。

## 7. 馬場情報・映像メモ

発表のたびに1行追加する。朝9:30に稍重、昼に良なら2行になる。確定の馬場で上書きしない。
クッション値と含水率は発表された数字だけを入れ、天気から推定した値を入れない。
映像から読み取った不利や進路は主観なので、このDBの表には入れず、別の表（race_key, horse_no, 記録者, 記録日時, メモ）を提案する。

## 8. 文字コードと桁落ち

- UTF-8（BOMあり・なし）→ cp932 の順に厳密に読む。読めない行だけ隔離し、「?」に置き換えて続けない。
- Excelで開いて保存したCSVは、18桁IDの16桁目以降が0になる、指数表記になる、先頭の0が消える、
  通過順が日付になる、といった壊れ方をする。TARGETの成績CSVは他の列からIDを復元し「要確認」に残す。
  それ以外は隔離されるので、Excelを通さずに出力し直してもらう。

## 9. 利用条件

法律の助言ではない。取り込みや公開の前に、最新の規約を確認する。

- **JRA-VAN**（https://jra-van.jp/info/rule.html）: 私的利用の範囲に限られる。取得データの公開・配布・転載は不可。
  2027年1月施行の改定で、スクレイピングなど正規の手段によらない取得の禁止、許諾なしの第三者への提供
  （第三者向けのサービス・データセット・AIモデルの開発や学習を含む）の禁止が明記された。
  生成AIなど外部サービスでの解析は自分の予想・分析のためなら私的利用に含まれるが、
  **入力がAIの学習に使われない設定**を選ぶことが条件。映像の外部サービスへの入力は不可。
  → JRA-VAN・TARGET由来の生データをユーザーから受け取って扱うときは、この条件を一度だけ伝える。
- **地方競馬情報サイト**（keiba.go.jp）: データダウンロード機能に限りプログラムでの取得が認められ、頻度の決まりがある。
  それ以外の画面のスクレイピングは控えるよう求めている（機能説明書: https://www.keiba.go.jp/pdf/manual/data_pdf_manual.pdf）。
- **JRDB・地方競馬DATA**: ここでは規約を確認していない。契約時の規約を見てもらう。
- **その他のサイト**: 規約と robots.txt を確認するまで自動取得しない。確認結果を `--acquired-via` に書く。
- DBや取り込んだCSVを公開リポジトリやWebサイトに置かない（`.gitignore` に `*.db` と元データのフォルダを入れる）。

## 公式仕様
- TARGET 成績CSV: https://targetfaq.jra-van.jp/faq/detail?site=SVKNEGBV&category=48&id=681
- TARGET トラックコード: https://targetfaq.jra-van.jp/faq/detail?site=SVKNEGBV&id=707
- TARGET レースID: https://targetfaq.jra-van.jp/faq/detail?site=SVKNEGBV&id=658
- JRDB SED: http://www.jrdb.com/program/Sed/sed_doc.txt ／ コード表: https://jrdb.com/data_introduction/jrdb_code.html
