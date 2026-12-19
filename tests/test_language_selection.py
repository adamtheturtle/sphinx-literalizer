"""Build-specific language selection."""

import subprocess
import sys
from textwrap import dedent
lazy from collections.abc import Callable
lazy from pathlib import Path

import pytest
from literalizer.languages import BuiltinLanguage
from sphinx.errors import ConfigError
lazy from sphinx.testing.util import SphinxTestApp

from sphinx_literalizer import LiteralizerDirective
from sphinx_literalizer._support import LANGUAGE_IDS


@pytest.mark.parametrize(
    argnames=("selection", "message"),
    argvalues=[
        (["Missing"], "Unknown literalizer language class"),
        ([42], "must be a list"),
    ],
)
def test_invalid_selection(
    *,
    make_app: Callable[..., SphinxTestApp],
    tmp_path: Path,
    selection: list[object],
    message: str,
) -> None:
    """Reject invalid configuration before parsing directives."""
    (tmp_path / "conf.py").touch()
    (tmp_path / "index.rst").touch()
    app = make_app(
        srcdir=tmp_path,
        confoverrides={
            "extensions": ["sphinx_literalizer"],
            "literalizer_languages": selection,
        },
    )
    with pytest.raises(expected_exception=ConfigError, match=message):
        app.build()


@pytest.mark.parametrize(
    argnames="name", argvalues=["Python", "python", BuiltinLanguage.PYTHON]
)
def test_selected_languages(
    *,
    name: str | BuiltinLanguage,
    make_app: Callable[..., SphinxTestApp],
    tmp_path: Path,
) -> None:
    """Allow only the selected directive keys on successive reads."""
    (tmp_path / "conf.py").touch()
    _ = (tmp_path / "data.json").write_text(data="[1]")
    source = tmp_path / "index.rst"
    _ = source.write_text(
        data=".. literalizer:: data.json\n   :language: python\n   :sequence-format: list\n"
    )
    app = make_app(
        srcdir=tmp_path,
        confoverrides={
            "extensions": ["sphinx_literalizer"],
            "literalizer_languages": [name],
        },
    )
    app.build()
    assert app.warning.getvalue() == ""
    _ = source.write_text(
        data=".. literalizer:: data.json\n   :language: java\n"
    )
    app.build(force_all=True)
    assert "java" in app.warning.getvalue()


def test_export_keys() -> None:
    """Keep lazy directive keys in sync with every upstream language."""
    expected = {
        (
            cls.__name__.lower()
            if cls.pygments_name in {None, "text"}
            else cls.pygments_name
        ): backend
        for backend in BuiltinLanguage
        for cls in [backend.load()]
    }
    assert expected == LANGUAGE_IDS


def test_lazy_imports(*, tmp_path: Path) -> None:
    """An unrestricted build can render Python without importing Rust."""
    (tmp_path / "conf.py").touch()
    _ = (tmp_path / "data.json").write_text(data="[1]")
    _ = (tmp_path / "index.rst").write_text(
        data=".. literalizer:: data.json\n   :language: python\n   :sequence-format: list\n   :heterogeneous-strategy: auto\n"
    )
    script = dedent(
        text="""
        import sys
        from pathlib import Path
        from sphinx.testing.util import SphinxTestApp

        app = SphinxTestApp(
            srcdir=Path.cwd(),
            confoverrides={"extensions": ["sphinx_literalizer"]},
        )
        app.build()
        assert not app.warning.getvalue(), app.warning.getvalue()
        assert "literalizer.languages.python" in sys.modules
        assert "literalizer.languages.rust" not in sys.modules
        """
    )
    _ = subprocess.run(  # noqa: S603
        args=[sys.executable, "-c", script],
        cwd=tmp_path,
        check=True,
    )


def test_format_before_language() -> None:
    """Validate formats outside Sphinx, even before a language is set."""
    options = LiteralizerDirective.option_spec
    assert options is not None
    validate = options["sequence-format"]
    assert validate("LIST") == "list"
    with pytest.raises(
        expected_exception=ValueError, match=r"choose from .*list"
    ):
        _ = validate("not-a-format")
