from internetarchive.utils import IterableToFileAdapter


def test_adapter_read_sizes():
    adapter = IterableToFileAdapter([b'abc', b'', b'def'], 6)
    assert adapter.read(0) == b''
    assert adapter.read(2) == b'ab'
    assert adapter.read(3) == b'cde'
    assert adapter.read() == b'f'
    assert adapter.read() == b''


def test_adapter_text_encoding():
    adapter = IterableToFileAdapter(['é', 'abc'], 4, pre_encode=True)
    assert adapter.read(2) == b'\xe9a'
    assert adapter.read() == b'bc'
