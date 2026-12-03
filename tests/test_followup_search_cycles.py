from unittest.mock import Mock

import pytest

from internetarchive import search_items


def test_scrape_detects_nonconsecutive_cursor_cycle(session, monkeypatch):
    pages = [
        Mock(json=Mock(return_value={'total': 10, 'items': [], 'cursor': c}))
        for c in ('a', 'b', 'a')
    ]
    post = Mock(side_effect=pages)
    monkeypatch.setattr(session, 'post', post)
    search = search_items('test', archive_session=session)
    with pytest.raises(ValueError, match='cursor did not advance'):
        for _ in search:
            pass
    assert post.call_count == 3


def test_string_total_is_normalized(session, monkeypatch):
    post = Mock(return_value=Mock(json=Mock(return_value={'total': '0'})))
    monkeypatch.setattr(session, 'post', post)
    search = search_items('test', archive_session=session)
    assert len(search) == 0
    assert len(search) == 0
    assert post.call_count == 1
