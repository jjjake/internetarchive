from io import BytesIO
from unittest.mock import Mock

from requests import Response

from internetarchive.cli.ia_upload import _upload_files


def test_upload_does_not_delete_replaced_source(nasa_item, tmp_path, monkeypatch):
    path = tmp_path / 'source.bin'
    path.write_bytes(b'old bytes')
    replacement = tmp_path / 'replacement.bin'
    replacement.write_bytes(b'new bytes')
    response = Response()
    response.status_code = 200
    response.raw = BytesIO(b'')

    def send(*args, **kwargs):
        # Modification of the same file is portable even while it is open.
        path.write_bytes(replacement.read_bytes() + b'!')
        return response

    monkeypatch.setattr(nasa_item.session, 'send', send)
    nasa_item.upload_file(str(path), delete=True, access_key='a', secret_key='b')
    assert path.read_bytes() == b'new bytes!'


def test_debug_redacts_credentials(capsys):
    item = Mock()
    item.upload.return_value = [
        Mock(
            url='https://s3.us.archive.org/item/file',
            headers={
                'Authorization': 'LOW access:secret',
                'Cookie': 'private',
                'Content-Length': '4',
            },
        )
    ]
    _upload_files(item, ['file'], {'verbose': False, 'debug': True})
    err = capsys.readouterr().err
    assert 'access:secret' not in err
    assert 'private' not in err
    assert 'Authorization:LOW [REDACTED]' in err
    assert 'Content-Length:4' in err
