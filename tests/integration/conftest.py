import pytest

from tests.integration.k8s import cluster_available


def pytest_collection_modifyitems(config, items):
    if cluster_available():
        return
    skip = pytest.mark.skip(reason="kind cluster 'kubeagent' not available")
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip)
