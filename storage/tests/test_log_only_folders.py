"""With STORAGE_LOG_ONLY, folder creation is logged and nothing is queued, as for shares and quotas.

A test deployment with a copy of production's data would otherwise try to make members' folders.
"""

import logging
from unittest.mock import patch

import pytest

from storage import tasks
from storage.directory_structure import tasks as directory_tasks

FOLDER_CALLS = {
    "one member's folder": (
        lambda pk: tasks.create_member_directory(pk, "hpc_project", "student01"),
        directory_tasks.create_member_folder,
        "student01",
    ),
    "the whole tree": (
        lambda pk: tasks.create_directory(pk, "hpc_project"),
        directory_tasks.create_folders,
        "hpc_project",
    ),
}


@pytest.fixture
def allocation(storage_resource, make_allocation, project):
    return make_allocation(project, storage_resource)


@pytest.mark.parametrize("create, task, named_in_log", FOLDER_CALLS.values(), ids=FOLDER_CALLS)
def test_log_only_logs_the_folder_and_queues_nothing(allocation, caplog, create, task, named_in_log):
    with (
        patch("storage.tasks.STORAGE_LOG_ONLY", True),
        patch("storage.tasks.async_task") as async_task,
        caplog.at_level(logging.INFO, logger="storage.tasks"),
    ):
        create(allocation.pk)

    async_task.assert_not_called()
    [message] = [record.message for record in caplog.records if "Would" in record.message]
    assert message.startswith("STORAGE_LOG_ONLY: ")
    assert task.__name__ in message
    assert f"allocation {allocation.pk}" in message
    assert named_in_log in message


@pytest.mark.parametrize("create, task, named_in_log", FOLDER_CALLS.values(), ids=FOLDER_CALLS)
def test_without_log_only_the_task_is_queued(allocation, create, task, named_in_log):
    with patch("storage.tasks.STORAGE_LOG_ONLY", False), patch("storage.tasks.async_task") as async_task:
        create(allocation.pk)

    assert async_task.call_args.args[0] is task
