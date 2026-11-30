#!/usr/bin/env python3
"""Fail-closed QuI completion views to Upload Assistant."""

from __future__ import annotations

import argparse
import ast
import fcntl
from contextlib import closing
import ipaddress
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

HASH = re.compile(r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}")
DEFAULT_QUI_DB = Path.home() / ".config/qui/qui.db"
DEFAULT_STATE_DIR = Path.home() / ".local/state/upload-assistant-auto-upload"
DEFAULT_CONTENT_ROOT = Path.home() / "data/torrents"


@dataclass(frozen=True)
class AutomationContext:
    view_name: str
    view: dict
    trackers: list[str]
    ua_dir: Path
    user_data_dir: Path
    content_root: Path
    qbit: str
    state_dir: Path
    logs_dir: Path
    state_path: Path
    lock_path: Path


def parse_trackers(value: str | list[str]) -> list[str]:
    parts = value.split(",") if isinstance(value, str) else value
    trackers = list(dict.fromkeys(item.strip().upper() for item in parts if isinstance(item, str) and item.strip()))
    if not trackers or any(not re.fullmatch(r"[A-Z0-9_]+", item) for item in trackers):
        raise ValueError("tracker list is empty or malformed")
    return trackers


def is_forbidden_source(urls: list[str], excluded: list[str]) -> bool:
    domains = [item.lower().strip().removeprefix("*.").removeprefix(".").rstrip(".") for item in excluded if isinstance(item, str) and item.strip()]
    for url in urls:
        host = urllib.parse.urlsplit(url if "://" in url else "//" + url).hostname or ""
        host = host.lower().rstrip(".")
        if any(host == domain or host.endswith("." + domain) for domain in domains):
            return True
    return False


def _config_value(node: ast.AST) -> ast.AST | None:
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "config":
        return node.value
    if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "config" for target in node.targets):
        return node.value
    return None


def read_config(path: Path) -> dict:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in tree.body:
        value = _config_value(node)
        if value is None:
            continue
        config = ast.literal_eval(value)
        if isinstance(config, dict):
            return config
    raise ValueError("Upload Assistant config has no literal config dictionary")


def default_trackers(config: dict) -> list[str]:
    return parse_trackers(config.get("TRACKERS", {}).get("default_trackers", ""))


def load_book_trackers(path: Path) -> list[str]:
    values = json.loads(path.read_text(encoding="utf-8"))
    return parse_trackers(values.get("book_trackers", []))


def _read_view_filters(path: Path, name: str) -> dict:
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)) as db:
        rows = db.execute("SELECT filters FROM filter_views WHERE name = ?", (name,)).fetchall()
    if len(rows) != 1:
        raise RuntimeError(f"QuI view {name!r} is missing or ambiguous")
    view = json.loads(rows[0][0])
    if not isinstance(view, dict):
        raise RuntimeError(f"QuI view {name!r} has malformed filters")
    return view


def _validate_view_exclusions(view: dict, name: str, required: list[str]) -> None:
    excluded = view.get("excludeTrackers")
    if view.get("excludeStatus") or not isinstance(excluded, list) or not excluded:
        raise RuntimeError(f"QuI view {name!r} is missing safe source exclusions")
    normalized = {str(value).lower().strip().removeprefix("*.").removeprefix(".").rstrip(".") for value in excluded if isinstance(value, str)}
    if not required or not set(required).issubset(normalized):
        raise RuntimeError(f"QuI view {name!r} is missing a required source exclusion")


def _validate_view_lists(view: dict, name: str) -> None:
    keys = ("categories", "excludeCategories", "tags", "excludeTags", "trackers")
    if any(not isinstance(view.get(key, []), list) or not all(isinstance(item, str) for item in view.get(key, [])) for key in keys):
        raise RuntimeError(f"QuI view {name!r} has malformed list filters")


def read_view(path: Path, name: str, required_exclusions: list[str]) -> dict:
    view = _read_view_filters(path, name)
    if view.get("expr", "") or view.get("status") != ["completed"]:
        raise RuntimeError(f"QuI view {name!r} has unsupported filter semantics")
    _validate_view_exclusions(view, name, required_exclusions)
    _validate_view_lists(view, name)
    return view


