from django.contrib import messages
from django.shortcuts import get_object_or_404

from coldfront.core.allocation.models import Allocation
from coldfront.core.allocation.views import AllocationAttributeEditView as ColdfrontAllocationAttributeEditView
from coldfront.core.allocation.views import AllocationChangeView as ColdfrontAllocationChangeView

from ..constants import QUOTA_ATTRIBUTE_NAME
from ..forms import AllocationAttributeEditForm
from ..utils import on_usage_only_resource


class AllocationAttributeEditView(ColdfrontAllocationAttributeEditView):
    formset_class = AllocationAttributeEditForm

    def get_allocation_attributes_to_change(self, allocation_obj):
        attributes_to_change = allocation_obj.allocationattribute_set.select_related("allocation_attribute_type").all()

        attributes_to_change = [
            {
                "attribute_pk": attribute.pk,
                "name": attribute.allocation_attribute_type.name,
                "orig_value": attribute.value,
                "value": attribute.value,
                "is_private": attribute.allocation_attribute_type.is_private,
                # the quota changes only through a change request, which ticketing follows to done
                "read_only": attribute.allocation_attribute_type.name == QUOTA_ATTRIBUTE_NAME,
            }
            for attribute in attributes_to_change
        ]

        return attributes_to_change


class AllocationChangeView(ColdfrontAllocationChangeView):
    """ColdFront's change request page, leaving out the quota of an allocation on a usage-only resource
    (StorageHandler.usage_only): it only reports usage, so its quota can't be asked to change."""

    usage_only_message = (
        "This allocation's storage only reports usage, and has no quota of its own to change: "
        "its quota isn't offered here."
    )

    def get_allocation_attributes_to_change(self, allocation_obj):
        attributes = super().get_allocation_attributes_to_change(allocation_obj)
        if not on_usage_only_resource(allocation_obj):
            return attributes
        return [attribute for attribute in attributes if attribute["name"] != QUOTA_ATTRIBUTE_NAME]

    def get(self, request, *args, **kwargs):
        allocation = get_object_or_404(Allocation, pk=self.kwargs.get("pk"))
        if on_usage_only_resource(allocation):
            messages.info(request, self.usage_only_message)
        return super().get(request, *args, **kwargs)
