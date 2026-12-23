"""Domain names in the one spelling they are compared in."""

import pytest

from serving.utils.domain_names import ascii_domain


@pytest.mark.parametrize(
    ("domain", "expected"),
    [
        ("example.edu", "example.edu"),
        ("bücher.de", "xn--bcher-kva.de"),
        ("BÜCHER.de", "xn--bcher-kva.de"),
        ("mail.例子.中国", "mail.xn--fsqu00a.xn--fiqs8s"),
        ("xn--bcher-kva.de", "xn--bcher-kva.de"),
        # Not a name anyone can encode: left for the caller to refuse or not match.
        ("bücher..de", "bücher..de"),
        ("*.bücher.de", "*.bücher.de"),
        ("", ""),
    ],
)
def test_an_internationalized_domain_is_written_in_its_xn_form(domain, expected):
    assert ascii_domain(domain) == expected
