-- keiba-data-ingestion schema v1.3 (SQLite)
-- 単位: *_x10 は 0.1 単位の整数（斤量 55.0kg=550, 93.4秒=934, 3.5倍=35）。日時は JST。
CREATE TABLE IF NOT EXISTS ingest_runs (
  run_id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, source TEXT NOT NULL,
  target_table TEXT NOT NULL, file_name TEXT NOT NULL, file_sha256 TEXT NOT NULL,
  encoding TEXT, data_state TEXT NOT NULL, script_version TEXT NOT NULL,
  acquired_via TEXT,
  rows_read INTEGER, rows_loaded INTEGER, rows_unchanged INTEGER,
  rows_duplicate INTEGER, rows_quarantined INTEGER,
  CHECK (rows_read = rows_loaded + rows_unchanged + rows_duplicate + rows_quarantined));

CREATE TABLE IF NOT EXISTS pedigrees (   -- 馬ごとに1行。生まれたときに決まる値なのでリークの心配はない
  horse_id TEXT PRIMARY KEY, sire TEXT NOT NULL, dam TEXT, damsire TEXT,
  source TEXT NOT NULL, run_id INTEGER NOT NULL REFERENCES ingest_runs);

CREATE TABLE IF NOT EXISTS races (
  race_key TEXT PRIMARY KEY,            -- YYYY-場-回-日-R 例 2026-05-05-08-11
  race_date TEXT NOT NULL, course_code TEXT NOT NULL, kai INTEGER NOT NULL,
  nichi INTEGER NOT NULL, race_no INTEGER NOT NULL CHECK (race_no BETWEEN 1 AND 12),
  race_name TEXT, class_code TEXT,
  surface TEXT CHECK (surface IN ('turf','dirt','jump')),
  layout TEXT CHECK (layout IN ('std','outer')), -- 芝の内外。std=内回り・区別なし
  distance_m INTEGER, declared_runners INTEGER,
  post_time TEXT,                       -- HH:MM
  source TEXT NOT NULL, run_id INTEGER NOT NULL REFERENCES ingest_runs,
  UNIQUE (race_date, course_code, race_no));

CREATE TABLE IF NOT EXISTS entries (
  race_key TEXT NOT NULL REFERENCES races, horse_no INTEGER NOT NULL CHECK (horse_no BETWEEN 1 AND 28),
  frame_no INTEGER, horse_id TEXT, horse_name TEXT, sex TEXT, age INTEGER,
  carried_weight_x10 INTEGER, jockey_code TEXT, jockey_name TEXT,
  trainer_code TEXT, trainer_name TEXT,
  trainer_area TEXT,                    -- TARGETの所属地: 美/栗/招/無
  horse_weight INTEGER, horse_weight_diff INTEGER,
  entry_status TEXT NOT NULL DEFAULT 'entered' CHECK (entry_status IN ('entered','scratched','excluded')),
  source TEXT NOT NULL, run_id INTEGER NOT NULL REFERENCES ingest_runs,
  PRIMARY KEY (race_key, horse_no));

CREATE TABLE IF NOT EXISTS results (
  race_key TEXT NOT NULL, horse_no INTEGER NOT NULL,
  data_state TEXT NOT NULL CHECK (data_state IN ('preliminary','final')),
  finish_pos INTEGER CHECK (finish_pos >= 1), crossing_pos INTEGER,
  abnormal TEXT NOT NULL CHECK (abnormal IN ('normal','scratched','excluded_at_start','excluded',
    'stopped','disqualified','demoted','remounted')),
  time_x10 INTEGER CHECK (time_x10 > 0), last3f_x10 INTEGER,
  corner1 INTEGER, corner2 INTEGER, corner3 INTEGER, corner4 INTEGER,
  final_win_odds_x10 INTEGER, final_place_low_x10 INTEGER, final_popularity INTEGER,
  source TEXT NOT NULL, run_id INTEGER NOT NULL REFERENCES ingest_runs,
  PRIMARY KEY (race_key, horse_no), FOREIGN KEY (race_key, horse_no) REFERENCES entries);

CREATE TABLE IF NOT EXISTS payouts (    -- 確定後払戻。オッズとは別テーブル
  race_key TEXT NOT NULL REFERENCES races,
  bet_type TEXT NOT NULL CHECK (bet_type IN ('win','place','bracket','quinella','wide','exacta','trio','trifecta')),
  combination TEXT NOT NULL,            -- 馬番2桁を - で連結
  data_state TEXT NOT NULL CHECK (data_state IN ('preliminary','final')),
  payout_yen INTEGER NOT NULL CHECK (payout_yen >= 0), popularity INTEGER,
  source TEXT NOT NULL, run_id INTEGER NOT NULL REFERENCES ingest_runs,
  PRIMARY KEY (race_key, bet_type, combination));

