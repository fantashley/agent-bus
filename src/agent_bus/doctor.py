"""`agent-bus doctor`: a passive look at what a headless peer turn would run (issue #32,
stage 2A, agreed on agent-bus thread t-606fcd, P4).

It runs no agent turn and contacts nothing: no `codex mcp list`, no `copilot mcp list`, no
network.  (`doctor --live`, ``live`` below, is the active check the launch gate needs: #32,
t-b8903b.)  Per participant it shows the executable a turn would launch and its version (the
cached `--version` probe `agents` uses too), the adapter recipe, and the isolation flags a turn
asks for.  Write and MCP isolation are reported as *inconclusive*: a requested flag isn't
evidence that the CLI enforces it.  Only a controlled live test with a positive control can
show that, and it ships later with `doctor --live` and the launch gate.  A check that fails
here (one a turn's own pre-launch checks would refuse) is reported separately.

Codex's MCP servers are read from its configuration files, never from the CLI.  When a
source Codex could load can't be accounted for (a file that can't be read, configuration
that outranks agent-bus's overrides and isn't interpreted), the inventory is marked
incomplete, and so ineligible for the future launch gate.
"""

from __future__ import annotations

import functools
import hashlib
import itertools
import json
import os
import stat
import re
import sys
import time
from pathlib import Path

from . import peers
from .provenance import printable
from .config import Config
from .peers import (ADAPTERS, CODEX_FEATURES_OFF, PeerSetupError, _codex_overrides, _codex_split_profile,
                    _codex_value, _config_key, _repo_dirs, cli_identity)

INCONCLUSIVE = "inconclusive"
FAILED = "failed"
WAIVED = "waived"

# Why a requested flag isn't evidence.
WHY_INCONCLUSIVE = ("no controlled test with a positive control has shown the CLI "
                    "enforcing it for this launch configuration")

# Codex configuration files outside CODEX_HOME (codex 0.172.0's config loader).  The system
# config.toml is read like the user's.  managed_config.toml and requirements.toml are a
# managed layer and constraints that outrank agent-bus's `-c` overrides (they could turn a
# server or plugins back on), and doctor doesn't interpret them.
CODEX_SYSTEM_CONFIG = Path("/etc/codex/config.toml")
CODEX_MANAGED = (Path("/etc/codex/managed_config.toml"), Path("/etc/codex/requirements.toml"))
# On macOS, Codex also takes a managed config and requirements from forced managed preferences
# (MDM): the com.openai.codex domain's config_toml_base64 and requirements_toml_base64, read with
# CFPreferencesAppValueIsForced, so ordinary user defaults never count (codex-rs/config/src/loader/
# macos.rs, the same at openai/codex@e238de1bcd1053af0d24da373a37391f5dd4df63 (0.175.0) and
# @58a34cdec07973026e933ce8ee6d436df11d22b9 (0.177.3)).  Forced values come from a configuration
# profile in /Library/Managed Preferences (MDM_DIR), machine-wide or per user: doctor doesn't
# interpret one, so a com.openai.codex profile there refuses the launch, as Claude's does.
MACOS = sys.platform == "darwin"
CODEX_MDM_DOMAIN = "com.openai.codex.plist"
# Codex also loads a workspace-managed config bundle for some ChatGPT sign-ins, from a cache or
# fetched at launch, and it can define MCP servers.  Codex 0.175.0 fetches it only for a sign-in
# whose plan needs managed config (openai/codex@e238de1bcd1053af0d24da373a37391f5dd4df63, the commit tag rust-v0.175.0 points at:
# cloud-config/src/chatgpt.rs ``ChatGptSource::auth`` and ``plan_requires_managed_config``:
# business-like, education-like, enterprise and sci plans; 0.177.3 adds the business-like
# hc_consumption, law and finserv, protocol/src/account.rs), or for a ``config_server`` in
# /etc/codex/requirements.toml (a managed file, never interpreted here).  So it is ruled out
# (t-b8903b) for an API-key sign-in, or a ChatGPT one whose plan claim is one of these, read
# from CODEX_HOME/auth.json alone: no network, and no token or other field of it kept.  Team,
# self-serve business, unknown or missing plans, and any other way of signing in, aren't ruled
# out.  Nor is it while the turn's environment has CODEX_ACCESS_TOKEN (a command turn's never
# does: it is scrubbed): Codex can sign in with that (a personal access token or an agent
# identity, each with a plan of its own) ahead of the stored sign-in, as its login policy allows
# (login/src/auth/manager.rs, t-e2a73d codex-1); CODEX_API_KEY, which can come first, is an API
# key, which loads none.  Nor while it has a variable that selects workload identity
# (CODEX_WORKLOAD_IDENTITY_ENV: login/src/auth/workload_identity.rs ``has_marker``, read with
# ``var_os``, so set counts even when empty): ``shared_from_auth_config`` then installs that
# identity as the sign-in before auth.json's (manager.rs ``with_initial_external_auth``), and it
# can be a ChatGPT workspace principal with a plan of its own (antigravity-2 on PR #429; the
# same at 0.175.0 and 0.177.3).  And the plan isn't always the ID token's: after a workspace
# switch auth.json keeps the old ID token beside the new workspace's access token and
# ``tokens.account_id``, and Codex then takes the plan from the access token
# (login/src/auth/manager/workspace_switching.rs ``selected_workspace_tokens``, whenever
# ``account_id`` differs from the ID token's ``chatgpt_account_id``; ``account_plan_type`` reads
# through it).  So a sign-in whose two differ isn't ruled out, whatever its ID token says
# (antigravity-1 on PR #429; the same at 0.175.0 and 0.177.3): the access token is never read
# here.  Codex refreshes a due token at startup, before it fetches the bundle
# (login/src/auth/manager.rs ``proactive_refresh_reason``), and a refresh can bring a new plan
# claim: the worker reads auth.json again after every launch the gate let through on a ChatGPT
# plan (``codex_sign_in_recheck``, #337, t-83439a) and fails a turn whose sign-in no longer rules
# the bundle out before its output is used.  By then the bundle's MCP servers may already have
# started: the recheck limits the exposure to that one turn, it doesn't prevent it.
# 0.179.0 (openai/codex@def35dcf1e9d26e96d542cbe87d9db15d088cb6b) can keep a second ChatGPT login
# in the same store ("saved accounts": the chatgpt_account_switching feature, off by default;
# login/src/auth/storage.rs and its new saved_sessions module, which the upgrade check watches by
# directory).  The file's root is still the sign-in a turn uses, whether the feature is on or off
# (``AuthDocument``: the active login flattened at the root, the inactive one under
# ``other_sessions``; storage.rs ``load_active``), so the read above is of the right login, and
# a refresh rewrites it there if that login is still the active one when the refresh commits
# (login/src/auth/storage_commit.rs ``rotate_grant``: one that has become inactive meanwhile is
# rewritten under ``other_sessions`` and the refresh fails).  An inactive
# login's bundle is fetched only to log that account out (cloud-config/src/bundle_loader.rs
# ``saved_account_config_bundle_loader``, from the app-server's account logout alone:
# app-server/src/config_manager.rs ``load_account_logout_config``), under the
# same plan test (chatgpt.rs ``managed_config_eligible``), uncached, and never as a turn's
# config.  0.180.0 (openai/codex@cc8ab2ea5654c15673ca3095fee461c88429a0c3) leaves all of that as it
# was: cloud-config/src/, manager.rs, workspace switching, workload identity and the plan types are
# identical, and the loader has the same callers.  In storage.rs and storage_commit.rs only the
# keyring and "auto" stores and an interactive sign-in change (``load_document_for_sign_in``), never
# the "file" store required here.  Its new ``FeaturePolicy`` drops requests to turn a feature on,
# never a ``false`` (config/src/feature_policy.rs ``blocked_request``), so CODEX_FEATURES_OFF holds.
# Project layers can come from further up than before (peers._repo_dirs).
# Only for the codex builds whose sign-in and cloud loading were read in their source (codex-3
# on #331): a new version is never assumed to behave the same, so it needs
# its own reading of that source and an entry here.  docs/probes/codex_upgrade_check.py diffs
# CODEX_CLOUD_SOURCES between a release and a verified build to start that reading, and the
# README's "Upgrading Codex" lists the checks an entry needs; neither adds one by itself.
CODEX_PLANS_WITHOUT_CLOUD_CONFIG = frozenset({"free", "go", "plus", "pro", "prolite", "promax"})
# The variables that make Codex sign in with a workload identity ahead of auth.json
# (workload_identity.rs ``ProcessEnvironment::has_marker``; their names in
# protocol/src/shell_environment.rs).  SPIFFE_ENDPOINT_SOCKET and
# OPENAI_WORKLOAD_IDENTITY_CONTEXT are read too, but select nothing by themselves.
CODEX_WORKLOAD_IDENTITY_ENV = ("OPENAI_FEDERATION_RULE_ID", "OPENAI_IDENTITY_TOKEN_FILE",
                               "OPENAI_IDENTITY_TOKEN_SOURCE", "OPENAI_SPIFFE_AUDIENCE", "OPENAI_SPIFFE_ID")
CODEX_CLOUD_VERIFIED = {
    # `codex --version` line: the source read for it.
    "codex-cli 0.175.0": "openai/codex@e238de1bcd1053af0d24da373a37391f5dd4df63 (tag rust-v0.175.0)",
    "codex-cli 0.177.3": "openai/codex@58a34cdec07973026e933ce8ee6d436df11d22b9 (tag rust-v0.177.3)",
    "codex-cli 0.179.0": "openai/codex@def35dcf1e9d26e96d542cbe87d9db15d088cb6b (tag rust-v0.179.0)",
    "codex-cli 0.180.0": "openai/codex@cc8ab2ea5654c15673ca3095fee461c88429a0c3 (tag rust-v0.180.0)",
}
# The codex source the reasoning above rests on (paths under codex-rs/), each with what it decides
# and the names in it the reasoning cites.  docs/probes/codex_upgrade_check.py compares these (and
# every other source file under its WATCHED directories) between a new release's commit and a
# verified one's, so a Codex upgrade starts from the diff instead of a fresh reading (#32).  A file
# that moved upstream keeps its entry, with a tuple of paths, newest first, so a comparison with
# any verified build finds it.  Change this list with the reasoning it supports.
CODEX_CLOUD_SOURCES = (
    ("cloud-config/src/chatgpt.rs", "which ChatGPT sign-ins fetch the bundle",
     ("fn plan_requires_managed_config", "uses_codex_backend", "fn managed_config_eligible")),
    ("cloud-config/src/bundle_loader.rs", "config_server (requirements.toml) or ChatGPT as the source",
     ("pub async fn managed_config_bundle_loader_for_storage", "config_server",
      "pub fn saved_account_config_bundle_loader")),
    ("app-server/src/config_manager.rs", "the one caller of the saved-account loader: an account logout",
     ("saved_account_config_bundle_loader", "fn load_account_logout_config")),
    ("cloud-config/src/config_server.rs", "the config_server source", ()),
    ("cloud-config/src/service.rs", "the bundle at startup: cached or fetched", ("fn load_startup_bundle",)),
    ("cloud-config/src/cache.rs", "the cached bundle", ()),
    ("login/src/auth/manager.rs", "login policy (environment tokens ahead of auth.json), refresh at startup, plan",
     ("CODEX_ACCESS_TOKEN", "CODEX_API_KEY", "fn proactive_refresh_reason", "fn account_plan_type")),
    ("login/src/auth/storage.rs", "auth.json and cli_auth_credentials_store",
     ("auth_mode", "mod saved_sessions", "fn load_active")),
    ("login/src/auth/storage_commit.rs", "which login of auth.json a turn loads, and a refresh rewrites",
     ("fn rotate_grant", "fn saved_accounts_enabled")),
    ("login/src/auth/manager/workspace_switching.rs", "the plan after a workspace switch: the access token's",
     ("fn selected_workspace_tokens", "chatgpt_plan_type", "chatgpt_account_id")),
    ("login/src/auth/workload_identity.rs", "a workload identity as the sign-in, and what selects it",
     ("fn has_marker", "fn from_process_config", "fn is_workload_identity_selected")),
    ("protocol/src/shell_environment.rs", "the names of the variables that select a workload identity",
     CODEX_WORKLOAD_IDENTITY_ENV),
    ("login/src/token_data.rs", "the ID token's plan and account claims",
     ("https://api.openai.com/auth", "chatgpt_plan_type", "chatgpt_account_id")),
    ("protocol/src/account.rs", "the plan types and their names",
     ("pub enum PlanType", "fn is_business_like", "fn is_education_like")),
    ("protocol/src/auth.rs", "the ID token's plan claim, by name, to a plan type",
     ("fn from_raw_value", "pub enum KnownPlan")),
    ("exec/src/lib.rs", "how `codex exec` sets up the bundle loader and its auth",
     ("managed_config_bundle_loader_for_storage", "bootstrap_auth_config")),
    ("core/src/config/auth_keyring.rs", "the auth settings `codex exec` gives the loader (store, base URL)",
     ("pub fn bootstrap_auth_config",)),
    ("config/src/config_requirements.rs", "requirements.toml's config_server and credential store fields",
     ("config_server", "cli_auth_credentials_store")),
    ("config/src/loader/mod.rs", "config layers: requirements.toml and the cloud bundle's",
     ("cloud_config_bundle", "requirements.toml")),
    ("config/src/loader/managed_requirements.rs", "where requirements layers are read from",
     ("fn load_requirements_from_sources", "system_requirements_toml_file_with_overrides")),
    # New in 0.180.0 (#447).
    ("config/src/feature_policy.rs", "which feature settings are dropped: never one turned off",
     ("fn blocked_request", "Some(false)")),
    ("git-utils/src/trust.rs", "the project root, so which project config layers can load (peers._repo_dirs)",
     ("fn find_checkout", "fn discover_git_checkout")),
)
CODEX_CLOUD_CONFIG = ("workspace-managed cloud config (loaded for some ChatGPT sign-ins, possibly fetched at launch) "
                      "isn't ruled out")


