import io
from unittest.mock import Mock

from requests.exceptions import ReadTimeout


class _Sink(io.BytesIO):
    def close(self):
        # Keep the captured output available for assertions.
        pass


def _response():
    response = Mock()
    response.headers = {}
    response.status_code = 200
    return response


def test_request_retry_preserves_external_destination(nasa_item, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    file = nasa_item.get_file('nasa_meta.xml')
    local = tmp_path / file.name
    local.write_bytes(b'local')
    before = local.stat().st_mtime_ns
    sink = _Sink()
    response = _response()
    response.iter_content.return_value = iter([b'download'])
    get = Mock(side_effect=[ReadTimeout('request'), response])
    monkeypatch.setattr(file.item.session, 'get', get)
    monkeypatch.setattr('internetarchive.files.sleep', lambda _: None)
    assert file.download(fileobj=sink, retries=1) is True
    assert sink.getvalue() == b'download'
    assert local.read_bytes() == b'local'
    assert local.stat().st_mtime_ns == before
    assert 'Range' not in get.call_args.kwargs['headers']


def test_partial_external_transfer_is_not_replayed(nasa_item, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    file = nasa_item.get_file('nasa_meta.xml')
    sink = _Sink()
    response = _response()

    def chunks():
        yield b'partial'
        raise ReadTimeout('interrupted')

    response.iter_content.return_value = chunks()
    get = Mock(return_value=response)
    monkeypatch.setattr(file.item.session, 'get', get)
    assert file.download(fileobj=sink, retries=1, ignore_errors=True) is False
    assert sink.getvalue() == b'partial'
    get.assert_called_once()
    assert not (tmp_path / file.name).exists()
