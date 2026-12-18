"""Seeded UDP iperf flow matrices and iperf output parsing."""

from __future__ import annotations

import random
import re
from typing import Any

from .model import FlowSpec
from .topology import FatTree

DEFAULT_IPERF_PORT = 5201

# iperf v2 <=2.0 echoed a delivery count on the client, but every v2 build also
# prints a diagnostic of the form ``1 datagrams received out-of-order`` after
# the interval table. That number counts out-of-order *events*, not traffic:
# reading it as delivery scored a 48k-datagram flow as a single packet.
_REPORT_DATAGRAMS = re.compile(
    r"(\d+)\s+datagrams received(?!\s+out[-\s]of[-\s]order)"
)
_REPORT_SENT = re.compile(r"Sent\s+(\d+)\s+datagrams")
# iperf v2's "Lost/Total Datagrams" column, e.g. ``0/53501 (0%)``. The
# lookbehind rejects the jitter/lost form ``0.997/29500 (0.99%)``, where a
# float precedes the slash and the second number is a loss count, not a total.
_REPORT_LOST_TOTAL = re.compile(
    r"(?<![\d.])(\d+)\s*/\s*(\d+)\s*\(\s*\d+(?:\.\d+)?\s*%\)"
)
# ``0.0000-50.0009 sec``: the reporting interval, which is the honest divisor
# for packets/second. Wall-clock runtime is longer than iperf's own window by
# the startup and teardown slack and would understate throughput.
_REPORT_INTERVAL = re.compile(
    r"(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)\s+sec\b"
)


def _datagram_column(text: str) -> tuple[int, int, str] | None:
    """Widest ``Lost/Total`` pair in a report, with the line it came from."""
    best: tuple[int, int, str] | None = None
    for line in text.splitlines():
        match = _REPORT_LOST_TOTAL.search(line)
        if not match:
            continue
        lost, total = int(match.group(1)), int(match.group(2))
        if total and (best is None or total > best[1]):
            best = (lost, total, line)
    return best


def parse_skew(text: str | None) -> tuple[int, float] | None:
    """Parse ``POD:RATIO`` into ``(pod, ratio)``; empty/None disables skew.

    Kept separate from ``traffic_matrix`` so the batch sweep and the runner
    validate the same syntax before either touches the fabric.
    """
    if text is None or not text.strip():
        return None
    pod_text, separator, ratio_text = text.strip().partition(":")
    if not separator:
        raise ValueError(f"skew must be POD:RATIO, e.g. 3:0.7; got {text!r}")
    try:
        pod = int(pod_text)
        ratio = float(ratio_text)
    except ValueError as error:
        raise ValueError(
            f"skew must be POD:RATIO, e.g. 3:0.7; got {text!r}"
        ) from error
    if pod < 0:
        raise ValueError(f"skew pod must be >= 0; got {pod}")
    if not 0.0 <= ratio <= 1.0:
        raise ValueError(f"skew ratio must be within [0, 1]; got {ratio:g}")
    return pod, ratio


def _pair_cross_access(
    tree: FatTree,
    senders: list[str],
    receivers: list[str],
    rng: random.Random,
) -> list[str]:
    """Order ``receivers`` so no pair shares an access switch.

    Greedy assignment over a shuffled remaining pool: with at most ``k/2``
    hosts behind any access switch, a sender almost always has most of the
    pool available, so this is linear in practice and never silently returns
    a same-access pair.
    """
    remaining = list(receivers)
    rng.shuffle(remaining)
    paired: list[str] = []
    for sender in senders:
        access = tree.hosts[sender].access
        options = [
            index
            for index, receiver in enumerate(remaining)
            if tree.hosts[receiver].access != access
        ]
        if not options:
            raise RuntimeError("could not pair every flow across access switches")
        paired.append(remaining.pop(options[rng.randrange(len(options))]))
    return paired


