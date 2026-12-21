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


def test_same_zip_on_windows_and_unix_checkouts(tmp_path, monkeypatch):
    import build

    original = build.ROOT
    checkout = tmp_path / "checkout"
    skill = checkout / "provider_fallback_skill"
    skill.mkdir(parents=True)
    monkeypatch.setattr(build, "ROOT", checkout)
    text_types = {".md", ".yaml", ".html", ".py"}
    archives = []
    for label, eol in (("unix", b"\n"), ("windows", b"\r\n")):
        for directory in (checkout, skill):
            for source in (original / directory.relative_to(checkout)).iterdir():
                if source.is_file() and (source.name == "LICENSE" or source.suffix in text_types):
                    content = source.read_bytes().replace(b"\r\n", b"\n")
                    (directory / source.name).write_bytes(content.replace(b"\n", eol))
        archives.append(build.build(tmp_path / label).read_bytes())
    assert archives[0] == archives[1]
