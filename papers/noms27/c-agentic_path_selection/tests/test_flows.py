"""Tests for seeded flow matrices and iperf report parsing."""

import pytest

from noms27_usecasec.flows import (
    combine_reports,
    iperf_client_command,
    iperf_server_command,
    parse_iperf_client_report,
    parse_iperf_server_report,
    parse_skew,
    traffic_matrix,
)
from noms27_usecasec.topology import build_fat_tree

SAMPLE_CLIENT_OUTPUT = """
------------------------------------------------------------
Client connecting to 10.64.0.5, UDP port 5201
Sending 1470 byte datagrams, IPG target: 940.80 us (kalman adjust)
UDP buffer size  208 KBytes (default)
Datagrams received unidirectionally: 0
------------------------------------------------------------
[  3] local 10.64.0.1 port 48000 connected with 10.64.0.5 port 5201
[  3]  0.0-30.0 sec  42.2 MBytes  11.8 Mbits/sec  1.002/    0 (0%)
[  3] Sent 30000 datagrams
[  3] 0.0-30.0 sec  29400 datagrams received, 100 with wrong sequence number, 0.1/30000 (0%)
[  3] Server Report:
[  3]  0.0-30.0 sec  41.6 MBytes  11.6 Mbits/sec  0.997/29500 (0.99%)
"""


def test_matrix_is_deterministic_per_seed():
    tree = build_fat_tree(4)
    first = traffic_matrix(tree, 6, 12.0, seed=7)
    second = traffic_matrix(tree, 6, 12.0, seed=7)
    assert first == second


def test_matrix_endpoints_disjoint_and_cross_access():
    tree = build_fat_tree(8)
    flows = traffic_matrix(tree, 20, 12.0, seed=1)
    seen: set[str] = set()
    for flow in flows:
        assert flow.sender not in seen
        assert flow.receiver not in seen
        seen.update((flow.sender, flow.receiver))
        assert tree.hosts[flow.sender].access != tree.hosts[flow.receiver].access
    assert len({flow.port for flow in flows}) == len(flows)


def test_matrix_rejects_more_flows_than_hosts():
    tree = build_fat_tree(4)
    with pytest.raises(ValueError):
        traffic_matrix(tree, 100, 12.0, seed=1)


def test_parse_skew_accepts_the_documented_pod_ratio_form():
    assert parse_skew("") is None
    assert parse_skew(None) is None
    assert parse_skew("3:0.7") == (3, 0.7)
    assert parse_skew(" 0:1 ") == (0, 1.0)
    for bad in ("3", "pod:0.5", "3:high", "-1:0.5", "3:1.5"):
        with pytest.raises(ValueError):
            parse_skew(bad)


def test_skewed_matrix_is_reproducible_and_disjoint():
    tree = build_fat_tree(8)
    first = traffic_matrix(tree, 8, 12.0, seed=11, skew_pod=3, skew_ratio=0.5)
    second = traffic_matrix(tree, 8, 12.0, seed=11, skew_pod=3, skew_ratio=0.5)

    assert first == second
    in_pod = sum(tree.hosts[flow.receiver].pod == 3 for flow in first)
    assert in_pod / len(first) == pytest.approx(0.5, abs=0.13)
    seen: set[str] = set()
    for flow in first:
        assert flow.sender not in seen
        assert flow.receiver not in seen
        seen.update((flow.sender, flow.receiver))
        assert tree.hosts[flow.sender].access != tree.hosts[flow.receiver].access
    assert len({flow.port for flow in first}) == len(first)


def test_disabled_skew_is_byte_identical_to_the_original_matrix():
    tree = build_fat_tree(8)
    baseline = traffic_matrix(tree, 10, 12.0, seed=5)
    assert traffic_matrix(tree, 10, 12.0, seed=5, skew_ratio=0.0) == baseline
    pod_but_zero = traffic_matrix(
        tree, 10, 12.0, seed=5, skew_pod=3, skew_ratio=0.0
    )
    assert pod_but_zero == baseline


