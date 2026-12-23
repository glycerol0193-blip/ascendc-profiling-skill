"""Read Ascend performance reports without a device or CANN installation."""

from .dependencies import dependencies
from .inspect import inspect_report
from .metrics import compare, field_names, metric_summary, read_metrics
from .pipeline import csv_hotspots, gaps, hotspots, selected_events, sync_summary, timeline
from .raw import open_binary, read_raw
from .reports import discover
from .runtime import Query, read_tasks, summarize
from .trace import read_trace
from .visual import blocks

__all__ = [
    "Query",
    "blocks",
    "compare",
    "csv_hotspots",
    "dependencies",
    "discover",
    "field_names",
    "gaps",
    "hotspots",
    "inspect_report",
    "metric_summary",
    "open_binary",
    "read_metrics",
    "read_raw",
    "read_tasks",
    "read_trace",
    "selected_events",
    "summarize",
    "sync_summary",
    "timeline",
]
