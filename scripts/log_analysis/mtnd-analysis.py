import sys
from bisect import bisect_right
import datetime
import math
from pathlib import Path
try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates
    import numpy as np
    import networkx as nx
    from matplotlib.patches import Patch
except ImportError:
    plt = None
    mdates = None
    np = None
    nx = None
    Patch = None
from typing import List, Dict
import re
from datetime import datetime, timedelta, timezone
import json
from collections import defaultdict
import yaml

X_SMALL_SIZE = 10
SMALL_SIZE = 14
MEDIUM_SIZE = 20
BIGGER_SIZE = 26

if plt is not None:
    plt.rc('font', size=SMALL_SIZE)
    plt.rc('axes', titlesize=SMALL_SIZE)
    plt.rc('axes', labelsize=SMALL_SIZE)
    plt.rc('xtick', labelsize=SMALL_SIZE)
    plt.rc('ytick', labelsize=SMALL_SIZE)
    plt.rc('legend', fontsize=SMALL_SIZE)

# ============================================
# CLASSES
# ============================================

class Partition:
    def __init__(self, id, lag=0, arrivalRate={}, processingTime=0.0, processingCount=0.0, latency=0.0, lagRebalancing=0.0):
        self.id = id
        self.lag = lag
        self.arrivalRate = arrivalRate
        self.processingTime = processingTime
        self.processingCount = processingCount
        self.latency = latency
        self.lagRebalancing = lagRebalancing

class Consumer:
    def __init__(self, id, assignedPartitions, dynamicProcessingCapacity=0.0):
        self.id = id
        self.assignedPartitions = assignedPartitions
        self.dynamicProcessingCapacity = dynamicProcessingCapacity

class ConsumerGroup:
    def __init__(self, **consumer_group_data):
        """Store the complete consumer-group payload and keep the derived metrics."""
        self.__dict__.update(consumer_group_data)

        last_up_scale_decision = consumer_group_data.get("lastUpScaleDecision")
        self.lastUpScaleDecision = (
            datetime.strptime(last_up_scale_decision, '%m/%d/%YT%H:%M:%S.%f')
            if last_up_scale_decision not in (None, "N/A")
            else None
        )

        assignment = consumer_group_data.get("assignment", [])
        fup = consumer_group_data.get("fup", 0)
        fdown = consumer_group_data.get("fdown", 0)

        self.assignment = assignment or []
        self.topicPartitions = consumer_group_data.get("topicPartitions", [])
        self.fup = fup
        self.fdown = fdown
        self.upProcessRate = fup * len(self.assignment) * 200
        self.downProcessRate = fdown * len(self.assignment) * 200
        self.upDrainCapacity = fup * len(self.assignment) * 200 * 0.5
        self.downDrainCapacity = fdown * len(self.assignment) * 0.5

class PrometheusData:
    def __init__(
        self,
        timestamp,
        consumerGroup,
        partitionsMetaData,
        consumersMetaData,
        propagatedMetaData,
        avgParentArrivalRate,
        totalExternalArrivalRate,
        totalArrivalRate,
        parentArrivalRate,
        lag,
        maxPropagatedLag,
        avgTotalInputArrivalRate,
        dynamicMaxDrainCapacity,
        dynamicMaxAverageArrivalRate,
        dynamicMinDrainCapacity,
        dynamicMinAverageArrivalRate,
        consumerGroupDynamicProcessingCapacity,
        avgTotalExternalArrivalRate,
        avgLag,
        fallBackMaxDrainCapacity,
        fallBackMaxAverageArrivalRate,
        fallBackMinDrainCapacity,
        fallBackMinAverageArrivalRate,
        wsla,
        dynamicWsla,
        tBudget
    ):
        self.timestamp = timestamp
        self.consumerGroup = consumerGroup
        self.partitionsMetaData = partitionsMetaData
        self.consumersMetaData = consumersMetaData
        self.propagatedMetaData = propagatedMetaData
        self.avgParentArrivalRate = avgParentArrivalRate
        self.totalExternalArrivalRate = totalExternalArrivalRate
        self.totalArrivalRate = totalArrivalRate
        self.parentArrivalRate = parentArrivalRate
        self.lag = lag
        self.maxPropagatedLag = maxPropagatedLag
        self.avgTotalInputArrivalRate = avgTotalInputArrivalRate
        self.dynamicMaxDrainCapacity = dynamicMaxDrainCapacity
        self.dynamicMaxAverageArrivalRate = dynamicMaxAverageArrivalRate
        self.dynamicMinDrainCapacity = dynamicMinDrainCapacity
        self.dynamicMinAverageArrivalRate = dynamicMinAverageArrivalRate
        self.consumerGroupDynamicProcessingCapacity = consumerGroupDynamicProcessingCapacity
        self.avgTotalExternalArrivalRate = avgTotalExternalArrivalRate
        self.avgLag = avgLag
        self.fallBackMaxDrainCapacity = fallBackMaxDrainCapacity
        self.fallBackMaxAverageArrivalRate = fallBackMaxAverageArrivalRate
        self.fallBackMinDrainCapacity = fallBackMinDrainCapacity
        self.fallBackMinAverageArrivalRate = fallBackMinAverageArrivalRate
        self.wsla = wsla
        self.dynamicWsla = dynamicWsla
        self.tBudget = tBudget

class LatencyEvent:
    def __init__(self, insertion_date, latency, partition=None, offset=None, consumer_id=None, process_time=None, event_provider=None):
        self.insertion_date = insertion_date
        self.latency = latency
        self.partition = partition
        self.offset = offset
        self.consumer_id = consumer_id
        self.process_time = process_time
        self.event_provider = event_provider

# ============================================
# GLOBAL VARIABLES
# ============================================

consumer_latency_events = {}  # { group: { uid: [LatencyEvent] } }

# ============================================
# PARSING FUNCTIONS
# ============================================

def _parse_prometheus_json(line, line_number=None):
    marker = "Pulled data from Prometheus :"
    data = line.split(marker, 1)[1]
    json_start = data.find('[')
    json_end = data.rfind(']')
    json_str = data[json_start:json_end+1]
    json_str = json_str.replace("\\", "\"")

    try:
        return json.loads(json_str)
    except json.JSONDecodeError as error:
        source_column = line.find(marker) + len(marker) + json_start + error.pos + 1
        location = (
            f"controller log line {line_number}, column {source_column}"
            if line_number is not None
            else f"input column {source_column}"
        )
        context_start = max(error.pos - 40, 0)
        context_end = min(error.pos + 40, len(json_str))
        context = json_str[context_start:context_end]
        pointer = " " * (error.pos - context_start) + "^"
        raise ValueError(
            f"Invalid Prometheus JSON at {location} "
            f"(JSON line {error.lineno}, column {error.colno}, character {error.pos}): "
            f"{error.msg}\n{context}\n{pointer}"
        ) from error


