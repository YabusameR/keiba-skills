# keiba-skills

りょうまが作った、競馬データ分析向けのClaudeスキル集です。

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
```

### .skill ファイルを使う

[最新のリリース](https://github.com/YabusameR/keiba-skills/releases/latest)から、使いたい `.skill` をダウンロードして、Claudeのスキル設定画面からアップロードします。

中身はzipです。展開してできるフォルダを `~/.claude/skills/` に置けば、Claude Codeでも使えます。

## 競馬データについて

このリポジトリに競馬のデータは入っていません。データは各自で契約・取得し、提供元の規約を守って使ってください。

## ライセンス

[MIT License](LICENSE) です。
