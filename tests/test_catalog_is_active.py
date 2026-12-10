def test_catalog_is_active_db_value_boolean(monkeypatch):
    import main

    monkeypatch.setattr(main, "_db_column_data_type", lambda _t, _c: "boolean")
    assert main._catalog_is_active_db_value("booths", True) is True
    assert main._catalog_is_active_db_value("booths", False) is False


def test_catalog_is_active_db_value_integer(monkeypatch):
    import main

    monkeypatch.setattr(main, "_db_column_data_type", lambda _t, _c: "integer")
    assert main._catalog_is_active_db_value("booths", True) == 1
    assert main._catalog_is_active_db_value("booths", False) == 0


def test_catalog_is_active_db_value_unknown_defaults_boolean(monkeypatch):
    import main

    monkeypatch.setattr(main, "_db_column_data_type", lambda _t, _c: None)
    assert main._catalog_is_active_db_value("booths", True) is True