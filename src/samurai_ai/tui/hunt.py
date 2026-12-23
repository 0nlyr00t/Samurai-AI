"""The hunt tab: how far the repetitive searches got, and what they found.

Brute force, content discovery and password spraying are long and boring; the
operator asking "how far along is it" used to mean reading the journal. The tab
answers with the plan's own tasks — the only denominator that reliably exists —
and keeps the findings that matter in sight as they land.

Nothing here decides anything: it counts statuses the kernel already holds.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from rich.text import Text

from samurai_ai.domain.graph import NodeKind, NodeState
from samurai_ai.domain.kernel import Finding, FindingStatus
from samurai_ai.domain.scheduling import RankedAction, legacy_hypothesis_score
from samurai_ai.tui.journal import entity_span
from samurai_ai.tui.presentation import fit_cell, progress_bar, status_mark
from samurai_ai.tui.todo import ordered_todo

if TYPE_CHECKING:
    from samurai_ai.domain.kernel import PlanTask


#: category → words that put a task in it (lower-case, matched as substrings)
CATEGORIES: dict[str, tuple[str, ...]] = {
    "brute": ("брутфорс", "bruteforce", "brute force", "brute-force", "hydra", "медуза", "medusa"),
    "fuzz": ("фаззинг", "fuzz", "ffuf", "gobuster", "feroxbuster", "dirb", "словaр", "wordlist"),
    "spray": ("спрей", "spray", "password spray", "перебор паролей", "credential stuffing"),
}

DONE_STATES = {"done", "skipped"}
#: how the findings block orders itself: severity first, then the impact ladder
SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
FINDINGS_LIMIT = 8
#: the stats move slowly: a 3-minute cadence keeps the render cheap
REFRESH_SECONDS = 180


def category_of(title: str) -> str | None:
    """Which hunt category a task title belongs to, if any."""
    lowered = title.lower()
    for key, words in CATEGORIES.items():
        if any(word in lowered for word in words):
            return key
    return None


def tally(tasks: list[PlanTask]) -> dict[str, tuple[int, int]]:
    """(done, total) per category, counting only the tasks that belong to one."""
    counted: dict[str, tuple[int, int]] = {}
    for task in tasks:
        key = category_of(task.title)
        if key is None:
            continue
        done, total = counted.get(key, (0, 0))
        counted[key] = (done + (1 if task.status.value in DONE_STATES else 0), total + 1)
    return counted


def bar(done: int, total: int, width: int = 12) -> str:
    return progress_bar(done, total, width)


def percent(done: int, total: int) -> int:
    return 100 if not total else round(done * 100 / total)


def ranked(findings: list[Finding]) -> list[Finding]:
    """The findings worth showing first: severity, then newest within a severity.

    A dropped finding (false positive, duplicate) leaves the block: it would only
    pad a list the operator reads at a glance.
    """
    live = [
        item
        for item in findings
        if item.status not in (FindingStatus.FALSE_POSITIVE, FindingStatus.DUPLICATE)
    ]
    return sorted(
        live,
        key=lambda item: (SEVERITY_RANK.get(item.severity.value, 9), item.created_at.timestamp()),
        reverse=False,
    )[:FINDINGS_LIMIT]


def _age_of(node: Any) -> str:
    """How long the hypothesis has been open, coarse enough to scan."""
    created = getattr(node, "created_at", None)
    if created is None:
        return ""
    minutes = max(0, int((datetime.now(UTC) - created).total_seconds() // 60))
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    return f"{hours}h" if hours < 24 else f"{hours // 24}d"


def hypothesis_score(title: str, facts: list[str]) -> float:
    """Compatibility view of the old ordinal prior, not a probability."""
    return legacy_hypothesis_score(title, facts)


class HuntController:
    """Rendering for the hunt tab; mixed into the app."""

    app: Any
    _hypothesis_page: int

    if TYPE_CHECKING:
        operation: Any
        kernel: Any
        graph: Any
        execution: Any
        translator: Any

        def paint(self, token: str) -> str: ...
        def _write_dim(self, text: str, *, process: bool = True) -> None: ...
        def query_one(self, *args: Any, **kwargs: Any) -> Any: ...

    def _hunt_tasks(self) -> list[PlanTask]:
        if self.operation is None:
            return []
        plan = self.kernel.get_current_plan(self.operation.id)
        return list(plan.tasks) if plan is not None else []

    def _hunt_findings(self) -> list[Finding]:
        if self.operation is None:
            return []
        return list(self.kernel.kernel.list_findings(self.operation.id))

    def _hunt_lines(self) -> list[str | Text]:
        if self.operation is None:
            return [
                Text(self.translator.t("status.no-operation"), style=self.paint("dim text-dim"))
            ]
        lines: list[str | Text] = [
            Text(self.translator.t("hunt.title-stats"), style=self.paint("bold $accent"))
        ]
        # open items first in their own order, finished ones sunk to the bottom
        for title, status in ordered_todo(list(getattr(self, "_turn_todo", []))):
            mark = {"done": "✓", "in_progress": "▶"}.get(status, "·")
            token = {"done": "success", "in_progress": "risk-mid"}.get(status, "dim text-faint")
            lines.append(Text(f"{mark} {title}", style=self.paint(token)))
        if getattr(self, "_turn_todo", []):
            lines.append(Text())
        counts = tally(self._hunt_tasks())
        if not counts:
            lines.append(
                Text(self.translator.t("hunt.no-searches"), style=self.paint("dim text-dim"))
            )
        for key, (done, total) in sorted(counts.items()):
            lines.append(
                Text.assemble(
                    (f"{self.translator.t(f'hunt.category.{key}')}  ", self.paint("$text")),
                    (bar(done, total), self.paint("$accent")),
                    (f"  {percent(done, total)}%", self.paint("bold $accent")),
                    (f"  {done}/{total}", self.paint("dim text-dim")),
                )
            )
        lines.append(Text())
        lines.append(
            Text(self.translator.t("hunt.title-findings"), style=self.paint("bold $accent"))
        )
        findings = ranked(self._hunt_findings())
        if not findings:
            lines.append(
                Text(self.translator.t("hunt.no-findings"), style=self.paint("dim text-dim"))
            )
        for finding in findings:
            lines.append(
                Text.assemble(
                    (f"{finding.severity.value:<8}", self.paint(f"$risk-{_risk_token(finding)}")),
                    (finding.title, self.paint("$text")),
                    ("  ", ""),
                    entity_span(
                        finding.id, "finding", finding.id, base_style=self.paint("dim text-dim")
                    ),
                )
            )
        lines.append(Text())
        lines.append(
            Text(self.translator.t("hunt.title-hypotheses"), style=self.paint("bold $accent"))
        )
        rows = self._hypothesis_rows()
        if rows:
            lines.append(self._hypothesis_header())
        for row in rows:
            line = Text()
            for part in row[:4]:
                line.append_text(part)
            lines.append(line)
            if len(row) > 4:
                lines.append(row[4])
        if not rows:
            lines.append(
                Text(self.translator.t("hunt.no-hypotheses"), style=self.paint("dim text-faint"))
            )
        lines.append(Text())
        lines.append(
            Text(
                self.translator.t("hunt.details-hint"),
                style=self.paint("dim text-faint"),
            )
        )
        return lines

    def _hypothesis_header(self) -> Text:
        return Text.assemble(
            (fit_cell(self.translator.t("hunt.column.state"), 12), self.paint("bold $accent")),
            (fit_cell(self.translator.t("hunt.column.title"), 56), self.paint("bold $accent")),
            (
                fit_cell(self.translator.t("hunt.column.evidence"), 8, align="right"),
                self.paint("bold $accent-alt"),
            ),
            (
                fit_cell(self.translator.t("hunt.column.age"), 6, align="right"),
                self.paint("bold $text-dim"),
            ),
        )

    _HYPOTHESIS_ORDER = ("running", "open", "paused", "blocked", "done", "exhausted")

    def _hypothesis_rows(self) -> list[list[Text]]:
        """Live hypotheses first, each with its evidence, next test and age.

        The order still uses the class prior × evidence score, but the label is
        qualitative: a percentage from a prior nobody can check reads as more
        certainty than there is.
        """
        if self.operation is None:
            return []
        nodes = list(self.graph.for_operation(self.operation.id))
        facts = [
            node
            for node in nodes
            if node.kind is NodeKind.FACT and node.state is NodeState.CONFIRMED
        ]
        intents = [node for node in nodes if node.kind is NodeKind.INTENT]
        live = {"running", "open"}

        def order_index(node: Any) -> int:
            return (
                self._HYPOTHESIS_ORDER.index(node.state.value)
                if node.state.value in self._HYPOTHESIS_ORDER
                else len(self._HYPOTHESIS_ORDER)
            )

        by_intent = {}
        live_intents = [intent for intent in intents if intent.state.value in live]
        for task_id in sorted({intent.task_id for intent in live_intents}):
            snapshot = self.execution.action_scheduler.rank(
                self.operation.id,
                task_id,
                candidates=[
                    intent for intent in live_intents if intent.task_id == task_id
                ],
            )
            by_intent.update({action.intent_id: action for action in snapshot.actions})
        intents.sort(
            key=lambda node: (
                0 if node.state.value in live else 1,
                -by_intent[node.id].score.total
                if node.id in by_intent and node.state.value in live
                else order_index(node),
                node.id,
            )
        )
        rows: list[list[Text]] = []
        application = getattr(self, "app", None)
        comfortable = getattr(application, "_density", "compact") == "comfortable"
        page_size = 6 if comfortable else 12
        pages = max(1, (len(intents) + page_size - 1) // page_size)
        page = getattr(self, "_hypothesis_page", 0) % pages
        self._hypothesis_page = page
        start = page * page_size
        for node in intents[start : start + page_size]:
            rows.append(self._hypothesis_line(node, facts, by_intent.get(node.id)))
        return rows

    def _hypothesis_line(
        self, node: Any, facts: list[Any], ranked: RankedAction | None = None
    ) -> list[Text]:
        """A compact row; the node inspector holds the full test and evidence."""
        support, refute = self._evidence_for(node, facts)
        mark, token = status_mark(node.state.value)
        evidence = f"+{support}/−{refute}" if support or refute else "—"
        evidence_token = (
            "success" if support > refute else "danger" if refute else "dim text-dim"
        )
        row = [
            Text(
                fit_cell(f"{mark} {node.state.value}", 12),
                style=self.paint("$" + token),
            ),
            entity_span(
                fit_cell(node.text(), 56), "node", node.id, base_style=self.paint("$text")
            ),
            Text(fit_cell(evidence, 8, align="right"), style=self.paint(evidence_token)),
            Text(
                fit_cell(_age_of(node) or "—", 6, align="right"),
                style=self.paint("dim text-dim"),
            ),
        ]
        if getattr(getattr(self, "app", None), "_density", "compact") == "comfortable":
            next_test = str(node.payload.get("next_test") or "—")
            row.append(Text(f"    {next_test[:100]}", style=self.paint("dim text-dim")))
        return row

    def _evidence_for(self, node: Any, facts: list[Any]) -> tuple[int, int]:
        """Confirmed facts the hypothesis produced, split by polarity."""
        yielded = {item.id for item in self.graph.facts_of(node.id)}
        support = refute = 0
        for fact in facts:
            if fact.id not in yielded:
                continue
            if str(fact.payload.get("result") or "") == "negative":
                refute += 1
            else:
                support += 1
        return support, refute

    def refresh_hunt(self) -> None:
        """Re-render the tab if it is the visible pane."""
        refresh_chain = getattr(self, "_refresh_killchain", None)
        if refresh_chain is not None:
            # the same three-minute beat keeps the stage rail honest
            refresh_chain()
        switcher: Any = self.query_one("#views")
        if str(switcher.current or "") != "view-hunt":
            return
        log: Any = self.query_one("#view-hunt")
        log.set_lines(self._hunt_lines())


def _risk_token(finding: Finding) -> str:
    return {
        "critical": "high",
        "high": "high",
        "medium": "mid",
        "low": "low",
        "info": "low",
    }.get(finding.severity.value, "mid")
