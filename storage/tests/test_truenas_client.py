import pytest

from storage.truenas import get_truenas_client

CLIENT = {
    "client_key": "truenas-test",
    "type": "truenas",
    "host": "truenas.example.edu",
    "api_key": "EXAMPLE_KEY",
    "parent_dataset": "pool/projects",
    "verify_certs": False,
    "starfish_hosts": ["192.0.2.10"],
    "globus_hosts": ["192.0.2.20"],
    "gateway_hosts": ["192.0.2.30"],
}


@pytest.fixture
def truenas_config(settings):
    settings.STORAGE_PLUGIN_CLIENTS = [dict(CLIENT)]
    return settings.STORAGE_PLUGIN_CLIENTS[0]


def test_the_client_exposes_snapshots_on_the_configured_kinds(truenas_config):
    truenas_config["expose_snapshots_on"] = ["gateway", "globus"]

    assert get_truenas_client("truenas-test").expose_snapshots_on == ["gateway", "globus"]


def test_the_client_exposes_no_snapshots_unless_configured(truenas_config):
    assert get_truenas_client("truenas-test").expose_snapshots_on == []


def test_the_client_gets_the_configured_hosts(truenas_config):
    client = get_truenas_client("truenas-test")

    assert (client.starfish_hosts, client.globus_hosts, client.gateway_hosts) == (
        ["192.0.2.10"],
        ["192.0.2.20"],
        ["192.0.2.30"],
    )
