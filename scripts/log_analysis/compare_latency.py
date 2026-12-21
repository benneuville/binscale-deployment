#!/usr/bin/env python3
"""Generate per-node latency plots with common axes for two experiments."""

import argparse
import json
import math
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt


@dataclass
class Experiment:
    label: str
    path: Path
    events_by_group: dict[str, dict[str, list[tuple[datetime, float]]]]
    wsla_by_group: dict[str, list[tuple[datetime, float]]]
    start: datetime
    end: datetime


def parse_timestamp(value: Any, context: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{context}: expected an ISO timestamp string")

    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError(f"{context}: invalid ISO timestamp {value!r}") from error

    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(timezone.utc)


def load_experiment(path: Path, label: str) -> Experiment:
    with path.open("r", encoding="utf-8") as input_file:
        analysis = json.load(input_file)

    if not isinstance(analysis, dict):
        raise ValueError(f"{path}: expected a JSON object at the root")

    raw_events = analysis.get("consumer_latency_events")
    if not isinstance(raw_events, dict):
        raise ValueError(f"{path}: missing or invalid 'consumer_latency_events'")

    events_by_group: dict[str, dict[str, list[tuple[datetime, float]]]] = {}
    all_timestamps: list[datetime] = []
    for group, nodes in raw_events.items():
        if not isinstance(nodes, dict):
            raise ValueError(f"{path}: invalid node data for group {group!r}")

        group_events: dict[str, list[tuple[datetime, float]]] = {}
        for node, events in nodes.items():
            if not isinstance(events, list):
                raise ValueError(
                    f"{path}: invalid events for group {group!r}, node {node!r}"
                )

            node_events: list[tuple[datetime, float]] = []
            for index, event in enumerate(events):
                context = (
                    f"{path}: group {group!r}, node {node!r}, event {index}"
                )
                if not isinstance(event, dict):
                    raise ValueError(f"{context}: expected a JSON object")

                timestamp = parse_timestamp(event.get("insertion_date"), context)
                try:
                    latency = float(event["latency"])
                except (KeyError, TypeError, ValueError) as error:
                    raise ValueError(f"{context}: invalid or missing latency") from error
                if not math.isfinite(latency):
                    raise ValueError(f"{context}: latency must be finite")

                node_events.append((timestamp, latency))
                all_timestamps.append(timestamp)

            if node_events:
                group_events[node] = sorted(node_events, key=lambda event: event[0])

        if group_events:
            events_by_group[group] = group_events

    if not all_timestamps:
        raise ValueError(f"{path}: no latency events found")

    raw_prometheus = analysis.get("prometheus_data_by_group")
    if not isinstance(raw_prometheus, dict):
        raise ValueError(f"{path}: missing or invalid 'prometheus_data_by_group'")

    wsla_by_group: dict[str, list[tuple[datetime, float]]] = {}
    for group, samples in raw_prometheus.items():
        if not isinstance(samples, list):
            raise ValueError(f"{path}: invalid Prometheus samples for group {group!r}")

        wsla_samples: list[tuple[datetime, float]] = []
        for index, sample in enumerate(samples):
            if not isinstance(sample, dict):
                raise ValueError(
                    f"{path}: invalid Prometheus sample {index} for group {group!r}"
                )
            try:
                wsla_ms = float(sample["dynamicWsla"]) * 1000
            except (KeyError, TypeError, ValueError):
                continue
            if not math.isfinite(wsla_ms):
                continue

            context = f"{path}: WSLA sample {index} for group {group!r}"
            timestamp = parse_timestamp(sample.get("timestamp"), context)
            wsla_samples.append((timestamp, wsla_ms))

        if wsla_samples:
            wsla_by_group[group] = sorted(wsla_samples, key=lambda sample: sample[0])

    for group in events_by_group:
        if group not in wsla_by_group:
            raise ValueError(f"{path}: no valid local WSLA samples for group {group!r}")

    time_range = analysis.get("analysis_time_range", {})
    if not isinstance(time_range, dict):
        raise ValueError(f"{path}: invalid 'analysis_time_range'")

    start_value = time_range.get("start")
    end_value = time_range.get("end")
    start = (
        parse_timestamp(start_value, f"{path}: analysis_time_range.start")
        if start_value is not None
        else min(all_timestamps)
    )
    end = (
        parse_timestamp(end_value, f"{path}: analysis_time_range.end")
        if end_value is not None
        else max(all_timestamps)
    )
    if end < start:
        raise ValueError(f"{path}: analysis time range ends before it starts")

    return Experiment(label, path, events_by_group, wsla_by_group, start, end)


def safe_name(value: str) -> str:
    result = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._")
    return result or "node"


def shared_axis_limits(
    group: str,
    node: str,
    experiments: list[Experiment],
) -> tuple[float, float, float]:
    values: list[float] = []
    max_elapsed_minutes = 0.0

    for experiment in experiments:
        node_events = experiment.events_by_group.get(group, {}).get(node)
        if not node_events:
            continue

        node_wsla = experiment.wsla_by_group[group]
        node_timestamps = [
            timestamp for timestamp, _ in node_events
        ] + [
            timestamp for timestamp, _ in node_wsla
        ]
        values.extend(latency for _, latency in node_events)
        values.extend(wsla for _, wsla in node_wsla)
        max_elapsed_minutes = max(
            max_elapsed_minutes,
            (experiment.end - experiment.start).total_seconds() / 60,
            max(
                (timestamp - experiment.start).total_seconds() / 60
                for timestamp in node_timestamps
            ),
        )

    if max_elapsed_minutes <= 0:
        max_elapsed_minutes = 1.0

    y_min = min(0.0, min(values))
    y_max = max(values)
    y_padding = max((y_max - y_min) * 0.05, abs(y_max) * 0.05, 1.0)
    return max_elapsed_minutes, y_min, y_max + y_padding


def plot_node_experiment(
    group: str,
    node: str,
    experiment: Experiment,
    experiments: list[Experiment],
) -> Path:
    events = experiment.events_by_group[group][node]
    wsla_samples = experiment.wsla_by_group[group]
    x_max, y_min, y_max = shared_axis_limits(group, node, experiments)

    event_minutes = [
        (timestamp - experiment.start).total_seconds() / 60
        for timestamp, _ in events
    ]
    latencies = [latency for _, latency in events]
    wsla_minutes = [
        (timestamp - experiment.start).total_seconds() / 60
        for timestamp, _ in wsla_samples
    ]
    wsla_values = [value for _, value in wsla_samples]

    figure, axis = plt.subplots(figsize=(14, 6))
    axis.plot(
        event_minutes,
        latencies,
        marker=".",
        linestyle="-",
        linewidth=1,
        markersize=4,
        alpha=0.7,
        label="Latency",
    )
    axis.step(
        wsla_minutes,
        wsla_values,
        where="post",
        color="red",
        linestyle="--",
        label="Local SLA",
    )
    axis.set_xlim(0, x_max)
    axis.set_ylim(y_min, y_max)
    axis.set_xlabel("Elapsed time (minutes)")
    axis.set_ylabel("Latency (ms)")
    axis.set_title(f"{experiment.label} — {group} — Node: {node}")
    axis.grid(True, alpha=0.3)
    axis.legend()
    figure.tight_layout()

    output_name = (
        f"latency_{safe_name(experiment.label)}_"
        f"{safe_name(group)}_{safe_name(node)}.png"
    )
    output_path = experiment.path.parent / output_name
    try:
        figure.savefig(output_path, dpi=200, bbox_inches="tight")
    finally:
        plt.close(figure)
    return output_path


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Generate a separate latency and local-SLA plot for each node "
            "in each of two experiments, using common axes for comparison."
        )
    )
    parser.add_argument("experiment1", type=Path, help="first results JSON")
    parser.add_argument("experiment2", type=Path, help="second results JSON")
    args = parser.parse_args()

    paths = [args.experiment1.resolve(), args.experiment2.resolve()]
    labels = [path.parent.name or path.stem for path in paths]
    if labels[0] == labels[1]:
        labels = [f"{labels[0]} (1)", f"{labels[1]} (2)"]

    try:
        experiments = [
            load_experiment(path, label)
            for path, label in zip(paths, labels)
        ]
        for experiment in experiments:
            for group, nodes in experiment.events_by_group.items():
                for node in nodes:
                    output_path = plot_node_experiment(
                        group,
                        node,
                        experiment,
                        experiments,
                    )
                    print(f"Generated: {output_path}")
    except (OSError, ValueError) as error:
        parser.error(str(error))

    return 0


if __name__ == "__main__":
    sys.exit(main())
