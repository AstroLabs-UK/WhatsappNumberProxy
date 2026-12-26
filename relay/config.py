"""Local configuration. Identifiers come from config.json, secrets from env."""
import json
import os
import re
from dataclasses import dataclass

JID = re.compile(r"[0-9]{6,20}@(s\.whatsapp\.net|lid)")
ID_KEYS = ("spare_jid", "personal_chat_id", "instinct_chat_id")

OPTIONAL_BOOLS = (
    "forward_media",
    "forward_reactions",
    "mark_read_on_reply",
)
OPTIONAL_INTS = (
    "max_media_bytes",
    "media_download_timeout_seconds",
    "id_map_ttl_seconds",
)


@dataclass(frozen=True)
class Config:
    spare_jid: str
    personal_chat_id: str
    instinct_chat_id: str
    device_id: str = "relay"
    dry_run: bool = True
    max_per_minute: int = 5
    max_per_hour: int = 40
    max_message_age_seconds: int = 120
    # New features: all off by default so existing configs keep working.
    forward_media: bool = False
    forward_reactions: bool = False
    mark_read_on_reply: bool = False
    max_media_bytes: int = 15_000_000
    media_download_timeout_seconds: int = 30
    id_map_ttl_seconds: int = 86_400


def parse(data):
    unknown = set(data) - set(Config.__dataclass_fields__)
    if unknown:
        raise ValueError(f"unknown config keys: {sorted(unknown)}")
    cfg = Config(**data)
    for key in ID_KEYS:
        value = getattr(cfg, key)
        if not isinstance(value, str) or not JID.fullmatch(value):
            raise ValueError(f"{key} is missing, a placeholder, or not a one-to-one JID")
    if not cfg.spare_jid.endswith("@s.whatsapp.net"):
        raise ValueError("spare_jid must be a phone JID (@s.whatsapp.net)")
    if len({getattr(cfg, k) for k in ID_KEYS}) != 3:
        raise ValueError("the three identifiers must be different")
    if type(cfg.dry_run) is not bool:
        raise ValueError("dry_run must be true or false")
    for key in OPTIONAL_BOOLS:
        if type(getattr(cfg, key)) is not bool:
            raise ValueError(f"{key} must be true or false")
    for key in ("max_per_minute", "max_per_hour", "max_message_age_seconds") + OPTIONAL_INTS:
        value = getattr(cfg, key)
        if type(value) is not int or value < 1:
            raise ValueError(f"{key} must be a positive whole number")
    if cfg.max_media_bytes > 50_000_000:
        raise ValueError("max_media_bytes must be <= 50000000")
    return cfg


def load(path):
    with open(path, encoding="utf-8") as f:
        return parse(json.load(f))


def secret(name):
    value = os.environ.get(name, "")
    if len(value) < 24 or "replace" in value.lower():
        raise ValueError(f"{name} must be set to a random value of 24+ characters")
    return value
