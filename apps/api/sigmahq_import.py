"""
Vetted SigmaHQ import (enterprise plan 3.1, docs/sigmahq.md).

Turns SigmaHQ rules into rules of the source packs (packages/packs/<pack>/
rules/sigmahq-*.yml) for the sources a pack parses. A rule is imported only if
every check passes; everything else is counted, by reason, in the report:

1. **Vetted upstream**: status `stable` or `test` (not experimental, deprecated
   or unsupported), level medium or above, an ATT&CK technique tag.
2. **Translatable**: every field the rule names is one the pack keeps (the
   source's own field names under attrs: `attrs.win.Image`, `attrs.ct.eventName`
   ...), every modifier is one the engine evaluates as Sigma means it, the
   condition is plain Sigma. Wildcards and escapes become regexes, `windash` and
   `base64offset` are expanded, as pySigma does. A Sigma `null` (field absent),
   keyword lists, value lists of maps and aggregations are not supported.
3. **End to end**: a raw record in the source's own format (a Winlogbeat Sysmon
   record, a CloudTrail record ...) is built from the rule's detection, run
   through the pack's pipeline, and the rule must fire on the result. The raw
   record and the parsed event become the rule's true-positive fixtures (pack
   CI replays the raw record, so a pipeline change that drops a field the rule
   needs fails CI). The true negative is one of the pack's own sample events.
4. **Backtest**: the rule is run over every pack's parsed sample events (each
   source's ordinary and attack activity) and the benign corpus;
   a rule that fires on another source's events, or on more than
   NOISY_SHARE of its own source's sample events, is rejected as noisy.

Each imported rule adds a selection scoping it to its source (service and,
for Windows, the Sysmon event id or the channel), so `1 of them` and
`not filter` keep their meaning only over that source's events.

    python sigmahq_import.py /path/to/sigma-checkout [--write] [--report docs/sigmahq-report.md]
"""

from __future__ import annotations

import base64
import copy
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import combinations
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import yaml

REPO = Path(__file__).resolve().parents[2]
PACKS_DIR = REPO / "packages" / "packs"
LEVELS = ("medium", "high", "critical")
STATUSES = ("stable", "test")
NOISY_SHARE = 0.25
SOURCE_BLOCK = "lf_source"
_TECHNIQUE = re.compile(r"^attack\.t\d{4}(\.\d{3})?$", re.IGNORECASE)
MODIFIERS = {"contains", "startswith", "endswith", "all", "re", "cidr", "gt", "gte", "lt", "lte", "windash",
             "base64offset"}
WINDASH = ("-", "/", "–", "—", "―")


# -- sources ------------------------------------------------------------------------------

@dataclass
class Profile:
    """A SigmaHQ logsource and the pack that parses that source."""
    key: Tuple[Optional[str], Optional[str], Optional[str]]  # (product, category, service)
    pack: str
    pipeline: str
    service: str                                   # what the shipper sends (routing)
    build: str                                     # raw record shape: winlogbeat, nxlog, json, kv
    prefix: str = ""                               # Sigma field -> prefix + field (raw names kept)
    fields: Dict[str, Tuple[str, str]] = field(default_factory=dict)  # explicit: Sigma -> (raw path, parsed path)
    scope: Dict[str, Any] = field(default_factory=dict)  # the source selection added to every rule
    event_id: Any = None                           # Windows event id(s) of this category
    channel: str = ""
    arrays: Tuple[str, ...] = ()                   # raw paths that are lists in real records (unsupported)

    @property
    def name(self) -> str:
        return "/".join(p for p in self.key if p)

    def parsed_path(self, sigma_field: str) -> Optional[str]:
        if sigma_field in self.fields:
            return self.fields[sigma_field][1]
        if self.prefix and _PLAIN_FIELD.match(sigma_field):
            return self.prefix + sigma_field
        return None

    def raw_path(self, sigma_field: str) -> str:
        return self.fields[sigma_field][0] if sigma_field in self.fields else sigma_field


_PLAIN_FIELD = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)*$")

SYSMON = "Microsoft-Windows-Sysmon/Operational"
POWERSHELL = "Microsoft-Windows-PowerShell/Operational"
_SYSMON_CATEGORIES = {
    "process_creation": 1, "file_change": 2, "network_connection": 3, "process_termination": 5,
    "driver_load": 6, "image_load": 7, "create_remote_thread": 8, "raw_access_thread": 9,
    "process_access": 10, "file_event": 11, "registry_add": 12, "registry_delete": 12, "registry_set": 13,
    "registry_rename": 14, "registry_event": [12, 13, 14], "create_stream_hash": 15, "pipe_created": [17, 18],
    "wmi_event": [19, 20, 21], "dns_query": 22, "file_delete": [23, 26], "process_tampering": 25,
    "file_block_executable": 27, "file_block_shredding": 28,
}
_WINDOWS_NAMES = {"EventID": ("EventID", "attrs.event_id"), "Provider_Name": ("SourceName", "attrs.win.SourceName"),
                  "Channel": ("Channel", "attrs.channel")}


