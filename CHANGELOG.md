# Changelog

All notable public changes to Agentflow are documented here. The format is
based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versions
follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.0.14] - 2026-12-31

### Added

- Add a read-only `agentflow status [path]` command summarizing Git, config,
  Beads workspace status, active controllers, and readiness checks.
- Support optional project-level `"check"` commands in `.agentflow/config.json`
  and `.agentflow/config.local.json`, alongside repo-agnostic readiness
  detection for Python, Node, Go, Rust, Make, Just, and GitHub Actions.
- Add `claude-sonnet-5.6` and `claude-opus-5.6` routes for GitHub Copilot CLI
  in `policies/models-v2.json`.
- Add tracked-only scanning and AST circular-import verification across
  `src/agentflow/` in `scripts/validate.py`.

### Changed

- Modularize the monolithic `src/agentflow/cli.py` into 14 acyclic modules
  under `src/agentflow/commands/` behind a compatibility facade.
- Centralize atomic writes, cross-platform `0600` file locking, TOML loading,
  and UTC helpers in `src/agentflow/_fs.py` and unify secret scanning in
  `src/agentflow/privacy.py`.
- Remove unused experimental subsystems (`codex` app-server prototype and
  `[codex]` extra, `prose` editor lane, macOS-only `isolation` wrapper, `wait`
  helper, and unused adapter registry) and move git-history scanning to
  `scripts/ci/publication.py` using streaming `git cat-file --batch`.

### Fixed

- Check symlink confinement before resolving paths in `provider_argv.py`.
- Handle naive ISO timestamps during receipt pruning in `memory_runtime.py`.
- Use word-bounded worker-approver detection in `search.py`.
- Restore `SIGTTOU` and make timeout cleanup signal-safe in `execution_limits.py`.
- Fix directory descriptor lifetime and index matching in `assets.py`, default
  archive paths and Windows `os.getuid` handling in `history.py`, sentinel
  budget checks in `memory.py`, and deadline sleep clamping in `ci.py`.

## [0.0.13] - 2026-11-19

### Changed

- Recommend uv-managed Python 3.11 for tagged installs and reinstalls, and
  document recovery from a removed interpreter, launcher backup and rollback,
  and restricted use of `--force`.
- Update the optional Codex SDK/runtime pin to 0.170.0; its guarded worker lane
  remains disabled pending the existing permission and isolation evidence.
- Replace new-project model allowlists and profile pins with controller-selected
  `modelrouter` preferences. New exact model identifiers do not require a release.
  Existing policies remain active until an explicit, backed-up migration;
  budgets, deadlines and runtime model checks remain enforced.

### Fixed

- Probe actual provider and Herdr CLI capabilities before reserving attempts;
  use Copilot's current `--reasoning-effort` flag.
- Bootstrap supervised providers through an owned Herdr workspace and short,
  quoted launch-script command, avoiding canonical terminal line limits while
  retaining environment, diagnostics and pending session identity.
  Ambiguous submissions cannot authorize duplicate launches.
- Allow owner-authenticated continuation to distinct ready work after a signed,
  proven pre-launch CLI rejection, without resetting execution history.

## [0.0.12] - 2026-10-31

### Added

