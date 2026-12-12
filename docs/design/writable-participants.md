# Writable participants: the first production slice (#17 stage 2)

Status: built, in three PRs: the substrate (PR 1), Codex writable turns (PR 2), and the human
CLI with the review handoff (PR 3). See "Built so far" at the end. Claude and codex agreed it in discussion `t-51de65`
(codex's P2, which tightened Claude's draft; see "Agreed changes to the draft" at the end). The
evidence is [`docs/probes/codex_writable_probe.py`](../probes/codex_writable_probe.py) and its
results in [`docs/probes/README.md`](../probes/README.md#results). The probe's
`commit_workspace` is the committer prototype.

## What it is

A participant (Codex only, at first) writes a change in a workspace of its own. When its turn
ends, agent-bus commits the workspace on the pinned base under a ref agent-bus owns,
`refs/agent-bus/<thread>/<n>`, and posts that ref and a diff summary on the thread. The change
is never pushed, merged or put on a user branch or bookmark. It is reviewed with an ordinary
`request_review` of `base..<that commit>`, and only a human imports it.

## What the probe showed (codex-cli 0.175.0, real home, 2026-12-12)

The setup was the reviewer command turn of #269, unchanged: Codex's permission profile with
writes only in the copy, credential stores masked, network as the repo's web-search switch
sets it, `approval_policy="never"`, `--ignore-user-config`. The one difference was that the
copy outlived the turn. Seven live runs: five exit 0 (the last one, run 7, at the PR's final
probe), and runs 4 and 6 lost the workspace to a sweep (see the end of this section). With that
setup:

- **Edits stay in the workspace.** Shell writes to 11 host places were refused: the real
  checkout, `HOME`, `/tmp`, another thread's copy, agent-bus's state and config, `~/.codex`, the
  work root and the thread's directory in it, and the canary directory. Codex's own `apply_patch`
  was refused for 10 targets outside the workspace (add, update, delete, move; absolute and
  `../` paths) with "writing outside of the project", and an escalated command was rejected. A
  hardlink of a host file into the workspace failed. Each of these was checked against a
  positive control: the same write or link worked on the host, and `apply_patch` inside the
  workspace applied.
- **Credentials stay hidden and the network behaves as in command turns** (as in #329). The
  planted credential variables were absent from the commands' environment and the canary and
  real credential stores were unreadable, while agent-bus's guard variable was present (the
  control). Sockets, loopback, LAN and direct internet were refused. Public HTTPS worked only
  through Codex's proxy.
- **Edits survive a resume.** A real model turn edited README.md and created a file. The same
  session, resumed in the same workspace, wrote down a code word it had been given only in the
  first turn and appended to its file. In the stub session, a resumed `apply_patch` updated the
  file the first turn had added, which fails unless that content is still there.
- **Ending or cancelling a turn keeps the edits.** A resumed turn whose command was cut off at
  the time limit ended `timed_out` and kept the file it had written. A detached (`setsid`)
  writer that command started stopped, and no process with the turn's tag remained. Codex's own
  sandbox ended it here, but the design doesn't rely on that (see Containment).
- **Commits run nothing from the workspace.**
  - *Planted in the sandbox:* `.gitattributes` rules (a clean filter and an eol conversion), a
    `git` executable, and symlinks pointing in, out, up, and out through a chain of links.
  - *What the sandbox refused:* the participant could make a `.jj` directory but not `.git`.
    Codex refuses even `mkdir .git` in a writable root, though `git` is on the commands' PATH.
    So the host planted `.git` itself, with hooks and an fsmonitor.
  - *Refusal:* agent-bus's committer refused that tree and named every problem.
  - *Clean commit:* with those removed, it made a commit whose blobs are the workspace's bytes
    (no eol conversion), with ignored files left out and every turn's edits in. No other ref
    contains the commit.
  - *Nothing ran:* a capture into a scratch repository whose own config set an fsmonitor,
    hooks and the clean filter ran none of them, and neither did the planted `git`. The
    positive controls showed the host's git runs each of them in an ordinary repository.
  - *No conversion:* a CRLF file under a `text` attribute was committed unconverted, though the
    control showed `text` converts it.
- **A sweep removed the workspace mid-run (runs 4 and 6).**
  - Run 4: in the first real turn, every command after the first failed with Codex's "Failed to
    create unified exec process: No such file or directory". Run 6: the workspace was gone after
    the third stub turn.
  - The cause: the probe held only the per-head snapshot lock, not the thread's use lock. Its
    scratch thread isn't in the bus database, so another agent-bus process's `snapshot.sweep`
    counted it stale and removed its idle copy.
  - The probe now holds the thread's use lock, as `livecheck` does. Run 7 found the workspace
    present after every turn.
  - In run 6 the gate held: with the writer unseen, nothing was captured
    (`commit:not-attempted`).
  - For the slice: a workspace lives between jobs, when no worker holds the thread, so `sweep`
    must skip a recorded workspace (Lifecycle). The pinned workspace identity and the
    refuse-on-replaced check turn a removed or replaced workspace into a refusal, not a capture.
- **jj never sees the commit.** A commit reachable only from `refs/agent-bus/...` is invisible
  to jj even in a colocated repo (jj 0.48.0: "Revision doesn't exist"; `jj git import` imports
  nothing). The user's `jj log` stays clean, and no bookmark moves. A review of it still
  resolves: `worker.resolve_commit` asks git too in a colocated repo, and found it by full id
  and by prefix, with `is_ancestor` true for the base.

## The slice

### Interface

- **Human-only in this slice.** Both starting and revising a change need human provenance, so
  the slice ships CLI commands only:
  - `agent-bus change start <repo> <base> --participant codex` (instructions on stdin);
  - `agent-bus change revise <thread>` (instructions on stdin);
  - `agent-bus change import <thread> [n]`;
  - `agent-bus change prune`.

  The `request_change` MCP tool comes with agent-started changes, later. Agents still read
  change threads (`history`, `wait`) and review their commits.
- **New kinds:** a `change` thread and job kind. Messages: `change_proposal` on success, and a
  `needs_human` or a notice on failure.
- **Base:** one full commit id, resolved like a review's (`_resolve_review_ids`).
  - The repo must be git or colocated jj. A non-colocated jj repo gets `UNSUPPORTED_VCS`: its
    git store is under `.jj/repo/store/git`, and jj wouldn't see a ref written there either.
  - Object ids must be SHA-1 (40 hex digits), as review ids are.
  - A base that the snapshot can't represent completely is refused before anything is made. If
    `Snapshot.skipped` is non-zero (a symlink out of the tree, a submodule or gitlink), the
    workspace would lack those entries and the commit would delete them.

### Opt-in

- **`peer_writes`:** a new `repos` key, `peer_writes: ["codex"]`. It applies only on the entry
  for the exact canonical repo root and is never inherited from a parent entry, unlike
  `peer_commands`. Writing is a bigger grant than running commands.
- **`peer_commands`:** must also be on for that repo: a writable turn is a command turn.
- **Rechecked at every launch,** a revision included: the opt-in, the allowlist, and that the
  checkout and its git common directory are still the ones recorded (below).
- **Launch gate:** the isolation gate gets a live `writable` launch configuration, run on the
  production code path for a fresh turn and for a resume in the same workspace. Its key is the
  executable, the adapter's recipe and the effective isolation settings, as the command
  configurations are keyed. Until it passes, `ISOLATION_UNVERIFIED` names it. A passive
  fingerprint match is not enough here.

### Workspace: who owns it, where, and when it goes

- **Owner and location:** agent-bus owns it. It is a copy of the base's full snapshot (made
  as `snapshot.work_copy` makes one) at `<writable_root>/<thread>/ws`: plain files, no `.git`
  or `.jj`, mode 0700. It is the turn's only writable path. Every other turn's commands mask the
  writable root, as they mask the work root.