def pulled_data_from_prometheus(line, line_number=None):
    # Extraction du timestamp de la ligne de log
    log_timestamp_str = line.split(" - ")[0].split("INFO")[0].strip()
    log_timestamp = datetime.strptime(log_timestamp_str, '%Y-%m-%d %H:%M:%S')

    # Extraction de la partie JSON
    data_list = _parse_prometheus_json(line, line_number)

    
    prometheus_data_list = []
    for data in data_list:
        # Parsing des partitions
        partitions = {}
        for partition_key, partition_data in data["partitionsMetaData"].items():
            partition_id = partition_data["partition"]["id"]
            partitions[partition_id] = Partition(
                id=partition_id,
                lag=partition_data["lag"],
                arrivalRate=partition_data["arrivalRate"],
                processingTime=partition_data["processingTime"],
                processingCount=partition_data["processingCount"],
                latency=partition_data["latency"],
                lagRebalancing=partition_data["lagRebalancing"],

            )

        # Parsing des consumers
        consumers = {}
        for consumer_key, consumer_data in data["consumersMetaData"].items():
            consumer_id = consumer_data["consumer"]["id"]
            assigned_partitions = [p["id"] for p in consumer_data["consumer"]["assignedPartitions"]]
            consumers[consumer_id] = Consumer(
                id=consumer_id,
                assignedPartitions=assigned_partitions,
                dynamicProcessingCapacity=consumer_data["dynamicProcessingCapacity"]
            )

        # Parsing du consumerGroup
        consumer_group = ConsumerGroup(**data["consumerGroup"])

        # Création de l'objet PrometheusData
        prometheus_data = PrometheusData(
            timestamp=log_timestamp,
            consumerGroup=consumer_group,
            partitionsMetaData=partitions,
            consumersMetaData=consumers,
            propagatedMetaData=data.get("propagatedMetaData"),
            avgParentArrivalRate=data["avgParentArrivalRate"],
            totalExternalArrivalRate=data["totalExternalArrivalRate"],
            totalArrivalRate=data["totalInputArrivalRate"],
            parentArrivalRate=data["parentArrivalRate"],
            lag=data["lag"],
            maxPropagatedLag=data["totalMaxPropagatedLag"],
            avgTotalInputArrivalRate=data["avgTotalInputArrivalRate"],
            dynamicMaxDrainCapacity=data["dynamicMaxDrainCapacity"],
            dynamicMaxAverageArrivalRate=data["dynamicMaxAverageArrivalRate"],
            dynamicMinDrainCapacity=data["dynamicMinDrainCapacity"],
            dynamicMinAverageArrivalRate=data["dynamicMinAverageArrivalRate"],
            consumerGroupDynamicProcessingCapacity=data["consumerGroupDynamicProcessingCapacity"],
            avgTotalExternalArrivalRate=data["avgTotalExternalArrivalRate"],
            avgLag=data["avgLag"],
            fallBackMaxDrainCapacity=data["fallBackMaxDrainCapacity"],
            fallBackMaxAverageArrivalRate=data["fallBackMaxAverageArrivalRate"],
            fallBackMinDrainCapacity=data["fallBackMinDrainCapacity"],
            fallBackMinAverageArrivalRate=data["fallBackMinAverageArrivalRate"],
            wsla=data["wsla"],
            dynamicWsla=data["dynamicWsla"],
            tBudget=data["tbudget"]
        )
        prometheus_data.rawData = data
        prometheus_data_list.append(prometheus_data)

    return prometheus_data_list

def pulled_data_from_prometheus_for_nb_consumer(line, line_number=None):
    # Extraction du timestamp de la ligne de log
    log_timestamp_str = line.split(" - ")[0].split("INFO")[0].strip()
    log_timestamp = datetime.strptime(log_timestamp_str, '%Y-%m-%d %H:%M:%S')

    # Extraction de la partie JSON
    data_list = _parse_prometheus_json(line, line_number)

    
    prometheus_data_list = []
    
    for data in data_list:
        res = {}
        res["timestamp"] = log_timestamp
        res["name"] = data["consumerGroup"]["consumerName"]
        res["consumer"] = len(data["consumerGroup"]["assignment"])
        res["wsla"] = data["wsla"]
        prometheus_data_list.append(res)
    return prometheus_data_list


def parse_e2e_timestamp(value):
    parsed_date = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed_date.tzinfo is not None:
        parsed_date = parsed_date.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed_date

def format_time_axis(axis):
    locator = mdates.AutoDateLocator(minticks=4, maxticks=8)
    axis.xaxis.set_major_locator(locator)
    axis.xaxis.set_major_formatter(mdates.ConciseDateFormatter(locator))

def normalize_group_name(value):
    compact_name = re.sub(r"[^a-z0-9]", "", value.lower())
    return re.sub(r"group(?=\d+$)", "", compact_name)

def group_for_e2e_origin(node_origin, group_names):
    normalized_origin = normalize_group_name(node_origin)
    matches = [
        group_name
        for group_name in group_names
        if normalize_group_name(group_name) == normalized_origin
    ]
    return matches[0] if len(matches) == 1 else node_origin

def load_latency_events_from_e2e(file_path, group_names):
    global consumer_latency_events
    with open(file_path, "r", encoding="utf-8") as input_file:
        trackers = json.load(input_file).get("data", [])

    for tracker in trackers:
        tracker_id = tracker.get("id")
        for event in tracker.get("events") or []:
            node_origin = event.get("nodeOrigin", "unknown")
            if node_origin == "unknown":
                continue

            group = group_for_e2e_origin(node_origin, group_names)
            consumer_latency_events.setdefault(group, {}).setdefault(node_origin, []).append(
                LatencyEvent(
                    insertion_date=parse_e2e_timestamp(event["timestamp"]),
                    latency=float(event.get("latency", 0)),
                    consumer_id=tracker_id,
                    event_provider=node_origin,
                )
            )

    return trackers

def find_graph_config_file(input_directory):
    config_files = sorted(Path(input_directory).glob("*.bs.yaml"))
    if not config_files:
        raise FileNotFoundError(f"No *.bs.yaml file found in {input_directory}")
    if len(config_files) > 1:
        raise ValueError(f"Expected one *.bs.yaml file in {input_directory}, found {len(config_files)}")

    return config_files[0]

def load_end_to_end_sla(config_file_path):
    with Path(config_file_path).open("r", encoding="utf-8") as config_file:
        config = yaml.safe_load(config_file)
    if not isinstance(config, dict):
        raise ValueError(f"Invalid configuration in {config_file_path}")

    controller = config.get("controller")
    if not isinstance(controller, dict):
        raise ValueError(f"Missing controller configuration in {config_file_path}")
    controller_params = controller.get("params")
    if not isinstance(controller_params, dict):
        raise ValueError(f"Invalid controller.params in {config_file_path}")
    if controller_params.get("wsla_mode") != "e2e":
        return None

    try:
        sla_ms = float(controller_params["wsla"])
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError(f"Missing or invalid controller.params.wsla in {config_file_path}") from error
    if not math.isfinite(sla_ms) or sla_ms < 0:
        raise ValueError(f"controller.params.wsla must be a finite non-negative value in {config_file_path}")

    return sla_ms

