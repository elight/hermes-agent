"""Config parsing tests (card t_2e2779ad)."""

import pytest

from modeld.config import listen_host_port, parse_upstreams


def test_parse_single_and_multiple_upstreams():
    got = parse_upstreams(
        "gpud=http://192.168.1.97:8080/v1/, other=https://api.example.test/v1"
    )
    assert got == {
        "gpud": "http://192.168.1.97:8080/v1",
        "other": "https://api.example.test/v1",
    }


def test_empty_spec_is_empty_dict():
    assert parse_upstreams("") == {}
    assert parse_upstreams(None) == {}
    assert parse_upstreams(" ,, ") == {}


@pytest.mark.parametrize(
    "bad",
    [
        "gpud",  # no =
        "=http://x/v1",  # no slug
        "gpud=",  # no url
        "gpud=192.168.1.97:8080/v1",  # no scheme
        "gpud=ftp://host/v1",  # wrong scheme
        "gpud=http://user:pw@host/v1",  # credentials
        "gpud=http://host/v1,gpud=http://other/v1",  # duplicate slug
        "bad/slug=http://host/v1",  # slug not a path token
    ],
)
def test_malformed_entries_reject(bad):
    with pytest.raises(ValueError):
        parse_upstreams(bad)


def test_listen_host_port_forces_loopback_and_requires_port():
    assert listen_host_port("http://0.0.0.0:8788") == ("127.0.0.1", 8788)
    assert listen_host_port(None) == ("127.0.0.1", 8788)
    with pytest.raises(ValueError):
        listen_host_port("http://127.0.0.1")  # no explicit port
    with pytest.raises(ValueError):
        listen_host_port("https://127.0.0.1:8788")  # TLS is out of scope
