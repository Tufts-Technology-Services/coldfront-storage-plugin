"""A quota update writes back what the storage system then reports, as the nightly quota batch does, so
the allocation shows the new quota straight away rather than the next morning."""

import logging
from unittest.mock import patch

import pytest

from storage import truenas
from storage.constants import (
    QUOTA_ATTRIBUTE_NAME,
    QUOTA_IN_BYTES_ATTRIBUTE_NAME,
    QUOTA_REPORT_DATE_ATTRIBUTE_NAME,
    QUOTA_UPDATE_STATE_ATTRIBUTE_NAME,
    ProvisionStatus,
)
from storage.tests.helpers import quota_state_of, state_of
from storage.utils import record_reported_quota
from storage.vast import course, project, vast

TB = 10**12


@pytest.fixture
def allocation(storage_resource, make_allocation, make_allocation_attribute_type, project):
    make_allocation_attribute_type(QUOTA_UPDATE_STATE_ATTRIBUTE_NAME)
    make_allocation_attribute_type(QUOTA_IN_BYTES_ATTRIBUTE_NAME)
    make_allocation_attribute_type(QUOTA_REPORT_DATE_ATTRIBUTE_NAME)
    return make_allocation(
        project,
        storage_resource,
        attributes={QUOTA_ATTRIBUTE_NAME: "10", QUOTA_IN_BYTES_ATTRIBUTE_NAME: str(10 * TB)},
    )


def reported(allocation):
    return (
        allocation.get_attribute(QUOTA_ATTRIBUTE_NAME, typed=False),
        allocation.get_attribute(QUOTA_IN_BYTES_ATTRIBUTE_NAME, typed=False),
    )


def truenas_details(quota_bytes):
    """pool.dataset.details' entry for a dataset, as get_dataset_info(details=True) returns it."""
    return {"name": "tank/projects/p", "refquota": {"parsed": quota_bytes}, "usedbydataset": {"parsed": TB}}


def truenas_summary(quota_bytes):
    """What get_dataset_info returns without details."""
    return {"mountpoint": "/mnt/tank/projects/p", "used": TB, "quota": quota_bytes, "snapshot_size": 0}


def test_record_reported_quota_writes_what_the_nightly_batch_writes(allocation):
    record_reported_quota(allocation, 16_173_200_000_000)

    assert reported(allocation) == ("16.17", "16173200000000")
    assert allocation.get_attribute(QUOTA_REPORT_DATE_ATTRIBUTE_NAME, typed=False)


def quota_history_rows(allocation):
    attribute = allocation.allocationattribute_set.get(allocation_attribute_type__name=QUOTA_ATTRIBUTE_NAME)
    return attribute.history.count()


@pytest.mark.parametrize("stored", ["16", "16.0", "16.00", " 16 "])
def test_record_reported_quota_leaves_the_same_quota_alone(allocation, stored):
    """ "16" from a change request and 16.0 from the storage system are one quota: rewriting it as "16.0"
    would add a history row for no change."""
    allocation.allocationattribute_set.filter(allocation_attribute_type__name=QUOTA_ATTRIBUTE_NAME).update(value=stored)
    rows = quota_history_rows(allocation)

    record_reported_quota(allocation, 16 * TB)

    assert allocation.get_attribute(QUOTA_ATTRIBUTE_NAME, typed=False) == stored
    assert quota_history_rows(allocation) == rows


@pytest.mark.parametrize("stored", ["", "16 TB"])
def test_record_reported_quota_replaces_a_quota_that_isnt_a_number(allocation, stored):
    allocation.allocationattribute_set.filter(allocation_attribute_type__name=QUOTA_ATTRIBUTE_NAME).update(value=stored)

    record_reported_quota(allocation, 16 * TB)

    assert allocation.get_attribute(QUOTA_ATTRIBUTE_NAME, typed=False) == "16.0"


@patch("storage.vast.vast.get_vast_client")
def test_vast_set_quota_writes_back_the_quota_vast_then_reports(mock_client, allocation):
    mock_client.return_value.get_quotas.side_effect = [
        [{"id": 7, "soft_limit": 10 * TB, "hard_limit": 10 * TB}],
        [{"id": 7, "soft_limit": 16 * TB, "hard_limit": 16 * TB}],
    ]

    vast.set_quota("/projects/p", 16 * TB, "hpc", allocation.pk)

    mock_client.return_value.update_quota_size.assert_called_once_with(7, 16 * TB)
    assert reported(allocation) == ("16.0", str(16 * TB))
    assert quota_state_of(allocation) == ProvisionStatus.SUCCESSFUL


@patch("storage.truenas.get_truenas_client")
def test_truenas_set_quota_writes_back_the_quota_truenas_then_reports(mock_client, allocation):
    client = mock_client.return_value
    client.get_dataset_info.side_effect = lambda path, details=False: (
        truenas_details(10 * TB) if details else truenas_summary(16 * TB)
    )

    truenas.set_quota("/mnt/tank/projects/p", 16 * TB, "tier2", allocation.pk)

    client.update_quota.assert_called_once_with("/mnt/tank/projects/p", 16 * TB)
    assert reported(allocation) == ("16.0", str(16 * TB))
    assert quota_state_of(allocation) == ProvisionStatus.SUCCESSFUL


