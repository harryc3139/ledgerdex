import sys

import ledgerdex


def test_package_imports_on_pinned_python():
    assert ledgerdex.__doc__
    assert sys.version_info[:2] == (3, 12)
