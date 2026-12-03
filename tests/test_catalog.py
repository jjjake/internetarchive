import json

import pytest
import requests
import responses
from urllib3.util.retry import Retry

import internetarchive.catalog as catalog_mod
from internetarchive import get_session
from internetarchive.catalog import Catalog, CatalogTask
from tests.conftest import IaRequestsMock

TASKS_URL = 'https://archive.org/services/tasks.php'


def _session():
    return get_session(config={'s3': {'access': 'access', 'secret': 'secret'}})


def _patch_sleep(monkeypatch):
    monkeypatch.setattr(catalog_mod.time, 'sleep', lambda *a, **k: None)


def test_get_task_log():
    """``get_task_log`` fetches the log for a task_id and decodes the body."""
    with IaRequestsMock() as rsps:
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='log line 1\nlog line 2\n',
            match=[responses.matchers.query_param_matcher({'task_log': '123'})],
        )
        log = _session().get_task_log(123)
    assert log == 'log line 1\nlog line 2\n'


def test_get_task_log_with_params():
    """Extra ``params`` (e.g. ``lines``) are merged with ``task_log`` in the query string."""
    with IaRequestsMock() as rsps:
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='last 10 lines',
            match=[
                responses.matchers.query_param_matcher(
                    {'task_log': '123', 'lines': '10'}
                )
            ],
        )
        log = _session().get_task_log(123, params={'lines': '10'})
    assert log == 'last 10 lines'


def test_get_task_log_request_kwargs_headers():
    """``request_kwargs`` headers (e.g. ``Range``) reach the outgoing request."""
    with IaRequestsMock() as rsps:
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='partial content',
            match=[
                responses.matchers.query_param_matcher({'task_log': '123'}),
                responses.matchers.header_matcher({'Range': 'bytes=-500'}),
            ],
        )
        log = _session().get_task_log(
            123, request_kwargs={'headers': {'Range': 'bytes=-500'}}
        )
    assert log == 'partial content'


def test_catalogtask_task_log_passes_request_kwargs():
    """Regression: ``CatalogTask.task_log()`` must pass ``request_kwargs`` through to
    ``requests`` rather than into the ``params`` slot.

    If request_kwargs were passed positionally (the bug), the ``headers`` dict would be
    serialized as a query parameter and the ``Range`` header would never be sent, so
    both matchers below would fail.
    """
    with IaRequestsMock() as rsps:
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='log',
            match=[
                responses.matchers.query_param_matcher({'task_log': '123'}),
                responses.matchers.header_matcher({'Range': 'bytes=-10'}),
            ],
        )
        catalog = Catalog(
            _session(), request_kwargs={'headers': {'Range': 'bytes=-10'}}
        )
        task = CatalogTask({'task_id': 123}, catalog)
        log = task.task_log()
    assert log == 'log'


def test_request_task_log_returns_response():
    """``_request_task_log`` returns the raw Response (status + headers intact)."""
    with IaRequestsMock() as rsps:
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='log body',
            headers={'Last-Modified': 'Wed, 28 May 2026 00:00:00 GMT'},
            match=[responses.matchers.query_param_matcher({'task_log': '123'})],
        )
        r = CatalogTask._request_task_log(123, _session())
    assert r.status_code == 200
    assert r.headers['Last-Modified'] == 'Wed, 28 May 2026 00:00:00 GMT'
    assert r.content.decode('utf-8') == 'log body'


def test_select_log_lines():
    """``_select_log_lines`` replicates Tasks API ``lines`` semantics client-side."""
    text = 'a\nb\nc\nd\n'
    assert CatalogTask._select_log_lines(text, None) == 'a\nb\nc\nd\n'
    assert CatalogTask._select_log_lines(text, -2) == 'c\nd\n'
    assert CatalogTask._select_log_lines(text, 0) == ''
    assert CatalogTask._select_log_lines('', -5) == ''


def _task_status_body(status, category='catalog', task_id=123):
    """Build a one-task Tasks API response body with the given status."""
    return (
        json.dumps(
            {
                'task_id': task_id,
                'identifier': 'foo',
                'category': category,
                'status': status,
                'submittime': '2026-05-28 12:00:00',
            }
        )
        + '\n'
    )


def _assert_task_active(status_body, expected):
    with IaRequestsMock() as rsps:
        rsps.add(
            responses.GET,
            TASKS_URL,
            body=status_body,
            match=[
                responses.matchers.query_param_matcher(
                    {'task_id': '123'}, strict_match=False
                )
            ],
        )
        assert CatalogTask._task_is_active(123, _session()) is expected


