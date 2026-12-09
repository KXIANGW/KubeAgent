import pytest

from tests.integration.k8s import cluster_available


@pytest.fixture(scope="session", autouse=True)
def require_project_cluster():
    if not cluster_available():
        pytest.skip("kind cluster 'kubeagent' not available")
