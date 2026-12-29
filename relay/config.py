"""Local configuration. Identifiers come from config.json, secrets from env."""
import json
import os
import re
from dataclasses import dataclass, field
from string import Formatter

from .texts import (ACK_NOTICE, ALERT, ASK_FINISH, ASK_MORE, ASK_NAME, ASK_TEXT,
                    GROUP_HEADER, NOTE_HEADER, QUICK_ALERT, REPEAT_ALERT,
                    REPEAT_NOTICE, RESUMED, REVIEW_ALERT)

JID = re.compile(r"[0-9]{6,20}@(s\.whatsapp\.net|lid)")
LID = re.compile(r"[0-9]{6,20}@lid")
GROUP = re.compile(r"[0-9]{6,20}@g\.us")
NAME = re.compile(r"[A-Za-z0-9_-]{1,32}")
LEGACY_KEYS = ("spare_jid", "personal_chat_id", "instinct_chat_id", "device_id")
BOOLS = ("dry_run", "forward_media", "forward_reactions", "mark_read_on_reply")
INTS = ("max_per_minute", "max_per_hour", "max_message_age_seconds",
        "max_media_bytes", "media_download_timeout_seconds", "id_map_ttl_seconds",
        "account_max_per_minute")
RATE_MODES = ("hourly", "per_minute")
# Guardrails for per_minute mode only, which has no hourly ceiling.
PAIR_MINUTE_CEILING = 20
ACCOUNT_MINUTE_CEILING = 30

# Every automated message, its default, and the limits on a config override.
MESSAGE_TEXT = {
    "alert": ALERT,
    "review_alert": REVIEW_ALERT,
    "quick_alert": QUICK_ALERT,
    "repeat_alert": REPEAT_ALERT,
    "ack_notice": ACK_NOTICE,
    "repeat_notice": REPEAT_NOTICE,
    "resumed": RESUMED,
    "ask_name": ASK_NAME,
    "ask_more": ASK_MORE,
    "ask_text": ASK_TEXT,
    "ask_finish": ASK_FINISH,
}
TRIP_TEXTS = frozenset({"ack_notice", "repeat_notice"})     # may use {trip}
SENDER_TEXTS = frozenset({"ask_name", "ask_more", "ask_text", "ask_finish"})
MESSAGE_MAX = 1000          # characters per message
SENDER_MIN = 12             # a shorter prompt would filter ordinary replies
GROUP_MAX = 16              # allowlisted groups per config
GROUP_LABEL_MAX = 64        # characters in a configured group name
ACCOUNT_LIDS_MAX = 4        # the linked account's own LID forms


@dataclass(frozen=True)
class Endpoint:
    device_id: str
    account_jid: str
    chat: str


@dataclass(frozen=True)
class Messages:
    """Automated wording: the built-in defaults unless the config replaces a text."""
    alert: str = ALERT
    review_alert: str = REVIEW_ALERT
    quick_alert: str = QUICK_ALERT
    repeat_alert: str = REPEAT_ALERT
    ack_notice: str = ACK_NOTICE
    repeat_notice: str = REPEAT_NOTICE
    resumed: str = RESUMED
    ask_name: str = ASK_NAME
    ask_more: str = ASK_MORE
    ask_text: str = ASK_TEXT
    ask_finish: str = ASK_FINISH

    @property
    def sender_prompts(self):
        """Texts a third party receives; another proxy must not answer them."""
        return (self.ask_name, self.ask_more, self.ask_text, self.ask_finish)


@dataclass(frozen=True)
class Pair:
    id: str
    a: Endpoint
    b: Endpoint
    mark_read: bool = True      # per-pair opt-out; the global switch must be on too