def test_task_is_active():
    """``_task_is_active`` keys off the task's ``status``, not catalog membership.

    A running/queued task is active; an errored or done task is finished even
    though it may still be returned by the query (errored tasks linger in the
    catalog awaiting admin).
    """
    _assert_task_active(_task_status_body('running'), True)
    _assert_task_active(_task_status_body('queued'), True)
    # Regression: an errored task is terminal (previously hung forever).
    _assert_task_active(_task_status_body('error'), False)
    # A done task is returned from history with status null -> terminal.
    _assert_task_active(_task_status_body(None, category='history'), False)
    # Task not found at all -> terminal.
    _assert_task_active('', False)


def test_follow_task_log_yields_delta(monkeypatch):
    """Successive fetches yield only newly appended content; auto-stops."""
    _patch_sleep(monkeypatch)
    with IaRequestsMock() as rsps:
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='l1\n',
            match=[responses.matchers.query_param_matcher({'task_log': '123'})],
        )
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='l1\nl2\n',
            match=[responses.matchers.query_param_matcher({'task_log': '123'})],
        )
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='',
            match=[
                responses.matchers.query_param_matcher(
                    {'task_id': '123'}, strict_match=False
                )
            ],
        )
        chunks = list(CatalogTask.follow_task_log(123, _session()))
    assert chunks == ['l1\n', 'l2\n']


def test_follow_task_log_seeds_lines(monkeypatch):
    """``lines`` seeds only the trailing backlog before following."""
    _patch_sleep(monkeypatch)
    with IaRequestsMock() as rsps:
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='a\nb\nc\nd\n',
            match=[responses.matchers.query_param_matcher({'task_log': '123'})],
        )
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='',
            match=[
                responses.matchers.query_param_matcher(
                    {'task_id': '123'}, strict_match=False
                )
            ],
        )
        chunks = list(CatalogTask.follow_task_log(123, _session(), lines=-2))
    assert chunks == ['c\nd\n']


def test_follow_task_log_rejects_positive_lines():
    """A positive ``lines`` (head of the log) is rejected, not followed."""
    with pytest.raises(ValueError, match='positive'):
        list(CatalogTask.follow_task_log(123, _session(), lines=5))


def test_follow_task_log_304_yields_nothing(monkeypatch):
    """A 304 response adds no output."""
    _patch_sleep(monkeypatch)
    with IaRequestsMock() as rsps:
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='x\n',
            headers={'Last-Modified': 'Wed, 28 May 2026 00:00:00 GMT'},
            match=[responses.matchers.query_param_matcher({'task_log': '123'})],
        )
        rsps.add(
            responses.GET,
            TASKS_URL,
            status=304,
            match=[responses.matchers.query_param_matcher({'task_log': '123'})],
        )
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='x\n',
            match=[responses.matchers.query_param_matcher({'task_log': '123'})],
        )
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='',
            match=[
                responses.matchers.query_param_matcher(
                    {'task_id': '123'}, strict_match=False
                )
            ],
        )
        chunks = list(CatalogTask.follow_task_log(123, _session()))
    assert chunks == ['x\n']


def test_follow_task_log_304_still_active_keeps_polling(monkeypatch):
    """A 304 while the task is still active does not exit; keeps polling."""
    _patch_sleep(monkeypatch)
    with IaRequestsMock() as rsps:
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='x\n',
            headers={'Last-Modified': 'Wed, 28 May 2026 00:00:00 GMT'},
            match=[responses.matchers.query_param_matcher({'task_log': '123'})],
        )
        rsps.add(
            responses.GET,
            TASKS_URL,
            status=304,
            match=[responses.matchers.query_param_matcher({'task_log': '123'})],
        )
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='x\ny\n',
            match=[responses.matchers.query_param_matcher({'task_log': '123'})],
        )
        # Active right after the first poll and again at the 304 poll, so the
        # 304 is reached while running and does not end the follow.
        rsps.add(
            responses.GET,
            TASKS_URL,
            body=_task_status_body('running'),
            match=[
                responses.matchers.query_param_matcher(
                    {'task_id': '123'}, strict_match=False
                )
            ],
        )
        rsps.add(
            responses.GET,
            TASKS_URL,
            body=_task_status_body('running'),
            match=[
                responses.matchers.query_param_matcher(
                    {'task_id': '123'}, strict_match=False
                )
            ],
        )
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='',
            match=[
                responses.matchers.query_param_matcher(
                    {'task_id': '123'}, strict_match=False
                )
            ],
        )
        chunks = list(CatalogTask.follow_task_log(123, _session()))
    assert chunks == ['x\n', 'y\n']


