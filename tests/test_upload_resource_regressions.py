import io
from unittest.mock import patch

import pytest


def test_upload_closes_source_if_preparation_fails(nasa_item):
    body = io.BytesIO(b'payload')
    with patch('internetarchive.item.get_file_size', side_effect=OSError('failure')):
        with pytest.raises(OSError, match='failure'):
            nasa_item.upload_file(body, key='payload.bin')
    assert body.closed


def test_debug_upload_closes_source_if_request_preparation_fails(nasa_item):
    body = io.BytesIO(b'payload')
    with patch.object(
        nasa_item.session, 'prepare_request', side_effect=ValueError('failure')
    ):
        with pytest.raises(ValueError, match='failure'):
            nasa_item.upload_file(body, key='payload.bin', debug=True)
    assert body.closed
