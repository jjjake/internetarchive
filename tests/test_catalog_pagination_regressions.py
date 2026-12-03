from io import BytesIO
from unittest.mock import Mock

import pytest
from requests import Response
from requests.exceptions import HTTPError

from internetarchive.catalog import Catalog


def test_catalog_cursor_does_not_mutate_params(session, monkeypatch):
    catalog = Catalog(session)
    response = Mock()
    response.json.return_value = {'value': {'cursor': 'same'}}
    monkeypatch.setattr(catalog, 'make_tasks_request', Mock(return_value=response))
    params = {'cursor': 'same'}
    with pytest.raises(ValueError, match='cursor did not advance'):
        list(catalog.iter_tasks(params))
    assert params == {'cursor': 'same'}


def test_catalog_non_json_error(session, monkeypatch):
    catalog = Catalog(session)
    response = Response()
    response.status_code = 502
    response.url = 'https://archive.org/'
    response.raw = BytesIO(b'<html>Bad gateway</html>')
    monkeypatch.setattr(session, 'get', Mock(return_value=response))
    with pytest.raises(HTTPError) as exc:
        catalog.make_tasks_request({})
    assert exc.value.response is response
