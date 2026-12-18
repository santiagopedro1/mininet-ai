"""Deterministic synthetic telemetry; labels never enter model context."""

import json
from pathlib import Path

LABELS = ("no_error", "invalid_forwarding_rule", "capacity_issue", "interface_down")
DEMANDS = (120, 240, 360, 480, 600)


def compact_snapshot(value):
    """Remove duplicate human-readable strings without deriving diagnostic features."""
    if isinstance(value, dict):
        return {key: compact_snapshot(item) for key, item in value.items() if key != "readable"}
    if isinstance(value, list):
        return [compact_snapshot(item) for item in value]
    return value


def dataset_variants(switches: int) -> int:
    """Variants needed to cycle every switch through the fault location."""
    if switches < 1:
        raise ValueError("switches must be at least 1")
    return max(len(DEMANDS), switches)


def make_snapshot(kind: str, variant: int, switches: int = 3,
                  difficulty: str = "simple", topology: str = "chain",
                  seed: int = 27, link_probability: float = .12) -> tuple[dict, dict]:
    if kind not in LABELS:
        raise ValueError("Expected a supported label")
    if switches < 1:
        raise ValueError("switches must be at least 1")
    if variant < 0:
        raise ValueError("variant must be non-negative")
    if difficulty not in ("simple", "medium", "challenging", "mixed"):
        raise ValueError("difficulty must be simple, medium, challenging, or mixed")
    _validate_topology(topology, difficulty, link_probability)
    difficulty = _resolve_difficulty(difficulty, variant, kind)
    if topology == "random":
        from noms27.topology import make_random_snapshot

        return make_random_snapshot(kind, variant, switches, seed, link_probability)
    if difficulty in ("medium", "challenging"):
        from noms27.challenging import make_challenging_snapshot

        return make_challenging_snapshot(kind, variant, switches, medium=difficulty == "medium")
    demand = DEMANDS[variant % len(DEMANDS)]
    fault_switch = variant % switches + 1
    incoming = demand
    switches_data = []
    for number in range(1, switches + 1):
        name = f"s{number}"
        ingress, egress = f"{name}eth1", f"{name}eth2"
        fault = number == fault_switch
        missing = fault and kind == "invalid_forwarding_rule"
        down = fault and kind == "interface_down"
        capacity = demand // 2 if fault and kind == "capacity_issue" else 1000
        offered = 0 if missing else incoming
        transmitted = 0 if down else min(offered, capacity)
        switches_data.append({
            "name": name,
            "interfaces": [
                {"name": ingress, "admin_state": "up", "oper_state": "up",
                 "capacity_mbps": 1000, "rx_mbps": incoming, "tx_mbps": 0,
                 "offered_tx_mbps": 0},
                {"name": egress, "admin_state": "up",
                 "oper_state": "down" if down else "up",
                 "capacity_mbps": capacity, "rx_mbps": 0,
                 "tx_mbps": transmitted, "offered_tx_mbps": offered},
            ],
            "forwarding_rules": [] if missing else [{
                "flow_id": "flow1", "ingress": ingress, "egress": egress,
                "offered_mbps": offered, "forwarded_mbps": transmitted,
                "readable": f"{ingress}->{egress}: {transmitted} Mbps (offered {offered} Mbps)",
            }],
            "unmatched_ingress_mbps": incoming if missing else 0,
        })
        incoming = transmitted
    snapshot = {
        "schema_version": 1,
        "measurement": "steady-state average over 10 seconds; all rates in Mbps",
        "topology": [
            "source->s1eth1",
            *(f"s{i}eth2->s{i + 1}eth1" for i in range(1, switches)),
            f"s{switches}eth2->sink",
        ],
        "traffic_intent": [{"flow_id": "flow1", "source_offered_mbps": demand,
                            "expected_path": [f"s{i}eth1->s{i}eth2"
                                              for i in range(1, switches + 1)]}],
        "switches": switches_data,
        "sink_received_mbps": incoming,
    }
    truth = {"label": kind, "switch": None if kind == "no_error" else f"s{fault_switch}",
             "interface": None if kind in ("no_error", "invalid_forwarding_rule") else f"s{fault_switch}eth2"}
    return snapshot, truth


def _resolve_difficulty(difficulty: str, variant: int, kind: str) -> str:
    """Mixed alternates profiles per sample: 1 simple then 1 challenging."""
    if difficulty == "mixed":
        ordinal = variant * len(LABELS) + LABELS.index(kind)
        return "simple" if ordinal % 2 == 0 else "challenging"
    return difficulty


def _validate_topology(topology: str, difficulty: str, link_probability: float) -> None:
    if topology not in ("chain", "random"):
        raise ValueError("topology must be chain or random")
    if topology == "random" and difficulty != "challenging":
        raise ValueError("random topology requires difficulty challenging")
    if not 0 <= link_probability <= 1:
        raise ValueError("link_probability must be between 0 and 1")


def generate(directory: Path, switches: int = 3, variants: int | None = None,
             difficulty: str = "simple", topology: str = "chain", seed: int = 27,
             link_probability: float = .12) -> None:
    """Interleave classes and use opaque filenames to avoid leaking ground truth."""
    count = dataset_variants(switches) if variants is None else variants
    if count < 1:
        raise ValueError("variants must be at least 1")
    if switches < 1:
        raise ValueError("switches must be at least 1")
    if difficulty not in ("simple", "medium", "challenging", "mixed"):
        raise ValueError("difficulty must be simple, medium, challenging, or mixed")
    _validate_topology(topology, difficulty, link_probability)
    directory.mkdir(parents=True, exist_ok=True)
    targets = [directory / "manifest.json", *(
        directory / "logs" / f"sample_{index:03d}.json"
        for index in range(1, count * len(LABELS) + 1))]
    for target in targets:
        if target.exists():
            raise FileExistsError(f"Refusing to overwrite {target}")
    manifest = []
    for variant in range(count):
        for index, kind in enumerate(LABELS):
            sample_id = f"sample_{variant * len(LABELS) + index + 1:03d}"
            snapshot, truth = make_snapshot(kind, variant, switches, difficulty,
                                            topology, seed, link_probability)
            profile = _resolve_difficulty(difficulty, variant, kind)
            path = directory / "logs" / f"{sample_id}.json"
            path.parent.mkdir(exist_ok=True)
            if path.exists():
                raise FileExistsError(f"Refusing to overwrite {path}")
            path.write_text(json.dumps(snapshot, indent=2) + "\n")
            manifest.append({"id": sample_id, "file": f"logs/{sample_id}.json",
                             "difficulty": profile, **truth})
    path = directory / "manifest.json"
    if path.exists():
        raise FileExistsError(f"Refusing to overwrite {path}")
    path.write_text(json.dumps(manifest, indent=2) + "\n")
