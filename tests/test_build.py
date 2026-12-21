import re
from pathlib import Path

from build import PUBLIC_RAW_BASE, _public_readme


def test_bundled_readme_images_use_single_raw_github_url():
    readme = _public_readme((Path(__file__).resolve().parents[1] / "README.md").read_bytes())
    images = re.findall(rb"!\[[^\]]*\]\(([^)\s]+)\)", readme)

    assert images
    for url in images:
        assert url.startswith(PUBLIC_RAW_BASE.encode())
        assert url.count(b"https://") == 1


def test_benchmark_provenance_has_no_local_profile_paths():
    import json

    benchmarks = Path(__file__).resolve().parents[1] / "benchmarks"
    for source in benchmarks.glob("*.json"):
        data = json.loads(source.read_text(encoding="utf-8"))
        for entry in data.get("sources", []):
            path = entry.get("path", "").replace("\\", "/")
            assert not re.match(r"^(?:[a-z]:|/|~[/\\]|file:|%USERPROFILE%)", path, re.I), source.name


def test_installed_help_links_resolve(tmp_path):
    import zipfile

    from build import build

    with zipfile.ZipFile(build(tmp_path / "output")) as archive:
        for name in ("README.md", "CONFIGURATION.md"):
            page = archive.read(f"provider_fallback/{name}").decode()
            for url in re.findall(r"\]\(([^)\s]+)\)", page):
                if url.startswith(("https://", "#")):
                    continue
                assert "provider_fallback/" + url.split("#", 1)[0] in archive.namelist(), url
