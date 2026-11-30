"""
Sigma Rule Matching Engine - Real-time log analysis against Sigma detection rules
Evaluates incoming logs against Sigma rules and generates security detection events
"""

import asyncio
import json
import re
import time
import uuid
from datetime import datetime, timedelta
from typing import Dict, List, Any, Optional, Union, Tuple
from dataclasses import dataclass, asdict
from enum import Enum
import structlog

# Import security analytics components
from security_analytics import SigmaRule, DetectionSeverity, SecurityDetection
from correlation import (CorrelationRule, CorrelationRuleError, afeed_alert, get_correlation_store, order_for_chaining,
                         parse_timespan)
from events.publishers.security_publisher import SecurityEventPublisher
from events.constants import EVENT_SECURITY_DETECTION_TRIGGERED
from services.high_performance_normalizer import normalize_log_fast

logger = structlog.get_logger(__name__)


class MatchResult(str, Enum):
    """Sigma rule match result types"""
    MATCH = "match"
    NO_MATCH = "no_match"
    ERROR = "error"


@dataclass
class SigmaMatch:
    """Represents a successful Sigma rule match"""
    rule_id: str
    rule_title: str
    log_entry: Dict[str, Any]
    matched_fields: Dict[str, Any]
    severity: DetectionSeverity
    attack_techniques: List[str]
    kill_chain_phases: List[str]
    timestamp: datetime
    customer_id: str

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for event publishing"""
        return {
            "rule_id": self.rule_id,
            "rule_title": self.rule_title,
            "log_entry": self.log_entry,
            "matched_fields": self.matched_fields,
            "severity": self.severity.value,
            "attack_techniques": self.attack_techniques,
            "kill_chain_phases": self.kill_chain_phases,
            "timestamp": self.timestamp.isoformat(),
            "customer_id": self.customer_id
        }


@dataclass
class CountCondition:
    """Parsed count condition from Sigma rule"""
    threshold: int
    operator: str  # 'gt', 'gte', 'lt', 'lte', 'eq'
    group_by: Optional[List[str]] = None  # Fields to group by (e.g., ['src_ip'])
    timeframe: Optional[str] = None  # e.g., '5m', '1h'

    @staticmethod
    def parse(condition: str) -> Optional['CountCondition']:
        """
        Parse a count condition string.

        Supported forms:

        Logforge-native:
            - "selection | count() > 10"
            - "selection | count(by=['src_ip']) > 5"
            - "selection | count(by=[\"src_ip\"]) > 5"

        Standard Sigma aggregation (ENH-015):
            - "count(selection) >= 10 by src_ip"
            - "selection | count() > 5 by src_ip, user"

        The standard form previously returned None, so a rule using it fell
        through to the SIMPLE evaluation path and never fired. That is how
        `packages/rules/brute_force_detection.yml` -- a shipped rule -- came to
        be silently dead.
        """
        import re

        # Pattern for count conditions.
        # Accepts an optional argument inside count(...) -- either the
        # Logforge `by=[...]` form or a bare selection name as in standard
        # Sigma -- followed by a comparison, then an optional trailing
        # `by field1, field2`.
        count_pattern = (
            r'count\s*\(\s*(?:by\s*=\s*\[(?P<by_list>[^\]]+)\]|(?P<arg>[^)]*))?\s*\)'
            r'\s*(?P<op>>=|<=|==|>|<|=)\s*(?P<threshold>\d+)'
            r'(?:\s+by\s+(?P<by_fields>[A-Za-z0-9_.,\s]+))?'
        )

        match = re.search(count_pattern, condition, re.IGNORECASE)
        if not match:
            return None

        group_by_str = match.group("by_list")
        trailing_by = match.group("by_fields")
        op_str = match.group("op")
        threshold_str = match.group("threshold")

        # Parse group_by fields
        group_by = None
        if group_by_str:
            # Remove quotes and split by comma
            fields = re.findall(r'["\']([^"\']+)["\']', group_by_str)
            if fields:
                group_by = fields
        elif trailing_by:
            # Standard Sigma: `... >= 10 by src_ip, user`
            fields = [f.strip() for f in trailing_by.split(",") if f.strip()]
            if fields:
                group_by = fields

        # Map operators
        op_map = {
            '>': 'gt',
            '>=': 'gte',
            '<': 'lt',
            '<=': 'lte',
            '==': 'eq',
            '=': 'eq'
        }
        operator = op_map.get(op_str, 'gt')

        return CountCondition(
            threshold=int(threshold_str),
            operator=operator,
            group_by=group_by
        )

    def check_threshold(self, count: int) -> bool:
        """Check if a count meets the threshold condition"""
        if self.operator == 'gt':
            return count > self.threshold
        elif self.operator == 'gte':
            return count >= self.threshold
        elif self.operator == 'lt':
            return count < self.threshold
        elif self.operator == 'lte':
            return count <= self.threshold
        elif self.operator == 'eq':
            return count == self.threshold
        return False


_COMPARISON = re.compile(r"^\s*(>=|<=|>|<)\s*(-?\d+(?:\.\d+)?)\s*$")


class SigmaFieldMatcher:
    """Handles field-level matching for Sigma rule conditions"""

    @staticmethod
    def _match_numeric_comparison(log_value: Any, rule_str: str) -> Optional[bool]:
        """
        Evaluate a comparison-style rule value such as ">1000000" (ENH-027).

        Returns:
            True/False if this IS a numeric comparison and it could be
            evaluated; None if the rule value is not a comparison, so the
            caller falls through to normal string matching.

        Returning None rather than False for non-comparisons matters: treating
        an ordinary value as a failed comparison would break every plain
        equality match.
        """
        if ">" not in rule_str and "<" not in rule_str:
            return None  # the common case, without the regex
        match = _COMPARISON.match(rule_str)
        if not match:
            return None

        operator_token, threshold_str = match.groups()

        try:
            numeric_log_value = float(str(log_value).strip())
        except (TypeError, ValueError):
            # The rule asks for a numeric comparison but the log value is not
            # numeric, so it cannot satisfy the condition.
            return False

        threshold = float(threshold_str)

        if operator_token == ">":
            return numeric_log_value > threshold
        if operator_token == ">=":
            return numeric_log_value >= threshold
        if operator_token == "<":
            return numeric_log_value < threshold
        return numeric_log_value <= threshold

    @staticmethod
    def match_field(log_value: Any, rule_value: Any, operator: str = "eq") -> bool:
        """
        Match a log field value against a rule condition

        Args:
            log_value: Value from the log entry
            rule_value: Expected value from the Sigma rule
            operator: Matching operator (eq, contains, regex, etc.)

        Returns:
            bool: True if the field matches the condition
        """
        try:
            if log_value is None:
                return False

            # Convert both to strings for comparison
            log_str = str(log_value).lower()

            # ENH-039: the Sigma `|all` modifier. A list is normally an OR
            # ("any of these values"); `|all` makes it an AND ("every one of
            # these must be present").
            #
            # This matters for rules that need TWO conditions on the same
            # field -- e.g. "the process is w3wp.exe AND the command line
            # spawns a shell". Expressing that with two `command_line|contains`
            # keys is invalid YAML semantics: the duplicate mapping key is
            # silently discarded, leaving only the second condition. That
            # produced 11 broken selections in the content pack, one of which
            # degraded to "any cmd.exe" and fired on benign activity.
            require_all = False
            if operator and operator.endswith("|all"):
                require_all = True
                operator = operator[: -len("|all")] or "eq"

            # Handle list of values in rule
            if isinstance(rule_value, list):
                if operator in ("contains", "startswith", "endswith") and all(
                        isinstance(v, str) for v in rule_value):
                    # The common SigmaHQ shape (Image|endswith: [...]): the log value lowered once.
                    values = [v.lower() for v in rule_value]
                    if operator == "contains":
                        hits = (v in log_str for v in values)
                    elif operator == "startswith":
                        hits = (log_str.startswith(v) for v in values)
                    else:
                        hits = (log_str.endswith(v) for v in values)
                    return all(hits) if require_all else any(hits)
                combine = all if require_all else any
                return combine(
                    SigmaFieldMatcher.match_field(log_value, val, operator)
                    for val in rule_value
                )

            rule_str = str(rule_value).lower()

            # ENH-027: numeric comparison values such as ">1000000" or "<=50".
            #
            # `packages/rules/data_exfiltration.yml` uses this Sigma idiom for
            # its size and duration thresholds. Without this branch the value
            # was compared as a LITERAL STRING, so `bytes_out: ">1000000"` only
            # matched a log whose bytes_out was the text ">1000000" -- meaning
            # the rule could never fire. Verified by its positive-sample test.
            if operator in ("eq", None):
                comparison = SigmaFieldMatcher._match_numeric_comparison(
                    log_value, rule_str
                )
                if comparison is not None:
                    return comparison

            # Handle different operators
            if operator == "eq" or operator is None:
                return log_str == rule_str
            elif operator == "contains":
                return rule_str in log_str
            elif operator == "startswith":
                return log_str.startswith(rule_str)
            elif operator == "endswith":
                return log_str.endswith(rule_str)
            elif operator in ("regex", "re"):  # `re` is the Sigma spec name
                try:
                    return bool(re.search(rule_str, log_str, re.IGNORECASE))
                except re.error:
                    logger.warning(f"Invalid regex pattern: {rule_str}")
                    return False
            elif operator == "cidr":  # Sigma's cidr modifier: the value is an address inside the network
                import ipaddress

                try:
                    return ipaddress.ip_address(log_str.strip()) in ipaddress.ip_network(rule_str.strip(), strict=False)
                except ValueError:
                    return False
            elif operator == "gt":
                try:
                    return float(log_str) > float(rule_str)
                except (ValueError, TypeError):
                    return False
            elif operator == "gte":
                try:
                    return float(log_str) >= float(rule_str)
                except (ValueError, TypeError):
                    return False
            elif operator == "lt":
                try:
                    return float(log_str) < float(rule_str)
                except (ValueError, TypeError):
                    return False
            elif operator == "lte":
                try:
                    return float(log_str) <= float(rule_str)
                except (ValueError, TypeError):
                    return False
            else:
                logger.warning(f"Unknown operator: {operator}")
                return False

        except Exception as e:
            logger.error(f"Error matching field {log_value} against {rule_value} with operator {operator}: {e}")
            return False


class SigmaConditionEvaluator:
    """Evaluates Sigma rule detection conditions"""

    def __init__(self):
        self.field_matcher = SigmaFieldMatcher()
        self._values = None  # (event, {field: value}) while one event's rules are evaluated

    def begin_event(self, log_entry: Dict[str, Any]) -> None:
        """Keep field values for `log_entry` until end_event(): its rules read the same fields many times, and
        a lookup only reads the event. The cache holds the event itself and is used only for that object, so
        batches evaluated concurrently with one evaluator still get exact values (just uncached)."""
        self._values = (log_entry, {})

    def end_event(self) -> None:
        self._values = None

    def _get_field_value(self, log_entry: Dict[str, Any], field_name: str) -> Any:
        values = getattr(self, "_values", None)
        if values is not None and values[0] is log_entry:
            cache = values[1]
            try:
                return cache[field_name]
            except KeyError:
                value = cache[field_name] = self._lookup_field_value(log_entry, field_name)
                return value
        return self._lookup_field_value(log_entry, field_name)

    def evaluate_selection(self, log_entry: Dict[str, Any], selection: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
        """
        Evaluate a selection block against a log entry

        Args:
            log_entry: The log entry to check
            selection: The selection criteria from the Sigma rule

        Returns:
            Tuple of (match_result, matched_fields)
        """
        matched_fields = {}

        try:
            for field_name, expected_value in selection.items():
                # Handle special field operators (e.g., "command_line|contains")
                if "|" in field_name:
                    base_field, operator = field_name.split("|", 1)
                else:
                    base_field = field_name
                    operator = "eq"

                # Get the actual field value from the log
                log_value = self._get_field_value(log_entry, base_field)

                # Check if the field matches
                if self.field_matcher.match_field(log_value, expected_value, operator):
                    matched_fields[field_name] = {
                        "log_value": log_value,
                        "expected_value": expected_value,
                        "operator": operator
                    }
                else:
                    # If any field doesn't match, the selection fails
                    return False, {}

            # All fields matched
            return True, matched_fields

        except Exception as e:
            logger.error(f"Error evaluating selection: {e}")
            return False, {}

    def _lookup_field_value(self, log_entry: Dict[str, Any], field_name: str) -> Any:
        """
        Get a field value from a log entry, supporting nested fields

        Args:
            log_entry: The log entry dictionary
            field_name: The field name (supports dot notation for nested fields)

        Returns:
            The field value or None if not found
        """
        try:
            # Handle nested field access (e.g., "user.name")
            if "." in field_name:
                # Top-level path first, then the same path under attrs, where
                # caller fields and ingest enrichment (threat.*, geo.*) live.
                for root in (log_entry, log_entry.get("attrs") if isinstance(log_entry.get("attrs"), dict) else None):
                    current_value = root
                    for part in field_name.split("."):
                        if isinstance(current_value, dict) and part in current_value:
                            current_value = current_value[part]
                        else:
                            current_value = None
                            break
                    if current_value is not None:
                        return current_value
                if field_name.startswith("ocsf."):
                    # Phase 5 common schema: map today's fields to OCSF at read time.
                    from ocsf_schema import resolve

                    return resolve(log_entry, field_name[len("ocsf."):])
                return None
            value = log_entry.get(field_name)
            if value not in (None, ""):
                return value
            # Ingestion keeps caller-supplied fields under `attrs`, and fills
            # model columns the caller didn't send with "": an empty column
            # must not hide the caller's value.
            attrs = log_entry.get("attrs")
            if isinstance(attrs, dict) and attrs.get(field_name) not in (None, ""):
                return attrs[field_name]
            return value
        except Exception:
            return None


class _RuleIndex:
    """Rules by the plain values every match of theirs needs.

    A selection is required when the condition is false whenever it is (`lf_source and (selection)` requires
    both). The keys of required selections without a modifier (`service: windows`, `attrs.event_id: [12, 13]`)
    are equalities, compared as the matcher does (lower-cased strings). Rules are grouped by those field names
    and indexed by the values, so an event is only matched against the rules whose required equalities it meets,
    plus the rules without any. Source pack rules (sigmahq_import) all start with such a selection. Candidates
    then go through _PresenceFilter (fields) and _AnchorFilter (required suffixes, prefixes and substrings); what
    is left is still evaluated in full."""

    MAX_COMBINATIONS = 64

    def __init__(self, compiled_rules):
        """Built from `compiled_rules` ([(rule dict, SigmaRule)]) and bound to them. The structure holds rule
        positions only and depends only on each rule's detection, so for_batch() can reuse it for a later batch
        with the same detections, bound to that batch's rule objects."""
        from itertools import product

        self.groups: Dict[tuple, Dict[tuple, list]] = {}  # fields -> values -> positions
        self._unindexed: list = []  # positions
        for position, (rule_dict, rule) in enumerate(compiled_rules):
            entry = position
            detection = getattr(rule, "detection", None) or {}
            keys: Dict[str, set] = {}
            for block in _required_blocks(detection):
                for field_name, value in block.items():
                    values = value if isinstance(value, list) else [value]
                    if "|" in str(field_name) or not values or any(
                            v is None or isinstance(v, (dict, list, bool)) or not str(v)
                            or any(c in str(v) for c in "<>") for v in values):
                        continue
                    lowered = {str(v).lower() for v in values}
                    # The same field in two required selections: the event's value must be in both.
                    both = keys[str(field_name)] & lowered if str(field_name) in keys else lowered
                    keys[str(field_name)] = both or keys.get(str(field_name), lowered)
            # Too many value combinations: leave out the fields with the most values (still necessary keys).
            while keys and _combinations(keys) > self.MAX_COMBINATIONS:
                del keys[max(keys, key=lambda f: (len(keys[f]), f))]
            keys = {f: sorted(v) for f, v in keys.items()}
            if not keys:
                self._unindexed.append(entry)
                continue
            fields = tuple(sorted(keys))
            table = self.groups.setdefault(fields, {})
            for combo in product(*(keys[f] for f in fields)):
                table.setdefault(combo, []).append(entry)

        # Unindexed rules are filtered per set of absent fields (one lookup per event); the indexed rules an
        # event hits, one by one.
        self.presence = _PresenceFilter(compiled_rules, memo_positions=set(self._unindexed))
        self.anchors = _AnchorFilter(compiled_rules)
        self.entries = [(i, d, r) for i, (d, r) in enumerate(compiled_rules)]

    _CACHE: Dict[tuple, "_RuleIndex"] = {}
    _CACHE_MAX = 32

    @classmethod
    def for_batch(cls, compiled_rules) -> "_RuleIndex":
        """The index for these rules: built once per set of detections (in order) and kept, then bound to this
        batch's rule objects, so a changed title or severity is never served from an older batch. Building it
        for ~1,900 rules takes ~0.2 s, once per batch before."""
        key = tuple(json.dumps(getattr(r, "detection", None), sort_keys=True, default=str) for _, r in compiled_rules)
        index = cls._CACHE.get(key)
        if index is None:
            index = cls(compiled_rules)
            if len(cls._CACHE) >= cls._CACHE_MAX:
                cls._CACHE.clear()
            cls._CACHE[key] = index
        bound = object.__new__(cls)
        bound.__dict__.update(index.__dict__)
        bound.entries = [(i, d, r) for i, (d, r) in enumerate(compiled_rules)]
        return bound

    @property
    def unindexed(self) -> list:
        return [self.entries[p] for p in self._unindexed]

    def candidates(self, event, get_value) -> list:
        """The rules to evaluate on `event`, in their original order, without those the event can't match
        for lack of fields (_PresenceFilter) or for a required suffix, prefix or substring (_AnchorFilter)."""
        _, unindexed = self.presence.for_event(event, get_value, self._unindexed)
        hits = []
        for fields, table in self.groups.items():
            values = []
            for f in fields:
                v = get_value(event, f)
                if v is None:
                    break
                values.append(str(v).lower())
            else:
                hits.extend(table.get(tuple(values), ()))
        if hits and self.anchors.rules:
            hits = self.anchors.keep(hits, event, get_value)
        found = list(unindexed) + (self.presence.keep(hits, event, get_value) if hits else [])
        if unindexed and self.anchors.rules:
            found = self.anchors.keep(found, event, get_value)
        found.sort()
        return [self.entries[p] for p in found]