def generate_service_graph(graph_file_path):
    if nx is None or Patch is None:
        raise RuntimeError(
            "Service graph generation requires matplotlib and networkx. "
            "Install requirements.txt and retry."
        )

    with Path(graph_file_path).open("r", encoding="utf-8") as graph_file:
        graph_data = yaml.safe_load(graph_file)

    nodes = graph_data["nodes"]
    edges = graph_data["edges"]
    graph = nx.DiGraph()
    graph.add_nodes_from(node["id"] for node in nodes)
    for edge in edges:
        graph.add_edge(edge["from"], edge["to"], weight=edge.get("weight", 1))

    generations = list(nx.topological_generations(graph))
    positions = {}
    for depth, generation in enumerate(generations):
        for index, node_id in enumerate(generation):
            y_position = ((len(generation) - 1) / 2 - index) * 2.5
            positions[node_id] = (depth * 3, y_position)

    node_types = {node["id"]: node.get("type") for node in nodes}
    node_colors = [
        "lightblue" if node_types[node_id] == "latency"
        else "pink" if node_types[node_id] == "workload"
        else "gray"
        for node_id in graph.nodes
    ]

    max_generation_size = max((len(generation) for generation in generations), default=1)
    figure_width = max(12, len(generations) * 3)
    figure_height = max(8, max_generation_size * 2.5)
    figure, axis = plt.subplots(figsize=(figure_width, figure_height))
    nx.draw(
        graph,
        positions,
        ax=axis,
        with_labels=True,
        node_size=6000,
        node_color=node_colors,
        font_size=10,
        font_weight="bold",
        arrowsize=25,
    )
    edge_labels = {
        (source, target): f"BF={data['weight']}"
        for source, target, data in graph.edges(data=True)
    }
    nx.draw_networkx_edge_labels(
        graph,
        positions,
        edge_labels=edge_labels,
        ax=axis,
        font_color="black",
        font_size=10,
    )
    axis.legend(
        handles=[
            Patch(facecolor="pink", label="Workload pod"),
            Patch(facecolor="lightblue", label="Service"),
        ],
        loc="upper right",
    )
    axis.set_title("Graphe des services par profondeur")
    axis.margins(0.15)
    figure.tight_layout()
    output_file = Path(graph_file_path).with_suffix(".png").name
    figure.savefig(output_file, dpi=300, bbox_inches="tight")
    plt.close(figure)
    print(f"➡️ Graphe de services généré : {output_file}")

def get_end_to_end_metrics(trackers, e2e_sla_ms):

    finish_times = []
    durations = []
    sla_values = []
    for tracker in trackers:
        events = tracker.get("events") or []
        if not events:
            continue

        event_times = [parse_e2e_timestamp(event["timestamp"]) for event in events]
        finish_time = max(event_times)
        duration = tracker.get("endToEndDurationMs")
        if duration in (None, 0) and len(event_times) > 1:
            start_time = min(event_times)
            duration = int((finish_time - start_time).total_seconds() * 1000)
        if duration is None:
            continue

        if e2e_sla_ms == 0:
            continue

        finish_times.append(finish_time)
        durations.append(float(duration))
        if e2e_sla_ms is not None:
            sla_values.append(e2e_sla_ms)

    return finish_times, durations, sla_values

def generate_end_to_end_latency_plot(finish_times, durations, sla_values, total_events):
    fig, ax = plt.subplots(figsize=(16, 6))
    ordered_metrics = sorted(zip(finish_times, durations))
    finish_times = [item[0] for item in ordered_metrics]
    durations = [item[1] for item in ordered_metrics]

    ax.scatter(finish_times, durations, alpha=0.3, s=5, color="#5C669F", label="Durée end-to-end")
    if sla_values:
        ax.axhline(sla_values[0], color="red", linestyle="--", label=f"SLA E2E ({sla_values[0]:g} ms)")
    format_time_axis(ax)
    ax.set_xlabel("Heure de fin")
    ax.set_ylabel("Durée end-to-end (ms)")
    ax.set_title("Durée end-to-end par événement")
    ax.grid(True, alpha=0.3)
    if finish_times:
        ax.legend()

    event_summary = (
        f"Événements avec SLA définie : {len(durations)} / {total_events}"
        if sla_values
        else f"Événements : {len(durations)} / {total_events}"
    )
    ax.text(
        0.99,
        0.98,
        event_summary,
        transform=ax.transAxes,
        verticalalignment="top",
        horizontalalignment="right",
        bbox=dict(boxstyle="round", facecolor="white", alpha=0.8),
        fontsize=13,
    )

    fig.autofmt_xdate(rotation=30, ha="right")
    fig.tight_layout()
    plt.savefig("e2e_latency.png", dpi=300, bbox_inches="tight", transparent=True)
    plt.close(fig)

def generate_end_to_end_percentile_plot(durations, sla_values):
    plt.figure(figsize=(16, 6))
    sorted_durations = np.sort(np.asarray(durations, dtype=float))
    cumulative_counts = np.arange(1, len(sorted_durations) + 1)

    plt.plot(sorted_durations, cumulative_counts, label="Événements cumulés")
    plt.xlabel("Durée end-to-end (ms)")
    plt.ylabel("Nombre cumulé d'événements")
    plt.title("Courbe cumulative des événements par durée")
    plt.grid(True, alpha=0.3)

    if len(sorted_durations) > 0:
        for percentile in [50, 90, 95, 99]:
            p = np.percentile(sorted_durations, percentile)
            plt.axvline(p, color="gray", linestyle=":", alpha=0.7, label=f"{percentile}e percentile")

        if sla_values:
            sla_ms = sla_values[0]
            plt.axvline(
                sla_ms,
                color="red",
                linestyle="--",
                alpha=0.8,
                label=f"SLA E2E ({sla_ms:g} ms)",
            )
            events_within_sla = sum(duration <= sla_ms for duration in durations)
            percent_within_sla = events_within_sla / len(durations) * 100
            plt.text(
                0.99,
                0.02,
                f"Sous la SLA : {percent_within_sla:.1f}% ({events_within_sla}/{len(durations)})",
                transform=plt.gca().transAxes,
                verticalalignment="bottom",
                horizontalalignment="right",
                bbox=dict(boxstyle="round", facecolor="white", alpha=0.8),
            )
        plt.legend()

    plt.tight_layout()
    plt.savefig("e2e_percentile_distribution.png", dpi=200, bbox_inches="tight")
    plt.close()

def sort_all_events_by_timestamp():
    for group in consumer_latency_events:
        for uid in consumer_latency_events[group]:
            consumer_latency_events[group][uid] = sorted(
                consumer_latency_events[group][uid],
                key=lambda ev: ev.insertion_date
            )

