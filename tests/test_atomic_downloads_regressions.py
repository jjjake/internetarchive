from unittest.mock import Mock

from requests.exceptions import ReadTimeout


def test_failed_replacement_preserves_existing_file(nasa_item, tmp_path, monkeypatch):
    file = nasa_item.get_file('nasa_meta.xml')
    path = tmp_path / file.name
    path.write_bytes(b'original')
    response = Mock()
    response.status_code = 200
    response.headers = {}

    def chunks(**kwargs):
        yield b'partial'
        raise ReadTimeout('interrupted')

    response.iter_content.side_effect = chunks
    monkeypatch.setattr(file.item.session, 'get', Mock(return_value=response))
    monkeypatch.setattr('internetarchive.files.sleep', lambda seconds: None)
    assert (
        file.download(
            destdir=str(tmp_path), checksum=True, retries=1, ignore_errors=True
        )
        is False
    )
    assert path.read_bytes() == b'original'
    assert list(tmp_path.iterdir()) == [path]