def _combinations(keys) -> int:
    n = 1
    for values in keys.values():
        n *= len(values)
    return n


def _required_blocks(detection) -> list:
    """The selection blocks (mappings) every match of the rule satisfies: those whose being false makes the
    condition false (_kleene). None when the condition doesn't parse or names undefined selections."""
    from sigma_condition import SigmaConditionError, parse_condition

    names = [n for n, b in detection.items() if n != "condition" and isinstance(b, (dict, list))]
    try:
        ast = parse_condition(str(detection.get("condition", "selection")))
    except SigmaConditionError:
        return []
    if not names or any(n not in names for n in ast.identifiers()):
        return []
    return [detection[n] for n in names if isinstance(detection[n], dict) and _kleene(ast, names, {n}) is False]


class _AnchorFilter:
    """Rules an event can't match because a required key's suffix, prefix or substring isn't in its value.

    An anchor is a key of a required selection (_required_blocks) with `endswith`, `startswith` or `contains`
    (optionally `|all`) on string values: the matcher lower-cases both sides and needs one value (all values
    with `|all`) to end, start, or be found in the field's value. An anchor passes when one of its needles is
    found, the needles being its values, or for `|all` its longest value (necessary, not sufficient). A rule
    whose anchor doesn't pass is dropped; the rest are evaluated in full. Needles are looked up per field and
    operator: suffixes and prefixes by length in a table, substrings through a trigram index then `in`. A key
    with an empty value (or a substring shorter than a trigram) isn't an anchor."""

    GRAM = 3

    def __init__(self, compiled_rules):
        self.rules: Dict[int, tuple] = {}  # position -> anchor ids, all of which must pass
        ids: Dict[tuple, int] = {}
        # (field, op) -> needle structure: suffix/prefix: {length: {needle: {anchor ids}}};
        # contains: {gram: {needle: {anchor ids}}}
        self.tables: Dict[tuple, Dict] = {}
        self._field_of: Dict[int, str] = {}
        for position, (_, rule) in enumerate(compiled_rules):
            anchors = []
            for block in _required_blocks(getattr(rule, "detection", None) or {}):
                for key, expected in block.items():
                    base, _, op = str(key).partition("|")
                    require_all = op.endswith("|all")
                    op = op[:-len("|all")] if require_all else op
                    if op not in ("endswith", "startswith", "contains"):
                        continue
                    values = expected if isinstance(expected, list) else [expected]
                    if not values or not all(isinstance(v, str) for v in values):
                        continue
                    needles = [v.lower() for v in values]
                    if require_all:
                        needles = [max(needles, key=len)]
                    shortest = self.GRAM if op == "contains" else 1
                    if any(len(n) < shortest for n in needles):
                        continue
                    anchor = (base, op, tuple(sorted(set(needles))))
                    if anchor not in ids:
                        ids[anchor] = len(ids)
                        self._add(anchor, ids[anchor])
                    anchors.append(ids[anchor])
            if anchors:
                self.rules[position] = tuple(sorted(set(anchors)))

    def _add(self, anchor, anchor_id) -> None:
        field, op, needles = anchor
        self._field_of[anchor_id] = field
        table = self.tables.setdefault((field, op), {})
        for needle in needles:
            key = needle[:self.GRAM] if op == "contains" else len(needle)
            table.setdefault(key, {}).setdefault(needle, set()).add(anchor_id)

    def passing(self, event, get_value, fields=None) -> set:
        """The anchors `event` passes (only those on `fields`, when given)."""
        out: set = set()
        for (field, op), table in self.tables.items():
            if fields is not None and field not in fields:
                continue
            value = get_value(event, field)
            if value is None:
                continue  # the matcher fails every key on an absent field
            text = str(value).lower()
            if op == "endswith":
                for length, needles in table.items():
                    hit = needles.get(text[-length:]) if len(text) >= length else None
                    if hit:
                        out |= hit
            elif op == "startswith":
                for length, needles in table.items():
                    hit = needles.get(text[:length]) if len(text) >= length else None
                    if hit:
                        out |= hit
            else:
                grams = {text[i:i + self.GRAM] for i in range(len(text) - self.GRAM + 1)}
                for gram in grams & table.keys():
                    for needle, hit in table[gram].items():
                        if needle in text:
                            out |= hit
        return out

    def keep(self, entries, event, get_value) -> list:
        """`entries` without the rules whose anchors `event` doesn't all pass."""
        anchored = [self.rules[p] for p in entries if p in self.rules]
        if not anchored:
            return entries
        ok = self.passing(event, get_value, {self._field_of[a] for ids in anchored for a in ids})
        return [p for p in entries if p not in self.rules or all(a in ok for a in self.rules[p])]