def get_global_time_bounds():
    all_dates = []

    for group in consumer_latency_events.values():
        for uid, events in group.items():
            for ev in events:
                all_dates.append(ev.insertion_date)

    if not all_dates:
        return None, None

    return min(all_dates), max(all_dates)

def json_default(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, set):
        return sorted(value)
    if hasattr(value, "__dict__"):
        return value.__dict__
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")

def export_analysis_json(output_path,
                         grouped_data, grouped_data_for_nb_consumer,
                         controller_events,
                         min_time, max_time):
    duration = (max_time - min_time).total_seconds() if min_time and max_time else None
    export_data = {
        "analysis_time_range": {
            "start": min_time,
            "end": max_time,
            "duration_seconds": duration,
        },
        "prometheus_data_by_group": grouped_data,
        "consumer_count_samples_by_group": grouped_data_for_nb_consumer,
        "consumer_latency_events": consumer_latency_events,
    }

    with open(output_path, "w", encoding="utf-8") as output_file:
        json.dump(export_data, output_file, indent=2, ensure_ascii=False, default=json_default)

    print(f"JSON export generated: {output_path}")

# ============================================
# CONTROLLER PLOTTING FUNCTIONS
# ============================================

def plot_group_arrival_rate(grouped_data):
    for group_name, data_list in grouped_data.items():
        timestamps = [data.timestamp for data in data_list]
        nb_consumers = [len(data.consumerGroup.assignment) for data in data_list]
        avg_total_arrival_rates_by_nb_assignment = []
        parent_and_external_arrival_rates = []
        dynamic_arrival_rate_capacity_up = []
        dynamic_arrival_rate_capacity_down = []
        for index, data in enumerate(data_list):
            consumer_count = nb_consumers[index - 1] if index > 0 else nb_consumers[index]
            avg_total_arrival_rates_by_nb_assignment.append(data.totalArrivalRate / consumer_count if consumer_count > 0 else 0)
            parent_and_external_arrival_rates.append((data.parentArrivalRate + data.maxPropagatedLag + data.totalExternalArrivalRate) / consumer_count if consumer_count > 0 else 0)
            dynamic_arrival_rate_capacity_up.append(data.dynamicMaxAverageArrivalRate)
            dynamic_arrival_rate_capacity_down.append(data.dynamicMinAverageArrivalRate)

        fig, ax1 = plt.subplots(figsize=(14, 7))
        color_arrival = 'tab:orange'
        ax1.set_xlabel('Time')
        ax1.set_ylabel('Avg Total Arrival Rate per Consumer', color=color_arrival)
        ax1.plot(timestamps, dynamic_arrival_rate_capacity_up, color='red', linestyle='--', label='Up Process Rate')
        ax1.plot(timestamps, dynamic_arrival_rate_capacity_down, color='red', linestyle='--', label='Down Process Rate')
        ax1.plot(timestamps, avg_total_arrival_rates_by_nb_assignment, color=color_arrival, alpha=0.7, marker='', label='Real Arrival Rate measured')
        ax1.plot(timestamps, parent_and_external_arrival_rates, color='tab:blue', alpha=0.7, marker='x', label='Parent + External Arrival Rate calculated')
        ax1.tick_params(axis='y', labelcolor=color_arrival)
        ax1.grid(True)
        ax2 = ax1.twinx()
        color_consumers = 'tab:green'
        ax2.set_ylabel('Number of Consumers', color=color_consumers)
        ax2.step(timestamps, nb_consumers, color=color_consumers, label='Number of Consumers', alpha=.05)
        ax2.fill_between(timestamps, nb_consumers, color=color_consumers, step="pre", alpha=0.05)
        ax2.tick_params(axis='y', labelcolor=color_consumers)
        lines1, labels1 = ax1.get_legend_handles_labels()
        lines2, labels2 = ax2.get_legend_handles_labels()
        ax1.legend(lines1 + lines2, labels1 + labels2, loc='upper left')
        format_time_axis(ax1)
        fig.autofmt_xdate(rotation=30, ha="right")
        plt.title(f"Avg Total Arrival Rate per Consumer over Time — Consumer Group: {group_name}")
        fig.tight_layout()
        filename = f"avg_total_arrival_rate_per_consumer_group_{group_name}.png"
        plt.savefig(filename)
        plt.close()

        print(f"➡️ Graphique généré : {filename}")

def plot_group_drain(grouped_data):
    for group_name, data_list in grouped_data.items():
        timestamps = [data.timestamp for data in data_list]
        nb_consumers = [len(data.consumerGroup.assignment) for data in data_list]
        avg_drain_demand = []
        avg_lag = []

        dynamic_drain_capacity_up = []
        dynamic_drain_capacity_down = []
        for index, data in enumerate(data_list):
            consumer_count = nb_consumers[index - 1] if index > 0 else nb_consumers[index]
            avg_drain_demand.append(sum(p.lag + p.lagRebalancing + data.tBudget * data.avgTotalInputArrivalRate for p in data.partitionsMetaData.values()) / consumer_count if consumer_count > 0 else 0)
            dynamic_drain_capacity_up.append(data.dynamicMaxDrainCapacity)
            dynamic_drain_capacity_down.append(data.dynamicMinDrainCapacity)
            avg_lag.append(data.avgLag * len(data.partitionsMetaData) / consumer_count if consumer_count > 0 else 0)

        fig, ax1 = plt.subplots(figsize=(14, 7))
        color_arrival = 'tab:orange'
        ax1.set_xlabel('Time')
        ax1.set_ylabel('Avg Total Drain Demand per Consumer', color=color_arrival)
        ax1.plot(timestamps, dynamic_drain_capacity_up, color='red', linestyle='--', label='Avg Up Allowed Demand')
        ax1.plot(timestamps, dynamic_drain_capacity_down, color='red', linestyle='--', label='Avg Down Allowed Demand')
        ax1.plot(timestamps, avg_drain_demand, color=color_arrival, marker='x', label='Total Drain Demand measured')
        ax1.plot(timestamps, avg_lag, color='tab:blue', marker='x', label='Avg Lag measured')
        ax1.tick_params(axis='y', labelcolor=color_arrival)
        ax1.grid(True)
        ax2 = ax1.twinx()
        color_consumers = 'tab:green'
        ax2.set_ylabel('Number of Consumers', color=color_consumers)
        ax2.step(timestamps, nb_consumers, color=color_consumers, label='Number of Consumers', alpha=.05)
        ax2.fill_between(timestamps, nb_consumers, color=color_consumers, step="pre", alpha=0.05)
        ax2.tick_params(axis='y', labelcolor=color_consumers)
        lines1, labels1 = ax1.get_legend_handles_labels()
        lines2, labels2 = ax2.get_legend_handles_labels()
        ax1.legend(lines1 + lines2, labels1 + labels2, loc='upper left')
        format_time_axis(ax1)
        fig.autofmt_xdate(rotation=30, ha="right")
        plt.title(f"Avg Drain Demand per Consumer over Time — Consumer Group: {group_name}")
        fig.tight_layout()
        filename = f"avg_total_drain_demand_per_consumer_group_{group_name}.png"
        plt.savefig(filename)
        plt.close()

