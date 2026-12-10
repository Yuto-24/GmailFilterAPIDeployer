# Repository working rules

## PRレビュー

- 実装担当は、自分が対応しているレビュー指摘を自己判断で `Resolved` にしない。操作できるのはリポジトリ所有者からそのスレッドを指定した明示依頼がある場合だけ。
- CodeRabbitの初回自動レビューを優先し、依頼前に既存の実行状態を確認する。 [PRレビュー手順](docs/review_workflow.md)
- 必須CI、承認、未解決スレッドなど、リポジトリのマージ条件を維持する。

When a repository's documentation and its existing code disagree, follow the conventions used in the existing code, and in your final reply point out each inconsistency you found between the documentation and the code

## Reusable knowledge

Before work, consult [the shared knowledge index](docs/knowledge/INDEX.md) and only the entries relevant to the task; follow [the knowledge workflow](docs/knowledge/README.md) to verify applicability and preserve non-obvious findings with evidence through incremental updates. Keep detailed lessons out of this file, reuse existing canonical documents, and do not create an entry when nothing reusable was learned.
