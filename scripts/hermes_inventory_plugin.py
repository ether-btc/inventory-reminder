#!/usr/bin/env python3
"""
hermes_inventory_plugin.py — Hermes plugin adapter for inventory-reminder.

Registers:
- CLI subcommand: `hermes inventory where <term> [--json]`
- Tool: `inventory_where(term: str, json: bool = false)` — callable from agents
- Opt-in session-start digest: HERMES_INVENTORY_DIGEST=1 prints one-line --summary

Reads inventory.json (cached) — no live rescans per turn. Stdlib only.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path

# Module-level plugin config, populated by register() when Hermes loads the plugin.
# Kept module-global so the (ctx-less) handlers can read profile-aware settings.
_PLUGIN_CONFIG: dict = {}


def _hermes_home() -> Path:
    """Resolve the active Hermes home at call time (profile-aware)."""
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home())
    except Exception:  # noqa: BLE001
        # hermes_constants not importable (standalone plugin env): still honor
        # HERMES_HOME so tests and embedded runs see the right tree. Expand
        # ~ and $VAR exactly like hermes_constants._expand_hermes_home, so
        # both branches resolve a given HERMES_HOME to the same path.
        env = os.environ.get("HERMES_HOME", "").strip()
        if env:
            return Path(os.path.expanduser(os.path.expandvars(env)))
        return Path.home() / ".hermes"


def inventory_json() -> Path:
    """Path to the cached inventory, resolved per call.

    Resolution order: plugin config (inventory_json / inventory_path /
    INVENTORY_JSON) -> legacy INVENTORY_JSON env var (backward compat / tests) ->
    profile-aware default.
    """
    for key in ("inventory_json", "inventory_path", "INVENTORY_JSON"):
        val = _PLUGIN_CONFIG.get(key)
        if val:
            return Path(val)
    env_val = os.environ.get("INVENTORY_JSON")
    if env_val:
        return Path(env_val)
    return _hermes_home() / "inventory.json"


def load_inventory() -> dict | None:
    """Load inventory.json if it exists and is valid."""
    try:
        path = inventory_json()
        if path.exists():
            return json.loads(path.read_text())
    except Exception:  # noqa: BLE001
        pass
    return None


def cmd_inventory_where(term: str, as_json: bool = False) -> str:
    """Tool handler for inventory_where (never raises; returns JSON when as_json or on error/miss-no-hits, else readable text)."""
    try:
        return _where_impl(term, as_json)
    except Exception as exc:  # noqa: BLE001 - a tool call must never raise
        return json.dumps({
            "query": term,
            "hits": [],
            "error": f"inventory lookup failed: {type(exc).__name__}: {exc}",
        })


def _where_impl(term: str, as_json: bool = False) -> str:
    if not term or not str(term).strip():
        result = {"query": term, "hits": [], "error": "term must not be empty"}
        return json.dumps(result)
    inv = load_inventory()
    if not inv:
        result = {"query": term, "hits": [], "error": "inventory.json not found or invalid"}
        return json.dumps(result)

    term_l = term.lower()
    hits = []

    # skills
    s = inv.get("skills", {})
    if s.get("available"):
        for name in s.get("names", []):
            if term_l in name.lower():
                hits.append({
                    "section": "skills",
                    "item": name,
                    "detail": f"{s.get('by_source', {}).get(name, 'local')}"
                })

    # repos owned
    r = inv.get("repos", {})
    if r.get("available"):
        for repo in r.get("local_repos", []):
            if term_l in repo.lower():
                hits.append({
                    "section": "repos_owned",
                    "item": repo,
                    "detail": f"LOCAL — {Path.home()}/projects/{repo.split('/')[-1]}"
                })
        # foreign clones
        repos_json = _hermes_home() / "repos.json"
        try:
            data = json.loads(repos_json.read_text()) if repos_json.exists() else {}
        except Exception:  # noqa: BLE001
            data = {}
        for fc in data.get("foreign_clones", []):
            repo = fc.get("repo", "")
            if term_l in repo.lower():
                path = fc.get("local_paths", ["?"])[0]
                hits.append({
                    "section": "repos_foreign",
                    "item": repo,
                    "detail": f"LOCAL — {Path.home()}/{path}"
                })

    # mcp servers
    t = inv.get("tools", {})
    if t.get("available"):
        for srv in t.get("mcp_servers", []):
            if term_l in srv.get("name", "").lower():
                en = "enabled" if srv.get("enabled") else "disabled"
                hits.append({
                    "section": "mcp_servers",
                    "item": srv["name"],
                    "detail": f"{en} → {srv.get('command') or '—'}"
                })

    # cli tools
    if t.get("available"):
        for name, path in t.get("cli_tools", {}).items():
            if term_l in name.lower():
                hits.append({
                    "section": "cli_tools",
                    "item": name,
                    "detail": path or "**absent**"
                })

    # providers — custom providers, their model ids, aliases
    pr = inv.get("providers", {})
    if pr.get("available"):
        for c in pr.get("custom_providers", []):
            if term_l in c.get("name", "").lower():
                hits.append({
                    "section": "providers",
                    "item": c["name"],
                    "detail": f"{c.get('base_url', '—')} → "
                              f"{c.get('default_model') or c.get('model') or '—'}"
                })
            for mid in c.get("models", []):
                if term_l in mid.lower():
                    hits.append({
                        "section": "provider_models",
                        "item": mid,
                        "detail": f"custom provider `{c['name']}`"
                    })
        for ak, av in pr.get("aliases", {}).items():
            if term_l in ak.lower() or term_l in av.lower():
                hits.append({
                    "section": "provider_aliases",
                    "item": ak,
                    "detail": av
                })

    # plugins — names and tool names
    plg = inv.get("plugins", {})
    if plg.get("available"):
        for pg in plg.get("plugins", []):
            if term_l in pg.get("name", "").lower():
                hits.append({
                    "section": "plugins",
                    "item": pg["name"],
                    "detail": f"{pg.get('version', '?')} ({pg.get('kind', '?')})"
                })
            for tool in pg.get("tools", []):
                if term_l in tool.lower():
                    hits.append({
                        "section": "plugins",
                        "item": tool,
                        "detail": f"tool of plugin `{pg['name']}`"
                    })

    # cron jobs — names and schedules
    crn = inv.get("cron", {})
    if crn.get("available"):
        for j in crn.get("jobs", []):
            if term_l in j.get("name", "").lower() or \
                    term_l in (j.get("schedule") or "").lower():
                hits.append({
                    "section": "cron_jobs",
                    "item": j["name"],
                    "detail": f"`{j.get('schedule', '—')}` "
                              f"{'on' if j.get('enabled') else 'off'}"
                })

    # profiles — names
    pfs = inv.get("profiles", {})
    if pfs.get("available"):
        for pr_ in pfs.get("profiles", []):
            if term_l in pr_["name"].lower():
                hits.append({
                    "section": "profiles",
                    "item": pr_["name"],
                    "detail": f"{pr_['skills']} skills, "
                              f"cron {pr_['cron_enabled']}/{pr_['cron_total']}"
                })

    # models
    m = inv.get("models", {})
    if m.get("available"):
        for mo in m.get("models", []):
            if term_l in mo.get("name", "").lower():
                hits.append({
                    "section": "models",
                    "item": mo["name"],
                    "detail": f"{mo['size']} — {mo['path']}"
                })

    # key packages
    a = inv.get("apps", {})
    if a.get("available"):
        for k, v in a.get("key_packages", {}).items():
            if term_l in k.lower():
                hits.append({
                    "section": "key_packages",
                    "item": k,
                    "detail": v
                })

    if not hits:
        result = {"query": term, "hits": []}
        if as_json:
            return json.dumps(result)
        return f"MISS: {term} — not found in any section"

    if as_json:
        return json.dumps({"query": term, "hits": hits})

    # human output
    by_section: dict[str, list[dict]] = {}
    for h in hits:
        by_section.setdefault(h["section"], []).append(h)

    section_order = [
        "skills", "repos_owned", "repos_foreign",
        "mcp_servers", "cli_tools", "providers", "provider_models",
        "provider_aliases", "plugins", "cron_jobs", "profiles", "models",
        "key_packages"
    ]
    section_labels = {
        "skills": "SKILLS",
        "repos_owned": "REPOS (owned)",
        "repos_foreign": "REPOS (foreign)",
        "mcp_servers": "MCP SERVERS",
        "cli_tools": "CLI TOOLS",
        "providers": "PROVIDERS",
        "provider_models": "PROVIDER MODELS",
        "provider_aliases": "PROVIDER ALIASES",
        "plugins": "PLUGINS",
        "cron_jobs": "CRON JOBS",
        "profiles": "PROFILES",
        "models": "MODELS",
        "key_packages": "KEY PACKAGES",
    }

    out = []
    for sec in section_order:
        if sec not in by_section:
            continue
        out.append(section_labels[sec])
        out.append("")
        for h in by_section[sec]:
            out.append(f"  {h['item']}         ({h['detail']})")
        out.append("")
    return "\n".join(out).rstrip()


def cmd_inventory_summary() -> str:
    """Tool handler for inventory_summary (never raises; one-line digest)."""
    try:
        return _summary_impl()
    except Exception as exc:  # noqa: BLE001 - a tool call must never raise
        return f"INVENTORY unavailable — {type(exc).__name__}: {exc}"


def _summary_impl() -> str:
    inv = load_inventory()
    if not inv:
        return "INVENTORY unavailable — no inventory.json"

    r, s, t, a, m, sv = (inv.get("repos", {}), inv.get("skills", {}), inv.get("tools", {}),
                         inv.get("apps", {}), inv.get("models", {}), inv.get("services", {}))
    parts = []
    if r.get("available"):
        parts.append(f"repos {r['owned_total']} ({r['local']}L/{r['online_only']}O)")
    else:
        parts.append("repos N/A")
    if s.get("available"):
        src = "/".join(f"{v}{k[:1]}" for k, v in s.get("by_source", {}).items())
        parts.append(f"skills {s['total']} ({src})")
    else:
        parts.append("skills N/A")
    if t.get("available"):
        parts.append(f"mcp {len(t.get('mcp_enabled', []))}/{t.get('mcp_total', '?')}")
    else:
        parts.append("mcp N/A")
    p = inv.get("providers", {})
    if p.get("available"):
        parts.append(f"providers {len(p.get('custom_providers', []))}")
    pl = inv.get("plugins", {})
    if pl.get("available"):
        parts.append(f"plugins {pl.get('count', '?')}")
    cr = inv.get("cron", {})
    if cr.get("available"):
        parts.append(f"cron {cr.get('enabled', '?')}/{cr.get('total', '?')}")
    pf = inv.get("profiles", {})
    if pf.get("available"):
        parts.append(f"profiles {pf.get('count', '?')}")
    if a.get("available"):
        parts.append(f"pkgs {a['count']}")
    else:
        parts.append("pkgs N/A")
    if m.get("available"):
        parts.append(f"models {m['count']} ({m['total_size']})")
    else:
        parts.append("models N/A")
    if sv.get("available"):
        parts.append(f"services {sv['count']}/{sv.get('running_total', 0) + sv.get('user_running_total', 0)}")
    else:
        parts.append("services N/A")
    if sv.get("user_scope_error"):
        parts[-1] += " (user scope N/A)"
    stamp = inv.get("generated_at", "?")[:16].replace("T", " ")
    return f"INVENTORY {stamp} | " + " | ".join(parts)


# Hermes plugin entry point
def register(ctx) -> None:
    """Register the inventory plugin tools and commands with Hermes."""
    global _PLUGIN_CONFIG
    # Pull plugin config (profile-aware) so env vars are no longer required.
    try:
        cfg = {}
        for key in ("inventory_json", "inventory_path", "INVENTORY_JSON",
                    "inventory_digest", "HERMES_INVENTORY_DIGEST", "digest"):
            try:
                v = ctx.get_config(key, None)
            except Exception:  # noqa: BLE001
                v = None
            # Only accept real scalar config values (ignore mocks / None).
            if isinstance(v, (str, bool, int, float, Path)) and v not in (None, "", False):
                cfg[key] = v
        _PLUGIN_CONFIG.update(cfg)
    except Exception:  # noqa: BLE001
        pass

    # Register the `inventory_where` tool (callable from agents)
    ctx.register_tool(
        name="inventory_where",
        toolset="inventory",
        schema={
            "name": "inventory_where",
            "description": "Search the live inventory digest for a capability across all sections (skills, repos, MCP, CLIs, models, key packages).",
            "parameters": {
                "type": "object",
                "properties": {
                    "term": {"type": "string", "description": "Search term (substring, case-insensitive)"},
                    "json": {"type": "boolean", "description": "Emit machine-readable JSON", "default": False}
                },
                "required": ["term"],
            },
        },
        handler=lambda args, **kw: cmd_inventory_where(args.get("term", ""), args.get("json", False)),
        description="Search the live inventory digest for a capability across all sections (skills, repos, MCP, CLIs, models, key packages).",
    )

    # Register the `inventory_summary` tool
    ctx.register_tool(
        name="inventory_summary",
        toolset="inventory",
        schema={
            "name": "inventory_summary",
            "description": "One-line inventory digest for session bootstrap / memory layer.",
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
        handler=lambda _args, **kw: cmd_inventory_summary(),
        description="One-line inventory digest for session bootstrap / memory layer.",
    )

    # Register the CLI subcommand: `hermes inventory where <term> [--json]`
    # Exposed via the two tools above; see README for CLI usage.

    # Name hints hook (opt-in, default OFF). Read separately: the config loop
    # above drops False and must not store this key.
    try:
        _nh = ctx.get_config("name_hints", None)
    except Exception:  # noqa: BLE001
        _nh = None
    _name_hints_on = _nh is True or (
        isinstance(_nh, str) and _nh.lower() in ("1", "true", "yes", "on")
    )
    if _name_hints_on:
        try:
            from .name_hints import build_hint as _build_name_hint
        except ImportError:
            from name_hints import build_hint as _build_name_hint

        def _name_hint_hook(**kwargs):
            try:
                if kwargs.get("platform") == "cron":
                    return None
                text = _build_name_hint(
                    kwargs.get("user_message"),
                    kwargs.get("conversation_history"),
                    _hermes_home(),
                    Path.home(),
                    _hermes_home() / "repos.json",
                )
                if text:
                    return {"context": text}
            except Exception as exc:  # noqa: BLE001
                frame = exc.__traceback__
                while frame.tb_next:
                    frame = frame.tb_next
                # Type and line only: never the exception text, never user text.
                logging.getLogger(__name__).warning(
                    "name hint hook failed: %s at line %s", type(exc).__name__, frame.tb_lineno)
                return None
            return None

        ctx.register_hook("pre_llm_call", _name_hint_hook)

    # Session-start digest (opt-in): env var (backward compat) or plugin config
    digest_on = False
    for key in ("inventory_digest", "HERMES_INVENTORY_DIGEST", "digest"):
        v = _PLUGIN_CONFIG.get(key)
        if v is True or str(v).lower() in ("1", "true", "yes", "on"):
            digest_on = True
            break
    if not digest_on and os.environ.get("HERMES_INVENTORY_DIGEST") == "1":
        digest_on = True
    if digest_on:
        print(cmd_inventory_summary(), file=sys.stderr)


if __name__ == "__main__":
    # CLI test mode
    if len(sys.argv) < 2:
        print("Usage: hermes_inventory_plugin.py where|summary <term> [--json]", file=sys.stderr)
        sys.exit(1)
    if sys.argv[1] == "where":
        term = sys.argv[2] if len(sys.argv) > 2 else ""
        as_json = "--json" in sys.argv
        print(cmd_inventory_where(term, as_json))
    elif sys.argv[1] == "summary":
        print(cmd_inventory_summary())
    else:
        print(f"Unknown command: {sys.argv[1]}", file=sys.stderr)
        sys.exit(1)