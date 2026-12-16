"""storage.utils' attribute templates: values such as "{project.group}", filled in from the allocation's
project and resource attributes."""

import pytest

from storage.utils import get_attribute_value, parse_context_reference


def test_a_project_attribute_reference_gives_its_value(
    make_allocation, storage_resource, make_project_attribute, project
):
    make_project_attribute(project, "Group", "smith_lab")
    allocation = make_allocation(project, storage_resource)

    assert parse_context_reference("project.Group", allocation.id) == "smith_lab"


def test_a_template_is_filled_in_from_the_project(make_allocation, storage_resource, make_project_attribute, project):
    make_project_attribute(project, "Group", "smith_lab")
    allocation = make_allocation(project, storage_resource)

    assert get_attribute_value(allocation.id, "/cluster/{project.Group}") == "/cluster/smith_lab"


def test_a_missing_project_attribute_names_the_project(make_allocation, storage_resource, project):
    allocation = make_allocation(project, storage_resource)

    with pytest.raises(ValueError, match=r"Project attribute 'Group' not found for project 'Big, \"Quoted\" Project'"):
        parse_context_reference("project.Group", allocation.id)