def traffic_matrix(
    tree: FatTree,
    n_flows: int,
    rate_mbps: float,
    seed: int,
    *,
    skew_pod: int | None = None,
    skew_ratio: float = 0.0,
) -> list[FlowSpec]:
    """Deterministic flow matrix with distinct hosts and disjoint endpoints.

    Mirrors the paper's setup: concurrent UDP flows between hosts attached to
    different access switches across the fabric. Uniform-random pairs make
    every hash-based policy look identical, so ``skew_pod``/``skew_ratio``
    send about that fraction of receivers into one pod: its aggregation ingress
    saturates while a load-aware policy can still route around it. The realized
    fraction is capped by the pod's host count, because endpoints stay
    disjoint. With no skew the original draw is used unchanged.
    """
    host_names = sorted(tree.hosts, key=lambda name: int(name[1:]))
    required = 2 * n_flows
    if required > len(host_names):
        raise ValueError(
            f"topology has {len(host_names)} hosts; not enough for "
            f"{n_flows} flows with disjoint endpoints"
        )
    if skew_pod is not None and not 0.0 <= skew_ratio <= 1.0:
        raise ValueError(f"skew ratio must be within [0, 1]; got {skew_ratio:g}")
    if skew_pod is None or skew_ratio <= 0:
        rng = random.Random(seed)
        for _attempt in range(100):
            shuffled = list(host_names)
            rng.shuffle(shuffled)
            senders = shuffled[:n_flows]
            receivers = shuffled[n_flows : required]
            rng.shuffle(receivers)
            if all(
                tree.hosts[sender].access != tree.hosts[receiver].access
                for sender, receiver in zip(senders, receivers, strict=True)
            ):
                break
        else:
            raise RuntimeError("could not draw a different-access-switch matrix")
    else:
        if not 0 <= skew_pod < tree.pods:
            raise ValueError(
                f"skew pod {skew_pod} is outside this topology's "
                f"0..{tree.pods - 1} pods"
            )
        target = [name for name in host_names if tree.hosts[name].pod == skew_pod]
        elsewhere = [
            name for name in host_names if tree.hosts[name].pod != skew_pod
        ]
        rng = random.Random(seed)
        for _attempt in range(100):
            # Draw the skewed receivers first: taking senders first would eat
            # into the pod's host budget and under-deliver a ratio the pod can
            # actually support.
            skewed_count = min(round(skew_ratio * n_flows), len(target))
            receivers = rng.sample(target, skewed_count)
            unavailable = set(receivers)
            senders = rng.sample(
                [name for name in host_names if name not in unavailable],
                n_flows,
            )
            chosen = set(senders) | unavailable
            uniform_pool = [name for name in elsewhere if name not in chosen]
            if len(uniform_pool) < n_flows - skewed_count:
                continue
            receivers += rng.sample(uniform_pool, n_flows - skewed_count)
            try:
                receivers = _pair_cross_access(
                    tree, senders, receivers, rng
                )
            except RuntimeError:
                continue
            break
        else:
            raise RuntimeError("could not draw a different-access-switch matrix")
    return [
        FlowSpec(
            flow_id=f"f{index + 1}",
            sender=sender,
            receiver=receiver,
            port=DEFAULT_IPERF_PORT + index,
            rate_mbps=rate_mbps,
        )
        for index, (sender, receiver) in enumerate(
            zip(senders, receivers, strict=True)
        )
    ]


def iperf_server_command(
    port: int, report_interval: float | None = None
) -> list[str]:
    command = ["iperf", "-s", "-u", "-p", str(port)]
    if report_interval is not None:
        command += ["-i", f"{report_interval:g}"]
    return command


def iperf_client_command(
    server_ip: str,
    port: int,
    rate_mbps: float,
    duration_seconds: int,
    report_interval: float | None = None,
) -> list[str]:
    # Without an explicit interval, iperf prints one summary over the whole
    # run. The measurement phase asks for per-second lines instead so the raw
    # evidence keeps the time series behind the aggregate.
    interval = duration_seconds if report_interval is None else report_interval
    return [
        "iperf",
        "-c",
        server_ip,
        "-u",
        "-b",
        f"{rate_mbps:g}M",
        "-p",
        str(port),
        "-t",
        str(duration_seconds),
        "-i",
        f"{interval:g}",
    ]


def _divisor(line: str, fallback: float) -> tuple[float, float | None]:
    """Reporting interval named on ``line`` as ``(seconds_to_divide_by, interval)``.

    iperf stamps each summary with its own window (``0.0000-50.0009 sec``),
    which is the honest divisor for packets/second: wall-clock runtime also
    counts startup and the inter-flow stagger, and understated smoke-002's
    throughput by ~2%. Falls back to the caller's runtime when absent.
    """
    match = _REPORT_INTERVAL.search(line) if line else None
    if not match:
        return fallback, None
    seconds = float(match.group(2)) - float(match.group(1))
    if 0 < seconds <= 10 * max(fallback, 1.0):
        return seconds, seconds
    return fallback, None


