"""check_folder: a folder VAST doesn't have yet is VastViewNotFoundError, which the share tasks wait on."""

from unittest.mock import patch

import pytest
from vast_api_client import VastAPIError, VastNotFoundError

from storage.vast.errors import VastViewNotFoundError
from storage.vast.vast import check_folder


@pytest.fixture
def get_folder():
    with patch("storage.vast.vast.get_vast_client") as get_client:
        yield get_client.return_value.get_folder


def test_returns_the_folder(get_folder):
    get_folder.return_value = {"is_directory": True}
    assert check_folder(" /projects/p ", "hpc") == {"is_directory": True}
    get_folder.assert_called_once_with("/projects/p")


def test_a_missing_folder_is_view_not_found(get_folder):
    get_folder.side_effect = VastNotFoundError(503, "GET", "folders/stat_path", "no such path")
    with pytest.raises(VastViewNotFoundError, match="/projects/p") as raised:
        check_folder("/projects/p", "hpc")
    assert isinstance(raised.value.__cause__, VastNotFoundError)


def test_other_vast_errors_are_raised_as_they_are(get_folder):
    # not a missing folder: waiting for it wouldn't help
    get_folder.side_effect = VastAPIError(500, "GET", "folders/stat_path", "boom")
    with pytest.raises(VastAPIError) as raised:
        check_folder("/projects/p", "hpc")
    assert not isinstance(raised.value, VastViewNotFoundError)
