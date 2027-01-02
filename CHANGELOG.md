# Changelog

## [0.8.0](https://github.com/fantashley/agent-bus/compare/v0.7.0...v0.8.0) (2027-01-02)


### Features

* **antigravity:** send prompts on stdin, and let a turn open up to 20 pages ([#505](https://github.com/fantashley/agent-bus/issues/505)) ([9249af8](https://github.com/fantashley/agent-bus/commit/9249af82ca36be05c167d3d9f2d479a89ecdc0e9))
* **doctor:** check Antigravity's launch configurations side by side ([#503](https://github.com/fantashley/agent-bus/issues/503)) ([7f0045b](https://github.com/fantashley/agent-bus/commit/7f0045b49e0f32548981e2efe03393272ce51b94))


### Bug Fixes

* **antigravity:** send a slightly long prompt whole instead of with a tiny second part ([#502](https://github.com/fantashley/agent-bus/issues/502)) ([0e7ef95](https://github.com/fantashley/agent-bus/commit/0e7ef959e89d477ae9bb8cbe3f85fdffe72bf539))

## [0.7.0](https://github.com/fantashley/agent-bus/compare/v0.6.0...v0.7.0) (2027-01-02)


### Features

* **deps:** give npm's installed packages when only a few are missing ([#497](https://github.com/fantashley/agent-bus/issues/497)) ([5c802a5](https://github.com/fantashley/agent-bus/commit/5c802a5d272365a83eccd7ca3ad169b80e57a652))
* **doctor:** show the live check's progress, and check only what a turn needs ([#498](https://github.com/fantashley/agent-bus/issues/498)) ([c12520e](https://github.com/fantashley/agent-bus/commit/c12520e7461fba7d5fbbd7d34e6268a972d5867a))


### Bug Fixes

* **antigravity:** resume a conversation only as the agent it began with ([#496](https://github.com/fantashley/agent-bus/issues/496)) ([f4810de](https://github.com/fantashley/agent-bus/commit/f4810deb2e8edf795ce72855333f59e52a0e2c0f))
* **prompts:** find embedded Go methods, summarize marked generated files, and review papercuts ([#494](https://github.com/fantashley/agent-bus/issues/494)) ([43f289c](https://github.com/fantashley/agent-bus/commit/43f289c7b1941ff8bc8067d82675a90d506bb070))
* **prompts:** say when a brokered command is stopped, and other small papercuts ([#501](https://github.com/fantashley/agent-bus/issues/501)) ([7741dc9](https://github.com/fantashley/agent-bus/commit/7741dc933b31efa80792c8c562fb5a2e4bbebd11))
* **reviews:** don't use up the retry on a pass the isolation gate refused ([#491](https://github.com/fantashley/agent-bus/issues/491)) ([794d57c](https://github.com/fantashley/agent-bus/commit/794d57ca3be4ff21e9c96c98747a617c8ac2ea2a))
* **usages:** keep common words short without hiding the names reviewers need ([#500](https://github.com/fantashley/agent-bus/issues/500)) ([323bf06](https://github.com/fantashley/agent-bus/commit/323bf06ace9f929de80f9f5552dea85ed82fbb17))

## [0.6.0](https://github.com/fantashley/agent-bus/compare/v0.5.0...v0.6.0) (2026-12-31)


### Features

* **antigravity:** commands turns name agent-bus's own plugin instead of inheriting, so they run with hooks enabled ([#425](https://github.com/fantashley/agent-bus/issues/425)) ([fcde8e3](https://github.com/fantashley/agent-bus/commit/fcde8e3ca2e4261cd700b2e839dafc3da6ef3ffd))
* **antigravity:** gate Antigravity peer turns on a live isolation check ([#32](https://github.com/fantashley/agent-bus/issues/32)) ([#421](https://github.com/fantashley/agent-bus/issues/421)) ([8d033dd](https://github.com/fantashley/agent-bus/commit/8d033dd2ff4f50205ae8ef2a4b2bb58330124537))
* **antigravity:** let it open web pages while web search is on ([#464](https://github.com/fantashley/agent-bus/issues/464)) ([38b8c75](https://github.com/fantashley/agent-bus/commit/38b8c75521432f26c9db1a599f6a116420f24605))
* **antigravity:** search_head, a search of the pinned head for read-only reviews ([#437](https://github.com/fantashley/agent-bus/issues/437)) ([c1491ec](https://github.com/fantashley/agent-bus/commit/c1491ecca0da18f41117302599e9ada5308ce146))
* **change:** human agent-bus change commands and review handoff ([#17](https://github.com/fantashley/agent-bus/issues/17)) ([#376](https://github.com/fantashley/agent-bus/issues/376)) ([948e8e0](https://github.com/fantashley/agent-bus/commit/948e8e0e6b644278cc0337e43a8961373235229b))
* **copilot:** a live isolation check and launch gate for Copilot peer turns ([#407](https://github.com/fantashley/agent-bus/issues/407)) ([a1868a5](https://github.com/fantashley/agent-bus/commit/a1868a5bef91fea4d97304d4fc0d6e3c4852473a))
* **copilot:** run review turns in the head's copy, resuming there with -C ([#401](https://github.com/fantashley/agent-bus/issues/401)) ([19ac591](https://github.com/fantashley/agent-bus/commit/19ac591b8114a0e2cfaf94372f6a630f6f92aae7))
* **deps:** copy only the part of pnpm's store that the named directories lead to ([#474](https://github.com/fantashley/agent-bus/issues/474)) ([dcb5a6b](https://github.com/fantashley/agent-bus/commit/dcb5a6beace786d35a66b1637f0e034a4be49252))
* **deps:** let the config raise the caps on review_deps, and double the file cap ([#481](https://github.com/fantashley/agent-bus/issues/481)) ([f0ab95f](https://github.com/fantashley/agent-bus/commit/f0ab95f115e7c973a3d100e5748348c8c4efca97))
* **discussions:** finish_discussion closes a no-consensus discussion once it is settled ([#410](https://github.com/fantashley/agent-bus/issues/410)) ([99ef0ec](https://github.com/fantashley/agent-bus/commit/99ef0ec69be2451d0ac7c61532ba598efe727cfd))
* **doctor:** codex_upgrade_check diffs a codex release's cloud-config sources against the verified build ([#32](https://github.com/fantashley/agent-bus/issues/32)) ([#350](https://github.com/fantashley/agent-bus/issues/350)) ([32389cf](https://github.com/fantashley/agent-bus/commit/32389cfcda36a0b1e9974f842a3083fb3959c988))
* **doctor:** probe MCP resource isolation on read-only Antigravity turns ([#449](https://github.com/fantashley/agent-bus/issues/449)) ([2b15cd9](https://github.com/fantashley/agent-bus/commit/2b15cd9a7cfa1323db7415857c92001b9bae3fcc))
* **doctor:** verify codex-cli 0.177.3 for the cloud-config gate ([#32](https://github.com/fantashley/agent-bus/issues/32)) ([#360](https://github.com/fantashley/agent-bus/issues/360)) ([fa18253](https://github.com/fantashley/agent-bus/commit/fa182531cc9d3bbc22fa41474fb770c90a713867))
* **doctor:** verify codex-cli 0.179.0 for the cloud-config gate ([#429](https://github.com/fantashley/agent-bus/issues/429)) ([caf97b7](https://github.com/fantashley/agent-bus/commit/caf97b7e0e792116837d20c393c4d149153a62ba))
* **doctor:** verify codex-cli 0.180.0 for the cloud-config gate ([#448](https://github.com/fantashley/agent-bus/issues/448)) ([96b2ae9](https://github.com/fantashley/agent-bus/commit/96b2ae9178095d151fb35b6cf9cb15e52ee548a5))
* **gate:** Claude launch gate and doctor --live --agent claude ([#32](https://github.com/fantashley/agent-bus/issues/32)) ([#347](https://github.com/fantashley/agent-bus/issues/347)) ([e8d5f8b](https://github.com/fantashley/agent-bus/commit/e8d5f8b9c3228f4c93a1688842b152d1418772d9))
* **gate:** name what changed in a Claude refusal; plugins count by content ([#32](https://github.com/fantashley/agent-bus/issues/32)) ([#362](https://github.com/fantashley/agent-bus/issues/362)) ([f117745](https://github.com/fantashley/agent-bus/commit/f11774597fe5b86663c4b0a5ec4facd24c9566bc))
* **isolation:** doctor --live and a launch gate for Codex peer turns ([#32](https://github.com/fantashley/agent-bus/issues/32)) ([#331](https://github.com/fantashley/agent-bus/issues/331)) ([3f399fd](https://github.com/fantashley/agent-bus/commit/3f399fd7f08c92f2fea51a6a5f3a0411aaa4b9b5))
* let review and discussion peers read other allow-listed repos ([#268](https://github.com/fantashley/agent-bus/issues/268)) ([721610f](https://github.com/fantashley/agent-bus/commit/721610f9be0275f8123acfe43d4aa9d1e041cc0a))
* **mcp:** add open_page, a read-only page tool for headless peers ([#463](https://github.com/fantashley/agent-bus/issues/463)) ([bdfb956](https://github.com/fantashley/agent-bus/commit/bdfb956c5ed49f582bbbacbcb28b2a2e39931022))
* **participants:** let a participant take part only when it is named ([#482](https://github.com/fantashley/agent-bus/issues/482)) ([d22e860](https://github.com/fantashley/agent-bus/commit/d22e8606ed184c91ad0a2fd98e8604e0e0666bbf))
* **prompts:** compact verdict example and command limits near the work ([#325](https://github.com/fantashley/agent-bus/issues/325)) ([#326](https://github.com/fantashley/agent-bus/issues/326)) ([0ce1d2c](https://github.com/fantashley/agent-bus/commit/0ce1d2ce121ff3fa31355b64dd9bb3b37ae3a9a8))
* **prompts:** state once what a reviewer may run, progress notes without estimates, one compact verdict format ([#301](https://github.com/fantashley/agent-bus/issues/301)) ([f6c0a65](https://github.com/fantashley/agent-bus/commit/f6c0a652a3e710fd4faf0fa425ac60a2d1bb923e))
* **prompts:** stop rule for unresolved web lookups, filesystem-step walk, host facts as evidence ([#290](https://github.com/fantashley/agent-bus/issues/290)) ([f7fbc22](https://github.com/fantashley/agent-bus/commit/f7fbc225049908d769ead2275e36d3477efe9389))
* **prompts:** summarize generated files and put them last in review diffs ([#451](https://github.com/fantashley/agent-bus/issues/451)) ([7c52bc3](https://github.com/fantashley/agent-bus/commit/7c52bc37997e79e438e57ef94dd7886a069b7282))
* **pr:** post an approved draft on the head it reviewed once the PR has moved on ([#414](https://github.com/fantashley/agent-bus/issues/414)) ([879592f](https://github.com/fantashley/agent-bus/commit/879592f4ebd285af716fe80593670f18c9a3e3a4))
* **pr:** review a finished PR again, and skip replies to deleted comments ([#281](https://github.com/fantashley/agent-bus/issues/281)) ([fa9c945](https://github.com/fantashley/agent-bus/commit/fa9c9453c8405ff0dfdf6f6361b80304f6a833c7))
* **pr:** surface the push watcher's drafts, restart it lazily, and pr review --watch ([#282](https://github.com/fantashley/agent-bus/issues/282)) ([f0a6422](https://github.com/fantashley/agent-bus/commit/f0a6422355274eced0df10020564a342f1968ea6))
* **remote:** discussions with agents on other machines over SSH ([#18](https://github.com/fantashley/agent-bus/issues/18) stage 1) ([#380](https://github.com/fantashley/agent-bus/issues/380)) ([da0bf95](https://github.com/fantashley/agent-bus/commit/da0bf95c63f0ccefb97d65cb59cb02ff9752df19))
* **remote:** reviews by agents on other machines ([#18](https://github.com/fantashley/agent-bus/issues/18) stage 2) ([#383](https://github.com/fantashley/agent-bus/issues/383)) ([4935811](https://github.com/fantashley/agent-bus/commit/49358110dffb6820efc2616aed77de249a73c418))
* **remote:** send a review's read repos and upstream files to reviewers on other machines ([#461](https://github.com/fantashley/agent-bus/issues/461)) ([286ac25](https://github.com/fantashley/agent-bus/commit/286ac25d3a2101098b7fe06c4432b3911dad5478))
* **resume:** let an agent resume the threads it started ([#487](https://github.com/fantashley/agent-bus/issues/487)) ([0e71844](https://github.com/fantashley/agent-bus/commit/0e7184437d74709a71fcae8605aa3d78808458a8))
* **review:** Antigravity reviewers run commands through agent-bus's own sandbox ([#17](https://github.com/fantashley/agent-bus/issues/17)) ([#316](https://github.com/fantashley/agent-bus/issues/316)) ([05472d7](https://github.com/fantashley/agent-bus/commit/05472d79556b551884244aa987475b02a2e067c7))
* **review:** Claude reviewers run offline commands through agent-bus's broker ([#17](https://github.com/fantashley/agent-bus/issues/17)) ([#342](https://github.com/fantashley/agent-bus/issues/342)) ([3b1a913](https://github.com/fantashley/agent-bus/commit/3b1a9134d7146b3fc4d1f1d6fedd9b412a8daf6b))
* **review:** cut long one-line changes to the change, collapse long data runs on an interdiff ([#393](https://github.com/fantashley/agent-bus/issues/393)) ([#399](https://github.com/fantashley/agent-bus/issues/399)) ([eef4bc3](https://github.com/fantashley/agent-bus/commit/eef4bc3241cb9a86963fed0d3927053f20ad3d15))
* **review:** let Codex reviewers run commands in a disposable writable copy ([#269](https://github.com/fantashley/agent-bus/issues/269)) ([7c2cdbb](https://github.com/fantashley/agent-bus/commit/7c2cdbbe5ccc1bead7634627d31c50793924f036))
* **review:** mid-turn check-ins: steer claude, interrupt and resume codex and antigravity ([#293](https://github.com/fantashley/agent-bus/issues/293)) ([861a8db](https://github.com/fantashley/agent-bus/commit/861a8dba9ce204211f66dddd1e009c6abc77e888))
* **review:** name a blocker's merge-order dependency, and accept a blocker's risk when finishing ([#397](https://github.com/fantashley/agent-bus/issues/397)) ([9084251](https://github.com/fantashley/agent-bus/commit/9084251ee9db4a9ef72c75e9d327820fc854bb46))
* **review:** rank other-file outlines by the files the thread names, and outline constant-heavy files ([#284](https://github.com/fantashley/agent-bus/issues/284)) ([1edde3e](https://github.com/fantashley/agent-bus/commit/1edde3e82c0866e0ab7a768988091dea51ef0834))
* **review:** resumed follow-ups lead with the findings and the interdiff ([#321](https://github.com/fantashley/agent-bus/issues/321)) ([#323](https://github.com/fantashley/agent-bus/issues/323)) ([386396f](https://github.com/fantashley/agent-bus/commit/386396feac3e51cd959b05493fb19659d0044f5f))
* **review:** review a repository's first commit on a root base (empty tree) ([#303](https://github.com/fantashley/agent-bus/issues/303)) ([933a250](https://github.com/fantashley/agent-bus/commit/933a2508199215788f9ed474d10709ab79b97e44))
* **review:** review_path dirs first on the commands' PATH behind a pinned bwrap ([#319](https://github.com/fantashley/agent-bus/issues/319)) ([#320](https://github.com/fantashley/agent-bus/issues/320)) ([f7716b2](https://github.com/fantashley/agent-bus/commit/f7716b280f707977132a9f466873b1cb7b70e854))
* **review:** review_path puts owner-provisioned test tools on reviewers' command PATH ([#307](https://github.com/fantashley/agent-bus/issues/307)) ([#308](https://github.com/fantashley/agent-bus/issues/308)) ([9b286bd](https://github.com/fantashley/agent-bus/commit/9b286bd5af03d45dddaf7c69c6d81b367892f9ab))
* **review:** reviewers run commands in reviews with read repos or upstream files ([#17](https://github.com/fantashley/agent-bus/issues/17)) ([#310](https://github.com/fantashley/agent-bus/issues/310)) ([ba72440](https://github.com/fantashley/agent-bus/commit/ba7244022200b0ccbf8bb2ff7a06158c32d4bd59))
* **reviews:** keep a reviewer's own small files from one pass of a review to the next ([#457](https://github.com/fantashley/agent-bus/issues/457)) ([2830799](https://github.com/fantashley/agent-bus/commit/2830799b24e76f5d07ffdaa02563c70e8fbe218a))
* **reviews:** let reviewers with commands read a repo's installed dependencies ([#456](https://github.com/fantashley/agent-bus/issues/456)) ([b5f7fd5](https://github.com/fantashley/agent-bus/commit/b5f7fd52498f8086f51af593d0f7902a135ec253))
* **reviews:** point a session that names itself to a participant on its harness ([#476](https://github.com/fantashley/agent-bus/issues/476)) ([420b4f7](https://github.com/fantashley/agent-bus/commit/420b4f746bc63fb044bd062ebaf2ada31f71ac02))
* **reviews:** say when a repo's reviewers have no test tools or dependencies set ([#472](https://github.com/fantashley/agent-bus/issues/472)) ([cb0feb6](https://github.com/fantashley/agent-bus/commit/cb0feb6e73ec5243df6329e1376623027865c792))
* **review:** summarize the structure of large changed JSON files after the diff ([#405](https://github.com/fantashley/agent-bus/issues/405)) ([56362a1](https://github.com/fantashley/agent-bus/commit/56362a1b405887f538694c12cdc6c6a7bbcba24c))
* **review:** wrap-up turn for a timed-out pass, and reviewers' progress notes in wait and stream ([#291](https://github.com/fantashley/agent-bus/issues/291)) ([bf9a67b](https://github.com/fantashley/agent-bus/commit/bf9a67b83e5d402d5fe63cb619c6ff9376516051))
* **stream:** announce discussions parked for the human, and say when a majority backs one proposal ([#417](https://github.com/fantashley/agent-bus/issues/417)) ([7899afd](https://github.com/fantashley/agent-bus/commit/7899afd914b3a022ad38c58248ddce7e9baf5197))
* **threads:** show start and last-activity times, where a thread started, and review follow-ups in words ([#408](https://github.com/fantashley/agent-bus/issues/408)) ([f910abb](https://github.com/fantashley/agent-bus/commit/f910abb7495e6c20efa0283913408dda5cf089e9))
* **upstream:** fetch pinned GitHub files for every peer to read verbatim ([#300](https://github.com/fantashley/agent-bus/issues/300)) ([#309](https://github.com/fantashley/agent-bus/issues/309)) ([7798278](https://github.com/fantashley/agent-bus/commit/7798278a9e28a7403ba0ec1e596a7d60df903712))
* **usage:** record and show each turn's CLI-estimated cost where the CLI reports one ([#82](https://github.com/fantashley/agent-bus/issues/82)) ([#351](https://github.com/fantashley/agent-bus/issues/351)) ([a9fe008](https://github.com/fantashley/agent-bus/commit/a9fe0089866aa8f81ae3c1c1d61a35ae4cc96d3f))
* **usages:** outline the long unchanged files a change calls into ([#280](https://github.com/fantashley/agent-bus/issues/280)) ([26067f3](https://github.com/fantashley/agent-bus/commit/26067f33bbc4113a588167031e318f294bbd25d7))
* **usages:** search the names a change removes, not only its removed calls ([#299](https://github.com/fantashley/agent-bus/issues/299)) ([#305](https://github.com/fantashley/agent-bus/issues/305)) ([70fcf32](https://github.com/fantashley/agent-bus/commit/70fcf3231da994e313a949136657571546c5e12d))
* **writable:** Codex writable turns in contained change workspaces ([#17](https://github.com/fantashley/agent-bus/issues/17)) ([#375](https://github.com/fantashley/agent-bus/issues/375)) ([47708a3](https://github.com/fantashley/agent-bus/commit/47708a31e335d8c7363af15ab7c5dddd3c0955a8))
* **writable:** substrate for writable participants: bounded root, workspaces, committer, publication ([#17](https://github.com/fantashley/agent-bus/issues/17)) ([#373](https://github.com/fantashley/agent-bus/issues/373)) ([2af7f14](https://github.com/fantashley/agent-bus/commit/2af7f14d8cf8c0c142e8a470f95e868085903316))


### Bug Fixes

* **agy:** debriefs resume outside the checkout; say why resumed passes list other dirs ([#294](https://github.com/fantashley/agent-bus/issues/294)) ([#314](https://github.com/fantashley/agent-bus/issues/314)) ([453cc28](https://github.com/fantashley/agent-bus/commit/453cc28d8b02e2ce28ab161af87429754598e29e))
* **antigravity:** check agy's MCP servers under $HOME, not AGY_CONFIG_DIR ([#287](https://github.com/fantashley/agent-bus/issues/287)) ([5dca798](https://github.com/fantashley/agent-bus/commit/5dca7987961b4272f9300fe7e2671bf72186060d))
* **antigravity:** command turns get run_in_copy alone and are told to take few steps ([#442](https://github.com/fantashley/agent-bus/issues/442)) ([#443](https://github.com/fantashley/agent-bus/issues/443)) ([6213688](https://github.com/fantashley/agent-bus/commit/62136885442cca6677a37c411cadc23ff401b9bb))
* **antigravity:** count an Agent Plugins plugin's mcp.json servers, and record the [#54](https://github.com/fantashley/agent-bus/issues/54) tool audit ([#285](https://github.com/fantashley/agent-bus/issues/285)) ([d943b25](https://github.com/fantashley/agent-bus/commit/d943b25d0aa6f7a615d8f622a428e6052f80f479))
* **antigravity:** keep a conversation's directories the same on every turn, so a resume can stay cached ([#454](https://github.com/fantashley/agent-bus/issues/454)) ([05686ee](https://github.com/fantashley/agent-bus/commit/05686ee6ee2b4fdfebb284befbd354bd0d3b6645))
* **antigravity:** keep a debrief on its last turn's profile, so it can reuse the prompt cache ([#458](https://github.com/fantashley/agent-bus/issues/458)) ([b0328f6](https://github.com/fantashley/agent-bus/commit/b0328f65c077897679ffec103d22e5a25f05997d))
* **antigravity:** keep the peer plugin inside the turn's workspace, as agy 1.6.1 requires ([#430](https://github.com/fantashley/agent-bus/issues/430)) ([5fd1b27](https://github.com/fantashley/agent-bus/commit/5fd1b27c1d054a47c3ff034be0da17e9f6097613))
* build and pass the tests on macOS ([#379](https://github.com/fantashley/agent-bus/issues/379)) ([dd17084](https://github.com/fantashley/agent-bus/commit/dd17084eaef3508a85b3e75f683bc529b761d6af))
* clear a batch of review, discussion and doctor papercuts ([#272](https://github.com/fantashley/agent-bus/issues/272)) ([0a7fefd](https://github.com/fantashley/agent-bus/commit/0a7fefd5b6ae62404835ab142b7fe6e8e19a952c))
* **copilot:** a ~ in a Copilot config directory counts as relative, as the turn reads it ([#413](https://github.com/fantashley/agent-bus/issues/413)) ([845c0c4](https://github.com/fantashley/agent-bus/commit/845c0c4383602e1585daa99eb9e583372947a46e))
* **debrief:** resume in the thread's scratch directory, also once its checkout is gone ([#344](https://github.com/fantashley/agent-bus/issues/344)) ([#345](https://github.com/fantashley/agent-bus/issues/345)) ([5fb2d24](https://github.com/fantashley/agent-bus/commit/5fb2d24847259d7f6b01bc17d889d8a2105bf3a7))
* **deps:** accept npm packages bundled in another package's tarball ([#473](https://github.com/fantashley/agent-bus/issues/473)) ([f080ee8](https://github.com/fantashley/agent-bus/commit/f080ee8b87499687806b28e644d8787f57e7968f))
* **doctor:** CODEX_ACCESS_TOKEN keeps Codex cloud config unaccounted for; cite the rust-v0.175.0 commit ([#338](https://github.com/fantashley/agent-bus/issues/338)) ([837f068](https://github.com/fantashley/agent-bus/commit/837f068e3bf7f7a315c23cedc802b967a459eeff))
* **evidence:** refuse placeholder evidence items before a thread starts ([#368](https://github.com/fantashley/agent-bus/issues/368)) ([#370](https://github.com/fantashley/agent-bus/issues/370)) ([d8af1e0](https://github.com/fantashley/agent-bus/commit/d8af1e00a481fbd6704176d65cc86383fecc18f5))
* **gate:** let Codex run on macOS unless a managed profile is installed ([#384](https://github.com/fantashley/agent-bus/issues/384)) ([ae513e6](https://github.com/fantashley/agent-bus/commit/ae513e69efb3671775c5df983fdb81cf30175dc8))
* **gate:** pick the sandbox's bwrap from config or a fixed place, never the worker's PATH ([#389](https://github.com/fantashley/agent-bus/issues/389)) ([baac93b](https://github.com/fantashley/agent-bus/commit/baac93b0a761662b551f4deac4364e3562f37cf1))
* **inbox:** scope inbox, threads and mail hints to the session's threads ([#322](https://github.com/fantashley/agent-bus/issues/322)) ([#324](https://github.com/fantashley/agent-bus/issues/324)) ([e19f598](https://github.com/fantashley/agent-bus/commit/e19f598085b14269b7f42fefe5d7eeaee41dead5))
* **isolation:** accept agy's own resource helpers once a check shows them refused, and show launches that need a live check ([#455](https://github.com/fantashley/agent-bus/issues/455)) ([026fda9](https://github.com/fantashley/agent-bus/commit/026fda969418b997c192f17b4e448807949c4b57))
* **isolation:** leave the computing agent-bus build out of the launch fingerprint ([#334](https://github.com/fantashley/agent-bus/issues/334)) ([#335](https://github.com/fantashley/agent-bus/issues/335)) ([2f114f7](https://github.com/fantashley/agent-bus/commit/2f114f767cab90f5fe42dca0ef2d2c9756d3fa8e))
* **isolation:** recheck Codex's sign-in after each turn the gate let through on a ChatGPT plan ([#337](https://github.com/fantashley/agent-bus/issues/337)) ([#340](https://github.com/fantashley/agent-bus/issues/340)) ([eb2aafb](https://github.com/fantashley/agent-bus/commit/eb2aafb3bb14d165273e7903f33d372f21b1f165))
* **isolation:** show a launch configuration whose latest check didn't pass ([#453](https://github.com/fantashley/agent-bus/issues/453)) ([5d480b1](https://github.com/fantashley/agent-bus/commit/5d480b1a47778f5027f5b65ac3852b939289b1d0))
* **peers:** a macOS EPERM from killpg on a group of zombies no longer fails the turn ([#438](https://github.com/fantashley/agent-bus/issues/438)) ([d43363e](https://github.com/fantashley/agent-bus/commit/d43363e6e4092ddec5a12f9cd15b17632ac54011))
* **pr:** fail closed on unreadable ancestry; audit adopts and watch updates first ([#264](https://github.com/fantashley/agent-bus/issues/264)) ([02889fe](https://github.com/fantashley/agent-bus/commit/02889fea6c063049a0ba4a666f0b7760b08252dc))
* **prompts:** a first pass leads with one short block: head, copy, checks, time, verdict ([#343](https://github.com/fantashley/agent-bus/issues/343)) ([#346](https://github.com/fantashley/agent-bus/issues/346)) ([24f7b40](https://github.com/fantashley/agent-bus/commit/24f7b40e99416ad4b637f9b47778ef6ddeeace02))
* **prompts:** a first pass states the copy and the lookups outside it once, in its short block ([#406](https://github.com/fantashley/agent-bus/issues/406)) ([4b06222](https://github.com/fantashley/agent-bus/commit/4b062222fcc8f61952739fe818d8e07a03544d35))
* **prompts:** a first pass's command and sandbox guide states each rule once ([#420](https://github.com/fantashley/agent-bus/issues/420)) ([86b5d02](https://github.com/fantashley/agent-bus/commit/86b5d027cb3088f5d3fcf83af56b20dabf117874))
* **prompts:** a first pass's short block leads with the head, the focus and what may run; pr post names the finished pass ([#416](https://github.com/fantashley/agent-bus/issues/416)) ([ffbab93](https://github.com/fantashley/agent-bus/commit/ffbab939184f6b4835d92caffc134d737cc985cb))
* **prompts:** a resumed follow-up ends with one short checklist ([#348](https://github.com/fantashley/agent-bus/issues/348)) ([#349](https://github.com/fantashley/agent-bus/issues/349)) ([ab8fcb0](https://github.com/fantashley/agent-bus/commit/ab8fcb0e4da6d1830a234cb0de76478ba41cb2aa))
* **prompts:** a resumed follow-up leads with one short block; first-pass rules cut to a pointer ([#339](https://github.com/fantashley/agent-bus/issues/339)) ([#341](https://github.com/fantashley/agent-bus/issues/341)) ([038cb53](https://github.com/fantashley/agent-bus/commit/038cb53a9f0cff70dbc51627f2c6bacd578cf10f))
* **prompts:** a resumed follow-up's verdict example sits with the checklist at the end ([#371](https://github.com/fantashley/agent-bus/issues/371)) ([#372](https://github.com/fantashley/agent-bus/issues/372)) ([7ce0e61](https://github.com/fantashley/agent-bus/commit/7ce0e618a2f5cf4b1f81425c9c535c0c857d595e))
* **prompts:** a still_blocking entry in the severity rule, the read cap per command, shared renders once ([#393](https://github.com/fantashley/agent-bus/issues/393)) ([#398](https://github.com/fantashley/agent-bus/issues/398)) ([5b95dec](https://github.com/fantashley/agent-bus/commit/5b95dec5fc7b979aec20f3355be363e1d641d1f6))
* **prompts:** a which-field-goes-where checklist for follow-up verdicts; Copilot reads its copy by relative path ([#404](https://github.com/fantashley/agent-bus/issues/404)) ([a2f7fd4](https://github.com/fantashley/agent-bus/commit/a2f7fd4956384e6e7ad6844453a4eb316e03f3cc))
* **prompts:** a worked case of a downgraded finding; a switched-off agy plugin is skipped with or without plugin.json ([#422](https://github.com/fantashley/agent-bus/issues/422)) ([#423](https://github.com/fantashley/agent-bus/issues/423)) ([44639dd](https://github.com/fantashley/agent-bus/commit/44639dddafbe083bef35ec14ed63a2aeb4f5a670))
* **prompts:** clear papercuts [#304](https://github.com/fantashley/agent-bus/issues/304); docs: upstream source in evidence ([#300](https://github.com/fantashley/agent-bus/issues/300)) ([#306](https://github.com/fantashley/agent-bus/issues/306)) ([7c794de](https://github.com/fantashley/agent-bus/commit/7c794de483f61b6756f28655c86ceeb66b820526))
* **prompts:** diffs in review prompts leave git's hunk-header context empty ([#358](https://github.com/fantashley/agent-bus/issues/358)) ([#359](https://github.com/fantashley/agent-bus/issues/359)) ([736d436](https://github.com/fantashley/agent-bus/commit/736d43626f5c0e1b75b4323f055cab10f6753fab))
* **prompts:** first passes say the copy once; codex's loopback rule as it is ([#353](https://github.com/fantashley/agent-bus/issues/353)) ([#355](https://github.com/fantashley/agent-bus/issues/355)) ([66aed5f](https://github.com/fantashley/agent-bus/commit/66aed5f947910f8b87954ce42b16ff48cf586e2c))
* **prompts:** focus by the commit messages, once; requesters don't restate them ([#364](https://github.com/fantashley/agent-bus/issues/364)) ([#365](https://github.com/fantashley/agent-bus/issues/365)) ([22b442e](https://github.com/fantashley/agent-bus/commit/22b442e9912c9bdef716c6b4a6787dfe6e2f77f4))
* **prompts:** follow-up verdict rules by case, examples once; remote reviewers see touched workflow files ([#432](https://github.com/fantashley/agent-bus/issues/432)) ([#439](https://github.com/fantashley/agent-bus/issues/439)) ([2e62ad7](https://github.com/fantashley/agent-bus/commit/2e62ad7300db631c84d41dea71a5ee6c24f1c106))
* **prompts:** give changed files' outlines the room first, and shorten one rather than drop it ([#459](https://github.com/fantashley/agent-bus/issues/459)) ([58cb979](https://github.com/fantashley/agent-bus/commit/58cb979d889b84018d0c67a26308941ce4a70173))
* **prompts:** give codex its tool-output cap and read ranges that fit ([#327](https://github.com/fantashley/agent-bus/issues/327)) ([#328](https://github.com/fantashley/agent-bus/issues/328)) ([59acf30](https://github.com/fantashley/agent-bus/commit/59acf302f15919ba8934e48e043e9c27ef1edeed))
* **prompts:** name agy's tool call, list prompt parts, shorten later follow-ups, name the tools on PATH ([#452](https://github.com/fantashley/agent-bus/issues/452)) ([2c55d8c](https://github.com/fantashley/agent-bus/commit/2c55d8c3a6d31c2a124660714261bf378545d891))
* **prompts:** resumed follow-ups quote each open finding's latest text ([#330](https://github.com/fantashley/agent-bus/issues/330)) ([#333](https://github.com/fantashley/agent-bus/issues/333)) ([91976f6](https://github.com/fantashley/agent-bus/commit/91976f627db2b541082cdb5f2736abb914075f32))
* **prompts:** resumed passes and debriefs point at unchanged read copies; one verdict example ([#361](https://github.com/fantashley/agent-bus/issues/361)) ([#363](https://github.com/fantashley/agent-bus/issues/363)) ([7a94f08](https://github.com/fantashley/agent-bus/commit/7a94f0825df191d0c93793b1cec5ce82f03504a8))
* **prompts:** resumed passes get a short Commands block under the head; show a regraded finding ([#311](https://github.com/fantashley/agent-bus/issues/311)) ([#312](https://github.com/fantashley/agent-bus/issues/312)) ([4d7be7c](https://github.com/fantashley/agent-bus/commit/4d7be7cac836d8c462f384685a17a642d6c77c37))
* **prompts:** tell Antigravity to keep joined searches under its output limit ([#460](https://github.com/fantashley/agent-bus/issues/460)) ([d0500b4](https://github.com/fantashley/agent-bus/commit/d0500b47cad5c34ff6dd7a78503469de57e30268))
* **prompts:** with no commit messages, the focus pointer says the focus follows the changed files ([#418](https://github.com/fantashley/agent-bus/issues/418)) ([713beae](https://github.com/fantashley/agent-bus/commit/713beae13ddf3899641fd0ae1b06b8aa1fc1a6b1))
* **quota:** recognise Codex's usage limit again, and wait for its real reset ([#489](https://github.com/fantashley/agent-bus/issues/489)) ([b2ca2b1](https://github.com/fantashley/agent-bus/commit/b2ca2b130d6d6bbe4b7bc652ced7c2b251e12193))
* **review:** a moved still-blocking finding keeps its path with its line ([#367](https://github.com/fantashley/agent-bus/issues/367)) ([#369](https://github.com/fantashley/agent-bus/issues/369)) ([a33da27](https://github.com/fantashley/agent-bus/commit/a33da27c17c9050d22b15c551008d9649472ba5b))
* **review:** a single-reviewer follow-up takes thread, and never guesses between reviews of a head ([#403](https://github.com/fantashley/agent-bus/issues/403)) ([fb9438c](https://github.com/fantashley/agent-bus/commit/fb9438cb96368cb0ccf0bf14565f6cb8c18dbb94))
* **review:** clear [#313](https://github.com/fantashley/agent-bus/issues/313)'s reviewer friction: checklist first, no stale focus, refusals noted ([#315](https://github.com/fantashley/agent-bus/issues/315)) ([be071ec](https://github.com/fantashley/agent-bus/commit/be071ec479b50f6bba2e0159e2aff19af93cc6be))
* **review:** clear a third batch of review papercuts ([#283](https://github.com/fantashley/agent-bus/issues/283)) ([c17f4df](https://github.com/fantashley/agent-bus/commit/c17f4dff52efc685a275afea5228b6e190e2e79f))
* **reviewers:** give run_in_copy's output as plain text, and settle three prompt papercuts ([#480](https://github.com/fantashley/agent-bus/issues/480)) ([1b9e549](https://github.com/fantashley/agent-bus/commit/1b9e5492a35cc7a0a4d39cddd52537d7e125e749))
* **reviewers:** say which search links open, spread a cut file list, leave out .vite-temp ([#470](https://github.com/fantashley/agent-bus/issues/470)) ([4c99a00](https://github.com/fantashley/agent-bus/commit/4c99a00aa0da31b90b1a6dfb9fb2f1875b4fc97e))
* **review:** follow-up history pointer names what the first pass had; codex commands reach loopback directly ([#356](https://github.com/fantashley/agent-bus/issues/356)) ([#357](https://github.com/fantashley/agent-bus/issues/357)) ([b684824](https://github.com/fantashley/agent-bus/commit/b6848240b8ea4f5bbe38d38c89a14a04ebeeaf8f))
* **review:** give command turns a TMPDIR in their copy and an ad hoc check example ([#386](https://github.com/fantashley/agent-bus/issues/386)) ([6219dc6](https://github.com/fantashley/agent-bus/commit/6219dc6ae85a3520e99a14bd509208d19cf15929))
* **review:** index a long review prompt, and name the copy's TMPDIR after the copy ([#388](https://github.com/fantashley/agent-bus/issues/388)) ([149493d](https://github.com/fantashley/agent-bus/commit/149493d3cf0d0eee562a9d1130b631795a11c9cf))
* **review:** mask credential files with glob characters for codex by escaping them ([#278](https://github.com/fantashley/agent-bus/issues/278)) ([cd5cb15](https://github.com/fantashley/agent-bus/commit/cd5cb15d3b9441b6d92ba14655ac2415a7d64715))
* **review:** mask keyrings, cargo credentials and env-named startup files from peer commands ([#276](https://github.com/fantashley/agent-bus/issues/276)) ([a3677e5](https://github.com/fantashley/agent-bus/commit/a3677e589806b2d61e53163e197c82eeed866e88))
* **review:** name a merged-in parent on a follow-up, and say how to treat inherited defects ([#394](https://github.com/fantashley/agent-bus/issues/394)) ([b91cb07](https://github.com/fantashley/agent-bus/commit/b91cb07cda5019dc70fa37b3a71b9dd76eca712c))
* **review:** put review evidence after the diff, label carried-forward items, suggest function-sized reads ([#396](https://github.com/fantashley/agent-bus/issues/396)) ([2a4c26a](https://github.com/fantashley/agent-bus/commit/2a4c26ae97d840f718086bb209742a5db002862b))
* **review:** settle reviewer-prompt papercuts from Copilot debriefs ([#395](https://github.com/fantashley/agent-bus/issues/395)) ([97aabc9](https://github.com/fantashley/agent-bus/commit/97aabc9dc0bd52e03a5fd83650acc09759aa1c71))
* **review:** show each author note once in follow-up prompts ([#288](https://github.com/fantashley/agent-bus/issues/288)) ([22e941d](https://github.com/fantashley/agent-bus/commit/22e941dcdd3fb42f276888b309a423e94af62ac4))
* **review:** show each open finding once in follow-ups, and let a later request amend evidence ([#279](https://github.com/fantashley/agent-bus/issues/279)) ([8dec46e](https://github.com/fantashley/agent-bus/commit/8dec46eaf88c6e174af5d1b3cb3c546b1baa3fc5))
* **review:** start each long section of a review prompt at a marker, and index the markers ([#391](https://github.com/fantashley/agent-bus/issues/391)) ([ab5b36f](https://github.com/fantashley/agent-bus/commit/ab5b36fe5d8e3c65ce3a38f9f509323c95171a04))
* **review:** tell Copilot reviewers their --add-dir copy of the head is readable ([#225](https://github.com/fantashley/agent-bus/issues/225)) ([#400](https://github.com/fantashley/agent-bus/issues/400)) ([b7834a6](https://github.com/fantashley/agent-bus/commit/b7834a62f35a9e2fefc94ef471167dfd578c9811))
* **review:** tell resumed same-head turns that run commands where their copy is ([#274](https://github.com/fantashley/agent-bus/issues/274)) ([ab3d546](https://github.com/fantashley/agent-bus/commit/ab3d54617e06ccf63ca0aa0a585b0b9b72021a30))
* **rex:** detect Rex by REX_BLOCK, since Rex 1.0.2 no longer exports REX_SESSION ([#296](https://github.com/fantashley/agent-bus/issues/296)) ([a63c2a6](https://github.com/fantashley/agent-bus/commit/a63c2a6bfc97181efdaef4bf2a7905a81e8813cf))
* **tests:** three intermittent failures: id redraws, no worker race, a roomy search ([#352](https://github.com/fantashley/agent-bus/issues/352)) ([#354](https://github.com/fantashley/agent-bus/issues/354)) ([fa5ed67](https://github.com/fantashley/agent-bus/commit/fa5ed67eadc1c1b2ea73a35e9aee5203771961d0))
* **upstream:** fetch each file on its own, report failures per file, take a tag object at its commit ([#332](https://github.com/fantashley/agent-bus/issues/332)) ([#336](https://github.com/fantashley/agent-bus/issues/336)) ([1760ddc](https://github.com/fantashley/agent-bus/commit/1760ddc2d145f4a41722704309f7f57ef2821777))
* **usages:** drop path and word noise from the names searched, and search class attributes ([#275](https://github.com/fantashley/agent-bus/issues/275)) ([1ea0fdb](https://github.com/fantashley/agent-bus/commit/1ea0fdbd865fe5bbeda56fa1c2d2dea2c2238139))
* **usages:** search hyphenated backticked names and deleted files' names ([#435](https://github.com/fantashley/agent-bus/issues/435)) ([03d726a](https://github.com/fantashley/agent-bus/commit/03d726a677240b052eb911d3e854dd50a4b9a6d3))
* **worker:** a diff that is not valid UTF-8 no longer crashes the review ([#441](https://github.com/fantashley/agent-bus/issues/441)) ([81288da](https://github.com/fantashley/agent-bus/commit/81288dadc038ac674123c59e60bf5aaed5169d7d))
* **writable:** import on macOS, where os.O_PATH doesn't exist ([#377](https://github.com/fantashley/agent-bus/issues/377)) ([9918795](https://github.com/fantashley/agent-bus/commit/991879531a5b72b1c358255215571e2791616e4a))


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
