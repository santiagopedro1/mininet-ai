"""Multi-flow, time-correlated telemetry with one injected root cause."""

FLOWS = ("flow1", "flow2", "flow3")


def _share(rates: dict[str, int], budget: int) -> dict[str, int]:
    """Proportional service with deterministic integer-Mbps remainder allocation."""
    total = sum(rates.values())
    if total <= budget:
        return dict(rates)
    served = {flow: rate * budget // total for flow, rate in rates.items()}
    for flow in sorted(rates, key=lambda f: (-(rates[f] * budget % total), f)):
        if sum(served.values()) == budget:
            break
        served[flow] += 1
    return served


def make_challenging_snapshot(kind: str, variant: int, switches: int,
                              fault_index: int | None = None, *,
                              medium: bool = False,
                              demand_mbps: int | None = None) -> tuple[dict, dict]:
    # Imported here to keep the baseline generator independent of this profile.
    from noms27.data import DEMANDS

    if demand_mbps is not None and (type(demand_mbps) is not int or demand_mbps < 20
                                    or demand_mbps % 10):
        raise ValueError("demand_mbps must be a multiple of 10 and at least 20")
    demand = DEMANDS[variant % len(DEMANDS)] if demand_mbps is None else demand_mbps
    location = variant % switches + 1 if fault_index is None else fault_index
    subtype = variant % 3
    flows = FLOWS[:2] if medium else FLOWS
    if medium:
        subtype = 0 if kind == "capacity_issue" else 1
    physical_capacity = 4 * demand
    inventory = []
    for number in range(1, switches + 1):
        name = f"s{number}"
        ingress, egress = f"{name}eth1", f"{name}eth2"
        rules = [{"id": f"{name}-r{i + 1}", "priority": 100,
                  "match": {"ingress": ingress, "flow_id": flow},
                  "action": "forward", "egress": egress,
                  "queue": "q1" if flow == "flow3" else "q0"}
                 for i, flow in enumerate(flows)]
        # This matching drop rule never wins; its presence alone is not a fault.
        rules.append({"id": f"{name}-r4", "priority": 1,
                      "match": {"ingress": ingress, "flow_id": "flow1"},
                      "action": "drop"})
        if number == location and kind == "invalid_forwarding_rule":
            if subtype == 0:
                rules = [rule for rule in rules if rule["id"] != f"{name}-r2"]
            elif subtype == 1:
                rules.append({"id": f"{name}-r5", "priority": 200,
                              "match": {"ingress": ingress, "flow_id": "flow2"},
                              "action": "drop"})
            else:
                rules[1]["egress"] = f"{name}eth3"
        for rule in rules:
            destination = rule.get("egress", "DROP")
            rule["readable"] = (f"{ingress}->{destination}: {rule['match']['flow_id']} "
                                f"priority {rule['priority']}")
        queue_limits = {"q0": physical_capacity, "q1": physical_capacity,
                         "q2": 1}  # Unused low-capacity queue is harmless.
        if medium:
            queue_limits = {"q0": physical_capacity}
        capacity = physical_capacity
        if number == location and kind == "capacity_issue":
            if subtype == 0:
                queue_limits["q0"] = demand
            elif subtype == 1:
                capacity = demand
            else:
                queue_limits["q1"] = demand // 4
        inventory.append({"name": name, "forwarding_rules": rules,
                          "egress_capacity_mbps": capacity,
                          "queue_service_limits_mbps": queue_limits})

    windows = []
    for window, multiplier in enumerate((2, 1) if medium else (1, 2, 1)):
        source = dict(zip(flows, (demand * multiplier // 2,
                                  demand * multiplier * 3 // 10,
                                  demand * multiplier // 5)))
        incoming = dict(source)
        observations = []
        for number, switch in enumerate(inventory, 1):
            name = switch["name"]
            ingress, egress = f"{name}eth1", f"{name}eth2"
            # Some failures are absent in the latest window. Never average states.
            down = (kind == "interface_down" and number == location
                    and window == (1, 0, 2)[subtype])
            selected = {}
            for flow in flows:
                matches = [rule for rule in switch["forwarding_rules"]
                           if rule["match"] == {"ingress": ingress, "flow_id": flow}]
                selected[flow] = max(matches, key=lambda r: r["priority"]) if matches else None
            offered = {flow: incoming[flow] if selected[flow]
                       and selected[flow].get("egress") == egress else 0 for flow in flows}
            queued = dict(offered)
            for queue, limit in switch["queue_service_limits_mbps"].items():
                members = {flow: offered[flow] for flow in flows
                           if selected[flow] and selected[flow].get("queue") == queue}
                queued.update(_share(members, limit))
            served = _share(queued, 0 if down else switch["egress_capacity_mbps"])
            collector = {flow: incoming[flow] if selected[flow]
                         and selected[flow].get("egress") == f"{name}eth3" else 0
                          for flow in flows}
            flow_counters = []
            for flow in flows:
                rule = selected[flow]
                forwarded = served[flow] + collector[flow]
                flow_counters.append({
                    "flow_id": flow, "rx_mbps": incoming[flow],
                    "selected_rule_id": rule["id"] if rule else None,
                    "egress": rule.get("egress") if rule else None,
                    "forwarded_mbps": forwarded,
                    "dropped_mbps": incoming[flow] - forwarded,
                    "readable": f"{ingress}->{rule.get('egress', 'DROP') if rule else 'UNMATCHED'}: "
                                f"{forwarded} Mbps (received {incoming[flow]} Mbps)",
                })
            interfaces = []
            for port, rx, tx, load, state, admin, capacity in (
                (1, sum(incoming.values()), 0, 0, "up", "up", physical_capacity),
                (2, 0, sum(served.values()), sum(offered.values()),
                 "down" if down else "up", "up", switch["egress_capacity_mbps"]),
                (3, 0, sum(collector.values()), sum(collector.values()), "up", "up", physical_capacity),
                (4, 0, 0, 0, "down", "down", physical_capacity),
            ):
                interfaces.append({"name": f"{name}eth{port}", "rx_mbps": rx,
                                   "tx_mbps": tx, "offered_tx_mbps": load,
                                   "oper_state": state, "admin_state": admin,
                                   "capacity_mbps": capacity})
            queues = []
            for queue, limit in switch["queue_service_limits_mbps"].items():
                members = [flow for flow in flows if selected[flow]
                           and selected[flow].get("egress") == egress
                           and selected[flow].get("queue") == queue]
                load = sum(offered[flow] for flow in members)
                tx = sum(served[flow] for flow in members)
                queues.append({"id": queue, "interface": egress,
                               "service_limit_mbps": limit, "offered_mbps": load,
                               "tx_mbps": tx, "dropped_mbps": load - tx})
            observations.append({"name": name, "interfaces": interfaces,
                                 "queues": queues, "flows": flow_counters,
                                  "unmatched_ingress_mbps": sum(incoming[f] for f in flows
                                                               if selected[f] is None)})
            incoming = served
        windows.append({"start_seconds": window * 10, "duration_seconds": 10,
                        "source_offered_mbps": source, "sink_received_mbps": incoming,
                        "switches": observations})

    snapshot = {
        "schema_version": 2,
        "measurement": "Three consecutive 10-second windows; all rates in Mbps. "
                       "States apply only within their window; no inter-window buffering. "
                       "Highest priority matching rule wins; a missing match drops traffic. "
                       "Queues share the egress port; service is limited first by queue, then port. "
                       "Rates use proportional integer-Mbps allocation. Classify any fault in any window.",
        "topology": ["source->s1eth1",
                     *(f"s{i}eth2->s{i + 1}eth1" for i in range(1, switches)),
                     f"s{switches}eth2->sink",
                     *(f"s{i}eth3->collector" for i in range(1, switches + 1))],
        "traffic_intent": [{"flow_id": flow, "destination": "sink",
                            "expected_path": [f"s{i}eth1->s{i}eth2" for i in range(1, switches + 1)]}
                            for flow in flows],
        "switches": inventory,
        "telemetry_windows": windows,
    }
    mechanisms = {"invalid_forwarding_rule": ("missing_match", "priority_shadow", "wrong_egress"),
                  "capacity_issue": ("shared_queue", "shared_port", "queue_limit"),
                  "interface_down": ("transient_middle", "transient_first", "transient_last")}
    truth = {"label": kind, "switch": None if kind == "no_error" else f"s{location}",
             "interface": None if kind in ("no_error", "invalid_forwarding_rule") else f"s{location}eth2",
             "mechanism": None if kind == "no_error" else mechanisms[kind][subtype]}
    if medium:
        snapshot["measurement"] = snapshot["measurement"].replace("Three", "Two")
        snapshot["topology"] = [link for link in snapshot["topology"] if "collector" not in link]
        for window in windows:
            for switch in window["switches"]:
                switch["interfaces"] = [port for port in switch["interfaces"]
                                        if not port["name"].endswith("eth3")]
        from noms27.data import compact_snapshot

        snapshot = compact_snapshot(snapshot)
    return snapshot, truth