@patch("storage.truenas.get_truenas_client")
def test_truenas_set_quota_succeeds_when_the_quota_is_already_in_place(mock_client, allocation):
    """truenas-utils' update_quota raises for a quota that's already set. A re-run, or django-q running the
    task again, must not record a failure for a quota the storage system has."""
    client = mock_client.return_value
    client.get_dataset_info.side_effect = lambda path, details=False: (
        truenas_details(16 * TB) if details else truenas_summary(16 * TB)
    )

    truenas.set_quota("/mnt/tank/projects/p", 16 * TB, "tier2", allocation.pk)

    client.update_quota.assert_not_called()
    assert reported(allocation) == ("16.0", str(16 * TB))
    assert quota_state_of(allocation) == ProvisionStatus.SUCCESSFUL


@patch("storage.vast.vast.get_vast_client")
def test_a_failed_read_back_leaves_the_update_successful(mock_client, allocation, caplog):
    """The quota was set; only the write-back is missed, and the nightly batch fills it in."""
    mock_client.return_value.get_quotas.side_effect = [
        [{"id": 7, "soft_limit": 10 * TB, "hard_limit": 10 * TB}],
        ConnectionError("VAST went away"),
    ]

    with caplog.at_level(logging.WARNING, logger="storage"):
        vast.set_quota("/projects/p", 16 * TB, "hpc", allocation.pk)

    assert quota_state_of(allocation) == ProvisionStatus.SUCCESSFUL
    assert reported(allocation) == ("10", str(10 * TB))
    assert "VAST went away" in caplog.text


# --- after share creation ----------------------------------------------------------------------


def vast_reports(mock_client, quota_bytes):
    mock_client.return_value.get_quotas.return_value = [{"id": 7, "soft_limit": quota_bytes, "hard_limit": quota_bytes}]


def truenas_reports(mock_client, quota_bytes):
    mock_client.return_value.get_dataset_info.return_value = truenas_summary(quota_bytes)


ARGS = ("/projects/p", 16 * TB, "owner", "group", "client")


@patch("storage.vast.vast.get_vast_client")
@patch("storage.vast.vast.provision_share")
def test_vast_create_share_writes_back_the_quota(mock_provision, mock_client, allocation):
    vast_reports(mock_client, 16 * TB)

    vast.create_share(*ARGS, allocation.pk)

    assert reported(allocation) == ("16.0", str(16 * TB))


@patch("storage.vast.vast.get_vast_client")
@patch("storage.vast.vast.provision_smb_share")
def test_vast_create_smb_share_writes_back_the_quota(mock_provision, mock_client, allocation):
    vast_reports(mock_client, 16 * TB)

    vast.create_smb_share(*ARGS, allocation.pk)

    assert reported(allocation) == ("16.0", str(16 * TB))


@patch("storage.vast.vast.get_vast_client")
@patch("storage.vast.project.create_project_share_file_structure")
@patch("storage.vast.project.check_folder")
@patch("storage.vast.project.provision_share")
def test_vast_create_project_share_writes_back_the_quota(
    mock_provision, mock_check, mock_structure, mock_client, allocation
):
    vast_reports(mock_client, 16 * TB)

    project.create_project_share(*ARGS, allocation.pk)

    assert reported(allocation) == ("16.0", str(16 * TB))


@patch("storage.vast.vast.get_vast_client")
@patch("storage.vast.course.create_course_folders")
@patch("storage.vast.course.native_path_to_cluster_path", return_value="/cluster/p")
@patch("storage.vast.course.check_folder")
@patch("storage.vast.course.provision_share")
def test_vast_create_course_share_writes_back_the_quota(
    mock_provision, mock_check, mock_cluster_path, mock_folders, mock_client, allocation
):
    vast_reports(mock_client, 16 * TB)

    course.create_course_share(*ARGS, allocation.pk)

    assert reported(allocation) == ("16.0", str(16 * TB))


@patch("storage.vast.vast.get_vast_client")
@patch("storage.vast.project.create_project_share_file_structure")
@patch("storage.vast.project.check_folder")
@patch("storage.vast.project.provision_share")
def test_a_retry_that_only_makes_folders_does_not_read_the_quota_again(
    mock_provision, mock_check, mock_structure, mock_client, allocation
):
    """share_provisioned: an earlier run finished on VAST, and wrote the quota back then."""
    project.create_project_share(*ARGS, allocation.pk, share_provisioned=True)

    mock_client.return_value.get_quotas.assert_not_called()


@pytest.mark.parametrize("task_name", ["create_share", "create_share_wait_for_group"])
@patch("storage.truenas.get_truenas_client")
@patch("storage.truenas.provision_share")
def test_truenas_share_creation_writes_back_the_quota(mock_provision, mock_client, allocation, task_name):
    truenas_reports(mock_client, 16 * TB)

    getattr(truenas, task_name)("/mnt/tank/projects/p", 16 * TB, "owner", "group", "client", allocation.pk)

    mock_client.return_value.get_dataset_info.assert_called_once_with("/mnt/tank/projects/p")
    assert reported(allocation) == ("16.0", str(16 * TB))


@patch("storage.vast.vast.get_vast_client")
@patch("storage.vast.vast.provision_share")
def test_a_failed_read_back_leaves_share_creation_successful(mock_provision, mock_client, allocation, caplog):
    mock_client.return_value.get_quotas.side_effect = ConnectionError("VAST went away")

    with caplog.at_level(logging.WARNING, logger="storage"):
        vast.create_share(*ARGS, allocation.pk)

    assert state_of(allocation) == ProvisionStatus.SUCCESSFUL
    assert reported(allocation) == ("10", str(10 * TB))
    assert "VAST went away" in caplog.text