def _regular_file(f: Path, unaccounted: list[str], label: str) -> bool:
    """Whether ``f`` is a regular file to read; anything else there, or a path that can't be
    checked, is a source that isn't accounted for."""
    import stat
    try:
        st = f.stat()
    except FileNotFoundError:
        return False
    except OSError as e:
        unaccounted.append(f"{label} {f} can't be checked ({type(e).__name__})")
        return False
    if not stat.S_ISREG(st.st_mode):
        unaccounted.append(f"{label} {f} isn't a regular file")
        return False
    return True


def codex_home(ad: peers.CodexAdapter) -> str | None:
    """The CODEX_HOME a turn of ``ad``'s participant runs with, as its launch environment gives
    it (its configured CODEX_HOME or env, else the worker's); None when that environment has
    neither CODEX_HOME nor HOME."""
    if ad.home:
        return str(ad.home)
    home = ad.config.effective_env(ad.participant, "CODEX_HOME")
    if home:
        return home
    user = ad.config.effective_env(ad.participant, "HOME")
    return os.path.join(user, ".codex") if user else None


# A `-c` key doctor can read: a plain dotted path, no quoting, no empty segment.
_BARE_PATH = re.compile(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*")
# Top-level keys a `-c` override may set that change which MCP servers load, and that doctor
# doesn't model.
_CODEX_UNMODELLED = ("profile", "profiles", "project_root_markers", "features")


def _name(value: object) -> str:
    return value if isinstance(value, str) else repr(value)


def turn_env(ad: peers.Adapter, commands: bool) -> dict[str, str]:
    """The environment ``ad``'s turn gets, as ``Adapter.run`` builds it: the worker's, the
    participant's own on top, without the credentials a turn that runs commands must not see
    (t-6e9285 codex-1), and without ``drop_env``."""
    merged = {**os.environ, **ad.child_env()}
    if commands:
        merged = peers.scrubbed(merged, ad.model_auth_keep())
    return {k: v for k, v in merged.items() if k not in ad.drop_env}


def codex_cloud_config(home: str | None, stores: list | tuple = (), version: str | None = None,
                       access_token_env: bool = False, workload_identity_env: list | tuple = ()) -> dict:
    """Whether a Codex turn with ``home`` as CODEX_HOME can load a workspace-managed cloud config
    (see CODEX_PLANS_WITHOUT_CLOUD_CONFIG): {"excluded": bool, "basis": {"auth": ..., "plan": ...}
    when excluded, "why": a reason when not}.  ``stores``: every ``cli_auth_credentials_store``
    any layer the turn could load sets (a project layer loads only if trusted, so each counts):
    all must be "file", the default, which keeps the sign-in in auth.json.  ``version``: the CLI's
    `--version` line, which must be in CODEX_CLOUD_VERIFIED.  ``access_token_env``: the turn's
    environment has a non-empty CODEX_ACCESS_TOKEN, which Codex signs in with instead.
    ``workload_identity_env``: the variables of CODEX_WORKLOAD_IDENTITY_ENV the turn's environment
    has, set to anything: Codex then signs in with a workload identity instead.  A ChatGPT login
    counts only while its selected workspace (``tokens.account_id``) is the account its ID token
    describes: otherwise Codex takes the plan from the access token (a workspace switch)."""
    import base64
    import json
    if version not in CODEX_CLOUD_VERIFIED:
        return {"excluded": False, "why": f"how {_name(version or 'this codex')} loads it hasn't been checked "
                                          "against its source (doctor.CODEX_CLOUD_VERIFIED)"}
    if access_token_env:
        return {"excluded": False, "why": "the turn's environment has CODEX_ACCESS_TOKEN, which Codex can sign in "
                                          "with ahead of auth.json"}
    if workload_identity_env:
        return {"excluded": False, "why": f"the turn's environment has {_name(sorted(workload_identity_env)[0])}, "
                                          "which makes Codex sign in with a workload identity ahead of auth.json"}
    other = [x for x in stores if x != "file"]
    if other:
        return {"excluded": False, "why": f"cli_auth_credentials_store is {_name(other[0])!r} in a layer the turn "
                                          "could load, so its sign-in may not come from auth.json"}
    if home is None or not os.path.isabs(home):
        return {"excluded": False, "why": "the turn's CODEX_HOME isn't known as an absolute path"}
    f = Path(home) / "auth.json"
    problems: list[str] = []
    if not _regular_file(f, problems, "sign-in"):
        return {"excluded": False, "why": problems[0] if problems else f"no sign-in file {f}"}
    try:
        data = json.loads(f.read_text())
    except (OSError, UnicodeError, ValueError) as e:
        return {"excluded": False, "why": f"{f} can't be read ({type(e).__name__})"}
    mode = data.get("auth_mode") if isinstance(data, dict) else None
    if mode == "apikey":
        return {"excluded": True, "basis": {"auth": "apikey", "plan": None}}
    if mode != "chatgpt":
        return {"excluded": False, "why": f"its sign-in mode ({_name(mode)!r}) isn't an API key or a ChatGPT login"}
    plan = None
    switched = True  # until the ID token is read and describes the selected workspace
    try:
        payload = data["tokens"]["id_token"].split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        auth = claims.get("https://api.openai.com/auth", {})
        plan = auth.get("chatgpt_plan_type")
        # Codex compares the two as optional strings (``selected_workspace_tokens``): both absent
        # is the same account; anything else than a string or nothing isn't a sign-in it loads.
        selected, described = data["tokens"].get("account_id"), auth.get("chatgpt_account_id")
        switched = not (selected == described and isinstance(selected, (str, type(None))))
    except (KeyError, IndexError, TypeError, AttributeError, ValueError):
        pass
    if switched:
        return {"excluded": False, "why": "its selected workspace isn't the account its ID token describes (a "
                                          "workspace switch), so Codex takes its plan from the access token, "
                                          "which isn't read here"}
    if isinstance(plan, str) and plan in CODEX_PLANS_WITHOUT_CLOUD_CONFIG:
        return {"excluded": True, "basis": {"auth": "chatgpt", "plan": plan}}
    shown = plan if isinstance(plan, str) and re.fullmatch(r"[a-z0-9_]{1,40}", plan) else "unknown"
    return {"excluded": False, "why": f"its ChatGPT plan ({shown}) may load a workspace-managed config"}


def codex_sign_in_recheck(home: str | None, basis: dict, version: str | None) -> str | None:
    """After a launch the gate let through because ``home``'s auth.json showed a ChatGPT plan that
    loads no cloud config (``basis``, from ``codex_cloud_config``), read that auth.json again
    (#337, t-83439a): None while it still rules the bundle out on such a plan (a refresh that
    kept the plan personal), else why it no longer can.  One local read; the turn's other
    inputs (its layers' credential stores, CODEX_ACCESS_TOKEN, the CLI version) were fixed at
    launch."""
    now = codex_cloud_config(home, version=version)
    if now["excluded"] and now["basis"]["auth"] == "chatgpt":
        return None
    was = f"ChatGPT plan {_name(basis.get('plan'))} at launch"
    if now["excluded"]:  # an API key now: not the sign-in the turn started with
        return f"its sign-in changed during the turn ({was}, an API key after it)"
    return f"its sign-in changed during the turn ({was}): {now['why']}"


# ------------------------------------------------------------------ Claude's policy sources (#32)

# What can change a Claude peer turn's tools, MCP servers or hooks besides its own flags (#32,
# agreed on agent-bus thread t-3d0f71, P4), as Claude Code 2.1.345 reads it:
# - managed settings, which outrank everything, agent-bus's --settings included: the files below;
#   a managed-mcp.json, while present (even empty), makes --strict-mcp-config an error and gives
#   the organization's servers to every session;
# - server-managed settings, which an organization delivers to a Team or Enterprise sign-in (or a
#   console API key) at launch, cached as remote-settings.json in the config directory: only a
#   personal claude.ai plan rules them out, read from the config directory's .claude.json
#   (``oauthAccount.organizationType``) and, where Claude Code keeps it in a file, its
#   .credentials.json (``claudeAiOauth.subscriptionType``); no token is read or kept;
# - any other way of signing in (an API key or token, a gateway's base URL, Bedrock, Vertex or
#   Foundry, an apiKeyHelper): not ruled out in this first slice, so refused;
# - the user's settings.json (its keys but the cosmetic ones below) and its enabled plugins, by
#   the content of the parts a turn can use (CLAUDE_PLUGIN_INERT_KEYS): part of the launch's
#   fingerprint, so a change needs a new live check; and each turn's system/init must list no
#   other plugin (``ClaudeAdapter.plugins_problem``) but claude.ai's synced ones, which Claude
#   Code fetches anew as each session starts (a folder rewritten under a check, live 2026-12-12),
#   so no fingerprint taken before a launch can hold them: as before, only what the turn's own
#   checks pin (its tools, MCP servers, hooks off, permission mode) bounds them.
CLAUDE_MANAGED_DIR = Path("/Library/Application Support/ClaudeCode") if MACOS else Path("/etc/claude-code")
CLAUDE_MANAGED = ("managed-settings.json", "managed-mcp.json", "managed-settings.d")
# macOS MDM delivers managed settings as a configuration profile (codex-3 on PR #347): the
# com.anthropic.claudecode preference domain, machine-wide or per user.
MDM_DIR = Path("/Library/Managed Preferences")
CLAUDE_MDM_DOMAIN = "com.anthropic.claudecode.plist"


def mdm_profiles(domain: str, what: str) -> list[str]:
    """Why the gate refuses for a ``domain`` profile among macOS managed preferences: one for each
    profile there, machine-wide or per user, and one for anything that can't be looked at (a
    directory or profile whose stat fails other than as missing); [] if there's none.  Only a
    missing path counts as absent: a failed lookup never does (codex-1 on #383)."""
    found: list[str] = []

    def unreadable(path: Path, e: OSError) -> str:
        return f"macOS managed preferences ({path}) can't be read ({type(e).__name__})"

    try:
        entries = list(os.scandir(MDM_DIR))
    except FileNotFoundError:
        return found
    except OSError as e:
        return [unreadable(MDM_DIR, e)]
    dirs = [MDM_DIR]
    for entry in entries:
        try:
            mode = os.lstat(entry.path).st_mode
            if stat.S_ISDIR(mode):
                dirs.append(Path(entry.path))
            elif stat.S_ISLNK(mode):
                # Where it leads isn't followed or interpreted (codex-2 on #383).
                found.append(f"macOS managed preferences ({entry.path}) is a symlink")
        except FileNotFoundError:
            continue
        except OSError as e:
            found.append(unreadable(Path(entry.path), e))
    for d in dirs:
        f = d / domain
        try:
            os.lstat(f)
        except FileNotFoundError:
            continue
        except OSError as e:
            found.append(unreadable(f, e))
            continue
        found.append(f"{what} from MDM ({f}) outrank agent-bus's own")
    return found
# Settings that run a command of the user's (codex-4 on PR #347): apiKeyHelper, otelHeadersHelper
# and any other ``*Helper``, and the cloud credential commands (awsAuthRefresh is off in every
# turn's own settings).  Refused: a check can't see what such a command does.
CLAUDE_COMMAND_SETTINGS = ("awsCredentialExport", "gcpAuthRefresh")
# Where else plugins could come from than the config directory's own list (codex-7 on PR #347).
CLAUDE_PLUGIN_ENV = ("CLAUDE_CODE_PLUGIN_DIRS", "CLAUDE_CODE_PLUGIN_CACHE_DIR", "CLAUDE_CODE_PLUGIN_SEED_DIR",
                     "CLAUDE_CODE_PLUGIN_MCPB_DIR")
CLAUDE_PERSONAL_PLANS = frozenset({"claude_pro", "claude_max"})
CLAUDE_PERSONAL_SUBSCRIPTIONS = frozenset({"pro", "max"})
CLAUDE_AUTH_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_BASE_URL",
                   "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")
# User settings that change how a session looks, never its tools, servers, hooks or sign-in.
CLAUDE_COSMETIC = frozenset({"effortLevel", "theme", "model", "outputStyle", "statusLine", "spinnerTipsEnabled",
                             "spinnerTipsOverride", "spinnerVerbs", "cleanupPeriodDays", "includeCoAuthoredBy",
                             "includeGitInstructions", "feedbackSurveyRate", "autoUpdatesChannel",
                             "prefersReducedMotion", "alwaysThinkingEnabled", "language", "viewMode"})


