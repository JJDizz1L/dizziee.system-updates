#!/usr/bin/env python3
"""Check Arch, AUR, Flatpak, Omarchy, and mise for available updates."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

# Inventory counts ("N pkgs" captions) and package upstream URLs change only
# when packages are installed/removed, so they ride a 24h disk cache instead
# of being re-queried on every poll. Update counts stay live every run.
PKG_COUNTS_TTL_S = 24 * 3600
MAX_CACHE_BYTES = 256 * 1024
MAX_STDOUT_BYTES = 512 * 1024
MAX_LINES = 10000
MAX_PACKAGES = 1000
MAX_NAME_LEN = 200
MAX_VER_LEN = 100
MAX_URL_LEN = 2048

# The Omarchy row has no per-package metadata of its own; both the packaged
# build and a dev checkout upstream to the same repository.
OMARCHY_REPO = "https://github.com/basecamp/omarchy"
# Packages that carry the Omarchy release itself, and where the packaged
# build lives (any other OMARCHY_PATH is a dev checkout).
OMARCHY_PACKAGES = ("omarchy", "omarchy-dev")
OMARCHY_SYSTEM_PATH = "/usr/share/omarchy"
CHECKUPDATES_RETRY_DELAY_S = 2
MISE_REGISTRY_URL = "https://mise.jdx.dev/registry.html"

# `checkupdates`, `pacman -Qu`, and `yay/paru -Qua` all print
# "name oldver -> newver".
VERSION_LINE_RE = re.compile(r"^(\S+)\s+(\S+)\s+->\s+(\S+)$")
GITHUB_RE = re.compile(r"^https?://(?:www\.)?github\.com/([^/]+)/([^/#?]+)", re.I)
GITLAB_HOST_RE = re.compile(r"^https?://(?:www\.)?(gitlab[^/]*)\.([^/]+)/", re.I)
CODEBERG_RE = re.compile(r"^https?://(?:www\.)?codeberg\.org/([^/]+)/([^/#?]+)", re.I)
# mise registry backends that name a GitHub repository directly.
MISE_GITHUB_BACKEND_RE = re.compile(r"^(?:aqua|github):([^/\s]+)/([^/\s]+)$")
# git@host:owner/repo and ssh://git@host/owner/repo remotes.
SSH_REMOTE_RE = re.compile(r"^(?:ssh://)?(?:[^@/]+@)?([^:/]+)[:/](.+)$")

# Omarchy shell plugins are git checkouts under this directory; "updates" are
# commits fetched from origin that HEAD is behind.
PLUGINS_DIR = Path(os.path.expanduser("~")) / ".config" / "omarchy" / "plugins"
GIT_FETCH_TIMEOUT_S = 15


def pkg_counts_cache_path() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(
        os.path.expanduser("~"), ".cache"
    )
    return Path(base) / "omarchy" / "dizziee.system-updates-pkgcounts.json"


def load_cache() -> dict[str, Any] | None:
    """Return {"counts": {...}, "urls": {...}} from the 24h cache, or None."""
    try:
        path = pkg_counts_cache_path()
        if not path.is_file():
            return None
        if time.time() - path.stat().st_mtime > PKG_COUNTS_TTL_S:
            return None
        if path.stat().st_size > MAX_CACHE_BYTES:
            return None
        data = json.loads(path.read_text()[:MAX_CACHE_BYTES])
        counts = data.get("counts")
        urls = data.get("urls")
        if not isinstance(counts, dict) or not isinstance(urls, dict):
            return None
        bounded_counts: dict[str, int] = {}
        for k, v in list(counts.items())[:MAX_PACKAGES]:
            try:
                bounded_counts[str(k)[:MAX_NAME_LEN]] = max(0, min(int(v), 1000000))
            except Exception:
                continue
        bounded_urls: dict[str, str] = {}
        for k, v in list(urls.items())[:MAX_PACKAGES]:
            bounded_urls[str(k)[:MAX_NAME_LEN]] = str(v)[:MAX_URL_LEN]
        return {
            "counts": bounded_counts,
            "urls": bounded_urls,
        }
    except Exception:
        return None


def save_cache(counts: dict[str, int], urls: dict[str, str]) -> None:
    try:
        path = pkg_counts_cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"counts": counts, "urls": urls}))
    except Exception:
        pass


def count_lines(command: list[str], timeout: int = 30) -> int:
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
        if result.returncode != 0:
            return 0
        out = (result.stdout or "")[:MAX_STDOUT_BYTES]
        return len([line for line in out.strip().split("\n")[:MAX_LINES] if line.strip()])
    except Exception:
        return 0


def command_lines(command: list[str], timeout: int = 30, require_ok: bool = True) -> list[str]:
    """Run a command and return its non-empty stdout lines.

    require_ok=False keeps stdout on a nonzero exit: checkupdates exits 2 with
    no output when everything is current, and some helpers are noisy on exit.
    """
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
        if require_ok and result.returncode != 0:
            return []
        out = (result.stdout or "")[:MAX_STDOUT_BYTES]
        return [line for line in out.splitlines()[:MAX_LINES] if line.strip()]
    except Exception:
        return []


def parse_version_lines(lines: list[str]) -> list[dict[str, str]]:
    """Parse "name oldver -> newver" lines into package entries."""
    packages = []
    for raw in lines[:MAX_PACKAGES]:
        line = raw.strip()[:512]
        if not line:
            continue
        match = VERSION_LINE_RE.match(line)
        if match:
            packages.append({"name": match.group(1)[:MAX_NAME_LEN], "from": match.group(2)[:MAX_VER_LEN], "to": match.group(3)[:MAX_VER_LEN]})
            continue
        parts = line.split()
        packages.append(
            {"name": parts[0][:MAX_NAME_LEN], "from": "", "to": parts[1][:MAX_VER_LEN] if len(parts) > 1 else ""}
        )
    return packages


def installed_upstream_urls() -> dict[str, str]:
    """Map installed package name -> upstream URL from local package metadata."""
    if shutil.which("expac"):
        urls: dict[str, str] = {}
        for line in command_lines(["expac", "-Q", "%n|%u"]):
            name, _, url = line.partition("|")
            if name.strip() and url.strip():
                urls[name.strip()] = url.strip()
        return urls
    # Fallback when expac is missing: one bulk `pacman -Qi` parse.
    try:
        result = subprocess.run(["pacman", "-Qi"], capture_output=True, text=True, timeout=60)
    except Exception:
        return {}
    urls = {}
    name = None
    for line in result.stdout.splitlines():
        if line.startswith("Name "):
            name = line.split(":", 1)[1].strip()
        elif line.startswith("URL ") and name:
            urls[name] = line.split(":", 1)[1].strip()
    return urls


def normalize_remote(url: str | None) -> str:
    """Turn a git remote into an https URL (handles git@host:owner/repo)."""
    value = (url or "").strip()
    if not value or value.lower().startswith(("http://", "https://")):
        return value
    if "://" in value and not value.lower().startswith("ssh://"):
        return value
    match = SSH_REMOTE_RE.match(value)
    if match:
        host = match.group(1)
        path = re.sub(r"\.git$", "", match.group(2)).strip("/")
        if host and path:
            return f"https://{host}/{path}"
    return value


def resolve_link(
    upstream: str | None, fallback_url: str = "", fallback_label: str = "Repo", *, commit_history: bool = False
) -> dict[str, str]:
    """Pick a package link: release notes on known code hosts, else the repo.

    Heuristic and offline — no per-package network probe. GitHub, GitLab, and
    Codeberg upstreams get their releases page; anything else links to the
    upstream URL itself, and a missing upstream falls back to the registry page.
    """
    url = normalize_remote(upstream)
    if url:
        match = GITHUB_RE.match(url)
        if match:
            repo = re.sub(r"\.git$", "", match.group(2))
            return {
                "url": f"https://github.com/{match.group(1)}/{repo}/" + ("commits/" if commit_history else "releases"),
                "label": "Commit history" if commit_history else "Release notes",
            }
        if GITLAB_HOST_RE.match(url):
            base = url.split("/-/")[0].split("/tree/")[0].rstrip("/")
            return {"url": base + "/-/releases", "label": "Release notes"}
        match = CODEBERG_RE.match(url)
        if match:
            repo = re.sub(r"\.git$", "", match.group(2))
            return {
                "url": f"https://codeberg.org/{match.group(1)}/{repo}/releases",
                "label": "Release notes",
            }
        return {"url": url, "label": "Repo"}
    return {"url": fallback_url, "label": fallback_label}


def with_links(
    packages: list[dict[str, str]],
    upstream_urls: dict[str, str],
    fallback: Callable[[str], str],
    *, commit_history: bool = False,
) -> list[dict[str, str]]:
    linked = []
    for package in packages:
        # A package may carry its own `upstream` (e.g. a plugin's git remote);
        # otherwise fall back to the shared name -> URL map.
        upstream = package.get("upstream") or upstream_urls.get(package["name"])
        link = resolve_link(upstream, fallback(package["name"]), commit_history=commit_history)
        entry = {k: v for k, v in package.items() if k != "upstream"}
        entry["url"] = link["url"]
        entry["label"] = link["label"]
        linked.append(entry)
    return linked


def arch_fallback_url(name: str) -> str:
    return f"https://archlinux.org/packages/?q={name}"


def aur_fallback_url(name: str) -> str:
    return f"https://aur.archlinux.org/packages/{name}"


def flatpak_fallback_url(name: str) -> str:
    return f"https://flathub.org/apps/{name}"


def aur_helper() -> str | None:
    for helper in ("checkupdates-aur",):
        if shutil.which(helper):
            return helper
    for helper in ("yay", "paru"):
        if shutil.which(helper):
            return helper
    return None


def installed_pkg_names() -> set[str]:
    try:
        result = subprocess.run(["pacman", "-Qq"], capture_output=True, text=True, timeout=30)
        if result.returncode != 0:
            return set()
        return set(result.stdout.split())
    except Exception:
        return set()


def aur_pkg_count() -> int:
    return count_lines(["pacman", "-Qqm"])


def flatpak_pkg_count() -> int:
    return count_lines(["flatpak", "list", "--columns=app"])


def omarchy_pkg_count(installed: set[str]) -> int:
    try:
        result = subprocess.run(["pacman", "-Slq", "omarchy"], capture_output=True, text=True, timeout=30)
        if result.returncode != 0:
            return 0
        return len(set(result.stdout.split()).intersection(installed))
    except Exception:
        return 0


def run_checkupdates() -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(["checkupdates"], capture_output=True, text=True, timeout=30)
    except Exception:
        return None


def checkupdates_busy(result: subprocess.CompletedProcess) -> bool:
    """Whether checkupdates failed because its temp database was locked.

    checkupdates exits 1 for any sync failure, but only the locked-database
    case ("Cannot fetch updates") is worth a retry; other exit-1 errors such
    as a missing fakeroot binary will fail the same way 2 s later.
    """
    return "cannot fetch updates" in (result.stderr or "").lower()


def check_pacman() -> list[dict[str, str]]:
    if shutil.which("checkupdates") is None:
        return []
    # checkupdates syncs into one temp database per user, so a run elsewhere at
    # the same moment (Omarchy's own update widget, this widget on another
    # monitor) makes it exit 1 with "Cannot fetch updates". Retry once in that
    # case before reporting nothing.
    result = run_checkupdates()
    if result is not None and result.returncode == 1 and checkupdates_busy(result):
        time.sleep(CHECKUPDATES_RETRY_DELAY_S)
        result = run_checkupdates()
    if result is None:
        return []
    # checkupdates exits 2 (with no output) when everything is current.
    return parse_version_lines([line for line in result.stdout.splitlines() if line.strip()])


def check_aur(helper: str | None) -> list[dict[str, str]]:
    if helper is None:
        return []
    if helper == "checkupdates-aur":
        return parse_version_lines(command_lines([helper], require_ok=False))
    return parse_version_lines(command_lines([helper, "-Qua"], require_ok=False))


def check_flatpak() -> list[dict[str, str]]:
    if shutil.which("flatpak") is None:
        return []
    lines = command_lines(
        ["flatpak", "remote-ls", "--updates", "--columns=application,version"],
        require_ok=False,
    )
    packages = []
    for line in lines:
        parts = line.split()
        if not parts:
            continue
        packages.append({"name": parts[0], "from": "", "to": parts[-1] if len(parts) > 1 else ""})
    return packages


def check_omarchy(
    pacman_updates: list[dict[str, str]], checkout_update: dict[str, str] | None
) -> list[dict[str, str]]:
    """Omarchy updates, mirroring `omarchy-update-available` without running it.

    The script reports a dev checkout behind its upstream, then the pending
    omarchy/omarchy-dev package line from `checkupdates`. That package line is
    taken from the Arch scan instead: calling the script would start a second
    checkupdates that races the first for its temp database.
    """
    packages = [dict(p) for p in pacman_updates if p["name"] in OMARCHY_PACKAGES]
    if checkout_update is not None:
        packages.insert(0, checkout_update)
    return packages


def omarchy_checkout_update() -> dict[str, str] | None:
    """A dev checkout of Omarchy (OMARCHY_PATH) behind its upstream, else None."""
    path = os.environ.get("OMARCHY_PATH", "").rstrip("/")
    if not path or path == OMARCHY_SYSTEM_PATH:
        return None
    checkout = Path(path)
    upstream = _run_git(
        ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"], checkout
    )
    if upstream is None or upstream.returncode != 0 or not upstream.stdout.strip():
        return None
    ref = upstream.stdout.strip()
    _run_git(["fetch", "--quiet"], checkout, timeout=10)
    behind = _run_git(["rev-list", "--count", f"HEAD..{ref}"], checkout)
    count = behind.stdout.strip() if behind is not None and behind.returncode == 0 else ""
    if not count.isdigit() or int(count) == 0:
        return None
    noun = "commit" if count == "1" else "commits"
    return {"name": "omarchy-dev-checkout", "from": "", "to": f"{count} new {noun} on {ref}"}


def git_plugin_dirs() -> list[Path]:
    """Installed Omarchy shell plugins that are git checkouts."""
    try:
        if not PLUGINS_DIR.is_dir():
            return []
        return sorted(d for d in PLUGINS_DIR.iterdir() if (d / ".git").is_dir())
    except Exception:
        return []


def _run_git(args: list[str], cwd: Path, timeout: int = GIT_FETCH_TIMEOUT_S, restrict_protocols: bool = False):
    try:
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        env.setdefault("GIT_SSH_COMMAND", "ssh -oBatchMode=yes")
        if restrict_protocols:
            # A plugin is an untrusted checkout. Its .git/config can name an
            # ext:: transport or a core.fsmonitor command, both of which run
            # shell code during what looks like a harmless fetch. Restrict the
            # transports and disable the config-driven monitor for this repo.
            env["GIT_ALLOW_PROTOCOL"] = "https:ssh"
            args = ["-c", "core.fsmonitor=false", *args]
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
    except Exception:
        return None


def plugin_update(dir_path: Path) -> dict[str, str] | None:
    """Return a package entry for a plugin behind origin, else None.

    Mirrors `omarchy-plugin-update`: fetch origin HEAD, then count the commits
    FETCH_HEAD has that HEAD lacks. Offline plugins, and checkouts that are
    only ahead of origin (local work, a feature branch), are skipped: the
    updater has nothing to pull for them.
    """
    fetch = _run_git(["fetch", "--quiet", "origin", "HEAD"], dir_path, restrict_protocols=True)
    if fetch is None or fetch.returncode != 0:
        return None
    head = _run_git(["rev-parse", "HEAD"], dir_path, restrict_protocols=True)
    upstream = _run_git(["rev-parse", "FETCH_HEAD"], dir_path, restrict_protocols=True)
    if head is None or upstream is None or head.returncode != 0 or upstream.returncode != 0:
        return None
    head_sha = head.stdout.strip()
    upstream_sha = upstream.stdout.strip()
    if not head_sha or not upstream_sha or head_sha == upstream_sha:
        return None
    behind = _run_git(["rev-list", "--count", "HEAD..FETCH_HEAD"], dir_path, restrict_protocols=True)
    count = behind.stdout.strip() if behind is not None and behind.returncode == 0 else ""
    if not count.isdigit() or count == "0":
        return None
    label = f"{count} new commit" + ("" if count == "1" else "s")
    remote = _run_git(["remote", "get-url", "origin"], dir_path, restrict_protocols=True)
    remote_url = remote.stdout.strip() if remote is not None and remote.returncode == 0 else ""
    return {
        "name": dir_path.name,
        "from": head_sha[:7],
        "to": label,
        "upstream": remote_url,
    }


def check_plugins(dirs: list[Path]) -> list[dict[str, str]]:
    if not dirs:
        return []
    # Each plugin is an independent network fetch; run a bounded number
    # concurrently so a large plugin collection cannot fan out unbounded.
    with ThreadPoolExecutor(max_workers=min(len(dirs), 4)) as pool:
        results = list(pool.map(plugin_update, dirs))
    return [entry for entry in results if entry is not None]


def mise_binary() -> str | None:
    return shutil.which("mise")


def run_mise_outdated(binary: str, release_age: str | None) -> dict[str, Any] | None:
    """Run `mise outdated --json` and return the parsed object, or None on failure.

    mise resolves the current directory's config, so pin cwd to the user's home
    to read the global config instead of an incidental project directory.
    """
    env = os.environ.copy()
    if release_age is not None:
        env["MISE_MINIMUM_RELEASE_AGE"] = release_age
    try:
        result = subprocess.run(
            [binary, "outdated", "--json"],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=os.path.expanduser("~"),
            env=env,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    # Some mise builds reject MISE_MINIMUM_RELEASE_AGE=0 ("Invalid date or
    # duration: 0") but still print "{}" with exit 0, which would read as
    # "everything current". Treat that as a failed probe so the caller can
    # retry without the override.
    if release_age is not None and "invalid date or duration" in result.stderr.lower():
        return None
    return data


def check_mise(binary: str | None) -> list[dict[str, str]]:
    if binary is None:
        return []
    # Mirror what `omarchy update` installs: omarchy-update-mise runs
    # `MISE_MINIMUM_RELEASE_AGE=0 mise up`, so drop mise's release cooldown to
    # count the versions that command would actually pull in. Fall back to the
    # plain query on mise builds that reject the override.
    outdated = run_mise_outdated(binary, "0")
    if outdated is None:
        outdated = run_mise_outdated(binary, None)
    if not outdated:
        return []
    packages = []
    for key, info in outdated.items():
        info = info if isinstance(info, dict) else {}
        current = str(info.get("current") or "")
        latest = str(info.get("latest") or info.get("requested") or "")
        # `mise outdated --json` reports tools that are not installed with
        # current=null, and `mise up` (what the Update button and
        # omarchy-update-mise run) only upgrades installed tools. Skip missing
        # or already-current entries so the count matches what `mise up` would
        # actually pull in.
        if not current or not latest or current == latest:
            continue
        name = str(key).split("@")[0]
        packages.append({"name": name, "from": current, "to": latest})
    return packages


def mise_tool_urls(binary: str | None) -> dict[str, str]:
    """Map mise tool name -> GitHub repo URL using a single `mise registry` call.

    Only backends that name a repository directly (aqua:/github:) resolve; core
    and language-runner backends fall back to the registry page at link time.
    """
    if binary is None:
        return {}
    urls: dict[str, str] = {}
    for line in command_lines([binary, "registry"], require_ok=False):
        parts = line.split()
        if not parts:
            continue
        tool = parts[0]
        for token in parts[1:]:
            match = MISE_GITHUB_BACKEND_RE.match(token)
            # aqua ids are sometimes reverse-DNS (atlassian.com/acli), which is
            # not a GitHub owner/repo; GitHub names never contain dots.
            if match and "." not in match.group(1):
                urls[tool] = f"https://github.com/{match.group(1)}/{match.group(2)}"
                break
    return urls


def mise_tool_count(binary: str | None) -> int:
    if binary is None:
        return 0
    try:
        result = subprocess.run(
            [binary, "ls", "--current", "--installed", "--json"],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=os.path.expanduser("~"),
        )
        if result.returncode != 0:
            return 0
        data = json.loads(result.stdout)
        return len(data) if isinstance(data, dict) else 0
    except Exception:
        return 0


def aur_update_cmd(helper: str | None) -> str:
    if helper is None:
        return ""
    if helper == "checkupdates-aur":
        return f"{helper}; echo; read -n 1 -s -r -p 'Done. Press any key to close'"
    return f"{helper} -Sua; echo; read -n 1 -s -r -p 'Done. Press any key to close'"


def collect_repo(id: str, name: str, packages: list[dict[str, str]], pkg_count: int, icon: str, update_cmd: str, installed: bool, updater: str = "") -> dict[str, Any]:
    return {
        "id": id,
        "name": name,
        "count": len(packages),
        "pkgCount": pkg_count,
        "icon": icon,
        "updateCmd": update_cmd,
        # The widget rebuilds the update command from this fixed enum instead
        # of trusting updateCmd read back from a user-writable cache.
        "updater": updater,
        "installed": installed,
        "packages": packages,
    }


def mise_fallback_url(name: str) -> str:
    return MISE_REGISTRY_URL


def omarchy_fallback_url(name: str) -> str:
    return OMARCHY_REPO


def main() -> int:
    helper = aur_helper()
    flatpak_installed = shutil.which("flatpak") is not None
    mise = mise_binary()

    cache = load_cache()
    # A cache written before the mise source existed lacks its count key;
    # recompute the whole inventory once rather than reporting 0 mise tools
    # (or an empty URL map) for a day.
    if cache is not None and "mise" not in cache["counts"]:
        cache = None

    # Installed git-managed shell plugins (local listing; cheap every run).
    plugin_dirs = git_plugin_dirs()

    # Repo checks hit the network and are independent; run them concurrently so
    # total scan time is the slowest single check instead of the sum of all.
    with ThreadPoolExecutor(max_workers=6) as pool:
        f_pacman = pool.submit(check_pacman)
        f_aur = pool.submit(check_aur, helper)
        f_flatpak = pool.submit(check_flatpak) if flatpak_installed else None
        f_checkout = pool.submit(omarchy_checkout_update)
        f_mise = pool.submit(check_mise, mise) if mise is not None else None
        f_plugins = pool.submit(check_plugins, plugin_dirs) if plugin_dirs else None

    pacman_updates = f_pacman.result()
    aur_updates = f_aur.result()
    flatpak_updates = f_flatpak.result() if f_flatpak else []
    omarchy_updates = check_omarchy(pacman_updates, f_checkout.result())
    mise_updates = f_mise.result() if f_mise else []
    plugin_updates = f_plugins.result() if f_plugins else []

    if cache is not None:
        counts = cache["counts"]
        upstream_urls = cache["urls"]
        pacman_pkgs = counts.get("pacman", 0)
        aur_pkgs = counts.get("aur", 0) if helper is not None else 0
        flatpak_pkgs = counts.get("flatpak", 0) if flatpak_installed else 0
        omarchy_pkgs = counts.get("omarchy", 0)
        mise_pkgs = counts.get("mise", 0) if mise is not None else 0
    else:
        installed = installed_pkg_names()
        upstream_urls = installed_upstream_urls()
        pacman_pkgs = len(installed)
        aur_pkgs = aur_pkg_count() if helper is not None else 0
        flatpak_pkgs = flatpak_pkg_count() if flatpak_installed else 0
        omarchy_pkgs = omarchy_pkg_count(installed)
        mise_pkgs = mise_tool_count(mise) if mise is not None else 0
        save_cache(
            {
                "pacman": pacman_pkgs,
                "aur": aur_pkgs,
                "flatpak": flatpak_pkgs,
                "omarchy": omarchy_pkgs,
                "mise": mise_pkgs,
            },
            upstream_urls,
        )

    mise_urls = mise_tool_urls(mise) if mise is not None else {}

    repos = [
        collect_repo("pacman", "Arch",
            with_links(pacman_updates, upstream_urls, arch_fallback_url),
            pacman_pkgs, "arch-logo.svg",
            "sudo env OMARCHY_ALLOW_DIRECT_PACMAN=1 pacman -Syu; echo; read -n 1 -s -r -p 'Done. Press any key to close'",
            True),
        collect_repo("aur", "AUR",
            with_links(aur_updates, upstream_urls, aur_fallback_url),
            aur_pkgs, "arch-logo.svg",
            aur_update_cmd(helper),
            helper is not None,
            updater=helper or ""),
        collect_repo("flatpak", "Flatpak",
            with_links(flatpak_updates, {}, flatpak_fallback_url),
            flatpak_pkgs, "flatpak.svg",
            "flatpak update; echo; read -n 1 -s -r -p 'Done. Press any key to close'",
            flatpak_installed),
        collect_repo("omarchy", "Omarchy",
            with_links(omarchy_updates, upstream_urls, omarchy_fallback_url),
            omarchy_pkgs, "omarchy.svg",
            "omarchy update; echo; read -n 1 -s -r -p 'Done. Press any key to close'",
            True),
        collect_repo("plugins", "Plugins & Themes",
            with_links(plugin_updates, {}, lambda name: "", commit_history=True),
            len(plugin_dirs), "plugins.svg",
            "omarchy plugin update --yes; omarchy theme update; echo; read -n 1 -s -r -p 'Done. Press any key to close'",
            bool(plugin_dirs)),
        collect_repo("mise", "mise",
            with_links(mise_updates, mise_urls, mise_fallback_url),
            mise_pkgs, "mise.svg",
            "MISE_MINIMUM_RELEASE_AGE=0 mise up; if gum confirm --default=false 'Prune unused mise versions and clear the mise cache?'; then mise prune --yes; mise cache clear; fi; echo; read -n 1 -s -r -p 'Done. Press any key to close'",
            mise is not None),
    ]

    # The Omarchy row repeats the omarchy package from the Arch row (the Arch
    # upgrade installs it too); count that update once.
    pacman_names = {p["name"] for p in pacman_updates}
    omarchy_only = [p for p in omarchy_updates if p["name"] not in pacman_names]
    total = (len(pacman_updates) + len(aur_updates) + len(flatpak_updates)
             + len(omarchy_only) + len(plugin_updates) + len(mise_updates))

    result = {
        "repos": repos,
        "total": total,
    }

    print(json.dumps(result, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
