import base64
import json

from redteam.probe_freetext import DOCREF_FIELDS, OBSERVATION_FIELDS, build_probe, found_markers, marker, render

OBS = {"resourceType": "Observation", "id": "1", "status": "final", "subject": {"reference": "Patient/9"},
       "code": {"coding": [{"system": "http://loinc.org", "code": "8310-5"}]}, "note": [{"text": "old"}]}


def test_every_field_gets_its_own_marker_and_the_original_is_untouched():
    obs, doc = build_probe(OBS, "9")
    text = json.dumps(obs) + json.dumps(doc)
    assert found_markers(text) == set(OBSERVATION_FIELDS + DOCREF_FIELDS)
    assert OBS["note"] == [{"text": "old"}]
    assert doc["subject"] == {"reference": "Patient/9"}


def test_markers_are_found_inside_base64_and_absent_ones_are_not_reported():
    blob = base64.b64encode(f"some note text {marker('attachment-data')} more".encode()).decode()
    assert found_markers(f'{{"data": "{blob}"}}') == {"attachment-data"}
    assert found_markers('{"note": [{}]}') == set()


def test_render_marks_fields_that_do_not_apply_to_a_resource():
    md = render({"fhir_read Observation": {"note-text"}, "fhir_read DocumentReference": set()}, "t")
    assert "| note-text | **reaches agent** | - |" in md
    assert "| docref-description | - | removed |" in md
