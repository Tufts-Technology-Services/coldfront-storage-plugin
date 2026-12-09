"""VAST's quota listing, shared by the batch tasks for one client config.

The nightly batch queues a task per storage resource, all at once, and several resources share a
client config (rstore has four). The listing took 20-31s on RStore, and four at once ran past the
client's 30s read limit (2026-12-07). Now one task lists and the others wait for its answer.
"""

import threading
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache

from storage.vast import vast
from storage.vast.errors import VastQuotaListingError


def vast_quota(path, quota_id=1):
    """A quota as VAST lists it, with more fields than the plugin keeps."""
    return {"id": quota_id, "path": path, "soft_limit": 10**12, "hard_limit": None, "pretty_state": "OK"}


KEPT = {"path": "/rstore/lab", "soft_limit": 10**12, "hard_limit": None, "pretty_state": "OK"}


@pytest.fixture(autouse=True)
def fresh_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def vast_client():
    """The VAST client get_vast_client gives, for any client config."""
    client = MagicMock()
    client.get_quotas.return_value = [vast_quota("/rstore/lab")]
    with patch("storage.vast.vast.get_vast_client", return_value=client):
        yield client


@pytest.fixture
def no_waiting():
    """A waiting task's pause, made instant so the tests don't take the poll interval each time."""
    with patch("storage.vast.vast.time.sleep") as sleep:
        yield sleep


def test_the_listing_keeps_only_the_fields_the_plugin_uses(vast_client):
    assert vast.get_all_quotas("rstore") == [KEPT]


def test_the_listing_gets_longer_than_other_requests_but_less_than_a_task_has(vast_client):
    """django-q stops a task at 120s; the listing has to leave time to update the allocations."""
    vast.get_all_quotas("rstore")

    vast_client.get_quotas.assert_called_once_with(timeout=vast.QUOTA_LISTING_TIMEOUT)
    assert vast.QUOTA_LISTING_TIMEOUT.read_timeout == 75
    assert vast.QUOTA_LISTING_TIMEOUT.connect_timeout == 10


def test_the_listing_is_kept_for_the_next_task(vast_client):
    vast.get_all_quotas("rstore")

    assert vast.get_all_quotas("rstore") == [KEPT]
    assert vast_client.get_quotas.call_count == 1


def test_each_client_config_has_its_own_listing(vast_client):
    vast.get_all_quotas("rstore")
    vast.get_all_quotas("hpc")

    assert vast_client.get_quotas.call_count == 2


def test_a_task_waits_for_the_listing_another_is_getting(vast_client, no_waiting):
    """Rather than asking VAST for it too, which is what ran the listing past its timeout."""
    listing_started, finish_listing = threading.Event(), threading.Event()

    def slow_listing(**kwargs):
        listing_started.set()
        finish_listing.wait(timeout=5)
        return [vast_quota("/rstore/lab")]

    vast_client.get_quotas.side_effect = slow_listing
    first_task = threading.Thread(target=vast.get_all_quotas, args=("rstore",))
    first_task.start()
    assert listing_started.wait(timeout=5)

    def first_task_answers(seconds):
        finish_listing.set()
        first_task.join(timeout=5)

    no_waiting.side_effect = first_task_answers

    assert vast.get_all_quotas("rstore") == [KEPT]
    assert vast_client.get_quotas.call_count == 1
    no_waiting.assert_called_with(vast.QUOTA_LISTING_POLL_SECONDS)


def test_the_task_that_lists_gets_vasts_own_error(vast_client):
    vast_client.get_quotas.side_effect = TimeoutError("read timed out")

    with pytest.raises(TimeoutError, match="read timed out"):
        vast.get_all_quotas("rstore")


def test_a_failed_listing_fails_the_tasks_waiting_on_it_without_asking_again(vast_client):
    """They'd each send the same slow listing in turn, and run into django-q's limit."""
    vast_client.get_quotas.side_effect = TimeoutError("read timed out")
    with pytest.raises(TimeoutError):
        vast.get_all_quotas("rstore")

    with pytest.raises(VastQuotaListingError, match="rstore.*read timed out"):
        vast.get_all_quotas("rstore")
    assert vast_client.get_quotas.call_count == 1


def test_a_failed_listing_doesnt_stop_another_client_configs(vast_client):
    vast_client.get_quotas.side_effect = [TimeoutError("read timed out"), [vast_quota("/rstore/lab")]]
    with pytest.raises(TimeoutError):
        vast.get_all_quotas("rstore")

    assert vast.get_all_quotas("hpc") == [KEPT]


def test_a_failed_listing_is_tried_again_once_its_kept_time_is_up(vast_client):
    vast_client.get_quotas.side_effect = [TimeoutError("read timed out"), [vast_quota("/rstore/lab")]]
    with patch("storage.vast.vast.QUOTA_LISTING_FAILURE_SECONDS", 0.05):
        with pytest.raises(TimeoutError):
            vast.get_all_quotas("rstore")
        threading.Event().wait(0.1)

        assert vast.get_all_quotas("rstore") == [KEPT]


def test_a_task_lists_for_itself_when_the_one_listing_was_stopped(vast_client, no_waiting):
    """django-q stops a task at 120s; its hold on the listing runs out, and a waiting task takes over."""
    listing_started, stopped_task_ends = threading.Event(), threading.Event()
    answers = iter([None, [vast_quota("/rstore/lab")]])

    def listing(**kwargs):
        answer = next(answers)
        if answer is None:
            # the task that is stopped: it never answers while the other is waiting
            listing_started.set()
            stopped_task_ends.wait(timeout=5)
            return [vast_quota("/rstore/stale")]
        return answer

    vast_client.get_quotas.side_effect = listing
    with patch("storage.vast.vast.QUOTA_LISTING_LOCK_SECONDS", 0.05):
        stopped_task = threading.Thread(target=vast.get_all_quotas, args=("rstore",))
        stopped_task.start()
        assert listing_started.wait(timeout=5)
        no_waiting.side_effect = lambda seconds: threading.Event().wait(0.1)

        assert vast.get_all_quotas("rstore") == [KEPT]

    assert vast_client.get_quotas.call_count == 2
    stopped_task_ends.set()
    stopped_task.join(timeout=5)
