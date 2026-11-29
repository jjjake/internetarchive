import configparser

import pytest

from internetarchive.config import write_config_file


def test_cleanup_failure_does_not_mask_write_error(tmp_path, monkeypatch):
    path = tmp_path / 'ia.ini'
    path.write_text('[s3]\naccess = old\n')

    def fail_write(*args):
        raise RuntimeError('write failed')

    def fail_unlink(*args, **kwargs):
        raise PermissionError('cleanup failed')

    monkeypatch.setattr(configparser.RawConfigParser, 'write', fail_write)
    with monkeypatch.context() as patch:
        patch.setattr('internetarchive.config.os.unlink', fail_unlink)
        with pytest.raises(RuntimeError, match='write failed'):
            write_config_file(
                {
                    's3': {'access': 'a', 'secret': 'b'},
                    'cookies': {'logged-in-user': 'u', 'logged-in-sig': 's'},
                    'general': {'screenname': 'name'},
                },
                str(path),
            )
    assert path.read_text() == '[s3]\naccess = old\n'
