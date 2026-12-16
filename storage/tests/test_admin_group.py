"""Course folders use the project's Admin Group, the group of its PI and Managers (user_management keeps it).

A course's directory, `shared` and each member's folder belong to the admin group. Its name comes from
the project's Admin Group attribute; a project without one keeps the old `{group}admin`. Course folders
wait for the admin group to reach AD with a GID, as they wait for the course group.
"""

from pathlib import Path
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User

from coldfront.core.allocation.models import AllocationUserStatusChoice

from storage.constants import ADMIN_GROUP_ATTRIBUTE_NAME, CLUSTER_PATH_ATTRIBUTE_NAME, GROUP_ATTRIBUTE_NAME
from storage.directory_structure import tasks as directory_tasks
from storage.tests.helpers import RESCHEDULE
from storage.utils import get_allocation_admin_group
from storage.vast import course

COURSE_DIR = "/cluster/tufts/c27sp1bio0196"


@pytest.fixture
def course_allocation(storage_resource, make_allocation, make_project_attribute, project):
    make_project_attribute(project, GROUP_ATTRIBUTE_NAME, "c27sp1bio0196")
    return make_allocation(
        project,
        storage_resource,
        attributes={CLUSTER_PATH_ATTRIBUTE_NAME: COURSE_DIR, "directory_creation": "hpc_course"},
    )


@pytest.fixture
def with_admin_group(make_project_attribute, project):
    make_project_attribute(project, ADMIN_GROUP_ATTRIBUTE_NAME, "bio0196instructors")


@pytest.fixture
def student(course_allocation):
    """student01, an Active user of the course allocation."""
    course_allocation.allocationuser_set.create(
        user=User.objects.create(username="student01"),
        status=AllocationUserStatusChoice.objects.get_or_create(name="Active")[0],
    )
    return "student01"


def groups_without_a_gid(*names):
    """An AD stand-in's get_ad_group answer: these groups have no GID yet, any other has one."""
    return lambda name: {"gidNumber": [] if name in names else [2000], "objectSid": ["S-1-5-21-1"]}


# --- the name ---------------------------------------------------------------------------------------


def test_the_admin_group_is_the_projects_admin_group_attribute(course_allocation, with_admin_group):
    assert get_allocation_admin_group(course_allocation) == "bio0196instructors"


def test_without_the_attribute_it_is_the_group_followed_by_admin(course_allocation):
    assert get_allocation_admin_group(course_allocation) == "c27sp1bio0196admin"


def test_without_a_group_there_is_no_admin_group(storage_resource, make_allocation, project):
    allocation = make_allocation(project, storage_resource)

    assert get_allocation_admin_group(allocation) is None


# --- a course member's folder ---------------------------------------------------------------------


def test_a_course_members_folder_is_in_the_admin_group(course_allocation, with_admin_group, student, ad_search):
    with patch("storage.directory_structure.tasks.create_course_member_folder") as mock_folder:
        directory_tasks.create_member_folder(course_allocation.pk, "hpc_course", student)

    mock_folder.assert_called_once_with(Path(COURSE_DIR), student, "bio0196instructors")


@patch(RESCHEDULE)
def test_a_course_members_folder_waits_for_the_admin_groups_gid(
    mock_schedule, course_allocation, with_admin_group, student, ad_search
):
    ad_search.get_ad_group.side_effect = groups_without_a_gid("bio0196instructors")

    with patch("storage.directory_structure.tasks.create_course_member_folder") as mock_folder:
        result = directory_tasks.create_member_folder(course_allocation.pk, "hpc_course", student)

    mock_folder.assert_not_called()
    assert result["message"].startswith("scheduled:Group bio0196instructors is in AD but has no GID yet")


def test_a_project_members_folder_doesnt_look_for_an_admin_group(
    course_allocation, with_admin_group, student, ad_search
):
    ad_search.get_ad_group.side_effect = groups_without_a_gid("bio0196instructors")

    with patch("storage.directory_structure.tasks.create_project_member_folder") as mock_folder:
        directory_tasks.create_member_folder(course_allocation.pk, "hpc_project", student)

    mock_folder.assert_called_once()
    looked_up = [call.args[0] for call in ad_search.get_ad_group.call_args_list]
    assert "bio0196instructors" not in looked_up


# --- the whole course tree --------------------------------------------------------------------------


def test_the_course_tree_uses_the_admin_group(course_allocation, with_admin_group, ad_search):
    with patch("storage.directory_structure.tasks.create_course_folders") as mock_folders:
        directory_tasks.create_folders(course_allocation.pk, "hpc_course")

    assert mock_folders.call_args.kwargs["admin_group"] == "bio0196instructors"


@patch(RESCHEDULE)
def test_the_course_tree_waits_for_the_admin_groups_gid(mock_schedule, course_allocation, with_admin_group, ad_search):
    ad_search.get_ad_group.side_effect = groups_without_a_gid("bio0196instructors")

    with patch("storage.directory_structure.tasks.create_course_folders") as mock_folders:
        result = directory_tasks.create_folders(course_allocation.pk, "hpc_course")

    mock_folders.assert_not_called()
    assert result["message"].startswith("scheduled:Group bio0196instructors is in AD but has no GID yet")


# --- the VAST course share ---------------------------------------------------------------------------


@pytest.fixture
def vast_stubbed():
    with (
        patch("storage.vast.course.provision_share") as provision,
        patch("storage.vast.course.check_folder"),
        patch("storage.vast.course.native_path_to_cluster_path", return_value=COURSE_DIR),
        patch("storage.vast.course.create_course_folders") as folders,
    ):
        yield provision, folders


def test_the_course_share_makes_its_folders_in_the_admin_group(
    course_allocation, with_admin_group, ad_search, vast_stubbed
):
    _, folders = vast_stubbed

    course.create_course_share("/projects/c27sp1bio0196", 10, "pi01", "c27sp1bio0196", "hpc", course_allocation.pk)

    assert folders.call_args.kwargs["admin_group"] == "bio0196instructors"


@patch("coldfront_utils.tasks.reschedulable.schedule")
def test_the_course_share_waits_for_the_admin_groups_gid_before_touching_vast(
    mock_schedule, course_allocation, with_admin_group, ad_search, vast_stubbed
):
    provision, folders = vast_stubbed
    ad_search.get_ad_group.side_effect = groups_without_a_gid("bio0196instructors")

    course.create_course_share(
        "/projects/c27sp1bio0196", 10, "pi01", "c27sp1bio0196", "hpc", course_allocation.pk, retries=2
    )

    provision.assert_not_called()
    folders.assert_not_called()
    mock_schedule.assert_called_once()