def test_skew_is_capped_by_the_pod_and_keeps_endpoints_disjoint():
    tree = build_fat_tree(4)  # 4 hosts per pod, 16 in total
    flows = traffic_matrix(tree, 6, 12.0, seed=3, skew_pod=0, skew_ratio=1.0)

    in_pod = sum(tree.hosts[flow.receiver].pod == 0 for flow in flows)
    assert in_pod <= 4, "a pod cannot supply more distinct receivers than it owns"
    endpoints = [flow.sender for flow in flows] + [
        flow.receiver for flow in flows
    ]
    assert len(set(endpoints)) == len(endpoints)


def test_iperf_commands_use_v2_udp_flags():
    assert iperf_server_command(5201) == ["iperf", "-s", "-u", "-p", "5201"]
    client = iperf_client_command("10.64.0.5", 5201, 12.0, 30)
    assert client[:2] == ["iperf", "-c"]
    assert "-u" in client and "-b" in client and "12M" in client
    assert client[client.index("-t") + 1] == "30"


def test_iperf_commands_can_emit_per_second_evidence():
    server = iperf_server_command(5201, report_interval=1.0)
    assert server == ["iperf", "-s", "-u", "-p", "5201", "-i", "1"]

    client = iperf_client_command(
        "10.64.0.5", 5201, 12.0, 30, report_interval=1.0
    )
    assert client[client.index("-t") + 1] == "30"
    assert client[client.index("-i") + 1] == "1", (
        "the measurement phase wants a time series, not one summary over 30 s"
    )


def test_parse_client_report_counts_delivered_datagrams():
    report = parse_iperf_client_report(SAMPLE_CLIENT_OUTPUT, 30)
    assert report["parsed"] is True
    assert report["deliveredPackets"] == 29400
    assert report["offeredPackets"] == 30000
    assert report["deliveredPps"] == pytest.approx(980.0)
    assert report["lossFraction"] == pytest.approx(0.02)


def test_parse_client_report_missing_is_visible():
    report = parse_iperf_client_report("no reports here", 30)
    assert report["parsed"] is False
    assert report["deliveredPps"] == 0.0


# Captured verbatim from results/smoke-002/iperf on iperf 2.2.1 (pthreads).
# This build prints no "datagrams received" line on the client: loss counts
# live only in the server's Lost/Total Datagrams column.
CLIENT_2_2_1 = """------------------------------------------------------------
Client connecting to 10.64.0.9, UDP port 5201
Sending 1470 byte datagrams, IPG target: 0.00 us (kalman adjust)
UDP buffer size:  208 KByte (default)
------------------------------------------------------------
[  1] local 10.64.0.3 port 39651 connected with 10.64.0.9 port 5201
[ ID] Interval       Transfer     Bandwidth
[  1] 0.0000-50.0000 sec  75.0 MBytes  12.6 Mbits/sec
[  1] 0.0000-50.0013 sec  75.0 MBytes  12.6 Mbits/sec
[  1] Sent 53502 datagrams
[  5] WARNING: did not receive ack of last datagram after 10 tries.
"""

SERVER_2_2_1 = """------------------------------------------------------------
Server listening on UDP port 5201
UDP buffer size:  208 KByte (default)
------------------------------------------------------------
[  1] local 10.64.0.9 port 5201 connected with 10.64.0.3 port 39651
[ ID] Interval       Transfer     Bandwidth        Jitter   Lost/Total Datagrams
[  1] 0.0000-50.0009 sec  75.0 MBytes  12.6 Mbits/sec   0.006 ms 0/53501 (0%)
[  5] WARNING: ack of last datagram failed.
"""

SERVER_2_2_1_WITH_LOSS = SERVER_2_2_1.replace(
    "0.006 ms 0/53501 (0%)", "0.005 ms 1/53501 (0.0019%)"
)