def validate_qbit_url(value: str) -> str:
    parts = urllib.parse.urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        raise ValueError("QBIT_URL must be an HTTP URL without embedded user credentials")
    try:
        address = ipaddress.ip_address(parts.hostname)
    except ValueError:
        if parts.hostname.lower() != "localhost":
            raise ValueError("QBIT_URL host must be loopback or a private IP address")
    else:
        if not (address.is_private or address.is_loopback):
            raise ValueError("QBIT_URL host must be loopback or a private IP address")
    return value.rstrip("/")


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, _request, _response, _code, _message, _headers, _new_url):
        return None


def qbit_json(base_url: str, path: str, timeout: int = 15) -> object:
    url = base_url.rstrip("/") + path
    opener = urllib.request.build_opener(NoRedirectHandler())
    with opener.open(url, timeout=timeout) as response:
        return json.load(response)


def collect_tracker_urls(item: dict, rows: object) -> list[str]:
    if not isinstance(rows, list):
        raise RuntimeError("qBittorrent returned an unexpected tracker list")
    urls = [str(item.get("tracker") or "")]
    urls.extend(str(row.get("url") or "") for row in rows if isinstance(row, dict))
    result = [url for url in urls if url]
    if not result:
        raise RuntimeError("qBittorrent returned no tracker URLs")
    return result


def tracker_urls(item: dict, base_url: str) -> list[str]:
    torrent_hash = str(item.get("hash") or "")
    if not HASH.fullmatch(torrent_hash):
        raise ValueError("qBittorrent returned an invalid torrent hash")
    rows = qbit_json(base_url, "/trackers?hash=" + urllib.parse.quote(torrent_hash), 10)
    return collect_tracker_urls(item, rows)


def basic_view_match(item: dict, view: dict) -> bool:
    if item.get("progress") != 1:
        return False
    category = str(item.get("category") or "")
    if view.get("categories") and category not in view["categories"]:
        return False
    if category in view.get("excludeCategories", []):
        return False
    tags = set(filter(None, str(item.get("tags") or "").split(", ")))
    if view.get("tags") and not tags.intersection(view["tags"]):
        return False
    if tags.intersection(view.get("excludeTags", [])):
        return False
    return True


def view_match(item: dict, view: dict, urls: list[str]) -> bool:
    if not basic_view_match(item, view) or is_forbidden_source(urls, view["excludeTrackers"]):
        return False
    trackers = [value.lower() for value in view.get("trackers", []) if isinstance(value, str)]
    blob = " ".join(urls).lower()
    return not trackers or any(tracker in blob for tracker in trackers)


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as output:
        os.fchmod(output.fileno(), 0o600)
        json.dump(state, output, sort_keys=True)
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, path)


def build_ua_args(ua_dir: Path, source: Path, tracker: str, *, site_check: bool) -> list[str]:
    args = [str(ua_dir / ".venv/bin/python"), str(ua_dir / "upload.py"), str(source), "--unattended", "--trackers", tracker]
    if site_check:
        args.extend(("--site-check", "--no-seed", "--skip-imagehost-upload"))
    return args


def run_command(args: list[str], log: Path, data_dir: Path, timeout: int = 1800) -> int:
    env = os.environ.copy()
    env["UA_DATA_DIR"] = str(data_dir)
    with log.open("w", encoding="utf-8") as output:
        os.fchmod(output.fileno(), 0o600)
        try:
            return subprocess.run(args, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT, timeout=timeout, check=False, env=env).returncode
        except subprocess.TimeoutExpired:
            return 124


def strip_terminal_sequences(text: str) -> str:
    escape = "\x1b"
    text = re.sub(escape + r"\[[0-?]*[ -/]*[@-~]", "", text)
    return re.sub(escape + r"\].*?(?:\x07|" + escape + r"\\)", "", text, flags=re.DOTALL)


def exact_ready_line(text: str, tracker: str) -> bool:
    pattern = re.compile(rf"\s*{re.escape(tracker)}\s*:\s*no potential dupes found\.?\s*", re.IGNORECASE)
    return any(pattern.fullmatch(line) for line in strip_terminal_sequences(text).splitlines())


