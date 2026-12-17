from __future__ import annotations

from devpi_web.doczip import get_unpack_path
from typing import TYPE_CHECKING
import pytest


if TYPE_CHECKING:
    from devpi_web.compat import BaseIndex


@pytest.fixture
def stage(model):
    user = model.create_user("user1", password="123")
    return user.create_stage("dev")


@pytest.mark.writetransaction
def test_get_unpack_path_out_of_bounds(stage: BaseIndex) -> None:
    p = get_unpack_path(stage, "pkg", "1.0")
    p_len = len(p.parts)
    with pytest.raises(ValueError, match="doczip unpack path out of bound"):
        p = get_unpack_path(stage, "", "1.0")
    # for the project name we get a normalization to a dash
    p = get_unpack_path(stage, "..", "1.0")
    assert not {".", ".."}.intersection(p.parts)
    assert len(p.parts) == p_len
    with pytest.raises(ValueError, match="doczip unpack path out of bound"):
        get_unpack_path(stage, "pkg", "")
    with pytest.raises(ValueError, match="doczip unpack path out of bound"):
        get_unpack_path(stage, "pkg", "..")