class _PresenceFilter:
    """Rules an event can't match because it lacks fields every match needs.

    A selection block needs a field when the matcher, given no value (what the evaluator gets for an absent field),
    says no for that key: `command_line|contains: x` needs command_line, `field: null` doesn't. Which selections
    can't match follows from the event's absent fields; the condition is then evaluated in three-valued logic
    (false, true, unknown), so `not`, `1 of` and `all of` stay sound, and a rule is dropped only when its condition
    is false whatever its other selections do. Values are looked up with the evaluator's own lookup, so a field
    is absent here exactly when the evaluator would see None. Events of one source share their absent fields:
    the result is kept per set of absent fields. A rule whose condition doesn't parse, or with a block that isn't
    a mapping, is never dropped (it's evaluated, and reported, as before)."""

    MEMO = 4096

    def __init__(self, compiled_rules, memo_positions=None):
        """`memo_positions`: the rules filtered per set of absent fields (for_event), by default all; the others
        are checked one by one (keep)."""
        from sigma_condition import SigmaConditionError, parse_condition

        matcher = SigmaFieldMatcher()
        self.rules = []  # (position, condition AST, selection names, {selection: needed fields})
        fields = set()
        for position, (_, rule) in enumerate(compiled_rules):
            detection = getattr(rule, "detection", None) or {}
            names = [n for n, b in detection.items() if n != "condition" and isinstance(b, (dict, list))]
            try:
                ast = parse_condition(str(detection.get("condition", "selection")))
            except SigmaConditionError:
                continue
            if not names or any(n not in names for n in ast.identifiers()):
                continue
            needs = {}
            for name in names:
                block = detection[name]
                if not isinstance(block, dict):
                    continue
                need = set()
                for key, expected in block.items():
                    base, _, op = str(key).partition("|")
                    try:
                        if not matcher.match_field(None, expected, op or "eq"):
                            need.add(base)
                    except Exception:
                        pass  # undecided: not needed
                if need:
                    needs[name] = frozenset(need)
            if needs:
                self.rules.append((position, ast, names, needs))
                if memo_positions is None or position in memo_positions:
                    fields |= {f for need in needs.values() for f in need}
        self.by_position = {r[0]: r for r in self.rules}
        if memo_positions is not None:
            self.rules = [r for r in self.rules if r[0] in memo_positions]
        self.fields = sorted(fields)
        self._memo: Dict[frozenset, tuple] = {}
        self._verdicts: Dict[tuple, bool] = {}  # (position, failed selections) -> the rule can still match

    def for_event(self, event, get_value, unindexed) -> tuple:
        """(positions of the rules `event` can't match, `unindexed` without them)."""
        if not self.rules:
            return frozenset(), unindexed
        absent = frozenset(f for f in self.fields if get_value(event, f) is None)
        hit = self._memo.get(absent)
        if hit is None:
            impossible = frozenset(
                position for position, ast, names, needs in self.rules
                if _kleene(ast, names, {n for n, need in needs.items() if need & absent}) is False)
            hit = (impossible, [p for p in unindexed if p not in impossible] if impossible else unindexed)
            if len(self._memo) >= self.MEMO:
                self._memo.clear()
            self._memo[absent] = hit
        return hit

    def keep(self, entries, event, get_value) -> list:
        """`entries` without the rules `event` can't match for lack of fields, checked rule by rule."""
        out = []
        for entry in entries:
            rule = self.by_position.get(entry)
            if rule is not None:
                position, ast, names, needs = rule
                failed = frozenset(n for n, need in needs.items() if any(get_value(event, f) is None for f in need))
                if failed:
                    key = (position, failed)
                    verdict = self._verdicts.get(key)
                    if verdict is None:
                        if len(self._verdicts) >= self.MEMO * 4:
                            self._verdicts.clear()
                        verdict = self._verdicts[key] = _kleene(ast, names, failed) is not False
                    if not verdict:
                        continue
            out.append(entry)
        return out


