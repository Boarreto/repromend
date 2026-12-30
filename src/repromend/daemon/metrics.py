# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.
"""Prometheus text exposition (0.0.4) for daemon observability.

Exposes only low-cardinality operational metrics (incident counts by status,
running/waiting healing cycles, and monthly LLM token consumption) and never
includes file paths, error messages, event IDs, or fingerprints as labels.
"""

import re

PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

_SAFE_LABEL = re.compile(r"^[a-z0-9_]{1,40}$")


def _safe_status(status: str) -> str:
    cleaned = str(status).strip().lower()
    return cleaned if _SAFE_LABEL.fullmatch(cleaned) else "unknown"


def render_prometheus_metrics(
    *,
    incidents_by_result: dict[str, int],
    cycles_running: int,
    cycles_waiting: int,
    tokens_prompt_month: int,
    tokens_completion_month: int,
) -> str:
    """Format operational daemon counters/gauges in Prometheus text format."""
    sanitized: dict[str, int] = {}
    for raw_status, count in incidents_by_result.items():
        label = _safe_status(raw_status)
        sanitized[label] = sanitized.get(label, 0) + max(0, int(count))

    running = max(0, int(cycles_running))
    waiting = max(0, int(cycles_waiting))
    prompt_tokens = max(0, int(tokens_prompt_month))
    completion_tokens = max(0, int(tokens_completion_month))
    total_tokens = prompt_tokens + completion_tokens

    lines: list[str] = [
        "# HELP repromend_incidents Stored incidents by result status.",
        "# TYPE repromend_incidents gauge",
    ]
    for result, count in sorted(sanitized.items()):
        lines.append(f'repromend_incidents{{result="{result}"}} {count}')

    lines.extend(
        [
            "# HELP repromend_cycles_running Healing or audit cycles currently running.",
            "# TYPE repromend_cycles_running gauge",
            f"repromend_cycles_running {running}",
            "# HELP repromend_cycles_waiting Healing or audit cycles waiting for a slot.",
            "# TYPE repromend_cycles_waiting gauge",
            f"repromend_cycles_waiting {waiting}",
            "# HELP repromend_tokens_used_month Total LLM tokens used in the current UTC month.",
            "# TYPE repromend_tokens_used_month gauge",
            f"repromend_tokens_used_month {total_tokens}",
            "# HELP repromend_tokens_used_month_by_kind LLM tokens used this month by token kind.",
            "# TYPE repromend_tokens_used_month_by_kind gauge",
            f'repromend_tokens_used_month_by_kind{{kind="prompt"}} {prompt_tokens}',
            f'repromend_tokens_used_month_by_kind{{kind="completion"}} {completion_tokens}',
        ]
    )
    return "\n".join(lines) + "\n"
