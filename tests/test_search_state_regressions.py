from unittest.mock import Mock

import pytest

from internetarchive.search import Search


def test_advanced_search_does_not_mutate_fields_or_params(session, monkeypatch):
    fields = ['title']
    params = {'rows': 1}
    search = Search(session, 'nasa', fields=fields, params=params)
    before = search.params.copy()
    response = Mock()
    response.json.return_value = {'response': {'numFound': 0, 'docs': []}}
    monkeypatch.setattr(session, 'get', Mock(return_value=response))
    assert list(search._advanced_search()) == []  # noqa: SLF001
    assert fields == ['title']
    assert params == {'rows': 1}
    assert search.params == before


def test_user_aggregations_can_be_repeated(session, monkeypatch):
    search = Search(session, 'nasa', params={'user_aggs': 'collection'})
    before = search.params.copy()
    response = Mock()
    response.json.return_value = {'response': {'aggregations': {'collection': []}}}
    get = Mock(return_value=response)
    monkeypatch.setattr(session, 'get', get)
    assert list(search._user_aggs()) == [{'collection': []}]  # noqa: SLF001
    assert list(search._user_aggs()) == [{'collection': []}]  # noqa: SLF001
    assert search.params == before
    assert get.call_count == 2


def test_fts_missing_scroll_id_does_not_repeat_requests(session, monkeypatch):
    search = Search(session, 'nasa', full_text_search=True)
    response = Mock()
    response.status_code = 200
    response.json.return_value = {'hits': {'hits': [{'identifier': 'nasa'}]}}
    post = Mock(return_value=response)
    monkeypatch.setattr(session, 'post', post)
    with pytest.raises(ValueError, match='without a scroll ID'):
        list(search._full_text_search())  # noqa: SLF001
    post.assert_called_once()