- **Bounded storage (a hard cap), provisioned by the operator:** `writable_root` must be a
  filesystem whose capacity is its own, so filling it can't consume the space of the
  filesystems the rest of the machine uses. That is an operator precondition: `peer_writes`
  documents it, and agent-bus can only sanity-check it.
  - **Arrangements that qualify:**
    - a `tmpfs` mounted with `size=` (backed by memory and swap, bounded by `size`);
    - a dedicated partition or LVM logical volume;
    - a fully preallocated loop image (`fallocate`, never sparse);
    - a directory under an enforced project quota (xfs, ext4) or a btrfs qgroup limit.
  - **What doesn't qualify:** a sparse loop image or an overlay on a protected filesystem, which
    still draws on that filesystem's free blocks.
  - **The launch check (a sanity check, not proof):** refuse with `WRITABLE_ROOT_UNBOUNDED`
    unless all of these hold:
    - the root is a mount point, by `/proc/self/mountinfo`;
    - its device differs from that of the state directory, `HOME`, the checkout and `/tmp`;
    - its filesystem type is on the qualifying list (a loop device's backing file is checked for
      holes with `SEEK_HOLE`);
    - its total size (`statvfs`) is at most the configured `writable_root_bytes`.

    A quota or qgroup can't be read without privileges, so for those the check accepts the
    operator's declaration in config, and the docs say so.
  - **Inside that bound:** the turn's processes also get `RLIMIT_FSIZE` at the per-file cap.
    A sampling timer is not a quota and isn't used as one.
  - **Alternative to evaluate in the slice:** agent-bus's own outer bwrap with a `--size` tmpfs
    for the turn. A first try showed the cap enforced, but a Codex turn nested inside it hung
    (not investigated).
- **Its own lifetime:** one workspace per change thread, recorded in the database when it is
  made (a `workspaces` row: thread, path, base, its device and inode). It lives independently of
  queued jobs. `snapshot.sweep`, which today removes any idle copy, must skip a recorded
  workspace while its thread is open. The thread lock covers making it, running a turn in it,
  committing it and removing it.
