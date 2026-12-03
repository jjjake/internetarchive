import hashlib
from unittest.mock import Mock

from requests.exceptions import ReadTimeout


def test_failed_resume_leaves_original_prefix(nasa_item, tmp_path, monkeypatch):
    file = nasa_item.get_file('nasa_meta.xml')
    file.size = 6
    file.md5 = hashlib.md5(b'abcdef').hexdigest()
    path = tmp_path / file.name
    path.write_bytes(b'abc')
    response = Mock(status_code=206, headers={'Content-Range': 'bytes 3-5/6'})

    def interrupted(**kwargs):
        yield b'd'
        raise ReadTimeout('interrupted')

    response.iter_content.side_effect = interrupted
    monkeypatch.setattr(file.item.session, 'get', Mock(return_value=response))
    monkeypatch.setattr('internetarchive.files.sleep', lambda _: None)
    assert file.download(destdir=str(tmp_path), retries=1, ignore_errors=True) is False
    assert path.read_bytes() == b'abc'
    assert list(tmp_path.iterdir()) == [path]


def test_successful_resume_replaces_verified_file(nasa_item, tmp_path, monkeypatch):
    file = nasa_item.get_file('nasa_meta.xml')
    file.size = 6
    file.md5 = hashlib.md5(b'abcdef').hexdigest()
    path = tmp_path / file.name
    path.write_bytes(b'abc')
    response = Mock(status_code=206, headers={'Content-Range': 'bytes 3-5/6'})
    response.iter_content.return_value = [b'def']
    monkeypatch.setattr(file.item.session, 'get', Mock(return_value=response))
    assert file.download(destdir=str(tmp_path), retries=1) is True
    assert path.read_bytes() == b'abcdef'
    assert list(tmp_path.iterdir()) == [path]
