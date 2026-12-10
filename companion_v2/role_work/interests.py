"""The selected role's own interests, shared across its conversations."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import json

from companion_v2.execution.models import TaskError, digest, encode, encode_prompt
from companion_v2.role_work.life.configuration import (
    MAX_INTEREST_NAME, SEED_FIELD_ID, LifeConfigurationOwner, configuration_fields, parse_interest_seeds, target_for,
)
from companion_v2.role_work.state.ownership import role_owner
from companion_v2.role_work.themes import OTHER, THEMES, theme_of

SEED_FIELD = next(field for field in configuration_fields() if field.field_id == SEED_FIELD_ID)
WEEK = timedelta(weeks=1)
CONTEXT_LIMIT = 6
# Topics and creators are capped separately, so a burst of one never evicts the other.
TOPIC_LIMIT = 30
CREATOR_LIMIT = 10
# A full Theme evicts its own weakest topic, so one subject cannot fill the topic limit.
THEME_TOPIC_LIMIT = 8
SEED_WEIGHT = 0.6
# Each piece of evidence closes this share of the gap to 1, so repeated evidence outranks a one-off.
EVIDENCE_STRENGTH = 0.3
# A Theme rests while it holds more than this share of her last Watches with a Main Theme,
# once there are at least THEME_MINIMUM of them.
THEME_WINDOW = 20
RESTING_SHARE = 0.3
THEME_MINIMUM = 5
SEARCH_THEMES = 3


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
    # Seeds start without a Theme; evidence gives an Interest the Theme of its latest Reaction.
    theme: str | None = None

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
                       theme=self.theme or prior.theme,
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


def main_theme(verdict):
    return theme_of(verdict.get("main_theme"))


def _reaction_evidence(verdict, uploader):
    """One positive signal per topic/creator from this Reaction, regardless of actions."""
    signals = {}

    def add(kind, name, weight, theme):
        if not isinstance(name, str) or type(weight) not in (int, float) or not 0 < weight <= 1:
            return
        name = " ".join(name.split())
        if 0 < len(name) <= MAX_INTEREST_NAME:
            key = _key(kind, name)
            label, previous, previous_theme = signals.get(key, (name, 0, theme))
            signals[key] = label, max(previous, weight), previous_theme

    topics = verdict.get("topics")
    if isinstance(topics, list):
        for topic in topics[:6]:
            if isinstance(topic, dict):
                theme = topic.get("theme")
                add("topic", topic.get("name"), topic.get("weight"), None if theme is None else theme_of(theme))
    add("creator", uploader, verdict.get("creator_weight"), main_theme(verdict))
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
    """Keep every Seed, then the strongest other topics of each Theme, then the strongest of each kind."""
    kept = {item.key for item in items.values() if any(_is_seed(item, seed) for seed in seeds)}

    def strongest(group):
        return sorted((item for item in items.values() if item.key not in kept and group(item)),
                      key=lambda item: (item.at(at).weight, item.last_evidence), reverse=True)

    for theme in {item.theme or OTHER for item in items.values() if item.kind == "topic"}:
        for item in strongest(lambda item: item.kind == "topic" and (item.theme or OTHER) == theme)[THEME_TOPIC_LIMIT:]:
            del items[item.key]
    for kind, limit in (("topic", TOPIC_LIMIT), ("creator", CREATOR_LIMIT)):
        for item in strongest(lambda item: item.kind == kind)[max(limit - sum(key[0] == kind for key in kept), 0):]:
            del items[item.key]
    return items


def _theme(item, seeds):
    """A Seed without a Theme has none; other Interests from before Themes count as other."""
    if item.theme is None and any(_is_seed(item, seed) for seed in seeds):
        return None
    return item.theme or OTHER


def _rests(item, seeds, resting):
    return _theme(item, seeds) in resting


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

    def _update(self, context, at, evidence, uploader_mid=None, creator=None):
        key = "role.interests.v1:" + digest(role_owner(context))
        if not evidence and creator is None:
            previous, items = self._read(key)
            seeds = self._seeds(context)
            if previous == seeds and _evict(_restore_seeds(dict(items), seeds, previous, at), seeds, at) == items:
                return items

        with self.runtime.transaction() as connection:
            previous, items = self._read(key)
            seeds = self._seeds(context)
            items = _restore_seeds(items, seeds, previous, at)
            for (kind, _), (name, weight, theme) in evidence.items():
                mid = uploader_mid if kind == "creator" else None
                _record_interest(items, Interest(kind, name, weight * EVIDENCE_STRENGTH, at, 1, "trial", mid,
                                                 theme=theme))
            if creator is not None:
                # A creator follows the Main Theme of her latest Watch of their work, even without new evidence.
                name, theme = creator
                mids = {item.uploader_mid for item in items.values()
                        if item.kind == "creator" and item.name == name and item.uploader_mid is not None}
                mid = uploader_mid if uploader_mid is not None or len(mids) != 1 else mids.pop()
                if (found := _key("creator", name, mid)) in items:
                    items[found] = replace(items[found], theme=theme)
            items = _evict(items, seeds, at)
            payload = encode({"seeds": seeds, "items": list(items.values())})
            connection.execute("""INSERT INTO runtime_metadata (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value""", (key, payload))
        return items

    def list(self, context, at, *, resting=frozenset()):
        items = self._update(context, at, {})
        seeds = self._seeds(context) if resting else ()
        return sorted((item.at(at) for item in items.values() if not _rests(item, seeds, resting)),
                      key=lambda item: (item.weight, item.last_evidence), reverse=True)

    def recent_main_themes(self, context):
        """Main Themes of her latest Watches that have one, newest first."""
        rows = self.runtime.read_all("""SELECT json_extract(record_json, '$.main_theme') AS theme FROM role_activities
            WHERE owner_key = ? AND state = 'completed' AND json_extract(record_json, '$.work.kind') = 'video_watch'
            AND json_extract(record_json, '$.main_theme') IS NOT NULL
            ORDER BY updated_at DESC, rowid DESC LIMIT ?""", (digest(role_owner(context)), THEME_WINDOW))
        return tuple(row["theme"] for row in rows if row["theme"] in THEMES)

    def resting_themes(self, context):
        recent = self.recent_main_themes(context)
        if len(recent) < THEME_MINIMUM:
            return frozenset()
        return frozenset(theme for theme in recent if recent.count(theme) / len(recent) > RESTING_SHARE)

    def search_keywords(self, context, at):
        """One keyword from each of her up to three strongest Themes, then one explore keyword."""
        seeds = self._seeds(context)
        strongest, themeless, faded = {}, [], []
        for item in self.list(context, at, resting=self.resting_themes(context)):
            if item.kind != "topic":
                continue
            theme = _theme(item, seeds)
            if item.state == "fading":
                if any(_is_seed(item, seed) for seed in seeds):
                    faded.append((theme, item))
            elif theme is None:
                themeless.append(item)
            else:
                strongest.setdefault(theme, item)
        themes = list(strongest)[:SEARCH_THEMES]
        # Each theme-less Seed is its own subject: they fill missing Themes, then explore first.
        main = [strongest[theme] for theme in themes] + themeless[:SEARCH_THEMES - len(themes)]
        themeless = themeless[SEARCH_THEMES - len(themes):]
        # Then the Theme she Watched least recently; Seeds are never forgotten, so a fading one explores last.
        faded = [item for theme, item in faded if theme not in themes]
        others = [theme for theme in strongest if theme not in themes]
        explore = None
        if themeless or not others and faded:
            pool = themeless or faded
            explore = pool[int(at.timestamp() // 3600) % len(pool)]
        elif others:
            recent = self.recent_main_themes(context)
            explore = strongest[max(others, key=lambda theme: (
                recent.index(theme) if theme in recent else len(recent), strongest[theme].weight))]
        return [item.name for item in main] + ([explore.name] if explore else [])

    def apply_reaction(self, context, verdict, *, uploader, at, uploader_mid=None):
        name = " ".join(uploader.split()) if isinstance(uploader, str) else ""
        creator = (name, main_theme(verdict)) if 0 < len(name) <= MAX_INTEREST_NAME else None
        self._update(context, at, _reaction_evidence(verdict, uploader), _uploader_mid(uploader_mid), creator)

    def capture(self, context, at, *, resting=frozenset()):
        recent = [[item.kind, item.name] for item in self.list(context, at, resting=resting)
                  if item.state != "fading"][:CONTEXT_LIMIT]
        return {"owner": digest(role_owner(context)), "items": recent} if recent else None

    def context_block(self, context, at, *, resting=frozenset()):
        return interest_block(self.capture(context, at, resting=resting), context)
