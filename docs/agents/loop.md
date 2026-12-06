# Loop facts

Fork-only: upstream has no `docs/agents/loop.md`, so an upstream sync never conflicts with it. The `engineering-loop` skill reads it.

Worker model: mid for size/S or smaller

A tier, not a model id: Sonnet for Claude, resolved at launch to the newest generation. A small worker doesn't need the top tier, and the mid tier costs about half per item (agent-skills' trial). Leads and verifiers stay on the default. Undo: delete the line.

Lead autocompact: 150k

A top-level Claude lead compacts at 150k tokens instead of running to 200k or more. Every turn re-reads the whole context, so long lead contexts were the largest token cost in the loop. Undo: delete the line.

Cloud worker: claude-cloud, gate check:all, env omnigent-dev

Workers code and test in Claude cloud sessions in the `omnigent-dev` environment, so the build and test load leaves the owner's machines; the lead stays on the host and the Codex verifier runs in the kept worker's VM (the engineering loop's Cloud worker section; see Cloud verifier: worker session). The light gate is the same `mise run check:all` that the `gate` workflow runs. The worker also runs the pytest or vitest directories its change touches, as `.claude/skills/cloud-dev/SKILL.md` (In the VM) says, along with the VM's setup log, its `uv sync` line and the tests known to fail only in the VM. A cloud session clones the GitHub branch of the workspace it starts from, in the environment that workspace's `.claude/settings.local.json` names (`{"remote": {"defaultEnvironmentId": "<id>"}}`, the ID from `fork-env.sh OMNIGENT_DEV_ENVIRONMENT_ID`). The file is untracked; a cloud `start` writes it from the `env` on the `Cloud worker:` line (without that name it keeps a pin already there, else the main checkout's, else the environment named after the repository, else the account's `Default`). The lead pushes the branch before it starts a worker. Undo: delete the line.

Cloud verifier: worker session

The Codex verifier of a cloud worker's PR runs in that worker's VM, on its checkout, build and proof logs (the engineering loop's Cloud worker section, "Verifier in the worker's VM"), so a pass doesn't pay for a fresh host worktree, install and build again. The `omnigent-dev` environment therefore holds a ChatGPT access token (`CODEX_AUTH_JSON`, up to 10 days, no refresh token), a copy of a Codex login with the refresh token removed: taken from the host's own Codex login when that has a day left (read only, never refreshed), else from a dedicated seed login that `cloud_verifier.py` keeps fresh. An Omnigent scheduled task reseeds the environment every 2 days. The worker is started with `--keep` and closed when its PR lands. Undo: delete the line.

Affected tests: mise run check-fast

`check:all` plus pytest on the tests the change touches, picked from the git diff alone by `.claude/skills/cloud-dev/affected_tests.py` (the changed tests and the tests that name a changed module; the whole `tests` tree when a conftest, the test helpers or the dependency files change), so it runs the same on a fresh clone, in a cloud VM and in CI. It reads `GATE_BASE`, else the merge base with `origin/mine`. On a Mergify draft the `gate` workflow sets `GATE_BASE` to the commit below the draft's batch (one `Merge of PR <n>` per PR named in the draft's title), so the draft runs the tests of every PR it merges, and a batch stacked behind a whole-suite PR still runs only its own. The `gate` workflow runs it on Mergify's draft PR only, and that Actions run is the landing proof, so `land` runs no gate on the host; before the workflow runs the tests, `.claude/skills/cloud-dev/queue-skip.sh` asks the pack's `queue-select` whether every PR of the draft has an `affected-tests --record` pass for its head's tree and command, read with the policy of the base, and the tests are skipped only if so (a PR without a record, or an error, runs them); a worker's head check runs it in place of the full check. Undo: delete the line, and every gate runs `check:all` again.

The loop's policy (`approvals.py`'s settings block) is in `docs/agents/gatekeeper.md` under `## Policy`.

## Verification requirements

- **Desktop and mobile viewports for UI PRs**: Any UI or layout change must be verified on both desktop (for example `1500x900`) and narrow mobile viewports (for example `360x800` and `390x844`), asserting zero overlap and zero horizontal overflow.
- **Real browser media stack for audio/voice E2E**: Browser E2E tests covering microphone capture or WebRTC must launch Chromium with `--use-fake-device-for-media-stream --use-fake-ui-for-media-stream` and exercise real `getUserMedia` and `RTCPeerConnection` against a loopback peer, mocking only the upstream voice HTTP signaling endpoint — never JS-stubbing `getUserMedia` or `RTCPeerConnection` for the happy path.
- **Affected-only real Android WebView emulator proof**: Whenever a PR touches Android shell, WebView bridge, or mobile voice/media paths (`web/android/**`, `web/src/components/ComposerTalkButton.tsx`, `web/src/lib/nativeBridge.ts`, `tests/android_e2e/**`), run `mise run check-android-e2e` on a host that provides the `device:android-emulator` capability (`needs: ["device:android-emulator"]`) and include its wall-clock timing breakdown (`apk_build_s`, `emulator_attach_s`, `install_launch_s`, `test_run_s`, `total_s`) in the PR evidence. Unrelated PRs must not run the emulator lane (`affected_android_e2e.py` skips them immediately).

## Verifier brief

- For UI changes, check that proof covers both desktop and mobile viewports (`360x800` / `390x844`).
- For audio/voice E2E changes, confirm Chromium's real fake-media-stream stack is exercised instead of JS `getUserMedia` / `RTCPeerConnection` mocks.
- For PRs touching Android, WebView, or mobile voice/media paths, require affected-only real Android emulator E2E proof (`mise run check-android-e2e`) run on a host with the `device:android-emulator` capability (`needs: ["device:android-emulator"]`).
