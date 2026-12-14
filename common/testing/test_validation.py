from devpi_common.validation import normalize_name
from devpi_common.validation import validate_metadata
import pytest


def names(*args):
    return pytest.mark.parametrize("name", args)


def versions(*args):
    return pytest.mark.parametrize("version", args)


@names("hello-xyz", "hello_xyz", "hello.xyz", "Hello.XYZ", "Hello___XYZ")
def test_safe_name(name):
    assert normalize_name(name) == "hello-xyz"


class TestValidateMetadata:
    @names("hello", "hello-xyz", "hello1-xyz", "hello_xyz")
    def test_valid_names(self, name):
        validate_metadata(data=dict(name=name, version="1.0"))

    @names("hello_", "hello-", "-hello", "_hello1", "hel%lo", "hello#", "hello<")
    def test_invalid_names(self, name):
        with pytest.raises(ValueError, match="Invalid package name"):
            validate_metadata(data=dict(name=name, version="1.0"))

    @versions(".", "..")
    def test_invalid_versions(self, version):
        with pytest.raises(ValueError, match="Invalid version field"):
            validate_metadata(data=dict(name="pkg", version=version))