# Captured verbatim from results/paper-k10-baselines/lp-te/n001/trial-01: iperf
# 2.2.1, 45 s at 12 Mbps, 619 of 48152 datagrams lost while the LP arm re-planned
# its path. Note the trailing ``1 datagrams received out-of-order`` diagnostic:
# reading that 1 as a delivery count scored the whole flow as one packet.
CLIENT_45S_WITH_LOSS = """------------------------------------------------------------
Client connecting to 10.64.0.165, UDP port 5201
Sending 1470 byte datagrams, IPG target: 934.60 us (kalman adjust)
UDP buffer size:  208 KByte (default)
------------------------------------------------------------
[  1] local 10.64.0.67 port 49427 connected with 10.64.0.165 port 5201
[ ID] Interval       Transfer     Bandwidth
[  1] 0.0000-1.0000 sec  1.50 MBytes  12.6 Mbits/sec
[  1] 44.0000-45.0000 sec  1.50 MBytes  12.6 Mbits/sec
[  1] 0.0000-45.0011 sec  67.5 MBytes  12.6 Mbits/sec
[  1] Sent 48153 datagrams
[  1] Server Report:
[ ID] Interval       Transfer     Bandwidth        Jitter   Lost/Total Datagrams
[  1] 0.0000-45.0011 sec  66.6 MBytes  12.4 Mbits/sec   0.001 ms 619/48152 (1.3%)
[  1] 0.0000-45.0011 sec  1 datagrams received out-of-order
"""

SERVER_45S_WITH_LOSS = """------------------------------------------------------------
Server listening on UDP port 5201
UDP buffer size: 16.0 MByte (default)
------------------------------------------------------------
[  1] local 10.64.0.165 port 5201 connected with 10.64.0.67 port 49427
[ ID] Interval       Transfer     Bandwidth        Jitter   Lost/Total Datagrams
[  1] 4.0000-5.0000 sec   646 KBytes  5.29 Mbits/sec   0.008 ms 619/1070 (58%)
[  1] 4.0000-5.0000 sec  1 datagrams received out-of-order
[  1] 0.0000-45.0011 sec  66.6 MBytes  12.4 Mbits/sec   0.001 ms 619/48152 (1.3%)
[  1] 0.0000-45.0011 sec  1 datagrams received out-of-order
"""


def test_iperf_2_2_1_client_reports_nothing_delivered():
    report = parse_iperf_client_report(CLIENT_2_2_1, 50)
    assert report["parsed"] is False
    assert report["deliveredPackets"] is None
    assert report["offeredPackets"] == 53502
    assert report["offeredSource"] == "client"


def test_parse_server_report_uses_lost_total_column():
    report = parse_iperf_server_report(SERVER_2_2_1, 50)
    assert report["parsed"] is True
    assert report["deliveredPackets"] == 53501
    # Divided by iperf's own 0.0000-50.0009 window, not the caller's runtime.
    assert report["intervalSeconds"] == pytest.approx(50.0009)
    assert report["deliveredPps"] == pytest.approx(53501 / 50.0009)
    report = parse_iperf_server_report(SERVER_2_2_1_WITH_LOSS, 50)
    assert report["deliveredPackets"] == 53500
    assert report["offeredPackets"] == 53501


def test_combine_recovers_the_measurement_the_client_cannot_report():
    measurement = combine_reports(
        parse_iperf_client_report(CLIENT_2_2_1, 50),
        parse_iperf_server_report(SERVER_2_2_1_WITH_LOSS, 50),
        50,
    )
    assert measurement["parsed"] is True
    assert measurement["offeredPackets"] == 53502  # client actually sent
    assert measurement["deliveredPackets"] == 53500  # server actually got
    assert measurement["deliveredSource"] == "server"
    assert measurement["offeredSource"] == "client"
    assert measurement["serverParsed"] is True
    assert 0 < measurement["lossFraction"] < 0.001