def tracker_auth_failure(text: str, tracker: str) -> bool:
    tracker_name = re.compile(rf"(?<![A-Z0-9_]){re.escape(tracker)}(?![A-Z0-9_])", re.IGNORECASE)
    auth_terms = ("401", "403", "unauthorized", "forbidden", "invalid api key")
    return any(tracker_name.search(line) and any(term in line.lower() for term in auth_terms) for line in text.splitlines())


def history_status(data_dir: Path, source: Path, tracker: str, site_check: bool) -> tuple[str, str] | None:
    database = data_dir / "data/upload_assistant.sqlite3"
    if not database.is_file():
        return None
    with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=5)) as db:
        row = db.execute(
            "SELECT ht.status, hi.infohash FROM history_items AS hi JOIN history_trackers AS ht ON ht.item_id=hi.id "
            "WHERE hi.path=? AND hi.site_check=? AND upper(ht.tracker)=? ORDER BY hi.id DESC LIMIT 1",
            (str(source), int(site_check), tracker.upper()),
        ).fetchone()
    return (str(row[0]), str(row[1] or "")) if row else None


def site_check_text(log: Path) -> str:
    if not log.is_file():
        return ""
    return strip_terminal_sequences(log.read_text(encoding="utf-8", errors="replace"))


def terminal_site_check_result(status: str, text: str, tracker: str) -> str | None:
    lower = text.lower()
    if status in {"dupe", "banned"}:
        return f"skipped:{status}"
    if status == "failed":
        if tracker_auth_failure(text, tracker):
            return "failed:site-check-auth"
        return "retry:site-check-failed"
    if status == "skipped" and exact_ready_line(text, tracker):
        return "ready"
    if "skipped due to specific tracker conditions" in lower:
        return "skipped:tracker-rules"
    if "found potential dupes" in lower:
        return "skipped:dupe"
    return None


def site_check_outcome(run_dir: Path, source: Path, tracker: str, log: Path) -> str:
    result = history_status(run_dir, source, tracker, True)
    if result is None:
        return "retry:site-check-history"
    terminal = terminal_site_check_result(result[0], site_check_text(log), tracker)
    return terminal if terminal is not None else "retry:site-check-incomplete"


def tracker_result_is_retryable(status: str) -> bool:
    return status.startswith("retry:")


def store_tracker_result(entry: dict, tracker: str, status: str) -> None:
    if tracker_result_is_retryable(status):
        entry.pop(tracker, None)
    else:
        entry[tracker] = status


def scrub_run_credentials(data_dir: Path) -> None:
    for name in ("config.py", "tags.json"):
        (data_dir / name).unlink(missing_ok=True)
    shutil.rmtree(data_dir / "cookies", ignore_errors=True)


def prepare_run(run_dir: Path, user_data_dir: Path) -> Path:
    config = user_data_dir / "data/config.py"
    if not config.is_file():
        raise RuntimeError("Upload Assistant config is missing")
    run_dir.mkdir(mode=0o700)
    data_dir = run_dir / "data"
    data_dir.mkdir(mode=0o700)
    try:
        shutil.copy2(config, data_dir / "config.py")
        os.chmod(data_dir / "config.py", 0o600)
        tags = user_data_dir / "data/tags.json"
        if tags.is_file():
            shutil.copy2(tags, data_dir / "tags.json")
            os.chmod(data_dir / "tags.json", 0o600)
        cookies = user_data_dir / "data/cookies"
        if cookies.is_dir():
            copied_cookies = data_dir / "cookies"
            shutil.copytree(cookies, copied_cookies)
            os.chmod(copied_cookies, 0o700)
            for item in copied_cookies.rglob("*"):
                os.chmod(item, 0o600 if item.is_file() else 0o700)
    except Exception:
        scrub_run_credentials(data_dir)
        shutil.rmtree(run_dir, ignore_errors=True)
        raise
    return data_dir


def run_site_check(source: Path, tracker: str, ua_dir: Path, run_dir: Path, log: Path) -> str:
    args = build_ua_args(ua_dir, source, tracker, site_check=True)
    if run_command(args, log, run_dir):
        return "retry:site-check-command"
    return site_check_outcome(run_dir, source, tracker, log)


