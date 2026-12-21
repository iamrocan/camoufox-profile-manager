from camoufox_pm.core.models import ProxyConfig, next_sticky_port


def sticky(port=10000, mode="incremental"):
    return ProxyConfig(type="http", host="h", port=port, sticky=True, port_mode=mode)


def test_a_rotating_proxy_draws_nothing():
    assert next_sticky_port(ProxyConfig(type="http", host="h", port=823), 5) is None
    assert next_sticky_port(None, None) is None


def test_the_first_incremental_launch_starts_at_the_range_start():
    assert next_sticky_port(sticky(), None) == 10000
    assert next_sticky_port(sticky(port=4000), None) == 4000


def test_incremental_adds_one_to_the_last_port():
    assert next_sticky_port(sticky(), 13000) == 13001


def test_incremental_wraps_at_the_end_of_the_range():
    # Standing on the last port, the next launch goes back to the start.
    assert next_sticky_port(sticky(), 19999) == 10000


def test_a_last_port_outside_the_range_comes_back_to_the_start():
    # The user moved the start, so the old port no longer applies.
    assert next_sticky_port(sticky(port=4000), 14000) == 4000
    assert next_sticky_port(sticky(port=4000), 999) == 4000


def test_random_stays_inside_the_range():
    drawn = {next_sticky_port(sticky(mode="random"), None) for _ in range(200)}
    assert all(10000 <= port <= 19999 for port in drawn)


def test_random_actually_varies():
    assert len({next_sticky_port(sticky(mode="random"), None) for _ in range(50)}) > 1


def test_a_range_at_the_top_never_leaves_tcp():
    # The draw itself, not only the range, stays inside TCP.
    assert next_sticky_port(sticky(port=60000), 65535) == 60000
    assert all(
        60000 <= next_sticky_port(sticky(port=60000, mode="random"), None) <= 65535
        for _ in range(200)
    )


def test_a_sticky_proxy_with_no_port_has_no_range_to_draw_from():
    # An old profile saved as a bare host: stays on its configured address.
    assert next_sticky_port(sticky(port=0), None) is None
    assert next_sticky_port(sticky(port=0, mode="random"), 5) is None


def test_a_mode_read_back_as_a_plain_string_is_still_honoured():
    proxy = sticky(mode="random")
    object.__setattr__(proxy, "port_mode", "random")
    assert all(10000 <= next_sticky_port(proxy, 10000) <= 19999 for _ in range(50))
    assert len({next_sticky_port(proxy, 10000) for _ in range(50)}) > 1


def test_a_start_above_the_last_tcp_port_degrades_like_no_port():
    # port_range is (70000, 65535) here: random would raise on a negative
    # bound and incremental would hand back a number that is not a port.
    for mode in ("incremental", "random"):
        assert next_sticky_port(sticky(port=70000, mode=mode), None) is None
        assert next_sticky_port(sticky(port=70000, mode=mode), 5) is None
