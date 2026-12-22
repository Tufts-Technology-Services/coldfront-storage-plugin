"""create_folder_share: storage that's a plain folder in a TrueNAS dataset (Tier 3, in cold), not a dataset.

The folder gets the owner, group and mode the client config names, not the PI and the allocation's
group, and no quota or NFS shares: the parent dataset's shares cover it.
"""

from unittest.mock import MagicMock, patch

import pytest

from storage.constants import (
    SHARE_CREATION_MESSAGE_ATTRIBUTE_NAME,
    SHARE_CREATION_STATE_ATTRIBUTE_NAME,
    ProvisionStatus,
)
from storage.tests.helpers import message_of, state_of
from storage.truenas import create_folder_share

COLD = "/mnt/tank/projects/cold"

CLIENT = {
    "client_key": "truenas-cold",
    "type": "truenas",
    "host": "truenas.example.edu",
    "api_key": "EXAMPLE_KEY",
    "parent_dataset": "tank/projects/cold",
    "verify_certs": False,
    "native_path_attribute_name": "truenas_path",
    "folder_uid": 0,
    "folder_gid": 5333,
    "folder_mode": "770",
}


@pytest.fixture(autouse=True)
def attribute_types(make_allocation_attribute_type):
    for name in (SHARE_CREATION_STATE_ATTRIBUTE_NAME, SHARE_CREATION_MESSAGE_ATTRIBUTE_NAME):
        make_allocation_attribute_type(name)


@pytest.fixture
def client_config(settings):
    settings.STORAGE_PLUGIN_CLIENTS = [dict(CLIENT)]
    return settings.STORAGE_PLUGIN_CLIENTS[0]


@pytest.fixture
def truenas(client_config):
    """The TrueNAS client the task gets; by default the folder doesn't exist yet."""
    fake = MagicMock()
    fake.parent_dataset = client_config["parent_dataset"]
    fake.get_folder_info.return_value = None
    with patch("storage.truenas.get_truenas_client", return_value=fake) as get_client:
        fake.get_client = get_client
        yield fake


@pytest.fixture
def allocation(make_allocation, project, storage_resource):
    return make_allocation(project, storage_resource)


def run_task(allocation, path=f"{COLD}/smithlab", quota_bytes=None):
    """Call the task as create_share queues it."""
    return create_folder_share(path, quota_bytes, "pi", "smithlab", "truenas-cold", allocation.pk)


def test_makes_the_folder_with_the_configured_owner_group_and_mode(truenas, allocation):
    run_task(allocation)

    truenas.get_client.assert_called_with("truenas-cold")
    truenas.create_folder.assert_called_once_with("smithlab", uid=0, gid=5333, mode="770")
    assert state_of(allocation) == ProvisionStatus.SUCCESSFUL


def test_later_folders_follow_the_config(truenas, allocation, client_config):
    client_config.update(folder_uid=1234, folder_gid=4321, folder_mode="770")

    run_task(allocation)

    truenas.create_folder.assert_called_once_with("smithlab", uid=1234, gid=4321, mode="770")


def test_an_existing_folder_as_configured_is_left_as_it_is(truenas, allocation):
    """A re-run after the folder was made."""
    truenas.get_folder_info.return_value = {"type": "DIRECTORY", "mode": 0o40770, "uid": 0, "gid": 5333}

    run_task(allocation)

    truenas.get_folder_info.assert_called_once_with("smithlab")
    truenas.create_folder.assert_not_called()
    assert state_of(allocation) == ProvisionStatus.SUCCESSFUL


@pytest.mark.parametrize(
    "stat",
    [
        {"type": "DIRECTORY", "mode": 0o40755, "uid": 16, "gid": 5333},
        {"type": "DIRECTORY", "mode": 0o42770, "uid": 0, "gid": 5333},
        {"type": "DIRECTORY", "mode": 0o40775, "uid": 0, "gid": 4321},
    ],
    ids=["made by hand", "made by hand with setgid", "made under an earlier config"],
)
def test_an_existing_folder_made_otherwise_is_left_as_it_is(truenas, allocation, stat):
    """Folders made by hand, or under an earlier folder_mode or folder_gid, are in use: they count as made,
    and a config change applies only to folders made after it."""
    truenas.get_folder_info.return_value = stat

    run_task(allocation)

    truenas.create_folder.assert_not_called()
    assert state_of(allocation) == ProvisionStatus.SUCCESSFUL


