# keiba-skills

りょうまが作った、競馬データ分析向けのClaudeスキル集です。

[入れ方](#入れ方)と[使い方](#使い方)は、一覧の下にあります。

## スキル一覧

| スキル | できること |
|---|---|
| [keiba-data-ingestion](plugins/keiba-data-ingestion/README.md) | TARGETやJRDBなどのデータを検査しながら、1つのデータベースにまとめるときのルールと変換スクリプト |
| [keiba-leak-and-sample-guard](plugins/keiba-leak-and-sample-guard/README.md) | バックテストに未来の情報が混ざっていないか、回収率の分母が足りているかを検査するときのルールと検査スクリプト |
| [keiba-speed-index-calc](plugins/keiba-speed-index-calc/README.md) | 走破タイムから基準タイムと馬場差を求め、スピード指数を出すときのルールと計算スクリプト |
| [keiba-vertical-horizontal-compare](plugins/keiba-vertical-horizontal-compare/README.md) | 出走馬を自分の過去走と相手の両方で比べ、展開や馬場の有利不利を根拠つきで整理するときのルールと集計スクリプト |
| [keiba-pedigree-course-matrix](plugins/keiba-pedigree-course-matrix/README.md) | 血統を競馬場・距離・馬場状態ごとの適性として数値にし、産駒の少なさを割り引いて評価するときのルールと分析スクリプト |
| [keiba-human-factor-profiler](plugins/keiba-human-factor-profiler/README.md) | 騎手・調教師・乗り替わりを、人気と比べた好走の割合と腕の差で評価するときのルールと分析スクリプト |
| [keiba-track-bias-detector](plugins/keiba-track-bias-detector/README.md) | 競馬場・芝ダートごとに、枠と位置取りの有利不利がいつもと違うかを判定するときのルールと計算スクリプト |
| [keiba-realtime-bias-adjuster](plugins/keiba-realtime-bias-adjuster/README.md) | 開催当日に、終わったレースの結果や馬場の変化をもとに、前日の指数を上限つきで補正して記録するときのルールと計算スクリプト |
| [keiba-paddock-gauntlet-checker](plugins/keiba-paddock-gauntlet-checker/README.md) | パドックと返し馬の観測を、オッズを見る前に記録・確定し、直前の変化を整理するときのルールと記録スクリプト |
| [keiba-race-gatekeeper](plugins/keiba-race-gatekeeper/README.md) | レースを勝負・保留・見送りに理由付きで仕分け、控除率に勝てる根拠があるかを確かめるときのルールと判定スクリプト |
| [keiba-value-longshot-miner](plugins/keiba-value-longshot-miner/README.md) | 人気の割に評価が低すぎる馬を、オッズに織り込まれていない根拠から抽出し、軸候補・単勝・ヒモに分けるときのルールと計算スクリプト |
| [keiba-staking-and-anti-trigami](plugins/keiba-staking-and-anti-trigami/README.md) | 買い目に上限付きで金額を配分し、当たっても赤字になる買い目を検査するときのルールと計算スクリプト |
| [keiba-postmortem-logger](plugins/keiba-postmortem-logger/README.md) | 結果を買い目や事前の判定と突き合わせ、収支の集計・外れた原因の仕分け・基準の見直し案の管理をするときのルールとスクリプト |
| [keiba-quick-preview](plugins/keiba-quick-preview/README.md) | 過去データのデータベースが無くても、出馬表と近走だけから、1レースの印と理由、分からない点をまとめる簡易予想のルールとスクリプト |

## 入れ方

### Claude Code

最初に1回だけ、このスキル集を登録します。

```
/plugin marketplace add YabusameR/keiba-skills
```

使いたいスキルを入れます。

```
/plugin install keiba-data-ingestion@ryoma-keiba-skills
/plugin install keiba-leak-and-sample-guard@ryoma-keiba-skills
/plugin install keiba-speed-index-calc@ryoma-keiba-skills
/plugin install keiba-vertical-horizontal-compare@ryoma-keiba-skills
/plugin install keiba-pedigree-course-matrix@ryoma-keiba-skills
/plugin install keiba-human-factor-profiler@ryoma-keiba-skills
/plugin install keiba-track-bias-detector@ryoma-keiba-skills
/plugin install keiba-realtime-bias-adjuster@ryoma-keiba-skills
/plugin install keiba-paddock-gauntlet-checker@ryoma-keiba-skills
/plugin install keiba-race-gatekeeper@ryoma-keiba-skills
/plugin install keiba-value-longshot-miner@ryoma-keiba-skills
/plugin install keiba-staking-and-anti-trigami@ryoma-keiba-skills
/plugin install keiba-postmortem-logger@ryoma-keiba-skills
/plugin install keiba-quick-preview@ryoma-keiba-skills
```

### .skill ファイルを使う

[最新のリリース](https://github.com/YabusameR/keiba-skills/releases/latest)から、使いたい `.skill` をダウンロードして、Claudeのスキル設定画面からアップロードします。

中身はzipです。展開してできるフォルダを `~/.claude/skills/` に置けば、Claude Codeでも使えます。

## 使い方

コマンドを覚える必要はありません。ふつうに頼むと、Claudeが合うスキルを選んで使います。

### データなしで試す

出馬表や、買い目とオッズだけで使えるものから試せます。

> この出馬表と馬柱で、印を付けて

> 三連複5点を500円ずつ買いたい。オッズは4.5、15、30、22、45倍。12頭立てで、トリガミになる？

> 予算3,000円で、この5点に配り直して

> パドックの観測用紙を作って

印を付ける簡易予想（quick-preview）は、過去データで確かめたものではありません。勝率や期待値は出しません。

### 最初の準備（1回だけ）

1. 過去の成績を用意します。どちらか1つで始めるのがおすすめです。データベースは、PDFが `keiba_jrapdf.db`、TARGETが `keiba.db` に分かれます。
   - **無料：** JRA公式サイトの[年度別全成績](https://jra.jp/datafile/seiseki/report/index.html)のPDFを、ブラウザで保存します。1開催日が1ファイルです。馬ごとの上がり3ハロンは入りません。
   - **有料：** JRA-VAN データラボに入り、TARGET frontier JV から成績CSVを出します。

   少ない日数で試し、うまくいったら約3年分に増やすのがおすすめです。
2. 作業用のフォルダにファイルを置き、Claudeに順番に頼みます。

> このフォルダの成績ファイルを取り込んで。件数が元のファイルと合うかも確認して

> 指数の基準を作って、過去走の指数を出して

> トラックバイアスが翌日まで続くか、過去データで確かめて

> 市場に勝てる根拠があるか検証して。穴馬の根拠も、オッズに織り込み済みか調べて

最後の検証で「根拠なし」と出ることもあります。その場合、勝負レースは選ばれません。故障ではなく、買う根拠が見つからなかったという結果です。

### 開催ごとの流れ

| いつ | 頼み方の例 | 使われるスキル |
|---|---|---|
| 前日 | 「先週の結果と明日の出馬表を取り込んで」 | data-ingestion |
| 前日 | 「明日の出走馬の指数を出して」 | speed-index-calc |
| 前日 | 「明日のメインをタテとヨコで比べて。乗り替わりと血統も見て」 | vertical-horizontal-compare、human-factor-profiler、pedigree-course-matrix |
| 前日 | 「明日の中山、芝は内が有利？」 | track-bias-detector |
| 当日 | 「6Rまで終わった。11Rの指数を補正して」 | realtime-bias-adjuster |
| 発走前 | 「パドックのメモをまとめて」 | paddock-gauntlet-checker |
| 発走前 | 「今日はどのレースを買う？」 | race-gatekeeper |
| 発走前 | 「勝負レースに、評価が低すぎる馬はいる？」 | value-longshot-miner |
| 発走前 | 「この買い目の金額を決めて」 | staking-and-anti-trigami |
| レース後 | 「今日の結果を振り返って」 | postmortem-logger |

全部を使う必要はありません。最小の組み合わせは、取り込み（data-ingestion）、指数（speed-index-calc）、選別（race-gatekeeper）、金額（staking-and-anti-trigami）、振り返り（postmortem-logger）の5つです。

自分で見つけた「儲かる条件」は、使う前に確かめられます（leak-and-sample-guard）。

> この条件で回収率130%だった。本当に使えるか検証して

### 用意するもの

| データ | 使う場面 |
|---|---|
| 過去の成績（着順・タイム・上がり・通過順・確定オッズ） | ほぼ全部 |
| 出馬表と発走時刻 | 前日・当日の予想 |
| 発走直前のオッズと取得時刻 | レース選別、穴馬、金額の決定 |
| 払戻 | 振り返り |

TARGETの成績CSV、JRDBの成績データ（SED）、JRA公式の成績PDFは、そのまま取り込めます。ほかのデータは、決まった列のCSVに直してから取り込みます。[取り込みスキルのREADME](plugins/keiba-data-ingestion/README.md)を見てください。

オッズや結果を自動で取ってくる機能と、馬券を買う機能はありません。

### 使うときの注意

- 実物で確かめたのは、JRAの成績PDF1日分の取り込みだけです。指数や予想の確認は模擬データで行っています。実際のデータでは、件数や中身を元のファイルと見比べながら使ってください。
- 利益を約束するものではありません。馬券は、無くなっても困らない範囲で楽しんでください。
- データベース（`keiba_jrapdf.db` や `keiba.db`）と、資金の台帳や判定の記録は、消さずに同じフォルダに置いておきます。次の開催や振り返りで使います。
- ファイルを置いたままにできるClaude Codeでの利用が向いています。

## 競馬データについて

このリポジトリに競馬のデータは入っていません。データは各自で契約・取得し、提供元の規約を守って使ってください。

## ライセンス

[MIT License](LICENSE) です。