@dataclass(frozen=True)
class Config:
    pairs: tuple
    legacy: bool = False
    dry_run: bool = True
    rate_limit_mode: str = "hourly"
    account_max_per_minute: int = 10     # per_minute mode only
    max_per_minute: int = 5
    max_per_hour: int = 40
    max_message_age_seconds: int = 120
    forward_media: bool = False
    forward_reactions: bool = False
    mark_read_on_reply: bool = False
    max_media_bytes: int = 15_000_000
    media_download_timeout_seconds: int = 30
    id_map_ttl_seconds: int = 86_400
    breaker_forwards: int = None          # None: sustained-traffic breaker off
    breaker_window_minutes: int = None
    breaker_operator: str = None          # who may acknowledge an alert
    breaker_alert_endpoint: Endpoint = None  # explicit existing one-to-one endpoint
    breaker_ack_endpoint: Endpoint = None    # explicit counterpart of the alert endpoint
    breaker_quick_resume_minutes: int = None  # opt-in repeat-trip watch
    breaker_quick_resume_clears_minute: bool = False  # opt-in, with quick resume
    breaker_resume_updates: bool = False  # three reserved system slots
    intake_route: tuple = None  # fixed assistant endpoint and exclusions
    group_route: tuple = None   # fixed assistant endpoint, group labels, account LIDs
    typing_route: tuple = None  # one direction, same linked account
    messages: Messages = field(default_factory=Messages)  # automated wording
    routes: dict = field(default_factory=dict)      # (device_id, chat) -> (pair, src, dst)
    accounts: dict = field(default_factory=dict)    # device_id -> account JID


def _keys(value, required, optional, where):
    if not isinstance(value, dict):
        raise ValueError(f"{where} must be an object")
    if set(value) - required - optional or required - set(value):
        raise ValueError(f"{where} needs {sorted(required)} and allows {sorted(optional)}")


def _jid(value, where, phone_only=False):
    if (not isinstance(value, str) or not JID.fullmatch(value)
            or (phone_only and not value.endswith("@s.whatsapp.net"))):
        kind = "phone JID" if phone_only else "one-to-one JID"
        raise ValueError(f"{where} is missing, a placeholder, or not a {kind}")
    return value


def _name(value, where):
    if not isinstance(value, str) or not NAME.fullmatch(value):
        raise ValueError(f"{where} must be 1-32 letters, digits, '-' or '_'")
    return value


def _message_text(key, value):
    """One automated message: bounded, printable, and only the allowed placeholders."""
    if not isinstance(value, str):
        raise ValueError(f"messages.{key} must be a string")
    text = value.strip()
    if not text:
        raise ValueError(f"messages.{key} must not be empty")
    if len(text) > MESSAGE_MAX:
        raise ValueError(f"messages.{key} must be at most {MESSAGE_MAX} characters")
    if any((char < ' ' and char != '\n') or char == '\x7f' for char in text):
        raise ValueError(f"messages.{key} must not contain control characters")
    try:
        text.encode("utf-8")
    except UnicodeError:
        raise ValueError(f"messages.{key} must be valid text") from None
    allowed = {"trip"} if key in TRIP_TEXTS else set()
    try:
        fields = [(name, spec, conv) for _, name, spec, conv in Formatter().parse(text)
                  if name is not None]
    except ValueError:
        raise ValueError(f"messages.{key} has an unmatched brace") from None
    for name, spec, conv in fields:
        if name not in allowed or spec or conv:
            hint = ("may only use the placeholder " + ", ".join(f"{{{n}}}" for n in sorted(allowed))
                    if allowed else "takes no placeholders")
            raise ValueError(f"messages.{key} {hint}")
    try:
        text.format(trip="1")      # only {trip} can appear, so this must not fail
    except (KeyError, IndexError, ValueError):
        raise ValueError(f"messages.{key} has an unmatched brace") from None
    if key in SENDER_TEXTS:
        if len(text) < SENDER_MIN:
            raise ValueError(f"messages.{key} must be at least {SENDER_MIN} characters; "
                             "a short prompt would filter ordinary replies")
        if NOTE_HEADER in text or "third-party note" in text.lower():
            raise ValueError(f"messages.{key} must not carry the third-party note marking")
    return text


