"""A change request can't change the quota of an allocation on a usage-only resource (StorageHandler.usage_only):
the change request page leaves the quota out, so it can't be asked for. Other changes are still offered.

Storage replaces ColdFront's AllocationChangeView in ready(), as billing does; billing's view subclasses
whatever is in place when it's imported, so both last as long as storage's ready() runs first. W004 says
when the change request page in use isn't storage's.
"""

import pytest
from django.contrib.messages import get_messages
from django.urls import reverse

import coldfront.core.allocation.views as allocation_views

from storage.checks import check_change_request_view
from storage.constants import QUOTA_ATTRIBUTE_NAME
from storage.models import StorageHandler
from storage.views import AllocationChangeView as StorageAllocationChangeView

OTHER = "Notes for staff"


@pytest.fixture(autouse=True)
def changeable_types(make_allocation_attribute_type):
    """The quota and another attribute, both changeable by a change request."""
    for name in (QUOTA_ATTRIBUTE_NAME, OTHER):
        attribute_type = make_allocation_attribute_type(name)
        attribute_type.is_changeable = True
        attribute_type.save()


@pytest.fixture
def handler(storage_resource):
    return StorageHandler.objects.create(resource=storage_resource, usage_only=True)


@pytest.fixture
def allocation(make_allocation, project, storage_resource):
    return make_allocation(
        project, storage_resource, attributes={QUOTA_ATTRIBUTE_NAME: "3.5", OTHER: "none"}, is_changeable=True
    )


def change_page(client, superuser, allocation):
    client.force_login(superuser)
    return client.get(reverse("allocation-change", args=[allocation.pk]))


def offered(response):
    return [attribute["name"] for attribute in response.context["attributes"]]


def test_the_change_request_page_is_storages():
    assert issubclass(allocation_views.AllocationChangeView, StorageAllocationChangeView)


def test_a_usage_only_allocations_quota_is_not_offered(client, superuser, handler, allocation):
    response = change_page(client, superuser, allocation)

    assert offered(response) == [OTHER]
    assert any("usage" in str(message) for message in get_messages(response.wsgi_request))


def test_the_quota_is_left_out_of_what_a_post_can_change(handler, allocation):
    """The page's POST builds its form from the same list, so a posted quota has nowhere to go."""
    names = [
        attribute["name"] for attribute in StorageAllocationChangeView().get_allocation_attributes_to_change(allocation)
    ]

    assert names == [OTHER]


def test_other_storage_allocations_are_offered_their_quota(client, superuser, storage_resource, allocation):
    StorageHandler.objects.create(resource=storage_resource, usage_only=False)

    response = change_page(client, superuser, allocation)

    assert sorted(offered(response)) == sorted([QUOTA_ATTRIBUTE_NAME, OTHER])
    assert not any("usage" in str(message) for message in get_messages(response.wsgi_request))


def test_allocations_on_a_resource_without_a_handler_are_offered_their_quota(client, superuser, allocation):
    assert sorted(offered(change_page(client, superuser, allocation))) == sorted([QUOTA_ATTRIBUTE_NAME, OTHER])


def test_no_warning_when_the_page_in_use_is_storages_or_a_subclass(monkeypatch):
    assert check_change_request_view(None) == []

    monkeypatch.setattr(allocation_views, "AllocationChangeView", type("Later", (StorageAllocationChangeView,), {}))
    assert check_change_request_view(None) == []


def test_a_warning_when_the_page_in_use_is_not_storages(monkeypatch):
    """Another plugin replaced the page with a subclass of ColdFront's, made before storage's ready() ran."""
    monkeypatch.setattr(
        allocation_views, "AllocationChangeView", type("Earlier", (StorageAllocationChangeView.__mro__[1],), {})
    )

    [warning] = check_change_request_view(None)

    assert warning.id == "storage.W004"
    assert "Earlier" in warning.msg