def plot_group_metrics(grouped_data):
    for group_name, data_list in grouped_data.items():
        # Préparation des données
        timestamps = []
        total_lag = []
        arrival_rates = []
        parent_arrival_rates = []
        consumer_counts = []
        upProcessRates = []
        downProcessRates = []
        upLagCapacities = []
        downLagCapacities = []

        for data in data_list:
            # Lag cumulé (somme des lags de toutes les partitions)
            lag_sum = sum(p.lag for p in data.partitionsMetaData.values())
            # Arrival rate (moyenne des arrivalRate de toutes les partitions)
            arrival_rate_sum = 0.
            for p in data.partitionsMetaData.values() :
                arrival_rate_sum += sum(a for a in p.arrivalRate.values())
            # Nombre de consommateurs (nombre de clés dans consumersMetaData)
            consumer_count = len(data.consumersMetaData)

            timestamps.append(data.timestamp)
            total_lag.append(lag_sum)
            arrival_rates.append(arrival_rate_sum)
            parent_arrival_rates.append(data.parentArrivalRate)
            consumer_counts.append(consumer_count)
            upProcessRates.append(data.consumerGroup.upProcessRate)
            downProcessRates.append(data.consumerGroup.downProcessRate)
            upLagCapacities.append(data.consumerGroup.upDrainCapacity)
            downLagCapacities.append(data.consumerGroup.downDrainCapacity)

        # Création du graphique
        fig, ax1 = plt.subplots(figsize=(14, 7))

        # Axe 1 : Lag cumulé
        color_lag = 'tab:blue'
        ax1.set_xlabel('Time')
        ax1.set_ylabel('Total Lag', color=color_lag)
        ax1.plot(timestamps, total_lag, color=color_lag, marker='o', label='Total Lag')
        ax1.tick_params(axis='y', labelcolor=color_lag)
        ax1.grid(True)

        # Axe 2 : Arrival Rate
        ax2 = ax1.twinx()
        color_arrival = 'tab:orange'
        ax2.set_ylabel('Arrival Rate (sum)', color=color_arrival)
        ax2.plot(timestamps, arrival_rates, color=color_arrival, marker='x', label='Arrival Rate')
        ax2.fill_between(timestamps, upProcessRates, downProcessRates, color=color_arrival, alpha=0.1)
        ax2.tick_params(axis='y', labelcolor=color_arrival)

        # Axe 3 : Nombre de consommateurs
        ax3 = ax1.twinx()
        color_consumers = 'tab:green'
        ax3.spines['right'].set_position(('outward', 120))
        ax3.set_ylabel('Consumer Count', color=color_consumers)
        ax3.set_ylim(-.5, max(consumer_counts) + 0.5)
        ax3.step(timestamps, consumer_counts, color=color_consumers, label='Consumer Count', alpha=.05)
        ax3.fill_between(timestamps, consumer_counts, color=color_consumers, step="pre", alpha=0.05)
        ax3.tick_params(axis='y', labelcolor=color_consumers)

        # Légende combinée
        lines1, labels1 = ax1.get_legend_handles_labels()
        lines2, labels2 = ax2.get_legend_handles_labels()
        lines3, labels3 = ax3.get_legend_handles_labels()
        ax1.legend(lines1 + lines2 + lines3, labels1 + labels2 + labels3, loc='upper left')

        # Formatage de l'axe X (dates)
        ax1.xaxis.set_major_formatter(mdates.DateFormatter('%Y-%m-%d %H:%M'))
        plt.xticks(rotation=45)
        plt.title(f"Metrics over Time — Consumer Group: {group_name}")
        fig.tight_layout()

        # Sauvegarde du graphique
        filename = f"metrics_consumer_group_{group_name}.png"
        plt.savefig(filename)
        plt.close()

        print(f"➡️ Graphique généré : {filename}")

def plot_decision_timeline(prometheus_except):
    timestamps = [entry["timestamp"] for entry in prometheus_except]
    exceptions = [entry["exception"] for entry in prometheus_except]
    plt.figure(figsize=(14, 5))
    plt.yticks([0, 1], ['No Exception', 'Exception'])
    plt.fill_between(timestamps, exceptions, color='red', step="pre", alpha=0.1)
    plt.xlabel('Time')
    plt.title('Timeline of MetricResultEmptyException Occurrences')
    plt.grid(True)
    plt.savefig("metric_result_empty_exception_timeline.png")
    
    plt.close()

    print(f"➡️ Graphique généré : metric_result_empty_exception_timeline.png")

# ============================================
# CONSUMER PLOTTING FUNCTIONS
# ============================================

def plot_latency_by_consumer(min_time, max_time):
    """
    Produit un graphe unique :
    - une courbe par consumer (peut être mélangé entre groupes)
    """

    plt.figure(figsize=(14, 7))

    for group, uids in consumer_latency_events.items():
        for uid, events in uids.items():
            dates = [ev.insertion_date for ev in events]
            lat = [ev.latency for ev in events]

            plt.plot(
                dates,
                lat,
                marker=".",
                linestyle="-",
                label=f"{group}:{uid}"
            )

    plt.xlabel("Time")
    plt.ylabel("Latency (ms)")
    plt.title("Latency over time per E2E event source")
    plt.grid(True)
    plt.legend()
    plt.xlim(min_time, max_time)
    plt.gcf().autofmt_xdate()

    plt.savefig("latency_by_consumer.png")
    plt.close()

    print("➡️ Graphique généré : latency_by_consumer.png")

def prefab_nb_consumers_over_time(grouped_data_for_nb_consumer):
    """
    Produit un graphe unique :
    - courbe en escalier du nombre de consommateurs actifs (axe secondaire, échelle adaptée) pour chaque groupe
    """
    
    results = {}

    plt.figure(figsize=(14, 7))

    for group, samples in grouped_data_for_nb_consumer.items():
        ordered_samples = sorted(samples, key=lambda sample: sample["timestamp"])
        step_times = [sample["timestamp"] for sample in ordered_samples]
        step_counts = [sample["consumer"] for sample in ordered_samples]

        plt.step(
            step_times,
            step_counts,
            where='post',
            label=f'Group {group}',
            linewidth=2
        )
        
        results[group] = (step_times, step_counts)

    plt.xlabel("Time")
    plt.ylabel("Number of consumers")
    plt.title("Number of active consumers over time per group")
    plt.grid(True)
    plt.legend()
    plt.xlim(min_time, max_time)
    plt.gcf().autofmt_xdate()

    plt.savefig("nb_consumers_over_time.png")
    plt.close()

    print("➡️ Graphique généré : nb_consumers_over_time.png")
    return results

