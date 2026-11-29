import hashlib
from unittest.mock import Mock

from requests.exceptions import ChunkedEncodingError, ReadTimeout


def test_zero_download_retries(nasa_item, tmp_path, monkeypatch):
    file = nasa_item.get_file('nasa_meta.xml')
    get = Mock(side_effect=ReadTimeout('timeout'))
    monkeypatch.setattr(file.item.session, 'get', get)
    assert file.download(destdir=str(tmp_path), retries=0, ignore_errors=True) is False
    assert get.call_count == 1


def test_chunked_error_is_retried(nasa_item, tmp_path, monkeypatch):
    file = nasa_item.get_file('nasa_meta.xml')
    first = Mock(headers={}, status_code=200)
    first.iter_content.side_effect = ChunkedEncodingError('broken')
    second = Mock(headers={}, status_code=200)
    second.iter_content.return_value = [b'ok']
    get = Mock(side_effect=[first, second])
    monkeypatch.setattr(file.item.session, 'get', get)
    monkeypatch.setattr('internetarchive.files.sleep', lambda _: None)
    assert file.download(destdir=str(tmp_path), retries=1) is True
    assert get.call_count == 2
    assert (tmp_path / file.name).read_bytes() == b'ok'


def test_response_destination_does_not_validate_local_path(nasa_item, monkeypatch):
    file = nasa_item.get_file('nasa_meta.xml')
    response = Mock(headers={}, status_code=200)
    monkeypatch.setattr(file.item.session, 'get', Mock(return_value=response))
    assert file.download(file_path='../unused', return_responses=True) is response
    response.close.assert_not_called()



def test_full_response_to_resume_is_still_verified(nasa_item, tmp_path, monkeypatch):
    file = nasa_item.get_file('nasa_meta.xml')
    file.size = 6
    file.md5 = hashlib.md5(b'abcdef').hexdigest()
    path = tmp_path / file.name
    path.write_bytes(b'abc')
    response = Mock(headers={}, status_code=200)
    response.iter_content.return_value = [b'xxxxxx']
    monkeypatch.setattr(file.item.session, 'get', Mock(return_value=response))
    assert file.download(destdir=str(tmp_path), retries=0, ignore_errors=True) is False