def verify_client(qbit: str, infohash: str, source: Path) -> bool:
    try:
        rows = qbit_json(qbit, "/info?hashes=" + infohash)
    except Exception:
        return False
    return isinstance(rows, list) and len(rows) == 1 and Path(str(rows[0].get("content_path") or "")).resolve() == source


def run_live_upload(source: Path, tracker: str, ua_dir: Path, run_dir: Path, qbit: str, log: Path) -> str:
    args = build_ua_args(ua_dir, source, tracker, site_check=False)
    rc = run_command(args, log, run_dir)
    if rc:
        return "unknown:upload" if rc == 124 else "failed:upload"
    result = history_status(run_dir, source, tracker, False)
    if result is None or result[0] != "success" or not HASH.fullmatch(result[1]):
        return "unknown:upload-status"
    return "submitted:client-added" if verify_client(qbit, result[1], source) else "submitted:client-unverified"


def upload_one(source: Path, torrent_hash: str, tracker: str, *, ua_dir: Path, user_data_dir: Path, runs_dir: Path, logs_dir: Path, qbit: str, dry_run: bool) -> str:
    runs_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(runs_dir, 0o700)
    run_dir = runs_dir / f"{torrent_hash[:12]}-{tracker.lower()}"
    data_dir = prepare_run(run_dir, user_data_dir)
    try:
        check_log = logs_dir / f"{torrent_hash}-{tracker}-site-check.log"
        status = run_site_check(source, tracker, ua_dir, run_dir, check_log)
        if status != "ready":
            shutil.rmtree(run_dir)
            return status
        if dry_run:
            shutil.rmtree(run_dir)
            return "checked:ready"
        live_log = logs_dir / f"{torrent_hash}-{tracker}-upload.log"
        status = run_live_upload(source, tracker, ua_dir, run_dir, qbit, live_log)
        if status == "submitted:client-added":
            shutil.rmtree(run_dir)
        return status
    finally:
        if run_dir.exists():
            scrub_run_credentials(data_dir)


def required_exclusions() -> list[str]:
    values = os.environ.get("UA_REQUIRED_SOURCE_EXCLUSIONS", "").split(",")
    result = [value.strip().lower().removeprefix("*.").removeprefix(".").rstrip(".") for value in values if value.strip()]
    if not result:
        raise RuntimeError("UA_REQUIRED_SOURCE_EXCLUSIONS is not configured")
    return result


def selected_trackers(view_name: str, data_dir: Path, supplied: list[str] | None) -> list[str]:
    if supplied is not None:
        return supplied
    if view_name == "mam":
        return load_book_trackers(data_dir / "data/qui-automation.json")
    return default_trackers(read_config(data_dir / "data/config.py"))


def build_context(view_name: str, supplied: list[str] | None) -> AutomationContext:
    ua_dir = Path(os.environ["UA_DIR"]).resolve()
    user_data_dir = Path(os.environ["UA_DATA_DIR"]).resolve()
    state_dir = Path(os.environ.get("UA_AUTOMATION_STATE_DIR", str(DEFAULT_STATE_DIR))).resolve()
    state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(state_dir, 0o700)
    logs_dir = state_dir / "logs"
    logs_dir.mkdir(mode=0o700, exist_ok=True)
    os.chmod(logs_dir, 0o700)
    view = read_view(Path(os.environ.get("QUI_DB", str(DEFAULT_QUI_DB))).resolve(), view_name, required_exclusions())
    stem = view_name.replace(" ", "-")
    return AutomationContext(view_name, view, selected_trackers(view_name, user_data_dir, supplied), ua_dir, user_data_dir, Path(os.environ["UA_CONTENT_ROOT"]).resolve(), validate_qbit_url(os.environ.get("QBIT_URL", "").strip()), state_dir, logs_dir, state_dir / f"{stem}.json", state_dir / f"{stem}.lock")


def completed_items(items: object) -> dict[str, int]:
    if not isinstance(items, list):
        raise RuntimeError("qBittorrent returned an unexpected payload")
    return {str(item["hash"]): int(item.get("completion_on") or 0) for item in items if isinstance(item, dict) and item.get("progress") == 1 and HASH.fullmatch(str(item.get("hash") or ""))}


