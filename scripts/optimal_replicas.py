"""Estimate replicas from workload rates and configured service capacity."""

import argparse
import csv
import math
import sys
from collections import deque
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]


def load_config(path):
    with path.open(encoding="utf-8") as file:
        config = yaml.safe_load(file)
    if not isinstance(config, dict):
        raise ValueError("Le fichier de configuration doit contenir un objet YAML.")
    if not isinstance(config.get("nodes"), list) or not isinstance(config.get("edges"), list):
        raise ValueError("La configuration doit contenir les listes 'nodes' et 'edges'.")
    return config


def load_workload(path):
    samples = []
    with path.open(encoding="utf-8-sig", newline="") as file:
        for line, row in enumerate(csv.reader(file), 1):
            if not row or all(not value.strip() for value in row):
                continue
            if len(row) < 2:
                raise ValueError(f"{path}, ligne {line}: deux colonnes CSV sont requises.")
            try:
                rate = float(row[1].strip())
            except ValueError as error:
                raise ValueError(f"{path}, ligne {line}: taux d'arrivée invalide.") from error
            if not row[0].strip() or not math.isfinite(rate) or rate < 0:
                raise ValueError(f"{path}, ligne {line}: horodatage ou taux d'arrivée invalide.")
            samples.append((row[0].strip(), rate))
    if not samples:
        raise ValueError(f"Le workload {path} ne contient aucun échantillon.")
    return samples


def resolve_workload(input_name, workload_dir, config_dir):
    path = Path(input_name)
    if path.is_absolute():
        candidates = [path]
    else:
        relative = Path(*path.parts[1:]) if path.parts and path.parts[0].lower() == "workload" else path
        candidates = [workload_dir / relative, config_dir / path]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(f"Workload introuvable : {input_name}")


def prepare_graph(config):
    nodes = {}
    workloads = []
    services = []
    for node in config["nodes"]:
        if not isinstance(node, dict) or not isinstance(node.get("id"), str):
            raise ValueError("Chaque nœud doit avoir un identifiant.")
        node_id = node["id"]
        if node_id in nodes:
            raise ValueError(f"Identifiant de nœud dupliqué : {node_id}.")
        if node.get("type") == "workload":
            workloads.append(node)
        elif node.get("type") == "latency":
            services.append(node)
        else:
            raise ValueError(f"Type de nœud non pris en charge : {node.get('type')}.")
        nodes[node_id] = node
    if not workloads or not services:
        raise ValueError("Le graphe doit contenir des workloads et des services latency.")

    outgoing = {node_id: [] for node_id in nodes}
    indegree = {node_id: 0 for node_id in nodes}
    for edge in config["edges"]:
        source, target = edge.get("from"), edge.get("to")
        if source not in nodes or target not in nodes:
            raise ValueError(f"Arête invalide : {source} -> {target}.")
        try:
            weight = float(edge.get("weight", 1))
        except (TypeError, ValueError) as error:
            raise ValueError(f"Poids invalide sur l'arête {source} -> {target}.") from error
        if not math.isfinite(weight) or weight < 0:
            raise ValueError(f"Poids invalide sur l'arête {source} -> {target}.")
        outgoing[source].append((target, weight))
        indegree[target] += 1

    ready = deque(node_id for node_id, count in indegree.items() if count == 0)
    order = []
    while ready:
        node_id = ready.popleft()
        order.append(node_id)
        for target, _ in outgoing[node_id]:
            indegree[target] -= 1
            if indegree[target] == 0:
                ready.append(target)
    if len(order) != len(nodes):
        raise ValueError("Le graphe contient un cycle.")
    return nodes, workloads, services, outgoing, order


def propagate_arrivals(nodes, services, outgoing, order, workload_rates):
    rates = {node_id: 0.0 for node_id in nodes}
    rates.update(workload_rates)
    for node_id in order:
        for target, weight in outgoing[node_id]:
            rates[target] += rates[node_id] * weight
            if not math.isfinite(rates[target]):
                raise ValueError(f"Taux d'arrivée non fini pour {target}.")
    return {node["id"]: rates[node["id"]] for node in services}


def processing_rate_for(service):
    params = service.get("params")
    value = params.get("processing_rate", params.get("consumption_rate")) if isinstance(params, dict) else None
    try:
        rate = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"Processing rate manquant ou invalide pour {service['id']}.") from error
    if not math.isfinite(rate) or rate <= 0:
        raise ValueError(f"Processing rate invalide pour {service['id']}.")
    return rate


def partition_count_for(service):
    params = service.get("params")
    value = params.get("partitions") if isinstance(params, dict) else None
    try:
        count = int(value)
        numeric_value = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"Nombre de partitions manquant ou invalide pour {service['id']}.") from error
    if isinstance(value, bool) or not math.isfinite(numeric_value) or numeric_value != count or count <= 0:
        raise ValueError(f"Nombre de partitions invalide pour {service['id']}.")
    return count


