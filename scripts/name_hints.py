"""Read-only, opt-in host facts for names in a user message (stdlib only)."""
from __future__ import annotations

import json
import logging
import re
import shutil
from datetime import datetime
from pathlib import Path

_HEADER = "From this host's inventory (names found in the message; not a complete list of what is here):"
_WORD = r"[A-Za-z0-9][A-Za-z0-9._-]*[A-Za-z0-9]"
_TOKEN = re.compile(_WORD)
_PAIR = re.compile(r"(?<![A-Za-z0-9._-])([A-Za-z0-9][A-Za-z0-9._-]*)/(" + _WORD + ")")
_PATH_CHAR = r"A-Za-z0-9/._~\\-"
_HINT_LINE = re.compile(r"- (" + _WORD + r"): ")


def _norm(name):
    return name.lower().replace("_", "-")


def _shown(item):
    """Names whose hint line Hermes really sent with an earlier user message."""
    api_content = item.get("api_content")
    if isinstance(api_content, str):
        text = api_content
    else:
        content = item.get("content")
        if not isinstance(content, list):
            return set()  # plain str content without api_content shows nothing
        text = "".join(p["text"] for p in content
                       if isinstance(p, dict) and isinstance(p.get("text"), str))
    names = set()
    # The hint sits at the end, so the text is read whole, never truncated.
    for header in re.finditer(re.escape(_HEADER), text):
        lines = text[header.end():].split("\n")
        if lines[0]:  # the header line itself must end here
            continue
        for line in lines[1:]:
            hit = _HINT_LINE.match(line)
            if not hit:  # stop at the first line that is not a hint line
                break
            names.add(_norm(hit[1]))
    return names


def _safe(value, pattern=r"[A-Za-z0-9._/-]+"):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _text(message):
    if isinstance(message, list):
        message = "".join(p["text"] for p in message
                          if isinstance(p, dict) and isinstance(p.get("text"), str))
    return message[:8000] if isinstance(message, str) else ""


def _candidates(text):
    found = []
    for pattern in (_TOKEN, _PAIR):
        for m in pattern.finditer(text):
            before = text[m.start() - 1] if m.start() else ""
            if re.fullmatch("[" + _PATH_CHAR + "]", before) or (before == ":" and pattern is _PAIR):
                continue
            if m.end() < len(text) and text[m.end()] == "/":
                continue
            name = m[2] if pattern is _PAIR else m[0]
            if 6 <= len(name) <= 60 and re.search(r"[-_.0-9]", name):
                found.append((m.end() - len(name), _norm(name), name, m[0] if pattern is _PAIR else None))
    return [item[1:] for item in sorted(found)]


def _read(path):
    # Broken JSON sources are independent of each other and of live folders.
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _records(data, key):
    items = data.get(key, []) if isinstance(data, dict) else data
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _folders(base, pattern="*"):
    return (p for p in sorted(base.glob(pattern))
            if _safe(str(p)) and not p.name.startswith(".") and p.is_dir())


def _date(value):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date().isoformat()
    except (AttributeError, ValueError, TypeError):
        return None


def _display(path, home):
    if path == home:
        return "~"
    return "~/" + str(path.relative_to(home)) if home in path.parents else str(path)


def _matches(full, entries):
    return not full or any(kind in ("repo", "foreign repo") and value["repo"].lower() == full.lower()
                           for kind, value in entries)


def _schedule_safe(value):
    if not isinstance(value, str) or not 0 < len(value) < 60:
        return False
    # Track reachable token ends, avoiding backtracking over overlapping numbers.
    ends = {0}
    for start in range(len(value)):
        if start not in ends:
            continue
        word = re.match(r"(?:every|once|day|at|in)\b|\s", value[start:])
        if word:
            ends.add(start + word.end())
        for pattern in (r"[0-9][0-9:-]*[smhd]?", r"[0-9*/,-]+"):
            number = re.match(pattern, value[start:])
            if number:
                # Every nonempty prefix of either numeric token is also valid.
                ends.update(range(start + 1, start + number.end() + 1))
    return len(value) in ends


def _cron(job, name=None):
    if job.get("enabled") is False:
        date = _date(job.get("paused_at"))
        fact = "cron job, paused since " + date if date else "cron job, off"
    elif job.get("enabled") is True:
        fact = "cron job, on"
    else:
        return None
    if name is not None and job["name"].lower() != name.lower():
        fact = fact.replace("cron job", "cron job " + job["name"], 1)
    schedule, status = job.get("schedule_display"), job.get("last_status")
    if _schedule_safe(schedule):
        fact += ", schedule " + schedule
    if status in ("ok", "error", "failed", "success", "skipped", "timeout"):
        fact += ", last run " + status
        if _date(job.get("last_run_at")):
            fact += " " + _date(job["last_run_at"])
    return fact