def plot_processing_rate_by_group(grouped_data):
    for group_name, data_list in grouped_data.items():
        timestamps = [data.timestamp for data in data_list]
        fallback_processing_rates = [data.consumerGroupDynamicProcessingCapacity for data in data_list]

        plt.figure(figsize=(14, 7))
        plt.plot(timestamps, fallback_processing_rates, label='Up Process Rate', color='green')
        plt.xlabel('Time')
        plt.ylabel('Processing Rate (events/s)')
        plt.title(f"Processing Rates over Time — Consumer Group: {group_name}")
        plt.grid(True)
        plt.legend()
        plt.xlim(min(timestamps), max(timestamps))
        plt.gcf().autofmt_xdate()
        filename = f"processing_rate_group_{group_name}.png"
        plt.savefig(filename)
        plt.close()

        print(f"➡️ Graphique généré : {filename}")

def calculate_replica_minutes(samples, min_time, max_time):
    if min_time is None or max_time is None or max_time <= min_time:
        return 0

    ordered_samples = sorted(samples, key=lambda sample: sample[0])
    replica_minutes = 0

    for index, (sample_time, consumer_count) in enumerate(ordered_samples):
        interval_end = (
            ordered_samples[index + 1][0]
            if index + 1 < len(ordered_samples)
            else max_time
        )
        interval_start = max(sample_time, min_time)
        interval_end = min(interval_end, max_time)

        if interval_end > interval_start:
            replica_minutes += max(consumer_count, 0) * (
                interval_end - interval_start
            ).total_seconds() / 60

    return replica_minutes

def plot_latency_by_group(waiting_scale, di, min_time, max_time, grouped_data, nb_consumers_per_group=None):
    """
    Produit un graphe par groupe :
    - courbe de latence fusionnée de tous les consumers du groupe
    - courbe en escalier du nombre de consommateurs actifs (axe secondaire, échelle adaptée)
    - traits rouges pour les downscale, verts pour les upscale
    """


    for group, uids in consumer_latency_events.items():
        all_events = []
        for uid, events in uids.items():
            all_events.extend(events)
        all_events = sorted(all_events, key=lambda ev: ev.insertion_date)


        wsla_samples = []
        for data in grouped_data.get(group, []):
            try:
                wsla_value = float(data.dynamicWsla) * 1000
            except (TypeError, ValueError):
                continue
            wsla_samples.append((data.timestamp, wsla_value))
        wsla_samples.sort(key=lambda sample: sample[0])
        wsla_timestamps = [sample[0] for sample in wsla_samples]
        wsla_values = [sample[1] for sample in wsla_samples]

        total_events = len(all_events)
        events_with_wsla = []
        for event in all_events:
            wsla_index = bisect_right(wsla_timestamps, event.insertion_date) - 1
            if wsla_index >= 0:
                events_with_wsla.append((event, wsla_values[wsla_index]))
        count_high = sum(event.latency > wsla for event, wsla in events_with_wsla)
        count_within_wsla = len(events_with_wsla) - count_high
        percent_within_wsla = (
            count_within_wsla / len(events_with_wsla) * 100
            if events_with_wsla
            else None
        )
        processing_capacity_samples = []
        for data in grouped_data.get(group, []):
            try:
                capacity = float(data.consumerGroupDynamicProcessingCapacity)
            except (TypeError, ValueError):
                continue
            if np.isfinite(capacity):
                processing_capacity_samples.append((data.timestamp, capacity))
        processing_capacity_samples.sort(key=lambda sample: sample[0])
        processing_capacity_values = [
            capacity for _, capacity in processing_capacity_samples
        ]
        mean_processing = (
            sum(processing_capacity_values) / len(processing_capacity_values)
            if processing_capacity_values
            else None
        )
        mean_wsla = (
            sum(wsla_values) / len(wsla_values)
            if wsla_values
            else None
        )

        uid_start_times = {}
        uid_end_times = {}
        for uid, events in uids.items():
            if events:
                uid_start_times[uid] = min(e.insertion_date for e in events)
                uid_end_times[uid] = max(e.insertion_date for e in events)

        all_change_times = []
        for uid, start in uid_start_times.items():
            all_change_times.append((start, 'start', uid))
        for uid, end in uid_end_times.items():
            all_change_times.append((end, 'end', uid))
        all_change_times.sort()

        active_uids = set()
        change_points = []
        for time, typ, uid in all_change_times:
            if typ == 'start':
                active_uids.add(uid)
            else:
                active_uids.discard(uid)
            change_points.append((time, len(active_uids)))

        dates = [ev.insertion_date for ev in all_events]
        latencies = [ev.latency for ev in all_events]

        step_times = [p[0] for p in change_points]
        step_counts = [p[1] for p in change_points]

        fig = plt.figure(figsize=(16, 8))
        grid = fig.add_gridspec(
            2,
            1,
            height_ratios=[5, 1.15],
        )
        ax1 = fig.add_subplot(grid[0, 0])
        footer_grid = grid[1, 0].subgridspec(
            1,
            4,
            width_ratios=[1.1, 1.1, 1.7, 1.55],
            wspace=0.2,
        )
        wsla_ax = fig.add_subplot(footer_grid[0, 0])
        replicas_ax = fig.add_subplot(footer_grid[0, 1])
        details_ax = fig.add_subplot(footer_grid[0, 2])
        legend_ax = fig.add_subplot(footer_grid[0, 3])
        for footer_ax in (wsla_ax, replicas_ax, details_ax, legend_ax):
            footer_ax.set_xlim(0, 1)
            footer_ax.set_ylim(0, 1)
            footer_ax.axis("off")

        replica_samples = [
            (data.timestamp, len(data.consumerGroup.assignment))
            for data in grouped_data.get(group, [])
        ]
        total_replicas_minute = calculate_replica_minutes(
            replica_samples,
            min_time,
            max_time,
        )

        color_latency = '#5C669F'
        ax1.set_xlabel("Time")
        ax1.set_ylabel("Latency (ms)", color=color_latency)
        ax1.plot(dates, latencies, marker=".", linestyle="-", color=color_latency, label='Latency', alpha=0.5)
        if wsla_timestamps:
            ax1.step(
                wsla_timestamps,
                wsla_values,
                where='post',
                color='red',
                linestyle='--',
                label='wsla',
            )
        ax1.tick_params(axis='y', labelcolor=color_latency)
        ax1.grid(True)
        ax1.set_xlim(min_time, max_time)
        fig.autofmt_xdate()

        ax2 = ax1.twinx()
        if(nb_consumers_per_group and group in nb_consumers_per_group):
            nb_cons_timestamps = [data["timestamp"] for data in nb_consumers_per_group[group]]
            nb_cons_size = [data["size"] for data in nb_consumers_per_group[group]]
            color_consumers = 'tab:green'
            ax2.set_ylabel("Number of consumers", color=color_consumers)
            ax2.step(nb_cons_timestamps, nb_cons_size, where='post', color=color_consumers, alpha=0.7, label='Active consumers', linewidth=2)
            ax2.tick_params(axis='y', labelcolor=color_consumers)

            min_consumers = - 0.5
            max_consumers = max(nb_cons_size) + 0.5
            ax2.set_ylim(min_consumers, max_consumers)
            ax2.set_xlim(min_time, max_time)

        fig.suptitle(f"Latency and Consumer Count over time — Group: {group}", y=0.98)


        fig.subplots_adjust(
            left=0.09,
            right=0.97,
            bottom=0.06,
            top=0.91,
            hspace=0.18,
        )

        metric_cells = [
            (
                wsla_ax,
                f"{percent_within_wsla:.1f}%" if percent_within_wsla is not None else "n/a",
                "Within WSLA",
            ),
            (
                replicas_ax,
                f"{total_replicas_minute:,.1f}",
                "Replica minutes",
            ),
        ]
        for metric_ax, value, label in metric_cells:
            metric_ax.text(
                0.8,
                0.73,
                value,
                transform=metric_ax.transAxes,
                fontsize=22,
                fontweight="bold",
                verticalalignment="top",
                horizontalalignment="center",
            )
            metric_ax.text(
                0.8,
                0.43,
                label,
                transform=metric_ax.transAxes,
                fontsize=14,
                verticalalignment="top",
                horizontalalignment="center",
            )

        detail_lines = [
            (
                "Mean WSLA ",
                f" {mean_wsla:,.1f}ms" if mean_wsla is not None else " n/a",
            ),
            (
                "Process Rate ",
                f" {mean_processing:,.1f} events/s" if mean_processing is not None else " n/a",
            ),
            ("Total events ", f" {total_events:,}"),
        ]
        for index, (label, value) in enumerate(detail_lines):
            y = 0.78 - index * 0.28
            details_ax.text(
                0.4,
                y,
                f"{label}: {value}",
                transform=details_ax.transAxes,
                fontsize=14,
                verticalalignment="center",
                horizontalalignment="left",
            )

        lines1, labels1 = ax1.get_legend_handles_labels()
        lines2, labels2 = ax2.get_legend_handles_labels()
        legend = legend_ax.legend(
            lines1 + lines2,
            labels1 + labels2,
            loc="center right",
            frameon=False,
            fontsize=10,
        )

        filename = f"latency_and_consumers_group_{group}.png"
        plt.savefig(filename, transparent=True)

        ax3 = ax1.twinx()
        timestamps = np.array([e["timestamp"] for e in waiting_scale])
        values = np.array([e["waiting"] for e in waiting_scale])
        ax3.fill_between(timestamps, values, color="red", step="post", alpha=0.1, label="Controller waiting")
        ax3.axes.get_yaxis().set_visible(False)
        ax3.set_xlim(min_time, max_time)

        ax4 = ax1.twinx()
        timestamps = np.array([e["timestamp"] for e in di])
        values = np.array([e["sleep"] for e in di])
        ax4.fill_between(timestamps, values, color="orange", step="post", alpha=0.1, label="Controller sleeping")
        ax4.axes.get_yaxis().set_visible(False)
        ax4.set_xlim(min_time, max_time)


        lines3, labels3 = ax3.get_legend_handles_labels()
        lines4, labels4 = ax4.get_legend_handles_labels()
        legend.remove()
        legend_ax.legend(
            lines1 + lines2 + lines3 + lines4,
            labels1 + labels2 + labels3 + labels4,
            loc="center right",
            frameon=False,
            fontsize=10,
        )
        legend_ax.legend(
            lines1 + lines3 + lines4,
            labels1 + labels3 + labels4,
            loc="center right",
            frameon=False,
            fontsize=10,
        )

        filename = f"latency_and_consumers_group_{group}_sleep_wait_time.png"
        plt.savefig(filename)
        plt.close()

        print(f"➡️ Graphique généré : {filename}")