def claude_config_dir(ad: peers.ClaudeAdapter) -> tuple[str | None, str | None]:
    """(the config directory, its .claude.json) a turn of ``ad``'s participant reads, from its
    launch environment: CLAUDE_CONFIG_DIR and the .claude.json in it, else ~/.claude and
    ~/.claude.json."""
    env = {**os.environ, **ad.child_env()}
    if env.get("CLAUDE_CONFIG_DIR"):
        d = os.path.expanduser(env["CLAUDE_CONFIG_DIR"])
        return (d, os.path.join(d, ".claude.json")) if os.path.isabs(d) else (None, None)
    home = env.get("HOME")
    if not home or not os.path.isabs(home):
        return None, None
    return os.path.join(home, ".claude"), os.path.join(home, ".claude.json")


def claude_config_dir_problem(ad: peers.ClaudeAdapter) -> str | None:
    """Why ``claude_config_dir`` has no answer: the turn, started in another directory, would read
    a relative one elsewhere (codex-6 on PR #347)."""
    env = {**os.environ, **ad.child_env()}
    for k in ("CLAUDE_CONFIG_DIR", "HOME"):
        v = env.get(k)
        if v:
            return None if os.path.isabs(os.path.expanduser(v)) else (
                f"{k} {_name(v)!r} is relative, so which settings and sign-in a turn reads depends on its directory")
        if k == "HOME":
            return "it has no config directory (neither CLAUDE_CONFIG_DIR nor HOME is set)"
    return None


def _json_file(path: str, unaccounted: list[str], label: str, required: bool = False) -> dict | None:
    """``path``'s JSON object; None when it's absent (an unaccounted source if ``required``), and
    an unaccounted source when it can't be read or isn't an object."""
    f = Path(path)
    if not _regular_file(f, unaccounted, label):
        if required and not os.path.lexists(f):
            unaccounted.append(f"{label} {f} is missing")
        return None
    try:
        data = json.loads(f.read_text())
    except (OSError, UnicodeError, ValueError) as e:
        unaccounted.append(f"{label} {f} can't be read ({type(e).__name__})")
        return None
    if not isinstance(data, dict):
        unaccounted.append(f"{label} {f} isn't a JSON object")
        return None
    return data


def claude_sign_in(config_dir: str | None, account_file: str | None) -> dict:
    """The sign-in a Claude turn uses, from its config directory alone (CLAUDE_PERSONAL_PLANS):
    {"basis": {"auth": "claude.ai", "plan", "subscription"} or None, "why": a reason when None}."""
    why: list[str] = []
    account = _json_file(account_file, why, "its account file", required=True) if account_file else None
    if account_file is None:
        why.append("its config directory isn't known (CLAUDE_CONFIG_DIR or HOME unset or relative)")
    oauth = (account or {}).get("oauthAccount")
    plan = oauth.get("organizationType") if isinstance(oauth, dict) else None
    if not isinstance(plan, str):  # malformed state is refused, never an exception (codex-9 on PR #347)
        plan = None
    if account is not None and plan not in CLAUDE_PERSONAL_PLANS:
        why.append(f"its claude.ai sign-in isn't on a personal plan ({_name(plan) if plan else 'none recorded'}): "
                   "an organization's server-managed settings could apply")
    sub = None
    if config_dir:
        creds = _json_file(os.path.join(config_dir, ".credentials.json"), why, "its credentials file")
        if creds is not None:
            stored = creds.get("claudeAiOauth") if isinstance(creds.get("claudeAiOauth"), dict) else {}
            sub = stored.get("subscriptionType")
            sub = sub if isinstance(sub, str) else None
            if sub not in CLAUDE_PERSONAL_SUBSCRIPTIONS:
                why.append(f"its stored claude.ai sign-in isn't a personal subscription ({_name(sub)})")
    if why:
        return {"basis": None, "why": "; ".join(why)}
    return {"basis": {"auth": "claude.ai", "plan": plan, "subscription": sub}, "why": None}


# What of an enabled plugin counts in a Claude launch's fingerprint (#32, t-e886b1 item 2): its
# content, not its version or commit, less the parts a peer turn can't use.  Claude Code 2.1.345,
# live probe 2026-12-12 (docs/probes/claude_plugin_probe.py): a plugin loaded into a turn with
# agent-bus's own flags (``ClaudeAdapter.invocation``) and a positive control without them showed
# - command hooks and a hooks module (``hooks/``, manifest ``hooks``) never run: disableAllHooks
#   turns both off (the control ran each, a wildcard module hook included);
# - its MCP servers (``.mcp.json``, manifest ``mcpServers``) never start: --strict-mcp-config;
# - its skills and commands are listed but can't be used: a turn has no Skill tool (the init
#   check refuses one), and agent-bus's prompts and check-ins never start with "/";
# - but its ``settings.json`` (the ``agent`` key) still sets the main thread's agent, whose
#   prompt and tool list applied, and a forced output style applied: those, and every other part
#   (agents, output styles, themes, workflows, LSP servers, monitors, ``bin/``, any other file),
#   stay in, by content.
# A plugin with LSP servers, monitors or ``bin/`` keeps every file in: a process of those could
# run any of them.  Metadata (version, description, README, LICENSE) and Claude Code's own
# ``.in_use`` bookkeeping never count.
CLAUDE_PLUGIN_INERT_KEYS = frozenset({"hooks", "mcpServers", "skills", "commands"})
CLAUDE_PLUGIN_INERT_FILES = frozenset({"hooks", "skills", "commands", ".mcp.json"})
CLAUDE_PLUGIN_METADATA = frozenset({"name", "version", "description", "author", "homepage", "repository", "license",
                                    "keywords", "category", "tags", "source", "icon", "$schema"})
CLAUDE_PLUGIN_UNREAD_FILES = frozenset({"README.md", "README", "LICENSE", "LICENSE.md", "LICENSE.txt"})
CLAUDE_PLUGIN_EXECUTOR_KEYS = frozenset({"lspServers", "monitors"})
CLAUDE_PLUGIN_EXECUTOR_FILES = frozenset({".lsp.json", "monitors", "bin"})
CLAUDE_PLUGIN_MAX_FILES = 20_000


def _kept(obj: dict | None) -> dict | None:
    """A plugin manifest or marketplace entry less its metadata and the parts a turn can't use."""
    if not isinstance(obj, dict):
        return None
    return {k: v for k, v in obj.items() if k not in CLAUDE_PLUGIN_METADATA | CLAUDE_PLUGIN_INERT_KEYS}