def test_follow_task_log_skips_transient_shrink(monkeypatch):
    """A body shorter than already emitted is a transient blip -- skipped.

    Task logs are append-only in practice, so a shrink can only be a bad
    response. The poll is skipped (no duplicate re-emit) and the follower
    picks up the delta on the next healthy poll.
    """
    _patch_sleep(monkeypatch)
    with IaRequestsMock() as rsps:
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='l1\nl2\n',
            match=[responses.matchers.query_param_matcher({'task_log': '123'})],
        )
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='',
            match=[responses.matchers.query_param_matcher({'task_log': '123'})],
        )
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='l1\nl2\nl3\n',
            match=[responses.matchers.query_param_matcher({'task_log': '123'})],
        )
        # Active after the first poll, and again at the shrink blip so it keeps
        # polling instead of exiting; the next healthy poll yields the delta.
        rsps.add(
            responses.GET,
            TASKS_URL,
            body=_task_status_body('running'),
            match=[
                responses.matchers.query_param_matcher(
                    {'task_id': '123'}, strict_match=False
                )
            ],
        )
        rsps.add(
            responses.GET,
            TASKS_URL,
            body=_task_status_body('running'),
            match=[
                responses.matchers.query_param_matcher(
                    {'task_id': '123'}, strict_match=False
                )
            ],
        )
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='',
            match=[
                responses.matchers.query_param_matcher(
                    {'task_id': '123'}, strict_match=False
                )
            ],
        )
        chunks = list(CatalogTask.follow_task_log(123, _session()))
    assert chunks == ['l1\nl2\n', 'l3\n']


def test_follow_task_log_final_fetch_shrink_emits_nothing(monkeypatch):
    """A shrunken body on the final fetch emits nothing (no garbage re-emit)."""
    _patch_sleep(monkeypatch)
    with IaRequestsMock() as rsps:
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='l1\nl2\n',
            match=[responses.matchers.query_param_matcher({'task_log': '123'})],
        )
        # Shorter body than seen: skipped during the poll, and skipped again
        # when reused as the final fetch after terminal detection.
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='x\n',
            match=[responses.matchers.query_param_matcher({'task_log': '123'})],
        )
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='',
            match=[
                responses.matchers.query_param_matcher(
                    {'task_id': '123'}, strict_match=False
                )
            ],
        )
        chunks = list(CatalogTask.follow_task_log(123, _session()))
    assert chunks == ['l1\nl2\n']


def test_follow_task_log_forwards_params(monkeypatch):
    """Non-``lines`` params are forwarded to every task-log request."""
    _patch_sleep(monkeypatch)
    with IaRequestsMock() as rsps:
        # The request only matches if foo=bar is forwarded alongside task_log.
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='log\n',
            match=[
                responses.matchers.query_param_matcher(
                    {'task_log': '123', 'foo': 'bar'}
                )
            ],
        )
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='',
            match=[
                responses.matchers.query_param_matcher(
                    {'task_id': '123'}, strict_match=False
                )
            ],
        )
        chunks = list(
            CatalogTask.follow_task_log(123, _session(), params={'foo': 'bar'})
        )
    assert chunks == ['log\n']


def test_session_follow_task_log(monkeypatch):
    """``ArchiveSession.follow_task_log`` delegates to CatalogTask.follow_task_log."""
    _patch_sleep(monkeypatch)
    with IaRequestsMock() as rsps:
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='only line\n',
            match=[responses.matchers.query_param_matcher({'task_log': '123'})],
        )
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='',
            match=[
                responses.matchers.query_param_matcher(
                    {'task_id': '123'}, strict_match=False
                )
            ],
        )
        chunks = list(_session().follow_task_log(123))
    assert chunks == ['only line\n']


def _http_error(status):
    """Build an HTTPError with an attached response of the given status."""
    resp = requests.models.Response()
    resp.status_code = status
    return requests.exceptions.HTTPError(response=resp)


