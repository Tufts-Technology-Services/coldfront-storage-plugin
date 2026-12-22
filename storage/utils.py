import functools
import inspect
import logging
import re
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

from coldfront_utils import bytes_to_units, update_allocation_attribute_usage, update_allocation_attribute_value
from coldfront_utils.attribute.attribute import create_allocation_attribute_type
from coldfront_utils.signals import (
    quota_update_failed,
    quota_update_successful,
    share_creation_failed,
    share_creation_successful,
)
from coldfront_utils.tasks import Rescheduled, build_task_result
from coldfront_utils.util.ad_search import ADSearch
from django.conf import settings
from ldap3.core.exceptions import (
    LDAPBindError,
    LDAPCommunicationError,
    LDAPException,
    LDAPResponseTimeoutError,
    LDAPServerPoolExhaustedError,
    LDAPStartTLSError,
)

from coldfront.core.allocation.models import Allocation, AllocationAttributeType, AttributeType
from coldfront.core.project.models import ProjectAttribute
from coldfront.core.resource.models import ResourceAttribute

from .constants import (
    ADMIN_GROUP_ATTRIBUTE_NAME,
    GROUP_ATTRIBUTE_NAME,
    QUOTA_ATTRIBUTE_NAME,
    QUOTA_IN_BYTES_ATTRIBUTE_NAME,
    QUOTA_REPORT_DATE_ATTRIBUTE_NAME,
    QUOTA_UPDATE_MESSAGE_ATTRIBUTE_NAME,
    QUOTA_UPDATE_STATE_ATTRIBUTE_NAME,
    SHARE_CREATION_MESSAGE_ATTRIBUTE_NAME,
    SHARE_CREATION_STATE_ATTRIBUTE_NAME,
    STORAGE_BATCH_FAILURE_THRESHOLD,
    STORAGE_PLUGIN_STORAGE_UNITS,
    USAGE_IN_BYTES_ATTRIBUTE_NAME,
    USAGE_REPORT_DATE_ATTRIBUTE_NAME,
    ProvisionStatus,
)
from .models import StorageHandler

logger = logging.getLogger(__name__)


