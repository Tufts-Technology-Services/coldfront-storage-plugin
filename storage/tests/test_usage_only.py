"""A usage-only storage resource (StorageHandler.usage_only): it has no quota of its own and only reports usage,
like Tier 3. Share creation doesn't need a quota, and a quota change changes nothing on the storage system.
"""

from unittest.mock import patch

import pytest
from coldfront_utils.signals import quota_update_failed, quota_update_successful

from storage import tasks
from storage.constants import (
    QUOTA_ATTRIBUTE_NAME,
    QUOTA_UPDATE_MESSAGE_ATTRIBUTE_NAME,
    QUOTA_UPDATE_STATE_ATTRIBUTE_NAME,
    QUOTA_UPDATE_TASK_ID_ATTRIBUTE_NAME,
    SHARE_CREATION_MESSAGE_ATTRIBUTE_NAME,
    SHARE_CREATION_STATE_ATTRIBUTE_NAME,
    SHARE_CREATION_TASK_ID_ATTRIBUTE_NAME,
    ProvisionStatus,
)
from storage.models import StorageHandler
from storage.tasks import USAGE_ONLY_MESSAGE
from storage.tests.helpers import message_of, quota_message_of, quota_state_of, state_of

PATH = "/mnt/tank/projects/cold/smithlab"


@pytest.fixture(autouse=True)
def attribute_types(make_allocation_attribute_type):
    for name in (
        SHARE_CREATION_STATE_ATTRIBUTE_NAME,
        SHARE_CREATION_MESSAGE_ATTRIBUTE_NAME,
        SHARE_CREATION_TASK_ID_ATTRIBUTE_NAME,
        QUOTA_UPDATE_STATE_ATTRIBUTE_NAME,
        QUOTA_UPDATE_MESSAGE_ATTRIBUTE_NAME,
        QUOTA_UPDATE_TASK_ID_ATTRIBUTE_NAME,
    ):
        make_allocation_attribute_type(name)


@pytest.fixture(autouse=True)
def clients(settings):
    settings.STORAGE_PLUGIN_CLIENTS = [
        {"client_key": "truenas_cold", "type": "truenas", "native_path_attribute_name": "truenas_path"},
        {"client_key": "starfish", "type": "starfish", "native_path_attribute_name": "sf_vol_path"},
    ]


@pytest.fixture(autouse=True)
def not_log_only():
    with patch("storage.tasks.STORAGE_LOG_ONLY", False):
        yield


@pytest.fixture
def queued():
    with patch("storage.tasks.async_task", return_value="task-1") as async_task:
        yield async_task


@pytest.fixture
def handler(storage_resource):
    """Tier 3's handler: folders, and usage and quota from Starfish, with no quota update task."""
    return StorageHandler.objects.create(
        resource=storage_resource,
        create_share_task="storage.truenas.create_folder_share",
        create_client_id="truenas_cold",
        quota_client_id="starfish",
        usage_only=True,
    )


@pytest.fixture
def allocation_with(make_allocation, project, storage_resource, handler):
    """An allocation on the usage-only resource, with the given extra attributes."""
    return lambda **attributes: make_allocation(
        project, storage_resource, attributes={"truenas_path": PATH, **attributes}
    )


@pytest.fixture
def received():
    """The quota update outcome signals sent during the test."""
    sent = []

    def record(sender, signal, **kwargs):
        sent.append({"signal": signal, **kwargs})

    for signal in (quota_update_successful, quota_update_failed):
        signal.connect(record)
    yield sent
    for signal in (quota_update_successful, quota_update_failed):
        signal.disconnect(record)


def test_handlers_are_not_usage_only_unless_set(storage_resource):
    assert StorageHandler.objects.create(resource=storage_resource).usage_only is False


# --- creating a share ----------------------------------------------------------------------------


def test_a_share_is_created_without_a_quota(allocation_with, queued):
    allocation = allocation_with()

    tasks.create_share(allocation.pk)

    task, native_path, quota_bytes, owner, group, client_id, allocation_pk = queued.call_args.args
    assert (task, native_path, quota_bytes, client_id, allocation_pk) == (
        "storage.truenas.create_folder_share",
        PATH,
        None,
        "truenas_cold",
        allocation.pk,
    )
    assert state_of(allocation) == ProvisionStatus.STARTED


def test_a_quota_on_the_allocation_is_not_passed_on(allocation_with, queued):
    """The quota attribute holds usage on a usage-only resource (the batch writes it), not a size to make."""
    tasks.create_share(allocation_with(**{QUOTA_ATTRIBUTE_NAME: "3.5"}).pk)

    assert queued.call_args.args[2] is None


def test_an_unreadable_quota_does_not_stop_the_share(allocation_with, queued):
    allocation = allocation_with(**{QUOTA_ATTRIBUTE_NAME: "a lot"})

    tasks.create_share(allocation.pk)

    queued.assert_called_once()
    assert state_of(allocation) == ProvisionStatus.STARTED


def test_a_share_is_created_without_a_group(allocation_with, queued):
    """The folder's group comes from the client config, not the allocation's."""
    with patch("storage.tasks.get_allocation_group", return_value=None):
        tasks.create_share(allocation_with().pk)

    queued.assert_called_once()


def test_a_share_still_needs_its_path(make_allocation, project, storage_resource, handler, queued):
    allocation = make_allocation(project, storage_resource)

    tasks.create_share(allocation.pk)

    queued.assert_not_called()
    assert state_of(allocation) == ProvisionStatus.FAILED
    assert message_of(allocation) == "missing information"


def test_only_logged_when_storage_is_log_only(allocation_with, queued):
    allocation = allocation_with()

    with patch("storage.tasks.STORAGE_LOG_ONLY", True):
        tasks.create_share(allocation.pk)

    queued.assert_not_called()
    assert state_of(allocation) == ProvisionStatus.SUCCESSFUL


# --- changing the quota --------------------------------------------------------------------------


def test_a_quota_change_changes_nothing_on_storage_and_records_success(allocation_with, queued, received):
    """A change request approved after usage_only was set (the page no longer offers the quota) still
    gets an outcome: ticketing holds the request's ticket until one comes. Success, not failure, so no
    failure ticket is filed for what isn't a fault."""
    allocation = allocation_with(**{QUOTA_ATTRIBUTE_NAME: "5"})

    tasks.set_storage_quota(allocation.pk)

    queued.assert_not_called()
    assert quota_state_of(allocation) == ProvisionStatus.SUCCESSFUL
    assert quota_message_of(allocation) == USAGE_ONLY_MESSAGE
    [outcome] = received
    assert outcome["signal"] is quota_update_successful


def test_a_quota_change_does_nothing_even_with_a_quota_task(allocation_with, handler, queued, received):
    handler.set_quota_task = "storage.truenas.set_quota"
    handler.save()
    allocation = allocation_with(**{QUOTA_ATTRIBUTE_NAME: "5"})

    tasks.set_storage_quota(allocation.pk)

    queued.assert_not_called()
    assert quota_state_of(allocation) == ProvisionStatus.SUCCESSFUL


def test_a_quota_change_when_only_logging_records_the_same(allocation_with, queued):
    allocation = allocation_with(**{QUOTA_ATTRIBUTE_NAME: "5"})

    with patch("storage.tasks.STORAGE_LOG_ONLY", True):
        tasks.set_storage_quota(allocation.pk)

    queued.assert_not_called()
    assert quota_message_of(allocation) == USAGE_ONLY_MESSAGE
