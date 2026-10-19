"""Executive briefing contract (AI Backend Executive Briefing Implementation Handoff).

Single source of truth for:

- the ordered section registry per briefing type (§4);
- the index of citable facts supplied by the Main Backend (§2);
- the final response validator (§3, §5) that runs before every HTTP 200.

The validator mirrors the Main Backend's checks, so a response that would be
rejected there is never returned from here.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

BRIEFING_TYPES = ("TODAY", "TEAM_CHALLENGES", "WEEKLY_REVIEW")
FACT_GROUPS = (
    "tasks",
    "meetings",
    "actionProposals",
    "sourceAnalyses",
    "agentActivity",
    "sales",
    "customers",
    "support",
    "finance",
    "vendors",
    "marketing",
    "productDesign",
    "roi",
    "aiQuality",
    "strategicNotes",
)
AVAILABLE, PARTIAL, UNAVAILABLE = "AVAILABLE", "PARTIAL", "UNAVAILABLE"
SECTION_KINDS = ("TEXT", "LIST", "AGENT_CARDS", "DECISION_CARDS", "METRIC_GRID", "PROGRESS", "DONUT")
UNITS = ("COUNT", "PERCENT", "CURRENCY_USD", "MINUTES", "HOURS", "SCORE", "TEXT")
SEVERITIES = ("INFO", "LOW", "MEDIUM", "HIGH", "CRITICAL")
DIRECTIONS = ("UP", "DOWN", "FLAT", "UNKNOWN")
TRAJECTORIES = ("POSITIVE", "NEUTRAL", "NEGATIVE", "UNKNOWN")
PROPOSAL_ACTIONS = ("APPROVE", "RETRY")

# Only these proposal states are executable from a briefing, each with one action.
EXECUTABLE_PROPOSAL_ACTION = {"PENDING": "APPROVE", "FAILED": "RETRY"}
CLARIFICATION_STATUS = "NEEDS_CLARIFICATION"

MAX_HEADLINE_METRICS = 50
MAX_SECTION_ITEMS = 100
MAX_ITEM_REFS = 100
MAX_SOURCE_REFS = 500
MAX_SUMMARY_CHARS = 4_000

GROUP_LABELS = {
    "tasks": "Task",
    "meetings": "Meeting",
    "actionProposals": "Action proposal",
    "sourceAnalyses": "Source analysis",
    "agentActivity": "Agent activity",
    "sales": "Sales",
    "customers": "Customer",
    "support": "Support",
    "finance": "Finance",
    "vendors": "Vendor",
    "marketing": "Marketing",
    "productDesign": "Product and design",
    "roi": "ROI",
    "aiQuality": "AI quality",
    "strategicNotes": "Strategic notes",
}


@dataclass(frozen=True)
class SectionDef:
    """One required briefing section.

    `sources` decide the section's availability; `supporting` groups may also be
    cited by its items but do not make it available on their own. `select` names
    the deterministic fallback selector; `purpose` guides the model.
    """

    id: str
    title: str
    kind: str
    sources: tuple[str, ...]
    supporting: tuple[str, ...] = ()
    select: str = "all"
    purpose: str = ""
    revenue: bool = False  # platform subscription billing is never customer revenue

    @property
    def citable_groups(self) -> tuple[str, ...]:
        return self.sources + self.supporting


_ALL = FACT_GROUPS


def _s(id: str, title: str, kind: str, sources: tuple[str, ...], supporting: tuple[str, ...] = (), **kw: Any) -> SectionDef:
    return SectionDef(id, title, kind, sources, tuple(g for g in supporting if g not in sources), **kw)


SECTIONS: dict[str, tuple[SectionDef, ...]] = {
    "TODAY": (
        _s("primary_focus", "Today's Primary Focus", "LIST", ("tasks", "meetings", "actionProposals"), ("strategicNotes", "customers", "sales", "support"),
           select="focus", purpose="The few things that deserve the requester's attention first today."),
        _s("overnight_movements", "Overnight Movements", "LIST", ("agentActivity", "sourceAnalyses"), ("tasks", "meetings", "actionProposals", "sales", "customers", "support"),
           purpose="What changed during the period: agent runs, analyzed sources, notable updates."),
        _s("ceo_action_items", "CEO Action Items", "DECISION_CARDS", ("actionProposals", "tasks"), ("meetings",),
           select="decisions", purpose="Decisions awaiting the requester and high-priority open work."),
        _s("pipeline_revenue", "Pipeline & Revenue", "METRIC_GRID", ("sales",), ("customers", "finance"),
           revenue=True, purpose="Customer pipeline and revenue figures exactly as supplied."),
        _s("client_health", "Client Health", "LIST", ("customers", "support"), ("sourceAnalyses",),
           purpose="Customer and support signals; source-level sentiment is not a customer-wide trend."),
        _s("operational_status", "Operational Status", "AGENT_CARDS", ("agentActivity", "tasks"), ("aiQuality", "support"),
           purpose="Recorded agent activity and delivery status. Catalog status is not runtime health."),
        _s("financial_pulse", "Financial Pulse", "TEXT", ("finance",), revenue=True, purpose="Finance facts exactly as supplied."),
        _s("vendor_accountability", "Vendor Accountability", "LIST", ("vendors",), purpose="Vendor commitments and performance."),
        _s("marketing_growth", "Marketing & Growth", "METRIC_GRID", ("marketing",), purpose="Marketing and growth figures."),
        _s("design_status", "Design Status", "PROGRESS", ("productDesign",), purpose="Product and design progress."),
        _s("ceo_notes", "CEO Notes", "TEXT", ("strategicNotes",), purpose="The requester's strategic notes."),
    ),
    "TEAM_CHALLENGES": (
        _s("completed_milestones", "Completed Milestones", "LIST", ("tasks",), ("meetings", "productDesign", "agentActivity"),
           select="completed", purpose="Work completed during the period."),
        _s("ceo_action_items", "CEO Action Items", "DECISION_CARDS", ("actionProposals", "tasks"), ("meetings",),
           select="decisions", purpose="Decisions awaiting the requester and high-priority open work."),
        _s("next_day_decisions", "Next-Day Decisions", "DECISION_CARDS", ("actionProposals",), ("tasks", "meetings"),
           select="proposals", purpose="Proposals that need a decision before the next working day."),
        _s("key_risks", "Key Risks", "LIST", ("tasks", "support", "customers"), ("sales", "finance", "vendors", "sourceAnalyses"),
           select="risks", purpose="High-severity, blocked, or overdue items."),
        _s("strategic_blockers", "Strategic Blockers", "LIST", ("tasks", "strategicNotes"), ("actionProposals",),
           select="blocked", purpose="Blocked work and strategic obstacles."),
        _s("financial_movements", "Financial Movements", "METRIC_GRID", ("finance",), revenue=True, purpose="Finance movements exactly as supplied."),
        _s("operational_metrics", "Operational Metrics", "METRIC_GRID", ("tasks", "agentActivity"), ("support", "aiQuality"),
           purpose="Operational throughput derived only from supplied records."),
        _s("vendor_performance", "Vendor Performance", "LIST", ("vendors",), purpose="Vendor commitments and performance."),
        _s("priority_alignment", "Priority Alignment", "PROGRESS", ("tasks", "strategicNotes"),
           select="open", purpose="How open work lines up with stated priorities."),
        _s("team_accountability", "Team Accountability", "LIST", ("tasks",), ("meetings",),
           select="open", purpose="Open work and who owns it."),
        _s("escalations", "Escalations", "LIST", ("support", "actionProposals"), ("customers", "tasks"),
           select="escalations", purpose="High-severity support issues and failed proposals."),
        _s("ceo_notes", "CEO Notes", "TEXT", ("strategicNotes",), purpose="The requester's strategic notes."),
    ),
    "WEEKLY_REVIEW": (
        _s("executive_summary", "Executive Summary", "TEXT", ("tasks", "meetings", "actionProposals", "agentActivity"), _ALL,
           select="focus", purpose="The week's most important developments across supplied domains."),
        _s("roi_efficiency", "ROI & Efficiency", "METRIC_GRID", ("roi",), ("agentActivity",), purpose="ROI and efficiency figures exactly as supplied."),
        _s("sales_revenue", "Sales & Revenue", "METRIC_GRID", ("sales",), ("customers", "finance"), revenue=True,
           purpose="Customer pipeline and revenue figures exactly as supplied."),
        _s("client_health", "Client Health", "LIST", ("customers", "support"), ("sourceAnalyses",),
           purpose="Customer and support signals; source-level sentiment is not a customer-wide trend."),
        _s("delivery_milestones", "Delivery Milestones", "PROGRESS", ("tasks",), ("meetings", "productDesign"), purpose="Delivery progress."),
        _s("marketing_growth", "Marketing & Growth", "METRIC_GRID", ("marketing",), purpose="Marketing and growth figures."),
        _s("product_creative", "Product & Creative", "LIST", ("productDesign",), purpose="Product and creative work."),
        _s("ai_system_health", "AI System Health", "DONUT", ("aiQuality", "agentActivity"),
           purpose="AI quality and recorded agent activity. Catalog status is not runtime health."),
        _s("financial_movements", "Financial Movements", "METRIC_GRID", ("finance",), revenue=True, purpose="Finance movements exactly as supplied."),
        _s("vendor_performance", "Vendor Performance", "LIST", ("vendors",), purpose="Vendor commitments and performance."),
        _s("strategic_shift", "Strategic Shift", "TEXT", ("strategicNotes",), ("sales", "customers", "marketing"),
           purpose="Changes in strategic direction supported by notes and supplied facts."),
        _s("ceo_notes", "CEO Notes", "TEXT", ("strategicNotes",), purpose="The requester's strategic notes."),
    ),
}


# ---------------------------------------------------------------------------
# Fact index
# ---------------------------------------------------------------------------


def _upper(value: Any) -> str | None:
    return value.strip().upper() if isinstance(value, str) and value.strip() else None


def is_platform_billing(fact: dict[str, Any]) -> bool:
    """Noltra's own subscription billing is not the customer's business revenue (§5.8)."""
    source_type = (_upper(fact.get("sourceType")) or "").replace("-", "_")
    if "PLATFORM" in source_type and any(word in source_type for word in ("SUBSCRIPTION", "BILLING", "PLAN")):
        return True
    data = fact.get("data") if isinstance(fact.get("data"), dict) else {}
    return data.get("platformSubscription") is True or _upper(data.get("revenueScope")) == "PLATFORM" or _upper(data.get("scope")) == "PLATFORM"


@dataclass(frozen=True)
class IndexedFact:
    fact: dict[str, Any]
    group: str
    availability: str

    @property
    def id(self) -> str:
        return self.fact["id"]

    @property
    def data(self) -> dict[str, Any]:
        return self.fact["data"] if isinstance(self.fact.get("data"), dict) else {}


class FactIndex:
    """Citable facts keyed by `Fact.id`. Items of an UNAVAILABLE group are never
    citable: that domain has no authorized data, whatever was sent."""

    def __init__(self, facts: dict[str, Any]) -> None:
        self.availability: dict[str, str] = {}
        self.by_id: dict[str, IndexedFact] = {}
        self._groups: dict[str, list[IndexedFact]] = {}
        self._proposals: dict[str, IndexedFact] = {}
        for group in FACT_GROUPS:
            raw = facts.get(group) or {}
            availability = raw.get("availability", UNAVAILABLE)
            self.availability[group] = availability
            indexed = [] if availability == UNAVAILABLE else [IndexedFact(f, group, availability) for f in raw.get("items", [])]
            self._groups[group] = indexed
            for entry in indexed:
                self.by_id[entry.id] = entry
        # A proposal may be addressed by its Main Backend id in any of these places;
        # the response always uses `canonical_proposal_id`.
        for entry in self._groups["actionProposals"]:
            for candidate in (entry.data.get("proposalId"), entry.data.get("id"), entry.data.get("_id"), entry.fact.get("sourceId")):
                if isinstance(candidate, str) and candidate:
                    self._proposals.setdefault(candidate, entry)

    def group(self, group: str) -> list[IndexedFact]:
        return self._groups.get(group, [])

    def section_availability(self, section: SectionDef) -> str:
        states = {self.availability[g] for g in section.sources}
        if states == {AVAILABLE}:
            return AVAILABLE
        if states == {UNAVAILABLE}:
            return UNAVAILABLE
        return PARTIAL

    def citable_for(self, section: SectionDef) -> dict[str, IndexedFact]:
        return {
            entry.id: entry
            for group in section.citable_groups
            for entry in self._groups.get(group, [])
            if not (section.revenue and is_platform_billing(entry.fact))
        }

    def proposal(self, proposal_id: Any) -> IndexedFact | None:
        return self._proposals.get(proposal_id) if isinstance(proposal_id, str) else None

    @staticmethod
    def proposal_status(entry: IndexedFact) -> str | None:
        return _upper(entry.data.get("status"))

    @staticmethod
    def canonical_proposal_id(entry: IndexedFact) -> str:
        proposal_id = entry.data.get("proposalId")
        return proposal_id if isinstance(proposal_id, str) and proposal_id else entry.fact["sourceId"]


# ---------------------------------------------------------------------------
# Final response validator
# ---------------------------------------------------------------------------


class BriefingContractError(Exception):
    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems[:5]))
        self.problems = problems


def _text_ok(value: Any, limit: int, *, required: bool = True) -> bool:
    if value is None:
        return not required
    return isinstance(value, str) and (bool(value.strip()) or not required) and len(value) <= limit


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def validate_response(response: dict[str, Any], request: dict[str, Any], index: FactIndex) -> list[str]:
    """Every rule the Main Backend applies to a briefing. Returns the violations."""
    problems: list[str] = []
    add = problems.append

    for field in ("jobId", "briefingType"):
        if response.get(field) != request[field]:
            add(f"{field} does not echo the request")
    period = response.get("period") or {}
    for field in ("start", "end", "timezone"):
        if period.get(field) != request["period"][field]:
            add(f"period.{field} does not echo the request")
    if not _text_ok(response.get("summary"), 10_000):
        add("summary must be a non-empty string")
    if response.get("trajectory") not in TRAJECTORIES:
        add("trajectory is invalid")
    confidence = response.get("confidence")
    if not _is_number(confidence) or not 0 <= confidence <= 1:
        add("confidence must be a number in 0..1")

    registry = response.get("sourceRefs")
    registered: set[str] = set()
    if not isinstance(registry, list) or len(registry) > MAX_SOURCE_REFS:
        add(f"sourceRefs must be a list of at most {MAX_SOURCE_REFS}")
        registry = []
    for ref in registry:
        entry = index.by_id.get(ref.get("ref")) if isinstance(ref, dict) else None
        if entry is None:
            add("sourceRefs contains a reference that was not supplied")
            continue
        if ref["ref"] in registered:
            add(f"sourceRefs contains duplicate ref {ref['ref']!r}")
        registered.add(ref["ref"])
        fact = entry.fact
        if (ref.get("sourceType"), ref.get("sourceId"), ref.get("capturedAt")) != (fact["sourceType"], fact["sourceId"], fact["capturedAt"]):
            add(f"sourceRefs entry {ref['ref']!r} does not match the supplied fact")

    def check_refs(refs: Any, where: str, *, available_only: bool = False, allowed: dict[str, IndexedFact] | None = None) -> list[str]:
        if not isinstance(refs, list) or not 1 <= len(refs) <= MAX_ITEM_REFS or not all(isinstance(r, str) for r in refs):
            add(f"{where}.sourceRefs must contain 1..{MAX_ITEM_REFS} fact ids")
            return []
        for ref in refs:
            entry = index.by_id.get(ref)
            if entry is None or (allowed is not None and ref not in allowed):
                add(f"{where} cites an unknown or out-of-scope fact")
            elif available_only and entry.availability != AVAILABLE:
                add(f"{where} cites a fact from a group that is not AVAILABLE")
            if ref not in registered:
                add(f"{where} cites a fact missing from sourceRefs")
        return refs

    metrics = response.get("headlineMetrics")
    if not isinstance(metrics, list) or len(metrics) > MAX_HEADLINE_METRICS:
        add(f"headlineMetrics must be a list of at most {MAX_HEADLINE_METRICS}")
        metrics = []
    for n, metric in enumerate(metrics):
        where = f"headlineMetrics[{n}]"
        if not _text_ok(metric.get("key"), 128) or not _text_ok(metric.get("label"), 300):
            add(f"{where} key/label invalid")
        value, unit = metric.get("value"), metric.get("unit")
        if not (_is_number(value) or isinstance(value, str)):
            add(f"{where}.value must be a string or number")
        if unit not in UNITS or metric.get("direction") not in DIRECTIONS or metric.get("severity") not in SEVERITIES:
            add(f"{where} unit/direction/severity invalid")
        if unit == "COUNT" and _is_number(value) and value == 0:
            add(f"{where} is a zero COUNT headline metric")
        check_refs(metric.get("sourceRefs"), where, available_only=True)

    sections = response.get("sections")
    expected = SECTIONS[request["briefingType"]]
    if not isinstance(sections, list) or [s.get("id") for s in sections if isinstance(s, dict)] != [d.id for d in expected]:
        add("sections must contain every required section exactly once, in order")
        return problems

    for section, definition in zip(sections, expected):
        where = f"sections.{definition.id}"
        if not _text_ok(section.get("title"), 300) or section.get("kind") not in SECTION_KINDS:
            add(f"{where} title/kind invalid")
        availability = section.get("availability")
        if availability not in (AVAILABLE, PARTIAL, UNAVAILABLE):
            add(f"{where}.availability invalid")
        if not _text_ok(section.get("summary"), MAX_SUMMARY_CHARS, required=False):
            add(f"{where}.summary invalid")
        items = section.get("items")
        if not isinstance(items, list) or len(items) > MAX_SECTION_ITEMS:
            add(f"{where}.items must be a list of at most {MAX_SECTION_ITEMS}")
            continue
        if availability == UNAVAILABLE and items:
            add(f"{where} is UNAVAILABLE but has items")
        allowed = index.citable_for(definition)
        for n, item in enumerate(items):
            _validate_item(item, f"{where}.items[{n}]", index, allowed, add, check_refs)
    return problems


def _validate_item(item: dict[str, Any], where: str, index: FactIndex, allowed: dict[str, IndexedFact], add, check_refs) -> None:
    if not _text_ok(item.get("id"), 200) or not _text_ok(item.get("label"), 500):
        add(f"{where} id/label invalid")
    if not _text_ok(item.get("detail"), 5_000, required=False) or not _text_ok(item.get("status"), 100, required=False):
        add(f"{where} detail/status invalid")
    if item.get("severity") not in SEVERITIES:
        add(f"{where}.severity invalid")
    refs = check_refs(item.get("sourceRefs"), where, allowed=allowed)
    has_value, has_unit = "value" in item, "unit" in item
    if has_value != has_unit:
        add(f"{where} value and unit must both exist or both be omitted")
    if has_unit and item["unit"] not in UNITS:
        add(f"{where}.unit invalid")
    if has_value and not (_is_number(item["value"]) or isinstance(item["value"], str)):
        add(f"{where}.value must be a string or number")

    recommendation_only = item.get("recommendationOnly")
    if not isinstance(recommendation_only, bool):
        add(f"{where}.recommendationOnly must be a boolean")
        return
    proposal_id, action = item.get("proposalId"), item.get("proposalAction")
    entry = index.proposal(proposal_id) if proposal_id is not None else None
    if proposal_id is not None and (entry is None or proposal_id != index.canonical_proposal_id(entry)):
        add(f"{where}.proposalId does not match a supplied proposal")
        return
    if entry is not None and entry.id not in refs:
        add(f"{where} does not cite its proposal fact")
    status = index.proposal_status(entry) if entry is not None else None
    if recommendation_only:
        if action is not None:
            add(f"{where} is recommendation-only but has proposalAction")
        if entry is not None and status != CLARIFICATION_STATUS:
            add(f"{where} is recommendation-only but references a proposal that is not NEEDS_CLARIFICATION")
    else:
        if entry is None or action not in PROPOSAL_ACTIONS:
            add(f"{where} is executable but has no valid proposalId/proposalAction")
        elif EXECUTABLE_PROPOSAL_ACTION.get(status or "") != action:
            add(f"{where} proposalAction {action} is not permitted for proposal status {status}")