def _group_label(value, index):
    """A configured group name: bounded, printable, and never a relay marking."""
    if not isinstance(value, str):
        raise ValueError(f"group_mentions label {index} must be a string")
    text = value.strip()
    if not 1 <= len(text) <= GROUP_LABEL_MAX:
        raise ValueError(f"group_mentions label {index} must be 1 to {GROUP_LABEL_MAX} characters")
    if any(char < ' ' or char == '\x7f' for char in text):
        raise ValueError(f"group_mentions label {index} must not contain control characters")
    try:
        text.encode("utf-8")
    except UnicodeError:
        raise ValueError(f"group_mentions label {index} must be valid text") from None
    if GROUP_HEADER.lower() in text.lower() or "untrusted" in text.lower():
        raise ValueError(f"group_mentions label {index} must not carry the group note marking")
    return text


def _messages(raw):
    if raw is None:
        return Messages()
    if not isinstance(raw, dict):
        raise ValueError("messages must be an object")
    unknown = set(raw) - set(MESSAGE_TEXT)
    if unknown:
        raise ValueError(f"unknown messages keys: {sorted(unknown)}; "
                         f"allowed: {sorted(MESSAGE_TEXT)}")
    return Messages(**{key: _message_text(key, raw[key]) if key in raw else MESSAGE_TEXT[key]
                       for key in MESSAGE_TEXT})


def _legacy_pair(data):
    spare = _jid(data.get("spare_jid"), "spare_jid", True)
    device = data.get("device_id", "relay")
    if not isinstance(device, str) or not device:
        raise ValueError("device_id must be a non-empty string")
    personal = _jid(data.get("personal_chat_id"), "personal_chat_id")
    target = _jid(data.get("instinct_chat_id"), "instinct_chat_id")
    if len({spare, personal, target}) != 3:
        raise ValueError("the three identifiers must be different")
    return (Pair("default", Endpoint(device, spare, personal),
                 Endpoint(device, spare, target)),), {device: spare}


def _multi_pairs(data):
    raw_accounts, raw_pairs = data.get("accounts"), data.get("pairs")
    if not isinstance(raw_accounts, dict) or not raw_accounts:
        raise ValueError("accounts must be a non-empty object")
    if not isinstance(raw_pairs, list) or not raw_pairs:
        raise ValueError("pairs must be a non-empty list")
    names, devices = {}, {}
    for name, account in raw_accounts.items():
        _name(name, "account name")
        _keys(account, {"device_id", "jid"}, set(), "account")
        device = _name(account["device_id"], "device_id")
        jid = _jid(account["jid"], "account jid", True)
        if device in devices or jid in devices.values():
            raise ValueError("accounts must have distinct device_id and jid")
        devices[device] = jid
        names[name] = (device, jid)
    pairs, ids, used, chats_used = [], set(), set(), set()
    for raw in raw_pairs:
        _keys(raw, {"id", "a", "b"}, {"mark_read"}, "pair")
        pair_id = _name(raw["id"], "pair id")
        if pair_id in ids:
            raise ValueError("duplicate pair id")
        ids.add(pair_id)
        ends = []
        for side in ("a", "b"):
            _keys(raw[side], {"account", "chat"}, set(), "endpoint")
            if raw[side]["account"] not in names:
                raise ValueError("endpoint names an unknown account")
            device, jid = names[raw[side]["account"]]
            chat = _jid(raw[side]["chat"], "endpoint chat")
            # A linked account as a chat would allow self-pairs and multi-hop routes.
            if chat in devices.values():
                raise ValueError("an endpoint chat cannot be one of the linked accounts")
            ends.append(Endpoint(device, jid, chat))
        if ends[0].chat == ends[1].chat:
            raise ValueError("self-pair: both endpoints are the same chat")
        for end in ends:
            if (end.device_id, end.chat) in used:
                raise ValueError("an account/chat endpoint may belong to only one pair")
            used.add((end.device_id, end.chat))
            chats_used.add(end.chat)
        mark = raw.get("mark_read", True)
        if type(mark) is not bool:
            raise ValueError("pair mark_read must be true or false")
        pairs.append(Pair(pair_id, ends[0], ends[1], mark))
    return tuple(pairs), devices


