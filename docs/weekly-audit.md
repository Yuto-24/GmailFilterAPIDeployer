# 週次フィルタ監査のオフライン試験

[Issue #39](https://github.com/Yuto-24/GmailFilterAPIDeployer/issues/39) の手動試験用です。保存済みの検索結果と Master XML を使います。認証、メール取得、配備、再分類、定期実行、外部モデルの呼び出しは CLI にありません。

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

`--proposals` を省くとレポートだけを作ります。既存の出力先は上書きしません。上の例では実行ごとに新しい出力先を用意します。入力・出力には検索条件やメールIDが含まれるため、非公開で管理してください。ルートの `weekly-audit/` は Git と Docker ビルドから除外しています。候補を `local/` や `local/masters/` に置いたり、配備に使ったりしないでください。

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

### 週次化の設定案

週に1回、当該週の照合済み入力を用意できた場合に限り、上記の集計処理を実行する案です。固定ファイルを毎週再集計しても新しい監査にはなりません。実行曜日・時刻、保護対象の Type、入力を更新する経路は運用前に確認します。現在はスケジューラ、通知、配備、メール変更のいずれも起動しません。