def profiles() -> List[Profile]:
    out = [Profile(("windows", category, None), "windows", "windows-eventlog", "winlogbeat", "winlogbeat",
                   prefix="attrs.win.", fields=dict(_WINDOWS_NAMES), event_id=eid, channel=SYSMON,
                   scope={"service": "windows", "attrs.sysmon": "yes", "attrs.event_id": eid})
           for category, eid in _SYSMON_CATEGORIES.items()]
    for service, channel in (("security", "Security"), ("system", "System")):
        out.append(Profile(("windows", None, service), "windows", "windows-eventlog", "windows", "nxlog",
                           prefix="attrs.win.", fields=dict(_WINDOWS_NAMES), channel=channel,
                           scope={"service": "windows", "attrs.channel": channel}))
    # PowerShell script-block logging (event 4104): ScriptBlockText, Path ...
    out.append(Profile(("windows", "ps_script", None), "windows", "windows-eventlog", "windows", "nxlog",
                       prefix="attrs.win.", fields=dict(_WINDOWS_NAMES), channel=POWERSHELL, event_id=4104,
                       scope={"service": "windows", "attrs.channel": POWERSHELL}))
    out += [
        Profile(("aws", None, "cloudtrail"), "aws", "aws-cloudtrail", "cloudtrail", "json", prefix="attrs.ct.",
                scope={"service": "cloudtrail"}, arrays=("resources",)),
        Profile(("azure", None, "activitylogs"), "azure", "azure-activity", "azure_activity", "json",
                prefix="attrs.az.", scope={"service": "azure_activity"}),
        Profile(("okta", None, "okta"), "identity", "identity-okta", "okta", "json", prefix="attrs.okta.",
                scope={"service": "okta"}, arrays=("target",)),
        Profile(("github", None, "audit"), "github", "github-audit", "github", "json", prefix="attrs.gh.",
                scope={"service": "github"}),
        Profile(("gcp", None, "gcp.audit"), "gcp", "gcp-audit", "gcp_audit", "json",
                fields={"gcp.audit.method_name": ("protoPayload.methodName", "attrs.gcp.protoPayload.methodName")},
                scope={"service": "gcp_audit"}, arrays=("protoPayload.authorizationInfo",)),
        Profile(("kubernetes", "application", "audit"), "kubernetes", "kubernetes-audit", "k8s-audit", "json",
                fields={"verb": ("verb", "attrs.verb"),
                        "objectRef.resource": ("objectRef.resource", "attrs.resource"),
                        "objectRef.subresource": ("objectRef.subresource", "attrs.subresource"),
                        "objectRef.namespace": ("objectRef.namespace", "attrs.namespace"),
                        "objectRef.name": ("objectRef.name", "attrs.object_name"),
                        "apiGroup": ("objectRef.apiGroup", "attrs.api_group"),
                        "objectRef.apiGroup": ("objectRef.apiGroup", "attrs.api_group"),
                        "userAgent": ("userAgent", "attrs.user_agent"),
                        "requestURI": ("requestURI", "attrs.request_uri")},
                scope={"service": "k8s-audit"}),
        Profile(("linux", None, "auditd"), "linux", "linux-auditd", "auditd", "kv", prefix="attrs.audit.",
                scope={"service": "auditd"}),
        # Proxy rules (category proxy, W3C-style field names) on Zscaler NSS web logs. ZIA's url has no
        # scheme, so a rule that needs one fails the gate rather than matching wrongly.
        Profile((None, "proxy", None), "zscaler", "zscaler-nss-web", "zscaler", "json",
                fields={"c-uri": ("event.url", "attrs.url"), "c-useragent": ("event.useragent", "attrs.user_agent"),
                        "cs-host": ("event.hostname", "attrs.url_host"), "r-dns": ("event.hostname", "attrs.url_host"),
                        "cs-method": ("event.requestmethod", "attrs.method"),
                        "cs-referrer": ("event.refererURL", "attrs.referer"),
                        "sc-status": ("event.status", "attrs.status_code"), "c-ip": ("event.ClientIP", "src_ip")},
                scope={"service": "zscaler"}),
        # Web server rules (category webserver) on nginx / Apache access logs: the request URI holds the
        # path and the query, so stem and query rules both read it.
        Profile((None, "webserver", None), "web", "web-access", "nginx", "combined",
                fields={"cs-uri-query": ("uri", "attrs.uri"), "cs-uri-stem": ("uri", "attrs.uri"),
                        "cs-uri": ("uri", "attrs.uri"), "cs-method": ("method", "attrs.method"),
                        "sc-status": ("status", "status"), "c-useragent": ("user_agent", "attrs.user_agent"),
                        "c-ip": ("ip", "src_ip")},
                scope={"service": "nginx"}),
    ]
    return out