def _kleene(node, names, failed) -> Optional[bool]:
    """The condition's value when the selections in `failed` are false and the others unknown: True, False, or
    None (unknown). Quantifiers as Quantifier.evaluate: no target is false."""
    from sigma_condition import And, Identifier, Not, Or, Quantifier

    if isinstance(node, Identifier):
        return False if node.name in failed else None
    if isinstance(node, Not):
        v = _kleene(node.operand, names, failed)
        return None if v is None else not v
    if isinstance(node, (And, Or)):
        values = (_kleene(node.left, names, failed), _kleene(node.right, names, failed))
    elif isinstance(node, Quantifier):
        targets = node._targets(names)
        if not targets:
            return False
        values = tuple(False if t in failed else None for t in targets)
        node = And if node.mode == "all" else Or
    else:
        return None
    if node is And or isinstance(node, And):
        return False if False in values else (True if all(v is True for v in values) else None)
    return True if True in values else (False if all(v is False for v in values) else None)


def compile_correlation_rules(correlation_dicts, count_rules):
    """Correlation rules for this batch: the tenant's Sigma correlation
    rules, plus one windowed event_count per count() rule. Invalid rules
    are skipped with a warning; the rest still run."""
    compiled: List[CorrelationRule] = []
    meta: Dict[str, Dict[str, Any]] = {}
    for rule_dict in correlation_dicts:
        try:
            data = dict(rule_dict)
            data.setdefault("level", rule_dict.get("severity") or "medium")
            rule = CorrelationRule.from_dict(data)
        except CorrelationRuleError as e:
            logger.warning(f"Skipping correlation rule {rule_dict.get('id')}: {e}")
            continue
        compiled.append(rule)
        meta[rule.id] = rule_dict
    for rule_dict, count_condition in count_rules:
        if count_condition.operator not in ("gt", "gte", "eq"):
            logger.warning(f"Skipping count rule {rule_dict.get('id')}: "
                           f"'{count_condition.operator}' can't be evaluated on a stream")
            continue
        detection = rule_dict.get("detection", {})
        try:
            timespan = parse_timespan(detection.get("timeframe") or "5m")
        except CorrelationRuleError as e:
            logger.warning(f"Skipping count rule {rule_dict.get('id')}: {e}")
            continue
        rule = CorrelationRule(
            id=str(rule_dict.get("id")), title=str(rule_dict.get("title") or ""),
            level=str(rule_dict.get("severity") or "medium"), type="event_count",
            rules=[_count_rule_name(rule_dict)], group_by=list(count_condition.group_by or []),
            timespan=timespan, operator=count_condition.operator,
            threshold=float(count_condition.threshold), tags=list(rule_dict.get("tags") or []))
        compiled.append(rule)
        meta[rule.id] = rule_dict
    # Referenced correlations first, so chains resolve within one event.
    return order_for_chaining(compiled), meta


def _rule_techniques(rule_dict: Dict[str, Any]) -> List[str]:
    from detection_replay import _techniques

    return _techniques(rule_dict) or [str(t).upper() for t in rule_dict.get('mitre_techniques') or []]


def _count_rule_name(rule_dict: Dict[str, Any]) -> str:
    return f"__count__:{rule_dict.get('id')}"


def _event_time(event: Dict[str, Any]) -> datetime:
    """The event's own timestamp (UTC), so windows follow event time; falls
    back to now for events without one."""
    from datetime import timezone

    for key in ("ts", "timestamp"):
        value = event.get(key)
        if isinstance(value, datetime):
            return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        if isinstance(value, str) and value:
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
            except ValueError:
                continue
    return datetime.now(timezone.utc)


