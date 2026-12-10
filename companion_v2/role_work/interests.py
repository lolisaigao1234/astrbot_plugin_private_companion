"""The selected role's own interests, shared across its conversations."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import json

from companion_v2.execution.models import TaskError, digest, encode, encode_prompt
from companion_v2.role_work.life.configuration import (
    MAX_INTEREST_NAME, SEED_FIELD_ID, LifeConfigurationOwner, configuration_fields, parse_interest_seeds, target_for,
)
from companion_v2.role_work.state.ownership import role_owner

SEED_FIELD = next(field for field in configuration_fields() if field.field_id == SEED_FIELD_ID)
WEEK = timedelta(weeks=1)
CONTEXT_LIMIT = 6
# Topics and creators are capped separately, so a burst of one never evicts the other.
TOPIC_LIMIT = 30
CREATOR_LIMIT = 10
SEED_WEIGHT = 0.6
# Each piece of evidence closes this share of the gap to 1, so repeated evidence outranks a one-off.
EVIDENCE_STRENGTH = 0.3


def _key(kind, name, uploader_mid=None):
    if kind == "creator" and uploader_mid is not None:
        return kind, uploader_mid
    return (kind, name.casefold()) if kind == "topic" else (kind, name)


def _uploader_mid(value):
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        try:
            value = int(value)
        except ValueError:
            return None
    return value if type(value) is int and value > 0 else None


@dataclass(frozen=True)
class Interest:
    kind: str
    name: str
    weight: float
    last_evidence: datetime
    evidence_count: int
    state: str
    uploader_mid: int | None = None
    ambiguous_creator: bool = False

    @property
    def key(self):
        return _key(self.kind, self.name, self.uploader_mid)

    def at(self, now):
        age = max(now - self.last_evidence, timedelta())
        return replace(self, weight=self.weight * 0.9 ** (age / WEEK),
                       state="fading" if age >= timedelta(days=30) else self.state)

    def with_history(self, prior):
        at = max(self.last_evidence, prior.last_evidence)
        count = self.evidence_count + prior.evidence_count
        active = count >= 3 or "active" in (self.state, prior.state)
        return replace(self, name=prior.name if self.kind == "topic" else self.name,
                       uploader_mid=self.uploader_mid or prior.uploader_mid,
                       ambiguous_creator=self.ambiguous_creator or prior.ambiguous_creator,
                       weight=1 - (1 - self.at(at).weight) * (1 - prior.at(at).weight), last_evidence=at,
                       evidence_count=count, state="active" if active else self.state)


def _record_interest(items, signal):
    key = signal.key
    if signal.kind == "creator":
        named = _key("creator", signal.name)
        mids = {item.uploader_mid for item in items.values()
                if item.uploader_mid is not None and item.name == signal.name}
        if signal.uploader_mid is None:
            if len(mids) > 1:
                signal = replace(signal, ambiguous_creator=True)
            elif len(mids) == 1:
                key = _key("creator", signal.name, mids.pop())
        elif named in items and not items[named].ambiguous_creator and not (mids - {signal.uploader_mid}):
            # Later renames cannot disambiguate evidence collected under a shared name.
            signal = signal.with_history(items.pop(named))
    if key in items:
        signal = signal.with_history(items[key])
    items[signal.key] = signal


def _reaction_evidence(verdict, uploader):
    """One positive signal per topic/creator from this Reaction, regardless of actions."""
    signals = {}

    def add(kind, name, weight):
        if not isinstance(name, str) or type(weight) not in (int, float) or not 0 < weight <= 1:
            return
        name = " ".join(name.split())
        if 0 < len(name) <= MAX_INTEREST_NAME:
            key = _key(kind, name)
            label, previous = signals.get(key, (name, 0))
            signals[key] = label, max(previous, weight)

    topics = verdict.get("topics")
    if isinstance(topics, list):
        for topic in topics[:6]:
            if isinstance(topic, dict):
                add("topic", topic.get("name"), topic.get("weight"))
    add("creator", uploader, verdict.get("creator_weight"))
    return signals


def _is_seed(item, seed):
    kind, name = seed
    # A creator Seed stays itself after its evidence moves to the uploader's MID.
    return item.kind == kind and (item.name.casefold() == name.casefold() if kind == "topic" else item.name == name)


def _restore_seeds(items, seeds, previous, at):
    """Drop unconfigured Seeds that never gained evidence and bring back any configured Seed that is missing."""
    configured = {_key(kind, name) for kind, name in seeds}
    for removed in {_key(kind, name) for kind, name in previous} - configured:
        if removed in items and items[removed].evidence_count == 0:
            del items[removed]
    for kind, name in seeds:
        if not any(_is_seed(item, (kind, name)) for item in items.values()):
            items[_key(kind, name)] = Interest(kind, name, SEED_WEIGHT, at, 0, "active")
    return items


def _evict(items, seeds, at):
    """Keep every Seed and the strongest other Interests within each kind's limit."""
    kept = {item.key for item in items.values() if any(_is_seed(item, seed) for seed in seeds)}
    for kind, limit in (("topic", TOPIC_LIMIT), ("creator", CREATOR_LIMIT)):
        others = sorted((item for item in items.values() if item.kind == kind and item.key not in kept),
                        key=lambda item: (item.at(at).weight, item.last_evidence), reverse=True)
        for item in others[max(limit - sum(key[0] == kind for key in kept), 0):]:
            del items[item.key]
    return items


