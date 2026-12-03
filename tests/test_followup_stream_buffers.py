from internetarchive.utils import IterableToFileAdapter


def test_small_reads_keep_original_pending_buffer():
    block = b'x' * 4096
    adapter = IterableToFileAdapter([block, b'end'], len(block) + 3)
    assert adapter.read(1) == b'x'
    assert adapter._pending is block  # noqa: SLF001
    assert adapter.read(15) == b'x' * 15
    assert adapter._pending is block  # noqa: SLF001
    assert adapter.read() == b'x' * (4096 - 16) + b'end'
    assert adapter.read() == b''
