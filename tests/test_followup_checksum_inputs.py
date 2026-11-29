from internetarchive.utils import recursive_file_count_and_size


def test_path_list_and_named_tuple(tmp_path):
    first = tmp_path / 'first'
    second = tmp_path / 'second'
    first.write_bytes(b'1')
    second.write_bytes(b'22')
    assert recursive_file_count_and_size([first, second]) == (2, 3)
    assert recursive_file_count_and_size(('remote', first)) == (1, 1)
    assert recursive_file_count_and_size([('remote', first)]) == (1, 1)


def test_single_metadata_dict(tmp_path):
    path = tmp_path / 'data'
    path.write_bytes(b'123')
    assert recursive_file_count_and_size({'name': path, 'format': 'Text'}) == (1, 3)
