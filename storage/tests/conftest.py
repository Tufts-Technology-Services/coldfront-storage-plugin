from unittest.mock import patch

import pytest

# make_user, make_project, make_allocation and the other shared fixtures
pytest_plugins = ["coldfront_utils.testing.fixtures"]


@pytest.fixture(autouse=True)
def ad_search():
    """Stand in for AD everywhere, so no test can reach a real directory. By default every user and
    group exists with its ids; a test makes one missing by changing get_ad_user/get_ad_group."""
    with patch("storage.utils.ADSearch") as ad_search_class:
        instance = ad_search_class.return_value
        instance.get_ad_user.return_value = {"uidNumber": [1000]}
        instance.get_ad_group.return_value = {"gidNumber": [2000], "objectSid": ["S-1-5-21-1"]}
        yield instance


@pytest.fixture
def superuser(make_user):
    return make_user("admin", staff=True, superuser=True)


@pytest.fixture
def regular_user(make_user):
    return make_user("user")


@pytest.fixture
def pi(make_user):
    return make_user("pi", first_name="Pat", last_name="Iota")


@pytest.fixture
def project(make_project, pi):
    """A project whose title exercises CSV quoting. Its PI has no Manager row, as before the shared fixtures."""
    return make_project(pi, title='Big, "Quoted" Project', pi_as_manager=False, project_code="P1", institution="Tufts")


@pytest.fixture
def storage_resource(make_resource):
    return make_resource("hpc-storage")