def gcp_data_field(name: str) -> Optional[Tuple[str, str]]:
    """SigmaHQ's GCP rules name protoPayload fields as data.protoPayload.X."""
    if name.startswith("data.") and _PLAIN_FIELD.match(name):
        raw = name[len("data."):]
        return raw, "attrs.gcp." + raw
    return None


# -- Sigma values --------------------------------------------------------------------------

class Unsupported(ValueError):
    """The rule can't be imported faithfully; the message is the reason (counted in the report)."""


def _glob_parts(value: str) -> Tuple[str, bool]:
    """(regex body, has wildcards) for a Sigma string: * and ? are wildcards, \\ escapes *, ? and \\."""
    out, wild, i = [], False, 0
    while i < len(value):
        c = value[i]
        if c == "\\" and i + 1 < len(value) and value[i + 1] in "*?\\":
            out.append(re.escape(value[i + 1]))
            i += 2
            continue
        if c == "*":
            out.append(".*")
            wild = True
        elif c == "?":
            out.append(".")
            wild = True
        else:
            out.append(re.escape(c))
        i += 1
    return "".join(out), wild


def _unescape(value: str) -> str:
    return re.sub(r"\\([*?\\])", r"\1", value)


def _windash(value: str) -> List[str]:
    """pySigma's windash: a - or / at the start or after a space, in every dash form."""
    spots = [m.start() for m in re.finditer(r"(?:(?<=^)|(?<=\s))[-/]", value)]
    if not spots:
        return [value]
    out = [value]
    for spot in spots:
        out = [v[:spot] + d + v[spot + 1:] for v in out for d in WINDASH]
    return list(dict.fromkeys(out))


def _base64offset(value: str) -> List[str]:
    raw = value.encode()
    start, end = (0, 2, 3), (None, -3, -2)
    out = []
    for i in range(3):
        encoded = base64.b64encode(b" " * i + raw).decode()
        trim = (0, 3, 2)[(len(raw) + i) % 3]
        out.append(encoded[start[i]:len(encoded) - trim if trim else None])
    return out


def _upper_escapes(pattern: str) -> bool:
    """The engine lowercases patterns: \\S, \\W, \\D, \\B ... would change meaning."""
    return bool(re.search(r"\\[A-Z]", pattern))


def translate_key(profile: Profile, key: str, value: Any) -> Tuple[str, Any, Any]:
    """(engine key, engine value, synthesis value) for one Sigma `field|modifiers: value`."""
    sigma_field, *mods = key.split("|")
    parsed = profile.parsed_path(sigma_field)
    if parsed is None and profile.pack == "gcp" and gcp_data_field(sigma_field):
        parsed = gcp_data_field(sigma_field)[1]
    if parsed is None:
        raise Unsupported(f"field {sigma_field or '(keyword)'} not kept by the {profile.pack} pack")
    raw = profile.raw_path(sigma_field)
    if any(raw == a or raw.startswith(a + ".") for a in profile.arrays):
        raise Unsupported(f"field {sigma_field} is inside a list")
    unknown = [m for m in mods if m not in MODIFIERS]
    if unknown:
        raise Unsupported(f"modifier {unknown[0]}")
    values = value if isinstance(value, list) else [value]
    if not values or any(v is None for v in values):
        raise Unsupported("null value (field absent)")
    if any(isinstance(v, (dict, list)) for v in values):
        raise Unsupported("structured value")
    require_all = "all" in mods
    mods = [m for m in mods if m != "all"]
    expanded: List[Any] = values
    if "windash" in mods:
        mods.remove("windash")
        expanded = [w for v in values for w in _windash(str(v))]
    if "base64offset" in mods:
        mods.remove("base64offset")
        if mods != ["contains"]:
            raise Unsupported("base64offset without contains")
        if require_all:
            raise Unsupported("base64offset with all")
        expanded = [b for v in values for b in _base64offset(str(v))]
    if len(mods) > 1:
        raise Unsupported("modifier chain " + "|".join(mods))
    op = mods[0] if mods else "eq"
    synth = [_unescape(str(v)).replace("*", "").replace("?", "a") if isinstance(v, str) else v for v in values]
    if op == "re":
        if any(_upper_escapes(str(v)) for v in expanded):
            raise Unsupported("regex with an upper-case escape")
        for v in expanded:
            try:
                re.compile(str(v))
            except re.error:
                raise Unsupported("invalid regex")
        out_key = parsed + "|regex"
        out_values: List[Any] = [str(v) for v in expanded]
        synth = None  # a regex can't be synthesised reliably; the raw record must come from other fields
    elif op in ("cidr", "gt", "gte", "lt", "lte"):
        out_key, out_values = f"{parsed}|{op}", expanded
    else:
        strings = [v for v in expanded if isinstance(v, str)]
        globbed = [_glob_parts(v) for v in strings]
        if any(wild for _, wild in globbed):
            anchors = {"eq": ("^", "$"), "contains": ("", ""), "startswith": ("^", ""), "endswith": ("", "$")}[op]
            out_key = parsed + "|regex"
            out_values = [anchors[0] + (_glob_parts(v)[0] if isinstance(v, str) else re.escape(str(v))) + anchors[1]
                          for v in expanded]
        else:
            out_key = parsed if op == "eq" else f"{parsed}|{op}"
            out_values = [_unescape(v) if isinstance(v, str) else v for v in expanded]
            if op == "eq" and any(isinstance(v, str) and re.match(r"^\s*(>=|<=|>|<)", v) for v in out_values):
                raise Unsupported("value the engine would read as a comparison")
    if require_all:
        out_key += "|all"
    out_value: Any = out_values if len(out_values) > 1 or isinstance(value, list) else out_values[0]
    synth_value = None if synth is None else (synth if isinstance(value, list) else synth[0])
    synth_key = sigma_field + ("" if op in ("eq", "re") else f"|{op}") + ("|all" if require_all else "")
    return out_key, out_value, (synth_key, synth_value)


