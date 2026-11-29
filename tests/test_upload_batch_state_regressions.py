from unittest.mock import patch


def test_batch_upload_does_not_leak_file_metadata(nasa_item, tmp_path):
    first = tmp_path / 'first.txt'
    second = tmp_path / 'second.txt'
    first.write_bytes(b'a')
    second.write_bytes(b'b')
    # Supply a size hint and disable derive to isolate per-file state.
    headers = {'x-archive-size-hint': '2'}
    with patch.object(nasa_item, 'upload_file') as upload:
        nasa_item.upload(
            [{'name': str(first), 'title': 'First'}, str(second)],
            queue_derive=False,
            headers=headers,
        )
    assert upload.call_args_list[0].kwargs['file_metadata'] == {'title': 'First'}
    assert upload.call_args_list[1].kwargs['file_metadata'] is None


def test_batch_upload_does_not_mutate_headers(nasa_item, tmp_path):
    source = tmp_path / 'file.txt'
    source.write_bytes(b'abc')
    headers = {'X-Custom': 'value'}
    with patch.object(nasa_item, 'upload_file') as upload:
        nasa_item.upload(str(source), headers=headers)
    assert headers == {'X-Custom': 'value'}
    assert upload.call_args.kwargs['headers']['x-archive-size-hint'] == '3'
