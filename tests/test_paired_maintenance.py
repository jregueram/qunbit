from tests.test_paired_archive import populate, FINAL, DAY
from scripts.learning_archive_worker import once
import json
import pytest


def test_day_and_pin(tmp_path):
    r,b=tmp_path/"src",tmp_path/"archive"
    populate(r)
    assert once(r,b,FINAL-1)["pending"]==0
    assert not list((b/"pins").glob("*.json"))
    assert once(r,b,FINAL)["verified"]
    assert once(r,b,FINAL+1)["verified"]
    path=b/"pins"/(DAY+".json")
    assert json.loads(path.read_bytes())["rows"]==4
    path.write_text(json.dumps({"sha256":"0"*64}))
    with pytest.raises(ValueError,match="pinned_digest"):
        once(r,b,FINAL+2)
    with pytest.raises(ValueError,match="separate"):
        once(r,r/"subdir",FINAL)

