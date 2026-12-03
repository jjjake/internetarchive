import hashlib
from unittest.mock import Mock

from requests.exceptions import HTTPError


def _response(status, chunks, headers=None):
    response = Mock()
    response.status_code = status
    response.headers = headers or {}
    response.iter_content.return_value = iter(chunks)
    return response


def _partial(nasa_item, tmp_path):
    file = nasa_item.get_file('nasa_meta.xml')
    file.size = 6
    file.md5 = hashlib.md5(b'abcdef').hexdigest()
    path = tmp_path / file.name
    path.write_bytes(b'abc')
    return file, path


def test_resume_200_restarts_instead_of_appending(nasa_item, tmp_path, monkeypatch):
    file, path = _partial(nasa_item, tmp_path)
    response = _response(200, [b'abcdef'])
    get = Mock(return_value=response)
    monkeypatch.setattr(file.item.session, 'get', get)
    assert file.download(destdir=str(tmp_path)) is True
    assert get.call_args.kwargs['headers']['Range'] == 'bytes=3-'
    assert path.read_bytes() == b'abcdef'
    response.close.assert_called_once()


def test_resume_206_validates_range_and_checksum(nasa_item, tmp_path, monkeypatch):
    file, path = _partial(nasa_item, tmp_path)
    response = _response(206, [b'def'], {'Content-Range': 'bytes 3-5/6'})
    monkeypatch.setattr(file.item.session, 'get', Mock(return_value=response))
    assert file.download(destdir=str(tmp_path)) is True
    assert path.read_bytes() == b'abcdef'


def test_invalid_resume_range_retries_from_zero(nasa_item, tmp_path, monkeypatch):
    file, path = _partial(nasa_item, tmp_path)
    invalid = _response(206, [b'bad'], {'Content-Range': 'bytes 2-5/6'})
    full = _response(200, [b'abcdef'])
    get = Mock(side_effect=[invalid, full])
    monkeypatch.setattr(file.item.session, 'get', get)
    monkeypatch.setattr('internetarchive.files.sleep', lambda _: None)
    assert file.download(destdir=str(tmp_path), retries=1) is True
    invalid.iter_content.assert_not_called()
    assert 'Range' not in get.call_args.kwargs['headers']
    assert path.read_bytes() == b'abcdef'


def test_automatic_416_retries_without_range(nasa_item, tmp_path, monkeypatch):
    file, path = _partial(nasa_item, tmp_path)
    invalid = _response(416, [])
    invalid.raise_for_status.side_effect = HTTPError('range', response=invalid)
    full = _response(200, [b'abcdef'])
    get = Mock(side_effect=[invalid, full])
    monkeypatch.setattr(file.item.session, 'get', get)
    monkeypatch.setattr('internetarchive.files.sleep', lambda _: None)
    assert file.download(destdir=str(tmp_path), retries=1) is True
    assert 'Range' not in get.call_args.kwargs['headers']
    assert path.read_bytes() == b'abcdef'