def test_is_transient_error():
    """Network blips, timeouts and 5xx retry; 4xx and everything else is fatal."""
    assert (
        catalog_mod._is_transient_error(requests.exceptions.ConnectionError('reset'))
        is True
    )
    assert (
        catalog_mod._is_transient_error(
            requests.exceptions.ChunkedEncodingError('premature end')
        )
        is True
    )
    assert (
        catalog_mod._is_transient_error(requests.exceptions.Timeout('timed out'))
        is True
    )
    assert catalog_mod._is_transient_error(_http_error(500)) is True
    assert catalog_mod._is_transient_error(_http_error(503)) is True
    assert catalog_mod._is_transient_error(_http_error(403)) is False
    assert catalog_mod._is_transient_error(_http_error(404)) is False
    # An HTTPError with no attached response is fatal.
    assert (
        catalog_mod._is_transient_error(requests.exceptions.HTTPError('no response'))
        is False
    )
    assert (
        catalog_mod._is_transient_error(requests.exceptions.RequestException('other'))
        is False
    )


def test_follow_task_log_recovers_from_transient_error(monkeypatch):
    """A mid-follow connection error is retried; output is complete, no dupes."""
    _patch_sleep(monkeypatch)
    with IaRequestsMock() as rsps:
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='l1\n',
            match=[responses.matchers.query_param_matcher({'task_log': '123'})],
        )
        rsps.add(
            responses.GET,
            TASKS_URL,
            body=requests.exceptions.ConnectionError('reset'),
            match=[responses.matchers.query_param_matcher({'task_log': '123'})],
        )
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='l1\nl2\n',
            match=[responses.matchers.query_param_matcher({'task_log': '123'})],
        )
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='',
            match=[
                responses.matchers.query_param_matcher(
                    {'task_id': '123'}, strict_match=False
                )
            ],
        )
        chunks = list(CatalogTask.follow_task_log(123, _session()))
    assert chunks == ['l1\n', 'l2\n']


def test_follow_task_log_5xx_is_transient(monkeypatch):
    """A 5xx response is retried like a connection error."""
    _patch_sleep(monkeypatch)
    with IaRequestsMock() as rsps:
        rsps.add(
            responses.GET,
            TASKS_URL,
            status=502,
            match=[responses.matchers.query_param_matcher({'task_log': '123'})],
        )
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='l1\n',
            match=[responses.matchers.query_param_matcher({'task_log': '123'})],
        )
        rsps.add(
            responses.GET,
            TASKS_URL,
            body='',
            match=[
                responses.matchers.query_param_matcher(
                    {'task_id': '123'}, strict_match=False
                )
            ],
        )
        chunks = list(CatalogTask.follow_task_log(123, _session()))
    assert chunks == ['l1\n']


def test_follow_task_log_persistent_errors_raise(monkeypatch):
    """The Nth consecutive transient failure re-raises (N-1 retries first)."""
    _patch_sleep(monkeypatch)
    with IaRequestsMock() as rsps:
        for _ in range(catalog_mod.FOLLOW_MAX_CONSECUTIVE_ERRORS):
            rsps.add(
                responses.GET,
                TASKS_URL,
                body=requests.exceptions.ConnectionError('reset'),
                match=[responses.matchers.query_param_matcher({'task_log': '123'})],
            )
        with pytest.raises(requests.exceptions.ConnectionError):
            list(CatalogTask.follow_task_log(123, _session()))
        # All N registered failures were consumed: N-1 retries + 1 fatal.
        assert len(rsps.calls) == catalog_mod.FOLLOW_MAX_CONSECUTIVE_ERRORS


def test_follow_task_log_4xx_is_fatal(monkeypatch):
    """A 4xx response raises immediately -- no retries."""
    _patch_sleep(monkeypatch)
    with IaRequestsMock() as rsps:
        rsps.add(
            responses.GET,
            TASKS_URL,
            status=403,
            match=[responses.matchers.query_param_matcher({'task_log': '123'})],
        )
        with pytest.raises(requests.exceptions.HTTPError):
            list(CatalogTask.follow_task_log(123, _session()))
        assert len(rsps.calls) == 1


def test_rerun_task_sends_put_with_json_body():
    """``Catalog.rerun_task`` PUTs ``{"op": "rerun", "task_id": ...}`` as JSON."""
    with IaRequestsMock() as rsps:
        rsps.add(
            responses.PUT,
            TASKS_URL,
            json={'success': True},
            match=[
                responses.matchers.json_params_matcher({'op': 'rerun', 'task_id': 123})
            ],
        )
        r = Catalog(_session()).rerun_task(123)
    assert r.json() == {'success': True}


