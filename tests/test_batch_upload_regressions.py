from unittest.mock import Mock

from requests import Response


def test_batch_does_not_hash_during_planning(nasa_item, tmp_path, monkeypatch):
    path = tmp_path / 'file'
    path.write_bytes(b'abc')
    response = Response()
    response.status_code = 200
    upload = Mock(return_value=response)
    monkeypatch.setattr(nasa_item, 'upload_file', upload)
    hash_file = Mock(side_effect=AssertionError('unexpected planning hash'))
    monkeypatch.setattr('internetarchive.utils.get_md5', hash_file)
    nasa_item.upload([str(path), str(path)], checksum=True)
    assert upload.call_count == 2
    assert upload.call_args_list[0].kwargs['queue_derive'] is False
    assert upload.call_args_list[1].kwargs['queue_derive'] is True
    assert upload.call_args_list[0].kwargs['headers']['x-archive-size-hint'] == '6'
    hash_file.assert_not_called()