def plot_events_by_wsla(min_time, max_time, wsla_threshold=500, nb_consumers_per_group=None):
    """
    Produit un graphe par groupe :
    - Histogramme du nombre d'événements par tranche de latence (WSLA_LOCAL)
    - Lignes de seuil : rouge (200), orange (180), bleu (80)
    - Courbe du nombre de consommateurs actifs (axe secondaire)
    """
    for group, uids in consumer_latency_events.items():
        all_events = []
        for uid, events in uids.items():
            all_events.extend(events)
        all_events = sorted(all_events, key=lambda ev: ev.insertion_date)

        current_time = min_time
        step = timedelta(seconds=(wsla_threshold / 1000))

        step_times = []
        step_counts = []

        while current_time < max_time:
            next_time = current_time + step
            count = sum(1 for ev in all_events if current_time <= ev.insertion_date < next_time)
            step_times.append(current_time)
            step_counts.append(count)
            current_time = next_time

        fig, ax1 = plt.subplots(figsize=(16, 6))
        ax1.plot(step_times, step_counts, color='lightblue', alpha=0.7, label='Event count')
        ax1.set_xlabel("Time")
        ax1.set_ylabel("Number of Events")
        ax1.grid(True)
        ax1.set_xlim(min_time, max_time)
        fig.autofmt_xdate()

        fig.tight_layout()
        filename = f"events_by_wsla_group_{group}.png"
        plt.savefig(filename)
        plt.close()

        print(f"➡️ Graphique généré : {filename}")

def plot_nbconsumer(grouped_data, nb_cons_controller_decision_taked):
    """
    Crée un graphe par groupe de consommateurs, affichant :
    - Le nombre de consommateurs rapporté par le controller
    - Le nombre de consommateurs choisis par le controller
    """

    for group_name, data_list in grouped_data.items():
        controller_timestamps = [data["timestamp"] for data in data_list]
        controller_consumer_counts = [data["consumer"] for data in data_list]

        decision_timestamp = []
        decision_count = []
        if group_name in nb_cons_controller_decision_taked:
            decision_timestamp = [data["timestamp"] for data in nb_cons_controller_decision_taked[group_name]]
            decision_count = [data["size"] for data in nb_cons_controller_decision_taked[group_name]]
            
        fig, ax = plt.subplots(figsize=(16, 6))

        if controller_timestamps:
            ax.step(controller_timestamps, controller_consumer_counts, where='post', color='tab:blue', alpha=0.7, label='Nombre de consommateurs (controller)')
        if decision_timestamp:
            ax.step(decision_timestamp, decision_count, where='post', color='tab:green', alpha=0.7, label='Nombre de consommateurs choisis (controller)')

        ax.set_ylim(bottom=0)
        ax.legend(loc='upper left')
        plt.title(f"Évolution du nombre de consommateurs — Groupe : {group_name}")
        plt.xlabel("Temps")
        plt.ylabel("Nombre de consommateurs")
        fig.tight_layout()

        filename = f"consumers_comparison_group_{group_name}.png"
        plt.savefig(filename, dpi=200, bbox_inches='tight')
        plt.close()

        print(f"➡️ Graphique généré : {filename}")

# ============================================
# MAIN
# ============================================


