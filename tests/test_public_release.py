from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_required_public_files_exist() -> None:
    for relative_path in (
        "LICENSE",
        "SECURITY.md",
        "CONTRIBUTING.md",
        ".env.example",
    ):
        assert (ROOT / relative_path).is_file(), relative_path


def test_local_state_is_ignored() -> None:
    ignore = (ROOT / ".gitignore").read_text().splitlines()

    assert ".agent/" in ignore
    assert ".env" in ignore
    assert ".venv/" in ignore
    assert "*.sqlite3" in ignore


def test_public_metadata_does_not_publish_private_machine_details() -> None:
    public_text = "\n".join(
        [
            (ROOT / "README.md").read_text(),
            (ROOT / "pyproject.toml").read_text(),
        ]
    )

    assert "/" + "Users/" not in public_text
    assert "email =" not in public_text
    assert (
        'LABEL="dev.agentic-harness.telegram-connector"'
        in (ROOT / "scripts" / "service.sh").read_text()
    )


def test_public_metadata_does_not_name_openhands() -> None:
    for relative_path in ("README.md", "CONTRIBUTING.md", "pyproject.toml", ".env.example"):
        text = (ROOT / relative_path).read_text()
        # ~/.openhands/ is the Agent Server's runtime directory, not a product name.
        assert "OpenHands" not in text, relative_path
        assert "openhands-telegram" not in text, relative_path
