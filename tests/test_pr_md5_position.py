import hashlib
from io import BytesIO

from internetarchive.utils import get_md5


def test_md5_hashes_entire_file():
    data = b'abcdef'
    source = BytesIO(data)
    source.seek(3)
    assert get_md5(source) == hashlib.md5(data).hexdigest()
    assert source.tell() == 0