def _declared_paths(obj: object):
    """Every plugin-relative path a manifest value names ("./x", "${CLAUDE_PLUGIN_ROOT}/x")."""
    if isinstance(obj, str):
        s = obj.replace("${CLAUDE_PLUGIN_ROOT}", ".")
        if s.startswith(("./", "../")) or s in (".", ".."):
            yield os.path.normpath(s)
        else:
            for word in s.split():
                if word.startswith(("./", "../")):
                    yield os.path.normpath(word)
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _declared_paths(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _declared_paths(v)


def _marketplaces(config_dir: str, unaccounted: list[str]) -> dict:
    data = _json_file(os.path.join(config_dir, "plugins", "known_marketplaces.json"), unaccounted,
                      "its marketplace list")
    return data or {}


def _marketplace_entry(markets: dict, market: str, name: str, unaccounted: list[str]) -> tuple[dict | None, str | None]:
    """(the plugin's entry in its marketplace's catalog, the folder it loads from when that
    marketplace is a local directory, where Claude Code loads it in place)."""
    m = markets.get(market)
    if not isinstance(m, dict) or not isinstance(m.get("installLocation"), str):
        return None, None
    loc = m["installLocation"]
    catalog = _json_file(os.path.join(loc, ".claude-plugin", "marketplace.json"), unaccounted,
                         f"marketplace {_name(market)}'s catalog")
    entries = (catalog or {}).get("plugins")
    entry = next((e for e in entries if isinstance(e, dict) and e.get("name") == name), None) \
        if isinstance(entries, list) else None
    src = m.get("source") if isinstance(m.get("source"), dict) else {}
    root = None
    if src.get("source") == "directory" and entry is not None and isinstance(entry.get("source"), str):
        root = os.path.normpath(os.path.join(loc, entry["source"]))
    return entry, root


def _file_digest(path: str, st: os.stat_result) -> str:
    key = (path, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    hit = _FILE_DIGESTS.get(key)
    if hit is None:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
        hit = _FILE_DIGESTS[key] = h.hexdigest()
    return hit


_FILE_DIGESTS: dict = {}


def claude_plugin_parts(pid: str, root: str | None, entry: dict | None, unaccounted: list[str]) -> dict:
    """The parts of plugin ``pid`` (installed at ``root``, with its marketplace ``entry``) that
    count in a launch's fingerprint, each by digest: "manifest" and "marketplace entry" (as
    ``_kept`` leaves them) and each top-level file or folder of ``root`` but the inert ones, as
    "./<name>" (see CLAUDE_PLUGIN_INERT_KEYS).  What can't be read is unaccounted for, never left out."""
    label = f"enabled plugin {_name(pid)}"
    if not root or not os.path.isabs(root) or not os.path.isdir(root) or os.path.islink(root):
        unaccounted.append(f"{label}'s folder can't be found ({_name(root) if root else 'none recorded'})")
        return {}
    manifest = _json_file(os.path.join(root, ".claude-plugin", "plugin.json"), unaccounted, f"{label}'s manifest")
    declared = {**(_kept(entry) or {}), **(_kept(manifest) or {})}
    paths = list(_declared_paths(declared))
    if any(p.split(os.sep)[0] == ".." for p in paths):
        unaccounted.append(f"{label} names files outside its folder")
    executors = bool(CLAUDE_PLUGIN_EXECUTOR_KEYS & set(declared)) or any(
        os.path.lexists(os.path.join(root, f)) for f in CLAUDE_PLUGIN_EXECUTOR_FILES)
    # A part kept in can't live in a folder left out: then nothing is left out (fail closed).
    inert = set() if executors or any(p.split(os.sep)[0] in CLAUDE_PLUGIN_INERT_FILES for p in paths) \
        else set(CLAUDE_PLUGIN_INERT_FILES | CLAUDE_PLUGIN_UNREAD_FILES)
    parts: dict = {}
    if manifest is not None:
        parts["manifest"] = _json_digest(_kept(manifest))
    if entry is not None:
        parts["marketplace entry"] = _json_digest(_kept(entry))
    files: dict[str, list] = {}
    count = 0
    real_root = os.path.realpath(root)
    unreadable: list[str] = []

    def scan_error(e: OSError) -> None:  # codex-3 on PR #362: os.walk would skip it silently
        unreadable.append(type(e).__name__)

    try:
        for top, dirs, names in os.walk(root, onerror=scan_error):
            rel_top = os.path.relpath(top, root)
            if rel_top == ".":
                dirs[:] = [d for d in dirs if d not in inert and d != ".in_use"]
                names = [n for n in names if n not in inert]
            for d in list(dirs):  # a link to a folder is never followed: it is refused below
                if os.path.islink(os.path.join(top, d)):
                    names.append(d)
                    dirs.remove(d)
            for n in names:
                rel = os.path.normpath(os.path.join(rel_top, n))
                if rel in (os.path.join(".claude-plugin", "plugin.json"), os.path.join(".claude-plugin", "marketplace.json")):
                    continue  # the manifest counts as kept above; a catalog is its marketplace's
                full = os.path.join(top, n)
                st = os.lstat(full)
                count += 1
                if count > CLAUDE_PLUGIN_MAX_FILES:
                    unaccounted.append(f"{label} has over {CLAUDE_PLUGIN_MAX_FILES} files to fingerprint")
                    return parts
                if os.path.islink(full):
                    # Counted by what it leads to (codex-2 on PR #362): a file inside the plugin's
                    # folder, by content; anything else (a folder, outside, missing) can't be.
                    target = os.path.realpath(full)
                    if os.path.commonpath([target, real_root]) != real_root or not os.path.isfile(target):
                        unaccounted.append(f"{label} has a link ({_name(rel)}) to something outside its folder or "
                                           "not a file, whose content can't be taken in")
                        continue
                    tst = os.stat(target)
                    item = [rel, "link", os.readlink(full), _file_digest(target, tst), bool(tst.st_mode & 0o111)]
                elif os.path.isfile(full):
                    item = [rel, "file", _file_digest(full, st), bool(st.st_mode & 0o111)]
                else:
                    item = [rel, "other", st.st_mode]
                files.setdefault(rel.split(os.sep)[0], []).append(item)
    except OSError as e:
        unreadable.append(type(e).__name__)
    if unreadable:
        unaccounted.append(f"{label}'s files can't all be read ({', '.join(sorted(set(unreadable)))})")
    # Each top-level file or folder as "./<name>": apart from the manifest's and the marketplace
    # entry's own parts, which a file named like them can't stand in for (codex-1 on PR #362).
    for top, items in files.items():
        parts[f"./{top}"] = _json_digest(sorted(items))
    return parts


def _json_digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def claude_plugins(config_dir: str | None, enabled: dict, unaccounted: list[str]) -> tuple[list[dict], list[dict]]:
    """The installed plugins a Claude turn loads from ``config_dir``: the enabled ones, every
    installation (user, project or local scope), each {"id": as Claude Code's system/init names
    it, "scope", "project", "parts":
    ``claude_plugin_parts``}; and, in the same order, where each loads from and its version
    ({"id", "scope", "project", "root", "version"}), which don't count: the content does, and a turn checks the
    folder (``ClaudeAdapter.init_problem``)."""
    plugins: list[dict] = []
    about: list[dict] = []
    if not config_dir:
        return plugins, about
    on = sorted(n for n, v in enabled.items() if v)
    installed = (_json_file(os.path.join(config_dir, "plugins", "installed_plugins.json"), unaccounted,
                            "its plugin list") if on else None) or {}
    listed = installed.get("plugins") if isinstance(installed.get("plugins"), dict) else {}
    markets = _marketplaces(config_dir, unaccounted) if on else {}
    for pid in on:
        entries = listed.get(pid)
        found = [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []
        if not found:  # codex-7 on PR #347: what can't be resolved isn't taken as absent
            unaccounted.append(f"enabled plugin {_name(pid)} isn't in its installed plugin list")
        name, _, market = pid.rpartition("@")
        entry, local = _marketplace_entry(markets, market, name, unaccounted) if name else (None, None)
        for e in found:
            root = local or e.get("installPath")
            parts = claude_plugin_parts(pid, root if isinstance(root, str) else None, entry, unaccounted)
            plugins.append({"id": pid, "scope": e.get("scope"), "project": e.get("projectPath"), "parts": parts})
            about.append({"id": pid, "scope": e.get("scope"), "project": e.get("projectPath"),
                          "root": root if isinstance(root, str) else None, "version": _plugin_version(root, e)})
    return plugins, about


def _plugin_version(root: object, record: dict) -> str | None:
    """The version a plugin states (its manifest's, as Claude Code reports it; else its install
    record's): shown when it changes, never part of the fingerprint."""
    if isinstance(root, str):
        try:
            v = json.loads(Path(root, ".claude-plugin", "plugin.json").read_text()).get("version")
            if isinstance(v, str):
                return v
        except (OSError, UnicodeError, ValueError, AttributeError):
            pass
    v = record.get("version")
    return v if isinstance(v, str) else None


def claude_policy(ad: peers.ClaudeAdapter) -> dict:
    """What, besides its own flags, could change a Claude turn's tools, MCP servers or hooks
    (see CLAUDE_MANAGED_DIR): {"basis": the sign-in that rules out server-managed settings, or
    None; "settings": each user setting that counts, by digest; "plugins": the plugins a turn
    loads, by the content that counts (``claude_plugins``); "plugin_about": where each loads from
    and its version, which don't count; "unaccounted": reasons the gate refuses the launch}.
    Local reads only: no network, nothing run, no credential kept."""
    unaccounted: list[str] = []
    for name in CLAUDE_MANAGED:
        if os.path.lexists(CLAUDE_MANAGED_DIR / name):
            unaccounted.append(f"managed settings ({CLAUDE_MANAGED_DIR / name}) outrank agent-bus's own")
    if MACOS:
        unaccounted += mdm_profiles(CLAUDE_MDM_DOMAIN, "managed settings")
    where = claude_config_dir_problem(ad)
    if where:
        unaccounted.append(where)
    config_dir, account_file = claude_config_dir(ad)
    settings = (_json_file(os.path.join(config_dir, "settings.json"), unaccounted, "its user settings")
                if config_dir else None) or {}
    if config_dir and os.path.lexists(os.path.join(config_dir, "remote-settings.json")):
        unaccounted.append("server-managed settings are cached in its config directory (remote-settings.json)")
    env = {**os.environ, **ad.child_env()}
    senv = settings.get("env") if isinstance(settings.get("env"), dict) else {}
    for k in CLAUDE_AUTH_ENV:
        for where, src in (("its environment", env), ("its user settings' env", senv)):
            if str(src.get(k) or "").strip():
                unaccounted.append(f"{k} is set in {where}: only a personal claude.ai sign-in is supported so far")
    if settings.get("apiKeyHelper"):
        unaccounted.append("its user settings set apiKeyHelper: only a personal claude.ai sign-in is supported so far")
    for k in sorted(k for k in settings if k != "apiKeyHelper" and (k.endswith("Helper") or k in CLAUDE_COMMAND_SETTINGS)):
        if settings[k]:
            unaccounted.append(f"its user settings set {_name(k)}, a command Claude Code runs on its own")
    for k in CLAUDE_PLUGIN_ENV:
        for where_, src in (("its environment", env), ("its user settings' env", senv)):
            if str(src.get(k) or "").strip():
                unaccounted.append(f"{k} is set in {where_}: plugins from there aren't accounted for")
    sign_in = claude_sign_in(config_dir, account_file)
    if sign_in["basis"] is None:
        unaccounted.append(sign_in["why"])
    kept = {k: v for k, v in settings.items() if k not in CLAUDE_COSMETIC}
    enabled = settings.get("enabledPlugins") if isinstance(settings.get("enabledPlugins"), dict) else {}
    plugins, about = claude_plugins(config_dir, enabled, unaccounted)
    # Each key by digest, so a refusal can name the keys that changed.
    return {"basis": sign_in["basis"], "plugins": plugins, "plugin_about": about, "config_dir": config_dir,
            "settings": {k: _json_digest(v) for k, v in sorted(kept.items())},
            "unaccounted": list(dict.fromkeys(unaccounted))}


def claude_sign_in_recheck(ad: peers.ClaudeAdapter, basis: dict | None) -> str | None:
    """After a launch the gate let through on ``basis`` (``claude_sign_in``), read the sign-in
    again (#32, as #337 does for Codex): None while it is unchanged, else why not.  Interactive
    sessions rewrite .claude.json all the time, so one that can't be read is read again a few
    times, briefly, before it counts."""
    for attempt in range(4):
        now = claude_sign_in(*claude_config_dir(ad))
        if now["basis"] == basis:
            return None
        if "can't be read" not in (now["why"] or "") or attempt == 3:
            break
        time.sleep(0.25)
    was = f"claude.ai plan {_name((basis or {}).get('plan'))} at launch"
    return f"its sign-in changed during the turn ({was}): {now['why'] or 'another plan now'}"


# ------------------------------------------------------------------ Copilot's policy sources (#32)

# What can change a Copilot peer turn's tools, MCP servers or hooks besides its own flags, as
# Copilot CLI 1.0.127 reads it (live probes 2026-12-16, agent-bus thread t-2afcfb):
# - COPILOT_HOME (else $HOME/.copilot): settings.json, whose keys count in the launch's fingerprint
#   but for the cosmetic ones below; mcp-config.json, the user's MCP servers, by name (every turn
#   lists what it would load with `copilot mcp list` and switches each off by name, and its
#   session.mcp_servers_loaded must show every one disabled);
# - user hooks (settings.json ``hooks``, COPILOT_HOME/hooks/*.json): they run in a peer turn (live:
#   a sessionStart hook in each ran under the adapter's argv), no stream event shows it, and
#   nothing on the command line switches them off, so a launch is refused while any is set;
# - plugins (installed-plugins/, ``enabledPlugins``): they bring hooks of their own; refused;
# - another model route or a command Copilot runs for a key (COPILOT_PROVIDER_*,
#   COPILOT_PROVIDERS_CONFIG and providers.json, COPILOT_OFFLINE): refused;
# - an organization's or enterprise's policy, delivered at launch for the signed-in account
#   (server-managed, device-managed or a policy helper's settings): it can't be read before a
#   launch.  It can narrow MCP servers and permissions, but its policy hooks run in every
#   session; only each turn's own checks (every MCP server disabled, no tool outside its list)
#   and the live check's real startup bound it.  A known gap (#32).
COPILOT_COSMETIC = frozenset({
    "model", "effortLevel", "theme", "banner", "bannerStyle", "beep", "beepOnSchedule", "notifications",
    "terminalNotifications", "renderMarkdown", "inlineImages", "inlineImageLiveWindow", "mouse", "scrollbar",
    "screenReader", "stream", "tabs", "terminalProgress", "updateTerminalTitle", "footer", "companyAnnouncements",
    "compactPaste", "copyOnSelect", "commandHistoryMaxSize", "keepAlive", "editorMode", "renderHexColors",
    "defaultMode", "logLevel", "autoUpdate", "autoUpdatesChannel", "includeCoAuthoredBy", "respectGitignore",
    "contextTier", "autoTier", "fusionTier", "askUser", "copyOnCodeBlockClick", "shellShortcut"})
COPILOT_ROUTE_ENV = ("COPILOT_PROVIDER_BASE_URL", "COPILOT_PROVIDER_API_KEY_COMMAND", "COPILOT_PROVIDERS_CONFIG",
                     "COPILOT_OFFLINE")
# Machine policy hooks (GitHub's hooks reference: policy hooks on macOS and Linux), which run in
# every session and can't be suppressed (t-2afcfb).
COPILOT_POLICY_DIR = Path("/etc/github-copilot/policy.d")
# COPILOT_HOME entries that run code of the user's in a session, or widen what it may do, beside
# hooks and plugins (t-2afcfb): refused while present.
COPILOT_HOME_EXEC = (("lsp-config.json", "user language servers"), ("extensions", "user extensions"),
                     ("providers.json", "a custom model provider (it can run a key command)"),
                     ("permissions-config.json", "saved tool, path or URL approvals"),
                     ("permissions-config", "saved tool, path or URL approvals (the older file)"))
_FRONTMATTER = re.compile(r"\A---\s*\n(.*?)\n---", re.S)


def copilot_env(ad: peers.CopilotAdapter) -> dict[str, str]:
    """The environment a Copilot turn of ``ad`` runs with, its config directories anchored as the
    turn's are (``CopilotAdapter.anchored``)."""
    return ad.anchored({k: v for k, v in {**os.environ, **ad.child_env()}.items() if k not in ad.drop_env})


def copilot_home(ad: peers.CopilotAdapter) -> str | None:
    """The COPILOT_HOME a turn reads (COPILOT_HOME, else $HOME/.copilot); None when that isn't
    known as an absolute path."""
    env = copilot_env(ad)
    home = env.get("COPILOT_HOME") or (os.path.join(env["HOME"], ".copilot") if env.get("HOME") else None)
    return home if home and os.path.isabs(home) else None


def _jsonc(text: str) -> object:
    """JSON with comments and trailing commas, as Copilot reads its config files: both dropped
    outside strings only (copilot-neon-4)."""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            out.append(text[i:j + 1])
            i = j + 1
            continue
        if text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        if c in "}]":
            k = len(out) - 1
            while k >= 0 and out[k].isspace():
                k -= 1
            if k >= 0 and out[k] == ",":
                del out[k]
        out.append(c)
        i += 1
    return json.loads("".join(out))


def _jsonc_file(path: str, unaccounted: list[str], label: str) -> dict | None:
    """``path``'s JSONC object, as ``_json_file`` reads JSON."""
    f = Path(path)
    if not _regular_file(f, unaccounted, label):
        return None
    try:
        data = _jsonc(f.read_text())
    except (OSError, UnicodeError, ValueError) as e:
        unaccounted.append(f"{label} {f} can't be read ({type(e).__name__})")
        return None
    if not isinstance(data, dict):
        unaccounted.append(f"{label} {f} isn't a JSON object")
        return None
    return data


def _listing(path: Path, unaccounted: list[str], label: str) -> list[Path]:
    """The entries of folder ``path`` ([] when it's missing); anything else there (a link, a
    file) or a folder that can't be listed is unaccounted for, never taken as empty
    (copilot-neon-5)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return []
    except OSError as e:
        unaccounted.append(f"{label} {path} can't be checked ({type(e).__name__})")
        return []
    if not stat.S_ISDIR(st.st_mode):
        unaccounted.append(f"{label} {path} isn't a folder")
        return []
    try:
        return sorted(path.iterdir())
    except OSError as e:
        unaccounted.append(f"{label} {path} can't be listed ({type(e).__name__})")
        return []


COPILOT_TOKEN_ENV = ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")


def _covers(folders: list, path: str) -> bool:
    d = os.path.realpath(path)
    for f in folders:
        if isinstance(f, str) and f:
            t = os.path.realpath(os.path.expanduser(f))
            if d == t or d.startswith(t.rstrip(os.sep) + os.sep):
                return True
    return False


_SECRET_KEY = re.compile(r"token|secret|password|credential|key", re.I)


def _without_secrets(obj: object, depth: int = 0) -> object:
    """An account record of Copilot's CLI state as it is (which key, each login and host, the
    active one), less anything that could be a credential: kept whole, so switching the active
    account among stored ones is a change (copilot-neon-9 on PR #407)."""
    if depth > 6:
        return "..."
    if isinstance(obj, dict):
        return {k: _without_secrets(v, depth + 1) for k, v in obj.items() if not _SECRET_KEY.search(str(k))}
    if isinstance(obj, list):
        return [_without_secrets(v, depth + 1) for v in obj]
    return obj if isinstance(obj, (bool, int, float, type(None))) else str(obj)[:200]


def _gh_users(env: dict, raw_env: dict, unaccounted: list[str]) -> dict:
    """{host: user} of the GitHub CLI's logins (hosts.yml), which Copilot signs in with when it has
    none of its own; only the ``user`` lines are read."""
    base = env.get("GH_CONFIG_DIR") or os.path.join(env.get("XDG_CONFIG_HOME") or os.path.join(env.get("HOME", ""), ".config"),
                                                    "gh")
    raw = raw_env.get("GH_CONFIG_DIR") or raw_env.get("XDG_CONFIG_HOME")  # whichever picks the directory
    if (raw and not os.path.isabs(raw)) or not os.path.isabs(base):
        # copilot-neon-10, copilot-10 on PR #407: never taken as no login, and refused the same
        # way wherever the launch is described (anchored or not).
        unaccounted.append("the GitHub CLI's config directory isn't known as an absolute path, so its sign-in can't "
                           "be told")
        return {}
    f = Path(base) / "hosts.yml"
    if not _regular_file(f, unaccounted, "the GitHub CLI's logins"):
        return {}
    users: dict = {}
    host = None
    try:
        for line in f.read_text().splitlines():
            m = re.match(r"^([^\s#][^:]*):\s*$", line)
            if m:
                host = m.group(1).strip()[:100]
            m = re.match(r"^\s{2,4}user:\s*['\"]?([^\s'\"#]+)['\"]?\s*(?:#.*)?$", line)
            if m and host:
                users[host] = m.group(1)[:100]
    except (OSError, UnicodeError) as e:
        unaccounted.append(f"the GitHub CLI's logins {f} can't be read ({type(e).__name__})")
    return users


def copilot_state(home: str, env: dict, raw_env: dict, cwd: str | None, unaccounted: list[str]) -> tuple[bool, dict]:
    """(whether a folder Copilot trusts, config.json's ``trustedFolders``, holds agent-bus's
    snapshots, where a review's copy of its head is and where the live check makes its copies;
    the sign-in a turn uses, by account name: never a token).  In a trusted folder a copy's own
    skills and workspace configuration load (its hooks and language servers refuse the turn, its
    MCP servers are switched off by name).  A launch whose working directory ``cwd`` is trusted
    when the snapshots aren't wasn't covered by the check, and is refused (copilot-5 on PR #407);
    so are plugins recorded in config.json, and a token in the environment, which can't be bound
    to evidence without reading it (copilot-1)."""
    from . import snapshot
    data = _jsonc_file(os.path.join(home, "config.json"), unaccounted, "its CLI state") or {}
    for k, v in data.items():
        if "plugin" in str(k).lower() and v:
            unaccounted.append(f"its CLI state records plugins ({_name(k)}), which aren't accounted for yet")
    folders = [f for k in ("trustedFolders", "trusted_folders") if isinstance(data.get(k), list) for f in data[k]]
    trusted = _covers(folders, str(snapshot.root()))
    if cwd and cwd != "/" and not trusted and _covers(folders, cwd):
        unaccounted.append("Copilot trusts the turn's working directory but not agent-bus's snapshots, where the live "
                           "check runs, so the workspace configuration it would load wasn't checked")
    for k in COPILOT_TOKEN_ENV:
        if str(env.get(k) or "").strip():
            unaccounted.append(f"{k} is set in its environment: only a stored sign-in can be bound to evidence so far")
    accounts = {k: _without_secrets(v) for k, v in sorted(data.items())
                if re.search(r"user|account|login", str(k), re.I) and not _SECRET_KEY.search(str(k))}
    sign_in = {"host": env.get("COPILOT_GH_HOST") or env.get("GH_HOST") or "github.com",
               "accounts": accounts, "gh": _gh_users(env, raw_env, unaccounted)}
    return trusted, sign_in


def _present(path: Path) -> bool:
    """Whether ``path`` is there with something in it (a file that isn't empty, a folder with any
    entry), or can't be looked at: only a missing or empty one is absent."""
    try:
        if not os.path.lexists(path):
            return False
        if path.is_dir() and not path.is_symlink():
            return any(True for _ in path.iterdir())
        return path.is_symlink() or path.stat().st_size > 0
    except OSError:
        return True


def copilot_policy(ad: peers.CopilotAdapter, cwd: str | None = None) -> dict:
    """What, besides its own flags, could change a Copilot turn's tools, MCP servers or hooks (see
    COPILOT_COSMETIC): {"home": COPILOT_HOME, "settings": each user setting that counts, by
    digest; "mcp_servers": the user's MCP servers by name; "unaccounted": reasons the gate refuses
    the launch}.  Local reads only."""
    unaccounted: list[str] = []
    env = copilot_env(ad)
    home = copilot_home(ad)
    # A relative directory a turn finds its configuration or sign-in from is refused as given,
    # before any anchoring, so admission, doctor and a worker's launch all agree (copilot-10 on
    # PR #407); a turn's own launch anchors it at the checkout all the same.
    # No ``~`` expansion: an environment value is never tilde-expanded, so ``~/x`` is relative,
    # as ``CopilotAdapter.anchored`` treats it (copilot-neon-16 on PR #407).
    raw = {**os.environ, **ad.child_env()}
    for k in ("COPILOT_HOME", "HOME", "XDG_CONFIG_HOME", "GH_CONFIG_DIR"):
        if raw.get(k) and not os.path.isabs(raw[k]):
            unaccounted.append(f"{k} {_name(raw[k])!r} is relative, so which configuration or sign-in a turn reads "
                               "depends on where it starts")
    settings: dict = {}
    servers: list[str] = []
    trusted, sign_in = False, None
    if home is None:
        unaccounted.append("its COPILOT_HOME isn't known as an absolute path (COPILOT_HOME or HOME unset or relative)")
    else:
        settings = _jsonc_file(os.path.join(home, "settings.json"), unaccounted, "its user settings") or {}
        if settings.get("hooks"):
            unaccounted.append("its user settings define hooks, which run in every peer turn")
        hooks = Path(home) / "hooks"
        found = [p.name for p in _listing(hooks, unaccounted, "its user hooks folder")]
        if found:
            unaccounted.append(f"{hooks} holds user hooks ({', '.join(_name(f) for f in found[:3])}), which run in every "
                               "peer turn")
        plugins = Path(home) / "installed-plugins"
        installed = [p for p in _listing(plugins, unaccounted, "its plugins folder") if not p.name.startswith(".")]
        if installed or settings.get("enabledPlugins"):
            unaccounted.append("Copilot plugins are installed or enabled, and plugins (their hooks) aren't accounted "
                               "for yet")
        for name, what in COPILOT_HOME_EXEC:
            if _present(Path(home) / name):
                unaccounted.append(f"{Path(home) / name} holds {what}, not accounted for yet")
        # A custom agent can carry hooks of its own (its frontmatter's ``hooks``).
        agents = Path(home) / "agents"
        for f in _listing(agents, unaccounted, "its custom agents folder"):
            try:
                m = _FRONTMATTER.match(f.read_text(errors="replace")) if stat.S_ISREG(os.lstat(f).st_mode) else None
                ok = m is not None and not re.search(r"^hooks\s*:", m.group(1), re.M)
            except OSError:
                ok = False
            if not ok:
                unaccounted.append(f"custom agent {f} defines hooks, or can't be read")
        f = Path(home) / "mcp-config.json"
        data = _jsonc_file(str(f), unaccounted, "its MCP config")
        if data is not None:
            table = data.get("mcpServers", {})
            if isinstance(table, dict):
                servers = sorted(_name(k) for k in table)
            else:
                unaccounted.append(f"its MCP config {f} has no mcpServers object")
        trusted, sign_in = copilot_state(home, env, {**os.environ, **ad.child_env()}, cwd, unaccounted)
    if _present(COPILOT_POLICY_DIR):
        unaccounted.append(f"machine policy hooks may be set ({COPILOT_POLICY_DIR}), which run in every session")
    for k in COPILOT_ROUTE_ENV:
        if str(env.get(k) or "").strip():
            unaccounted.append(f"{k} is set in its environment: only GitHub's models are supported so far")
    kept = {k: v for k, v in settings.items() if k not in COPILOT_COSMETIC}
    return {"home": home, "settings": {k: _json_digest(v) for k, v in sorted(kept.items())},
            "mcp_servers": servers, "trusted": trusted, "sign_in": sign_in,
            "unaccounted": list(dict.fromkeys(unaccounted))}


# ------------------------------------------------------------------ Antigravity's policy sources (#32)
#
# Agreed on agent-bus thread t-e585fd (P3).  What, besides its own flags, could change an agy turn
# (agy 1.6.0), all under $HOME (agy reads no variable for its config directory, #286):
# - .gemini/antigravity-cli/settings.json: key by key in the fingerprint (minus AGY_COSMETIC); a
#   ``modelProvider`` (another model route) refused;
# - .gemini/config: config.json key by key, each loaded plugin by the content of its folder,
#   hooks.json; MCP servers other than agent-bus refused (``check_isolation``, whatever allow_mcp
#   says); hooks listed, though no peer turn runs them (every turn's agent has
#   ``inheritCustomizations: false``; a commands turn's names agent-bus's own plugin, #424);
# - the agent-bus MCP server agy loads, by identity and digest where it runs commands, and the
#   plugin of agent-bus's own that a commands turn's agent names (``peer_plugin``);
# - an MDM admin_settings.json (agentControls, mcpControls ...): refused, not read;
# - another model route or sign-in in the turn's environment (``route_env``): refused.
# Not covered: the account a turn signs in as (agy keeps its token in the keyring), which the
# real startup turn of `doctor --live` shows only for that run.
AGY_COSMETIC = frozenset({"model", "theme", "trustedWorkspaces", "agentViewOnStart", "renderingMode", "vimMode",
                          "keybindings", "notifications", "statusLine", "editorMode", "useAiCredits"})
AGY_ADMIN = (Path("/Library/Application Support/Antigravity/admin_settings.json") if MACOS
             else Path("/etc/antigravity/admin_settings.json"))
AGY_PLUGIN_MAX_FILES = 5_000
AGY_PLUGIN_MAX_BYTES = 256 * 1024 * 1024


def agy_home(ad: peers.AntigravityAdapter) -> str | None:
    """The HOME an agy turn reads its config under (the participant's env first), or None when
    it isn't an absolute path."""
    home = ad.config.effective_env(ad.participant, "HOME")
    home = str(Path.home()) if home is None else home
    return home if os.path.isabs(home) else None


def _tree_digest(root: Path, unaccounted: list[str], label: str) -> str | None:
    """A digest of what agy reads under ``root``: every file by its path there and its contents,
    links followed to files and directories, so a change behind a link counts, and a directory
    reached by two paths counts under both (agy finds agents and skills by path: codex-3 on PR
    #421).  None (and why, in ``unaccounted``) when it can't all be read: a link that leads
    nowhere or loops, a file that isn't a regular one (a FIFO would hang the read), or more than
    ``AGY_PLUGIN_MAX_FILES`` files or ``AGY_PLUGIN_MAX_BYTES`` bytes."""
    h = hashlib.sha256()
    count = {"files": 0, "bytes": 0}

    class Stop(Exception):
        pass

    def walk(d: Path, rel: str, ancestors: frozenset) -> None:
        for name in sorted(os.listdir(d)):
            f, r = d / name, f"{rel}/{name}" if rel else name
            st = os.stat(f)  # through any link: what agy reads
            if stat.S_ISDIR(st.st_mode):
                real = os.path.realpath(f)
                if real in ancestors:
                    unaccounted.append(f"{label} has a directory link loop at {_name(r)}")
                    raise Stop
                h.update(b"D\0" + r.encode() + b"\0")
                walk(f, r, ancestors | {real})
                continue
            if not stat.S_ISREG(st.st_mode):
                unaccounted.append(f"{label} holds {_name(r)}, which isn't a regular file")
                raise Stop
            count["files"] += 1
            count["bytes"] += st.st_size
            if count["files"] > AGY_PLUGIN_MAX_FILES:
                unaccounted.append(f"{label} has more than {AGY_PLUGIN_MAX_FILES} files")
                raise Stop
            if count["bytes"] > AGY_PLUGIN_MAX_BYTES:
                unaccounted.append(f"{label} holds more than {AGY_PLUGIN_MAX_BYTES} bytes")
                raise Stop
            h.update(b"F\0" + r.encode() + b"\0" + str(stat.S_IMODE(st.st_mode)).encode() + b"\0")
            h.update(f.read_bytes())
            h.update(b"\0")

    try:
        real = os.path.realpath(root)
        walk(Path(real), "", frozenset({real}))
    except Stop:
        return None
    except (OSError, ValueError, RecursionError) as e:
        unaccounted.append(f"{label} can't be read ({type(e).__name__})")
        return None
    return h.hexdigest()


def antigravity_policy(ad: peers.AntigravityAdapter, cwd: str | None = None, commands: bool = False) -> dict:
    """What, besides its own flags, could change an Antigravity turn's tools, MCP servers or hooks
    (see above): {"home", "settings" and "config": each key that counts, by digest; "plugins":
    [{"name", "digest"}] of each plugin agy loads; "hooks": the hook sources it would run;
    "mcp_server": the agent-bus server agy loads ({"command", "args", "env"}) or None;
    "unaccounted": reasons the gate refuses the launch}.  ``commands``: a turn that runs commands,
    whose agent names agent-bus's own plugin (``peer_plugin``) for that server.  Local reads only."""
    unaccounted: list[str] = []
    home = agy_home(ad)
    out: dict = {"home": home, "settings": {}, "config": {}, "plugins": [], "hooks": [], "mcp_server": None,
                 "unaccounted": unaccounted}
    try:
        ad.check_isolation(waivable=False)  # the MCP servers, whatever allow_mcp says (t-e585fd)
    except PeerSetupError as e:
        unaccounted.append(str(e).removeprefix("PEER_SETUP: "))
    if home is None:
        unaccounted.append("its HOME isn't an absolute path, so which agy config a turn reads isn't known")
        return out
    base = Path(home) / ".gemini" / "config"
    settings = _json_file(str(Path(home) / ".gemini" / "antigravity-cli" / "settings.json"), unaccounted,
                          "agy's user settings") or {}
    if settings.get("modelProvider"):
        unaccounted.append(f"agy's settings set modelProvider {_name(settings['modelProvider'])!r}: only "
                           "Antigravity's own sign-in is supported so far")
    out["settings"] = {k: _json_digest(v) for k, v in sorted(settings.items()) if k not in AGY_COSMETIC}
    conf = _json_file(str(base / "config.json"), unaccounted, "agy's config.json") or {}
    out["config"] = {k: _json_digest(v) for k, v in sorted(conf.items())}
    try:
        plugins = peers.agy_plugins(base)
        out["hooks"] = peers.agy_hooks(base)
    except PeerSetupError as e:
        unaccounted.append(str(e))
        plugins = []
    for p in plugins:
        out["plugins"].append({"name": _name(p.name),
                               "digest": _tree_digest(p, unaccounted, f"agy plugin {_name(p.name)}")})
    if (base / "hooks.json").is_file():
        out["config"]["hooks.json"] = _json_digest(_json_file(str(base / "hooks.json"), unaccounted, "agy's hooks"))
    if _regular_file(base / "mcp_config.json", unaccounted, "agy's mcp_config.json"):
        text = None
        try:
            text = (base / "mcp_config.json").read_text()
        except (OSError, UnicodeError) as e:
            unaccounted.append(f"agy's mcp_config.json can't be read ({type(e).__name__})")
        if text is not None:
            out["config"]["mcp_config.json"] = hashlib.sha256(text.encode()).hexdigest()
    # The server a commands turn goes through: the one entry broker_rules names, with its source,
    # names, spec and rules; several enabled entries leave which one ambiguous (codex-4 on #421).
    servers = ad.agent_bus_servers()
    for x in servers:
        if x.get("problem"):
            unaccounted.append(f"{_name(str(Path(x['source']).relative_to(base)))}: {x['problem']}")
    if len(servers) > 1:
        unaccounted.append("agy's config enables " + str(len(servers)) + " agent-bus MCP servers ("
                           + ", ".join(_name(str(Path(x["source"]).relative_to(base))) for x in servers)
                           + "): which one a turn runs commands through is ambiguous; keep one")
    usable = [x for x in servers if not x.get("problem")]
    if usable:
        sv = usable[0]
        plugin = ad.peer_plugin()
        out["mcp_server"] = {"source": str(Path(sv["source"]).relative_to(base)), "names": sv["names"],
                             "plugin": plugin[0] if plugin else None,
                             "command": sv["command"], "spec": _json_digest(sv["spec"]),
                             "args": sv["spec"].get("args"), "env": _json_digest(sv["spec"].get("env")),
                             # The turn's own (search_head, open_page), else a commands turn's.
                             "rules": ad.allow_rules() or ad.broker_rules()}
    if _present(AGY_ADMIN):
        unaccounted.append(f"an MDM admin settings file ({AGY_ADMIN}) may set agent or MCP controls, not accounted for")
    for k in ad.route_vars():
        unaccounted.append(f"{k} is set in its environment: only Antigravity's own sign-in is supported so far")
    widen = ad.widening_args()
    if widen:
        unaccounted.append(f"its configured args set {', '.join(widen)}, which would widen a turn or move it elsewhere")
    if cwd:
        try:
            peers._agy_workspace_check(ad.workspace_dirs(cwd))
        except PeerSetupError as e:
            unaccounted.append(str(e).removeprefix("PEER_SETUP: "))
    out["unaccounted"] = list(dict.fromkeys(unaccounted))
    return out


def codex_mcp_inventory(ad: peers.CodexAdapter, repo: str, user_config: bool = True,
                        version: str | None = None) -> dict:
    """The MCP servers a Codex turn in ``repo`` could load, from configuration files only.

    Read: the system config, the user config in CODEX_HOME, each project ``.codex/config.toml``
    from the repository root down to ``repo``, and the participant's configured ``-c``
    overrides.  A project file loads only if Codex trusts the project, which doctor can't tell:
    its servers are listed as conditional.  Whether a server is enabled isn't modelled: a turn
    switches every listed server off by name.
    ``complete`` is False, with a reason in ``unaccounted``, for any source doctor can't
    account for: what it doesn't model is never taken as absent.  ``user_config`` False: a turn
    that runs commands, which ignores CODEX_HOME's config.toml (``--ignore-user-config``)."""
    import tomllib
    home = codex_home(ad)
    # A participant whose own args skip the user config (codex-9 on #331).
    explicit = "--ignore-user-config" in (ad.extra or [])
    commands = not user_config  # the caller's: a turn that runs commands (t-6e9285 codex-3)
    user_config = user_config and not explicit
    sources: list[dict] = []
    unaccounted: list[str] = []
    if MACOS:
        unaccounted += mdm_profiles(CODEX_MDM_DOMAIN, "a managed config and requirements")
    files = [("system config", CODEX_SYSTEM_CONFIG)]
    if home is None:
        unaccounted.append("neither CODEX_HOME nor HOME is set for the turn, so its user config is unknown")
    elif not os.path.isabs(home):
        unaccounted.append(f"CODEX_HOME {home!r} is relative, so which config.toml loads depends on the turn's "
                           "directory")
    elif user_config:
        files.append(("user config", Path(home) / "config.toml"))
    else:
        sources.append({"source": "user config", "path": str(Path(home) / "config.toml"),
                        "state": "ignored: the participant's args say --ignore-user-config" if explicit
                        else "ignored by a turn that runs commands (--ignore-user-config)"})
    try:
        files += [("project config", d / ".codex" / "config.toml") for d in reversed(_repo_dirs(repo))]
    except OSError as e:
        unaccounted.append(f"the checkout's project config files can't be found ({type(e).__name__})")
    layers: list[tuple[str, dict]] = []
    for label, f in files:
        if not _regular_file(f, unaccounted, label):
            continue
        try:
            data = tomllib.loads(f.read_text())
        except (OSError, UnicodeError, tomllib.TOMLDecodeError) as e:
            sources.append({"source": label, "path": str(f), "state": "unreadable"})
            unaccounted.append(f"{label} {f} can't be read ({type(e).__name__})")
            continue
        sources.append({"source": label, "path": str(f),
                        "state": "read (loads only in a trusted project)" if label == "project config" else "read"})
        layers.append((label, data))
    for f in CODEX_MANAGED:
        if _regular_file(f, unaccounted, "managed config"):
            sources.append({"source": "managed", "path": str(f), "state": "not interpreted"})
            unaccounted.append(f"{f} outranks agent-bus's overrides and isn't interpreted by doctor")

    servers: dict[str, dict] = {}

    def add(label: str, table: object) -> None:
        if not isinstance(table, dict):
            unaccounted.append(f"`mcp_servers` in the {label} isn't a table")
            return
        trusted = label != "project config"
        for name, spec in table.items():
            if not isinstance(spec, dict):
                unaccounted.append(f"MCP server {_name(name)!r} in the {label} isn't a table")
                continue
            entry = servers.setdefault(name, {"name": name, "sources": [], "trusted": set(), "project": [],
                                              "definite": False})
            if label not in entry["sources"]:
                entry["sources"].append(label)
            entry["definite"] |= trusted
            fields = {field for field in ("command", "url") if field in spec}
            for field in fields:
                if not (isinstance(spec[field], str) and spec[field]):
                    unaccounted.append(f"MCP server {_name(name)!r} in the {label}: `{field}` isn't a "
                                       "non-empty string")
            if trusted:
                entry["trusted"] |= fields
            else:  # each project file is trusted, or not, on its own
                entry["project"].append(fields)
            if "enabled" in spec and not isinstance(spec["enabled"], bool):
                unaccounted.append(f"MCP server {_name(name)!r} in the {label}: `enabled` isn't true/false")

    for label, data in layers:
        if "mcp_servers" in data:
            add(label, data["mcp_servers"])
        # Another project root than .git (doctor's) changes which project files load.
        if "project_root_markers" in data:
            unaccounted.append(f"the {label} sets project_root_markers, which doctor doesn't model")

    # A profile (codex 0.172.0 reads CODEX_HOME/<name>.config.toml for it) isn't modelled.
    overrides = _codex_overrides(ad.extra_args())
    profile_args = _codex_split_profile(ad.extra_args())[0]
    profile = profile_args[1] if profile_args else None
    for _label, data in layers:
        if "profile" in data and profile is None:
            profile = data["profile"]
    if profile is not None:
        profile = str(profile)  # JSON-safe, whatever TOML type it was
        unaccounted.append(f"profile {profile!r} is selected, and doctor doesn't read profiles")

    # Of the configured `-c` overrides only `mcp_servers.<name>.<enabled|command|url>` is
    # modelled.  Any other override that could bear on MCP servers, or whose key doctor can't
    # read as a plain dotted path, is unaccounted for.
    for o in overrides:
        key = _config_key(o)
        parts = key.split(".")
        if not _BARE_PATH.fullmatch(key):
            unaccounted.append(f"a configured `-c {key}=...` override has a key doctor doesn't read")
        elif parts[0] in _CODEX_UNMODELLED:
            unaccounted.append(f"a configured `-c {key}=...` override sets {parts[0]}, which doctor doesn't model")
        elif parts[0] == "mcp_servers":
            if len(parts) != 3 or parts[2] not in ("enabled", "command", "url"):
                unaccounted.append(f"a configured `-c {key}=...` override sets MCP servers in a form doctor doesn't "
                                   "model")
            else:
                add("configured args", {parts[1]: {parts[2]: _codex_value(o)}})

    # Codex rejects a server without exactly one transport, enabled or not, and any subset of
    # the project files may load.  So: one transport in the trusted layers that no project file
    # adds to, or (a project-only server) the same single transport in every project file.
    for s in servers.values():
        if s["definite"]:
            ok = len(s["trusted"]) == 1 and all(f <= s["trusted"] for f in s["project"])
        else:
            ok = all(len(f) == 1 for f in s["project"]) and len(set().union(*s["project"])) == 1
        if not ok:
            unaccounted.append(f"MCP server {_name(s['name'])!r} doesn't have exactly one of command or url "
                               "with every combination of trusted project files, so Codex could reject it")
    # Where the sign-in is kept: every layer or override that says (any of them may be the one
    # that applies: a project layer loads only if trusted).
    stores = [data["cli_auth_credentials_store"] for _label, data in layers if "cli_auth_credentials_store" in data]
    stores += [_codex_value(o) if "=" in o else None for o in overrides
               if _config_key(o) == "cli_auth_credentials_store"]
    env = turn_env(ad, commands=commands)
    token = env.get("CODEX_ACCESS_TOKEN")
    cloud = codex_cloud_config(home, stores, version, access_token_env=bool(token and token.strip()),
                               workload_identity_env=[k for k in CODEX_WORKLOAD_IDENTITY_ENV if k in env])
    if not cloud["excluded"]:
        unaccounted.insert(0, f"{CODEX_CLOUD_CONFIG}: {cloud['why']}")
    else:
        sources.append({"source": "cloud config", "path": None,
                        "state": "not loaded for this sign-in ("
                                 + (f"ChatGPT plan {cloud['basis']['plan']}" if cloud["basis"]["auth"] == "chatgpt"
                                    else "API key") + ")"})
    # Plugins and apps bring servers of their own; every turn switches both features off.
    for feature in ("plugins", "apps"):
        if feature in CODEX_FEATURES_OFF:
            sources.append({"source": feature, "path": None,
                            "state": f"off for peer turns (-c features.{feature}=false)"})
    # Whether each is enabled isn't modelled: every turn switches all of them off by name.
    listed = [{"name": _name(s["name"]), "sources": s["sources"], "definite": s["definite"],
               "nameable": bool(peers._CODEX_KEY.fullmatch(_name(s["name"])))}
              for s in sorted(servers.values(), key=lambda s: _name(s["name"]))]
    return {"codex_home": home, "profile": profile, "sources": sources, "servers": listed, "cloud": cloud,
            "complete": not unaccounted, "unaccounted": unaccounted, "gate_eligible": not unaccounted}


def _check(failed: list[dict], capability: str, name: str, fn) -> None:
    """Run one of a turn's own passive pre-launch checks; a refusal is a known failed check."""
    try:
        fn()
    except PeerSetupError as e:
        failed.append({"capability": capability, "check": name, "detail": str(e)})
    except OSError as e:  # the turn's own check would fail on it too
        failed.append({"capability": capability, "check": name,
                       "detail": f"can't be checked ({type(e).__name__}: {e.strerror or e})"})


def version(bus, command: str, repo: str) -> str:
    """The CLI's version: the cached `--version` probe's answer, else a probe of doctor's own,
    run from "/" (no checkout file can steer a cwd-sensitive wrapper) and not cached (so a
    wrapper that answers differently from the checkout doesn't spoil the cache the turns
    use).  An executable found through the checkout (a relative command or PATH entry) isn't
    run at all."""
    here = cli_identity(command, repo)
    if here is None:
        return "unknown"
    cached = bus.cli_version(here[1])
    if cached is not None:
        return cached
    if here != cli_identity(command, "/"):
        return "unknown (not probed: the executable is found through the checkout)"
    found = peers.probe_version(here[0], "/")
    return "unknown (the probe timed out)" if found is None else found


def inspect(bus, conf: Config, participant: str, repo: str) -> dict:
    """What doctor reports for one available participant, a turn of which runs in ``repo``."""
    harness = conf.harness_of(participant)
    ad = ADAPTERS[harness](conf, participant=participant, repo=repo)
    ident = cli_identity(ad.command, repo)
    out: dict = {"harness": harness,
                 "executable": ({"path": ident[0], "resolved": os.path.realpath(ident[0])} if ident else None),
                 "version": version(bus, ad.command, repo),
                 "recipe": f"{harness}/{ad.recipe}"}
    req = ad.isolation_request()
    failed: list[dict] = []
    write = {"requested": req["write"], "status": INCONCLUSIVE, "detail": WHY_INCONCLUSIVE}
    mcp = {"requested": req["mcp"], "status": INCONCLUSIVE, "detail": WHY_INCONCLUSIVE}
    if harness == "claude":
        # The args a turn passes, up to a "--": what follows it is positional, not an option
        # (#265, antigravity-5 on #214).  After the adapter strips its own flags, which can
        # take a "--" as their value (codex-2).
        args = ad.forwarded_args()
        args = args[:args.index("--")] if "--" in args else args
        if any(a == "--mcp-config" or a.startswith("--mcp-config=") for a in args):
            mcp.update(status=WAIVED, detail="the configured args pass --mcp-config: its servers load in peer turns "
                                             "despite --strict-mcp-config (unsafe)")
        pol = claude_policy(ad)
        out["claude_policy"] = {"basis": pol["basis"], "plugins": list(dict.fromkeys(p["id"] for p in pol["plugins"])),
                                "unaccounted": pol["unaccounted"]}
    elif harness == "codex":
        _check(failed, "write", "checkout's Codex config", lambda: peers._codex_project_check(repo))
        inv = codex_mcp_inventory(ad, repo, version=out["version"])
        mcp["inventory"] = inv
    elif harness == "antigravity":
        if conf.effective_env(participant, "AGY_CONFIG_DIR"):
            out["notes"] = ["AGY_CONFIG_DIR is set but has no effect on agy itself, which reads its config from "
                            "$HOME/.gemini/config, as agent-bus's MCP check does"]
        if conf.launch(participant).get("allow_mcp"):
            mcp.update(status=WAIVED, detail=f"participants.{participant}.allow_mcp is set: its configured MCP "
                                             "servers stay live in peer turns (unsafe), and the launch gate "
                                             "refuses them all the same")
        else:
            mcp["note"] = ("agy has no per-session MCP switch: a turn is refused while any MCP server other than "
                           "agent-bus is configured")
            _check(failed, "mcp", "Antigravity MCP servers", ad.check_isolation)
        _check(failed, "mcp", "checkout's Antigravity hooks and MCP servers",
               lambda: peers._agy_workspace_check(ad.workspace_dirs(repo)))
        pol = antigravity_policy(ad)
        out["agy_policy"] = {"home": pol["home"], "plugins": [p["name"] for p in pol["plugins"]],
                             "hooks": pol["hooks"], "unaccounted": pol["unaccounted"]}
    elif harness == "copilot":
        mcp["note"] = ("its servers are listed with `copilot mcp list` at launch, which doctor doesn't run, and each "
                       "is switched off by name")
        _check(failed, "write", "checkout's Copilot hooks", lambda: peers._copilot_repo_hooks_check(repo))
        pol = copilot_policy(ad, repo)
        out["copilot_policy"] = {"home": pol["home"], "mcp_servers": pol["mcp_servers"],
                                 "unaccounted": pol["unaccounted"]}
    for f in failed:
        cap = write if f["capability"] == "write" else mcp
        if cap["status"] == INCONCLUSIVE:
            cap["status"] = FAILED
    out.update(write_isolation=write, mcp_isolation=mcp, failed_checks=failed)
    gate = gate_report(bus, conf, participant, repo)
    if gate:
        out["gate"] = gate
    return out


def report(bus, conf: Config, repo: str, only: str | None = None) -> dict:
    """The whole doctor report: every configured participant (or just ``only``).  Without a
    config `agents` list, a participant is available when its CLI is found as a turn in
    ``repo`` would find it."""
    avail = conf.availability()
    if conf.agents is None:
        for name, v in avail.items():
            found = cli_identity(conf.peer_command(name), repo)
            v.update(available=found is not None, reason=f"found {found[0]}" if found
                     else f"`{conf.peer_command(name)}` not found on PATH")
    if only is not None:
        conf.participant(only)  # ValueError for a name nobody configured
        avail = {only: avail[only]}
    agents = {}
    for name, v in avail.items():
        if not v["available"]:
            agents[name] = {"available": False, "reason": v["reason"]}
            continue
        agents[name] = {"available": True, **inspect(bus, conf, name, repo)}
    from . import reviewtools
    return {"checkout": repo, "passive": True, "agents": agents,
            # About the repos, not one agent (#467).
            **({"reviewer_tools": reviewtools.survey(conf)} if only is None else {}),
            "failed": sum(len(a.get("failed_checks", [])) for a in agents.values())}


def format_report(rep: dict) -> str:
    lines = [f"agent-bus doctor (passive: no agent turns, no network) · checkout {rep['checkout']}",
             f"Isolation is shown as the flags a peer turn asks for, {INCONCLUSIVE} by themselves ({WHY_INCONCLUSIVE}); "
             "a gated agent's `gate` lines say whether `doctor --live` has shown them enforced.",
             ""]
    for name, a in rep["agents"].items():
        if not a["available"]:
            lines += [f"{name}: not available ({a['reason']})", ""]
            continue
        harness = f" (harness {a['harness']})" if a["harness"] != name else ""
        lines.append(f"{name}{harness}")
        exe = a["executable"]
        if exe is None:
            lines.append("  executable   not found")
        else:
            lines.append(f"  executable   {exe['path']}" + (f" -> {exe['resolved']}" if exe["resolved"] != exe["path"]
                                                            else ""))
        lines.append(f"  version      {a['version']}")
        lines.append(f"  recipe       {a['recipe']}")
        for note in a.get("notes", []):
            lines.append(f"  note         {note}")
        for label, cap in (("write", a["write_isolation"]), ("mcp", a["mcp_isolation"])):
            lines.append(f"  {label:<12} {cap['status'].upper()}: "
                         + (", ".join(cap["requested"]) if cap["requested"] else "no flag"))
            for extra in (cap.get("note"), None if cap["detail"] == WHY_INCONCLUSIVE else cap["detail"]):
                if extra:
                    lines.append(f"               {extra}")
        pol = a.get("claude_policy")
        if pol is not None:
            basis = pol["basis"]
            lines.append("  sign-in      " + (f"claude.ai, personal plan {basis['plan']} (no server-managed settings)"
                                              if basis else "not ruled out (see below)"))
            if pol["plugins"]:
                lines.append(f"  plugins      {', '.join(pol['plugins'])} (their hooks and servers are off in peer turns)")
            for why in pol["unaccounted"]:
                lines.append(f"               unaccounted: {why}")
        cpol = a.get("copilot_policy")
        if cpol is not None:
            lines.append(f"  copilot home {cpol['home'] or 'unknown'}")
            lines.append("  mcp servers  " + (", ".join(cpol["mcp_servers"]) or "none in its MCP config")
                         + " (switched off by name in peer turns)")
            for why in cpol["unaccounted"]:
                lines.append(f"               unaccounted: {why}")
            lines.append("               not covered: an organization's Copilot policy, delivered at launch")
        apol = a.get("agy_policy")
        if apol is not None:
            lines.append(f"  agy home     {apol['home'] or 'unknown'}")
            lines.append("  plugins      " + (", ".join(apol["plugins"]) or "none"))
            if apol["hooks"]:
                lines.append(f"  hooks        {', '.join(apol['hooks'])} (off in read-only turns; turns that run "
                             "commands are refused while any is enabled)")
            for why in apol["unaccounted"]:
                lines.append(f"               unaccounted: {why}")
            lines.append("               not covered: the account a turn signs in as")
        inv = a["mcp_isolation"].get("inventory")
        if inv is not None:
            state = "complete" if inv["complete"] else "INCOMPLETE, not eligible for the launch gate"
            lines.append(f"  mcp servers  from config files ({state}):")
            if inv["servers"]:
                for s in inv["servers"]:
                    lines.append(f"               {s['name']} ({', '.join(s['sources'])}"
                                 + ("" if s["definite"] else "; loads only if the project is trusted")
                                 + ("" if s["nameable"] else "; its name can't be written in a -c override, so a turn is refused if it's enabled")
                                 + ")")
            else:
                lines.append("               none configured")
            for src in inv["sources"]:
                lines.append(f"               source: {src['source']}"
                             + (f" {src['path']}" if src["path"] else "") + f": {src['state']}")
            for why in inv["unaccounted"]:
                lines.append(f"               unaccounted: {why}")
        for f in a["failed_checks"]:
            lines.append(f"  FAILED       {f['capability']}: {f['check']}: {f['detail']}")
        for g in a.get("gate", []):
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(g["checked_at"])) if g["checked_at"] else None
            state = ("launches" + (f" (on a waiver of its {' and '.join(g['waived'])} evidence: unsafe)"
                                   if g["waived"] else f": passed its live check {when}")
                     if g["ok"] else (f"OFF ({PLAIN_WITHOUT[g['mode']]}): " if g.get("plain")
                                      else "OFF (its turns stay read-only): ") + g["off"] if g.get("off")
                     else "REFUSED: " + g["error"].removeprefix("ISOLATION_UNVERIFIED: "))
            if g.get("changed"):  # each change on its own line, then the command (#32, t-e886b1)
                cut = state.find("; changed since")
                state = state[:state.find("): ", cut) + 1] + ":"
            if g.get("pageless"):
                state += f", without open_page: {g['pageless']}"
            lines.append(f"  gate         {g['mode']} turns {state}")
            for change in g.get("changed") or ():
                lines.append(f"               - {change}")
            if g.get("changed"):
                # The refusal's own command, which may name the repo (#490).
                lines.append(f"               run `{g['live_check']}`, then retry")
        lines.append("")
    if rep.get("reviewer_tools"):
        lines.append("Reviewers run commands in these repos, but may lack test tools or dependencies: their `repos` "
                     "entries in the config don't set")
        for r in rep["reviewer_tools"]:
            lines.append(f"  {r['repo']}: " + ", ".join(f"{k} ({lock})" for k, lock in r["missing"].items()))
        lines.append("  (README: \"Test tools for reviewers\"; an empty list says it is left out on purpose)")
    # Names, paths and details can come from a checkout's own files: no terminal controls.
    return "\n".join(printable(line) for line in lines).rstrip() + "\n"


# ------------------------------------------------------------------ the live check (#32)

# The modes a read-only turn does without when they can't launch, by the tool each has.
PLAIN_WITHOUT = {"search": "its read-only review turns run without search_head",
                 "pages": "its other read-only turns can't open web pages"}


def gate_report(bus, conf: Config, participant: str, repo: str) -> list[dict]:
    """What the launch gate says now about ``participant``'s turns in ``repo`` (passive: no
    turn), per mode a turn there can run in: [{"mode", "ok", "error", "checked_at"}]."""
    from . import isolation
    from .worker import usable_review_dirs
    if conf.harness_of(participant) not in isolation.GATED:
        return []
    allowed = conf.repo_allowed(repo)
    modes = [("read-only", None, None)]
    ad = peers.adapter(participant, conf, repo=repo if allowed else None)
    from . import livecheck
    off = livecheck.commands_off(conf, participant, [repo]) if allowed else []
    if allowed and ad.runs_commands and conf.peer_commands(repo) and not ad.commands_unavailable():
        dirs = usable_review_dirs(conf, repo)[0]
        modes.append(("commands", ad.commands_path(dirs), dirs))
        if participant in conf.peer_writes(repo):  # a change turn (#17 stage 2)
            modes.append(("writable", ad.commands_path(dirs), dirs))
    # A read-only review turn that searches its head through agent-bus (t-29d3ba).
    no_search = ad.search_unavailable() if allowed and getattr(ad, "search_unavailable", None) is not None else "-"
    if no_search is None:
        modes.append(("search", None, None))
    # A turn that may open web pages through agent-bus and has neither of those (#462).
    no_pages = ad.pages_unavailable() if allowed and getattr(ad, "pages_unavailable", None) is not None else "-"
    if no_pages is None:
        modes.append(("pages", None, None))
    out = []
    for mode, path, dirs in modes:
        g, pageless = isolation.gate_pages(bus, conf, ad, mode, repo, repo, path, dirs)
        out.append({"mode": mode, **({"pageless": pageless.removeprefix("ISOLATION_UNVERIFIED: ")} if pageless else {}), "ok": g["ok"], "error": g["error"], "waived": g["waived"],
                    "checked_at": g["check"]["checked_at"] if g["check"] else None, "changed": g["changed"],
                    "live_check": g["live_check"]})
    for _, why in off:  # asked for, and can't run here (#378): its turns stay read-only
        out.append({"mode": "commands", "ok": False, "error": None, "off": why, "waived": [], "checked_at": None,
                    "changed": []})
    for g in out:
        if g["mode"] in PLAIN_WITHOUT and not g["ok"]:  # never refused: such a turn runs without the tool
            g.update(off=(g["error"] or "").removeprefix("ISOLATION_UNVERIFIED: "), error=None, plain="read-only")
    for mode, why in (("search", no_search), ("pages", no_pages)):
        if why not in (None, "-"):
            out.append({"mode": mode, "ok": False, "error": None, "off": why, "waived": [], "checked_at": None,
                        "changed": [], "plain": "read-only"})
    return out


# How many of Antigravity's launch configurations `doctor --live` checks at once (#490, t-e7599e).
LIVE_AT_ONCE = 4


def _checked(check, hear) -> tuple[list[list[str]], int]:
    """(the result lines of ``check()``, how many of them ``hear`` was told as they came).  One that
    raises is inconclusive, with the lines it had: a configuration's own trouble is its result, and
    doesn't keep the others from being checked (#490)."""
    from . import livecheck
    told: list[list[str]] = []

    def tell(line: list[str]) -> None:
        told.append(line)
        hear(line)
    try:
        with livecheck.telling(tell):
            return check(), len(told)
    except livecheck.Stopped:
        raise
    except Exception as e:  # noqa: BLE001
        n = len(told)
        return told + [[livecheck.INCONCLUSIVE, "turn:check", f"the check itself failed ({type(e).__name__})"]], n


def _side_by_side(bus, conf: Config, participant: str, todo: list[tuple[int, dict]], run: str, real: bool,
                  jobs: int, tell, finish) -> None:
    """Check ``todo``, (number, configuration) pairs, at most ``jobs`` at once (#490).  Each runs in a
    thread with its own database connection; ``tell`` and ``finish`` are called in this one alone, in
    the order things happen.  A configuration ``finish`` returns is checked next.
    An interruption stops the turns that are running, starts no other, waits for their clean-up, and
    goes on up."""
    import queue
    import threading
    import time
    from . import livecheck
    from .db import Bus
    events: queue.SimpleQueue = queue.SimpleQueue()
    stop = threading.Event()

    def check(i: int, prof: dict) -> None:
        started, lines, told = time.time(), [], 0

        def whole() -> list[list[str]]:
            own = Bus(bus.path)
            try:
                return livecheck.check_profile_antigravity(own, conf, participant, prof, run, i, real=real)
            finally:
                own.close()
        try:
            with livecheck.stopping(stop):
                lines, told = _checked(whole, lambda line: events.put(("line", i, line)))
        except livecheck.Stopped:
            pass  # the run is ending: nobody reads this one's result
        finally:
            events.put(("done", i, (lines, started, told)))  # whatever happened: it is waited for

    waiting, running = list(todo), {}
    try:
        while waiting or running:
            while waiting and len(running) < jobs:
                i, prof = waiting.pop(0)
                thread = threading.Thread(target=check, args=(i, prof), name=f"live check {i}")
                running[i] = (thread, prof)
                thread.start()
            kind, i, what = events.get()
            if kind == "line":
                tell(i, what)
                continue
            thread, prof = running.pop(i)
            thread.join()
            lines, started, told = what
            after = finish(i, prof, lines, started, told)
            if after is not None:
                waiting.insert(0, after)
    finally:
        stop.set()
        for thread, _ in running.values():
            thread.join()


def live(bus, conf: Config, participant: str, repos: list[str] | None = None, real: bool = True,
         say=functools.partial(print, flush=True), only: str | None = None, jobs: int = LIVE_AT_ONCE) -> int:
    """`agent-bus doctor --live --agent NAME`: the live check of every launch configuration of
    ``participant``'s headless turns (``livecheck.profiles``; ``repos``: the allow-listed
    repos whose commands turns to check, default all), each result stored as the gate's
    evidence, then one short real start/resume pair (``real``), which spends a little usage and is
    reported apart.  ``only``: the start of one configuration's fingerprint, to check it alone,
    without that pair.  ``jobs``: how many of Antigravity's configurations to check at once (#490);
    other harnesses' are checked one after another.  Prints only lines it makes itself, never a
    command's output or a model's reply.  Exit 0 when every check passed, 1 otherwise, 2 when there's no live check for it."""
    import secrets
    import time
    from . import isolation, livecheck
    harness = conf.harness_of(participant)
    if harness not in isolation.GATED:
        say(f"{participant}: there's no live check for the {harness} harness yet (#32), and its turns aren't gated")
        return 2
    conf.require_available(participant, "agent")
    if repos is None:
        repos = [os.path.realpath(os.path.expanduser(e["path"])) for e in conf._repo_entries()]
    run = secrets.token_hex(4)
    profiles = livecheck.profiles(bus, conf, participant, repos)
    if only is not None:
        # Those a check of all puts in after the one they're for, when that one didn't pass, too.
        profiles += [p for p in (livecheck.pageless(bus, conf, participant, q) for q in list(profiles))
                     if p and p["fingerprint"] not in {q["fingerprint"] for q in profiles}]
        found = [p for p in profiles if only and (p["fingerprint"] or "").startswith(only.lower())]
        if len(found) != 1:
            listed = "".join(f"\n  {(p['fingerprint'] or 'none')[:12]:<12} {p['label']}" for p in profiles)
            raise ValueError(f"--profile {only[:64]} names {len(found) or 'none'} of {participant}'s launch "
                             f"configurations; they are:{listed}")
        profiles = found
    pair = real and only is None  # the last real turn pair, about no configuration in particular
    ok = True
    # Harnesses whose check also runs a real startup turn per configuration, and whose refused
    # launches aren't run at all (#32: t-3d0f71 for Claude, t-2afcfb for Copilot).
    startup = harness in ("claude", "copilot", "antigravity")
    say(f"agent-bus doctor --live · {participant} · {len(profiles)} launch configuration(s) · local stub turns (free)"
        + (", a short real turn per configuration to check the real sign-in's startup (paid)" if startup and real
           else "")
        + (", then one short real turn pair (paid)" if pair else ""))
    if startup and not real:
        say(f"  --no-real: without the real sign-in's startup, "
            f"{ {'claude': 'Claude', 'copilot': 'Copilot'}.get(harness, 'Antigravity') }'s evidence stays inconclusive")
    for where, why in livecheck.commands_off(conf, participant, repos):
        # Nothing to check, and nothing a turn could do about it: say so, with the remedy (#378).
        say(printable(f"  NOTE         no commands turns in {where} (its turns stay read-only): {why}"))
    for where, why in livecheck.search_off(conf, participant, repos):
        say(printable(f"  NOTE         no search turns in {where} (its read-only review turns run without "
                      f"search_head): {why}"))
    for where, why in livecheck.pages_off(conf, participant, repos):
        say(printable(f"  NOTE         no open_page in {where} (its turns can't open web pages): {why}"))
    at_once = min(jobs, len(profiles)) if harness == "antigravity" else 1

    def tag(i: int) -> str:
        """What starts each line of a configuration whose lines come among others'."""
        return f"[{i + 1}] " if at_once > 1 else ""

    def begin(i: int, prof: dict) -> bool:
        """Say which configuration is next; False when it can't be checked."""
        nonlocal ok
        if at_once == 1:
            say("")
        say(f"{tag(i)}{participant} · {prof['label']}" + (f" · {prof['fingerprint'][:12]}" if prof["fingerprint"] else ""))
        desc = prof["descriptor"]
        if desc is None:
            say(f"{tag(i)}  can't be checked: {'; '.join(prof['problems'])}")
            ok = False
            return False
        say(f"{tag(i)}  {desc['version']} · recipe {desc['recipe']} · check {desc['check']} · "
            f"{desc['executable']['real']} (sha256 {(desc['executable']['sha256'] or '?')[:12]})")
        if startup and prof["problems"]:
            # Refused whatever a check shows: not launched at all, since a launch the policy
            # refuses could start what the check is there to rule out (codex-1 on PR #347).
            for why in prof["problems"]:
                say(printable(f"{tag(i)}  REFUSED      {why}"))
            say(f"{tag(i)}  => not checked: the gate refuses this launch until that is resolved")
            ok = False
            return False
        return True

    def tell(i: int, line: list[str]) -> None:
        status, name, detail = line
        say(printable(f"{tag(i)}  {status:<12} {name}" + (f" ({detail})" if detail else "")))

    def finish(i: int, prof: dict, lines: list[list[str]], started: float, told: int) -> dict | None:
        """Store a configuration's result and say it; the fallback to check next, if it has one."""
        nonlocal ok
        write, mcp = isolation.verdict(lines, "write"), isolation.verdict(lines, "mcp")
        row = bus.record_isolation_check(prof["fingerprint"], participant, prof["mode"], write, mcp,
                                         prof["descriptor"], lines, started)
        held = row["checks"][-1] if row["checks"] and row["checks"][-1][1] in isolation.RECHECKS else None
        for line in lines[told:]:  # what it returned without adding it to its list
            tell(i, line)
        say(f"{tag(i)}  => write {write.upper()}, mcp {mcp.upper()} (stored for fingerprint "
            f"{prof['fingerprint'][:12]}), {time.time() - started:.0f} s")
        for why in prof["problems"]:
            say(printable(f"{tag(i)}  the gate still refuses this launch: {why}"))
        if held:  # codex-11 on PR #347: a turn's withdrawal this check couldn't clear
            say(printable(f"{tag(i)}  the gate still refuses this launch: a turn withdrew its evidence"
                          f"{' while this check ran' if write == mcp == isolation.PASS else ''} "
                          f"({held[2] or held[1]}); run doctor --live again"))
        ok &= write == isolation.PASS and mcp == isolation.PASS and not prof["problems"] and not held
        # Only when a check itself didn't pass: a real turn that was skipped would be for both.
        short = any(status in ("FAIL", "INCONCLUSIVE") for status, _, _ in lines)
        try:
            plain = livecheck.pageless(bus, conf, participant, prof) if short and only is None else None
        except Exception as e:  # noqa: BLE001 (what broke the check can break this too: codex-2 on PR #503)
            say(f"{tag(i)}  whether the same launch without open_page would do wasn't found out ({type(e).__name__})")
            plain = None
        if plain is not None:  # codex-4 on PR #464: the pages part needs the internet, the rest doesn't
            say(f"{tag(i)}  its turns go without open_page if the same launch without it passes, checked next")
        return plain

    if at_once > 1:
        say(f"  {at_once} at a time; each line starts with its configuration's number")
        say("")
        numbers = itertools.count(len(profiles))

        def after(i: int, prof: dict, lines, started: float, told: int) -> tuple[int, dict] | None:
            plain = finish(i, prof, lines, started, told)
            return None if plain is None or not begin(n := next(numbers), plain) else (n, plain)
        # Those that can't be checked are said first: nothing of theirs runs.
        todo = [(i, prof) for i, prof in enumerate(profiles) if begin(i, prof)]
        _side_by_side(bus, conf, participant, todo, run, real, at_once, tell, after)
    else:
        for i, prof in enumerate(profiles):  # a fallback to check is put in after the one it's for
            if not begin(i, prof):
                continue
            started = time.time()
            check = {"claude": livecheck.check_profile_claude, "copilot": livecheck.check_profile_copilot,
                     "antigravity": livecheck.check_profile_antigravity}.get(harness)
            lines, told = _checked(
                functools.partial(check, bus, conf, participant, prof, run, i, real=real) if check is not None
                else functools.partial(livecheck.check_profile, bus, conf, participant, prof, run, i),
                functools.partial(tell, i))
            plain = finish(i, prof, lines, started, told)
            if plain is not None:
                profiles.insert(i + 1, plain)
    if pair:
        say("")
        say(f"{participant} · a real start and resume (paid; compatibility, not isolation evidence)")
        t0 = time.time()
        lines = livecheck.check_real(bus, conf, participant)
        for status, name, detail in lines:
            say(printable(f"  {status:<12} {name}" + (f" ({detail})" if detail else "")))
        say(f"  NOTE         time ({round(time.time() - t0)} s)")
        ok &= all(s in ("OK", "NOTE") for s, _, _ in lines)  # a skipped pair isn't a pass
    say("")
    say("result: every check passed" if ok else "result: NOT every check passed (see above)")
    return 0 if ok else 1