def interest_block(snapshot, context):
    if snapshot is None:
        return ""
    if not isinstance(snapshot, dict) or snapshot.get("owner") != digest(role_owner(context)):
        raise TaskError("role_interests_invalid", "the Interest snapshot belongs to another role")
    entries = snapshot.get("items")
    if not isinstance(entries, list) or len(entries) > CONTEXT_LIMIT:
        raise TaskError("role_interests_invalid", "invalid Interest snapshot")
    labels = []
    for entry in entries:
        if (not isinstance(entry, list) or len(entry) != 2 or entry[0] not in ("topic", "creator")
                or not isinstance(entry[1], str) or not 0 < len(entry[1]) <= MAX_INTEREST_NAME):
            raise TaskError("role_interests_invalid", "invalid Interest in snapshot")
        labels.append({"话题" if entry[0] == "topic" else "创作者": entry[1]})
    return "【我最近的兴趣】\n" + encode_prompt(labels) if labels else ""


class RoleInterests:
    def __init__(self, runtime):
        self.runtime = runtime
        self.settings = LifeConfigurationOwner(runtime)

    def _read(self, key):
        row = self.runtime.read_one("SELECT value FROM runtime_metadata WHERE key = ?", (key,))
        if row is None:
            return (), {}
        saved = json.loads(row["value"])
        items = {}
        for fields in saved["items"]:
            fields["last_evidence"] = datetime.fromisoformat(fields["last_evidence"])
            item = Interest(**fields)
            items[item.key] = item
        return tuple(tuple(seed) for seed in saved["seeds"]), items

    def _seeds(self, context):
        target = self.settings.role_target(target_for(context))
        snapshot = self.settings.read(target, (SEED_FIELD,))
        return parse_interest_seeds(snapshot.fields[SEED_FIELD_ID].value)

    def _update(self, context, at, evidence, uploader_mid=None):
        key = "role.interests.v1:" + digest(role_owner(context))
        if not evidence:
            previous, items = self._read(key)
            seeds = self._seeds(context)
            if previous == seeds and _evict(_restore_seeds(dict(items), seeds, previous, at), seeds, at) == items:
                return items

        with self.runtime.transaction() as connection:
            previous, items = self._read(key)
            seeds = self._seeds(context)
            items = _restore_seeds(items, seeds, previous, at)
            for (kind, _), (name, weight) in evidence.items():
                mid = uploader_mid if kind == "creator" else None
                _record_interest(items, Interest(kind, name, weight * EVIDENCE_STRENGTH, at, 1, "trial", mid))
            items = _evict(items, seeds, at)
            payload = encode({"seeds": seeds, "items": list(items.values())})
            connection.execute("""INSERT INTO runtime_metadata (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value""", (key, payload))
        return items

    def list(self, context, at):
        items = self._update(context, at, {})
        return sorted((item.at(at) for item in items.values()),
                      key=lambda item: (item.weight, item.last_evidence), reverse=True)

    def apply_reaction(self, context, verdict, *, uploader, at, uploader_mid=None):
        self._update(context, at, _reaction_evidence(verdict, uploader), _uploader_mid(uploader_mid))

    def capture(self, context, at):
        recent = [[item.kind, item.name] for item in self.list(context, at) if item.state != "fading"][:CONTEXT_LIMIT]
        return {"owner": digest(role_owner(context)), "items": recent} if recent else None

    def context_block(self, context, at):
        return interest_block(self.capture(context, at), context)
