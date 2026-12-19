# 週次フィルタ監査のオフライン試験

[Issue #39](https://github.com/Yuto-24/GmailFilterAPIDeployer/issues/39) の手動試験用です。保存済みの検索結果と Master XML を使います。認証、メール取得、配備、再分類、定期実行、外部モデルの呼び出しは CLI にありません。

## 合成データで試す

リポジトリのルートで Python 3.12 から実行します。入力は [合成データ8件](../tests/fixtures/weekly_audit/) だけです。出力先には新しいディレクトリを使います。

```bash
fixtures=tests/fixtures/weekly_audit
mkdir -p weekly-audit &&
trial=$(mktemp -d weekly-audit/example.XXXXXXXX) &&
out="$trial/result" &&
python3 scripts/weekly_audit.py --master "$fixtures/master.xml" --snapshot "$fixtures/snapshot.json" --protected-type Finance --proposals "$fixtures/proposals.json" --output "$out" &&
python3 gmail_filter_deployer.py validate --base "$fixtures/master.xml" --target "$out/candidate.xml"
```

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

読み取り処理 `capture` は呼び出し側が渡す読取クライアント、対象範囲、期間検索式を使います。ページングと最小メタデータ取得、履歴・ラベル定義の変化時の停止を合成クライアントで試験しています。実アカウントでの取得、期間・件数の運用条件、定期実行は未検証です。