def test_session_rerun_task_merges_data():
    """Extra ``data`` is merged into the rerun request's JSON body."""
    with IaRequestsMock() as rsps:
        rsps.add(
            responses.PUT,
            TASKS_URL,
            json={'success': True},
            match=[
                responses.matchers.json_params_matcher(
                    {'op': 'rerun', 'task_id': 123, 'priority': 5}
                )
            ],
        )
        _session().rerun_task(123, data={'priority': 5})


def test_session_rerun_task_forwards_caller_headers():
    """A caller-supplied ``headers`` value reaches the rerun request."""
    with IaRequestsMock() as rsps:
        rsps.add(responses.PUT, TASKS_URL, json={'success': True})
        _session().rerun_task(123, headers={'X-Test-Header': 'abc'})
        assert rsps.calls[0].request.headers['X-Test-Header'] == 'abc'


def test_session_rerun_task_has_no_reduced_priority_parameter():
    """``rerun_task`` does not accept ``reduced_priority``."""
    with pytest.raises(TypeError):
        _session().rerun_task(123, reduced_priority=True)


@pytest.mark.parametrize('color', [None, 'green', 'blue'])
def test_catalog_task_rerun_rejects_non_red_task(color):
    """``CatalogTask.rerun`` raises ``ValueError`` unless the task is red."""
    task_dict = {'task_id': 123}
    if color:
        task_dict['color'] = color
    task = CatalogTask(task_dict, Catalog(_session()))
    with IaRequestsMock(assert_all_requests_are_fired=False) as rsps:
        with pytest.raises(ValueError, match='Only failed tasks'):
            task.rerun()
        assert len(rsps.calls) == 0


def test_catalog_task_rerun_red_task_sends_request():
    """A red (failed) task is rerun with a PUT for its task_id."""
    task = CatalogTask({'task_id': 123, 'color': 'red'}, Catalog(_session()))
    with IaRequestsMock() as rsps:
        rsps.add(
            responses.PUT,
            TASKS_URL,
            json={'success': True},
            match=[
                responses.matchers.json_params_matcher({'op': 'rerun', 'task_id': 123})
            ],
        )
        r = task.rerun()
    assert r.json() == {'success': True}


def _record_sleep(monkeypatch):
    """Replace ``time.sleep`` in the catalog module and return the waits asked for."""
    waits = []
    monkeypatch.setattr(catalog_mod.time, 'sleep', waits.append)
    return waits


def test_rerun_task_200_is_sent_once(monkeypatch):
    """A rerun answered 200 is sent once and does not wait."""
    waits = _record_sleep(monkeypatch)
    with IaRequestsMock() as rsps:
        rsps.add(responses.PUT, TASKS_URL, json={'success': True})
        r = _session().rerun_task(123)
        assert len(rsps.calls) == 1
    assert r.status_code == 200
    assert waits == []


def test_rerun_task_retries_429_then_succeeds(monkeypatch):
    """A rerun answered 429 is sent again, and the 200 that follows is returned."""
    _record_sleep(monkeypatch)
    with IaRequestsMock() as rsps:
        rsps.add(responses.PUT, TASKS_URL, status=429, json={'success': False})
        rsps.add(responses.PUT, TASKS_URL, json={'success': True})
        r = _session().rerun_task(123)
        assert len(rsps.calls) == 2
        for call in rsps.calls:
            assert json.loads(call.request.body) == {'op': 'rerun', 'task_id': 123}
    assert r.status_code == 200
    assert r.json() == {'success': True}


def test_rerun_task_429_waits_for_retry_after(monkeypatch):
    """The wait before re-sending a rerun is the 429's ``Retry-After`` value."""
    waits = _record_sleep(monkeypatch)
    with IaRequestsMock() as rsps:
        rsps.add(
            responses.PUT,
            TASKS_URL,
            status=429,
            headers={'Retry-After': '7'},
            json={'success': False},
        )
        rsps.add(responses.PUT, TASKS_URL, json={'success': True})
        r = _session().rerun_task(123)
    assert r.status_code == 200
    assert waits == [7]


def test_rerun_task_429_without_retry_after_uses_session_backoff(monkeypatch):
    """Without ``Retry-After`` the wait follows the session's retry backoff.

    The session's ``Retry`` has ``backoff_factor=1``, which urllib3 turns into
    no wait before the first retry, then 2 seconds, then 4.
    """
    waits = _record_sleep(monkeypatch)
    with IaRequestsMock() as rsps:
        rsps.add(responses.PUT, TASKS_URL, status=429, json={'success': False})
        rsps.add(responses.PUT, TASKS_URL, status=429, json={'success': False})
        rsps.add(responses.PUT, TASKS_URL, status=429, json={'success': False})
        rsps.add(responses.PUT, TASKS_URL, json={'success': True})
        r = _session().rerun_task(123)
        assert len(rsps.calls) == 4
    assert r.status_code == 200
    assert waits == [0, 2, 4]