- Measure the exact outbound package in `handoff preflight`: handoff, manifest,
  context, and pinned skill files, with file count, total and duplicate bytes,
  and a package digest. Owners can declare byte limits per task class and
  provider in `package_limits`. Agentflow ships none, so an undeclared limit is
  reported as uncalibrated. A package over its declared limit fails preflight
  unless an owner approves that exact digest with `--package-exception` and
  `--decision-ref`. See [#67](https://github.com/saintdle/agentflow/issues/67).

- Require an explicit review verdict from external review handoffs. The
  authenticated result must carry `approve` or `changes-requested`, bound to the
  reviewed base and the exact handoff. A missing, malformed, stale, or
  mismatched verdict is rejected as unavailable; a clean exit is never
  approval. External review handoffs created earlier must be regenerated. See
  [#67](https://github.com/saintdle/agentflow/issues/67).

- Add `--allowance-credits`, `--actual-credits`, and `--estimated-credits` to
  `usage record`. Actual usage requires a provider-authoritative source, and
  allowance overshoot is computed only from actual usage, never from an
  estimate. See [#67](https://github.com/saintdle/agentflow/issues/67).

- Pass `hosted-runtime` and `architecture-specific` acceptance rows only when
  `acceptance set --evidence-lane` names the same lane. Mark rows that need
  end-to-end proof with `acceptance create --whole-chain`. Those rows pass only
  with `--evidence-scope whole-chain`. New matrices record
  `evidence_boundary`, so validation, root completion, and native acceptance
  reject a hand-edited cross-lane pass. Older matrices keep validating. The
  planning and diagnosis skills now state that a settings API response or
  component receipt is not executable readiness. See
  [#69](https://github.com/saintdle/agentflow/issues/69).

- Add `agentflow budget freeze|revise|approach|status`. A root can freeze its
  approved graph size and launch cap at execution approval, so added tasks,
  retries, and context rotation cannot raise the cap. Reaching the cap blocks
  dispatch until an approved revision is appended. Earlier caps and the
  consumption at each revision are kept. A named approach stops after two
  recorded failures, including on replacement tasks, until an owner decision is
  recorded. Roots without a frozen baseline are unchanged. See
  [#65](https://github.com/saintdle/agentflow/issues/65).

- Add a conditional controller-observed native-return lane with visibility
  reporting, claim-bound session observations, and acceptance on a separate
  owner-approved task. It does not authenticate managed results or grant
  publication authority. See [#59](https://github.com/saintdle/agentflow/issues/59).

- Audit root completion in `controller status`. Every task under the root,
  including CI gates, is read from one complete listing. Open work or
  unaccepted CI results keep the root incomplete. `ci supersede` records that a
  passing CI result on a newer commit replaces a failed gate without rewriting
  the original evidence. `controller rotate` writes a terminal packet with
  nothing to continue once a closed root's audit is complete. See
  [#57](https://github.com/saintdle/agentflow/issues/57).

- Add `agentflow ci watch-commit` for read-only, paginated observation of an
  explicit workflow set on one exact commit SHA. It reports missing, pending,
  failed, duplicate, drifted, unavailable, and deadline states without writing
  Beads state or rerunning workflows. See
  [#63](https://github.com/saintdle/agentflow/issues/63).

### Changed

- Run macOS CI on the pinned `macos-15` ARM64 runner image because GitHub
  retires `macos-14` on November 2, 2026. Coverage stays at Python 3.10 and
  3.14 plus the pull-request Beads smoke test. The required check names become
  `Unit (macos-15, Python 3.10)` and `Unit (macos-15, Python 3.14)`. See
  [#55](https://github.com/saintdle/agentflow/issues/55).

### Fixed

- Reconcile CI gate closure after a lost acknowledgement using one bounded
  read-back of the exact gate and immutable check receipt. Repeated observations
  reuse closed failure-triage tasks and never rerun workflows. Pending,
  malformed, mismatched or unavailable evidence returns exit `2`; exact
  passed-and-closed replay returns `0`. See [#52](https://github.com/saintdle/agentflow/issues/52).

- Bind task authority to protected native claim-event identities. Reclaiming and
  regranting to the same actor fences stale launches and authenticated results,
  including a generation change during renewal. Existing unsealed executions
  require operator recovery. Automatic reclamation and HTTP remain disabled.

- Reconcile resolved provider identities and active execution budgets after an
  authenticated controller resume rotates its fencing epoch. Preserve the
  original signed launch, deadline and attempt ledger while rejecting foreign
  controller continuity, future or malformed epochs, and changed claims.

## [0.0.11] - 2026-10-19

### Changed

- Require Beads 1.3.1 or later. Pull-request integration runs against pinned
  1.3.1 on Linux and macOS; the scheduled lane also exercises an isolated
  shared Dolt server and restoration/upgrading of a sealed 1.1.0 fixture.
- Renew native Beads task leases with the recorded claim actor during
  controller supervision and before protected launches/result acceptance.
  Failed renewal persists a claim fence and requires operator recovery.
  Completion closes tasks with their recorded actor.
- Use compact queue/graph discovery followed by full exact-task reads and
  claims. Recognize explicit proxy topology and nested shared-server config;
  reject unsupported proxy row caps without discarding them.
- Follow the [workspace upgrade guide](docs/BEADS_UPGRADE.md) before opening
  an existing store. Automatic reclamation and Beads HTTP transport remain
  disabled.

## [0.0.10] - 2026-10-14

### Added

- Added task-linked feedback intake, dispositions, and reports that link
  accepted items to a Beads acceptance row, require passed evidence to mark them
  fixed, and detect later changes to linked evidence and artifacts. This tracks
  workflow evidence; provider proofs and output-quality gains are not
  established.
- The controlled-rework workflow now blocks broad writer dispatch until a
  bounded pilot passes independent controller validation against project-owned
  criteria and declared checks.

### Changed

- Controller drain causes now persist through task draining and expiry recovery,
  then are archived with an authenticated resolution before continuation.

### Removed

- The obsolete `agentflow migrate legacy` dry-run/apply/rollback cutover and
  its `agentflow.migration` module, now that the original local coding-agent
  to Agentflow transition is complete. Ordinary install, upgrade, and policy
  migration paths are unaffected.

## [0.0.9] - 2026-10-07

### Added

- New project configurations created by `agentflow init` now enable
  metadata-only memory by default while keeping prompt recall off. The
  `--no-memory` option opts out for a newly created config; legacy and
  uninitialized runtime defaults remain disabled, and existing values are
  preserved.

- Added opt-in paired baseline/treatment usage evaluation with explicit case
  IDs, provider/model/effort boundaries, accepted-result deltas, observed task
  metrics, and visible missing, invalid, unmatched, or duplicate data.

- Codex history manifests now retain request-level usage metadata. Context audits
  distinguish maximum request input from aggregate totals and the explicitly
  labeled legacy input-plus-output pressure proxy; missing or ambiguous values
  remain unknown.
- Supported Codex context events now use their documented context response;
  Claude's supported response shape is preserved, with context output only for
  its documented events. Complete Codex and Claude
  hook strings follow local character/byte budgets, with versioned preparation
  and local-emission receipts that store metadata rather than context text.
  Copilot's existing response shape is preserved without a new provider-limit
  claim.

- Documented read-only Codex SDK diagnostics and the experimental App Server
  worker prototype, which remains blocked before inference pending supported
  same-user isolation; Herdr remains the default transport.
- Added standalone strict TOML generation/validation and an opt-in,
  no-thread/no-turn Codex permission-profile shell probe for synthetic paths;
  this is not wired into worker admission and does not prove model-tool
  isolation.
- Added a source-only fake-client Codex worker trial rehearsal and focused
  deterministic tests for pre-turn profile evidence, durable attempt budgets,
  ambiguous outcomes, and simulated controller restart. This does not load the
  SDK, enable worker admission, or establish live model-worker isolation or
  restart behavior.
- Added an explicit-run, source-only Codex no-inference preflight diagnostic
  with a strict child environment, file-only disposable auth home, typed
  pre-turn profile gate, durable two-attempt limit, and sanitized output.
  Missing auth and unknown tool/instruction surfaces halt; no worker or
  inference path is enabled.

### Changed

- Separated provider quota provenance from local task outcomes and yield
  measurements. `agentflow usage yield` now reads its default single-record
  JSONL history correctly while preserving the task-class report.
### Fixed

- Managed Herdr launches now clear inherited Python import and home overrides so
  providers and lifecycle commands use their installed Agentflow package.
- Hook receipts now record configured inactive and unsupported events. Capped or
  failed context releases its session reservation, and memory-use counts update
  only after a complete local stdout write. Receipts retain up to 128 validated
  components and explicitly diagnose any incomplete inventory.
- Oversized receipt rows now leave a coalesced metadata-only storage-availability
  marker instead of leaving the spool empty without a diagnostic; configured
  byte limits remain enforced.
- No-inference preflight diagnostics now distinguish an immediate bounded-call
  exception from an elapsed deadline and emit only a fixed RPC phase, failure
  kind, and allowlisted exception-family category. Unknown types are redacted to
  `unknown`; the underlying SDK failure cause remains unverified without
  runtime evidence.
- The internal preflight child route now validates the opt-in marker and exact
  private synthetic layout before SDK loading; its token is not a same-user
  authentication mechanism.
- Launch budgets now count each reserved attempt once across pending and resolved
  lifecycle records, retain verified history across controller key rotations, and
  include spend proven by exact workflow ancestry.

## [0.0.8] - 2026-10-05

### Added

- Added a narrowly scoped, authenticated `controller resume --acknowledge-no-ready-halt`
  recovery path for a verified no-ready-work checkpoint after a dependency gate
  changes, while keeping other terminal and safety halts closed.
- Added explicit project memory enable/disable commands with strict layered
  validation, dry-run diffs, owner-only atomic writes, and private backups.
- Added targeted Codex and Claude hook merges that preserve custom handlers and
  metadata and retain private exact-handler ownership receipts for later
  upgrades.

### Changed

- Bundled refresh now uses ownership evidence, merges only Agentflow-owned
  Codex handlers, and preserves edited or unknown assets for review.
- Managed tree refresh now refuses symlink entries instead of treating matching
  target bytes as owned content.
- Documented the complete no-ready-halt resume command with its root and
  controller identity arguments.
- History archive mutations serialize across threads and processes and recover
  interrupted Beads imports from a validated private journal.
- Documented the advisory nature of local memory approval metadata and updated
  the project Claude hook example with current provider events.

## [0.0.7] - 2026-10-05

### Fixed

- Start a stopped local Herdr server before provider launch, and fail early
  when the Codex Herdr session integration is missing.
- Surface Codex's first-use directory-trust prompt as a resumable, exact-pane
  `USER_ACTION_REQUIRED` response in serial and parallel controllers rather
  than silently waiting for provider identity or relaunching the task.
- Spell out the machine result enum and acceptance evidence shape in external
  handoffs so a worker does not submit a prose outcome the validator rejects.

## [0.0.6] - 2026-10-04

### Added

- Added bounded parallel root dispatch with an admission-phase gate that keeps
  deadline-draining controllers from claiming fresh work after a crash.
- Added a protected separate-terminal `controller supervise` runner with a
  per-root process lock and authenticated same-lease restart across chat or
  process boundaries.
- Added typed root workspace contracts for authenticated external handoffs:
  Git workspaces pin branch@revision, while Gitless directories bind the exact
  canonical root path without a synthetic Git base.
- Added a bounded pull-request CI smoke against real Beads 1.1.0 while keeping
  the broader integration run on its scheduled and manual triggers.
- Added protected provider-session bindings so controller hooks resolve the
  approved workflow workspace instead of an incidental IDE cwd.
- Added hash-inventoried sterile launch packages for external tasks that opt
  into restricted outbound context.
- Added deterministic generation checks for bundled model and skill resources.

### Changed

- Added exact GPT-6 Sol routes for Codex controller, judgment, and review work,
  and GPT-6 Luna routes for coding, exploration, and editing. Bundled Codex
  profiles now default to GPT-6 while GPT-5.6 Sol/Luna remain accepted for
  existing project configurations.
- Clarified public tagged-source installs and upgrades, the Herdr prerequisite
  for persistent external controller sessions, and GitHub Copilot Chat setup
  where IDE Agent mode and terminal access are available.
- External handoffs now require the leased controller's authenticated Herdr
  result channel; direct external launch fails before provider spawn.
- Native direct handoffs no longer advertise controller-owned result files;
  the conditional prose editor uses this bounded direct-session lane.
- Authenticated results now require matching local lifecycle model evidence
  for the bound provider session; this cooperative evidence is not
  provider-signed proof. Claude launch also rejects hook suppression in known
  project, user, and file-managed settings before spawn.
- Persistent Herdr Copilot launches remain fail-closed when actual-model
  evidence is unavailable; native direct Copilot use remains available.

### Fixed

- Controller deadlines now persist a resumable `incomplete` checkpoint and
  return a nonzero exit instead of reporting success; `--deadline 0` is an
  immediate deadline rather than the one-hour default.
- Handoff preflight and sterile packaging now accept exact, provider-approved
  external skill sources registered through project configuration while still
  rejecting unregistered, retargeted, or package-escaping skill references.
- Provider hooks remain fail-open when the protected workspace-binding
  registry is unreadable or malformed.
- Sterile packaging revalidates the exact approved skill pin before copying
  and verifies the copied package bytes before launch.
- Root preflight resolves relative output boundaries against the approved
  execution root rather than the invoking shell's directory.
- Approved memory recall no longer starves behind draft candidates.

## [0.0.5] - 2026-09-15

### Added

- Added controller-only execution admission with graph-derived launch budgets,
  parallel/depth/retry caps, expensive execution limits, and complete typed
  Beads-root overrides.
- Added dedicated Luna/Sonnet worker profiles for Codex, Claude Code, and
  GitHub Copilot, plus bounded native-context routing guidance.
- Added metadata-only model, effort, lineage, token, and context-pressure audit
  across the provider history formats that expose those fields.
- Added Beads/Herdr lifecycle reconciliation and optional transcript-free
  strategic-compaction and planned-only verification guidance.

### Changed

- Controller rotation is now required at a safe disposition boundary and the
  next authenticated resume advances the context generation without replacing
  the workflow root.
- Codex Terra is an approved selective coding/exploration route; it requires an
  explicit persisted selection. Generic, Auto, and Haiku routes still fail
  closed.
- Legacy schema-v1 project configs remain valid and receive safe runtime
  defaults for the new execution and guidance sections.

## [0.0.4] - 2026-08-12

### Added

- Added an automatic controller classification for Claude-authored
  reader-facing Markdown and deterministic `prose check`, conditional `prose
  prepare`, and preservation-aware `prose verify` commands.
- Added fail-closed `editing` routes at `medium` effort. Codex Luna is the
  default; project or machine configuration can select policy-approved Claude
  Sonnet or Copilot Claude Sonnet for users without OpenAI access, or `null`
  for deterministic-only checks. Passing prose uses no editor; failing prose
  permits one sibling-file edit with domain validation, never an automatic
  overwrite.

## [0.0.3] - 2026-08-11

### Changed

- Added task-aware controller-session budgets, repeated-approach halts, and
  transcript-free `controller rotate` handoff packets.
- Added advisory CodeBurn optimize reconciliation that preserves managed assets
  and distinguishes heuristic savings from Agentflow delivery evidence.
- Added pinned Claude Opus 5 routes for Claude Code and GitHub Copilot. Opus 5
  is selected only when explicitly requested and defaults to `medium` effort;
  managed controller and judgment profiles continue to prefer Opus 4.8.
- Added an agent-readable installation contract so a user can point a
  ChatGPT/Codex or Claude coding agent at the repository and request a safe,
  verified, non-overwriting setup.
- Added a chat-first walkthrough with copy/paste prompts for goal shaping,
  approval, persistent autonomous execution, reconnect-safe resume, read-only
  status, and bounded pull-request delivery without requiring the user to run
  Agentflow CLI commands directly.
- Added Mermaid component, controller-lifecycle, and security trust-boundary
  diagrams to the README and detailed documentation.

## [0.0.2] - 2026-08-03

### Added

- Transactional `agentflow migrate legacy` dry-run, apply, and rollback for
  exact user-level links owned by a recognized private legacy checkout.
- Owner-readable migration manifests, per-entry backups, active-process
  checks, drift-resistant rollback, and synthetic cutover tests that keep
  project, Beads, session, evidence, and Git state outside the write boundary.
- A full-history publication scanner covering every reachable branch/tag blob,
  sensitive historical paths, credential signatures, personal home paths, and
  an optional non-echoing private denylist enforced by the security workflow.
- Explicit skill-local and distribution documentation attributing the adapted
  `to-tickets`, `code-review`, `diagnosing-bugs`, and `wayfinder` skills to Matt
  Pocock's MIT-licensed `mattpocock/skills` project.
- A prominent disclosure that Agentflow is majority AI-generated, dogfoods its
  own multi-agent workflow, and is suitable only for development/testing.

### Security

- Legacy migration replaces only symbolic links with exact recognized targets,
  rejects a replacement executable inside the legacy checkout, and refuses
  rollback if any installed destination drifted.
- Release privacy checks now inspect content removed from the current checkout
  but retained anywhere in Git history.

## [0.0.1] - 2026-08-03

### Added

- Initial public-preview `saintdle-agentflow` distribution for the `agentflow`
  CLI.
- Beads-backed coordination, bounded handoffs, controller state, provider
  preflight, acceptance evidence, review routing, and usage/audit helpers.
- Config-driven skill registration, synchronization, discovery, and health
  checks.
- Project initialization for Git-backed and Gitless working directories.
- Optional Herdr integration and provider adapters for Codex, Claude Code, and
  GitHub Copilot CLI.
- Imported-asset provenance checks and macOS-only fail-closed hardened
  isolation.
- Apache-2.0 licensing, public documentation, community health files, and
  automated validation/package builds.

### Changed

- Direct and Herdr-backed launches enforce an exact approved model route;
  hardened persistent sessions fail closed when confinement cannot be proved.
- Projects can keep machine-local skill and model-policy overrides in an
  ignored `.agentflow/config.local.json` layer.
- Custom skills can be safely removed using Agentflow's managed-link registry
  and report a package digest during health checks.
- Bundled third-party skills carry self-contained provenance and licence
  notices through installation.
- Added a runnable first-workflow tutorial covering approval, dispatch,
  evidence, halt recovery, and completion.
- Release tags fail closed unless the commit is on `main`, all required
  workflows passed for that commit, and no release already exists.
- Public project configuration contains only runtime-enforced model-policy and
  custom-skill fields.
- Bundled installation is digest-aware and supports an explicit, backed-up
  refresh path.
- Hardened-isolation documentation accurately describes its protected-root
  read denylist rather than a global read allowlist.

[Unreleased]: https://github.com/saintdle/agentflow/compare/v0.0.14...HEAD
[0.0.14]: https://github.com/saintdle/agentflow/compare/v0.0.13...v0.0.14
[0.0.13]: https://github.com/saintdle/agentflow/compare/v0.0.12...v0.0.13
[0.0.12]: https://github.com/saintdle/agentflow/compare/v0.0.11...v0.0.12
[0.0.11]: https://github.com/saintdle/agentflow/compare/v0.0.10...v0.0.11
[0.0.10]: https://github.com/saintdle/agentflow/compare/v0.0.9...v0.0.10
[0.0.9]: https://github.com/saintdle/agentflow/compare/v0.0.8...v0.0.9
[0.0.8]: https://github.com/saintdle/agentflow/compare/v0.0.7...v0.0.8
[0.0.7]: https://github.com/saintdle/agentflow/compare/v0.0.6...v0.0.7
[0.0.6]: https://github.com/saintdle/agentflow/compare/v0.0.5...v0.0.6
[0.0.5]: https://github.com/saintdle/agentflow/compare/v0.0.4...v0.0.5
[0.0.4]: https://github.com/saintdle/agentflow/compare/v0.0.3...v0.0.4
[0.0.3]: https://github.com/saintdle/agentflow/compare/v0.0.2...v0.0.3
[0.0.2]: https://github.com/saintdle/agentflow/compare/v0.0.1...v0.0.2
[0.0.1]: https://github.com/saintdle/agentflow/releases/tag/v0.0.1
