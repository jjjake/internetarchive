from copy import deepcopy
from unittest.mock import Mock


def test_only_selected_metadata_is_deepcopied(nasa_item, monkeypatch):
    copy = Mock(side_effect=deepcopy)
    monkeypatch.setattr('internetarchive.item.deepcopy', copy)
    result = list(nasa_item.get_files(files=['nasa_meta.xml']))
    assert len(result) == 1
    assert copy.call_count == 1
    result[0].metadata['name'] = 'changed'
    assert any(f['name'] == 'nasa_meta.xml' for f in nasa_item.files)