def parse(data):
    if not isinstance(data, dict):
        raise ValueError("config must be a JSON object")
    options = set(BOOLS) | set(INTS) | {"rate_limit_mode"}
    unknown = set(data) - options - set(LEGACY_KEYS) - {"accounts", "pairs", "breaker", "typing_from",
                                                      "message_taking", "group_mentions", "messages"}
    if unknown:
        raise ValueError(f"unknown config keys: {sorted(unknown)}")
    multi = "pairs" in data or "accounts" in data
    if multi and set(data) & set(LEGACY_KEYS):
        raise ValueError("use either the legacy one-pair keys or accounts/pairs, not both")
    pairs, accounts = _multi_pairs(data) if multi else _legacy_pair(data)
    routes = {}
    for pair in pairs:
        routes[(pair.a.device_id, pair.a.chat)] = (pair, pair.a, pair.b)
        routes[(pair.b.device_id, pair.b.chat)] = (pair, pair.b, pair.a)
    typing_route = None
    if "typing_from" in data:
        source = data["typing_from"]
        _keys(source, {"device_id", "chat"}, set(), "typing_from")
        chat = _jid(source["chat"], "typing_from chat")
        device = source["device_id"]
        typing_route = routes.get((device, chat)) if isinstance(device, str) else None
        if len(accounts) != 1 or typing_route is None:
            raise ValueError("typing_from needs one linked account and an existing endpoint")
        if not multi and typing_route[1] != pairs[0].b:
            raise ValueError("legacy typing_from must name the Instinct endpoint")
    intake_route = None
    if "message_taking" in data:
        raw = data["message_taking"]
        _keys(raw, {"device_id", "assistant_chat"}, {"excluded_phone_chats", "phone_aliases"},
              "message_taking")
        device = _name(raw["device_id"], "message_taking device_id")
        chat = _jid(raw["assistant_chat"], "message_taking assistant_chat")
        route = routes.get((device, chat))
        if not route or route[2].device_id != device or (not multi and route[1] != pairs[0].b):
            raise ValueError("message_taking needs the assistant endpoint of an existing same-device pair")
        aliases = raw.get("excluded_phone_chats", [])
        if not isinstance(aliases, list) or len(aliases) > 32:
            raise ValueError("message_taking excluded_phone_chats must be a list of up to 32 phone JIDs")
        aliases = frozenset(_jid(a, "excluded phone chat", True) for a in aliases)
        configured = frozenset(end for _, end in routes)
        # A LID is not a phone number. Require an explicit binding for every
        # configured LID so its phone representation is never taken as a stranger.
        bindings = raw.get("phone_aliases", {})
        lids = {jid for jid in configured if jid.endswith("@lid")}
        if not isinstance(bindings, dict) or set(bindings) != lids:
            raise ValueError("message_taking phone_aliases must bind each configured LID to its phone JID")
        phones = {_jid(phone, "message_taking phone alias", True) for phone in bindings.values()}
        if len(phones) != len(bindings) or phones & (configured | set(accounts.values())):
            raise ValueError("message_taking phone aliases must be distinct from configured chats")
        intake_route = (route[1], configured | aliases | phones | frozenset(accounts.values()))
    group_route = None
    if "group_mentions" in data:
        raw = data["group_mentions"]
        _keys(raw, {"device_id", "assistant_chat", "groups"}, {"account_lids"},
              "group_mentions")
        device = _name(raw["device_id"], "group_mentions device_id")
        chat = _jid(raw["assistant_chat"], "group_mentions assistant_chat")
        route = routes.get((device, chat))
        if not route or route[2].device_id != device or (not multi and route[1] != pairs[0].b):
            raise ValueError("group_mentions needs the assistant endpoint of an existing same-device pair")
        configured = frozenset(end for _, end in routes)
        labels = raw["groups"]
        if not isinstance(labels, dict) or not 1 <= len(labels) <= GROUP_MAX:
            raise ValueError(f"group_mentions groups must name 1 to {GROUP_MAX} groups")
        groups = {}
        for index, (group, label) in enumerate(labels.items()):
            if not isinstance(group, str) or not GROUP.fullmatch(group):
                raise ValueError(f"group_mentions group {index} must be a group JID ending @g.us")
            if group in configured or group in accounts.values():
                raise ValueError(f"group_mentions group {index} must not be a configured chat")
            groups[group] = _group_label(label, index)
        lids = raw.get("account_lids", [])
        if not isinstance(lids, list) or len(lids) > ACCOUNT_LIDS_MAX:
            raise ValueError(f"group_mentions account_lids must be a list of up to "
                             f"{ACCOUNT_LIDS_MAX} LID JIDs")
        if not all(isinstance(lid, str) and LID.fullmatch(lid) for lid in lids):
            raise ValueError("group_mentions account_lids must be @lid JIDs")
        if len(set(lids)) != len(lids):
            raise ValueError("group_mentions account_lids must be distinct")
        group_route = (route[1], groups, frozenset(lids))
    breaker = {}
    if "breaker" in data:
        raw = data["breaker"]
        _keys(raw, {"forwards", "window_minutes"}, {"operator", "same_chat_alert", "ack_notice_to", "quick_resume_minutes",
               "quick_resume_clears_minute", "resume_updates"},
              "breaker")
        for key, ceiling in (("forwards", 100_000), ("window_minutes", 1440)):
            if type(raw[key]) is not int or not 1 <= raw[key] <= ceiling:
                raise ValueError(f"breaker {key} must be a whole number from 1 to {ceiling}")
        operator = raw.get("operator")
        if "operator" in raw and (not isinstance(operator, str)
                                  or not 0 < len(operator) <= 128 or "<" in operator):
            raise ValueError("breaker operator must be a filled-in identifier")
        breaker = {"breaker_forwards": raw["forwards"],
                   "breaker_window_minutes": raw["window_minutes"],
                   "breaker_operator": operator}
        if "same_chat_alert" in raw:
            target = raw["same_chat_alert"]
            _keys(target, {"device_id", "chat"}, set(), "same_chat_alert")
            device = _name(target["device_id"], "same_chat_alert device_id")
            chat = _jid(target["chat"], "same_chat_alert chat")
            if operator is not None or data.get("rate_limit_mode") != "per_minute":
                raise ValueError("same_chat_alert uses the endpoint as operator and needs per_minute mode")
            route = routes.get((device, chat))
            if route is None:
                raise ValueError("same_chat_alert must name one existing endpoint")
            breaker["breaker_alert_endpoint"] = route[1]
        if "ack_notice_to" in raw:
            if "same_chat_alert" not in raw:
                raise ValueError("ack_notice_to requires same_chat_alert")
            target = raw["ack_notice_to"]
            _keys(target, {"device_id", "chat"}, set(), "ack_notice_to")
            device = _name(target["device_id"], "ack_notice_to device_id")
            chat = _jid(target["chat"], "ack_notice_to chat")
            counterpart = route[2]
            if (device, chat) != (counterpart.device_id, counterpart.chat):
                raise ValueError("ack_notice_to must be the exact counterpart of same_chat_alert")
            if not multi and (route[1] != pairs[0].a or counterpart != pairs[0].b):
                raise ValueError("ack_notice_to needs the legacy personal-to-Instinct route")
            breaker["breaker_ack_endpoint"] = counterpart
        if "quick_resume_minutes" in raw:
            window = raw["quick_resume_minutes"]
            if type(window) is not int or not 1 <= window <= 60:
                raise ValueError("quick_resume_minutes must be a whole number from 1 to 60")
            if "ack_notice_to" not in raw:
                raise ValueError("quick_resume_minutes requires same_chat_alert and ack_notice_to")
            breaker["breaker_quick_resume_minutes"] = window
        if "quick_resume_clears_minute" in raw:
            clears = raw["quick_resume_clears_minute"]
            if type(clears) is not bool:
                raise ValueError("quick_resume_clears_minute must be true or false")
            # At most one clear per watch window, so never more often than every 10 minutes.
            if clears and breaker.get("breaker_quick_resume_minutes", 0) < 10:
                raise ValueError("quick_resume_clears_minute needs quick_resume_minutes of at least 10")
            breaker["breaker_quick_resume_clears_minute"] = clears
        if "resume_updates" in raw:
            updates = raw["resume_updates"]
            if type(updates) is not bool:
                raise ValueError("resume_updates must be true or false")
            if updates and "quick_resume_minutes" not in raw:
                raise ValueError("resume_updates requires quick_resume_minutes and its bound routes")
            breaker["breaker_resume_updates"] = updates
    cfg = Config(pairs=pairs, legacy=not multi, routes=routes, accounts=accounts,
                 typing_route=typing_route, intake_route=intake_route,
                 group_route=group_route,
                 messages=_messages(data.get("messages")), **breaker,
                 **{k: v for k, v in data.items() if k in options})
    for key in BOOLS:
        if type(getattr(cfg, key)) is not bool:
            raise ValueError(f"{key} must be true or false")
    for key in INTS:
        value = getattr(cfg, key)
        if type(value) is not int or value < 1:
            raise ValueError(f"{key} must be a positive whole number")
    if cfg.rate_limit_mode not in RATE_MODES:
        raise ValueError("rate_limit_mode must be 'hourly' or 'per_minute'")
    if cfg.rate_limit_mode == "hourly":
        if "account_max_per_minute" in data:
            raise ValueError("account_max_per_minute needs rate_limit_mode 'per_minute'")
    else:
        if "max_per_hour" in data:
            raise ValueError("remove max_per_hour: per_minute mode has no hourly cap")
        if cfg.max_per_minute > PAIR_MINUTE_CEILING:
            raise ValueError(f"max_per_minute must be <= {PAIR_MINUTE_CEILING} per pair")
        if not cfg.max_per_minute <= cfg.account_max_per_minute <= ACCOUNT_MINUTE_CEILING:
            raise ValueError("account_max_per_minute must be from max_per_minute to "
                             f"{ACCOUNT_MINUTE_CEILING}")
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


