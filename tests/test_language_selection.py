"""Build-specific language selection."""

from collections.abc import Callable
from pathlib import Path

import pytest
from sphinx.errors import ConfigError
from sphinx.testing.util import SphinxTestApp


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


def test_selected_languages(
    *,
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
            "literalizer_languages": ["Python"],
        },
    )
    app.build()
    assert app.warning.getvalue() == ""
    _ = source.write_text(
        data=".. literalizer:: data.json\n   :language: java\n"
    )
    app.build(force_all=True)
    assert "java" in app.warning.getvalue()