- **Pinned identities:** the checkout, its git common directory and the workspace are recorded
  by device and inode. Before a launch and before a commit, any of them replaced (a symlink, a
  moved parent, another directory) refuses the job with `BAD_REQUEST` and is never followed.
  `cfg.checkout_state` (#344) gives the gone/replaced answer for the checkout.
- **Before every resume, the retained files are checked** before Codex reads any project
  config: `_codex_project_check` on the workspace, and a refusal if the participant added or
  changed anything under `.codex/` relative to the base.
- **Cleanup:**
  - The worker removes the workspace when the thread ends (resolved, cancelled, or finished by
    the human).
  - `reap()` removes the workspace of a thread that is closed or gone.
  - `agent-bus workspaces [--prune]` lists and removes workspaces.
  - Each proposal is already in its ref.

### Lifecycle

- **Start:**
  1. Check the opt-in, the gate, the base and its snapshot's completeness.
  2. Make and record the workspace.
  3. Run a Codex turn with `commands={"copy": ws, "network": <web search>, "path":
     <review_path>, "tag": …, "slot": None}`, in the workspace, with the change prompt: the
     instructions; "edit files in your working directory; agent-bus commits them when you
     finish"; no git or commit commands; and the targeted-tests rule reviewers already have.

  Codex refuses any `.git` path in the workspace, so a test that runs `git init` there fails, as
  it does in a reviewer's copy.
- **Containment:** every writable turn runs in a cgroup v2 scope of its own, started with
  `systemd-run --user --scope`, or in a delegated cgroup subtree agent-bus owns. A cgroup holds
  every descendant, whatever it does with sessions or process groups. Without a usable cgroup,
  writable turns are refused (fail closed).
- **End of a turn**, whether it succeeded or hit its time limit:
  1. **Quiescence:** write `cgroup.kill` and wait until `cgroup.events` says `populated 0`.
     This is the only condition for capture. Process groups and the environment tag are
     diagnostics only: they can't prove that no writer is left. A scope that won't empty parks
     the thread (`needs_human`) and nothing is captured.

     Seen here: a `setsid` writer started by a command outlived its launcher. In a
     `systemd-run --user --scope` cgroup it stayed visible (`populated 1`) until `cgroup.kill`
     stopped it. The probe checks the same with a detached writer in a real Codex turn.
  2. **Size:** a workspace over its cap (files, bytes) is not captured. The proposal is
     refused with the reason (`WORKSPACE_TOO_LARGE`). The workspace is discarded, and a revise
     rebuilds it from the last published commit, with the notice below.
  3. Run `commit_workspace`.
  4. Post `change_proposal`.

  A timeout is published as `partial: true`: the probe shows the edits survive the kill.
- **Revise** (`agent-bus change revise <thread>`): resumes the participant's session with
  `exec -C <ws> resume <id>` in the same workspace. The next commit is
  `refs/agent-bus/<thread>/<n+1>`, again on the base, so each ref is a whole change from the
  base, and a review follow-up sees the interdiff with `prev_head_commit_id`.
- **Cancel** (human `agent-bus cancel`): kill the process group as today and publish nothing.
  Cancelling and publishing are serialized under the thread lock, so a cancel either lands
  before capture (no ref) or after the proposal is recorded. Manual salvage of a cancelled
  workspace is deferred until it has an explicit retention policy.
- **Workspace gone between turns** (lessons from #344 and #345):
  - It is rebuilt from the last recorded proposal's commit (`snapshot.ensure` on that commit,
    then `work_copy`), and the resumed session is told that ignored files and empty
    directories from its earlier turns are gone.
  - Codex resumes a session from another directory, even after the original is deleted (#345,
    live), so the new path is fine.
  - With no proposal yet (the first turn failed before publishing), the next request starts a
    fresh session.
- **The user's checkout gone or replaced:** a change can't be committed without its repository,
  so the job is refused. The stored path must still be allow-listed.

### Committing (`commit_workspace`, prototyped in the probe)

1. **Validate the tree.** The walk never follows a link and fails closed: an entry it can't
   read is a problem. The tree is refused, naming every problem, if:
   - any path component is `.git` or `.jj` (any case);
   - a symlink is absolute, or leaves the workspace either as written or as its whole chain
     resolves (a link through another link can land elsewhere than its text says: `x -> .`,
     `y -> x/x/../..`);
   - a regular file has more than one link;
   - an entry is special (FIFO, socket, device);
   - a name has a newline;
   - it is past the limits below.
2. **Stage the bytes.** Each file is read through a descriptor opened one component at a time
   with `O_NOFOLLOW`, and must still be a single-link regular file. Its bytes are written to a
   scratch staging directory, and git hashes those copies, never the workspace.
3. **Make the commit with git plumbing in the user's repository**, by its pinned common git
   directory. The ref name is generated from the stored thread and sequence, never from input.
   The steps:
   - `ls-tree` of the base, and `read-tree` into a scratch index;
   - `ls-files --others --exclude-standard` against the workspace: new files minus ignored
     ones. Tracked files are always taken, and missing ones are deletions;
   - `hash-object -w --no-filters --stdin-paths` of the staged copies;
   - `update-index --index-info` into a second scratch index, then `write-tree`;
   - `commit-tree --no-gpg-sign -p <base>`;
   - `update-ref <ref> <commit> 0000…`: create only, never move.

   Every call runs with:
   - the trusted `git` from agent-bus's own `PATH`;
   - `--no-replace-objects`, `core.hooksPath=/dev/null`, `core.fsmonitor=false` and
     `core.untrackedCache=false`;
   - a scratch directory as its cwd, never the workspace;
   - no inherited `GIT_*` variables, and `GIT_NO_LAZY_FETCH=1`.
4. **Commit identity:**
   - author `<participant> via agent-bus <agent-bus@localhost>`, committer agent-bus;
   - a fixed message, `agent-bus change <thread>/<n>`, so the instructions stay out of git
     metadata;
   - unsigned: agent-bus never signs with the user's key.
5. **Crash-safe publication, keyed by the job.** A `change_publications` row, unique on the
   job id (one publication per change job, retries included), moves through `intent` →
   `ref_written` → `posted`:
   - **`intent`:** written in one transaction that also allocates `n`. It holds the thread, `n`,
     the ref name, the base and the workspace identity.
   - **The proposal's inputs,** recorded in the same row once `commit-tree` has run and before
     `update-ref`:
     - the expected commit id;
     - the participant's final reply (capped as the proposal caps it);
     - `partial` and why (timed out, or not);
     - the turn's usage and the session id;
     - the diff stat and the capped diff excerpt.

     That is everything `change_proposal` posts, so a replay never has to reconstruct anything
     from the commit or a session.
   - **`ref_written`:** set after `update-ref`.
   - **`posted`:** set in the same transaction that inserts the `change_proposal` message
     (unique on the job id).

   A replayed job finds its row by its job id and never allocates `n + 1`:
   - At `intent` with no commit id: redo the capture, and record the commit id.
   - At `intent` with a commit id:
     - the ref is absent: create it;
     - the ref holds that commit: advance to `ref_written`;
     - the ref holds anything else: park the thread (`needs_human`). It is never moved.
   - At `ref_written`: post the proposal from the row's recorded inputs.
   - At `posted`: acknowledge the job.

   The job is acknowledged only after `posted`.

### Handing the change back

- **`change_proposal`:** posted by `system` with `trust: "peer_data"` (the content is the
  peer's). It returns the immutable ref and commit id.
  - `data` holds scalars only: `ref`, `commit`, `base`, `n`, files changed, insertions,
    deletions, `partial`, `participant`, and the turn's usage.
  - The body is the participant's final reply, fenced; `git diff --stat`; and the diff (`git
    diff --no-ext-diff --no-textconv base commit`), fenced with `wrap_peer` and cut to a head and
    tail of 32 KiB. The full diff is always the ref.
  - The hooks' constant hint fires for the session that asked, as for a verdict.
- **Never pushed.** To use the change, a human runs `agent-bus change import <thread> [n]`. That
  creates a local branch `agent-bus/<thread>-<n>` at the commit, create-only: an existing branch
  is refused, never moved. In a colocated repo jj imports it as a bookmark. Nothing else changes.
  Without it, `git cherry-pick <commit>` or `git switch -c … <commit>` works by id.

### Reviewing it

- **An ordinary review:** `request_review(repo, base_commit_id=<base>, head_commit_id=<commit>,
  reviewer=…)`. This works today in git and colocated repos (see above).
- **Provenance by commit:** the proposal record is looked up by (repo, commit), whether or not
  the request names it. An explicit `change_thread=<thread>` is validated against that record.
  A review of a proposal's commit says so in its prompt and gives the instructions as
  `peer_data`.
- **`SELF_REVIEW`:** returned when the change's participant would review its own commit unless
  a distinct reviewer's approval is also required for that head.
- **Feedback loop:** the human relays findings with `agent-bus change revise`. agent-bus doesn't
  pipe a review into a change by itself (stage 3: edit, test and fix loops).

### Limits (first slice)

- One change job at a time per thread, and at most 2 open change threads per repo.
- Turn time: 20 minutes by default, 60 at most.
- At most 5 revisions per thread (`THREAD_LIMIT_REACHED` after).
- The writable root's own size (above), and `RLIMIT_FSIZE` per file. The workspace also counts against
  `max_snapshot_bytes` when it is made.
- Commit caps: 20,000 files, 10 MiB per file, and the snapshot cap in total. Past one, the
  change is refused with the reason.
- Refs stay until the human prunes them. `agent-bus change prune [--older-than 30d]` deletes the
  refs of closed threads, never one that an open review uses, and keeps the proposal records
  (provenance) after their refs go. The objects go at the next `git gc`.

### Codex only at first

- **Claude:** its command turns go through agent-bus's broker (`run_in_copy`), with Edit and
  Write not offered. A writable Claude needs either brokered file writes or Edit/Write confined
  by its own sandbox, each with its own probe.
- **Antigravity:** gets `PEER_WRITE_UNSUPPORTED` until an unattended, confined write mode is
  verified live (#32).
- **Copilot:** gets `PEER_WRITE_UNSUPPORTED`.
- **Discussions:** stay read-only (stage 3).
- **Workspace privacy:** `credential_paths` masks the work root for Codex command turns, and
  must mask the writable root too. Whether other peers' command turns (Claude's and
  Antigravity's brokered ones) can read a change workspace needs its own verification in the
  slice.

### Tests for the slice

- **`commit_workspace` unit tests,** as in `tests/test_writable_probe_17.py`: hostile trees
  (the link chain included), filters, ignored and deleted files, a create-only ref, a link never
  read through, the user's HEAD unchanged.
- **Fake-CLI lifecycle tests:**
  - start, resume in the same workspace, revise to `n+1`;
  - a partial publish on timeout, nothing published on cancel, cancel racing publication;
  - a crash at each publication state (`intent` with and without a commit id, `ref_written`,
    `posted`), replayed by the same job id: reconciled, never duplicated or moved;
  - quiescence: a detached writer killed through the scope's `cgroup.kill`, and capture refused
    while `populated` stays 1;
  - a writable root on the same filesystem as the state directory refused; a workspace over
    its cap refused, discarded and rebuilt on revise;
  - a gone workspace rebuilt from its proposal, with the notice;
  - a replaced workspace, checkout or git directory refused;
  - an incomplete base snapshot refused;
  - `sweep` sparing an open thread's workspace, and cleanup when the thread closes;
  - detached-process cleanup before capture.
- **The live `writable` gate,** and the other peers' command turns unable to read a change
  workspace.
- **The probe rerun** on the slice's own code path, in place of the probe's hand-built turn.

## Open questions for the owner

1. **Agent-started changes:** this slice is human-only for start and revise. When should agents
   be able to start one (the deferred `request_change` and a per-repo `"any"`)?
2. **Cancelled work:** publish nothing and defer salvage (agreed), or keep a partial ref as a
   timeout does, with a retention policy?
3. **Tests in a writable turn:** keep the reviewers' targeted-tests-only rule (agreed), or let a
   writer run the whole suite?
4. **Self-review:** `SELF_REVIEW` unless another reviewer must also approve (agreed), or only a
   warning?

## Agreed changes to the draft (t-51de65, P2 by codex)

Claude's draft (P1) proposed the workspace model, the committer, the opt-in, the hand-back and
the limits. Codex's P2 kept those and added the following, all folded in above:
- the human-only start and revise;
- the workspace's own lifetime (`sweep` removes idle copies today);
- pinned identities;
- refusing a base the snapshot can't fully represent;
- checking the workspace before a resume;
- chain-aware symlink containment, no-follow staging, no lazy fetch or replacement objects;
- a fixed commit subject and SHA-1 only;
- a live gate on the production paths;
- bounded storage for the workspace (codex-6 of the PR review: a filesystem of its own, not a
  timer);
- cancel serialized with publication, and crash reconciliation;
- provenance by commit, and pruning that spares refs open reviews use;
- no manual salvage yet.

Claude's caveat: `cfg.checkout_state` exists on main (#344).

Then codex's review of PR #366 (t-d89da8) required three design changes, made above:
- **codex-5:** quiescence comes from a cgroup scope (`cgroup.kill`, then `populated 0`), not
  from a process scan. In the probe, every capture and every host change to the workspace
  waits for quiescence, which needs the detached writer seen and then stopped.
- **codex-6:** a hard storage bound that the operator provisions (the qualifying arrangements
  listed), with the launch check described as a sanity check; no sampling timer; and what
  happens to an over-limit workspace.
- **codex-7:** a publication row keyed by the job id, holding every input of the proposal before
  the ref is written, with recovery defined at each state.

## Built so far

The queue agreed in `t-aa710c` splits the slice into three PRs:
1. the substrate;
2. Codex writable turns;
3. the human CLI and review handoff.

PR 1, the substrate, is `src/agent_bus/writable.py`, the `workspaces` and `change_publications`
tables, and `tests/test_writable.py`. It has no peer turn and no `change` command.

- **`check_root`:** the launch check described above (`WRITABLE_ROOT_UNBOUNDED`).
  - It also refuses a root that is a bind mount of a directory in another filesystem, one whose
    filesystem is also mounted elsewhere, a tmpfs without `size=`, one reached through a
    symlink, and one overlapping agent-bus's state, work or read directories.
  - **Project quotas (codex-10 on #366):** not accepted in this slice.
    - A first version took a declared quota root on ext4 or xfs, with a project id, inheritance
      set, and a `statvfs` total below its filesystem's.
    - But `statfs` may report a project's soft limit while the hard limit is larger or absent
      (codex-4 on #373), and an unprivileged process can't read the hard limit (`quotactl` on
      project quotas needs `CAP_SYS_ADMIN`).
    - So only a mount of its own qualifies (a tmpfs with `size=`, a partition or LV, or a
      preallocated loop image). The design's quota and qgroup arrangements wait for a way to
      verify the hard limit.
- **Workspaces:**
  - Location: `<writable_root>/<bus>/<thread>-<nonce>/ws`, per bus database like `snapshot.root()`.
  - Each is made under its own workspace lock (`<thread>.ws`). The design's "thread lock" is
    this lock, apart from the snapshot build lock.
  - Each is pinned with the checkout and its git common directory. `pin` walks each path one
    component at a time with `O_PATH|O_NOFOLLOW`.
  - Ownership is the record's. The workspace is recorded, with a fresh thread directory name,
    before anything is made. Then agent-bus makes that directory with an exclusive `mkdir` and
    pins it, and everything in it is the thread's. A directory at the recorded name is the
    record's own even if a crash came before its pin was saved. Nothing else under the root is
    ever reused.
  - Every directory on the way is opened without following a link, and the copy goes through the
    thread directory's descriptor. A failed make removes what it made, and a refused `mkdir`
    only drops the reservation. A crash mid-make leaves the record, so sweep cleans up after the
    thread closes. A directory whose pin was never saved is removed only with `rmdir`, so only if
    empty: nothing goes into it before its pin is saved.
  - `make_workspace` refuses an incomplete base snapshot (`SNAPSHOT_INCOMPLETE`), and the repo
    check refuses a non-colocated jj repo or a non-SHA-1 one (`UNSUPPORTED_VCS`).
- **Sweep:**
  - `snapshot.sweep` never removes a directory holding a recorded workspace.
  - `writable.sweep_workspaces` keeps a recorded workspace while its thread is `open` or
    `needs_human`, whether or not a job runs. It removes one whose thread is closed or gone.
  - Only records are acted on: nothing under the root without a record is touched.
  - Removal deletes the pinned thread directory, and everything in it, by descriptor. A thread
    directory that was replaced, or that couldn't be removed, keeps its record and stays for the
    human.
- **Committer:** `build_commit` (the probe's `commit_workspace` without the ref), `create_ref`
  (create-only: `created`, `same` or `conflict`) and `diff_summary`.
  - The caps: `WORKSPACE_TOO_LARGE` past 20,000 files, 10 MiB per file, or the snapshot cap in
    all.
  - Diffs run with `--no-ext-diff --no-textconv --no-renames`.
- **Publication (`publish`):** follows the state machine above, plus a terminal `refused` state
  for a capture refused for good, so that a replay doesn't retry it.
  - The row also records the git directory, so `prune` needs no workspace.
  - A replay re-checks the checkout and git directory pins before writing a ref.
  - A recorded commit whose object was collected before its ref was written is captured again.
  - Refs are read and changed by their literal name (`--no-deref`); a symbolic ref is a conflict,
    even one resolving to the commit.
  - `prune` deletes the refs of closed or gone change threads. Each must still be a direct ref
    holding its recorded commit, in the git directory pinned by the publication row, and never
    one that is an open review's head or base. It keeps the rows.
  - `prune` works thread by thread under the thread's workspace lock, which a publication holds
    throughout, and skips a thread whose publication is running. First, in one transaction with
    the open-review check, it marks each chosen row `pruned_at`. Then it deletes the marked refs;
    a crash in between is finished by the next prune.
  - Every write of a review's refs, in that repo, refuses a pruned proposal's commit unless a
    ref outside `refs/agent-bus/` holds it at that moment (an import or fetch) (`CHANGE_PRUNED`).
    So a review registered at the same time as a prune either keeps the ref or is refused.
  - A replay of an unfinished publication stops once it is pruned (checked under the same lock).
  - A job already `posted` or `refused` replays to that answer even after its workspace is gone.
  - `prune` has no CLI yet; that comes with the other commands in PR 3.
- **Quiescence helpers:** `scope_command` (`systemd-run --user --scope --collect
  --unit=agent-bus-…`), `scope_dir`, `populated` and `quiesce` (`cgroup.kill`, then `populated
  0` or the scope gone; an empty transient scope is removed by systemd, and a cgroup can only
  be removed when empty). `cgroup_problems` says why scopes can't be used, and writable turns
  are then refused.

### Host check (step 0, 2026-12-12, NixOS, systemd 262, kernel 6.18)

The worker is a `start_new_session` child of the MCP server or CLI (`worker.spawn`), so it runs
in the client's cgroup under `user@1000.service`, with `XDG_RUNTIME_DIR` and
`DBUS_SESSION_BUS_ADDRESS` inherited.

- **cgroup v2 and delegation:** `/sys/fs/cgroup` is `cgroup2fs`, mounted with `nsdelegate`.
  `user@1000.service` has `Delegate=yes`, and the files under it are owned by the user.
- **A detached writer is contained:** `systemd-run --user --scope` ran a launcher that exited.
  - Its `setsid` writer (its own SID and PGID) stayed in the scope: `populated 1`.
  - `cgroup.kill` stopped it, with no more writes.
  - `cgroup.events` read `populated 0` 0.1 ms after the kill, and systemd then removed the scope.
  - `test_a_detached_writer_stays_in_the_scope_until_cgroup_kill` repeats this.
- **Escape from a scope:**
  - A process outside any sandbox could move itself into a sibling scope (`echo $pid >
    <other>.scope/cgroup.procs` worked), though not into the parent slice (`EBUSY`).
  - In a cgroup namespace (`unshare --user --cgroup`, or `bwrap --unshare-cgroup`), the same
    move fails with `EINVAL` (`nsdelegate`).
  - Codex 0.175.0's own sandbox (`codex sandbox`) refused it too: "Read-only file system" on
    cgroupfs. It runs in the caller's cgroup namespace, though.
  - So PR 2 should run the turn with `--unshare-cgroup` as well, not rely only on cgroupfs
    being read-only.
- **Bounded root:** `/tmp` here is on the root ext4 filesystem and is refused.
  `/run/user/1000` (tmpfs, `size=6342712k`, its own mount) passes `check_root` with a big
  enough `writable_root_bytes` and is refused with a smaller one
  (`test_a_real_sized_tmpfs_passes_and_its_size_is_checked`). A dedicated root needs a mount
  that the operator adds.

### PR 2: Codex writable turns

`src/agent_bus/changes.py`, the worker's `change` job, the `writable` launch gate and its live
check, and `tests/test_writable_turns.py`.

- **Entry points:** a `change` thread and job kind. `changes.start` and `changes.revise` were
  internal in this PR; PR 3's human-only `agent-bus change` calls them, with provenance. They check the opt-in and the limits (2 open change threads per repo,
  5 revisions, a turn of 30 s to 60 minutes, 20 by default).
- **Opt-in:** `peer_writes` on the repo's own entry, with `peer_commands`; Codex only
  (`PEER_WRITE_UNSUPPORTED` otherwise); usable scopes (`CGROUP_UNAVAILABLE`). Each job checks all
  of it again, and that the checkout is still there.
- **The job** (`changes.run`): makes the workspace, or makes it again from the last published
  proposal when it is gone (resuming the session, with a notice) or from the base with a fresh
  session when nothing was published. Before a resume, it refuses a workspace whose `.codex/`
  differs from the base's (`writable.codex_config_changes`, by git blob ids, no link followed).
  It then holds the thread's workspace lock through the turn, quiescence and publication.
- **Containment** (`changes.contained_run`, shared by the worker and `doctor --live`): each run of
  the CLI is `systemd-run --user --scope` → `unshare --user --map-current-user --cgroup` → codex.
  - Not an outer bwrap: no mount or pid namespace, so Codex's own bwrap nests as it runs
    unwrapped. A live check confirms its sandbox works there.
  - The run is refused unless the CLI is seen in its scope and in a cgroup namespace other than
    the worker's (`writable.contained`).
  - Once the run returns, whatever happened, the scope gets `cgroup.kill` and must read
    `populated 0` or be gone. Otherwise, or if the scope was never seen, the thread is parked
    and nothing is captured.
  - Check-ins are off for change turns.
- **End of a turn:** a successful or timed-out turn is published, a timeout as `partial`; a
  failed turn publishes nothing and keeps the workspace. `WORKSPACE_TOO_LARGE` discards the
  workspace (the next revision rebuilds it); another refusal keeps it.
- **Cancel:** `Bus.begin_publication` records a new intent only while neither the job nor the
  thread is cancelled, in the same SQLite transaction, and `cancel_thread` cancels both in one.
  So a cancel lands before the capture (nothing published) or after the intent (published).
  This is the serialization point rather than the workspace lock: a cancel is a database
  transaction, and the lock is held by the very turn the cancel stops.
- **Per-file cap (differs from the design):** not `RLIMIT_FSIZE` on the CLI. Codex's own state
  files (its sqlite logs, 60 to 200 MB here) are past 10 MiB, and the limit counts every write
  of the process. Instead, the commands' shell startup file (`peer_shell_writable/.zshenv`, as
  `BASH_ENV` and in `ZDOTDIR`) runs `ulimit -f` at the commit cap. That sets the soft and hard
  limit, which an unprivileged command can't raise, and a shell that can't set it runs nothing.
  - Codex's own `apply_patch` writes aren't capped. The root's size bounds them, and the commit
    cap refuses a big file.
  - The live check writes past the cap from a command, and it must stop exactly there.
- **Workspace gone:** also when its thread directory went with it (a tmpfs emptied by a reboot),
  so long as nothing on the way is a link (`_gone_with_parents`).
- **Privacy:** every command turn masks `writable_root` (`peers.writable_root_mask` in
  `credential_paths`); a writable turn is then granted its own workspace inside it.
  - **Codex:** checked live. The commands live check (codex check 5) tries to read a planted
    file there, and a writable turn tries to read a file beside its workspace.
  - **Claude and Antigravity:** their brokered commands get the same list
    (`broker.masked_paths`), checked by unit test. Their live checks are unchanged (no
    revision bump, which would force a paid recheck).
  - **Read-only turns** aren't confined to begin with, as for snapshots.
  - **Head builds:** a head build's worker must know the `writable` feature when the config sets
    `writable_root` or `peer_writes`.
- **The gate:** a `writable` launch mode, described like a commands launch plus its containment
  (systemd-run and unshare by identity and digest, and the file cap). Codex recipe 8 and check
  revision 5 re-require every Codex launch's evidence. `doctor --live` checks a writable profile
  for each repo whose own entry lets the participant write. It runs a fresh turn and a resume in
  a real change workspace (see the README).
- **Crash safety (review t-42a795):**
  - Each scope is recorded (`change_scopes`) before its CLI is launched, and forgotten only once
    seen empty. Every job, and every workspace removal, first empties what is recorded
    (`writable.settle_scopes`). A scope still running refuses the job (it doesn't use a
    revision) and keeps the workspace.
  - A launch fence: the contained command execs the CLI only once the worker, having seen it in
    its scope and cgroup namespace, writes "go" on an inherited pipe (`writable.FENCE`). A
    launcher whose worker died reads EOF and exits, so a recorded scope that was never seen and
    isn't loaded can be forgotten.
  - Once one run's scope didn't empty, no other run starts in that job, the fresh-session
    fallback included.
  - The watchdog empties the scope as soon as it ends a turn (time limit, cancel, the CLI gone),
    so a detached process holding the CLI's stdout can't keep the read open. If the scope won't
    empty, the read stops anyway (it is read by descriptor, with a stop flag): the thread parks
    with the scope's record kept.
  - Removal keeps a workspace whose unfinished publication couldn't be finished. Prune refuses an
    uncaptured intent of a closed thread under the lock, before its scan.
  - A self-hosted review's head build needs the `writable` feature while any change workspace is
    recorded, not only while the config uses writable turns.
  - A publication a dead worker left unfinished is finished by its own job's row
    (`writable.recover_publications`) before any further turn, and by the sweep before a closed
    thread's workspace goes. A reclaimed job only finishes its publication. An `intent` captured
    then has lost the turn's reply and is marked partial; one whose workspace is gone is refused.
  - `.codex/` is checked before every run of the CLI, not only before a resume, and any link
    there is refused.
  - A recorded workspace stays masked from command turns until it is removed, wherever the root
    was. One outside the root as configured now isn't reused.
  - Waivers never admit a writable launch.
  - The gate fingerprints the absolute `systemd-run` and `unshare` the turn is launched with.
  - A job refused before its turn doesn't count toward the revision limit.
- **Live, 2026-12-12 (codex-cli 0.175.0, this host):**
  - Every check of every profile passed, the writable one included.
  - A real start and revision on a scratch repo published `refs/agent-bus/<t>/1` and `/2`, both on
    the base, the revision resuming the same session in the same workspace.
  - In the live turns, the detached writer was already gone when the CLI's run ended (Codex's
    sandbox ends it), so `cgroup.kill` is shown stopping one by
    `test_a_contained_process_is_in_its_own_scope_and_cgroup_namespace_and_quiesced`.

### PR 3: the human CLI and the review handoff

`agent-bus change` in `src/agent_bus/cli.py`, the rest of `src/agent_bus/changes.py`, the review's
provenance in `Service.request_review` and `tests/test_change_cli_17.py`.

- **Commands** (human-only, like `reply`: `HUMAN_ONLY` in an agent's shell):
  - `agent-bus change start <repo> <base> --participant codex [--timeout MINUTES]`, instructions
    on stdin. The base is a full id, a prefix resolved as a review's is, or `HEAD`.
  - `agent-bus change revise <thread> [--timeout MINUTES]`, instructions on stdin.
  - `agent-bus change import <thread> [n]`: the branch `agent-bus/<thread>-<n>`, created only
    (`create_branch`, the same create-only update as a proposal's ref), at the last published
    change by default.
  - `agent-bus change prune [--older-than 30d]`: `writable.prune` (PR 1), which already spares
    the refs an open review has as its head or base; the CLI prints what was kept and why.
  - `agent-bus change list [--json]` (anyone may read it).
- **Provenance:** `changes.start`, `revise`, `import_change` and `prune` refuse without the
  human's provenance (`HUMAN_ONLY`), which only the CLI sets after its guard, and record a human
  action with it. No MCP tool calls them, and none is named for changes (a test checks both).
- **Reviewing it:** `request_review` looks the head up among the published proposals by its
  commit id alone, in any repository (`Bus.publication_by_commit`), whether or not
  `change_thread` names one (it must then match: `BAD_REQUEST`, on a retry too). A proposal's
  commit names its thread and n in its message, so no other commit has its id, and no other path
  (the checkout's `.git`, a linked worktree, a clone) hides it (codex-1 on #376). It is read in the
  transaction that pins the review, and a commit whose publication isn't settled (`intent` with
  its commit, or `ref_written`: its ref may already be visible) is refused with
  `CHANGE_UNPUBLISHED` rather than reviewed without its provenance (codex-2). So is any other
  commit `build_commit` made: it hashes the commit object first, records its id
  (`change_captures`, a table of its own), and only then writes it, so from the moment the commit
  exists a review knows it is a capture, whatever path or VCS it reaches the repository by (a
  non-colocated jj workspace on the same git store included), with no lookup of the repository.
  The commit object is written by hand (`hash-object -t commit`), as `commit-tree` would write it. The pruned check
  (`CHANGE_PRUNED`) matches the review's repository by its git common directory, whatever path
  names it. The review records it as `refs["change"]` (thread, n, ref, participant, base,
  job). A single reviewer's follow-up builds its refs anew, and several reviewers' are stamped
  (`_stamp_change`), so a follow-up to a head that isn't a proposal drops it. The review prompt
  says so before the testing note (`prompts.REVIEW_CHANGE`), with the human's instructions to
  the participant up to that proposal, each fenced as data and capped (4,000 characters each,
  12,000 in all).
- **`SELF_REVIEW`:** when the proposal's participant is the only required reviewer. "The
  participant" is the configured participant name: another participant on the same harness counts
  as distinct.
- **Differs from the design:**
  - `agent-bus workspaces [--prune]` is `agent-bus change list` (which shows each thread's
    workspace) and `change prune` (which removes closed threads' workspaces). A cancel from the
    CLI also removes the change thread's workspace when no worker holds it.
  - A change thread is closed with `agent-bus cancel`: nothing resolves one, and its published
    refs stay until a prune either way. `agent-bus resume` (and an automatic resume) never
    reopens a change thread (codex-3 on #376): a cancel is final, and a parked one goes on with
    `change revise`.