def safe_tracker_urls(item: dict, context: AutomationContext) -> list[str] | None:
    try:
        return tracker_urls(item, context.qbit)
    except Exception:
        return None


def source_path(item: dict, root: Path) -> Path | None:
    source = Path(str(item.get("content_path") or "")).resolve()
    return source if source != root and source.is_relative_to(root) and source.exists() else None


def source_status(urls: list[str] | None, item: dict, context: AutomationContext) -> str:
    if not basic_view_match(item, context.view):
        return "excluded:view"
    if urls is None:
        return "retry:tracker-list"
    if is_forbidden_source(urls, context.view["excludeTrackers"]):
        return "excluded:source"
    return "ready" if view_match(item, context.view, urls) else "excluded:tracker-view"


def item_source(item: dict, context: AutomationContext) -> tuple[str, Path | None, str] | None:
    torrent_hash = str(item.get("hash") or "")
    if not HASH.fullmatch(torrent_hash) or item.get("progress") != 1:
        return None
    status = source_status(safe_tracker_urls(item, context), item, context)
    if status != "ready":
        return torrent_hash, None, status
    source = source_path(item, context.content_root)
    return (torrent_hash, source, "ready") if source else (torrent_hash, None, "retry:source")


def has_pending_targets(entry: object, targets: list[str]) -> bool:
    if entry is None:
        return True
    if not isinstance(entry, dict) or entry.get("_source_excluded"):
        return False
    return any(tracker not in entry for tracker in targets)


def process_targets(torrent_hash: str, source: Path, entry: dict, state: dict, context: AutomationContext, dry_run: bool) -> None:
    for tracker in context.trackers:
        if tracker in entry:
            continue
        entry[tracker] = "claimed"
        state[torrent_hash] = entry
        save_state(context.state_path, state)
        try:
            status = upload_one(source, torrent_hash, tracker, ua_dir=context.ua_dir, user_data_dir=context.user_data_dir, runs_dir=context.state_dir / "runs", logs_dir=context.logs_dir, qbit=context.qbit, dry_run=dry_run)
        except Exception as exc:
            status = "unknown:error"
            print(f"{torrent_hash} {tracker}: {type(exc).__name__}", file=sys.stderr)
        store_tracker_result(entry, tracker, status)
        save_state(context.state_path, state)
        print(f"{torrent_hash} {tracker}: {status}")


def process_item(item: dict, state: dict, context: AutomationContext, dry_run: bool) -> None:
    torrent_hash = str(item.get("hash") or "")
    if not HASH.fullmatch(torrent_hash) or not has_pending_targets(state.get(torrent_hash), context.trackers):
        return
    candidate = item_source(item, context)
    if candidate is None:
        return
    torrent_hash, source, status = candidate
    entry = state.get(torrent_hash)
    if status.startswith("excluded:"):
        state[torrent_hash] = status if not isinstance(entry, dict) else {**entry, "_source_excluded": True}
        save_state(context.state_path, state)
        return
    if status != "ready" or source is None:
        print(f"{torrent_hash}: {status}", file=sys.stderr)
        return
    if not isinstance(entry, dict):
        entry = {}
    process_targets(torrent_hash, source, entry, state, context, dry_run)


def execute(view_name: str, *, trackers: list[str] | None = None, dry_run: bool = False) -> None:
    context = build_context(view_name, trackers)
    with context.lock_path.open("w", encoding="utf-8") as lock:
        os.fchmod(lock.fileno(), 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        items = qbit_json(context.qbit, "/info")
        completed = completed_items(items)
        if not context.state_path.exists():
            save_state(context.state_path, completed)
            print(f"Baseline: {len(completed)} completed torrents; no uploads")
            return
        state = json.loads(context.state_path.read_text(encoding="utf-8"))
        for item in items:
            if isinstance(item, dict) and item.get("progress") == 1:
                process_item(item, state, context, dry_run)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--view", choices=("can-upload", "mam"), default="can-upload")
    parser.add_argument("--trackers", default="")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    view_name = "can upload" if args.view == "can-upload" else "mam"
    execute(view_name, trackers=parse_trackers(args.trackers) if args.trackers else None, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
