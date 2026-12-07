import json

import pytest
import responses
from responses import matchers

from tests.conftest import IaRequestsMock, ia_call

XAUTHN_URL = 'https://archive.org/services/xauthn/'

ACCOUNT_VALUES = {
    'canonical_email': 'foo@example.com',
    'email': 'foo@example.com',
    'has_disability_access': False,
    'itemname': '@foo',
    'locked': False,
    'notifications': [],
    'screenname': 'foo',
    'verified': True,
    'lastlogin': '2026-01-01 00:00:00',
    'createdate': '2020-01-01 00:00:00',
}


def test_ia_account_lookup(capsys):
    with IaRequestsMock() as rsps:
        rsps.add(
            responses.POST,
            XAUTHN_URL,
            json={'success': True, 'values': ACCOUNT_VALUES},
        )
        ia_call(['ia', 'account', 'foo'])
        assert rsps.calls[0].request.url == f'{XAUTHN_URL}?op=info'
        assert rsps.calls[0].request.body == 'screenname=foo'
    out, _err = capsys.readouterr()
    assert json.loads(out) == ACCOUNT_VALUES


@pytest.mark.parametrize(
    ('email', 'body'),
    [
        ('foo@example.com', 'email=foo%40example.com'),
        ('foo@example.co.uk', 'email=foo%40example.co.uk'),
        ('foo@mail.example.org', 'email=foo%40mail.example.org'),
    ],
)
def test_ia_account_lookup_by_email(capsys, email, body):
    with IaRequestsMock() as rsps:
        rsps.add(
            responses.POST,
            XAUTHN_URL,
            json={'success': True, 'values': ACCOUNT_VALUES},
        )
        ia_call(['ia', 'account', email])
        assert rsps.calls[0].request.body == body


def test_ia_account_api_error_prints_response(capsys):
    error_body = {'success': False, 'error': 'account not found', 'values': {}}
    with IaRequestsMock() as rsps:
        rsps.add(responses.POST, XAUTHN_URL, json=error_body)
        ia_call(['ia', 'account', 'nobody'], expected_exit_code=1)
    out, err = capsys.readouterr()
    assert json.loads(out) == error_body
    assert err == ''


def test_ia_account_request_error_prints_message(capsys):
    # The endpoint answers some requests with an HTTP 400 and a generic HTML
    # page: no JSON body, so the CLI must report the failure rather than
    # printing "null".
    with IaRequestsMock() as rsps:
        rsps.add(responses.POST, XAUTHN_URL, status=400, body='<html></html>')
        ia_call(['ia', 'account', 'nobody'], expected_exit_code=1)
    out, err = capsys.readouterr()
    assert out == ''
    assert err.startswith('error: Failed to fetch account data: 400')


# The ten keys in the order `ia account` prints them.
KNOWN_KEYS = (
    'locked',
    'verified',
    'email',
    'canonical_email',
    'itemname',
    'screenname',
    'notifications',
    'has_disability_access',
    'lastlogin',
    'createdate',
)

# Invented extra keys: the real response shape beyond the ten keys is not known.
EXTRA_VALUES = {
    'comments': 'a comment',
    'nested': {'a': [1, 2], 'b': {'c': 'd'}},
}


def _add_info(rsps, values):
    rsps.add(
        responses.POST,
        XAUTHN_URL,
        match=[matchers.query_param_matcher({'op': 'info'})],
        json={'success': True, 'values': values},
    )


def test_ia_account_lookup_output_is_unchanged(capsys):
    with IaRequestsMock() as rsps:
        _add_info(rsps, ACCOUNT_VALUES)
        ia_call(['ia', 'account', 'foo'])
    out, _err = capsys.readouterr()
    assert out == json.dumps({k: ACCOUNT_VALUES[k] for k in KNOWN_KEYS}) + '\n'


def test_ia_account_lookup_prints_extra_keys(capsys):
    with IaRequestsMock() as rsps:
        _add_info(rsps, {**ACCOUNT_VALUES, **EXTRA_VALUES})
        ia_call(['ia', 'account', 'foo'])
    out, _err = capsys.readouterr()
    expected = {**{k: ACCOUNT_VALUES[k] for k in KNOWN_KEYS}, **EXTRA_VALUES}
    assert out == json.dumps(expected) + '\n'


@pytest.mark.parametrize(
    ('option', 'expected'),
    [
        ('--get-email', 'foo@example.com\n'),
        ('--get-screenname', 'foo\n'),
        ('--get-itemname', '@foo\n'),
        ('--is-locked', 'False\n'),
    ],
)
def test_ia_account_get_options_unchanged_with_extra_keys(capsys, option, expected):
    with IaRequestsMock() as rsps:
        _add_info(rsps, {**ACCOUNT_VALUES, **EXTRA_VALUES})
        ia_call(['ia', 'account', 'foo', option])
    out, err = capsys.readouterr()
    assert out == expected
    assert err == ''


@pytest.mark.parametrize(('option', 'is_lock'), [('--lock', '1'), ('--unlock', '0')])
def test_ia_account_lock_options_unchanged_with_extra_keys(capsys, option, is_lock):
    with IaRequestsMock() as rsps:
        _add_info(rsps, {**ACCOUNT_VALUES, **EXTRA_VALUES})
        rsps.add(
            responses.POST,
            XAUTHN_URL,
            match=[matchers.query_param_matcher({'op': 'lock_unlock'})],
            body='{"success": true}',
        )
        ia_call(['ia', 'account', 'foo', option, '--comment', 'why'])
        lock_body = rsps.calls[1].request.body
    out, err = capsys.readouterr()
    assert out == '{"success": true}\n'
    assert err == ''
    assert lock_body == f'itemname=%40foo&is_lock={is_lock}&comments=why'


def test_ia_account_missing_required_key_raises():
    values = {**ACCOUNT_VALUES, **EXTRA_VALUES}
    del values['createdate']
    with IaRequestsMock() as rsps:
        _add_info(rsps, values)
        with pytest.raises(
            ValueError,
            match=r'^Missing required requried_field in JSON data: createdate$',
        ):
            ia_call(['ia', 'account', 'foo'])
