# Changelog

## [0.6.0](https://github.com/fantashley/agent-bus/compare/v0.5.0...v0.6.0) (2026-12-04)


### Features

* let review and discussion peers read other allow-listed repos ([#268](https://github.com/fantashley/agent-bus/issues/268)) ([721610f](https://github.com/fantashley/agent-bus/commit/721610f9be0275f8123acfe43d4aa9d1e041cc0a))
* **pr:** review a finished PR again, and skip replies to deleted comments ([#281](https://github.com/fantashley/agent-bus/issues/281)) ([fa9c945](https://github.com/fantashley/agent-bus/commit/fa9c9453c8405ff0dfdf6f6361b80304f6a833c7))
* **pr:** surface the push watcher's drafts, restart it lazily, and pr review --watch ([#282](https://github.com/fantashley/agent-bus/issues/282)) ([f0a6422](https://github.com/fantashley/agent-bus/commit/f0a6422355274eced0df10020564a342f1968ea6))
* **review:** let Codex reviewers run commands in a disposable writable copy ([#269](https://github.com/fantashley/agent-bus/issues/269)) ([7c2cdbb](https://github.com/fantashley/agent-bus/commit/7c2cdbbe5ccc1bead7634627d31c50793924f036))
* **review:** rank other-file outlines by the files the thread names, and outline constant-heavy files ([#284](https://github.com/fantashley/agent-bus/issues/284)) ([1edde3e](https://github.com/fantashley/agent-bus/commit/1edde3e82c0866e0ab7a768988091dea51ef0834))
* **usages:** outline the long unchanged files a change calls into ([#280](https://github.com/fantashley/agent-bus/issues/280)) ([26067f3](https://github.com/fantashley/agent-bus/commit/26067f33bbc4113a588167031e318f294bbd25d7))


### Bug Fixes

* **antigravity:** check agy's MCP servers under $HOME, not AGY_CONFIG_DIR ([#287](https://github.com/fantashley/agent-bus/issues/287)) ([5dca798](https://github.com/fantashley/agent-bus/commit/5dca7987961b4272f9300fe7e2671bf72186060d))
* **antigravity:** count an Agent Plugins plugin's mcp.json servers, and record the [#54](https://github.com/fantashley/agent-bus/issues/54) tool audit ([#285](https://github.com/fantashley/agent-bus/issues/285)) ([d943b25](https://github.com/fantashley/agent-bus/commit/d943b25d0aa6f7a615d8f622a428e6052f80f479))
* clear a batch of review, discussion and doctor papercuts ([#272](https://github.com/fantashley/agent-bus/issues/272)) ([0a7fefd](https://github.com/fantashley/agent-bus/commit/0a7fefd5b6ae62404835ab142b7fe6e8e19a952c))
* **pr:** fail closed on unreadable ancestry; audit adopts and watch updates first ([#264](https://github.com/fantashley/agent-bus/issues/264)) ([02889fe](https://github.com/fantashley/agent-bus/commit/02889fea6c063049a0ba4a666f0b7760b08252dc))
* **review:** clear a third batch of review papercuts ([#283](https://github.com/fantashley/agent-bus/issues/283)) ([c17f4df](https://github.com/fantashley/agent-bus/commit/c17f4dff52efc685a275afea5228b6e190e2e79f))
* **review:** mask credential files with glob characters for codex by escaping them ([#278](https://github.com/fantashley/agent-bus/issues/278)) ([cd5cb15](https://github.com/fantashley/agent-bus/commit/cd5cb15d3b9441b6d92ba14655ac2415a7d64715))
* **review:** mask keyrings, cargo credentials and env-named startup files from peer commands ([#276](https://github.com/fantashley/agent-bus/issues/276)) ([a3677e5](https://github.com/fantashley/agent-bus/commit/a3677e589806b2d61e53163e197c82eeed866e88))
* **review:** show each author note once in follow-up prompts ([#288](https://github.com/fantashley/agent-bus/issues/288)) ([22e941d](https://github.com/fantashley/agent-bus/commit/22e941dcdd3fb42f276888b309a423e94af62ac4))
* **review:** show each open finding once in follow-ups, and let a later request amend evidence ([#279](https://github.com/fantashley/agent-bus/issues/279)) ([8dec46e](https://github.com/fantashley/agent-bus/commit/8dec46eaf88c6e174af5d1b3cb3c546b1baa3fc5))
* **review:** tell resumed same-head turns that run commands where their copy is ([#274](https://github.com/fantashley/agent-bus/issues/274)) ([ab3d546](https://github.com/fantashley/agent-bus/commit/ab3d54617e06ccf63ca0aa0a585b0b9b72021a30))
* **usages:** drop path and word noise from the names searched, and search class attributes ([#275](https://github.com/fantashley/agent-bus/issues/275)) ([1ea0fdb](https://github.com/fantashley/agent-bus/commit/1ea0fdbd865fe5bbeda56fa1c2d2dea2c2238139))


### Performance Improvements

* **nix:** run the build's tests in parallel and build only from the files it reads ([#271](https://github.com/fantashley/agent-bus/issues/271)) ([13527f7](https://github.com/fantashley/agent-bus/commit/13527f7d65661ee86be00caad85797fc4b778ce4))

## [0.5.0](https://github.com/fantashley/agent-bus/compare/v0.4.1...v0.5.0) (2026-12-02)


### Features

* **debrief:** let agents run agent-bus debrief, as pr:agent ([#262](https://github.com/fantashley/agent-bus/issues/262)) ([0c54491](https://github.com/fantashley/agent-bus/commit/0c54491fb32aca48f44643b1d65c68e20d3f8db2))
* **pr:** let agents run the agent-bus pr flow, as pr:agent ([#259](https://github.com/fantashley/agent-bus/issues/259)) ([fe152c5](https://github.com/fantashley/agent-bus/commit/fe152c5034dfaf4c166d7f8d4f4c9edbb92a6cac))


### Bug Fixes

* word the snapshot working-directory note per reviewer, and say when it moved ([#257](https://github.com/fantashley/agent-bus/issues/257)) ([24c002e](https://github.com/fantashley/agent-bus/commit/24c002ec34bc06bffc2137ff4d63a59224a283d4))

## [0.4.1](https://github.com/fantashley/agent-bus/compare/v0.4.0...v0.4.1) (2026-12-02)


### Bug Fixes

* **nix:** let the test suite pass in darwin builds ([#255](https://github.com/fantashley/agent-bus/issues/255)) ([89e18df](https://github.com/fantashley/agent-bus/commit/89e18df863b1e8a3a2b948afbea8dd693fa8efe0))

## [0.4.0](https://github.com/fantashley/agent-bus/compare/v0.3.0...v0.4.0) (2026-11-30)


### Features

* agent-bus pr CLI for reviewing GitHub pull requests ([#151](https://github.com/fantashley/agent-bus/issues/151) stage 1) ([#215](https://github.com/fantashley/agent-bus/issues/215)) ([e72d248](https://github.com/fantashley/agent-bus/commit/e72d24822f6aded0b305ad0713c7e8971c5aa092))
* agent-bus-pr-review skill drives the agent-bus pr CLI; retire pr_review.py ([#151](https://github.com/fantashley/agent-bus/issues/151) stage 4) ([#226](https://github.com/fantashley/agent-bus/issues/226)) ([37d9b00](https://github.com/fantashley/agent-bus/commit/37d9b0063c0bcf01f23955bd5c2a20f4604c237e))
* **discussions:** one vote-only reconcile turn when the last round's agreement is split ([#238](https://github.com/fantashley/agent-bus/issues/238)) ([ffb71d0](https://github.com/fantashley/agent-bus/commit/ffb71d069087297978ed7817237994e717cb01b5))
* follow-up prompts lead with each open finding's full text, say earlier copies are gone, and search deleted calls ([#207](https://github.com/fantashley/agent-bus/issues/207)) ([57af737](https://github.com/fantashley/agent-bus/commit/57af73743dbb01d380016ab8e4b5f9fa1e5c1398))
* follower view in wait for reviews someone else requested ([#230](https://github.com/fantashley/agent-bus/issues/230)) ([9408f60](https://github.com/fantashley/agent-bus/commit/9408f602ae111ee87f816838dc70df5ebde4d24b))
* lead resumed follow-ups with the open finding ids, and stop repeating context ([#222](https://github.com/fantashley/agent-bus/issues/222)) ([108fb6a](https://github.com/fantashley/agent-bus/commit/108fb6ab17bcbf47ea44f9b5297e141fd349939c))
* let a review's initiator retry a pass that gave no verdict once ([#182](https://github.com/fantashley/agent-bus/issues/182)) ([8b2908c](https://github.com/fantashley/agent-bus/commit/8b2908ca833317dfaa7bc007af146d4f531c1036))
* lighter confirmation passes and review prompt polish ([#160](https://github.com/fantashley/agent-bus/issues/160)) ([c3e1753](https://github.com/fantashley/agent-bus/commit/c3e17534e280806534beca67a3575b77f921eb42))
* list where the functions changed lines call are defined, line numbers in a name's tail ([#195](https://github.com/fantashley/agent-bus/issues/195)) ([73fa5b9](https://github.com/fantashley/agent-bus/commit/73fa5b9d54d879d67c337194c1e7669d4fbfc7b5))
* move MCP servers onto the installed build without a client reload ([#162](https://github.com/fantashley/agent-bus/issues/162)) ([fb41029](https://github.com/fantashley/agent-bus/commit/fb41029d20f2f7d598c4fa7223ba3af8efd0b109))
* opt-in push watching for agent-bus pr reviews ([#151](https://github.com/fantashley/agent-bus/issues/151) stage 3) ([#223](https://github.com/fantashley/agent-bus/issues/223)) ([53ad83c](https://github.com/fantashley/agent-bus/commit/53ad83c84919a5cb00087cf8c8326b4137b5894c))
* opt-in review prompts from the head under review ([#178](https://github.com/fantashley/agent-bus/issues/178)) ([b8491cc](https://github.com/fantashley/agent-bus/commit/b8491cc8134c0578c00cf97abc0d3ba9fdd88ab1))
* outline long changed files, usages for discussions, shorter follow-ups ([#211](https://github.com/fantashley/agent-bus/issues/211)) ([46c63b5](https://github.com/fantashley/agent-bus/commit/46c63b5fc7c5d49945983aceb0ae61d5325f6844))
* passive agent-bus doctor (issue [#32](https://github.com/fantashley/agent-bus/issues/32) stage 2A) ([#214](https://github.com/fantashley/agent-bus/issues/214)) ([40d7a1b](https://github.com/fantashley/agent-bus/commit/40d7a1b614fb10753bd76987cfa3aa1629d8b9d7))
* peer prompts list a discussion's files, place left-out usage names and label notes by head ([#189](https://github.com/fantashley/agent-bus/issues/189)) ([5809a87](https://github.com/fantashley/agent-bus/commit/5809a87b1306e47faa3a1f7852272bb2bde3c29f))
* **pr-review:** GitHub-ready review-only findings, one comment per shared line ([#170](https://github.com/fantashley/agent-bus/issues/170)) ([36b6d6e](https://github.com/fantashley/agent-bus/commit/36b6d6ea97796f331cafd12d1c023a8aa1170020))
* **review:** one entry per open finding in follow-ups, with head lines and the withdrawn rule ([#246](https://github.com/fantashley/agent-bus/issues/246)) ([d8c751a](https://github.com/fantashley/agent-bus/commit/d8c751a2cb256576653657ea88248c10776a4042))
* **review:** run codex and antigravity reviews in the pinned snapshot ([#251](https://github.com/fantashley/agent-bus/issues/251)) ([82909ca](https://github.com/fantashley/agent-bus/commit/82909ca0a3ac789278af1b7dcde4730964dcdd3d))
* run an opted-in review job from the head's own build ([#184](https://github.com/fantashley/agent-bus/issues/184)) ([8ae87e3](https://github.com/fantashley/agent-bus/commit/8ae87e37c6b4425a83692f84c3b8da7e863eadd9))
* say which build will run a self-hosted review, and show the head's nix build ([#197](https://github.com/fantashley/agent-bus/issues/197)) ([99ab2f1](https://github.com/fantashley/agent-bus/commit/99ab2f10988bc135f28899ab6e166618d6319c26))
* send only outline changes on resumed follow-ups ([#213](https://github.com/fantashley/agent-bus/issues/213)) ([380659c](https://github.com/fantashley/agent-bus/commit/380659cb884f32cf039c7df42d4796531f27451d))
* sharper usage search and summarized data files in reviewers' diffs ([#173](https://github.com/fantashley/agent-bus/issues/173)) ([c19dacc](https://github.com/fantashley/agent-bus/commit/c19daccf2098b290aeff93cbc0d60df564ada4c9))
* the follow-up budget counts only follow-ups that draw new blockers ([#158](https://github.com/fantashley/agent-bus/issues/158)) ([468d44f](https://github.com/fantashley/agent-bus/commit/468d44f32c36edc4b3c8648811a344713f4ad980))
* turn purposes, failed tool calls and a per-pass usage view ([#172](https://github.com/fantashley/agent-bus/issues/172)) ([8730f08](https://github.com/fantashley/agent-bus/commit/8730f08c643454ed749ff7d8924a0ba4c39df21c))
* **usages:** line ranges for listed definitions, mentioned and read names looked up ([#231](https://github.com/fantashley/agent-bus/issues/231)) ([14112ae](https://github.com/fantashley/agent-bus/commit/14112ae3d908455440f8e99000213f3047887ccd))
* **usages:** say which function each usage hit sits in, with its lines ([#233](https://github.com/fantashley/agent-bus/issues/233)) ([cf10020](https://github.com/fantashley/agent-bus/commit/cf1002081e9d3dd0a6305cc1218f380bff2d91b3))
* verdict format v4 with updates on still-blocking entries and a second location ([#218](https://github.com/fantashley/agent-bus/issues/218)) ([2beb460](https://github.com/fantashley/agent-bus/commit/2beb4607c7b4961c0839989b5316cf716c374c4e))


### Bug Fixes

* build only the head's out output and attribute worker posts to their job ([#187](https://github.com/fantashley/agent-bus/issues/187)) ([2c97ace](https://github.com/fantashley/agent-bus/commit/2c97ace0b5bf7c156e0e434220520bff3567a829))
* cap the dead-worker retry of a several-reviewer review's first request ([#203](https://github.com/fantashley/agent-bus/issues/203)) ([dd62e31](https://github.com/fantashley/agent-bus/commit/dd62e31c6ac7afcf0cba05c48ca89223512a7788))
* check the previous head before self-hosted setup, pair head builds per attempt, match missing-commit parks exactly ([#205](https://github.com/fantashley/agent-bus/issues/205)) ([f00707a](https://github.com/fantashley/agent-bus/commit/f00707a7015178f2d1aa8210a0fdfeabae74e4e9))
* count a later reviewer's first-pass blockers and check a follow-up's previous head before the snapshot ([#200](https://github.com/fantashley/agent-bus/issues/200)) ([cd58609](https://github.com/fantashley/agent-bus/commit/cd58609501e621add9cf618638566d3563640ebc))
* **discussions:** reconcile-turn follow-ups from [#238](https://github.com/fantashley/agent-bus/issues/238) ([#244](https://github.com/fantashley/agent-bus/issues/244)) ([cd241ec](https://github.com/fantashley/agent-bus/commit/cd241ecc8c1ebb5862e6c0b62d74e6ab24c5bf80))
* **headbuild:** match fallback reasons by prefix, compare a base's SCHEMA as SQL ([#245](https://github.com/fantashley/agent-bus/issues/245)) ([c50d1e4](https://github.com/fantashley/agent-bus/commit/c50d1e42f08de014f1683f090b7ed89b689b0cdb))
* keep a review's snapshot while its job runs; clearer run-long and follow-up prompts ([#165](https://github.com/fantashley/agent-bus/issues/165)) ([e75c87d](https://github.com/fantashley/agent-bus/commit/e75c87d1da11afa5891564017b9e20cf00598e8e))
* keep agy prompt parts under read_file's line cap; review polish from [#154](https://github.com/fantashley/agent-bus/issues/154) ([#155](https://github.com/fantashley/agent-bus/issues/155)) ([702075a](https://github.com/fantashley/agent-bus/commit/702075a99cd91a488a2d1c35172e513ebf7276d0))
* keep held snapshots, scope the shim failure cache, [#161](https://github.com/fantashley/agent-bus/issues/161) leftovers ([#169](https://github.com/fantashley/agent-bus/issues/169)) ([df80960](https://github.com/fantashley/agent-bus/commit/df80960192ceb497604a0ad07d95a127347cd15d))
* let a head that only adds tables keep its own build, and say when the base's schema is the difference ([#220](https://github.com/fantashley/agent-bus/issues/220)) ([c428bd0](https://github.com/fantashley/agent-bus/commit/c428bd0e5f17bb3923a0d6c051d32c346fb6eb50))
* move Claude Code's MCP session onto a new build (MCP 2026-07-28) ([#167](https://github.com/fantashley/agent-bus/issues/167)) ([497f2bd](https://github.com/fantashley/agent-bus/commit/497f2bd1ec232f91008edd87f426dd591b5e8ee9))
* name the guard in base-difference fallbacks; one-line --ai-label ([#242](https://github.com/fantashley/agent-bus/issues/242)) ([583a9eb](https://github.com/fantashley/agent-bus/commit/583a9eb8fa672f5c3de63a3cf086fa6d2634b0a3))
* place changed Python definitions with ast and ignore prose in the usage search ([#176](https://github.com/fantashley/agent-bus/issues/176)) ([7535196](https://github.com/fantashley/agent-bus/commit/75351969d1fbb6da809f0acedf863544feaa669f))
* **review:** split notes that name a fence inline; short fences in follow-up entries ([#248](https://github.com/fantashley/agent-bus/issues/248)) ([aec1768](https://github.com/fantashley/agent-bus/commit/aec1768151c91850d9fb253398158ac23231ba1b))
* settled body entries lead with their status; name the guard in head-build fallbacks ([#240](https://github.com/fantashley/agent-bus/issues/240)) ([441fd6e](https://github.com/fantashley/agent-bus/commit/441fd6e805a0fb98a71e071c46427311420736af))
* show every event kind in tail, check pinned commits before the snapshot ([#180](https://github.com/fantashley/agent-bus/issues/180)) ([a6456f6](https://github.com/fantashley/agent-bus/commit/a6456f6a538d49c604eee9da2cdb6f2d0754f6ef))
* size agy prompt parts as read_file counts them, line numbers included ([#229](https://github.com/fantashley/agent-bus/issues/229)) ([d8172f7](https://github.com/fantashley/agent-bus/commit/d8172f7e335c0c18198d0c3a3c4409ab90957e96))
* small leftovers from the PR bridge, head guard, follow-up prompt and agy preamble ([#235](https://github.com/fantashley/agent-bus/issues/235)) ([22a71f0](https://github.com/fantashley/agent-bus/commit/22a71f0af74eb354d9065de72f2ac503beb1c0a7))
* usage search polish: busiest-file samples, skip keywords, distinguishable escapes ([#192](https://github.com/fantashley/agent-bus/issues/192)) ([195411b](https://github.com/fantashley/agent-bus/commit/195411bf1798cbf2e423c0c56e6d0b2be10a7988))
* wait returns at once when nothing can arrive; [#206](https://github.com/fantashley/agent-bus/issues/206) leftovers ([#209](https://github.com/fantashley/agent-bus/issues/209)) ([fd43b92](https://github.com/fantashley/agent-bus/commit/fd43b9209b0a397cd94f73beea38d0597bb3b79f))

## [0.3.0](https://github.com/fantashley/agent-bus/compare/v0.2.1...v0.3.0) (2026-11-25)

### Behaviour changes

Check these when upgrading from 0.2.x:

1. **Some checkouts are refused.** A peer turn fails, rather than running, when the checkout's own config could act outside a read-only turn: for Antigravity, the workspace's own hooks, MCP servers or plugins (a non-empty `plugins.json`); for Codex, a `.codex/config.toml` that sets `sqlite_home`, `log_dir` or the `js_repl` node path or modules; for Copilot CLI, repository hooks (unless `disableAllHooks` is set in `.github/copilot/settings.json` or `settings.local.json`) or a non-empty `.github/lsp.json`. Switch them off in the checkout, or review it some other way.
2. **Codex peer turns run no hooks, rules or plugins**, your own included (`--ignore-rules`, and the `hooks` and `plugins` features off).
3. **A single-reviewer review stays `open` after `request_changes`**, waiting for your fix or pushback, as multi-reviewer reviews already did (until the follow-up limit, when it goes to `needs_human`). It used to resolve.
4. **`docs/AGENTS-section.md` is gone**: the `agent-bus` skill and the MCP server's instructions replace it. If you pasted that section into `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`, `~/.gemini/GEMINI.md` or similar, delete it after upgrading.
5. **Claude Code peers run with `--permission-mode dontAsk`**, which denies any tool call that isn't allowed instead of prompting.
6. **Antigravity peers no longer pass `--mode plan`**; they keep `--sandbox` and a read-only custom agent.
7. **Review-only reviews** (`review_only=true`) follow someone else's change across their pushes with no follow-up limit (a usage limit can still pause them), and the new `agent-bus-pr-review` skill relays them as a draft GitHub review that you approve before anything is posted.
8. **Provenance and evidence.** Every human action records where it came from, and `history` flags a suspicious one with `!!` lines (posted from an agent's shell, with `AGENT_BUS_ALLOW_HUMAN=1`, or without a terminal). `start_discussion` and `request_review` take `evidence`: read-only facts every peer gets in full.


### Features

* add GitHub Copilot CLI as a harness ([#96](https://github.com/fantashley/agent-bus/issues/96)) ([8b3e028](https://github.com/fantashley/agent-bus/commit/8b3e0289dd46a0b06998fdfe050e393f71e722ba))
* debrief a finished thread's peers in their own resumed sessions ([#97](https://github.com/fantashley/agent-bus/issues/97)) ([adae6ae](https://github.com/fantashley/agent-bus/commit/adae6ae38434efaebe77c68059f2a35c8ecfe2e1))
* finish_review, review-only reviews, debrief after cancel, pre-existing findings ([#149](https://github.com/fantashley/agent-bus/issues/149)) ([1dba65f](https://github.com/fantashley/agent-bus/commit/1dba65f6f0ad7c455274d6fec47f6b676f35b60d))
* human-facing CLI help, threads triage and a guard on human-only commands ([#109](https://github.com/fantashley/agent-bus/issues/109)) ([acab501](https://github.com/fantashley/agent-bus/commit/acab501f8c56f743b939d0073132fc5dd1511c5f))
* let headless peers search the web ([#55](https://github.com/fantashley/agent-bus/issues/55)) ([9a17394](https://github.com/fantashley/agent-bus/commit/9a17394786f129e295d5de33a30da2eabcad6322))
* let reviewers read files exactly as of the pinned head from a read-only snapshot ([#116](https://github.com/fantashley/agent-bus/issues/116)) ([335daaa](https://github.com/fantashley/agent-bus/commit/335daaa7218b8a199aa8d167cde4199886e057e1))
* per-participant codex_home for Codex usage readings ([#78](https://github.com/fantashley/agent-bus/issues/78)) ([44838a9](https://github.com/fantashley/agent-bus/commit/44838a98d1ceef776881770dc5b42d6dc943b0e6))
* per-repo peer web search switch and headless tool hardening ([#77](https://github.com/fantashley/agent-bus/issues/77)) ([2f3e35b](https://github.com/fantashley/agent-bus/commit/2f3e35bf9522e43721f2b74897f9be51da003fa4))
* PR review bridge skill (agent-bus-pr-review); review-only reviews have no follow-up limit ([#150](https://github.com/fantashley/agent-bus/issues/150)) ([393b71b](https://github.com/fantashley/agent-bus/commit/393b71b70a2977e973ebd9b2b2c529b648395449))
* record provenance with every human action and flag suspicious ones ([#131](https://github.com/fantashley/agent-bus/issues/131)) ([742b029](https://github.com/fantashley/agent-bus/commit/742b0296be7c1856db4d9e8d399fada76200d978))
* record token usage per turn and add agent-bus usage ([#61](https://github.com/fantashley/agent-bus/issues/61)) ([38ce49a](https://github.com/fantashley/agent-bus/commit/38ce49a0737fba3fefb92244019890ba5fc25ee6))
* resume threads parked by a usage limit once it resets ([#63](https://github.com/fantashley/agent-bus/issues/63)) ([8fdfe77](https://github.com/fantashley/agent-bus/commit/8fdfe775a0ce5b4d8976ce7e5f577a17ca06a980))
* review convergence with blocking severity, follow-up budget and same-head pushback ([#86](https://github.com/fantashley/agent-bus/issues/86)) ([73b4bdf](https://github.com/fantashley/agent-bus/commit/73b4bdfaccb33675f14e34a00be4b4fd6f971ce3))
* reviewer follow-ups settle findings by stable id, caveats on agree votes, long answers in a body block ([#127](https://github.com/fantashley/agent-bus/issues/127)) ([7b2679d](https://github.com/fantashley/agent-bus/commit/7b2679dca2f784b00e93a87b5fb6aad05649155c))
* reviewer friction: usage ranking, first-pass nudge, range-diff on rebases ([#142](https://github.com/fantashley/agent-bus/issues/142)) ([bbf137c](https://github.com/fantashley/agent-bus/commit/bbf137c5fa28ab693b1e92b625e497e4eda3f55e))
* run Claude Code peers on Amazon Bedrock ([#83](https://github.com/fantashley/agent-bus/issues/83)) ([9009621](https://github.com/fantashley/agent-bus/commit/9009621d8c009e938caef0b7b86be5a0b84e2344))
* run one reviewer per round and require all reviewer approvals ([#57](https://github.com/fantashley/agent-bus/issues/57)) ([7e989f3](https://github.com/fantashley/agent-bus/commit/7e989f3b903bf83b1d8811701611cd34dd719d67))
* search for Antigravity reviewers, numbered pinned reads and review state in every wait ([#121](https://github.com/fantashley/agent-bus/issues/121)) ([4b9689b](https://github.com/fantashley/agent-bus/commit/4b9689b679a3b2554519263656e2dcc44ce6466f))
* send a rebase-aware interdiff when a reviewed change was rebased ([#80](https://github.com/fantashley/agent-bus/issues/80)) ([dfdf283](https://github.com/fantashley/agent-bus/commit/dfdf2833766d63b5440500ef1bd68a6611f8201a))
* separate named participants from CLI harnesses ([#65](https://github.com/fantashley/agent-bus/issues/65)) ([9f912cb](https://github.com/fantashley/agent-bus/commit/9f912cb278fdca0fbfd4819e4c0f7fb906f8d2cf))
* shared read-only evidence on start_discussion and request_review ([#137](https://github.com/fantashley/agent-bus/issues/137)) ([1af775b](https://github.com/fantashley/agent-bus/commit/1af775b4b31afc39473853afc236f81217e37c86))
* ship the agent-bus skill with the build and keep MCP instructions as the core ([#115](https://github.com/fantashley/agent-bus/issues/115)) ([7399400](https://github.com/fantashley/agent-bus/commit/73994009d38ab3a8872d036b25a1f6440207f517))
* usage search keeps specific names, tail --events-only, follow-up verdict examples ([#133](https://github.com/fantashley/agent-bus/issues/133)) ([b5f0911](https://github.com/fantashley/agent-bus/commit/b5f0911b3b8541a1739e6a8696095ce64ff6b8bf))
* wait reports peer progress, skips routine notices and shares concurrent calls ([#88](https://github.com/fantashley/agent-bus/issues/88)) ([0045f6f](https://github.com/fantashley/agent-bus/commit/0045f6f1266475f6b3efd878786f1f7a67c8fec0))
* warn when an agent is close to its usage limit ([#62](https://github.com/fantashley/agent-bus/issues/62)) ([9172d04](https://github.com/fantashley/agent-bus/commit/9172d044660bb0447cd32913a9317e4de5076348))


### Bug Fixes

* adapter abort edges, codex plugins off, keep the session when the fresh retry never launched ([#130](https://github.com/fantashley/agent-bus/issues/130)) ([267e132](https://github.com/fantashley/agent-bus/commit/267e1322a7208b48289146b11314e004771426ae))
* check review commits up front in request_review ([#103](https://github.com/fantashley/agent-bus/issues/103)) ([908ce40](https://github.com/fantashley/agent-bus/commit/908ce400b59cfbc050857726df8dd5582079c27a))
* check the repo allowlist in the worker for every job kind ([#125](https://github.com/fantashley/agent-bus/issues/125)) ([ac9edb5](https://github.com/fantashley/agent-bus/commit/ac9edb5158ef710d9cb485223a7ab5d37c8b0434))
* clearer review and discussion prompts for headless peers ([#102](https://github.com/fantashley/agent-bus/issues/102)) ([0d7bf32](https://github.com/fantashley/agent-bus/commit/0d7bf32e7f55f46bd58338330c42dac1fd7337a9))
* Copilot adapter and Upgrading follow-ups ([#119](https://github.com/fantashley/agent-bus/issues/119)) ([658926e](https://github.com/fantashley/agent-bus/commit/658926eb72848dcfb703f4602859b313dc947109))
* discussion votes without a body, no repeated goal, enforced deadlines ([#105](https://github.com/fantashley/agent-bus/issues/105)) ([f2f9974](https://github.com/fantashley/agent-bus/commit/f2f99746822a00579993d8e91086fcda63874601))
* give shell reviewers read-only jj commands in jj repos ([#104](https://github.com/fantashley/agent-bus/issues/104)) ([faba6f1](https://github.com/fantashley/agent-bus/commit/faba6f1f606b83d1a6988b3a8b5214b566a4fc16))
* headless peers' rules outrank their harness's interactive-mode instructions ([#112](https://github.com/fantashley/agent-bus/issues/112)) ([616e982](https://github.com/fantashley/agent-bus/commit/616e98203e2f5bdda9cd1835952bc8b93a863e9c))
* keep a reviewed checkout's own hooks and config out of peer turns ([#123](https://github.com/fantashley/agent-bus/issues/123)) ([b60db49](https://github.com/fantashley/agent-bus/commit/b60db49a0d6a8f7f5cde4a0e4a8314606f2d1a98))
* keep a single-reviewer review open after request_changes ([#144](https://github.com/fantashley/agent-bus/issues/144)) ([28c704d](https://github.com/fantashley/agent-bus/commit/28c704d06f24374bb842dc37dabe7bdb57c7a1f5))
* keep Claude Code on the current agent-bus build after upgrades ([#85](https://github.com/fantashley/agent-bus/issues/85)) ([59df08d](https://github.com/fantashley/agent-bus/commit/59df08db7f5ab66ea576aa86bf473afeae806966))
* keep session state when the deadline gate skips a turn; hedge the headless final-message note ([#128](https://github.com/fantashley/agent-bus/issues/128)) ([bb6bb07](https://github.com/fantashley/agent-bus/commit/bb6bb07024187e650288b042640696e9f0c5df7b))
* kill the whole process group when a CLI version probe times out ([#56](https://github.com/fantashley/agent-bus/issues/56)) ([16a1e9a](https://github.com/fantashley/agent-bus/commit/16a1e9a896b22b0eb2ef4db51343d4b8a3a6cc76))
* label first looks at later heads as follow-ups and explain pending pushbacks at the limit ([#90](https://github.com/fantashley/agent-bus/issues/90)) ([b97d6a2](https://github.com/fantashley/agent-bus/commit/b97d6a26bcc45f05c12a324ed2c9e96a7b0a8127))
* relaunch queued jobs whose worker never started ([#70](https://github.com/fantashley/agent-bus/issues/70)) ([d59adac](https://github.com/fantashley/agent-bus/commit/d59adacaff94735521b4ef5164768aeb7c4d0ada))
* report missing review commits on the review thread ([#50](https://github.com/fantashley/agent-bus/issues/50)) ([c9d2800](https://github.com/fantashley/agent-bus/commit/c9d28002b75706b79aa95062de31d29d1e09fe25))
* restart the Claude Code MCP server on /reload-plugins after an upgrade ([#94](https://github.com/fantashley/agent-bus/issues/94)) ([18c5617](https://github.com/fantashley/agent-bus/commit/18c56175a955fb7ad77bb71b2d6fbcbafc769082))
* retry CLI version probes after a timeout cooldown ([#49](https://github.com/fantashley/agent-bus/issues/49)) ([54e5192](https://github.com/fantashley/agent-bus/commit/54e5192b5dd20e0057b8e57227e4a0d268a443fb))
* scope single-reviewer follow-up dedupe keys to the thread ([#68](https://github.com/fantashley/agent-bus/issues/68)) ([8587987](https://github.com/fantashley/agent-bus/commit/8587987c35cbfb11068ea9c4355b228445761beb))
* start a follow-up's interdiff at the reviewer's own last verdict ([#79](https://github.com/fantashley/agent-bus/issues/79)) ([1645fbd](https://github.com/fantashley/agent-bus/commit/1645fbdf394f0f9e75c29a0bb42f36be39aa99cd))
* stop spending discussion rounds on peers that can no longer vote ([#51](https://github.com/fantashley/agent-bus/issues/51)) ([4c90088](https://github.com/fantashley/agent-bus/commit/4c90088f90e65fc8358cac89c382534b8ce368ad))
* wait doesn't replay across a client's sessions, reap spawned workers, and other [#126](https://github.com/fantashley/agent-bus/issues/126) follow-ups ([#136](https://github.com/fantashley/agent-bus/issues/136)) ([a3e2c44](https://github.com/fantashley/agent-bus/commit/a3e2c44a096add84ba067565c11efd5fcd0e72eb))

## [0.2.1](https://github.com/fantashley/agent-bus/compare/v0.2.0...v0.2.1) (2026-11-23)


### Bug Fixes

* handle denied tool calls in Antigravity peers ([#45](https://github.com/fantashley/agent-bus/issues/45)) ([e9c6fb0](https://github.com/fantashley/agent-bus/commit/e9c6fb0b32a505512304ebcf518ca0d683169f7b))

## [0.2.0](https://github.com/fantashley/agent-bus/compare/v0.1.0...v0.2.0) (2026-11-22)


### Features

* resilience stage 1, CLI versions, format drift, real fixtures ([#32](https://github.com/fantashley/agent-bus/issues/32)) ([#37](https://github.com/fantashley/agent-bus/issues/37)) ([0c22f94](https://github.com/fantashley/agent-bus/commit/0c22f9496e5f2ae0de70c547363cf7a4de6c6a06))
