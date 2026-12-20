import pytest

from orchestrator.utils import slugify


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Hello World", "hello-world"),
        ("  Multiple   spaces  ", "multiple-spaces"),
        ("Café déjà vu", "cafe-deja-vu"),
        ("a--b__c!!d", "a-b-c-d"),
        ("", ""),
        ("!!!", ""),
    ],
)
def test_slugify(text, expected):
    assert slugify(text) == expected
