"""Operator-owned notification routes and private credential references."""

import hashlib
import hmac
import json
import os
import re
import secrets
import stat
from pathlib import Path
from urllib.parse import urlsplit

from plan_tracker.file_lock import LockedFile
from plan_tracker.runtime_state import encode

ROUTE_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
MCP_ROUTE = "mcp"
EMAIL_HOST = "mail.tempbox.cn"
SECRET_FIELDS = ("api_key_id", "api_secret", "recipient")
_MAX_CONFIG_BYTES = 65536


def _ensure_private_dir(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(root, 0o700)


def read_private_json(path: Path, default=None):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        if default is not None:
            return default
        raise
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("configuration must be a private regular file (0600)")
        payload = stream.read(_MAX_CONFIG_BYTES + 1)
    if len(payload) > _MAX_CONFIG_BYTES:
        raise ValueError("configuration exceeds 64 KiB")
    result = json.loads(payload)
    if not isinstance(result, dict):
        raise ValueError("configuration requires a JSON object")
    return result


def _check_write_size(config: dict) -> None:
    # Match LockedFile's encoding so a successful write is always readable.
    if len(json.dumps(config, ensure_ascii=False, indent=2).encode("utf-8")) > _MAX_CONFIG_BYTES:
        raise ValueError("configuration exceeds 64 KiB")


def _bounded(value, maximum):
    return (
        isinstance(value, str) and 0 < len(value) <= maximum and value == value.strip()
        and not re.search(r"[\x00-\x1f\x7f]", value)
    )


def chat_destination(config: dict) -> dict:
    channel = config.get("channel")
    target = config.get("to") or config.get("target")
    agent = config.get("agentId", "main")
    if not _bounded(channel, 64) or not _bounded(target, 1024) or not _bounded(agent, 64):
        raise ValueError("invalid notification route")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", agent, re.IGNORECASE | re.ASCII):
        raise ValueError("invalid agent ID")
    return {"kind": "chat", "channel": channel, "target": target, "agentId": agent.lower()}


def route_key(destination: dict) -> str:
    if destination["kind"] == "mcp":
        return MCP_ROUTE
    return destination["kind"] + ":" + hashlib.sha256(
        encode(sorted(destination.items())).encode()
    ).hexdigest()


def chat_routes(root: Path) -> dict:
    config = read_private_json(root / "notification-routes.json", {})
    routes = config.get("routes", {})
    if not isinstance(routes, dict):
        raise ValueError("routes must be a JSON object")
    result = {}
    for name, entry in routes.items():
        if not ROUTE_NAME.fullmatch(name) or not isinstance(entry, dict):
            raise ValueError("invalid route definition")
        result[name] = chat_destination(entry)
    if "default" not in result:
        legacy = read_private_json(root / "webhook_delivery.json", {})
        if legacy:
            result["default"] = chat_destination(legacy)
    return result


def set_chat_route(root: Path, name: str, config: dict) -> None:
    if not ROUTE_NAME.fullmatch(name):
        raise ValueError("invalid route name")
    destination = chat_destination(config)
    _ensure_private_dir(root)
    path = root / "notification-routes.json"
    read_private_json(path, {})
    with LockedFile(path, default={}) as state:
        state.setdefault("routes", {})[name] = {
            "channel": destination["channel"], "to": destination["target"],
            "agentId": destination["agentId"],
        }
        _check_write_size(state)


def valid_email_config(config: dict) -> dict:
    result = {key: config.get(key) for key in SECRET_FIELDS}
    if not all(_bounded(value, 512) for value in result.values()):
        raise ValueError("mail credentials and recipient are required")
    url = config.get("api_url", f"https://{EMAIL_HOST}/api/send-email")
    parts = urlsplit(url)
    if (
        parts.scheme != "https" or parts.hostname != EMAIL_HOST or parts.username or parts.password
        or parts.port not in (None, 443) or parts.path != "/api/send-email"
        or parts.query or parts.fragment
    ):
        raise ValueError("unsupported mail API endpoint")
    return {**result, "api_url": url}


def save_email(root: Path, ref: str, config: dict) -> None:
    validated = valid_email_config(config)
    _ensure_private_dir(root)
    path = root / "mail-credentials.json"
    read_private_json(path, {})
    with LockedFile(path, default={}) as state:
        state[ref] = validated
        _check_write_size(state)


def email_config(root: Path, ref: str) -> dict:
    raw = read_private_json(root / "mail-credentials.json", {}).get(ref)
    if raw is None:
        raise ValueError("email credentials unavailable")
    return valid_email_config(raw)


def destinations(root: Path, plan: dict) -> list[dict]:
    reminders = plan.get("reminders", {})
    channels = reminders.get("notification_channels", ["mcp"])
    result = []
    configured_chat = False
    if "webhook" in channels:
        try:
            routes = chat_routes(root)
        except (OSError, ValueError, TypeError):
            routes = {}
        for name in reminders.get("notification_routes", ["default"]):
            if name in routes:
                result.append(routes[name])
                configured_chat = True
            elif name != "default" or "mcp" not in channels:
                result.append({"kind": "unconfigured", "transport": "chat", "name": name})
    if "email" in channels:
        mail = reminders.get("email", {})
        ref = mail.get("credential_ref")
        if mail.get("enabled"):
            try:
                credentials = email_config(root, ref)
            except (OSError, ValueError, TypeError):
                result.append({"kind": "unconfigured", "transport": "email"})
            else:
                result.append({"kind": "email", "ref": ref, "target": credentials["recipient"]})
    if "mcp" in channels and (not configured_chat or reminders.get("mirror_to_mcp", False)):
        result.append({"kind": "mcp"})
    return list({route_key(destination): destination for destination in result}.values())


def wake_key(root: Path, *, create: bool = False) -> str | None:
    path = root / "webhook-wake.json"
    config = read_private_json(path, {})
    if not config and create:
        _ensure_private_dir(root)
        with LockedFile(path, default={}) as state:
            config = dict(state)
            if "key" not in config:
                config["key"] = secrets.token_hex(32)
                state.update(config)
    value = config.get("key")
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) else None


def wake_signature(key: str, timestamp: str, nonce: str) -> str:
    return hmac.digest(bytes.fromhex(key), f"{timestamp}:{nonce}".encode("ascii"), "sha256").hex()


def migrate_email(root: Path, plan_name: str) -> bool:
    """Move legacy fields into the private store before removing them from a plan."""
    from plan_tracker.storage import load_plan, modify_plan

    plan = load_plan(plan_name)
    legacy = (plan or {}).get("reminders", {}).get("email", {})
    if not legacy.get("api_secret"):
        return False

    def move(current):
        email = current.get("reminders", {}).get("email", {})
        if not email.get("api_secret"):
            return
        save_email(root, plan_name, email)
        for key in (*SECRET_FIELDS, "api_url"):
            email.pop(key, None)
        email["credential_ref"] = plan_name

    modify_plan(plan_name, move)
    return True