def _records_task_state(setter):
    """Build a decorator that records a task's state through the given setter.

    The wrapped task must take allocation_pk, positionally or by keyword. It is entered with the
    state set to started; returning records successful, returning a Rescheduled result records
    scheduled, and any exception records failed with the exception as the message before re-raising.

    A task that waits for something puts @reschedulable (coldfront_utils.tasks) inside this
    decorator. A run that schedules its retry returns Rescheduled, recorded here as scheduled with
    its reason; once its retries are used up it raises, and is recorded as failed. Its retry calls
    the decorated task by path, so each run records its own state.

    This means a task body does the work and nothing else: every state write lives here, so a task
    cannot forget a transition or leave an allocation parked in started. A decorated task must not
    call another decorated task, or the two would both record state for the same run.

    Whatever the body returns, the task returns a dict carrying a "message" of "<state>:<reason>",
    so the outcome is readable from the django_q Task result and not only from the allocation.

    Recording successful or failed also sends the matching outcome signal (see the setters), with
    the task function as sender.
    """

    def decorate(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            allocation = _allocation_from_call(func, args, kwargs)
            # the wrapper, not func, is the sender: the decorated name is what a receiver has to
            # hand, so that is what sender=... has to match
            setter(allocation, ProvisionStatus.STARTED, sender=wrapper)
            try:
                result = func(*args, **kwargs)
            except Exception as e:
                logger.error(f"{func.__qualname__} failed for allocation {allocation.pk}: {e}")
                setter(allocation, ProvisionStatus.FAILED, str(e), sender=wrapper, exception=e)
                raise
            if isinstance(result, Rescheduled):
                reason = result["reason"]
                logger.info(f"{func.__qualname__} is scheduled to run again for allocation {allocation.pk}: {reason}")
                setter(allocation, ProvisionStatus.SCHEDULED, reason, sender=wrapper)
                # a plain dict for django-q to store: a pickled Rescheduled would tie every stored
                # result to where coldfront_utils keeps that class
                return dict(result)
            payload = build_task_result(ProvisionStatus.SUCCESSFUL, "", result)
            setter(allocation, ProvisionStatus.SUCCESSFUL, sender=wrapper, result=payload)
            return payload

        return wrapper

    return decorate


def _announce_outcome(successful, failed, sender, allocation, state, message, result, exception) -> None:
    """Send the outcome signal for a final state, without letting a receiver change the outcome.

    Nothing is sent for started or scheduled, which aren't outcomes. send_robust, not send: the
    state is recorded by this point, so a receiver blowing up must not propagate out of the task --
    have django_q record as failed something that succeeded, or replace a failed task's own
    exception. Receiver failures are logged instead.
    """
    if state == ProvisionStatus.SUCCESSFUL:
        signal, arguments = successful, {"result": result if result is not None else build_task_result(state, message)}
    elif state == ProvisionStatus.FAILED:
        signal, arguments = failed, {"message": message, "exception": exception}
    else:
        return
    for receiver, response in signal.send_robust(sender=sender, allocation=allocation, **arguments):
        if isinstance(response, Exception):
            logger.exception(
                f"receiver {getattr(receiver, '__qualname__', receiver)} failed handling the {state} outcome of "
                f"{getattr(sender, '__qualname__', sender)} for allocation {allocation.pk}: {response}",
                exc_info=response,
            )


def _allocation_from_call(func, args, kwargs):
    """Find the allocation a task was called for, however it was given allocation_pk.

    Keywords the task body doesn't take are left out: @reschedulable adds `retries` and `wait` to a
    retried call, and takes them off again before the body runs.
    """
    signature = inspect.signature(func)
    if not any(p.kind is p.VAR_KEYWORD for p in signature.parameters.values()):
        kwargs = {name: value for name, value in kwargs.items() if name in signature.parameters}
    bound = signature.bind(*args, **kwargs)
    bound.apply_defaults()
    return Allocation.objects.get(id=bound.arguments["allocation_pk"])


def record_reported_quota(allocation, quota_bytes: int) -> None:
    """Record the quota the storage system reports for an allocation: its bytes, the quota attribute in the
    plugin's units, and the report date. What the nightly quota batch writes, and a quota update writes
    back."""
    update_allocation_attribute_value(allocation, QUOTA_IN_BYTES_ATTRIBUTE_NAME, quota_bytes)
    quota = round(bytes_to_units(quota_bytes, STORAGE_PLUGIN_STORAGE_UNITS), 2)
    if not _same_number(allocation.get_attribute(QUOTA_ATTRIBUTE_NAME, expand=False, typed=False), quota):
        update_allocation_attribute_value(allocation, QUOTA_ATTRIBUTE_NAME, quota)
    # local time, as the batch has always written it: the storage systems give no time of their own
    update_allocation_attribute_value(allocation, QUOTA_REPORT_DATE_ATTRIBUTE_NAME, datetime.now().isoformat())


def _same_number(stored, number: float) -> bool:
    """Whether a stored attribute value is `number`, compared as numbers: "16" from a change request and
    16.0 from the storage system are the same quota, and rewriting one as the other adds a history row."""
    try:
        return float(stored) == number
    except (TypeError, ValueError):
        return False


def set_share_creation_state(
    allocation, state: ProvisionStatus, message: str = "", *, sender, result=None, exception=None
) -> None:
    """Record how share creation is going for an allocation, and why.

    Recording successful or failed then sends share_creation_successful or share_creation_failed
    (coldfront_utils.signals) from `sender`, the task recording it: with `result` on success (the
    dict the task returns; built from the state when not given), and with the message and
    `exception` on failure. Every path that reaches a final state comes through here, so they all
    send, decorated tasks or not.
    """
    _set_task_state(
        allocation, SHARE_CREATION_STATE_ATTRIBUTE_NAME, SHARE_CREATION_MESSAGE_ATTRIBUTE_NAME, state, message
    )
    _announce_outcome(
        share_creation_successful, share_creation_failed, sender, allocation, state, message, result, exception
    )


def set_quota_update_state(
    allocation, state: ProvisionStatus, message: str = "", *, sender, result=None, exception=None
) -> None:
    """Record how a quota update is going for an allocation, and why.

    Sends quota_update_successful or quota_update_failed on a final state; see
    set_share_creation_state.
    """
    _set_task_state(allocation, QUOTA_UPDATE_STATE_ATTRIBUTE_NAME, QUOTA_UPDATE_MESSAGE_ATTRIBUTE_NAME, state, message)
    _announce_outcome(
        quota_update_successful, quota_update_failed, sender, allocation, state, message, result, exception
    )


def _set_task_state(
    allocation, state_attribute_name, message_attribute_name, state: ProvisionStatus, message: str
) -> None:
    _write_task_attribute(allocation, state_attribute_name, state)
    # the message is written on every transition, including the ones with nothing to say, so that a
    # reason can never outlive the state that it explained
    _write_task_attribute(allocation, message_attribute_name, message)


def _write_task_attribute(allocation, attribute_name, value) -> None:
    """Write a task's state or message, creating its attribute type if it has gone missing.

    Migration 0003 creates these types, but under the names configured when it ran: one renamed
    through the environment since, or deleted, would otherwise fail every write. In the decorator's
    failure path that error would replace the task's own. Costs nothing while the type exists.
    """
    try:
        update_allocation_attribute_value(allocation, attribute_name, value)
    except AllocationAttributeType.DoesNotExist:
        logger.warning(f"Allocation attribute type {attribute_name!r} is missing; creating it")
        create_allocation_attribute_type(attribute_name, "Text", is_private=True)
        update_allocation_attribute_value(allocation, attribute_name, value)


#: Decorate a share creation task; it records into the share creation state and message attributes.
records_share_creation_state = _records_task_state(set_share_creation_state)

#: Decorate a quota update task; it records into the quota update state and message attributes.
records_quota_update_state = _records_task_state(set_quota_update_state)


def on_usage_only_resource(allocation) -> bool:
    """Whether the allocation is on a resource whose StorageHandler is usage_only. Quiet for allocations
    on no storage resource, unlike tasks.get_storage_handler: pages ask this of every allocation."""
    return StorageHandler.objects.filter(resource__in=allocation.resources.all(), usage_only=True).exists()


def get_client_config(client_key):
    client_match = [i for i in settings.STORAGE_PLUGIN_CLIENTS if i["client_key"] == client_key]
    if not client_match:
        raise ValueError(f"No configuration found for storage plugin client with key '{client_key}'")
    return client_match[0]


def update_allocation_usage(allocation, new_usage_bytes, report_date=None):
    """
    Task to update storage usage for an allocation. This is intended to be called when an allocation is created or updated for a resource, in order to ensure that the storage usage for the allocation is updated in the storage system accordingly.
    """
    update_allocation_attribute_value(allocation, USAGE_IN_BYTES_ATTRIBUTE_NAME, new_usage_bytes)
    update_allocation_attribute_usage(
        allocation, QUOTA_ATTRIBUTE_NAME, round(bytes_to_units(new_usage_bytes, STORAGE_PLUGIN_STORAGE_UNITS), 2)
    )
    if report_date:
        update_allocation_attribute_value(allocation, USAGE_REPORT_DATE_ATTRIBUTE_NAME, report_date.isoformat())
    else:
        update_allocation_attribute_value(allocation, USAGE_REPORT_DATE_ATTRIBUTE_NAME, datetime.now().isoformat())


def render_template_string(template_string, allocation_id):
    matches = re.findall(r"\{(.*?)\}", template_string)
    context = []
    for match in matches:
        context.append((match, parse_context_reference(match, allocation_id)))

    # Extract the key inside braces and return the value from the dict
    def replace_func(match):
        key = match.group(1)  # Contents of the capture group ([^}]+)
        for context_key, context_value in context:
            if context_key == key:
                return context_value
        return match.group(0)

    # ([^}]+) matches one or more characters that are NOT a closing brace
    new_text = re.sub(r"\{([^}]+)\}", replace_func, template_string)
    return new_text


def parse_context_reference(reference, allocation_id):
    """
    Parses a context reference in the format 'model.attribute' and retrieves the corresponding value.
    The model can be 'project' or 'resource', and the attribute is the name of the attribute to retrieve.
     :param reference: The context reference string to parse.
    :param allocation_id: The ID of the allocation for which to retrieve the context.
    :return: The value of the referenced attribute."""
    reference_parts = reference.split(".")
    if len(reference_parts) < 2:
        raise ValueError(f"Invalid context reference: {reference}. Expected format 'model.attribute'.")
    if len(reference_parts) > 2:
        raise ValueError(
            f"Invalid context reference: {reference}. Expected format 'model.attribute', but got more than one dot."
        )
    model_name = reference_parts[0].strip().lower()
    attribute_name = reference_parts[1].strip().strip('"').strip("'")
    if model_name not in ["project", "resource"]:
        raise ValueError(f"Invalid model name in context reference: {model_name}. Expected 'project' or 'resource'.")
    allocation = Allocation.objects.get(id=allocation_id)
    if model_name == "project":
        attribute_match = ProjectAttribute.objects.filter(
            project=allocation.project, proj_attr_type__name__iexact=attribute_name
        )
        if not attribute_match.exists():
            raise ValueError(
                f"Project attribute '{attribute_name}' not found for project '{allocation.project.title}'."
            )
        return attribute_match.first().value
    elif model_name == "resource":
        attribute_match = ResourceAttribute.objects.filter(
            resource=allocation.get_parent_resource, resource_attribute_type__name__iexact=attribute_name
        )
        if not attribute_match.exists():
            raise ValueError(
                f"Resource attribute '{attribute_name}' not found for resource '{allocation.get_parent_resource.name}'."
            )
        return attribute_match.first().value


def get_attribute_value(allocation_id, template_string):
    """
    Retrieves the value for an allocation attribute based on the provided blueprint.
    If the blueprint value contains template variables, it renders the template using the allocation context.

    :param allocation_id: The ID of the allocation for which to retrieve the attribute value.
    :param template_string: The template string defining the attribute and its value template.
    :return: The rendered attribute value as a string.
    """
    if "{" in template_string and "}" in template_string:
        return render_template_string(template_string, allocation_id)
    else:
        return template_string


def stamp_allocation_requester(allocation, requester_username):
    create_private_allocation_attribute(
        allocation, "allocation_requester", f"{requester_username}:{datetime.now(timezone.utc).isoformat()}"
    )


def stamp_allocation_approver(allocation, approver_username):
    create_private_allocation_attribute(
        allocation, "allocation_approver", f"{approver_username}:{datetime.now(timezone.utc).isoformat()}"
    )


def stamp_quota_requester(allocation, requester_username):
    create_private_allocation_attribute(
        allocation, "quota_requester", f"{requester_username}:{datetime.now(timezone.utc).isoformat()}"
    )


def stamp_quota_approver(allocation, approver_username):
    create_private_allocation_attribute(
        allocation, "quota_approver", f"{approver_username}:{datetime.now(timezone.utc).isoformat()}"
    )


def create_private_allocation_attribute(allocation, attribute_name, attribute_value):
    attr_type, _ = AllocationAttributeType.objects.get_or_create(
        name=attribute_name,
        attribute_type=AttributeType.objects.get(name="Text"),
        defaults={"is_private": True, "is_unique": False},
    )
    allocation.allocationattribute_set.create(
        allocation_attribute_type=attr_type,
        value=attribute_value,
    )


def validate_username(name):
    """
    Validate the username. Must be alphanumeric, lowercase, and start with a letter.
    """
    is_valid = name.isalnum() and len(name) < 10 and len(name) > 2 and name.islower() and name[0].isalpha()
    if not is_valid:
        raise ValueError(f"Invalid name for user: {name}")


def validate_groupname(name, max_length=35):
    """
    Validate the group name. a little longer than usernames, also allows underscores and dashes
    except for the first or last character.
    """
    if name.lower() in ["tts_rsch_beta_cluster_login", "tts_rsch_hpc_cluster_login"]:
        raise ValueError(f"Group name {name.lower()} is reserved and cannot be used.")
    is_valid = (
        re.match("^[a-z0-9_-]+$", name)
        and len(name) < max_length
        and name.islower()
        and name[0].isalpha()
        and name[-1].isalnum()
    )
    if not is_valid:
        raise ValueError(f"Invalid name for group: {name}")


def validate_dirname(name, max_length=30):
    """
    Validate the directory name. a little longer than usernames, also allows underscores and dashes
    except for the first character."""
    is_valid = re.match("^[a-z0-9_-]+$", name) and len(name) < max_length and name.islower() and name[0].isalpha()
    if not is_valid:
        raise ValueError(f"Invalid name for directory: {name}")


def get_allocation_group(allocation):
    group = None
    aa = allocation.allocationattribute_set.filter(
        allocation_attribute_type__name=GROUP_ATTRIBUTE_NAME
    )  # make sure the group attribute type exists
    if aa.exists():
        group = aa.first().value
    else:
        pa = allocation.project.projectattribute_set.filter(proj_attr_type__name=GROUP_ATTRIBUTE_NAME)
        if pa.exists():
            group = pa.first().value
    return group


def get_allocation_admin_group(allocation):
    """The group a course allocation's folders belong to: the project's Admin Group attribute, or
    `{group}admin` for a project without one. None when the allocation has no group at all.

    user_management keeps the project's PI and Managers in the Admin Group.
    """
    admin_group = (
        allocation.project.projectattribute_set.filter(proj_attr_type__name=ADMIN_GROUP_ATTRIBUTE_NAME)
        .values_list("value", flat=True)
        .first()
    )
    if admin_group and admin_group.strip():
        return admin_group.strip()
    group = get_allocation_group(allocation)
    # the name course folders used before projects had an Admin Group attribute
    return f"{group.strip()}admin" if group else None


class ActiveDirectoryNotReadyError(Exception):
    """AD can't yet give a task what it needs. Tasks catch this to wait and retry."""


class ActiveDirectoryNotFoundError(ActiveDirectoryNotReadyError):
    def __init__(self, message="Active Directory entry not found"):
        self.message = message
        super().__init__(self.message)


class ActiveDirectoryUnavailableError(ActiveDirectoryNotReadyError):
    def __init__(self, message="Active Directory could not be reached"):
        self.message = message
        super().__init__(self.message)


class UserNotFoundError(ActiveDirectoryNotFoundError):
    def __init__(self, message="User not found in Active Directory"):
        self.message = message
        super().__init__(self.message)


class UIDNotFoundError(ActiveDirectoryNotFoundError):
    def __init__(self, message="UID not found in Active Directory"):
        self.message = message
        super().__init__(self.message)


class GroupNotFoundError(ActiveDirectoryNotFoundError):
    def __init__(self, message="Group not found in Active Directory"):
        self.message = message
        super().__init__(self.message)


class GIDNotFoundError(ActiveDirectoryNotFoundError):
    def __init__(self, message="GID not found in Active Directory"):
        self.message = message
        super().__init__(self.message)


#: ldap3 errors that mean AD couldn't be reached or didn't answer, rather than that the lookup was
#: wrong (an invalid filter, say): a task waits and retries on these.
AD_UNAVAILABLE_ERRORS = (
    LDAPBindError,
    LDAPCommunicationError,
    LDAPResponseTimeoutError,
    LDAPServerPoolExhaustedError,
    LDAPStartTLSError,
)


def lookup_ad_entries(owner=None, group=None, *, require_gid=True):
    """Look up a user and/or a group in AD, checking each has its POSIX id yet.

    Returns (user entry, group entry) as ADSearch returns them, with None for one not asked for.
    Raises UserNotFoundError or UIDNotFoundError for the user, GroupNotFoundError or GIDNotFoundError
    for the group, and ActiveDirectoryUnavailableError if AD can't be reached. All of them are
    ActiveDirectoryNotReadyError: AD can lag behind Grouper and account creation, or be down for a
    while, so a task can retry on it with @reschedulable (coldfront_utils.tasks).

    require_gid=False accepts a group with no gidNumber: SMB-only groups, like RStore's, have none.
    """
    try:
        ad_search = ADSearch("", "")  # binds a connection
    except AD_UNAVAILABLE_ERRORS as e:
        raise ActiveDirectoryUnavailableError(f"Could not connect to AD: {e}") from e
    try:
        user_entry = group_entry = None
        if owner is not None:
            user_entry = ad_search.get_ad_user(owner)
            if not user_entry:
                raise UserNotFoundError(f"Could not find user {owner} in AD")
            if not user_entry.get("uidNumber"):
                raise UIDNotFoundError(f"User {owner} is in AD but has no UID yet")
        if group is not None:
            group_entry = ad_search.get_ad_group(group)
            if not group_entry:
                raise GroupNotFoundError(f"Could not find group {group} in AD")
            if require_gid and not group_entry.get("gidNumber"):
                raise GIDNotFoundError(f"Group {group} is in AD but has no GID yet")
        return user_entry, group_entry
    except AD_UNAVAILABLE_ERRORS as e:
        raise ActiveDirectoryUnavailableError(f"AD did not answer: {e}") from e
    finally:
        # each lookup binds its own connection; don't leave it open in a long-lived worker
        with suppress(LDAPException):
            ad_search.conn.unbind()


class PathAttributeTypeMissingError(ValueError):
    """The attribute type a batch task reads each allocation's storage path from doesn't exist."""


def require_path_attribute_type(attribute_name: str) -> None:
    """Fail a batch task at once if no allocation can have a path under `attribute_name`.

    Without this, a misconfigured or renamed path attribute skips every allocation, and a run that
    refreshed nothing reports success: skipped allocations count neither for nor against a run,
    because pending, denied and expired allocations often have no path.
    """
    if not AllocationAttributeType.objects.filter(name=attribute_name).exists():
        raise PathAttributeTypeMissingError(
            f"Allocation attribute type '{attribute_name}' does not exist, so no allocation has a storage "
            "path under it: it was renamed or deleted, or the storage client config names the wrong one"
        )


class BatchMostlyFailedError(Exception):
    """A batch task went wrong for too many of its allocations to count as having worked."""


@dataclass
class BatchTally:
    """What a batch task did with each of its allocations, reported on the task report.

    updated: got fresh data. unmatched: the storage system had nothing for its path. failed: looking
    it up raised. skipped: it had no usable path to look up, a gap in its attributes rather than a
    fault, so it counts neither for nor against the run.
    """

    updated: int = 0
    unmatched: int = 0
    skipped: int = 0
    failed: int = 0

    def summary(self) -> str:
        counts = [f"{outcome} {count}" for outcome, count in asdict(self).items() if count]
        return ", ".join(counts) or "no allocations"

    def task_result(self) -> dict:
        """Return the task's result, or raise BatchMostlyFailedError if too much of the run went wrong.

        Unmatched counts against the run along with failed: a storage system with nothing for most
        paths is a fault even when no call raised.
        """
        looked_up = self.updated + self.unmatched + self.failed
        went_wrong = self.unmatched + self.failed
        if looked_up and went_wrong / looked_up > STORAGE_BATCH_FAILURE_THRESHOLD:
            raise BatchMostlyFailedError(f"{went_wrong} of {looked_up} allocations went wrong: {self.summary()}")
        return build_task_result(ProvisionStatus.SUCCESSFUL, self.summary())