def test_combine_prefers_the_server_receive_side_over_the_client_echo():
    """A parsed server report outranks whatever the client thinks it received."""
    measurement = combine_reports(
        parse_iperf_client_report(CLIENT_45S_WITH_LOSS, 45),
        parse_iperf_server_report(SERVER_45S_WITH_LOSS, 45),
        45,
    )
    assert measurement["deliveredSource"] == "server"
    assert measurement["deliveredPackets"] == 48152 - 619
    assert measurement["offeredPackets"] == 48153
    assert measurement["offeredSource"] == "client"
    assert measurement["deliveredPps"] == pytest.approx(47533 / 45.0011)
    # 619 lost at the receiver plus the one datagram the server never saw at all.
    assert measurement["lossFraction"] == pytest.approx(620 / 48153)


def test_out_of_order_diagnostic_is_not_a_delivery_count():
    """``1 datagrams received out-of-order`` counts events, not traffic."""
    report = parse_iperf_client_report(CLIENT_45S_WITH_LOSS, 45)
    assert report["deliveredPackets"] is None
    assert report["deliveredSource"] is None
    assert report["parsed"] is False
    assert report["offeredPackets"] == 48153


def test_combine_falls_back_to_the_client_only_without_a_server_report():
    measurement = combine_reports(
        parse_iperf_client_report(SAMPLE_CLIENT_OUTPUT, 30),
        parse_iperf_server_report("iperf: server never saw a packet", 30),
        30,
    )
    assert measurement["deliveredSource"] == "client"
    assert measurement["deliveredPackets"] == 29400
    assert measurement["offeredPackets"] == 30000


def test_pps_divides_by_iperf_interval_and_says_which_one_it_used():
    joined = combine_reports(
        parse_iperf_client_report(CLIENT_2_2_1, 51),
        parse_iperf_server_report(SERVER_2_2_1, 51),
        51,
    )
    assert joined["ppsDivisorSource"] == "iperf-interval"
    assert joined["ppsDivisorSeconds"] == pytest.approx(50.0009)
    assert joined["deliveredPps"] == pytest.approx(53501 / 50.0009)

    # A report with no interval stamp falls back to the caller's runtime and
    # records that it did, so the weaker number is never mistaken for iperf's.
    server = parse_iperf_server_report("[  1] 0/53501 (0%)\n", 42)
    assert server["intervalSeconds"] is None
    fallback = combine_reports(
        parse_iperf_client_report(CLIENT_2_2_1, 42), server, 42
    )
    assert fallback["ppsDivisorSource"] == "wallclock"
    assert fallback["deliveredPps"] == pytest.approx(53501 / 42)


def test_an_implausible_interval_never_produces_an_absurd_rate():
    """Reject a nonsensical interval instead of trusting it."""
    server = parse_iperf_server_report(
        "[  1] 0.0-150000.0 sec  12.6 Mbits/sec  0.006 ms 0/53501 (0%)\n", 50
    )
    assert server["intervalSeconds"] is None
    assert server["deliveredPps"] == pytest.approx(53501 / 50)


def test_combine_never_invents_numbers_from_an_unparsable_pair():
    measurement = combine_reports(
        parse_iperf_client_report("", 50),
        parse_iperf_server_report("iperf: server never saw a packet", 50),
        50,
    )
    assert measurement["parsed"] is False
    assert measurement["deliveredPps"] == 0.0
    assert measurement["lossFraction"] is None


def test_jitter_field_is_not_mistaken_for_a_datagram_count():
    """`0.997/29500 (0.99%)` is jitter/loss, not lost/total."""
    report = parse_iperf_server_report(
        "[  3]  0.0-30.0 sec  41.6 MBytes  11.6 Mbits/sec  0.997/29500 (0.99%)\n",
        30,
    )
    assert report["parsed"] is False
    assert report["deliveredPackets"] is None


def test_server_report_takes_the_widest_interval_summary():
    text = (
        "[  1] 0.0-10.0 sec  15.0 MBytes  12.6 Mbits/sec  0.001 ms 0/10700 (0%)\n"
        "[  1] 0.0-50.0 sec  75.0 MBytes  12.6 Mbits/sec  0.006 ms 0/53501 (0%)\n"
    )
    report = parse_iperf_server_report(text, 50)
    assert report["offeredPackets"] == 53501
