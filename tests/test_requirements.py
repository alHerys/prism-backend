from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _names(path: Path) -> set[str]:
    return {
        line.split("==")[0].strip().lower().replace("_", "-")
        for line in path.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    }


def test_google_auth_urllib3_transport_runtime_dependencies_are_listed():
    """google.auth.transport.urllib3 imports packaging; the production image
    installs requirements.txt only, so the package must be listed there."""
    assert "packaging" in _names(ROOT / "requirements.txt")


def test_google_auth_urllib3_transport_imports():
    import google.auth.transport.urllib3  # noqa: F401