def check_alert_events(cfg, event_names):
    if cfg.breaker_alert_endpoint and not cfg.dry_run:
        if not {"message", "message.reaction"} <= set(event_names.split(",")):
            raise ValueError("same_chat_alert needs message and message.reaction webhook events")


def check_typing_events(cfg, event_names, presence_on_connect):
    if cfg.typing_route and not cfg.dry_run:
        if not {"message", "chat_presence"} <= set(event_names.split(",")):
            raise ValueError("typing_from needs message and chat_presence webhook events")
        if presence_on_connect != "available":
            raise ValueError("typing_from needs explicit WHATSAPP_PRESENCE_ON_CONNECT=available")


def check_intake_events(cfg, event_names):
    if cfg.intake_route and not cfg.dry_run and "message" not in event_names.split(","):
        raise ValueError("message_taking needs message webhook events")


def check_group_events(cfg, event_names):
    if cfg.group_route and not cfg.dry_run and "message" not in event_names.split(","):
        raise ValueError("group_mentions needs message webhook events")


def check_group_webhook(cfg, ignore_jids):
    """GOWA drops group traffic before the relay sees it when @g.us is ignored."""
    if not cfg.group_route:
        return
    entries = [entry.strip() for entry in (ignore_jids or "").split(",") if entry.strip()]
    if "@g.us" in entries or set(entries) & set(cfg.group_route[1]):
        raise ValueError("group_mentions needs WHATSAPP_WEBHOOK_IGNORE_JIDS without @g.us")
