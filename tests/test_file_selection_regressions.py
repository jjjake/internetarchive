def test_filtered_files_receive_metadata(nasa_item, monkeypatch):
    original = nasa_item.get_file
    calls = []

    def get_file(name, file_metadata=None):
        calls.append(file_metadata)
        return original(name, file_metadata=file_metadata)

    monkeypatch.setattr(nasa_item, 'get_file', get_file)
    assert list(nasa_item.get_files(formats='JPEG'))
    assert all(calls)


def test_filtered_on_the_fly_metadata(nasa_item):
    files = list(nasa_item.get_files(formats='EPUB', on_the_fly=True))
    assert any(f.name == 'nasa.epub' and f.metadata.get('otf') for f in files)