def translate(profile: Profile, rule: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """(engine detection with the source selection, synthesis plan).

    A selection that is a list of maps (an OR of maps) becomes sub-selections name__0, name__1 ...;
    quantifiers (`1 of selection_*`, `all of them`) are expanded over the rule's own selections first, so
    neither the sub-selections nor the source selection change what they count."""
    detection = rule.get("detection")
    if not isinstance(detection, dict):
        raise Unsupported("no detection")
    condition = detection.get("condition")
    if isinstance(condition, list):
        if len(condition) != 1:
            raise Unsupported("several conditions")
        condition = condition[0]
    if not isinstance(condition, str) or "|" in condition:
        raise Unsupported("aggregation condition")
    if "timeframe" in detection:
        raise Unsupported("timeframe")
    engine: Dict[str, Any] = {}
    alternatives: Dict[str, List[Dict[str, Any]]] = {}  # selection -> its maps in Sigma names (for synthesis)
    subs: Dict[str, List[str]] = {}
    for name, block in detection.items():
        if name in ("condition", "timeframe"):
            continue
        maps = block if isinstance(block, list) else [block]
        if not maps or any(not isinstance(m, dict) or not m for m in maps):
            raise Unsupported("keyword list" if isinstance(block, list) else "empty selection")
        if len(maps) > 20:
            raise Unsupported("list of more than 20 maps")
        names = [name] if len(maps) == 1 else [f"{name}__{i}" for i in range(len(maps))]
        subs[name], alternatives[name] = names, []
        for sub, m in zip(names, maps):
            engine[sub], synth_map = {}, {}
            for key, value in m.items():
                out_key, out_value, (s_key, s_value) = translate_key(profile, str(key), value)
                if out_key in engine[sub]:
                    raise Unsupported("two keys on one field")
                engine[sub][out_key] = out_value
                if s_value is not None:
                    synth_map[s_key] = s_value
            alternatives[name].append(synth_map)
    expanded = _expand_quantifiers(condition, list(subs))
    for name, names in subs.items():
        if len(names) > 1:
            expanded = re.sub(rf"(?<![\w*]){re.escape(name)}(?![\w*])", "(" + " or ".join(names) + ")", expanded)
    from sigma_condition import SigmaConditionError, parse_condition

    try:
        parse_condition(expanded)
    except SigmaConditionError as e:
        raise Unsupported(f"condition: {e}")
    engine[SOURCE_BLOCK] = dict(profile.scope)
    engine["condition"] = f"{SOURCE_BLOCK} and ({expanded})"
    return engine, {"alternatives": alternatives, "condition": condition}


def _expand_quantifiers(condition: str, names: Sequence[str]) -> str:
    """`1 of x*`, `all of them` ... as explicit or/and over the rule's own selections."""
    import fnmatch

    def repl(m: re.Match) -> str:
        target = m.group(2)
        chosen = list(names) if target == "them" else [n for n in names if fnmatch.fnmatchcase(n, target)]
        if not chosen:
            raise Unsupported(f"condition: no selection matches {target}")
        joiner = " and " if m.group(1) == "all" else " or "
        return "(" + joiner.join(chosen) + ")"

    return re.sub(r"\b(1|any|all)\s+of\s+([A-Za-z0-9_*]+)", repl, condition)


# -- raw records -------------------------------------------------------------------------------

def _set_path(doc: Dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    cur = doc
    for p in parts[:-1]:
        if not isinstance(cur.get(p), dict):
            cur[p] = {}
        cur = cur[p]
    cur[parts[-1]] = value


def _windows_value(name: str, value: Any) -> Any:
    if name == "EventID":
        try:
            return int(value)
        except (TypeError, ValueError):
            return value
    return value if isinstance(value, (int, float)) else str(value)


def build_raw(profile: Profile, values: Dict[str, Any], base: Optional[str]) -> str:
    """A raw record of the source carrying `values` (Sigma field -> value)."""
    if profile.build == "winlogbeat":
        eid = profile.event_id[0] if isinstance(profile.event_id, list) else profile.event_id
        data: Dict[str, Any] = {"UtcTime": "2026-11-19 10:00:00.000", "ProcessGuid": "{0a1b2c3d-0000-0000-0000-000000000001}",
                                "ProcessId": "4242"}
        winlog: Dict[str, Any] = {"channel": SYSMON, "computer_name": "WS042", "event_id": str(eid),
                                  "provider_name": "Microsoft-Windows-Sysmon"}
        for name, value in values.items():
            if name == "EventID":
                winlog["event_id"] = str(value)
            elif name == "Provider_Name":
                winlog["provider_name"] = str(value)
            elif name == "Channel":
                winlog["channel"] = str(value)
            else:
                data[name] = _windows_value(name, value)
        winlog["event_data"] = data
        return json.dumps({"@timestamp": "2026-11-19T10:00:00.000Z", "message": "Sysmon event", "host": {"name": "ws042"},
                           "winlog": winlog})
    if profile.build == "nxlog":
        source = {"Security": "Microsoft-Windows-Security-Auditing", POWERSHELL: "Microsoft-Windows-PowerShell"}
        record: Dict[str, Any] = {"EventTime": "2026-11-19 10:00:00", "Hostname": "DC01", "Channel": profile.channel,
                                  "SourceName": source.get(profile.channel, "Service Control Manager"),
                                  "EventID": profile.event_id or 0}
        for name, value in values.items():
            raw = profile.raw_path(name)
            record[raw] = _windows_value(name, value)
        return json.dumps(record)
    if profile.build == "json":
        doc = json.loads(base) if base else {}
        for name, value in values.items():
            raw = profile.raw_path(name)
            if profile.pack == "gcp" and gcp_data_field(name):
                raw = gcp_data_field(name)[0]
            _set_path(doc, raw, value)
        return json.dumps(doc)
    if profile.build == "combined":  # an nginx / Apache combined access log line
        f = {profile.raw_path(k): v for k, v in values.items()}
        uri = str(f.get("uri") or "/index.html")
        if not uri.startswith("/"):
            uri = "/" + uri
        if any(c.isspace() for c in uri + str(f.get("user_agent", ""))):
            raise Unsupported("a web log line can't carry whitespace in the request")
        return (f'{f.get("ip", "198.51.100.23")} - - [19/Nov/2026:10:00:01 +0000] '
                f'"{f.get("method", "GET")} {uri} HTTP/1.1" {f.get("status", 200)} 512 "-" '
                f'"{f.get("user_agent", "Mozilla/5.0")}" 0.010')
    if profile.build == "kv":
        fields = {"type": "SYSCALL"}
        fields.update({k: str(v) for k, v in values.items()})
        head = f"type={fields.pop('type')} msg=audit(1731999600.123:9001):"
        body = " ".join(f'{k}="{v}"' if (" " in v or not v) else f"{k}={v}" for k, v in fields.items())
        return f"{head} {body}".strip()
    raise ValueError(profile.build)


# -- the gate ---------------------------------------------------------------------------------

def _matcher() -> Callable[[Dict[str, Any], Dict[str, Any]], bool]:
    from pack_ci import _rule_matcher

    return _rule_matcher()


def _synth_candidates(plan: Dict[str, Any], limit: int = 40) -> List[Dict[str, Any]]:
    """Candidate value sets (Sigma field -> value) from the rule's positive selections: one alternative
    of every positive selection together, then each alternative alone, then pairs of selections."""
    from itertools import product

    from mitre_default_loader import MitreDefaultLoader

    loader = MitreDefaultLoader.__new__(MitreDefaultLoader)
    alternatives = {n: [m for m in alts if m] for n, alts in plan["alternatives"].items()}
    positive = [n for n in alternatives if not n.startswith("filter") and alternatives[n]]
    combos: List[List[Dict[str, Any]]] = []
    if len(positive) > 1:
        for picks in product(*(alternatives[n] for n in positive)):
            combos.append(list(picks))
            if len(combos) >= limit:
                break
    for n in positive:
        combos += [[m] for m in alternatives[n]]
    if 2 < len(positive) <= 8:
        for a, b in combinations(positive, 2):
            combos.append([alternatives[a][0], alternatives[b][0]])
    out = []
    for combo in combos:
        event = loader._build_event_for_blocks(combo)
        if event:
            out.append(event)
    return out


@dataclass
class Corpus:
    """Every pack's parsed samples, by pack and pipeline, and the pipelines to run raw records through."""
    events: Dict[str, List[Tuple[str, int, Dict[str, Any]]]]  # pipeline id -> (sample file, line, parsed event)
    pack_of: Dict[str, str]                          # pipeline id -> pack id
    raw: Dict[str, List[str]]                        # pipeline id -> raw sample lines
    packs: Dict[str, Any]

    @classmethod
    def load(cls, packs_dir: Path = PACKS_DIR) -> "Corpus":
        import source_packs

        corpus = cls({}, {}, {}, {})
        for root in sorted(p for p in packs_dir.iterdir() if (p / "pack.yml").exists() and not p.name.startswith("_")):
            pack = source_packs.load_pack(root, rules=False)  # not the rules this importer is about to replace
            corpus.packs[pack.id] = pack
            for sample in pack.samples:
                for number, line in enumerate(sample.lines, start=1):
                    doc = corpus.run(pack.id, sample.service, line)
                    if doc is None:
                        continue
                    pid = doc.get("_pipeline") or sample.pipeline or ""
                    corpus.pack_of[pid] = pack.id
                    corpus.events.setdefault(pid, []).append((sample.file, number, doc))
                    corpus.raw.setdefault(pid, []).append(line)
        return corpus

    def run(self, pack_id: str, service: str, line: str) -> Optional[Dict[str, Any]]:
        from pack_ci import sample_event
        from pipeline_processors import ProcessorContext
        from pipeline_store import PipelineRouter

        pack = self.packs[pack_id]
        now = datetime(2026, 11, 19, 10, 0, tzinfo=timezone.utc)
        doc = sample_event(line, service, now)
        record = PipelineRouter(pack.pipelines).select(doc)
        if record is None:
            return None
        result = record.pipeline.run(doc, ProcessorContext(tenant_id="sigmahq-import", now=now, tables={
            name: t["rows"] for name, t in pack.lookups.items()}))
        if result.status in ("failed", "dropped"):
            return None
        return dict(result.doc, _pipeline=record.id)


@dataclass
class Imported:
    profile: Profile
    rule: Dict[str, Any]
    path: str
    detection: Dict[str, Any]
    raw: str
    negative: Dict[str, Any]
    sample_hits: int
    recorded: int = 0  # SigmaHQ regression samples (recorded events) the rule matched


def vet(rule: Dict[str, Any], profile: Profile, corpus: Corpus, matches=None) -> Tuple[Optional[Dict[str, Any]], str]:
    """(import material, "") or (None, reason)."""
    from mitre_default_loader import BENIGN_EVENTS

    matches = matches or _matcher()
    if rule.get("status") not in STATUSES:
        return None, f"status {rule.get('status')}"
    if rule.get("level") not in LEVELS:
        return None, f"level {rule.get('level')}"
    if not any(_TECHNIQUE.match(str(t)) for t in rule.get("tags") or []):
        return None, "no ATT&CK technique tag"
    try:
        detection, synth = translate(profile, rule)
    except Unsupported as e:
        return None, str(e)
    bases = corpus.raw.get(profile.pipeline, []) if profile.build == "json" else [None]
    fired = None
    for values in _synth_candidates(synth):
        for base in bases[:6] or [None]:
            try:
                line = build_raw(profile, values, base)
            except Unsupported:
                continue  # this candidate can't be carried by the source's format; try the next
            parsed = corpus.run(profile.pack, profile.service, line)
            if parsed is not None and matches(detection, parsed):
                fired = (line, parsed)
                break
        if fired:
            break
    if not fired:
        return None, "no raw record of the source makes it fire"
    for benign in BENIGN_EVENTS:
        if matches(detection, benign):
            return None, "fires on the benign corpus"
    own = corpus.events.get(profile.pipeline, [])
    hits = 0
    negative = None
    for pipeline_id, events in corpus.events.items():
        for sample_file, number, event in events:
            if matches(detection, event):
                if pipeline_id != profile.pipeline:
                    return None, f"backtest: fires on {pipeline_id} samples"
                hits += 1
            elif pipeline_id == profile.pipeline and negative is None:
                negative = {"sample": sample_file, "line": number}
    if own and hits > NOISY_SHARE * len(own) and hits > 1:
        return None, f"backtest: fires on {hits} of {len(own)} {profile.pipeline} sample events"
    if negative is None:
        return None, "no sample event to serve as true negative"
    return {"detection": detection, "raw": fired[0], "negative": negative, "hits": hits}, ""


def pack_rule(imported: Imported, commit: str) -> Dict[str, Any]:
    rule = imported.rule
    uid = str(rule.get("id") or re.sub(r"\W+", "-", rule["title"].lower()))
    out: Dict[str, Any] = {
        "title": rule["title"],
        "id": f"{imported.profile.pack}-sigma-{uid}",
        "status": "stable",
        "description": str(rule.get("description", "")).strip(),
        "author": f"{rule.get('author', 'SigmaHQ')} (SigmaHQ, imported by Logforge)",
        "date": str(rule.get("date", "")),
        "references": list(rule.get("references") or []) + [
            f"https://github.com/SigmaHQ/sigma/blob/{commit}/{imported.path}"],
        "tags": [str(t) for t in rule.get("tags") or []],
        "falsepositives": list(rule.get("falsepositives") or []),
        "logsource": rule.get("logsource", {}),
        "detection": imported.detection,
        "fixtures": {"raw": {"service": imported.profile.service, "line": imported.raw},
                     "negative": imported.negative},
        "level": rule["level"],
    }
    return out


REGRESSION_FIXTURE = REPO / "tests" / "fixtures" / "sigmahq" / "regression.jsonl"


def windows_record(event: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """A Windows event rendered from EVTX as JSON ({Event: {System, EventData}}), as NXLog sends it."""
    system, data = event.get("System") or {}, event.get("EventData") or {}
    if not isinstance(data, dict) or "EventID" not in system:
        return None
    record = {k: v for k, v in data.items() if not str(k).startswith("#")}
    record.update({"EventID": system["EventID"], "Channel": system.get("Channel"), "Hostname": system.get("Computer"),
                   "EventTime": ((system.get("TimeCreated") or {}).get("#attributes") or {}).get("SystemTime"),
                   "SourceName": ((system.get("Provider") or {}).get("#attributes") or {}).get("Name")})
    return record


def _json_documents(text: str) -> List[Any]:
    """One JSON document, or several one after another (pretty-printed or one per line)."""
    decoder, docs, i = json.JSONDecoder(), [], 0
    while True:
        while i < len(text) and text[i].isspace():
            i += 1
        if i >= len(text):
            return docs
        try:
            doc, i = decoder.raw_decode(text, i)
        except json.JSONDecodeError:
            return docs
        docs.append(doc)


def regression_samples(sigma_dir: Path) -> Dict[str, List[Dict[str, Any]]]:
    """SigmaHQ's regression data: events recorded on real hosts while each technique ran (EVTX, rendered as
    JSON next to it), with the rule that must match and how many times. rule id -> samples
    [{path, lines (NXLog JSON), match_count}]."""
    out: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for info in sorted((sigma_dir / "regression_data" / "rules").rglob("info.yml")):
        meta = yaml.safe_load(info.read_text(encoding="utf-8")) or {}
        rule_ids = [m.get("id") for m in meta.get("rule_metadata") or [] if m.get("id")]
        for test in meta.get("regression_tests_info") or []:
            path = sigma_dir / str(test.get("path", ""))
            source = path if path.suffix == ".json" else path.with_suffix(".json")
            if not source.is_file():
                continue
            docs = _json_documents(source.read_text(encoding="utf-8"))
            records = [windows_record(d.get("Event") or {}) for d in docs if isinstance(d, dict)]
            if not records or any(r is None for r in records):
                continue
            for rule_id in rule_ids:
                out[rule_id].append({"path": str(source.relative_to(sigma_dir)),
                                     "lines": [json.dumps(r, ensure_ascii=False) for r in records],
                                     "match_count": int(test.get("match_count", 1))})
    return dict(out)


def replay(rule: Dict[str, Any], samples: List[Dict[str, Any]], corpus: Corpus, pack: str = "windows",
           matches=None) -> Tuple[int, int]:
    """(samples where the rule matched at least match_count events, samples)."""
    matches = matches or _matcher()
    ok = 0
    for sample in samples:
        hits = 0
        for line in sample["lines"]:
            doc = corpus.run(pack, "windows", line)
            if doc is not None and matches(rule["detection"], doc):
                hits += 1
        ok += hits >= sample["match_count"]
    return ok, len(samples)


def scan(sigma_dir: Path, corpus: Corpus) -> Tuple[List[Imported], Dict[str, Counter], Dict[str, int]]:
    """Vet every rule of a SigmaHQ checkout for the sources with a profile."""
    by_key = {p.key: p for p in profiles()}
    matches = _matcher()
    recorded = regression_samples(sigma_dir) if (sigma_dir / "regression_data").is_dir() else {}
    imported: List[Imported] = []
    reasons: Dict[str, Counter] = defaultdict(Counter)
    seen: Dict[str, int] = Counter()
    for path in sorted((sigma_dir / "rules").rglob("*.yml")):
        try:
            rule = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError:
            continue
        if not isinstance(rule, dict):
            continue
        ls = rule.get("logsource") or {}
        profile = by_key.get((ls.get("product"), ls.get("category"), ls.get("service")))
        if profile is None:
            continue
        seen[profile.name] += 1
        material, reason = vet(rule, profile, corpus, matches)
        samples = recorded.get(str(rule.get("id"))) if material is not None and profile.pack == "windows" else None
        if samples:  # SigmaHQ recorded the technique: the rule must match what was recorded
            ok, total = replay({"detection": material["detection"]}, samples, corpus, matches=matches)
            if ok < total:
                material, reason = None, "does not match SigmaHQ's recorded event"
        if material is None:
            reasons[profile.name][_reason_class(reason)] += 1
            continue
        imported.append(Imported(profile, rule, str(path.relative_to(sigma_dir)), material["detection"],
                                 material["raw"], material["negative"], material["hits"], len(samples or [])))
    return imported, dict(reasons), dict(seen)


def _reason_class(reason: str) -> str:
    """Group reasons for the report (field names vary)."""
    if reason.startswith("field ") and "not kept" in reason:
        return "a field the pack does not keep"
    if reason.startswith("modifier "):
        return reason
    if reason.startswith("backtest: fires on") and "sample events" in reason:
        return "backtest: noisy on its own source's samples"
    if reason.startswith("backtest: fires on"):
        return "backtest: fires on another source"
    if reason.startswith("condition"):
        return "condition outside the grammar"
    return reason


def write(imported: List[Imported], commit: str, packs_dir: Path = PACKS_DIR) -> Dict[str, int]:
    """packages/packs/<pack>/rules/sigmahq.yml for each pack (replaced). Rules per pack."""
    by_pack: Dict[str, List[Imported]] = defaultdict(list)
    for item in imported:
        by_pack[item.profile.pack].append(item)
    counts = {}
    for pack, items in sorted(by_pack.items()):
        items.sort(key=lambda i: i.path)
        header = (f"# SigmaHQ rules for this pack's sources, imported by apps/api/sigmahq_import.py from\n"
                  f"# https://github.com/SigmaHQ/sigma at {commit} (Detection Rule License 1.1,\n"
                  f"# packages/packs/SIGMAHQ-LICENSE). Generated: edit the importer, not this file.\n"
                  f"# Each passed the gate in docs/sigmahq.md: translatable, fires end to end on a raw\n"
                  f"# record through the pack's pipeline, silent in the backtest over every pack's samples.\n")
        docs = [pack_rule(i, commit) for i in items]
        text = header + yaml.safe_dump_all(docs, sort_keys=False, allow_unicode=True, width=120)
        (packs_dir / pack / "rules" / "sigmahq.yml").write_text(text, encoding="utf-8")
        counts[pack] = len(items)
    return counts


def write_regression(imported: List[Imported], sigma_dir: Path, commit: str, path: Path = REGRESSION_FIXTURE) -> int:
    """The recorded events of the imported Windows rules, for CI: one JSON object per sample."""
    samples = regression_samples(sigma_dir)
    rows = []
    for item in sorted(imported, key=lambda i: i.path):
        for sample in samples.get(str(item.rule.get("id")), []) if item.profile.pack == "windows" else []:
            rows.append({"rule": f"windows-sigma-{item.rule['id']}", "sigmahq": sample["path"], "commit": commit,
                         "match_count": sample["match_count"], "lines": sample["lines"]})
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    return len(rows)


def report_markdown(imported: List[Imported], reasons: Dict[str, Counter], seen: Dict[str, int], commit: str) -> str:
    per: Counter = Counter(i.profile.name for i in imported)
    lines = [f"# SigmaHQ import report", "",
             f"Generated by `apps/api/sigmahq_import.py` from SigmaHQ commit `{commit}`.", "",
             "| Source (SigmaHQ logsource) | Pack | SigmaHQ rules | Imported | Rejected |",
             "|---|---|---:|---:|---:|"]
    by_name = {p.name: p for p in profiles()}
    for name in sorted(seen, key=lambda n: (-seen[n], n)):
        lines.append(f"| {name} | {by_name[name].pack} | {seen[name]} | {per[name]} | {seen[name] - per[name]} |")
    total_seen, total = sum(seen.values()), len(imported)
    lines += [f"| **all** | | **{total_seen}** | **{total}** | **{total_seen - total}** |", "",
              "## Why rules were not imported", "", "| Reason | Rules |", "|---|---:|"]
    overall: Counter = Counter()
    for c in reasons.values():
        overall.update(c)
    for reason, n in overall.most_common():
        lines.append(f"| {reason} | {n} |")
    hits = sum(1 for i in imported if i.sample_hits)
    recorded = [i for i in imported if i.recorded]
    lines += ["", f"{hits} imported rules also fire on the packs' own (attack) sample events.", "",
              f"{len(recorded)} imported rules have SigmaHQ regression data (events recorded on real hosts while the "
              f"technique ran) and every one matches it ({sum(i.recorded for i in recorded)} samples); CI replays "
              f"them (tests/test_sigmahq_regression.py).", ""]
    return "\n".join(lines)


def _main(argv: Optional[List[str]] = None) -> int:
    import argparse
    import subprocess

    p = argparse.ArgumentParser(description="Import vetted SigmaHQ rules into the source packs")
    p.add_argument("sigma_dir", type=Path)
    p.add_argument("--write", action="store_true", help="write packages/packs/<pack>/rules/sigmahq.yml")
    p.add_argument("--report", type=Path, help="write the Markdown report here")
    a = p.parse_args(argv)
    commit = subprocess.run(["git", "-C", str(a.sigma_dir), "rev-parse", "HEAD"], capture_output=True,
                            text=True).stdout.strip() or "unknown"
    corpus = Corpus.load()
    imported, reasons, seen = scan(a.sigma_dir, corpus)
    text = report_markdown(imported, reasons, seen, commit)
    print(text)
    if a.write:
        print(write(imported, commit))
        print(write_regression(imported, a.sigma_dir, commit), "recorded samples ->", REGRESSION_FIXTURE)
    if a.report:
        a.report.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(_main())
