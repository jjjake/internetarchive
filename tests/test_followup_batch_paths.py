from unittest.mock import Mock

from requests import Response


def test_mapped_path_directory_uses_remote_prefix(nasa_item, tmp_path, monkeypatch):
    directory = tmp_path / 'local'
    directory.mkdir()
    (directory / 'file.txt').write_bytes(b'hello')
    response = Response()
    response.status_code = 200
    upload = Mock(return_value=response)
    monkeypatch.setattr(nasa_item, 'upload_file', upload)
    nasa_item.upload({'remote': directory})
    assert upload.call_args.kwargs['key'] == 'remote/file.txt'
    assert upload.call_args.kwargs['headers']['x-archive-size-hint'] == '5'


def test_batch_normalizes_explicit_remote_name(nasa_item, tmp_path, monkeypatch):
    file = tmp_path / 'file'
    file.write_bytes(b'hello')
    response = Response()
    response.status_code = 200
    upload = Mock(return_value=response)
    monkeypatch.setattr(nasa_item, 'upload_file', upload)
    nasa_item.upload({'/remote/file': file})
    assert upload.call_args.kwargs['key'] == 'remote/file'