def _line(norm, name, entries, hermes, home, repos_json):
    facts, paths = [], []

    def add_path(label, path, detail=""):
        if _safe(str(path)):
            paths.append(path)
            facts.append(f"{label} {_display(path, home)}{detail}")

    # Targeted globs preserve case and underscore equivalence without a tree walk.
    pattern = "".join("[-_]" if c == "-" else f"[{c}{c.upper()}]" if c.isalpha() else c for c in norm)
    for prefix in ("", "*/", "*/*/"):
        for path in _folders(hermes / "skills", prefix + pattern):
            archived = any(part.startswith(".") for part in path.relative_to(hermes / "skills").parts)
            resolved, base = path.resolve(), (hermes / "skills").resolve()
            if resolved.is_relative_to(base):
                archived |= any(part.startswith(".") for part in resolved.relative_to(base).parts)
            if not archived and (path / "SKILL.md").is_file():
                add_path("installed skill", path)
    for path in _folders(hermes / "profiles", pattern):
        add_path("bot profile", path)
    repos = [(kind, value) for kind, value in entries if kind in ("repo", "foreign repo")]
    clones, unchecked = {}, set()
    for kind, repo in repos:
        local_paths = repo.get("local_paths") or []
        for relative in local_paths if isinstance(local_paths, list) else [None]:
            if (not _safe(relative) or Path(relative).is_absolute() or ".." in relative
                    or not _safe(str(home / relative))):
                unchecked.add(repo["repo"])
                continue
            path = home / relative
            if (path / ".git").exists():
                owners = clones.setdefault(path, [])
                if repo["repo"] not in owners:
                    owners.append(repo["repo"])
    for path, owners in list(clones.items())[:3]:
        add_path("git clone", path, f" ({', '.join(owners)})")
    if len(clones) > 3:
        facts.append(f"and {len(clones) - 3} more")
    if repos and not clones:
        for kind, repo in repos:
            if kind == "foreign repo":
                continue
            archived = " (archived)" if repo.get("archived") is True else ""
            if repo["repo"] in unchecked:
                detail = "a clone is recorded at a path not shown here"
            elif repo.get("local_paths"):
                detail = "its recorded clone is gone"
            else:
                date = datetime.fromtimestamp(repos_json.stat().st_mtime).date()
                detail = f"no clone seen in the scan of {date}"
            facts.append(f"GitHub repo {repo['repo']}{archived}, {detail}")
    for kind, value in entries:
        if kind in ("folder", "plugin folder") and value not in paths:
            add_path(kind, value)
        elif kind == "cron":
            fact = _cron(value, name)
            if fact:
                facts.append(fact)
    command = shutil.which(name)
    if command:
        add_path("command", Path(command))
    return (f"- {name}: " + "; ".join(facts) if facts else None), paths


def build_hint(user_message, conversation_history, hermes_home, home, repos_json):
    """Return a bounded factual hint, or None; never let a hint break a turn."""
    try:
        text = _text(user_message)
        candidates = _candidates(text)
        if not candidates:
            return None
        hermes, home, repos_json = Path(hermes_home), Path(home), Path(repos_json)
        history = conversation_history if isinstance(conversation_history, list) else []
        users = [item for item in history if isinstance(item, dict) and item.get("role") == "user"]
        known = {}

        def remember(name, kind, value):
            known.setdefault(_norm(name), []).append((kind, value))

        data = _read(repos_json)
        for key in ("our_repos", "foreign_clones"):
            for repo in _records(data, key) if isinstance(data, dict) else []:
                full = repo.get("repo")
                if _safe(full, r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+"):
                    owner, name = full.split("/")
                    if owner != name:
                        remember(name, "repo" if key == "our_repos" else "foreign repo", repo)
        for base, kind in ((home / "projects", "folder"), (hermes / "projects", "folder"),
                           (hermes / "plugins", "plugin folder")):
            for path in _folders(base):
                if kind == "folder" or (path / "plugin.yaml").is_file():
                    remember(path.name, kind, path)
        for job in _records(_read(hermes / "cron/jobs.json"), "jobs"):
            if _safe(job.get("name"), r"[A-Za-z0-9._-]+"):
                remember(job["name"], "cron", job)
        if not any(norm in known for norm, _, _ in candidates):
            return None
        seen = set()
        for item in users[:-1]:
            seen |= _shown(item)
        result, count = _HEADER, 0
        for norm, name, full in candidates:
            entries = known.get(norm, [])
            if norm in seen or not entries or not _matches(full, entries):
                continue
            line, paths = _line(norm, name, entries, hermes, home, repos_json)
            spellings = [str(p) for p in paths] + [_display(p, home) for p in paths]
            if not line or any(re.search(
                    rf"(?<![{_PATH_CHAR}]){re.escape(p)}(?![{_PATH_CHAR}])", text) for p in spellings):
                continue
            if len(result) + 1 + len(line) > 900:
                break
            result += "\n" + line
            seen.add(norm)
            count += 1
            if count == 4:
                break
        return result if count else None
    except Exception as exc:  # noqa: BLE001 - a hint must never break a turn
        frame = exc.__traceback__
        while frame.tb_next:
            frame = frame.tb_next
        # Type and line only: never the exception text, never user text.
        logging.getLogger(__name__).warning(
            "name hint failed: %s at line %s", type(exc).__name__, frame.tb_lineno)
        return None
