from io import BytesIO
from unittest.mock import MagicMock

import pytest

from internetarchive.item import Item


def test_delete_rejects_file_object():
    item = MagicMock(spec=Item)
    item.session = MagicMock()
    item.session.headers = {}
    with pytest.raises(ValueError, match='local file path'):
        Item.upload_file(item, BytesIO(b'data'), key='other.txt', delete=True)
