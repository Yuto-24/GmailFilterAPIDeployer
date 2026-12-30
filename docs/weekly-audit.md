# 週次フィルタ監査

[Issue #39](https://github.com/Yuto-24/GmailFilterAPIDeployer/issues/39) の監査手順です。定期実行は[週次ワーカー](#週次ワーカー)を参照してください。合成データの試験にはオフライン専用の `scripts/weekly_audit.py` を使います。実アカウントの手動監査は後半の「実 Gmail を読み取り専用で1回監査する」を参照してください。

## Docker Compose で合成データを試す

リポジトリのルートで次のブロックを実行します。ホストへの Python のインストール、OAuth の準備、配備用コンテナの起動は不要です。初回ビルドにはベースイメージと依存パッケージの取得が必要です。

監査用サービス `weekly-audit` は明示的に指定して起動します。実行時はネットワークを無効にし、[合成データ8件](../tests/fixtures/weekly_audit/) を読み取り専用で渡します。`local/` はマウントしません。

```bash
mkdir -p weekly-audit &&
trial=$(mktemp -d "$PWD/weekly-audit/example.XXXXXXXX") &&
docker compose run --rm --build -T -v "$trial:/out" weekly-audit \
  --master /fixtures/master.xml --snapshot /fixtures/snapshot.json \
  --protected-type Finance --proposals /fixtures/proposals.json --output /out/result &&
docker compose run --rm -T -v "$trial:/out:ro" --entrypoint python weekly-audit \
  /app/gmail_filter_deployer.py validate --base /fixtures/master.xml --target /out/result/candidate.xml &&
printf '出力先 %s\n' "$trial/result"
```

実行ごとに新しい出力先を作り、監査後に候補 XML を読み取り専用で再検証します。出力先に書き込めない場合は、`LOCAL_UID` と `LOCAL_GID` をホストの `id -u` と `id -g` に合わせてください。監査だけを行う場合は `--proposals` と後続の `validate` を省きます。

## Python 3.12 で直接試す場合

```bash
fixtures=tests/fixtures/weekly_audit
mkdir -p weekly-audit &&
trial=$(mktemp -d weekly-audit/example.XXXXXXXX) &&
out="$trial/result" &&
python3 scripts/weekly_audit.py --master "$fixtures/master.xml" --snapshot "$fixtures/snapshot.json" --protected-type Finance --proposals "$fixtures/proposals.json" --output "$out" &&
python3 gmail_filter_deployer.py validate --base "$fixtures/master.xml" --target "$out/candidate.xml"
```

## 期待する結果

`report.json` で通常受信4件、Inbox 4件、重複3件、通常受信の未ラベル2件を確認できます。通常受信の Type 漏れは `a, c, h`、Delete と NeedsReview の競合は `b` です。例の候補は `a` を根拠とする Type/News 1件です。検証結果は追加1、削除0、Delete と Trash の追加・削除はすべて0になります。

`--proposals` を省くか、空の配列 `[]` を渡すとレポートだけを作ります。オフライン監査の CLI は成功時に件数だけを表示します。失敗時は検索条件やパスが含まれ得る例外の詳細を表示しません。既存の出力先は上書きしません。上の例では実行ごとに新しい出力先を用意します。入力・出力には検索条件やメールIDが含まれるため、非公開で管理してください。ルートの `weekly-audit/` は Git と Docker ビルドから除外しています。候補を `local/` や `local/masters/` に置いたり、配備に使ったりしないでください。

## 入力と集計の読み方

- `master_sha256` は指定した XML のファイルハッシュです。`messages` の各行は一意の `id`、システムラベルIDの配列 `system`、ユーザーラベル名の配列 `user` を持ちます。
- `normal` は再分類と同じ除外集合（SENT、DRAFT、SPAM、TRASH、CHAT）を除いたメール、`inbox` は INBOX 付き、`unlabeled` は通常受信のうちユーザーラベルがないメールです。Inbox 自体の未ラベルも `inbox.unlabeled` に出ます。各集合は重なるため、件数を足して総数にはできません。
- `periods` は期間名ごとに取得済みのIDを指定します。各期間と各集合の共通部分を集計します。例の week、month は合成データの区分です。日数や保護対象は運用の既定値として決めていません。
- `type_gaps` は Type/ 配下のラベルがないIDです。`delete_needs_review` は Action/Delete と Action/NeedsReview の併存です。`--protected-type Finance` は Type/Finance とその子を対象として Delete との併存を調べます。複数指定できます。未指定時は保護対象の判定を行わず、`protected_types` は空です。
- `query_hits` は再分類の `search_spec` が出す個々の検索式と、監査範囲内で一致したIDの対応です。該当なしは空配列で表し、検索結果の欠落はエラーになります。入力範囲外のメールや、取得時の検索精度は検証できません。
- `delete_non_trash` は Trash 外で既に Action/Delete が付いた集合です。`delete_matches` は Master 内の既存 Delete 条件ごとの一致IDです。ラベルがなくても条件に一致したものは `delete_missing_trash` と `delete_missing_non_trash` に分けます。Trash 内でラベルも条件一致もないものだけが `uncovered_trash` に残ります。いずれも調査用です。

## 候補の検証範囲

この試験では、人が明示した Type ラベル追加案だけを扱います。`properties` に XML の条件とラベル、`evidence_ids` に根拠のIDを指定します。対象が空、通常受信の Type 漏れ以外を含む、検索結果と根拠が一致しない場合は候補を出しません。ラベルの意味の妥当性や、将来届くメールへの効果は人が確認する必要があります。

元の全ルールを保持し、追加後の XML を既存のコンパイラで比較します。明示した追加以外の差分、重複、上限超過があれば候補を公開しません。新しい条件を自動推測したり、既存 Delete の条件を広げたりする機能はありません。

読み取り処理 `capture` は呼び出し側が渡す読取クライアント、対象範囲、期間検索式を使います。ページングと最小メタデータ取得、履歴・ラベル定義の変化時の停止を合成クライアントで試験しています。この関数は単一の検索範囲を扱います。複数の標本の取得やスケジュール登録は行いません。

## 週次実行前の手動確認（スケジュール未登録）

### 入力を確認する

1. 配備履歴の Master ハッシュと対象 XML を照合し、同じアカウントの現行フィルタを既存のコンパイル・正規化方式で比較します。差分があれば、その XML を現行の正本として扱わずに原因を確認します。
2. 通常受信の最新1,000件と Inbox の最新3,000件は別々に取得し、各上限を適用してから重複を除きます。各標本の所属を `periods.normal_sample` と `periods.inbox_sample` に残します。全体の `all.normal` には Inbox から取得した古いメールも入るため、標本別の集計には `periods.normal_sample.normal` と `periods.inbox_sample.inbox` を使います。
3. 期間別の Inbox は Inbox 標本との共通部分を使います。Trash と既存 Delete 条件の照合は別に行い、標本内の結果をメールボックス全体の件数として扱わないでください。処理中に履歴、ラベル定義、Master が変わった場合は同一時点の結果として採用しません。
4. 手動監査での照合に必要な ID は、端末内で `messages`、`periods`、`query_hits` に共通の連番に置き換えられます。本文、件名、送信者、認証値は入力に不要です。Master や検索式自体にも個人情報が含まれ得るため、入力・結果を PR や実行ログに貼らないでください。

### オフラインの集計だけを1回試す

上の手順でビルドしたイメージを使います。以下は合成データの例です。既に照合した入力を使う場合は、冒頭の2変数にそれぞれのファイルの絶対パスを指定します。ディレクトリ全体や認証ファイルは渡しません。

```bash
master="$PWD/tests/fixtures/weekly_audit/master.xml"
snapshot="$PWD/tests/fixtures/weekly_audit/snapshot.json"
test -f "$master" && test -f "$snapshot" &&
mkdir -p weekly-audit &&
trial=$(mktemp -d "$PWD/weekly-audit/check.XXXXXXXX") &&
docker compose run --rm -T --no-deps --pull never \
  -v "$master:/input/master.xml:ro" -v "$snapshot:/input/snapshot.json:ro" \
  -v "$trial:/out" weekly-audit \
  --master /input/master.xml --snapshot /input/snapshot.json --output /out/result &&
test -s "$trial/result/report.json" && test ! -e "$trial/result/candidate.xml" &&
printf '監査レポート %s\n' "$trial/result/report.json"
```

### 実 Gmail を読み取り専用で1回監査する

`scripts/live_weekly_audit.py` は毎回 Gmail API から入力を取り直し、同じオフライン集計関数をメモリ上で実行します。標準出力は件数の JSON のみです。スナップショット、検索式、候補 XML、更新した認証値をファイルに保存しません。配備や再分類、メールの変更、モデル呼び出しは行いません。既存の `message_token.json` 自体には変更権限があります。監査のコードが使う Gmail API はプロフィール取得とフィルタ・ラベル・メッセージ ID の一覧取得だけです。

以下は Linux と GNU date での手動試験例です。リポジトリのルートで `MASTER` に配備済み XML の絶対パスを指定してください。`local/run_plan.json` のアカウント・対象ハッシュ、`.env` の `GMAIL_EXPECTED_EMAIL`、認証アカウント、現行フィルタの意味が一致する必要があります。監査だけを実行するコンテナには3ファイルを読み取り専用で渡します。

```bash
docker build -t gmail-audit:local .
```

次のブロックは実行時点から期間を計算します。例では Trash は直近7日、Inbox は直近30日と年初から実行時点までです。期間は Gmail の `after:` と `before:` に渡す Unix 秒です。運用の既定値はありません。

```bash
(
  set -eu
  export TZ=Asia/Tokyo
  now=$(date +%s)
  year=$(date -d "@$now" +%Y)
  start=$(date -d "$year-01-01" +%s)
  MASTER="${MASTER:?}" scripts/run_weekly_audit.sh \
    --trash-window "$((now - 7*86400))" "$now" \
    --inbox-window "$((now - 30*86400))" "$now" --inbox-window "$start" "$now"
)
```

- `normal` と `inbox` は独立した標本です。`sample_overlap` は両標本の共通件数、`inbox_periods` は指定順に各期間と Inbox 標本が重なる件数・所見です。保護対象を判定するときだけ `--protected-type` を指定します。未指定時は保護 Type との競合件数を省きます。
- `trash`、`trash_missing_delete`（条件一致・ラベルなし）、`uncovered_trash`（条件一致もラベルもなし）は指定期間の Trash が対象です。
- `delete_label` と `delete_conflicts` は標本外を含む全 Action/Delete、`delete_non_trash` はそのうち Trash 外の件数です。`delete_matches` は全既存 Delete 条件の一致集合の和集合、`delete_missing_trash` と `delete_missing_non_trash` はそのうちラベルがない件数です。個別の検索を既存の再分類と同じ方式で合成します。ラベルがなくても条件で照合でき、既存 Delete の意味は変わりません。
- 各ラベルの ID 一覧をページ末尾まで取得し、対象との共通部分からラベル所属を復元します。通常受信・Inbox の上限は API の総呼び出し数を制限しません。ラベル数、条件数、ページ数に応じて取得時間が延びます。検索インデックスの遅延は検出できません。
- 取得後に現行フィルタ、ラベル、履歴、Master、配備記録を再確認します。単一ファイルのマウントはホストのファイル置換に追随しないため、起動スクリプトはホスト上でも実行前後の Master と配備記録のハッシュを照合してから結果を表示します。時刻などで変わり得る Delete の検索式は標本外も含めて再照合します。不一致や通信エラーで完了できなければ件数を出さず非ゼロで終了します。途中結果は使わず、入力と状態を確認して最初からやり直してください。

## 週次ワーカー

2026-12-28 に #39 の実行時刻と共通 Gmail Notifications Bot の利用が承認されました。Compose の `audit-worker` が毎週月曜 07:00 JST（日曜 22:00 UTC）から取得、候補生成、レポート作成、Slack 通知を順に行います。LLM、Dot、ホストの cron、ホストの Python は使いません。本番の有効化は別途承認後です。通常の `docker compose up` では対象外で、プロファイルを指定しても `AUDIT_ENABLED=true` がなければ監査・通知を開始しません。

- 通常受信の最新1,000件と Inbox 最大3,000件を別々に取得します。Inbox の直近30日・年初以降はその標本との共通部分です。Trash は実行時点から直近7日間の日付のメールが対象です。ゴミ箱に移した日時は使いません。
- Master のハッシュと配備記録、アカウント、現行フィルタを照合し、取得中の履歴・ラベル定義・フィルタ・マウント中の Master と配備記録の変化をチェックします。候補生成・集計の完了後に、相対日付などで変わり得る Delete 条件の全一致集合を再取得します。標本外も含めて初回と違えば候補と集計をすべて破棄し、通知せず再試行します。ID 一覧の一部は読み取り専用 GET をまとめて要求します。Gmail の本文・件名・送信者ヘッダーを取得しません。
- 提案はラベルの追加だけです。既存 Type は Delete 候補から除外しません。既存分類や既読状態の変更、フィルタの配備、削除、Trash への移動は行いません。XML や実行用の差分は出力しません。
- 通知先は `#prj_gmail-filter`（`C0CME3RHG2D`）に固定しています。結論を先に示し、件数、対象週と集計時刻、辞書の行番号を整形します。末尾に復旧用の監査IDと試行IDを付けます。メールアドレス・検索式・ドメイン・件名・個別のラベル名・Gmail の ID・秘密情報は出しません。

### 配置と移設

アカウントごとに入力・設定・状態を分離し、Slack 認証にはホスト上の共通ファイルを直接使います。入力と設定はディレクトリ内の指定ファイルだけを読み取り専用で渡します。状態専用ディレクトリには認証や設定を置かないでください。

| .env の設定 | コンテナ内 | 内容 |
| --- | --- | --- |
| `AUDIT_INPUT_DIR` | `/input/message_token.json`、`/input/run_plan.json` | 既存の Gmail 認証と配備記録。配備用 `token.json` や他のファイルは渡さない |
| `AUDIT_MASTER_FILE` | `/input/master.xml` | 現在配備中の XML 1 ファイルのパス。省略時は入力元の `masters/master.xml` |
| `AUDIT_SETTINGS_DIR` | `/settings/schedule.json` | `schedule.json` のみ |
| `AUDIT_SLACK_TOKEN_FILE`（省略可） | `/run/secrets/slack_bot_token` 読み取り専用 | 既定は Compose 実行ユーザーの `${HOME}/.config/gmail-notifications/slack-bot-token` |
| `AUDIT_STATE_DIR` | `/state` 読み書き | 週別の状態・再試行可能時刻・排他ファイル。メールや通知本文は保存しない |

2026-12-28 の #39 レビュー対応で個別ファイルに限定しました。更新前に `AUDIT_MASTER_FILE` に配備記録とハッシュが一致する XML の実パスを指定してください。独自の Compose 定義も上表のファイル単位のマウントに変更します。ワーカーはホスト上の XML を自動選択しません。入力がない場合は起動できず、配備記録と不一致なら通知しません。OAuth の更新はメモリ内のみです。設定・状態は既定では Git 対象外の `weekly-audit/` 配下です。別の場所に置く場合もリポジトリ外の非公開ディレクトリを使います。秘密は Dockerfile、ビルド引数、Compose の環境変数に含めません。ファイルの権限と `LOCAL_UID`・`LOCAL_GID` を合わせてください。

#### 別端末への移設

1. 旧ホストで `docker compose stop audit-worker` を実行します。新旧ワーカーを同時稼働させないでください。
2. 承認済みの方法で Gmail の入力・配備履歴、`schedule.json`、`AUDIT_STATE_DIR` 全体を移します。Slack の秘密は移設対象から外します。旧設定ディレクトリに `slack_bot_token` が残っていても移さず、共通ファイルもコピーしません。
3. 移設先で Dot 管理の共通ファイルを利用します。既定の場所ならパスの設定は不要です。別の場所にある場合だけ、`.env` の `AUDIT_SLACK_TOKEN_FILE` にその絶対パスを指定します。Linux のファイル所有者とワーカーの `LOCAL_UID` を合わせ、権限 0600 を維持します。ファイルの内容を表示する必要はありません。
4. 週別ファイルの移行を確認します。空の状態で起動すると同じ週も未実行として扱われます。同じ状態ディレクトリでの排他には `flock` と原子的なファイル置換に対応したファイルシステムが必要です。離れた端末にある別々の状態コピー間では排他できません。
5. `AUDIT_ENABLED=false` を維持し、[隔離試験](#通知の前提と隔離試験)で動作を確認します。本番起動は別途承認後です。

### 設定と候補の読み方

Compose は `AUDIT_TIME_JST=07:00` を既定値とし、旧 `schedule.json` の `time_jst` より優先します。ホストの現地時刻にかかわらず、期限・年初・通知の集計時刻・状態ファイルの日付には JST を使います。

次は合成データ用の `schedule.json` です。`first_monday` は対象開始の月曜日です。日付・再試行間隔・出現回数・辞書は例であり、本番用の既定値はありません。

```json
{
  "expected_email": "test@example.invalid",
  "first_monday": "2026-12-28",
  "retry_seconds": 300,
  "min_occurrences": 2,
  "domains": ["test.invalid"],
  "patterns": [
    {"terms": ["weekly", "digest"], "label": "Action/Delete"},
    {"terms": ["order"], "label": "Type/Shopping"}
  ]
}
```

非公開の辞書に送信ドメインと一般的な件名語・提案先の対応を用意します。ワーカーは辞書の組み合わせを Gmail 検索で照合して、毎回根拠のあるものだけを抽出します。辞書外のドメインや分類の自動推測はありません。`D1 P2` は上の例なら `from:@test.invalid subject:order` に対する `Type/Shopping` の追加案です。番号は各配列の先頭を1とします。過去の通知を参照する場合は対応する辞書の並びを保持してください。

1. 同じドメインとすべての件名語に一致する標本が `min_occurrences`（2以上）に達したものを抽出します。単語には文字・数字・下線・ハイフンを使えます。
2. Delete の根拠は直近 Trash の既存条件・ラベル対象外です。全期間の一致がすべて Trash にあることも求めます。Type は全期間の一致がすべて通常受信標本の Type 漏れのときだけ提案します。
3. 既存 Delete 一致・付与済み、スター付き、NeedsReview に重なる案、Master と正規化後の条件が同じ案、個別検索の積集合と複合検索が異なる案を外します。候補同士で対象が重なれば両方を保留します。将来の誤一致を保証するものではありません。

### 起動補完・障害時の扱い

- 30秒ごとに直近の実行予定を確認します。起動時にその週が未完なら、起動時点の新しい標本で1回補完します。複数週停止していた場合も過去の標本を再現できないため、直近の期限到来分だけを扱います。日付のファイルがなければ未実行、`auditing` は取得中、`retry` は再試行待ち、`sending` は送信中または結果不明、`sent` は通知済みです。
- 送信前の障害、Slack の明示的な拒否や HTTP 429 は設定間隔後に再試行します。429 の `Retry-After` も尊重します。通知の再試行では同じプロセス内の集計だけを再利用し、再起動後は必要に応じて再集計します。
- 投稿前に `sending` をディスクに確定し、Slack の成功応答・チャンネル・投稿時刻の確認後に `sent` とします。送信後のタイムアウト、内部エラー、強制終了などで成否が不明なら自動再送しません。週が変わってもその週の履歴は残ります。Slack 側の閲覧権限は要求しません。
- 監査IDはアカウント別の週次履歴ごとに、試行IDは Slack に送るたびに乱数で発行します。どちらもメールアドレスやメールの情報から生成しません。同じ週の再送では監査IDを維持し、集計を再利用する場合も試行IDを更新します。投稿前に両方を週次履歴に保存します。

#### 取得後の再照合で停止した場合

手動監査は集計前、週次ワーカーは候補生成・集計後に再照合します。この診断を含む版では、最初に停止した照合項目だけを標準エラーに出します。手動監査は `監査停止 HISTORY_CHANGED` の形式で終了 1、週次ワーカーは `weekly audit stopped HISTORY_CHANGED` の形式で失敗した試行ごとに1回です。再試行の待機中には繰り返しません。通知や週別状態には診断を追加しません。

| 照合順 | コードの先頭 | 比較対象 |
| --- | --- | --- |
| 1 | `FILTERS` | 現行フィルタと取得開始時の Master の意味 |
| 2 | `DELETE_RESULTS` | 変化し得る Delete 条件の全一致集合（該当条件がある場合） |
| 3 | `LABELS` | ラベル定義 |
| 4 | `HISTORY` | Gmail の履歴位置 |
| 5・6 | `MASTER`、`PLAN` | マウント中の Master、配備記録の各ファイルハッシュ |
| 7 | `SETTINGS` | 週次ワーカーが読み込んだ設定 |

`_CHANGED` は比較値の不一致、`_CHECK_FAILED` は読み取りや変換の例外による照合不能です。後続項目は未確認です。たとえば `HISTORY_CHANGED` は通常の新着でも起こり得ます。履歴の明細は取得しないため原因は確定できません。どちらの停止でも途中結果を破棄し、候補ゼロとして扱いません。取得前の失敗や通知の再試行はこの分類の対象外です。

#### 次の定期監査で確認する手順

1. 既存の定期実行を待ちます。手動監査の追加実行、コンテナの再作成、週別状態の変更は不要です。
2. 対象週の状態を読み取り専用で確認します。`retry` は未完了です。診断対応版では対象時間帯のワーカーログの固定コードを確認します。旧版の `retry` だけでは停止項目を特定できません。送信結果が不明なら下記の復旧手順に従います。
3. `sent` になったら既存の通知の対象週・監査ID・試行IDを週別状態と端末内で照合し、集計時刻と件数を確認します。通常受信は最大1,000件、Inbox は最大3,000件、各期間の Inbox は Inbox 標本数以下です。追加候補の総数と明細行数が合い、各明細の標本件数が全期間件数以下であることを確認します。認証やログ原文を共有せず、結果は集計だけで記録します。通知の再試行では同じ集計が使われることがあります。
4. これで確認できるのは週次ワーカーの候補照合と集計・通知です。標本を保存しないため、通知から実候補の独立照合や XML の `validate` は再現できません。これらの受入には同じ実行内で標本を破棄する前の検証が必要です。

#### 送信結果が不明な場合

1. `sending` で停止した場合だけ、対象アカウントの状態ディレクトリの `YYYY-MM-DD.json`（対象週の月曜日）を確認し、その時点の `audit_id` と `attempt_id` を控えます。
2. 指定チャンネルの共通 Bot 投稿で週と両方の ID を照合します。一致した投稿があれば、下記の引数を**確認時に控えた値**に置き換えて実行します。未投稿と確認できた場合だけ末尾を `retry` に変更します。成否が不明なら保留します。

   ```bash
   docker compose run --rm --no-deps audit-worker --reconcile YYYY-MM-DD AUDIT_ID ATTEMPT_ID sent
   ```

3. コマンドは通信せず、排他中に週・状態・両方の ID が一致した場合だけ履歴を更新します。拒否されたら新しい試行を改めて確認します。自動再試行は現在の対象週に限ります。

旧版の `sent` と `sending` も自動再送しません。旧版の ID がない `sending` は投稿と安全に照合できないため、このコマンドでは変更できません。更新前に旧版で未確定の投稿がないことを確認してください。

### 共通 Gmail Notifications Bot

Dot が管理する共通ファイルを Compose の `secrets` で `audit-worker` だけに渡します。共有元の親ディレクトリはマウントしません。トークン値を環境変数・設定ファイル・コマンド・ログ・Git に入れず、従来の `scripts/install_audit_token.sh` にも渡さないでください。旧 `/settings/slack_bot_token` へのフォールバックはありません。ワーカーは自身の UID が所有する通常ファイル（0400 または 0600）のみを受け付けます。

通知先は `AUDIT_SLACK_CHANNEL=C0CME3RHG2D` に固定します。共通 Bot が参加する他のチャンネルには送りません。ワーカーは Slack の認証試験やチャンネル探索を行いません。

**認証・配備記録・Master・設定・共通 Bot ファイルを置換した場合**、既存コンテナの単一ファイルマウントが古いファイルを参照することがあります。運用中の更新が承認されている場合は、対象のパスと配備記録を確認し、週別状態を保持したまま `docker compose up -d --no-deps --force-recreate audit-worker` で再作成します。

### 通知の前提と隔離試験

本番には既存の Google OAuth 更新・Gmail 読み取り経路に加え、`https://slack.com/api/chat.postMessage` への HTTPS 接続と、対象チャンネルに参加して投稿できる Slack Bot（`chat:write`）が必要です。ユーザートークンは受け付けません。Webhook、Slack の履歴取得、LLM、外部スケジューラは使いません。Bot の新規作成、権限付与、実投稿、課金や本番起動はこの変更に含みません。

本番の別途承認後に限り、入力・設定・状態を準備して `AUDIT_ENABLED=true` を設定し、`docker compose up -d --no-deps audit-worker` でワーカーだけを起動します。明示的に停止するには `docker compose stop audit-worker` を使います。

隔離試験はローカルに用意した監査イメージ名を指定します。実設定を渡さずネットワークを無効にし、合成 Gmail とコンテナ内ループバックの模擬 Slack を使います。一時 HOME に合成ファイルを用意し、既定パスと移設先の別パスで読み取り専用マウント、Git 除外、ログ非表示を検証します。UTC 設定で期限直前0件・期限到来1件、東京設定で再起動後0件、履歴を移設してロサンゼルス設定で同じ週0件・翌週1件を確認します。

```bash
AUDIT_TEST_IMAGE=gmail-audit:local tests/compose_audit_smoke.sh
```
