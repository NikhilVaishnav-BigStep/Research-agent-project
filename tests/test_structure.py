import importlib

import pytest


@pytest.mark.parametrize("package", ["core", "agents", "tools", "kb", "api", "ui", "eval"])
def test_package_importable(package):
    assert importlib.import_module(package).__doc__