if __name__ == "__main__":
    graph_generation = "--graph-generation" in sys.argv or "-gg" in sys.argv
    input_paths = [
        argument for argument in sys.argv[1:]
        if argument not in ("--graph-generation", "-gg")
    ]
    if len(input_paths) < 2:
        print("Usage: python mtnd-analysis.py <export-e2e-analyze.json> <controller_logs.txt> [-gg|--graph-generation]")
        sys.exit(1)

    e2e_file_path = input_paths[0]
    ctrl_file_path = input_paths[1]
    output_path = "mtnd-analysis-results.json"

    if graph_generation and plt is None:
        sys.exit("Graph generation requires matplotlib, numpy, and networkx. Install requirements.txt and retry.")
    graph_config_path = (
        find_graph_config_file(Path(e2e_file_path).resolve().parent)
        if graph_generation
        else None
    )
    e2e_sla_ms = load_end_to_end_sla(graph_config_path) if graph_generation else None

    # ========== PARSE CONTROLLER LOGS ==========
    print(f"📖 Reading controller logs from {ctrl_file_path}")
    
    prometheus_data_list = []
    prometheus_data_for_nb_consumer = []
    prometheus_except = []
    controller_waiting_scale_time = []
    di_time = []
    nb_cons_controller_decision_taked = {}

    with open(ctrl_file_path, 'r') as file:
        for line_number, line in enumerate(file, start=1):
            if "Pulled data from Prometheus" in line:
                log_timestamp_str = line.split(" - ")[0].split("INFO")[0].strip()
                log_timestamp = datetime.strptime(log_timestamp_str, '%Y-%m-%d %H:%M:%S')
                prometheus_data_list.append(pulled_data_from_prometheus(line, line_number))
                prometheus_data_for_nb_consumer.append(
                    pulled_data_from_prometheus_for_nb_consumer(line, line_number)
                )
                prometheus_except.append({"timestamp": log_timestamp, "exception": 0})
            elif "MetricResultEmptyException" in line:
                log_timestamp_str = line.split(" - ")[0].split("WARN")[0].strip()
                log_timestamp = datetime.strptime(log_timestamp_str, '%Y-%m-%d %H:%M:%S')
                prometheus_except.append({"timestamp": log_timestamp, "exception": 1})
            elif "Waiting consumers group" in line:
                log_timestamp_str = line.split(" - ")[0].split("INFO")[0].strip()
                log_timestamp = datetime.strptime(log_timestamp_str, '%Y-%m-%d %H:%M:%S')
                controller_waiting_scale_time.append({"timestamp": log_timestamp, "waiting": 1})
            elif "Sleeping for" in line:
                log_timestamp_str = line.split(" - ")[0].split("INFO")[0].strip()
                log_timestamp = datetime.strptime(log_timestamp_str, '%Y-%m-%d %H:%M:%S')
                sleep_time = float(line.split('Sleeping for ')[1].split(" millisecond")[0])
                controller_waiting_scale_time.append({"timestamp": log_timestamp, "waiting": 0})
                di_time.append({"timestamp": log_timestamp, "sleep": 1})
                di_time.append({"timestamp": log_timestamp + timedelta(milliseconds=sleep_time), "sleep": 0})
            elif "INFO  AdminComponent:66 -  - Deployment" in line:
                log_timestamp_str = line.split(" - ")[0].split("INFO")[0].strip()
                log_timestamp = datetime.strptime(log_timestamp_str, '%Y-%m-%d %H:%M:%S')
                controller_waiting_scale_time.append({"timestamp": log_timestamp, "waiting": 0})
                di_time.append({"timestamp": log_timestamp, "sleep": 0})
            elif "AssignmentComponent" in line:
                log_timestamp_str = line.split("INFO")[0].strip()
                log_timestamp = datetime.strptime(log_timestamp_str, '%Y-%m-%d %H:%M:%S')
                info_cons_gr = line.split("Decision for ")[1].split(" : ")
                name_gr = info_cons_gr[0]
                size_gr = int(info_cons_gr[1])
                if(name_gr not in nb_cons_controller_decision_taked):
                    nb_cons_controller_decision_taked[name_gr] = []

                nb_cons_controller_decision_taked.get(name_gr).append({"timestamp": log_timestamp, "size": size_gr})

    # ========== GROUP DATA ==========
    grouped_data = defaultdict(list)
    for all_data in prometheus_data_list:
        for data in all_data:
            group_name = data.consumerGroup.name
            grouped_data[group_name].append(data)
    for group_name in grouped_data:
        grouped_data[group_name].sort(key=lambda x: x.timestamp)
    
    grouped_data_for_nb_consumer = defaultdict(list)
    for all_data in prometheus_data_for_nb_consumer:
        for data in all_data:
            group_name = data["name"]
            grouped_data_for_nb_consumer[group_name].append(data)
    for group_name in grouped_data_for_nb_consumer:
        grouped_data_for_nb_consumer[group_name].sort(key=lambda x: x["timestamp"])

    print(f"📖 Reading E2E events from {e2e_file_path}")
    trackers = load_latency_events_from_e2e(e2e_file_path, grouped_data.keys())
    

    # ========== PREPARE TIME BOUNDS ==========
    min_time, max_time = get_global_time_bounds()
    sort_all_events_by_timestamp()

    controller_waiting_scale_time.sort(key=lambda x: x["timestamp"])
    di_time.sort(key=lambda x: x["timestamp"])
    for group in nb_cons_controller_decision_taked:
        nb_cons_controller_decision_taked[group].sort(key=lambda x: x["timestamp"])

    controller_events = {
        "metric_result_empty_exceptions": prometheus_except,
        "waiting_scale": controller_waiting_scale_time,
        "sleep_intervals": di_time,
        "assignment_decisions": nb_cons_controller_decision_taked,
    }
    export_analysis_json(
        output_path,
        grouped_data,
        grouped_data_for_nb_consumer,
        controller_events,
        min_time,
        max_time,
    )

    if graph_generation:
        print("\nGenerating graphs...")
        generate_service_graph(graph_config_path)
        finish_times, durations, sla_values = get_end_to_end_metrics(
            trackers,
            e2e_sla_ms,
        )
        generate_end_to_end_latency_plot(
            finish_times,
            durations,
            sla_values,
            len(trackers),
        )
        generate_end_to_end_percentile_plot(durations, sla_values)
        prefab_nb_consumers_over_time(grouped_data_for_nb_consumer)
        plot_nbconsumer(
            grouped_data_for_nb_consumer,
            nb_cons_controller_decision_taked,
        )

        plot_latency_by_group(
            controller_waiting_scale_time,
            di_time,
            min_time,
            max_time,
            grouped_data,
            nb_consumers_per_group=nb_cons_controller_decision_taked,
        )
        plot_decision_timeline(prometheus_except)
        plot_latency_by_consumer(min_time, max_time)
        plot_events_by_wsla(
            min_time,
            max_time,
            nb_consumers_per_group=nb_cons_controller_decision_taked,
        )
        plot_group_arrival_rate(grouped_data)
        plot_group_drain(grouped_data)
        plot_processing_rate_by_group(grouped_data)
        print("All graphs generated successfully.")
