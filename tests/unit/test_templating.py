from __future__ import annotations

from app.templating import id_label


def test_id_label_known_types():
    assert id_label("isbn") == "ISBN"
    assert id_label("amazon") == "ASIN"
    assert id_label("mobi-asin") == "ASIN"
    assert id_label("doi") == "DOI"


def test_id_label_unknown_type_uppercased():
    assert id_label("customsource") == "CUSTOMSOURCE"
