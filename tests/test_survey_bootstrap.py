import main


def test_normalize_survey_ward_link_decodes_and_collapses_spaces():
    assert main._normalize_survey_ward_link("  Foo   Bar  ") == "foo bar"
    assert main._normalize_survey_ward_link("A%20B") == "a b"