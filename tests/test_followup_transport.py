import socket
from unittest.mock import Mock

import pytest
from requests import Response
from requests.exceptions import HTTPError

from internetarchive.session import ArchiveSession


def test_session_does_not_patch_socket(tmp_path):
    connect = socket.socket.connect
    config = tmp_path / 'ia.ini'
    config.write_text('')
    with ArchiveSession(config_file=str(config)) as session:
        assert socket.socket.connect is connect
        assert session.get_connection_info() == {}


def test_metadata_preserves_http_exception(session, monkeypatch):
    response = Response()
    response.status_code = 503
    error = HTTPError('unavailable', response=response)
    monkeypatch.setattr(session, 'get', Mock(side_effect=error))
    with pytest.raises(HTTPError) as caught:
        session.get_metadata('item')
    assert caught.value is error
    assert caught.value.response is response
