from io import BytesIO
from unittest.mock import Mock

from requests import Response

from internetarchive.catalog import Catalog


def test_rate_limit_accepts_utf8_and_trailing_newline(session, monkeypatch):
    catalog = Catalog(session)
    response = Response()
    response.status_code = 200
    response.raw = BytesIO(b'{"first": 1}\n{"label": "snowman \xe2\x98\x83"}\n')
    monkeypatch.setattr(catalog, 'make_tasks_request', Mock(return_value=response))
    assert catalog.get_rate_limit() == {'label': 'snowman ☃'}


def test_summary_does_not_modify_parameters(session, monkeypatch):
    catalog = Catalog(session)
    params = {'custom': 1}
    monkeypatch.setattr(
        catalog,
        'make_tasks_request',
        Mock(
            return_value=Mock(
                json=Mock(return_value={'success': True, 'value': {'summary': {}}})
            )
        ),
    )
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
