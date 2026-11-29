import io

import pytest

from internetarchive.utils import recursive_file_count_and_size


@pytest.mark.parametrize('empty', [[], {}, set()])
def test_empty_file_collection(empty):
    assert recursive_file_count_and_size(empty) == (0, 0)


def test_mapping_set_and_named_file_inputs(tmp_path):
    first = tmp_path / 'first'
    second = tmp_path / 'second'
    first.write_bytes(b'a')
    second.write_bytes(b'bc')
    assert recursive_file_count_and_size({'a': first, 'b': second}) == (2, 3)
    assert recursive_file_count_and_size({first, second}) == (2, 3)
    assert recursive_file_count_and_size(('a', first)) == (1, 1)
    assert recursive_file_count_and_size([('a', first), ('a', second)]) == (2, 3)
    assert recursive_file_count_and_size([{'name': first}, second]) == (2, 3)


def test_file_like_size():
    body = io.BytesIO(b'abc')
    assert recursive_file_count_and_size(body) == (1, 3)


def test_unknown_file_size_has_clear_error():
    class UnknownSize(io.BytesIO):
        def seek(self, *args):
            raise OSError('not seekable')

    with pytest.raises(ValueError, match='Cannot determine file size'):
        recursive_file_count_and_size(UnknownSize(b'a'))