def test_rerun_task_429_every_try_returns_429(monkeypatch):
    """When every try is answered 429 the last 429 response is returned.

    The session default of three retries means four requests in all, the
    same count a task submission gets; no exception is raised, as before.
    """
    _record_sleep(monkeypatch)
    with IaRequestsMock() as rsps:
        rsps.add(
            responses.PUT,
            TASKS_URL,
            status=429,
            headers={'Retry-After': '1'},
            json={'success': False, 'error': 'rate limited'},
        )
        r = Catalog(_session()).rerun_task(123)
        assert len(rsps.calls) == 4
    assert isinstance(r, requests.Response)
    assert r.status_code == 429
    assert r.json() == {'success': False, 'error': 'rate limited'}


@pytest.mark.parametrize(('max_retries', 'expected_calls'), [(0, 1), (1, 2)])
def test_rerun_task_429_follows_session_max_retries(
    monkeypatch, max_retries, expected_calls
):
    """The session's ``max_retries`` setting governs how often a rerun is re-sent."""
    _record_sleep(monkeypatch)
    s = get_session(
        config={'s3': {'access': 'access', 'secret': 'secret'}},
        http_adapter_kwargs={'max_retries': max_retries},
    )
    with IaRequestsMock() as rsps:
        rsps.add(responses.PUT, TASKS_URL, status=429, json={'success': False})
        r = s.rerun_task(123)
        assert len(rsps.calls) == expected_calls
    assert r.status_code == 429


@pytest.mark.parametrize('status', [500, 502, 503])
def test_rerun_task_5xx_is_not_retried(monkeypatch, status):
    """A 5xx rerun is returned as is: it may have been accepted, so it is not re-sent."""
    waits = _record_sleep(monkeypatch)
    with IaRequestsMock() as rsps:
        rsps.add(responses.PUT, TASKS_URL, status=status, json={'success': False})
        r = _session().rerun_task(123)
        assert len(rsps.calls) == 1
    assert r.status_code == status
    assert waits == []


def test_catalog_task_rerun_retries_429(monkeypatch):
    """``CatalogTask.rerun`` gets the same 429 retry as ``rerun_task``."""
    _record_sleep(monkeypatch)
    task = CatalogTask({'task_id': 123, 'color': 'red'}, Catalog(_session()))
    with IaRequestsMock() as rsps:
        rsps.add(responses.PUT, TASKS_URL, status=429, json={'success': False})
        rsps.add(responses.PUT, TASKS_URL, json={'success': True})
        r = task.rerun()
        assert len(rsps.calls) == 2
    assert r.status_code == 200


def test_other_archive_org_put_429_is_not_retried():
    """A PUT to archive.org other than a rerun (here, adding a flag) is not re-sent on 429."""
    s = _session()
    item = s.get_item('nasa', item_metadata={'metadata': {'identifier': 'nasa'}})
    with IaRequestsMock() as rsps:
        rsps.add(
            responses.PUT, 'https://archive.org/services/flags/admin.php', status=429
        )
        r = item.add_flag('test', user='@test')
        assert len(rsps.calls) == 1
    assert r.status_code == 429


def test_rerun_task_429_not_retried_again_when_policy_allows_put(monkeypatch):
    """A session policy that already retries PUT is not doubled by the rerun retry.

    The adapter's own retries (here emulated by ``responses``) re-send the
    PUT; ``rerun_task`` returns what the adapter returns without re-sending.
    """
    monkeypatch.setattr('urllib3.util.retry.time.sleep', lambda *a: None)
    waits = _record_sleep(monkeypatch)
    s = get_session(
        config={'s3': {'access': 'access', 'secret': 'secret'}},
        http_adapter_kwargs={
            'max_retries': Retry(
                total=1,
                allowed_methods=None,
                status_forcelist=[429],
                raise_on_status=False,
            )
        },
    )
    with IaRequestsMock() as rsps:
        rsps.add(responses.PUT, TASKS_URL, status=429, json={'success': False})
        r = s.rerun_task(123)
        assert len(rsps.calls) == 2
    assert r.status_code == 429
    assert waits == []