def _measurement(
    delivered: int | None,
    offered: int | None,
    divisor_seconds: float,
    sources: dict[str, Any],
    interval_seconds: float | None = None,
) -> dict:
    """Assemble the per-flow measurement record.

    Missing reports yield ``parsed=False`` and zero throughput so broken
    trials stay visible instead of silently scoring 0.
    """
    common = {
        "deliveredPackets": delivered,
        "offeredPackets": offered,
        "ppsDivisorSeconds": divisor_seconds,
        "intervalSeconds": interval_seconds,
        **sources,
    }
    if delivered is None or not offered:
        return {
            "parsed": False,
            "deliveredPps": 0.0,
            "offeredPps": 0.0,
            "lossFraction": None,
            **common,
        }
    return {
        "parsed": True,
        **common,
        "deliveredPps": delivered / divisor_seconds,
        "offeredPps": offered / divisor_seconds,
        "lossFraction": 1.0 - delivered / offered,
    }


def parse_iperf_client_report(text: str, duration_seconds: int) -> dict:
    """Extract delivered/offered UDP datagrams from an iperf v2 client report.

    iperf v2 <=2.0 printed ``M datagrams received`` on the client; 2.2.x prints
    only ``Sent N datagrams`` and defers loss statistics to the server report,
    so the caller should fall back to ``parse_iperf_server_report``. What 2.2.x
    does echo is ``N datagrams received out-of-order``, a diagnostic whose N
    counts events rather than traffic; it is deliberately not matched here.
    """
    delivered: int | None = None
    total: int | None = None
    delivered_line = ""
    for line in text.splitlines():
        if delivered is None and (match := _REPORT_DATAGRAMS.search(line)):
            delivered, delivered_line = int(match.group(1)), line
        if total is None and (match := _REPORT_SENT.search(line)):
            total = int(match.group(1))
    divisor, interval = _divisor(delivered_line, float(duration_seconds))
    return _measurement(
        delivered,
        total,
        divisor,
        {
            "deliveredSource": "client" if delivered is not None else None,
            "offeredSource": "client" if total else None,
        },
        interval,
    )


def parse_iperf_server_report(text: str, duration_seconds: int) -> dict:
    """Extract delivered datagrams from an iperf v2 *server* report.

    The server owns the receive-side counter: ``Jitter Lost/Total Datagrams``
    -> ``0/53501 (0%)`` means 53501 datagrams arrived out of 53501 expected.
    Offered load is the server's own total here, which under-reports anything
    lost before the server saw it; ``combine_reports`` prefers the client's
    ``Sent`` count when both sides are available.
    """
    column = _datagram_column(text)
    if column is None:
        delivered, offered, line = None, None, ""
    else:
        lost, offered, line = column
        delivered = offered - lost
    divisor, interval = _divisor(line, float(duration_seconds))
    return _measurement(
        delivered,
        offered,
        divisor,
        {
            "deliveredSource": "server" if delivered is not None else None,
            "offeredSource": "server" if offered else None,
        },
        interval,
    )


def combine_reports(client: dict, server: dict, duration_seconds: int) -> dict:
    """Join the two sides of one iperf flow into a single measurement.

    Delivered comes from the receive side: the server's ``Lost/Total`` column
    when the server report parsed, and only then the client's own count. The
    client can only report what came back at the sender, which for a
    unidirectional UDP flow is not traffic at all, so it must never outrank a
    server report that actually parsed. Offered comes from the client's
    transmitted count so that drops on the way in still show up as loss.
    Throughput is divided by the reporting interval of the side that supplied
    ``delivered``.
    """
    from_server = server["deliveredPackets"] is not None
    side = server if from_server else client
    delivered = side["deliveredPackets"]
    offered = client["offeredPackets"] or server["offeredPackets"]
    interval = side["intervalSeconds"]
    result = _measurement(
        delivered,
        offered,
        interval or float(duration_seconds),
        {
            "deliveredSource": side["deliveredSource"],
            "offeredSource": (
                client["offeredSource"]
                if client["offeredPackets"]
                else server["offeredSource"]
            ),
        },
    )
    result["serverParsed"] = server["parsed"]
    result["ppsDivisorSource"] = "iperf-interval" if interval else "wallclock"
    return result
