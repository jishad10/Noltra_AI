"""CRM record update proposals for AI chat (HubSpot / Salesforce).

The model finds the record and the field names with read-only lookups
(`find_crm_records`, `get_crm_fields`) and says what should change. Nothing it
says is trusted as-is: before a `CRM_RECORD_UPDATE_PROPOSAL` is returned, this
module re-reads the object's schema and the record itself from Main Backend and

- keeps only fields that exist on the object and are writable;
- converts each value to the field's type, and an option field to one of its
  real option values;
- drops values the record already has, so the proposal holds only changes;
- stamps `expectedProviderUpdatedAt` from the record, so Main Backend can refuse
  the update if the record changed in the CRM meanwhile.

Anything that cannot be resolved becomes a clarification question, and anything
that cannot be done at all (no CRM access, a read-only object) becomes a plain
message. The AI service never calls HubSpot or Salesforce and never executes the
update - Main Backend validates, the organizer approves, Main Backend executes.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from .action_payloads import is_strict_iso8601, parse_instant
from .backend_context import BackendContextError

PROVIDERS = ("HUBSPOT", "SALESFORCE")
CRM_KIND = "CRM_RECORD_UPDATE"

FIND_RECORDS = "find_crm_records"
GET_FIELDS = "get_crm_fields"
LIST_OBJECTS = "list_crm_objects"
CRM_LOOKUP_TOOLS = frozenset({FIND_RECORDS, GET_FIELDS, LIST_OBJECTS})

_OBJECT_RE = re.compile(r"^[A-Za-z0-9_-]{1,160}$")
_SEARCH_PAGES = 5
# Words of a record search; punctuation such as "(Sample Contact)" or "Smith," is ignored.
_WORD_RE = re.compile(r"[^\W_]+(?:[@.+'-][^\W_]+)*")
_PAGE_SIZE = 20
_MAX_MATCHES = 10
_MAX_FIELDS = 40
_MAX_OPTIONS = 19  # plus "something else", within Main Backend's 20-option limit
_NAME_PROPERTIES = ("name", "dealname", "firstname", "lastname", "email", "company", "domain", "amount", "dealstage", "phone", "hs_object_id", "Name", "Email")


def _display(provider: Any) -> str:
    return {"HUBSPOT": "HubSpot", "SALESFORCE": "Salesforce"}.get(str(provider), str(provider))


def provider_of(value: Any) -> str | None:
    text = str(value or "").strip().upper()
    return text if text in PROVIDERS else None


def object_of(value: Any) -> str | None:
    text = str(value or "").strip()
    return text if _OBJECT_RE.match(text) else None


def sanitize_crm_payload(raw: Any) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    payload: dict[str, Any] = {}
    if provider := provider_of(raw.get("provider")):
        payload["provider"] = provider
    if object_type := object_of(raw.get("objectType")):
        payload["objectType"] = object_type
    external_id = raw.get("externalId")
    if isinstance(external_id, (str, int)) and str(external_id).strip() and len(str(external_id)) <= 200:
        payload["externalId"] = str(external_id).strip()
    if isinstance(raw.get("properties"), dict) and raw["properties"]:
        payload["properties"] = {str(k)[:200]: v for k, v in list(raw["properties"].items())[:50]}
    if is_strict_iso8601(raw.get("expectedProviderUpdatedAt")):
        payload["expectedProviderUpdatedAt"] = raw["expectedProviderUpdatedAt"]
    return payload


def _dump(value: Any, limit: int = 8_000) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[: limit - 20] + '..."[truncated]"'


def _items(body: dict[str, Any]) -> list[dict[str, Any]]:
    items = body.get("items") or body.get("records") or []
    return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []


def _fields(body: dict[str, Any]) -> list[dict[str, Any]]:
    fields = body.get("fields") or body.get("properties") or []
    return [f for f in fields if isinstance(f, dict) and isinstance(f.get("name"), str)] if isinstance(fields, list) else []


def _summary(record: dict[str, Any], extra: set[str] = frozenset()) -> dict[str, Any]:
    properties = record.get("properties") if isinstance(record.get("properties"), dict) else {}
    shown = {k: v for k, v in properties.items() if (k in _NAME_PROPERTIES or k in extra) and v not in (None, "")}
    return {"externalId": record.get("externalId"), "providerUpdatedAt": record.get("providerUpdatedAt"), "properties": shown}


# ---------------------------------------------------------------------------
# Model lookup tools
# ---------------------------------------------------------------------------

_PROVIDER = {"type": "string", "enum": list(PROVIDERS)}

CRM_TOOL_SPECS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": LIST_OBJECTS,
            "description": "List the object types in the organization's connected CRM (for example contacts, deals) and whether they can be updated. Read-only.",
            "parameters": {"type": "object", "properties": {"provider": _PROVIDER}, "required": ["provider"]},
        },
    },
    {
        "type": "function",
        "function": {
            "name": GET_FIELDS,
            "description": "The writable fields of a CRM object: exact field names, types and allowed option values. Use `search` to narrow by name or label. Read-only.",
            "parameters": {
                "type": "object",
                "properties": {"provider": _PROVIDER, "object_type": {"type": "string"}, "search": {"type": "string"}},
                "required": ["provider", "object_type"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": FIND_RECORDS,
            "description": "Find records of a CRM object whose values contain `query` (a name, email, company, deal name...). Returns their externalId and key properties. Read-only.",
            "parameters": {
                "type": "object",
                "properties": {"provider": _PROVIDER, "object_type": {"type": "string"}, "query": {"type": "string"}},
                "required": ["provider", "object_type", "query"],
            },
        },
    },
]


async def find_records(scope: Any, provider: str, object_type: str, query: str) -> tuple[list[dict[str, Any]], int, bool]:
    """Records whose externalId or any property value contains `query`. Main
    Backend's records route has no search, so up to 5 pages are scanned.
    Every word of `query` must appear in some property, so "Maria Johnson" finds a
    contact whose first and last names are separate properties.
    Returns (matches, records scanned, whether more records exist)."""
    needle = query.strip().lower()
    words = _WORD_RE.findall(needle)
    matches: list[dict[str, Any]] = []
    scanned, more = 0, False
    for page in range(1, _SEARCH_PAGES + 1):
        body = await scope.client.crm_records(scope.organization_id, provider, object_type, page=page, limit=_PAGE_SIZE)
        items = _items(body)
        scanned += len(items)
        for record in items:
            properties = record.get("properties") if isinstance(record.get("properties"), dict) else {}
            values = {k: str(v).lower() for k, v in properties.items() if v is not None}
            hit = {k for k, v in values.items() if any(word in v for word in words)}
            every_word = bool(words) and all(any(word in v for v in values.values()) for word in words)
            if every_word or str(record.get("externalId", "")).lower() == needle:
                matches.append(_summary(record, hit))
        pagination = body.get("pagination") if isinstance(body.get("pagination"), dict) else body
        pages = pagination.get("pages") if isinstance(pagination.get("pages"), int) else page
        if page >= pages or not items:
            break
        more = page == _SEARCH_PAGES and pages > page
    return matches[:_MAX_MATCHES], scanned, more


async def execute_crm_lookup(scope: Any, name: str, args: dict[str, Any]) -> str:
    provider, object_type = provider_of(args.get("provider")), object_of(args.get("object_type"))
    if provider is None:
        return _dump({"error": "provider must be HUBSPOT or SALESFORCE."})
    try:
        if name == LIST_OBJECTS:
            body = await scope.client.crm_objects(scope.organization_id, scope.requester_user_id, provider)
            objects = body.get("objects") if isinstance(body.get("objects"), list) else []
            return _dump({"provider": provider, "objects": [
                {"objectType": o.get("objectType"), "label": o.get("label"), "updateable": o.get("updateable")} for o in objects if isinstance(o, dict)
            ]})
        if object_type is None:
            return _dump({"error": "object_type is required, for example contacts or deals."})
        if name == GET_FIELDS:
            body = await scope.client.crm_schema(scope.organization_id, scope.requester_user_id, provider, object_type)
            search = str(args.get("search") or "").strip().lower()
            fields = [f for f in _fields(body) if f.get("updateable") and (not search or search in f["name"].lower() or search in str(f.get("label", "")).lower())]
            return _dump({"provider": provider, "objectType": object_type, "writableFields": [
                {"name": f["name"], "label": f.get("label"), "type": f.get("dataType"),
                 **({"options": [o.get("value") for o in f.get("options") or [] if isinstance(o, dict)][:30]} if f.get("options")
                    else {"allowedValues": "unknown"} if str(f.get("dataType") or "").upper() == "ENUMERATION" else {})}
                for f in fields[:_MAX_FIELDS]
            ], "more": max(0, len(fields) - _MAX_FIELDS),
               "rule": "Put every change the organizer asked for in crm_update, including fields whose allowedValues are unknown; "
                       "the service checks each one, proposes what it can verify and tells the organizer about the rest. Never drop a requested change yourself."})
        if name == FIND_RECORDS:
            query = str(args.get("query") or "").strip()
            if not query:
                return _dump({"error": "query is required."})
            matches, scanned, more = await find_records(scope, provider, object_type, query)
            return _dump({"provider": provider, "objectType": object_type, "matches": matches, "scanned": scanned,
                          "rule": "If several records match, list them and ask the organizer which one. Never guess an externalId." +
                                  (" Not every record was searched; ask for a more specific detail if the right one is missing." if more else "")})
    except BackendContextError as exc:
        if exc.status == 403:
            return _dump({"error": f"The connected {provider} account does not allow reading {object_type}. Tell the organizer; do not guess."})
        if exc.status in (404, 503):
            return _dump({"error": f"{provider} is not connected or that object does not exist. Do not guess."})
        return _dump({"error": "The CRM lookup is unavailable right now. Do not guess the answer."})
    return _dump({"error": f"Unknown lookup {name}."})


# ---------------------------------------------------------------------------
# Deterministic validation
# ---------------------------------------------------------------------------


@dataclass
class CrmFacts:
    """What Main Backend says about the object and the record, read before assembly."""

    fields: dict[str, dict[str, Any]] | None = None  # None = schema could not be read
    schema_status: int | None = None
    object_updateable: bool | None = None
    record: dict[str, Any] | None = None
    record_checked: bool = False


async def prefetch_crm(scope: Any, provider: str | None, object_type: str | None, external_id: str | None) -> CrmFacts:
    facts = CrmFacts()
    if provider is None or object_type is None:
        return facts

    async def schema() -> None:
        try:
            body = await scope.client.crm_schema(scope.organization_id, scope.requester_user_id, provider, object_type)
        except BackendContextError as exc:
            facts.schema_status = exc.status
            return
        facts.fields = {f["name"]: f for f in _fields(body)}
        if isinstance(body.get("updateable"), bool):
            facts.object_updateable = body["updateable"]

    async def record() -> None:
        if not external_id:
            return
        try:
            body = await scope.client.crm_records(scope.organization_id, provider, object_type, external_id=external_id, limit=1)
        except BackendContextError:
            return
        facts.record_checked = True
        found = [r for r in _items(body) if str(r.get("externalId")) == external_id]
        facts.record = found[0] if found else None

    await asyncio.gather(schema(), record())
    return facts


def _option_values(field: dict[str, Any]) -> list[tuple[str, str]]:
    return [(str(o.get("value")), str(o.get("label") or o.get("value"))) for o in field.get("options") or []
            if isinstance(o, dict) and o.get("value") not in (None, "") and o.get("active", True) is not False]


def coerce(field: dict[str, Any], value: Any) -> tuple[Any, str | None]:
    """(value in the field's own type, None) or (None, why it can't be used)."""
    data_type = str(field.get("dataType") or "").upper()
    options = _option_values(field)
    if options:
        text = str(value).strip().lower()
        for option_value, label in options:
            if text in (option_value.lower(), label.lower()):
                return option_value, None
        return None, "not one of its options"
    if data_type == "NUMBER":
        if isinstance(value, bool):
            return None, "not a number"
        try:
            number = float(str(value).replace(",", "").replace("$", "").strip())
        except ValueError:
            return None, "not a number"
        return (int(number) if number.is_integer() else number), None
    if data_type == "BOOLEAN":
        text = str(value).strip().lower()
        if text in ("true", "yes", "1"):
            return True, None
        if text in ("false", "no", "0"):
            return False, None
        return None, "not yes or no"
    if data_type == "DATE":
        try:
            return date.fromisoformat(str(value).strip()[:10]).isoformat(), None
        except ValueError:
            return None, "not a date (YYYY-MM-DD)"
    if data_type == "DATETIME":
        instant = parse_instant(value)
        return (instant.isoformat().replace("+00:00", "Z"), None) if instant else (None, "not a date and time with a timezone")
    text = str(value).strip() if value is not None else ""
    if not text:
        return None, "empty"
    return text[:10_000], None


def _same(current: Any, new: Any) -> bool:
    if current is None:
        return False
    if isinstance(new, (int, float)) and not isinstance(new, bool):
        try:
            return float(current) == float(new)
        except (TypeError, ValueError):
            return False
    if isinstance(new, bool):
        return str(current).strip().lower() == str(new).lower()
    return str(current).strip() == str(new).strip()


@dataclass
class CrmOutcome:
    payload: dict[str, Any]
    questions: list[dict[str, Any]]
    blocker: str | None = None  # a plain message: the update cannot be prepared at all
    unchanged: bool = False
    # Fields left out of the proposal, with the reason, told to the organizer.
    notes: list[str] = field(default_factory=list)


def _q(id: str, field_name: str, question: str, input_type: str, options: list[dict[str, str]] | None = None) -> dict[str, Any]:
    entry: dict[str, Any] = {"id": id[:128], "field": field_name, "question": question[:1_000], "inputType": input_type, "required": True, "_grounded": True}
    if options:
        entry["options"] = options[:20]
    return entry


def assemble_crm_update(draft: dict[str, Any] | None, raw: Any, facts: CrmFacts | None) -> CrmOutcome:
    raw = raw if isinstance(raw, dict) else {}
    payload = sanitize_crm_payload(draft["payload"]) if draft else {}
    update = sanitize_crm_payload({
        "provider": raw.get("provider"),
        "objectType": raw.get("object_type"),
        "externalId": raw.get("external_id"),
        "properties": raw.get("properties"),
    })
    if update.get("provider") != payload.get("provider") or update.get("objectType") != payload.get("objectType"):
        if update.get("provider") or update.get("objectType"):
            payload.pop("externalId", None)  # a different object means a different record
    properties = {**payload.get("properties", {}), **update.pop("properties", {})}
    payload.update(update)
    payload.pop("expectedProviderUpdatedAt", None)
    provider, object_type, external_id = payload.get("provider"), payload.get("objectType"), payload.get("externalId")

    questions: list[dict[str, Any]] = []
    if not provider:
        questions.append(_q("crm-provider", "provider", "Which CRM should be updated?", "choice",
                            [{"label": "HubSpot", "value": "HUBSPOT"}, {"label": "Salesforce", "value": "SALESFORCE"}]))
    if not object_type:
        questions.append(_q("crm-object", "objectType", "Which kind of CRM record should be updated (for example a contact or a deal)?", "text"))
    if provider and object_type and facts is None:
        return CrmOutcome(payload, [], blocker=f"I can't reach your {_display(provider)} data right now, so I can't prepare this CRM update safely. Please try again shortly.")
    if facts is not None and provider and object_type:
        if facts.fields is None:
            if facts.schema_status == 403:
                return CrmOutcome(payload, [], blocker=f"Your connected {_display(provider)} account doesn't allow me to read {object_type}, so I can't prepare this update. An admin needs to grant that permission in {_display(provider)}.")
            return CrmOutcome(payload, [], blocker=f"I couldn't read the {object_type} fields from {_display(provider)}, so I can't prepare this update safely.")
        if facts.object_updateable is False:
            return CrmOutcome(payload, [], blocker=f"{object_type.title()} records in {_display(provider)} can't be updated from Noltra.")
    if not external_id:
        questions.append(_q("crm-record", "externalId", f"Which {object_type or 'CRM'} record should be updated? Tell me its name or email.", "text"))
    elif facts is not None and provider and object_type and not facts.record_checked:
        return CrmOutcome(payload, [], blocker=f"I couldn't check that {object_type} record in {_display(provider)} right now, so I can't prepare this update safely. Please try again shortly.")
    elif facts is not None and facts.record is None:
        payload.pop("externalId", None)
        questions.append(_q("crm-record", "externalId", f"I couldn't find that record among your {_display(provider)} {object_type}. Which record should be updated?", "text"))

    if not properties:
        questions.append(_q("crm-properties", "properties", "What should be changed on this record?", "text"))
    changed: dict[str, Any] = {}
    unverifiable: list[str] = []
    if facts is not None and facts.fields is not None:
        current = (facts.record or {}).get("properties") if isinstance((facts.record or {}).get("properties"), dict) else {}
        for name, value in properties.items():
            field = facts.fields.get(name) or next((f for f in facts.fields.values() if str(f.get("label", "")).lower() == name.lower()), None)
            if field is None:
                questions.append(_q(f"crm-field-{name}", "properties", f'There is no field called "{name}" on {object_type}. Which field should be changed?', "text"))
                continue
            label = field.get("label") or field["name"]
            if not field.get("updateable"):
                questions.append(_q(f"crm-field-{field['name']}", "properties", f'"{label}" can\'t be changed. Which other field should be updated?', "text"))
                continue
            if str(field.get("dataType") or "").upper() == "ENUMERATION" and not _option_values(field):
                # Noltra doesn't know this field's allowed values (HubSpot deal
                # stages live on pipelines, for example), so any value would be a guess.
                unverifiable.append(label)
                continue
            converted, problem = coerce(field, value)
            if problem:
                options = _option_values(field)
                if options:
                    choices = [{"label": l[:200], "value": v[:200]} for v, l in options[:_MAX_OPTIONS]]
                    questions.append(_q(f"crm-value-{field['name']}", "properties", f'"{value}" isn\'t an option for {label}. Which value should it be?', "choice", choices))
                else:
                    questions.append(_q(f"crm-value-{field['name']}", "properties", f'"{value}" is {problem} for {label}. What should it be?', "text"))
                continue
            if facts.record is not None and _same(current.get(field["name"]), converted):
                continue  # only changed properties are proposed
            changed[field["name"]] = converted
    validated = facts is not None and facts.fields is not None
    # Validated: only real, writable, changed fields. Not validated (an earlier
    # clarification step): what was asked for, to be checked once it can be.
    payload["properties"] = changed if validated else properties
    if facts is not None and facts.record is not None and is_strict_iso8601(facts.record.get("providerUpdatedAt")):
        payload["expectedProviderUpdatedAt"] = facts.record["providerUpdatedAt"]
    notes = []
    if unverifiable:
        fields = unverifiable[0] if len(unverifiable) == 1 else f"{', '.join(unverifiable[:-1])} and {unverifiable[-1]}"
        notes.append(f"I left out {fields}: Noltra doesn't provide its allowed values yet, so I can't set it safely. You can change it directly in {_display(provider)}.")
        if not changed and not questions:
            return CrmOutcome(sanitize_crm_payload(payload), [], blocker=notes[0])
    unchanged = validated and bool(properties) and not changed and not questions and not unverifiable and facts.record is not None  # type: ignore[union-attr]
    return CrmOutcome(sanitize_crm_payload(payload), questions, unchanged=unchanged, notes=notes)
