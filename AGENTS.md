# Repository History Rules

- All agents, including subagents, must default to the existing main worktree.
  Before adding a worktree or cloning another copy, explain why it is needed
  and where it will live, then obtain explicit user approval. This also applies
  to isolated verification and history rewrites.
- For history cleanup, after creating an approved temporary checkout, fetch
  and safely align main in the original worktree with GitHub before rewriting.
  After an authorized push, return there and repeat the check before cleanup.
  Verify local main, origin/main and GitHub main have the same SHA and zero
  ahead/behind counts. Stop and report unexpected remote changes, unprotected
  local commits or any risk to uncommitted work. Never force-reset to align.
- At task completion, clean up only temporary checkouts created for this task.
  Verify the path, archive coverage and local changes (including untracked and
  ignored files) first. If any work may be lost, keep the checkout and report
  its path and reason. Do not delete branches or backups as part of cleanup.
- Read `docs/engineering-workflow.md` before changing history or publishing.
- New commits require a specific English Conventional Commit title and equivalent
  English/Chinese reasons, scope and evidence-backed verification notes.
- Authorized pushes to `main` must also pass the original-history archive workflow.
  Preserve original commits; archive links append snapshots, never replace history.
- Before any rewrite or branch deletion, verify old source heads are reachable in
  the cumulative archive and save/verify a complete bundle under
  `E:/IronsBot-history-validation`. Do not rely on after-the-fact automation.
- A request to commit without pushing also forbids pushing to the history archive.
- Use GITHUB_TOKEN for same-repository archives. For cross-repository writes,
  use an organization-owned GitHub App installed only on IronsBot-History-Archive.
  Grant Contents and Workflows read/write for full snapshots, disable webhooks
  and keep Actions disabled on the archive. Never reuse production credentials.
  Set HISTORY_ARCHIVE_APP_CLIENT_ID as an IronsBot Actions variable and
  HISTORY_ARCHIVE_APP_PRIVATE_KEY as an Actions secret (complete PEM).
  Verify the archive run and both parents before revoking a rotated key.
- By default, finish each independently verified change with a separate commit
  and append its original snapshot to the designated history archive before any
  historical folding. A later explicit no-commit/no-push instruction overrides
  this default. Archive authorization does not authorize development-branch
  publication, production configuration changes or deployment.
- Preserve work in progress, backups and source branches unless cleanup is
  explicitly authorized. Do not deploy or modify production configuration implicitly.