@pytest.mark.parametrize("gid", [0, 5333, 8542])
def test_a_folder_left_half_made_by_a_failed_run_fails_and_is_left_as_it_is(truenas, allocation, gid):
    """create_folder makes the folder 700 and root's before setting its owner, group and mode, so that's
    what a failed run leaves (its group is the parent's). A re-run must not call that done. It isn't
    changed: an admin looks at why the first run failed."""
    truenas.get_folder_info.return_value = {"type": "DIRECTORY", "mode": 0o40700, "uid": 0, "gid": gid}

    with pytest.raises(ValueError, match=f"owner 0, group {gid}, mode 700"):
        run_task(allocation)

    truenas.create_folder.assert_not_called()
    assert state_of(allocation) == ProvisionStatus.FAILED
    assert "a failed run" in message_of(allocation)


def test_a_folder_configured_as_700_counts_as_made(truenas, allocation, client_config):
    client_config.update(folder_mode="700", folder_gid=5333)
    truenas.get_folder_info.return_value = {"type": "DIRECTORY", "mode": 0o40700, "uid": 0, "gid": 5333}

    run_task(allocation)

    assert state_of(allocation) == ProvisionStatus.SUCCESSFUL


def test_something_other_than_a_folder_at_the_path_fails(truenas, allocation):
    truenas.get_folder_info.return_value = {"type": "FILE", "mode": 0o100644, "uid": 0, "gid": 0}

    with pytest.raises(ValueError, match="isn't a folder"):
        run_task(allocation)

    truenas.create_folder.assert_not_called()
    assert state_of(allocation) == ProvisionStatus.FAILED


def test_the_path_is_trimmed(truenas, allocation):
    run_task(allocation, path=f"  {COLD}/smithlab \n")

    truenas.create_folder.assert_called_once_with("smithlab", uid=0, gid=5333, mode="770")


@pytest.mark.parametrize(
    "path",
    [f"{COLD}/smithlab/data", "/mnt/tank/projects/smithlab", COLD, "/mnt/tank/projects/coldlab/x", "smithlab"],
    ids=["nested", "outside the parent", "the parent itself", "a sibling of the parent", "relative"],
)
def test_a_path_not_directly_under_the_parent_dataset_fails(truenas, allocation, path):
    with pytest.raises(ValueError):
        run_task(allocation, path=path)

    truenas.create_folder.assert_not_called()
    assert state_of(allocation) == ProvisionStatus.FAILED


@pytest.mark.parametrize("setting", ["folder_uid", "folder_gid", "folder_mode"])
def test_a_client_without_the_folder_settings_fails(truenas, allocation, client_config, setting):
    del client_config[setting]

    with pytest.raises(ValueError, match=setting):
        run_task(allocation)

    truenas.create_folder.assert_not_called()
    assert state_of(allocation) == ProvisionStatus.FAILED
    assert setting in message_of(allocation)


def test_no_quota_is_needed_or_set(truenas, allocation):
    run_task(allocation, quota_bytes=None)

    truenas.update_quota.assert_not_called()
    truenas.create_project_share.assert_not_called()
    assert state_of(allocation) == ProvisionStatus.SUCCESSFUL


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("folder_uid", "0"),
        ("folder_gid", "5333"),
        ("folder_gid", 5333.0),
        ("folder_mode", 770),
        ("folder_mode", "2770"),
        ("folder_uid", True),
    ],
)
def test_folder_settings_of_the_wrong_type_fail_before_anything_is_made(
    truenas, allocation, client_config, setting, value
):
    """Ids must be ints and the mode a string of three octal digits: a quoted id would be set, then fail the
    read-back check, and TrueNAS refuses a mode outside 000 to 777 (so no setgid) after the folder is made."""
    client_config[setting] = value

    with pytest.raises(ValueError, match=setting):
        run_task(allocation)

    truenas.get_folder_info.assert_not_called()
    truenas.create_folder.assert_not_called()
