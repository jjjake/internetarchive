from configparser import RawConfigParser

import pytest

from internetarchive.config import write_config_file


def test_config_write_failure_preserves_original(tmp_path, monkeypatch):
    path = tmp_path / 'ia.ini'
    original = '[s3]\naccess = old\nsecret = old\n'
    path.write_text(original)

    def fail(self, stream, *args, **kwargs):
        stream.write('partial')
        raise OSError('write failed')

    monkeypatch.setattr(RawConfigParser, 'write', fail)
    auth = {
        's3': {'access': 'new', 'secret': 'new'},
        'cookies': {'logged-in-user': 'a', 'logged-in-sig': 'b'},
        'general': {'screenname': 'test'},
    }
    with pytest.raises(OSError, match='write failed'):
        write_config_file(auth, str(path))
    assert path.read_text() == original
    assert list(tmp_path.iterdir()) == [path]
