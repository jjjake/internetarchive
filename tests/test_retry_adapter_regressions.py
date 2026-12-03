from unittest.mock import patch


def test_equivalent_retry_policy_reuses_adapter(session):
    prefix = f'{session.protocol}//{session.host}'
    session.mount_http_adapter(max_retries=2)
    original = session.adapters[prefix]
    session.mount_http_adapter(max_retries=2)
    assert session.adapters[prefix] is original


def test_replaced_owned_adapter_is_closed(session):
    prefix = f'{session.protocol}//{session.host}'
    session.mount_http_adapter(max_retries=2)
    original = session.adapters[prefix]
    with patch.object(original, 'close') as close:
        session.mount_http_adapter(max_retries=4)
    assert session.adapters[prefix] is not original
    close.assert_called_once()


def test_empty_status_forcelist_is_respected(session):
    prefix = f'{session.protocol}//{session.host}'
    session.mount_http_adapter(max_retries=2, status_forcelist=[])
    assert not session.adapters[prefix].max_retries.status_forcelist
