[![Build Status](https://github.com/adamtheturtle/sphinx-literalizer/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/adamtheturtle/sphinx-literalizer/actions) [![PyPI](https://badge.fury.io/py/sphinx-literalizer.svg)](https://badge.fury.io/py/sphinx-literalizer)

# sphinx-literalizer

`sphinx-literalizer` is a Sphinx extension for [literalizer](https://github.com/adamtheturtle/literalizer), which converts JSON, YAML, TOML, and JSON5 data structures to native language literal syntax (Python, TypeScript, Go, etc.).

- [Installation](#installation)
- [Usage](#usage)
- [Full documentation](#full-documentation)

## Installation

Requires Python 3.12+.

```sh
pip install sphinx-literalizer
```

## Usage

Add to your Sphinx `conf.py`:

```python
extensions = [
    # ...
    "sphinx_literalizer",
]
```

Then use the `literalizer` directive in your `.rst` files:

```rst
.. literalizer:: path/to/data.json
   :language: python
   :wrap:
```

This reads the data file and renders its contents as a native Python literal in a code block.
Input format is auto-detected from the file extension (`.json`, `.yaml`/`.yml`, `.toml`, `.json5`), or can be set explicitly with `:input-format:`.

## Full documentation

See the [full documentation](https://adamtheturtle.github.io/sphinx-literalizer/) for more information including how to contribute.
