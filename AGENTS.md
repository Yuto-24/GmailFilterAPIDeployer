# Repository working rules

## Basic specification approval

- Obtain Yuto's explicit approval before implementing a new or changed basic specification. This includes user-facing behavior, scope, defaults and limits, decision rules, data retention and sync, failure behavior, costs, safety, and compatibility. Record the decision in the relevant issue or canonical specification. Approval to implement, test, open or merge a PR, or release does not approve undecided specifications.

## Pull request reviews

- Implementers must not mark a review finding they are addressing as `Resolved` on their own. Resolve it only if the repository owner explicitly asks you to close that specific thread.
- CodeRabbit is optional. Check the initial automatic review status before any request. [PR review procedure](docs/review_workflow.md)
- Independent review is optional unless explicitly requested or required by an existing gate.
- Preserve the repository's merge requirements, including required CI, approvals, and resolution of review threads.
- Wait for or continuously monitor CI or external reviews only when explicitly requested. A request to check status means one snapshot; a push or PR update does not start monitoring. Report pending checks without treating them as passed. Keep all mandatory checks and pre-merge requirements.

When a repository's documentation and its existing code disagree, follow the conventions used in the existing code, and in your final reply point out each inconsistency you found between the documentation and the code

## Reusable knowledge

Before work, consult [the shared knowledge index](docs/knowledge/INDEX.md) and only the entries relevant to the task; follow [the knowledge workflow](docs/knowledge/README.md) to verify applicability and preserve non-obvious findings with evidence through incremental updates. Keep detailed lessons out of this file, reuse existing canonical documents, and do not create an entry when nothing reusable was learned.
