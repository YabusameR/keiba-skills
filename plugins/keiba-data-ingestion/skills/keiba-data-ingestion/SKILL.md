---
name: keiba-data-ingestion
description: 競馬データ（JRA-VAN DataLab. / TARGET frontier JV / JRDB / 地方競馬DATA / JRA公式の成績PDF / 馬場情報・オッズのCSVやTSV、固定長テキスト）を検証しながら正規化し、SQLiteのレースDBへ取り込むスキル。「データ取り込み」「TARGETのCSVを変換」「JRDB変換」「JRAの成績PDFを読んで」「無料のデータで始めたい」「SEDを読んで」「DB更新」「レースマスタ作成」「オッズを保存」「払戻を入れて」「取り込みが失敗する・件数が合わない・文字化けする」と言われたら使う。競馬の指数・期待値・回収率・バックテストを頼まれ、元のCSVやテキストがまだDBに入っていないときも、分析の前に使う。予想そのものや買い目の作成には使わない。
---

# 競馬データの取り込み

予想・指数・検証のスキルが同じ土台を読めるように、各ソースを1つのSQLite DBへ入れる。
ここで混ざった誤りは下流では見つけられない。とくに「確定後にしか分からない値が発走前の値として残る」誤りは、
バックテストの成績を実力以上に見せるので、疑わしい行は通さず隔離する。

## 道具

`scripts/keiba_ingest.py`（Python標準ライブラリのみ）。変換規則はスクリプトに入っているので、毎回書き直さない。

```bash
S=<このスキルのフォルダ>/scripts/keiba_ingest.py
python3 $S init  --db keiba.db
python3 $S load  --db keiba.db --format target-result --file 成績.csv     # TARGETの成績CSV
python3 $S load  --db keiba.db --format jrdb-sed      --file SED261227.txt # JRDBの成績データ
python3 $S load  --db keiba.db --format canonical --table odds_snapshots --source jravan --file odds.csv
python3 $S check --db keiba.db
python3 $S report --db keiba.db --run 3
python3 $S quarantine --db keiba.db                       # 未解決の一覧
python3 $S quarantine --db keiba.db --resolve 12 --note "元データを再出力して取り込み済み"
```

JRA公式の成績PDFは `scripts/jra_pdf.py` で読み、`keiba_jrapdf.db` に入れる（`references/jra-pdf.md`）。

`canonical` は見出し付きCSV/TSV用（`--tsv`）。列名や単位が違うときは `--map` のJSONで対応づける。
書き方と、JV-Data・地方競馬DATA・配当CSVの入れ方は `references/source-mappings.md`。

## 手順

1. **ファイルを見る。** 先頭数行、列数、文字コード、確定か速報か、いつ取得したかを確かめる。
   ファイルの種類や取得時刻が分からず、中身からも決められないときは、推測せずユーザーに聞く。
2. **取り込み方を決める。** `references/source-mappings.md` の該当ソースだけ読む。
   同じ番号でも意味が違うコード（JRDBとJV-Dataの異常区分・天候・地方の場コード）があるので、
   `canonical` でJRDB由来のコードを渡すときは `--codes jrdb` を付ける。
3. **既存DBならコピーを取る。** 1回の取り込みは途中で失敗すれば全部戻るが、間違ったファイルを正常に入れた場合は戻らない。
4. **取り込む順番は races → entries → results → payouts / odds_snapshots / track_conditions。**
   親のレースが無い行は隔離される。成績CSVとSEDは1回で races・entries・results まで入る。
5. **レポートを読む。** 隔離・要確認・食い違いの内訳を見て原因を分類する。
   大半が隔離されたら、行の問題ではなく形式の選び間違いや列ずれを疑う。
6. **`check` を実行する。** ERROR があるうちは「完了」と言わず、下流の分析にも渡さない。
7. **報告する**（下の形式）。

## 守ること

- **確定前と確定後を同じ場所に入れない。** 確定前オッズは `odds_snapshots`、確定オッズは `results.final_*`、
  払戻は `payouts`。暫定の馬場は `status='provisional'` と観測時刻つきの別の行にする。
  観測時刻が無いオッズは確定前だと証明できないので、時刻を作って埋めず隔離のままにする。
  ファイルの更新日時や発走時刻を観測時刻の代わりにしない。
- **行を消さない。** 読めない行・矛盾する行は `quarantine` に原文と理由を残す。
  レポートの「読込 = 保存 + 変更なし + 完全重複 + 隔離」が常に成り立つ。
  隔離を減らすために検査の基準を緩めたり、元ファイルの値を手で直したりしない。直す必要があるときは、
  何をどう直すかをユーザーに示し、了承を得てから別名のファイルで取り込む。
- **食い違いを黙って上書きしない。** ソースの優先順位で1つを残し、両方の値を `conflicts` に記録する。
- **取得方法を隠さない。** Webから得たデータは `--source web --acquired-via "URL、規約の確認結果、取得間隔"` で記録する。
  規約で禁止されている取得や、アクセス制限の回避は手伝わず、正規の入手先を案内する。
  規約が確認できないときは「未確認」と書く。詳しくは source-mappings.md の「利用条件」。
- **スクリプトが対応していない形式に、似た形式の設定を流用しない。** 公式の仕様書かヘッダーを確認し、
  `canonical` のCSVに変換してから入れる。仕様が確認できない列は取り込まず、報告に書く。

## 報告の形式

```markdown
## 取り込み結果: <DB名>
**判定**: 使える / 一部のレースを除いて使える / まだ使えない

| ファイル | 読込 | 保存 | 変更なし | 重複 | 隔離 |
|---|---|---|---|---|---|

**隔離の内訳**: <理由> × <件数>。<原因と、どうすれば直るか>
**要確認**: <要確認・食い違い・checkのERROR/WARNのうち判断に影響するもの>
**使うときの注意**: <欠けているレース、発走時刻なし、取得方法の未確認事項など。無ければ「なし」>
```

隔離が0件でも「隔離 0件」と書く。書かれていないと、確認したのかどうか読み手に分からない。
隔離で馬が欠けたレースは、頭数や人気順が正しく出ない。レース名を挙げて、分析から外すよう伝える。

## 下流のスキルへの渡し方

テーブルを直接結合せず、用途に合うビューを使ってもらう。

| 用途 | ビュー | 含まないもの |
|---|---|---|
| 発走前の予想・特徴量 | `v_race_card` | 着順・タイム・確定オッズ |
| 発走前のオッズ・期待値 | `v_prerace_odds` | 発走時刻以降・発走時刻不明の観測 |
| 過去走の集計・事後検証 | `v_final_results` | 速報段階の成績 |

`v_race_card` の馬体重は発走の約1時間前まで分からない。前日予想の検証には使えないことを伝える。

## references

- `references/schema.md` — テーブルと主キー、値がいつ分かるか。SQLを書くとき、列の意味を確かめるときに読む
- `references/source-mappings.md` — ソース別の列対応、コードの違い、利用条件。取り込み前に該当箇所を読む
- `references/validation-rules.md` — 隔離・警告の基準と対処。隔離や ERROR が出たときに読む
