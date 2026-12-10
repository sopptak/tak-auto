# TAK AUTO shared development branch

- Use `origin/codex/phase1-ui-simplification` as the shared branch for TAK AUTO development on every device.
- Before editing, check for existing local changes and fetch the shared branch. Start from its latest commit. Keep any unrelated or uncommitted work intact. If histories diverge, inspect both sides and reconcile the relevant work before pushing.
- At the end of each task, commit the intended changes and push to the shared branch. Verify that GitHub contains the task commit and report its SHA. If the push cannot be completed, report the local commit and the blocker so the next device knows the work has not synced.
- Keep credentials, local data, and temporary runtime files out of Git.
- The owner has pre-approved routine deployments of verified TAK AUTO changes from this shared branch to the existing Render service `tak-auto-trend-factory`. Deploy the specific verified commit and confirm the live revision and health. No per-release approval is needed for these deployments.
- Changes to deployment branches or settings, paid services, and live SNS publishing still require separate authorization.