CREATE TABLE IF NOT EXISTS odds_snapshots ( -- 確定前オッズ専用。追記のみ
  race_key TEXT NOT NULL REFERENCES races,
  bet_type TEXT NOT NULL CHECK (bet_type IN ('win','place','bracket','quinella','wide','exacta','trio','trifecta')),
  combination TEXT NOT NULL, observed_at TEXT NOT NULL,
  time_is_approx INTEGER NOT NULL DEFAULT 0,
  odds_x10 INTEGER NOT NULL CHECK (odds_x10 >= 10), odds_high_x10 INTEGER, popularity INTEGER,
  source TEXT NOT NULL, run_id INTEGER NOT NULL REFERENCES ingest_runs,
  PRIMARY KEY (race_key, bet_type, combination, observed_at, source));

CREATE TABLE IF NOT EXISTS track_conditions ( -- 暫定と確定は別の行。追記のみ
  race_date TEXT NOT NULL, course_code TEXT NOT NULL,
  race_key TEXT NOT NULL DEFAULT '',    -- 開催日単位の情報は ''
  surface TEXT NOT NULL CHECK (surface IN ('turf','dirt','jump')),
  status TEXT NOT NULL CHECK (status IN ('provisional','final')),
  observed_at TEXT NOT NULL DEFAULT '',
  going TEXT CHECK (going IN ('firm','good','yielding','soft')), -- 良/稍重/重/不良
  going_raw TEXT,
  weather TEXT CHECK (weather IN ('fine','cloudy','rain','light_rain','snow','light_snow')),
  cushion_value REAL, moisture_goal REAL, moisture_4c REAL,
  source TEXT NOT NULL, run_id INTEGER NOT NULL REFERENCES ingest_runs,
  CHECK (status = 'final' OR observed_at <> ''),
  PRIMARY KEY (race_date, course_code, race_key, surface, status, observed_at, source));

CREATE TABLE IF NOT EXISTS quarantine (
  id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES ingest_runs,
  line_no INTEGER NOT NULL, reason TEXT NOT NULL, detail TEXT, raw TEXT NOT NULL,
  resolved_at TEXT, resolution TEXT);

CREATE TABLE IF NOT EXISTS anomalies (  -- 取り込んだが要確認
  id INTEGER PRIMARY KEY, run_id INTEGER REFERENCES ingest_runs,
  race_key TEXT, horse_no INTEGER, rule TEXT NOT NULL, detail TEXT);

CREATE TABLE IF NOT EXISTS conflicts (  -- ソース間・再取込時の値の食い違い
  id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES ingest_runs,
  table_name TEXT NOT NULL, row_key TEXT NOT NULL, column_name TEXT NOT NULL,
  old_value TEXT, old_source TEXT, new_value TEXT, new_source TEXT, action TEXT NOT NULL);

-- 下流スキル向けの入口
CREATE VIEW IF NOT EXISTS v_race_card AS   -- 発走前に使う。結果・確定オッズは含まない
  SELECT r.race_key, r.race_date, r.course_code, r.race_no, r.race_name, r.class_code, r.surface,
         r.distance_m, r.post_time, e.horse_no, e.frame_no, e.horse_id, e.horse_name, e.sex, e.age,
         e.carried_weight_x10/10.0 AS carried_weight, e.jockey_code, e.jockey_name, e.trainer_code,
         e.trainer_name, e.horse_weight, e.horse_weight_diff, e.entry_status
  FROM races r JOIN entries e USING (race_key);
CREATE VIEW IF NOT EXISTS v_final_results AS -- 事後検証・過去走集計に使う
  SELECT r.race_date, r.course_code, r.surface, r.distance_m, e.horse_id, e.horse_name, s.*
  FROM results s JOIN races r USING (race_key) JOIN entries e USING (race_key, horse_no)
  WHERE s.data_state = 'final';
CREATE VIEW IF NOT EXISTS v_prerace_odds AS  -- 発走時刻が分かり、それより前の観測だけ
  SELECT o.*, r.race_date || 'T' || r.post_time || ':00' AS post_at
  FROM odds_snapshots o JOIN races r USING (race_key)
  WHERE r.post_time IS NOT NULL AND o.observed_at < r.race_date || 'T' || r.post_time || ':00';
