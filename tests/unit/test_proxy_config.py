"""ProxyConfig keeps host and port apart; `server` is only derived."""

import json

from camoufox_pm.core.models import ProxyConfig


def test_an_old_proxy_with_server_loads_as_host_and_port():
    proxy = ProxyConfig(type="http", server="gw.dataimpulse.com:10000")
    assert (proxy.host, proxy.port) == ("gw.dataimpulse.com", 10000)


def test_a_server_with_no_port_keeps_the_host():
    # An old row saved without a port must load, not raise.
    assert ProxyConfig(type="http", server="gw.dataimpulse.com").host == "gw.dataimpulse.com"
    assert ProxyConfig(type="http", server="gw.dataimpulse.com").port == 0


def test_host_and_port_win_over_a_server_sent_alongside_them():
    proxy = ProxyConfig(type="http", server="old:1", host="new", port=2)
    assert (proxy.host, proxy.port) == ("new", 2)


def test_the_last_colon_splits_so_an_ipv6_host_survives():
    proxy = ProxyConfig(type="http", server="[::1]:8080")
    assert (proxy.host, proxy.port) == ("[::1]", 8080)


def test_server_reads_back_as_host_colon_port():
    assert ProxyConfig(type="http", host="h", port=8080).server == "h:8080"
    assert ProxyConfig(type="http", host="h").server == "h"


def test_the_stored_shape_has_no_server_key():
    # Storage keeps host and port; server is derived, so it must not be dumped.
    assert "server" not in ProxyConfig(type="http", host="h", port=1).model_dump()


def test_port_mode_is_stored_as_its_value():
    dumped = json.dumps(ProxyConfig(type="http", host="h", port=1, port_mode="random").model_dump())
    assert '"random"' in dumped


def test_the_range_is_ten_thousand_ports():
    assert ProxyConfig(type="http", host="h", port=10000).port_range == (10000, 19999)
    assert ProxyConfig(type="http", host="h", port=4000).port_range == (4000, 13999)


def test_a_range_cannot_run_past_the_last_tcp_port():
    # A start near the top is truncated at 65535 rather than leaving TCP.
    assert ProxyConfig(type="http", host="h", port=60000).port_range == (60000, 65535)