class SigmaRuleEngine:
    """Main Sigma Rule Matching Engine with Subscription Integration"""

    def __init__(self):
        self.condition_evaluator = SigmaConditionEvaluator()
        # Process-wide streaming state for correlation and count() rules.
        self.correlation_store = get_correlation_store()
        # Tuning (exclusions, throttles): provider returns the tenant's
        # TuningSet; the throttler keeps bounded last-alert state.
        from detection_tuning import Throttler
        from tuning_cache import get_tuning

        self.throttler = Throttler()
        self.tuning_provider = get_tuning
        self.security_publisher = None  # Initialize later when needed
        # Import here to avoid circular imports
        from services.subscription_service import SubscriptionService
        self.subscription_service = SubscriptionService()

        # High-performance matcher for pre-compiled rules
        from services.high_performance_rule_matcher import get_high_performance_matcher
        self.hp_matcher = get_high_performance_matcher()
        self._compiled_customers: set = set()  # Track which customers have compiled rules

    def _get_security_publisher(self):
        """Lazy initialization of security publisher"""
        if self.security_publisher is None:
            try:
                # Import dependencies to get the publisher manager
                import sys
                import os
                api_root = os.path.dirname(os.path.abspath(__file__))
                if api_root not in sys.path:
                    sys.path.append(api_root)

                import dependencies
                if dependencies.event_publisher_manager:
                    self.security_publisher = SecurityEventPublisher(dependencies.event_publisher_manager)
                else:
                    logger.warning("Event publisher manager not available for security events")
                    return None
            except Exception as e:
                logger.error(f"Failed to initialize security publisher: {e}")
                return None
        return self.security_publisher

    async def evaluate_logs_against_rules(
        self,
        logs: List[Dict[str, Any]],
        rules: List[Dict[str, Any]],
        customer_id: str,
        logs_normalized: bool = False
    ) -> List[SigmaMatch]:
        """
        Evaluate a batch of logs against Sigma rules

        Args:
            logs: List of log entries to evaluate
            rules: List of Sigma rule dictionaries
            customer_id: Customer/tenant ID
            logs_already_normalized: If True, logs are already normalized (skip re-normalization)

        Returns:
            List of SigmaMatch objects for rules that matched
        """
        matches = []

        try:
            logger.debug(f"🔍 Evaluating {len(logs)} logs against {len(rules)} Sigma rules for customer {customer_id}")
            logger.debug(f"🔄 Logs already normalized: {logs_normalized}")

            # Debug: Log sample of what we're processing
            if logs:
                sample_log = logs[0]
                logger.debug(f"🔍 Sample log entry: {json.dumps(sample_log, default=str)}")

            if rules:
                sample_rule = rules[0]
                logger.debug(f"🔍 Sample rule: {sample_rule.get('id', 'unknown')} - {sample_rule.get('title', 'unknown')}")
                logger.debug(f"🔍 Sample rule detection: {json.dumps(sample_rule.get('detection', {}), default=str)}")

            # Handle normalized vs raw logs
            if logs_normalized:
                # Logs are already normalized - use them directly
                logger.debug(f"✅ Using already normalized logs (no re-normalization needed)")
                normalized_logs = [(log_entry, log_entry) for log_entry in logs]
            else:
                # Legacy path: normalize logs using high-performance normalizer
                logger.debug(f"🔄 Normalizing logs for rule evaluation (legacy path with fast normalizer)")
                normalized_logs = []
                for log_entry in logs:
                    normalized_log = normalize_log_fast(log_entry, customer_id)
                    normalized_logs.append((log_entry, normalized_log))

            logger.debug(f"🔄 Processing {len(normalized_logs)} logs for rule evaluation")
            if normalized_logs:
                sample_original = normalized_logs[0][0]
                sample_normalized = normalized_logs[0][1]
                logger.debug(f"🔍 Sample original: {json.dumps(sample_original, default=str)}")
                logger.debug(f"🔄 Sample normalized: {json.dumps(sample_normalized, default=str)}")

            # Separate rules: correlation rules (Sigma correlation format),
            # count() rules and per-event rules.
            count_rules, simple_rules, correlation_dicts, compiled_rules, rule_index = self._prepare_rules(rules)

            correlation_rules, correlation_meta = self._compile_correlations(correlation_dicts, count_rules)
            tuning = await self._tuning(customer_id)

            for original_log, normalized_log in normalized_logs:
                # Names of the base rules this event matched (rule `name` and
                # id), fed to the correlation engine.
                matched_names = set()
                # Alerts raised for this event, for correlations over alerts.
                raised = []

                self.condition_evaluator.begin_event(normalized_log)
                for _, rule_dict, rule in rule_index.candidates(normalized_log, self.condition_evaluator._get_field_value):
                    try:
                        # Evaluate the rule against the normalized log
                        match_result = await self._evaluate_rule_against_normalized_log(original_log, normalized_log, rule, customer_id)

                        if match_result:
                            matched_names.add(str(rule_dict.get('id')))
                            if rule_dict.get('name'):
                                matched_names.add(str(rule_dict['name']))
                            # `generate: false` base rules only feed correlations.
                            if rule_dict.get('generate') is False:
                                continue
                            if self._suppressed(tuning, customer_id, str(rule_dict.get('id')),
                                                normalized_log, {}, _event_time(normalized_log)):
                                continue
                            matches.append(match_result)
                            raised.append((str(rule_dict.get('id')), rule_dict.get('severity') or rule_dict.get('level'),
                                           _rule_techniques(rule_dict)))
                            logger.info(f"🚨 Sigma rule match: {rule.id} - {rule.title}")

                            # Publish security detection event
                            await self._publish_detection_event(match_result)

                    except Exception as e:
                        logger.error(f"Error evaluating rule {rule_dict.get('id', 'unknown')}: {e}")
                        continue

                # count() rules: the selection matched -> one event for their
                # windowed event_count correlation.
                for rule_dict, _ in count_rules:
                    selection = rule_dict.get('detection', {}).get('selection') or {}
                    if selection and self.condition_evaluator.evaluate_selection(normalized_log, selection)[0]:
                        matched_names.add(_count_rule_name(rule_dict))
                self.condition_evaluator.end_event()

                alerts = []
                if correlation_rules and matched_names:
                    alerts = await self.correlation_store.aprocess(
                        customer_id, correlation_rules, normalized_log, matched_names,
                        _event_time(normalized_log))
                pending = list(alerts)
                while pending or raised:
                    if raised:
                        rid, severity, techniques = raised.pop(0)
                        pending += await afeed_alert(self.correlation_store, customer_id, correlation_rules,
                                              normalized_log, _event_time(normalized_log), rid, severity, techniques)
                        continue
                    alert = pending.pop(0)
                    if correlation_meta.get(alert.rule.id, {}).get('generate') is False:
                        continue  # building block: feeds other correlations only
                    if self._suppressed(tuning, customer_id, alert.rule.id, normalized_log,
                                        alert.group, alert.last_seen):
                        continue
                    match = self._correlation_match(alert, correlation_meta.get(alert.rule.id, {}),
                                                    normalized_log, customer_id)
                    matches.append(match)
                    logger.info(f"🚨 Correlation match: {alert.rule.id} - {alert.rule.title} "
                                f"(group={alert.group}, value={alert.value})")
                    await self._publish_detection_event(match)
                    if not alert.rule.reads_alerts:
                        raised.append((alert.rule.id, alert.rule.level, alert.rule.techniques))

            return matches

        except Exception as e:
            logger.error(f"Error in Sigma rule evaluation: {e}")
            return []

    _PREPARED_MAX = 64

    def _prepare_rules(self, rules) -> tuple:
        """The batch's rules split (count() rules, per-event rules, correlations), the per-event ones as
        SigmaRules, and their index. Kept for the same list object: the rule cache hands every batch within its
        local TTL the same list (sigma_rule_cache.LOCAL_TTL_S), and preparing ~1,900 rules took ~50 ms a batch.
        The entry holds the list itself, so its id can't be reused while it's kept."""
        prepared = getattr(self, "_prepared", None)
        if prepared is None:
            prepared = self._prepared = {}
        hit = prepared.get(id(rules))
        if hit is not None and hit[0] is rules:
            return hit[1]
        count_rules, simple_rules, correlation_dicts = [], [], []
        for rule_dict in rules:
            if rule_dict.get('correlation'):
                correlation_dicts.append(rule_dict)
                continue
            detection = rule_dict.get('detection', {})
            count_condition = CountCondition.parse(detection.get('condition', 'selection'))
            if count_condition:
                count_rules.append((rule_dict, count_condition))
            else:
                simple_rules.append(rule_dict)
        # Each rule becomes a SigmaRule once, not once per event (~25% of a batch's CPU with ~300 rules).
        compiled_rules = []
        for rule_dict in simple_rules:
            try:
                compiled_rules.append((rule_dict, self._dict_to_sigma_rule(rule_dict)
                                       if isinstance(rule_dict, dict) else rule_dict))
            except Exception as e:
                logger.error(f"Error compiling rule {rule_dict.get('id', 'unknown')}: {e}")
        result = (count_rules, simple_rules, correlation_dicts, compiled_rules, _RuleIndex.for_batch(compiled_rules))
        if isinstance(rules, list):
            if len(prepared) >= self._PREPARED_MAX:
                prepared.clear()
            prepared[id(rules)] = (rules, result)
        return result

    async def _tuning(self, customer_id: str):
        """The tenant's tuning; never lets a tuning failure stop detection."""
        provider = getattr(self, "tuning_provider", None)
        if provider is None:
            return None
        try:
            return await provider(customer_id)
        except Exception as e:
            logger.warning(f"Tuning unavailable for {customer_id}, alerting without it: {e}")
            return None

    def _suppressed(self, tuning, customer_id: str, rule_id: str, event: Dict[str, Any],
                    group: Dict[str, Any], ts: datetime) -> bool:
        """True if an exclusion matches the alert or a throttle holds it back."""
        if not tuning:
            return False
        exclusion = tuning.exclusion_for(rule_id, event, ts)
        if exclusion:
            logger.debug(f"Alert for {rule_id} suppressed by exclusion {exclusion}")
            return True
        throttler = getattr(self, "throttler", None)
        if throttler is not None and not throttler.allow(customer_id, rule_id, tuning.throttle_for(rule_id),
                                                         event, group, ts):
            logger.debug(f"Alert for {rule_id} throttled")
            return True
        return False

    def _compile_correlations(self, correlation_dicts, count_rules):
        return compile_correlation_rules(correlation_dicts, count_rules)

    def _correlation_match(self, alert, rule_dict, log_entry, customer_id) -> SigmaMatch:
        try:
            severity = DetectionSeverity(alert.rule.level)
        except ValueError:
            severity = DetectionSeverity.MEDIUM
        techniques = list(rule_dict.get("attack_techniques") or []) or alert.rule.techniques
        return SigmaMatch(
            rule_id=alert.rule.id,
            rule_title=alert.rule.title,
            log_entry=log_entry,
            matched_fields={"_correlation": {
                "type": alert.rule.type,
                "group": alert.group,
                "value": alert.value,
                "threshold": alert.rule.threshold,
                "operator": alert.rule.operator,
                "field": alert.rule.field,
                "rules": alert.rule.rules,
                "timespan_seconds": int(alert.rule.timespan.total_seconds()),
                "first_seen": alert.first_seen.isoformat(),
                "last_seen": alert.last_seen.isoformat(),
                "events": len(alert.events),
            }},
            severity=severity,
            attack_techniques=techniques,
            kill_chain_phases=list(rule_dict.get("kill_chain_phases") or []),
            timestamp=datetime.now(),
            customer_id=customer_id,
        )

    async def _evaluate_count_rule(
        self,
        normalized_logs: List[Tuple[Dict[str, Any], Dict[str, Any]]],
        rule_dict: Dict[str, Any],
        count_condition: CountCondition,
        customer_id: str
    ) -> List[SigmaMatch]:
        """
        Evaluate a count-based Sigma rule against a batch of logs.

        This method:
        1. Finds all logs matching the selection criteria
        2. Groups them by the specified field(s) if group_by is set
        3. Checks if any group exceeds the count threshold
        4. Creates matches for groups that exceed the threshold

        Args:
            normalized_logs: List of (original_log, normalized_log) tuples
            rule_dict: The Sigma rule dictionary
            count_condition: The parsed count condition
            customer_id: Customer/tenant ID

        Returns:
            List of SigmaMatch objects for groups that exceeded the threshold
        """
        matches = []

        try:
            rule = self._dict_to_sigma_rule(rule_dict)
            detection = rule.detection
            selection = detection.get("selection", {})

            if not selection:
                return matches

            # Collect all logs that match the selection criteria
            matching_logs = []
            for original_log, normalized_log in normalized_logs:
                selection_match, matched_fields = self.condition_evaluator.evaluate_selection(normalized_log, selection)
                if selection_match:
                    matching_logs.append((original_log, normalized_log, matched_fields))

            logger.debug(f"📊 Count rule {rule.id}: {len(matching_logs)}/{len(normalized_logs)} logs match selection")

            if not matching_logs:
                return matches

            # Group logs by the group_by field(s) if specified
            if count_condition.group_by:
                # Group by specified fields
                groups: Dict[str, List[Tuple]] = {}
                for original_log, normalized_log, matched_fields in matching_logs:
                    # Build group key from group_by fields
                    key_parts = []
                    for field in count_condition.group_by:
                        field_value = self.condition_evaluator._get_field_value(normalized_log, field)
                        if field_value is None:
                            field_value = 'unknown'
                        key_parts.append(f"{field}={field_value}")
                    group_key = "|".join(key_parts)

                    if group_key not in groups:
                        groups[group_key] = []
                    groups[group_key].append((original_log, normalized_log, matched_fields))

                logger.debug(f"📊 Count rule {rule.id}: Grouped into {len(groups)} groups by {count_condition.group_by}")

                # Check each group against the threshold
                for group_key, group_logs in groups.items():
                    count = len(group_logs)
                    if count_condition.check_threshold(count):
                        # Use the last log in the group as the representative log
                        _, representative_log, matched_fields = group_logs[-1]

                        # Add count info to matched fields
                        matched_fields['_count'] = {
                            'value': count,
                            'threshold': count_condition.threshold,
                            'operator': count_condition.operator,
                            'group_by': count_condition.group_by,
                            'group_key': group_key
                        }

                        match = SigmaMatch(
                            rule_id=rule.id,
                            rule_title=rule.title,
                            log_entry=representative_log,
                            matched_fields=matched_fields,
                            severity=rule.severity,
                            attack_techniques=[tech.value for tech in rule.attack_techniques],
                            kill_chain_phases=rule.kill_chain_phases,
                            timestamp=datetime.now(),
                            customer_id=customer_id
                        )
                        matches.append(match)

                        logger.info(f"🚨 Count rule match: {rule.id} - {rule.title} (group={group_key}, count={count} > {count_condition.threshold})")

                        # Publish security detection event
                        await self._publish_detection_event(match)
            else:
                # No group_by - count all matching logs
                count = len(matching_logs)
                if count_condition.check_threshold(count):
                    # Use the last log as the representative log
                    _, representative_log, matched_fields = matching_logs[-1]

                    # Add count info to matched fields
                    matched_fields['_count'] = {
                        'value': count,
                        'threshold': count_condition.threshold,
                        'operator': count_condition.operator
                    }

                    match = SigmaMatch(
                        rule_id=rule.id,
                        rule_title=rule.title,
                        log_entry=representative_log,
                        matched_fields=matched_fields,
                        severity=rule.severity,
                        attack_techniques=[tech.value for tech in rule.attack_techniques],
                        kill_chain_phases=rule.kill_chain_phases,
                        timestamp=datetime.now(),
                        customer_id=customer_id
                    )
                    matches.append(match)

                    logger.info(f"🚨 Count rule match: {rule.id} - {rule.title} (total count={count} > {count_condition.threshold})")

                    # Publish security detection event
                    await self._publish_detection_event(match)
                else:
                    logger.debug(f"📊 Count rule {rule.id}: count={count} does not exceed threshold={count_condition.threshold}")

            return matches

        except Exception as e:
            logger.error(f"Error in count rule evaluation for {rule_dict.get('id', 'unknown')}: {e}")
            return []

    async def _evaluate_rule_against_normalized_log(
        self,
        original_log: Dict[str, Any],
        normalized_log: Dict[str, Any],
        rule: SigmaRule,
        customer_id: str
    ) -> Optional[SigmaMatch]:
        """
        Evaluate a single Sigma rule against a pre-normalized log entry

        Args:
            original_log: The original log entry
            normalized_log: The normalized log entry
            rule: The Sigma rule to evaluate
            customer_id: Customer/tenant ID

        Returns:
            SigmaMatch if the rule matches, None otherwise
        """
        try:
            detection = rule.detection

            # Removed logsource matching - SIGMA rules should be generic across environments
            # Real filtering happens at selection level (event_type, status_code, etc.)

            # ENH-015: evaluate EVERY selection block the rule defines, not just
            # `selection` and `filter`. A rule may define selection1/selection2/
            # filter_a/... and combine them arbitrarily in its condition, and
            # `1 of them` / `all of them` need the full set to resolve against.
            #
            # `condition` is the only reserved key in a Sigma detection block;
            # everything else is a named selection.
            selection_blocks = {
                name: block
                for name, block in detection.items()
                if name != "condition" and isinstance(block, (dict, list))
            }

            if not selection_blocks:
                logger.warning(f"Rule {rule.id} has no selection criteria")
                return None

            # Selections are evaluated as the condition needs them (`a and b` skips b when a fails); on a
            # match, every selection is evaluated for the evidence, as before.
            from sigma_condition import SigmaConditionError, evaluate_condition_lazy

            results: Dict[str, bool] = {}

            def resolve(name: str) -> bool:
                if name not in results:
                    results[name] = self.condition_evaluator.evaluate_selection(normalized_log, selection_blocks[name])[0]
                return results[name]

            condition = detection.get("condition", "selection")
            try:
                if not evaluate_condition_lazy(condition, list(selection_blocks), resolve):
                    return None
            except SigmaConditionError as exc:
                logger.error(f"Cannot evaluate condition for rule {rule.id}: {exc}. Rule skipped (no detection emitted).")
                return None

            matched_fields: Dict[str, Any] = {}
            for name, block in selection_blocks.items():
                block_match, block_fields = self.condition_evaluator.evaluate_selection(normalized_log, block)
                if block_match:
                    # Record which fields matched, namespaced by selection so a
                    # multi-selection rule produces attributable evidence.
                    for field_name, detail in block_fields.items():
                        matched_fields[f"{name}.{field_name}"] = detail

            # Create match result using normalized log (contains all the rich field data)
            match = SigmaMatch(
                rule_id=rule.id,
                rule_title=rule.title,
                log_entry=normalized_log,  # Use normalized_log which has all the fields (src_ip, user, host, etc.)
                matched_fields=matched_fields,
                severity=rule.severity,
                attack_techniques=[tech.value for tech in rule.attack_techniques],
                kill_chain_phases=rule.kill_chain_phases,
                timestamp=datetime.now(),
                customer_id=customer_id
            )

            return match

        except Exception as e:
            logger.error(f"Error evaluating rule {rule.id} against log: {e}")
            return None


    def _evaluate_condition_logic(
        self,
        condition: str,
        selection_results: Dict[str, bool],
        rule_id: str = "unknown",
    ) -> bool:
        """
        Evaluate a Sigma condition against pre-computed selection results.

        ENH-015: this previously implemented almost none of the Sigma grammar.
        `"and not filter"` returned `selection_match` while IGNORING the filter,
        so rules fired on exactly the traffic they were written to exclude; and
        every other condition -- `selection1 or selection2`, `1 of them`,
        `all of them`, any negation -- fell through to `return selection_match`.
        Detections were therefore wrong in both directions.

        Parsing now happens in `sigma_condition.py` against the real grammar.

        Args:
            condition: the rule's condition string.
            selection_results: {selection_name: matched} for every selection
                block the rule defines.
            rule_id: for diagnostics.

        Returns:
            bool: whether the condition is satisfied. An unparseable condition
            returns False -- a rule we cannot understand must never be treated
            as matching, because that would fabricate detections.
        """
        from sigma_condition import SigmaConditionError, evaluate_condition

        try:
            return evaluate_condition(condition, selection_results)
        except SigmaConditionError as exc:
            # Do not fire on a rule we cannot parse. Logged at error level so
            # broken rule content is visible rather than silently inert.
            logger.error(
                f"Cannot evaluate condition for rule {rule_id}: {exc}. "
                "Rule skipped (no detection emitted)."
            )
            return False

    def _dict_to_sigma_rule(self, rule_dict: Dict[str, Any]) -> SigmaRule:
        """
        Convert a rule dictionary to a SigmaRule object

        Args:
            rule_dict: Rule dictionary from database/cache

        Returns:
            SigmaRule object
        """
        # This is a simplified conversion - in a real implementation,
        # you'd want more robust parsing and validation
        from security_analytics import AttackTechnique

        # Parse attack techniques
        attack_techniques = []
        for tech_str in rule_dict.get("attack_techniques", []):
            try:
                if isinstance(tech_str, str) and hasattr(AttackTechnique, tech_str):
                    attack_techniques.append(getattr(AttackTechnique, tech_str))
            except Exception:
                pass

        return SigmaRule(
            id=rule_dict.get("id", "unknown"),
            title=rule_dict.get("title", "Unknown Rule"),
            description=rule_dict.get("description", ""),
            severity=DetectionSeverity(rule_dict.get("severity", "medium")),
            attack_techniques=attack_techniques,
            kill_chain_phases=rule_dict.get("kill_chain_phases", []),
            tags=rule_dict.get("tags", []),
            logsource=rule_dict.get("logsource", {}),
            detection=rule_dict.get("detection", {})
        )

    async def _publish_detection_event(self, match: SigmaMatch) -> None:
        """
        Publish a security detection event when a rule matches

        Args:
            match: The SigmaMatch containing detection details
        """
        logger.info(f"SIGMA MATCH IS {match}")
        # Detection lifecycle (enterprise plan 3.2): a staged rule's matches
        # are counted, not raised; draft, testing and disabled rules raise
        # nothing. A rule with no lifecycle is enabled.
        try:
            import rule_lifecycle

            verdict = await asyncio.to_thread(rule_lifecycle.decision, match.customer_id, match.rule_id)
            if verdict != "publish":
                if verdict == "staged":
                    await asyncio.to_thread(rule_lifecycle.count_staged, match.customer_id, match.rule_id,
                                            match.timestamp if isinstance(match.timestamp, datetime) else None)
                return
        except Exception as e:  # never lose an alert to the lifecycle
            logger.warning(f"rule lifecycle check failed for {match.rule_id}: {e}")
        try:
            # Create security detection
            detection = SecurityDetection(
                id=str(uuid.uuid4()),
                rule_id=match.rule_id,
                customer_id=match.customer_id,
                severity=match.severity,
                title=f"Security Detection: {match.rule_title}",
                description=f"Sigma rule {match.rule_id} triggered by log activity",
                attack_techniques=match.attack_techniques,
                kill_chain_phases=match.kill_chain_phases,
                artifact_data=match.log_entry,
                matched_fields=match.matched_fields,
                timestamp=match.timestamp,
                status="open"
            )

            # Publish the security detection triggered event
            security_publisher = self._get_security_publisher()
            if security_publisher:
                await security_publisher.publish_security_detection_triggered(
                    customer_id=match.customer_id,
                    detection_data=detection.to_dict()
                )
            else:
                logger.warning(f"Security publisher not available - skipping event publication for match {match.rule_id}")

            logger.info(f"🚨 Published security detection event for rule {match.rule_id}")

        except Exception as e:
            logger.error(f"Error publishing detection event: {e}")

    async def _get_cached_tenant_rules(self, customer_id: str) -> List[Dict[str, Any]]:
        """
        Get tenant's sigma rules from Redis cache using existing infrastructure

        Args:
            customer_id: Tenant ID

        Returns:
            List of cached sigma rules for the tenant
        """
        try:
            # Import here to avoid circular imports
            from dependencies import get_sigma_rule_cache

            sigma_cache = get_sigma_rule_cache()
            if not sigma_cache:
                logger.warning(f"Sigma rule cache not available for tenant {customer_id}")
                return []

            # Get tenant's rules from cache (includes both tenant-specific and default rules)
            # The cache filtering by subscription is handled during cache save
            cached_rules = await sigma_cache.get_customer_rules(customer_id, include_defaults=True)

            logger.debug(f"Retrieved {len(cached_rules)} cached sigma rules for tenant {customer_id}")
            return cached_rules

        except Exception as e:
            logger.error(f"Error getting cached rules for tenant {customer_id}: {e}")
            return []

    async def evaluate_logs_for_tenant_with_subscription(
        self,
        logs: List[Dict[str, Any]],
        customer_id: str
    ) -> List[SigmaMatch]:
        """
        NEW: Subscription-aware log evaluation using existing Redis cache infrastructure

        Args:
            logs: List of log entries to evaluate
            customer_id: Customer/tenant ID

        Returns:
            List of SigmaMatch objects for rules that matched
        """
        try:
            # Check if tenant has security analytics access using subscription service
            subscription = await self.subscription_service.get_tenant_subscription(customer_id)
            if not subscription:
                logger.debug(f"No subscription found for tenant {customer_id}")
                return []

            # Check if subscription includes security features
            # Security features: ["*"] (all features) or ["security.*"] (security features)
            features = subscription.get("subscribed_features", "")
            has_security_access = (
                features == "['*']" or  # All features
                "security.*" in features or  # Security features
                "security" in features  # Legacy security access
            )

            if not has_security_access:
                logger.debug(f"No security features in subscription for tenant {customer_id}: {features}")
                return []

            # Get tenant's rules from existing Redis cache
            # Cache key: security:sigma:rules:{customer_id}
            tenant_rules = await self._get_cached_tenant_rules(customer_id)
            if not tenant_rules:
                logger.debug(f"No cached sigma rules found for tenant {customer_id}")
                return []

            # Use high-performance matcher with pre-compiled rules
            return await self._evaluate_logs_fast(logs, tenant_rules, customer_id)

        except Exception as e:
            logger.error(f"Error in subscription-aware sigma evaluation for {customer_id}: {e}")
            return []

    async def _evaluate_logs_fast(
        self,
        logs: List[Dict[str, Any]],
        rules: List[Dict[str, Any]],
        customer_id: str
    ) -> List[SigmaMatch]:
        """
        HIGH-PERFORMANCE: Evaluate logs using pre-compiled rules.

        Optimizations:
        1. Rules compiled once per customer (not per-log)
        2. Pre-compiled regex patterns
        3. Field-based rule filtering (skip inapplicable rules)
        4. Pre-computed lowercase strings

        Expected: 10-50x faster than standard evaluation
        """
        matches = []
        start_time = time.time()

        try:
            # Compile rules for this customer if not already done
            if customer_id not in self._compiled_customers:
                compile_start = time.time()
                self.hp_matcher.compile_rules(rules, customer_id)
                self._compiled_customers.add(customer_id)
                compile_time_ms = (time.time() - compile_start) * 1000
                logger.info(f"⚡ Compiled {len(rules)} rules for customer {customer_id} in {compile_time_ms:.2f}ms")

            # Separate count rules (need batch processing) from simple rules
            count_rules = self.hp_matcher.get_count_rules(customer_id)
            has_count_rules = len(count_rules) > 0

            # FAST PATH: Evaluate simple rules using pre-compiled matcher
            for log in logs:
                log_matches = self.hp_matcher.match_log(log, customer_id)

                for compiled_rule, matched_fields in log_matches:
                    # Create SigmaMatch from compiled rule
                    match = SigmaMatch(
                        rule_id=compiled_rule.rule_id,
                        rule_title=compiled_rule.title,
                        log_entry=log,
                        matched_fields=matched_fields,
                        severity=DetectionSeverity(compiled_rule.severity),
                        attack_techniques=compiled_rule.attack_techniques,
                        kill_chain_phases=compiled_rule.kill_chain_phases,
                        timestamp=datetime.now(),
                        customer_id=customer_id
                    )
                    matches.append(match)

                    logger.info(f"🚨 FAST Sigma match: {compiled_rule.rule_id} - {compiled_rule.title}")

                    # Publish security detection event
                    await self._publish_detection_event(match)

            # BATCH PATH: Evaluate count-based rules if any
            if has_count_rules:
                for compiled_rule in count_rules:
                    count_matches = await self._evaluate_count_rule_fast(
                        logs, compiled_rule, customer_id
                    )
                    matches.extend(count_matches)

            # Log performance stats
            eval_time_ms = (time.time() - start_time) * 1000
            matcher_stats = self.hp_matcher.get_stats()

            logger.info(
                f"⚡ FAST evaluation completed: {len(logs)} logs, {len(matches)} matches "
                f"in {eval_time_ms:.2f}ms ({eval_time_ms/len(logs):.3f}ms/log) | "
                f"Rules skipped by field filter: {matcher_stats.get('rules_skipped_by_field_filter', 0)}"
            )

            return matches

        except Exception as e:
            logger.error(f"Error in fast sigma evaluation for {customer_id}: {e}")
            # Fallback to standard evaluation
            logger.warning(f"Falling back to standard evaluation for {customer_id}")
            return await self.evaluate_logs_against_rules(logs, rules, customer_id, logs_normalized=True)

    async def _evaluate_count_rule_fast(
        self,
        logs: List[Dict[str, Any]],
        compiled_rule,
        customer_id: str
    ) -> List[SigmaMatch]:
        """Evaluate a count-based rule using pre-compiled conditions."""
        matches = []

        try:
            # Get selection from compiled rule
            selection = compiled_rule.selections.get('selection')
            if not selection:
                return matches

            # Find logs matching the selection
            matching_logs = []
            for log in logs:
                # Check if log has required fields
                log_fields = self.hp_matcher.available_fields(log)
                if not selection.required_fields.issubset(log_fields):
                    continue

                # Evaluate selection conditions
                all_match = True
                matched_fields = {}

                for condition in selection.conditions:
                    log_value = self.hp_matcher._get_field_value(log, condition.field_name)
                    if not self.hp_matcher._match_condition(log_value, condition):
                        all_match = False
                        break
                    matched_fields[condition.field_name] = log_value

                if all_match:
                    matching_logs.append((log, matched_fields))

            if not matching_logs:
                return matches

            # Apply count logic
            threshold = compiled_rule.count_threshold or 0
            operator = compiled_rule.count_operator or 'gt'
            group_by = compiled_rule.count_group_by

            if group_by:
                # Group by specified fields
                from collections import defaultdict
                groups: Dict[str, List] = defaultdict(list)

                for log, matched_fields in matching_logs:
                    key_parts = [
                        f"{f}={self.hp_matcher._get_field_value(log, f) or 'unknown'}"
                        for f in group_by
                    ]
                    group_key = "|".join(key_parts)
                    groups[group_key].append((log, matched_fields))

                # Check each group
                for group_key, group_logs in groups.items():
                    count = len(group_logs)
                    if self._check_count_threshold(count, threshold, operator):
                        log, matched_fields = group_logs[-1]
                        matched_fields['_count'] = {
                            'value': count,
                            'threshold': threshold,
                            'operator': operator,
                            'group_key': group_key
                        }

                        match = SigmaMatch(
                            rule_id=compiled_rule.rule_id,
                            rule_title=compiled_rule.title,
                            log_entry=log,
                            matched_fields=matched_fields,
                            severity=DetectionSeverity(compiled_rule.severity),
                            attack_techniques=compiled_rule.attack_techniques,
                            kill_chain_phases=compiled_rule.kill_chain_phases,
                            timestamp=datetime.now(),
                            customer_id=customer_id
                        )
                        matches.append(match)
                        await self._publish_detection_event(match)

                        logger.info(f"🚨 Count rule match: {compiled_rule.rule_id} (group={group_key}, count={count})")
            else:
                # No group by - count all
                count = len(matching_logs)
                if self._check_count_threshold(count, threshold, operator):
                    log, matched_fields = matching_logs[-1]
                    matched_fields['_count'] = {
                        'value': count,
                        'threshold': threshold,
                        'operator': operator
                    }

                    match = SigmaMatch(
                        rule_id=compiled_rule.rule_id,
                        rule_title=compiled_rule.title,
                        log_entry=log,
                        matched_fields=matched_fields,
                        severity=DetectionSeverity(compiled_rule.severity),
                        attack_techniques=compiled_rule.attack_techniques,
                        kill_chain_phases=compiled_rule.kill_chain_phases,
                        timestamp=datetime.now(),
                        customer_id=customer_id
                    )
                    matches.append(match)
                    await self._publish_detection_event(match)

                    logger.info(f"🚨 Count rule match: {compiled_rule.rule_id} (count={count})")

            return matches

        except Exception as e:
            logger.error(f"Error evaluating count rule {compiled_rule.rule_id}: {e}")
            return []

    def _check_count_threshold(self, count: int, threshold: int, operator: str) -> bool:
        """Check if count meets threshold condition."""
        if operator == 'gt':
            return count > threshold
        elif operator == 'gte':
            return count >= threshold
        elif operator == 'lt':
            return count < threshold
        elif operator == 'lte':
            return count <= threshold
        elif operator == 'eq':
            return count == threshold
        return False

    def invalidate_compiled_rules(self, customer_id: str):
        """Invalidate compiled rules for a customer (call on rule cache update)."""
        if customer_id in self._compiled_customers:
            self.hp_matcher.clear_customer_rules(customer_id)
            self._compiled_customers.discard(customer_id)
            logger.info(f"Invalidated compiled rules for customer {customer_id}")


# Singleton instance for use across the application.
#
# ENH-004/ENH-010: constructing this at import time built a SubscriptionService
# -> SubscriptionDAO -> DatabaseLayer chain, opening a ClickHouse connection
# during `import sigma_engine`. That made the detection engine untestable
# without live infrastructure. It is now built on first use.
#
# Every consumer already imports this lazily inside a function
# (sigma_rule_cache.py:358/382, security_handler.py:182), so the PEP 562 module
# __getattr__ below keeps the `from sigma_engine import sigma_engine` spelling
# working unchanged.
_sigma_engine_instance: Optional["SigmaRuleEngine"] = None


def get_sigma_engine() -> "SigmaRuleEngine":
    """Get the shared SigmaRuleEngine, constructing it on first use."""
    global _sigma_engine_instance
    if _sigma_engine_instance is None:
        _sigma_engine_instance = SigmaRuleEngine()
    return _sigma_engine_instance


def __getattr__(name: str):
    """Preserve `from sigma_engine import sigma_engine` without connecting at import."""
    if name == "sigma_engine":
        return get_sigma_engine()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
