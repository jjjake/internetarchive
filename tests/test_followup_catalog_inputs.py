from unittest.mock import Mock

from requests import Response

from internetarchive.catalog import Catalog


def test_rate_limit_accepts_utf8_and_trailing_newline(session, monkeypatch):
    catalog = Catalog(session)
    response = Response()
    response._content = b'{"first": 1}\n{"label": "caf\xc3\xa9"}\n'
    response._content_consumed = True
    monkeypatch.setattr(catalog, 'make_tasks_request', Mock(return_value=response))
    assert catalog.get_rate_limit() == {'label': 'café'}


def test_summary_does_not_modify_parameters(session, monkeypatch):
    catalog = Catalog(session)
    params = {'custom': 1}
    monkeypatch.setattr(catalog, 'make_tasks_request', Mock(return_value=Mock(
        json=Mock(return_value={'success': True, 'value': {'summary': {}}}))))
    catalog.get_summary('item', params=params)
    assert params == {'custom': 1}


def test_submit_task_does_not_modify_nested_data(session, monkeypatch):
    catalog = Catalog(session)
    data = {'args': {'original': 1}}
    post = Mock()
    monkeypatch.setattr(session, 'post', post)
    catalog.submit_task('item', 'derive.php', comment='test', data=data)
    assert data == {'args': {'original': 1}}
    assert post.call_args.kwargs['json']['args']['comment'] == 'test'
