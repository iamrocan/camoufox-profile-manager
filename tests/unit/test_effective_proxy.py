"""`Profile.effective_proxy()` is the one place a drawn sticky port is substituted."""

from camoufox_pm.core.models import Profile, ProxyConfig


def test_a_sticky_profile_reports_the_port_it_drew():
    profile = Profile(name="p", proxy=ProxyConfig(type="http", host="h", port=10000, sticky=True))
    profile.sticky_port = 13001
    assert profile.effective_proxy().server == "h:13001"


def test_a_rotating_profile_reports_its_configured_port():
    profile = Profile(name="p", proxy=ProxyConfig(type="http", host="h", port=823))
    profile.sticky_port = 13001  # left over from when it was sticky
    assert profile.effective_proxy().server == "h:823"


def test_a_sticky_profile_that_has_never_launched_reports_its_start():
    profile = Profile(name="p", proxy=ProxyConfig(type="http", host="h", port=10000, sticky=True))
    assert profile.effective_proxy().server == "h:10000"


def test_substituting_the_port_does_not_mutate_the_stored_proxy():
    profile = Profile(name="p", proxy=ProxyConfig(type="http", host="h", port=10000, sticky=True))
    profile.sticky_port = 13001
    profile.effective_proxy()
    assert profile.proxy.port == 10000


def test_a_profile_without_a_proxy_has_no_effective_proxy():
    assert Profile(name="p").effective_proxy() is None


def test_the_launch_options_carry_the_drawn_port():
    profile = Profile(name="p", proxy=ProxyConfig(type="http", host="h", port=10000, sticky=True))
    profile.sticky_port = 13001
    assert profile.to_camoufox_launch_options()["proxy"]["server"] == "http://h:13001"