def replicas_for(arrival_rate, processing_rate, partition_count, service_id, timestamp):
    if arrival_rate <= 0:
        return 0

    rate_per_partition = arrival_rate / partition_count
    partitions_per_replica = processing_rate / rate_per_partition
    nearest_integer = round(partitions_per_replica)
    if math.isclose(partitions_per_replica, nearest_integer, rel_tol=1e-12, abs_tol=1e-12):
        partitions_per_replica = float(nearest_integer)
    max_partitions_per_replica = min(partition_count, math.floor(partitions_per_replica))
    if max_partitions_per_replica < 1:
        raise ValueError(
            f"{timestamp}: la charge par partition de {service_id} "
            f"({rate_per_partition:g} événements/s) dépasse la capacité d'un réplica "
            f"({processing_rate:g} événements/s)."
        )
    return math.ceil(partition_count / max_partitions_per_replica)


def calculate_replica_minutes(counts, interval_ms):
    minutes_per_sample = interval_ms / 60000
    cumulative = 0.0
    totals = []
    for count in counts:
        sample_total = count * minutes_per_sample
        cumulative += sample_total
        totals.append((sample_total, cumulative))
    return totals


def calculate(config, config_path, workload_dir):
    nodes, workloads, services, outgoing, order = prepare_graph(config)
    workload_series = {}
    for node in workloads:
        params = node.get("params")
        if not isinstance(params, dict):
            raise ValueError(f"Paramètres manquants pour {node['id']}.")
        input_name = params.get("input")
        if not input_name:
            raise ValueError(f"Entrée CSV manquante pour {node['id']}.")
        workload_series[node["id"]] = load_workload(
            resolve_workload(input_name, workload_dir, config_path.parent)
        )

    timestamps = [timestamp for timestamp, _ in next(iter(workload_series.values()))]
    for node_id, samples in workload_series.items():
        if [timestamp for timestamp, _ in samples] != timestamps:
            raise ValueError(f"Les timestamps du workload {node_id} ne correspondent pas.")

    intervals = []
    for node in workloads:
        try:
            interval = float(node["params"]["delay_ms"])
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError(f"delay_ms invalide pour {node['id']}.") from error
        if not math.isfinite(interval) or interval <= 0:
            raise ValueError(f"delay_ms invalide pour {node['id']}.")
        intervals.append(interval)
    if any(not math.isclose(value, intervals[0]) for value in intervals[1:]):
        raise ValueError("Les workloads doivent avoir le même delay_ms.")
    interval_ms = intervals[0]
    processing_rates = {service["id"]: processing_rate_for(service) for service in services}
    partition_counts = {service["id"]: partition_count_for(service) for service in services}

    rows = []
    for index, timestamp in enumerate(timestamps):
        workload_rates = {
            node_id: samples[index][1] for node_id, samples in workload_series.items()
        }
        arrivals = propagate_arrivals(nodes, services, outgoing, order, workload_rates)
        row = {
            "timestamp": timestamp,
            "workload_arrival_rate": sum(workload_rates.values()),
        }
        total = 0
        for service in services:
            service_id = service["id"]
            rate = processing_rates[service_id]
            partitions = partition_counts[service_id]
            replicas = replicas_for(arrivals[service_id], rate, partitions, service_id, timestamp)
            row[f"{service_id}_arrival_rate"] = arrivals[service_id]
            row[f"{service_id}_processing_rate"] = rate
            row[f"{service_id}_partitions"] = partitions
            row[f"{service_id}_replicas"] = replicas
            total += replicas
        row["total_replicas"] = total
        rows.append(row)

    minutes = calculate_replica_minutes([row["total_replicas"] for row in rows], interval_ms)
    for row, (sample_total, cumulative) in zip(rows, minutes):
        row["sample_duration_seconds"] = interval_ms / 1000
        row["replica_minutes"] = sample_total
        row["cumulative_replica_minutes"] = cumulative
    return rows, processing_rates


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Estime les réplicas depuis le workload, le graphe et le processing rate configuré."
    )
    parser.add_argument("config", type=Path, help="Fichier .bs.yaml")
    parser.add_argument("--workload-dir", type=Path, default=ROOT / "workload")
    parser.add_argument("-o", "--output", type=Path, help="CSV résultat")
    args = parser.parse_args(argv)

    config_path = args.config.resolve()
    if args.output:
        output_path = args.output.resolve()
    else:
        suffix = ".bs.yaml"
        stem = (
            config_path.name[:-len(suffix)]
            if config_path.name.endswith(suffix)
            else config_path.stem
        )
        output_path = config_path.with_name(f"{stem}-optimal-replicas.csv")
    try:
        rows, processing_rates = calculate(
            load_config(config_path), config_path, args.workload_dir.resolve()
        )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with output_path.open("w", encoding="utf-8", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    except (OSError, ValueError, yaml.YAMLError) as error:
        print(f"Erreur : {error}", file=sys.stderr)
        return 1

    peak = max(row["total_replicas"] for row in rows)
    print("Processing rate configuré (events/s) :")
    for service_id, rate in processing_rates.items():
        print(f"  {service_id}: {rate:.3f}")
    print(f"Maximum de réplicas simultanés : {peak}")
    print(f"Total réplicas-minutes : {rows[-1]['cumulative_replica_minutes']:.6f}")
    print(f"Résultat détaillé : {output_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
