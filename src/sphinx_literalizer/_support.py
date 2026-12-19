"""Option parsing and validation for the Sphinx directives."""

import enum
import json
from collections.abc import Callable, Collection, Generator, Iterable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import cache
from typing import Literal, Protocol, TypeGuard, runtime_checkable
lazy import re

from beartype import beartype
from beartype.door import TypeHint
from docutils.parsers.rst import directives
from literalizer import (
    CollectionLayout,
    IdentifierCase,
    InputFormat,
    LanguageCls,
)
from literalizer.exceptions import (
    LiteralizerError,
    ParameterCountMismatchError,
    ParseError,
)
from literalizer.languages import BuiltinLanguage
from sphinx.errors import ConfigError, ExtensionError
from typing_extensions import TypedDict
lazy from sphinx.application import Sphinx
lazy from sphinx.config import Config
lazy from sphinx.environment import BuildEnvironment

__all__ = (
    "LANGUAGE_IDS",
    "_AUTO_STRATEGY",
    "_COMMON_OPTIONS",
    "_DEFAULT_HETEROGENEOUS_STRATEGY_PRECEDENCE",
    "_DEFAULT_TYPE_OPTIONS",
    "_EMITTER_OPTIONS",
    "_EXTENSION_TO_INPUT_FORMAT",
    "_FORMAT_OPTION_GETTERS",
    "_HETEROGENEOUS_VALUE_NAME_PARAMETERS",
    "_CommonOptions",
    "_DirectiveError",
    "_LiteralizerCallOptions",
    "_LiteralizerOptions",
    "_OptionValidator",
    "_QualifiedImports",
    "_common_option_args",
    "_enum_member",
    "_is_string_list",
    "_is_string_object_dict",
    "_literalize_errors_as_directive_errors",
    "_lookup_format",
    "_make_format_validator",
    "_optional_modifiers",
    "_parse_record_null_substitutions",
    "_parse_record_shape_names",
    "_registry",
    "_substitute_placeholder",
)

type _OptionValidator = Callable[[str], object]


@beartype
class _DirectiveError(Exception):
    """A failure attributable to a single directive in a document.

    Raised anywhere under a directive's ``run()`` for input the author
    wrote -- a bad option combination, a language that cannot represent
    the data, an unreadable format.  The base directive converts these
    into docutils directive errors, so they are reported with the
    document and line of the offending directive rather than aborting
    the build with an ``ExtensionError`` traceback.

    Failures that are *not* attributable to a directive -- an invalid
    ``conf.py`` value, for instance -- keep raising ``ExtensionError``.
    """

    def __init__(self, *, message: str) -> None:
        """Report *message* as the directive's error text."""
        super().__init__(message)


@runtime_checkable
class _ConfigRegistrar(Protocol):
    """The Sphinx setup interface for registering extension settings."""

    def add_config_value(
        self,
        _name: str,
        _default: object,
        _rebuild: Literal["env"],
        _types: Collection[type[object]],
        /,
    ) -> None:
        """Register a setting that can affect the build environment."""
        ...


def config_registrar(app: object, /) -> _ConfigRegistrar:
    """Check that the application can register extension settings."""
    if not isinstance(app, _ConfigRegistrar):
        msg = "Expected an application that can register Sphinx settings"
        raise TypeError(msg)
    return app


@beartype
def _is_string_object_dict(value: object, /) -> TypeGuard[dict[str, object]]:
    """Return whether a value is a dictionary with string keys."""
    return TypeHint(hint=dict[str, object]).is_bearable(obj=value)


@beartype
def config_mapping(*, config: Config, name: str) -> dict[str, object]:
    """Read a string-keyed mapping from Sphinx's dynamic settings."""
    value: object = config[name]
    if not _is_string_object_dict(value):
        raise ExtensionError(message=f"{name!r} must be a dictionary.")
    return value


type _JSONValue = (
    bool | int | float | str | list[_JSONValue] | dict[str, _JSONValue] | None
)


@beartype
def _is_json_object(value: object, /) -> TypeGuard[dict[str, _JSONValue]]:
    """Return whether a value is a JSON object."""
    return TypeHint(hint=dict[str, _JSONValue]).is_bearable(obj=value)


@beartype
def _is_string_list(value: object, /) -> TypeGuard[list[str]]:
    """Return whether a value is a list of strings."""
    return TypeHint(hint=list[str]).is_bearable(obj=value)


@beartype
def _language_owned_enum_members(
    *, lang_cls: LanguageCls, name: str
) -> tuple[enum.Enum, ...]:
    """Return the members of an enum defined only by some language
    classes.

    A language without the enum contributes no members, so the format
    lookup tables derive an option's availability from the language
    class itself rather than a hand-maintained capability table.
    """
    enum_cls = vars(lang_cls).get(name)
    if not isinstance(enum_cls, type) or not issubclass(enum_cls, enum.Enum):
        return ()
    return tuple(enum_cls)


@beartype
def _field_enum_members(
    *, lang_cls: LanguageCls, name: str
) -> tuple[enum.Enum, ...]:
    """Read an optional enum option from its constructor field default."""
    for item in lang_cls.__dataclass_fields__.values():
        if item.name == name and isinstance(item.default, enum.Enum):
            return tuple(type(item.default))
    return ()


# Directive keys follow the Pygments spelling where it differs from the ID.
_LANGUAGE_KEYS = {
    BuiltinLanguage.COMMON_LISP: "common-lisp",
    BuiltinLanguage.JSONC: "json",
    BuiltinLanguage.OBJECTIVE_C: "objective-c",
    BuiltinLanguage.VB: "vb.net",
}
LANGUAGE_IDS = {
    _LANGUAGE_KEYS.get(backend, backend.language_id): backend
    for backend in BuiltinLanguage
}
_CLASS_KEYS = {
    "CommonLisp": "common-lisp",
    "Jsonc": "json",
    "ObjectiveC": "objective-c",
    "VisualBasic": "vb.net",
}


def _is_language_list(
    value: object, /
) -> TypeGuard[list[str | BuiltinLanguage]]:
    """Accept backend selectors and existing configuration strings."""
    return TypeHint(hint=list[str | BuiltinLanguage]).is_bearable(obj=value)


class _Registry:
    """Directive keys, loaded classes and format choices for one build."""

    def __init__(self, *, ids: dict[str, BuiltinLanguage]) -> None:
        """Start with the available names and no loaded backends."""
        self.ids = ids
        self.loaded: dict[str, LanguageCls] = {}
        self.choices: dict[str, set[str]] = {}

    def load(self, key: str, /) -> LanguageCls:
        """Load the backend and record its available option values."""
        if key not in self.loaded:
            backend = self.ids[key].load()
            self.loaded[key] = backend
            for option, members in _formats_for(backend).items():
                self.choices.setdefault(option, set()).update(members)
        return self.loaded[key]

    def values_for(
        self, option: str, argument: str | None, /
    ) -> tuple[str, ...]:
        """Return known choices, expanding the registry for
        diagnostics.
        """
        values = self.choices.setdefault(option, set())
        value = "" if argument is None else argument.lower().strip()
        if value not in values:
            # Format options can precede :language:. Preserve the full
            # choice list on errors and check support by language later.
            for key in self.ids:
                _ = self.load(key)
                if value in values:
                    break
        return tuple(sorted(values))


# Docutils option checks have no reference to the Sphinx application.
_selection: ContextVar[_Registry] = ContextVar("literalizer_languages")


@beartype
def configure_languages(
    app: Sphinx, _env: BuildEnvironment, _docnames: list[str], /
) -> None:
    """Select the requested backends for this build."""
    names: object = app.config["literalizer_languages"]
    if not _is_language_list(names):
        msg = "literalizer_languages must be a list of language selectors."
        raise ConfigError(msg)
    selected: dict[str, BuiltinLanguage] = {}
    for name in names:
        if isinstance(name, BuiltinLanguage):
            key = _LANGUAGE_KEYS.get(name, name.language_id)
        else:
            key = _CLASS_KEYS.get(name, name.lower())
            if key not in LANGUAGE_IDS or name not in {
                key,
                LANGUAGE_IDS[key].load().__name__,
            }:
                msg = f"Unknown literalizer language class: {name!r}"
                raise ConfigError(msg)
        selected[key] = LANGUAGE_IDS[key]
        _ = selected[key].load()
    token = _selection.set(
        _Registry(ids=selected if len(selected) > 0 else LANGUAGE_IDS)
    )

    def restore(_app: Sphinx, _exception: Exception | None, /) -> None:
        """Restore the enclosing selection after a nested build."""
        _selection.reset(token)
        app.disconnect(listener_id=listener_id)

    listener_id = app.connect(event="build-finished", callback=restore)


@beartype
def _registry() -> _Registry:
    """Return the registry for the current build."""
    registry = _selection.get(None)
    if registry is None:
        # Standalone Docutils callers have no Sphinx build context.
        registry = _Registry(ids=LANGUAGE_IDS)
        _ = _selection.set(registry)
    return registry


def _validate_language(argument: str, /) -> str:
    """Load the requested language before validating its format
    options.
    """
    registry = _registry()
    key = directives.choice(argument=argument, values=tuple(registry.ids))
    _ = registry.load(key)
    return key


# Map from directive option name to a typed lambda getter for the enum class.
_FORMAT_OPTION_GETTERS: dict[
    str,
    Callable[[LanguageCls], Iterable[enum.Enum]],
] = {
    "date-format": lambda cls, /: cls.DateFormats,
    "datetime-format": lambda cls, /: cls.DatetimeFormats,
    "sequence-format": lambda cls, /: cls.SequenceFormats,
    "set-format": lambda cls, /: cls.SetFormats,
    "bytes-format": lambda cls, /: cls.BytesFormats,
    "comment-format": lambda cls, /: cls.CommentFormats,
    "variable-type-hints": lambda cls, /: cls.VariableTypeHints,
    "declaration-style": lambda cls, /: cls.DeclarationStyles,
    "dict-entry-style": lambda cls, /: cls.DictEntryStyles,
    "dict-format": lambda cls, /: cls.DictFormats,
    "float-format": lambda cls, /: cls.FloatFormats,
    "integer-format": lambda cls, /: cls.IntegerFormats,
    "numeric-literal-suffix": lambda cls, /: cls.NumericLiteralSuffixes,
    "numeric-separator": lambda cls, /: cls.NumericSeparators,
    "numeric-style": lambda cls, /: cls.NumericStyles,
    "string-format": lambda cls, /: cls.StringFormats,
    "trailing-comma": lambda cls, /: cls.TrailingCommas,
    "language-version": lambda cls, /: cls.VersionFormats,
    "empty-dict-key": lambda cls, /: cls.EmptyDictKey,
    "heterogeneous-strategy": lambda cls, /: cls.HeterogeneousStrategies,
    "call-style": lambda cls, /: cls.CallStyles,
    "json-type": lambda cls, /: cls.JsonTypes,
    "json-rendering": lambda cls, /: _language_owned_enum_members(
        lang_cls=cls,
        name="JsonRenderings",
    ),
    # ``RecordMapValueTypings`` is shared by the languages that define
    # the option rather than nested in each of their class bodies, so
    # the attribute to look for is the lowercase alias rather than the
    # name of the enum itself.
    "record-map-value-typing": lambda cls, /: _language_owned_enum_members(
        lang_cls=cls,
        name="record_map_value_typings",
    ),
    "bool-format": lambda cls, /: cls.BoolFormats,
    "annotation-evaluation": lambda cls, /: _language_owned_enum_members(
        lang_cls=cls,
        name="AnnotationEvaluations",
    ),
    "union-format": lambda cls, /: _language_owned_enum_members(
        lang_cls=cls,
        name="UnionFormats",
    ),
    "native-argument-layout": lambda cls, /: _field_enum_members(
        lang_cls=cls, name="native_argument_layout"
    ),
    "native-collection-layout": lambda cls, /: _field_enum_members(
        lang_cls=cls, name="native_collection_layout"
    ),
}


_IDENTIFIER_CASE_VALUES: tuple[str, ...] = tuple(
    sorted(m.name.lower() for m in IdentifierCase)
)
_COLLECTION_LAYOUT_VALUES: tuple[str, ...] = tuple(
    sorted(m.name.lower() for m in CollectionLayout)
)


@cache
def _formats_for(backend: LanguageCls, /) -> dict[str, dict[str, enum.Enum]]:
    """Build format tables for one backend."""
    return {
        option: {member.name.lower(): member for member in getter(backend)}
        for option, getter in _FORMAT_OPTION_GETTERS.items()
    }


@beartype
def _lookup_format(
    *,
    language_name: str,
    directive_name: str,
    format_value: str,
) -> enum.Enum:
    """Look up a format enum member by language and value."""
    try:
        backend = _registry().load(language_name)
        return _formats_for(backend)[directive_name][format_value]
    except KeyError:
        msg = (
            f"Language '{language_name}' does not support "
            f"{directive_name} '{format_value}'."
        )
        raise _DirectiveError(message=msg) from None


@beartype
def _enum_member[E: enum.Enum](*, cls: type[E], value: str) -> E:
    """Look up an enum member by its case-insensitive name.

    Raises a clean ``_DirectiveError`` (rather than the ``KeyError`` from
    a bare ``cls[value.upper()]``) when *value* is not a member name, so
    callers need not rely on an upstream ``directives.choice`` validator
    to constrain the string.
    """
    try:
        return cls[value.upper()]
    except KeyError:
        choices = sorted(member.name.lower() for member in cls)
        detail = (
            f" Choose from: {', '.join(choices)}." if len(choices) > 0 else ""
        )
        msg = f"'{value}' is not a valid value.{detail}"
        raise _DirectiveError(message=msg) from None


@beartype
def _substitute_placeholder(
    match: re.Match[str],
    /,
    *,
    replacements: Mapping[str, str],
) -> str:
    """Return the replacement text for a matched call-transform
    placeholder.
    """
    return replacements[match.group()]


@beartype
def _parse_modifiers(
    *,
    language_cls: LanguageCls,
    value: str,
) -> frozenset[enum.Enum]:
    """Parse a comma-separated list of modifier names for the language."""
    result: set[enum.Enum] = set()
    for raw in value.split(sep=","):
        name = raw.strip()
        if name == "":
            continue
        result.add(_enum_member(cls=language_cls.Modifiers, value=name))
    return frozenset(result)


@beartype
def _optional_modifiers(
    *, language_cls: LanguageCls, value: str | None
) -> frozenset[enum.Enum]:
    """Parse modifiers, or return an empty set when none were supplied."""
    if value is None:
        return frozenset[enum.Enum]()
    return _parse_modifiers(language_cls=language_cls, value=value)


@beartype
def _parse_record_shape_names(*, value: str) -> dict[frozenset[str], str]:
    """Parse the ``:record-shape-names:`` inline mapping.

    The value is a semicolon-separated list of ``key1,key2=Name``
    entries, each mapping a record's set of keys to the custom struct /
    ``record`` / ``case class`` name used instead of the auto-generated
    one.  Whitespace around keys, names, and separators is ignored, and
    empty entries (e.g. from a trailing semicolon) are skipped.
    """
    result: dict[frozenset[str], str] = {}
    for raw_entry in value.split(sep=";"):
        entry = raw_entry.strip()
        if entry == "":
            continue
        if "=" not in entry:
            msg = (
                f"':record-shape-names:' entry {entry!r} is missing the "
                f"'=' between the comma-separated keys and the name."
            )
            raise _DirectiveError(message=msg)
        keys_part, name = entry.rsplit(sep="=", maxsplit=1)
        keys = frozenset(
            key.strip()
            for key in keys_part.split(sep=",")
            if key.strip() != ""
        )
        name = name.strip()
        if len(keys) == 0 or name == "":
            msg = (
                f"':record-shape-names:' entry {entry!r} must have at "
                f"least one key and a non-empty name."
            )
            raise _DirectiveError(message=msg)
        if keys in result:
            sorted_keys = ", ".join(sorted(keys))
            msg = (
                f"':record-shape-names:' has multiple entries for the "
                f"key set {{{sorted_keys}}}."
            )
            raise _DirectiveError(message=msg)
        result[keys] = name
    return result


@beartype
def _parse_record_null_substitutions(
    *,
    value: str,
) -> dict[str, _JSONValue]:
    """Parse the ``:record-null-substitutions:`` JSON object.

    Values replace ``null`` only when it appears in a record field of the
    given name. They are parsed as ordinary JSON values so their type
    inference remains language-neutral.
    """
    try:
        substitutions: object = json.loads(s=value)
    except json.JSONDecodeError as exc:
        msg = (
            "':record-null-substitutions:' must be a valid JSON object: "
            f"{exc.msg}."
        )
        raise _DirectiveError(message=msg) from exc
    if not _is_json_object(substitutions):
        msg = "':record-null-substitutions:' must be a JSON object."
        raise _DirectiveError(message=msg)
    return substitutions


@beartype
def _make_format_validator(
    *,
    option_name: str,
) -> Callable[[str], str]:
    """Create a directive choice validator for a format option."""

    def validator(x: str, /) -> str:
        """Validate that *x* is a known value for this format option."""
        return directives.choice(
            argument=x,
            values=_registry().values_for(option_name, x),
        )

    return validator


# Sentinel value for ``:heterogeneous-strategy:`` that asks the directive
# to pick a strategy itself instead of naming a literalizer enum member.
_AUTO_STRATEGY = "auto"

# Order in which ``:heterogeneous-strategy: auto`` tries representational
# strategies *after* the natural representation fails.  Restricted per
# directive to the strategies the target language actually exposes;
# overridable via the ``literalizer_heterogeneous_strategy_precedence``
# configuration value.  ``error`` is never a fallback -- it is the
# failure that ``auto`` is recovering from.
_DEFAULT_HETEROGENEOUS_STRATEGY_PRECEDENCE: tuple[str, ...] = (
    "record",
    "tuple",
    "tagged_enum",
    "object_variant",
    "variant",
    "union_type",
    "interface",
)


@beartype
def _heterogeneous_strategy_validator(x: str, /) -> str:
    """Validate ``:heterogeneous-strategy:``, also accepting ``auto``."""
    if x.lower().strip() == _AUTO_STRATEGY:
        return _AUTO_STRATEGY
    return directives.choice(
        argument=x,
        values=(
            _AUTO_STRATEGY,
            *_registry().values_for("heterogeneous-strategy", x),
        ),
    )


@beartype
def _boolean_option(value: str, /) -> bool:
    """Accept explicit booleans so a directive can override a default."""
    return (
        directives.choice(argument=value, values=("true", "false")) == "true"
    )


@dataclass(frozen=True, kw_only=True)
class _QualifiedImport:
    """A PureScript module name and its import alias."""

    module: str
    alias: str


@dataclass(frozen=True, kw_only=True)
class _QualifiedImports:
    """Qualified imports in the order given by the directive."""

    entries: tuple[_QualifiedImport, ...]


@beartype
def _qualified_imports(value: str, /) -> _QualifiedImports:
    """Parse comma-separated PureScript module and alias pairs."""
    imports: list[_QualifiedImport] = []
    for entry in value.split(sep=","):
        module, separator, alias = entry.partition("=")
        module = module.strip()
        alias = alias.strip()
        if separator == "" or module == "" or alias == "":
            msg = "Use Module=Alias for each qualified import."
            raise ValueError(msg)
        imports.append(_QualifiedImport(module=module, alias=alias))
    return _QualifiedImports(entries=tuple(imports))


_EMITTER_OPTIONS: dict[str, _OptionValidator] = {
    "qualified-imports": _qualified_imports,
    "program-name": directives.unchanged_required,
    "null-constructor-name": directives.unchanged_required,
    "indent-file-body": _boolean_option,
    "expand-call-stubs": _boolean_option,
    "native-align-selectors": _boolean_option,
    "native-continuation-indent": directives.nonnegative_int,
    "native-column-limit": directives.positive_int,
}


_COMMON_OPTIONS: dict[str, _OptionValidator] = {
    **_EMITTER_OPTIONS,
    "initial-column": directives.nonnegative_int,
    "language": _validate_language,
    "input-format": lambda x, /: directives.choice(
        argument=x,
        values=("json", "json5", "yaml", "toml"),
    ),
    "pre-indent-level": directives.nonnegative_int,
    "indent": directives.nonnegative_int,
    "indent-char": lambda x, /: directives.choice(
        argument=x,
        values=("spaces", "tabs"),
    ),
    "include-preamble": directives.flag,
    "preamble-only": directives.flag,
    **{
        option_name: _make_format_validator(option_name=option_name)
        for option_name in _FORMAT_OPTION_GETTERS
    },
    # ``auto`` is not a literalizer enum member, so this option needs a
    # validator that accepts it alongside the per-language values.
    "heterogeneous-strategy": _heterogeneous_strategy_validator,
    "default-set-element-type": directives.unchanged,
    "default-sequence-element-type": directives.unchanged,
    "default-dict-key-type": directives.unchanged,
    "default-dict-value-type": directives.unchanged,
    "default-ordered-map-value-type": directives.unchanged,
    "module-name": directives.unchanged,
    "multiline-raw-string-delimiter-base": directives.unchanged_required,
    "record-struct-name-prefix": directives.unchanged_required,
    "record-shape-names": directives.unchanged_required,
    "heterogeneous-value-name": directives.unchanged_required,
    "skip-if-unrepresentable": directives.flag,
    "wrap-in-file": directives.flag,
    "ref-case": lambda x, /: directives.choice(
        argument=x,
        values=_IDENTIFIER_CASE_VALUES,
    ),
    "ref-key": directives.unchanged_required,
    "collection-layout": lambda x, /: directives.choice(
        argument=x,
        values=_COLLECTION_LAYOUT_VALUES,
    ),
}


# Default element/key/value type options, mapped to the literalizer
# constructor parameter each one sets.  Lifted to module scope so the
# typed-options parse boundary and ``_apply_default_type_options`` share
# one source of truth.  Support is derived from constructor field
# presence, like every other option family here: a language declares the
# field exactly when its ``supports_default_*`` flag is ``True``.
_DEFAULT_TYPE_OPTIONS: dict[str, str] = {
    "default-set-element-type": "default_set_element_type",
    "default-sequence-element-type": "default_sequence_element_type",
    "default-dict-key-type": "default_dict_key_type",
    "default-dict-value-type": "default_dict_value_type",
    "default-ordered-map-value-type": "default_ordered_map_value_type",
}


# Literalizer exposes the same generated heterogeneous carrier concept
# under language-idiomatic constructor parameter names
# (``..._variant_name`` / ``..._union_name`` / ``..._enum_name``); the
# name a language accepts is discovered from its constructor fields, so
# adding a carrier-capable language upstream needs no change here.
_HETEROGENEOUS_VALUE_NAME_PARAMETERS: tuple[str, ...] = (
    "heterogeneous_value_variant_name",
    "heterogeneous_value_union_name",
    "heterogeneous_value_enum_name",
)


_EXTENSION_TO_INPUT_FORMAT: dict[str, InputFormat] = {
    ".json": InputFormat.JSON,
    ".json5": InputFormat.JSON5,
    ".yaml": InputFormat.YAML,
    ".yml": InputFormat.YAML,
    ".toml": InputFormat.TOML,
}


@beartype
def _format_input_path(*, path: tuple[str | int, ...]) -> str:
    """Render a literalizer input path as a compact locator string.

    Mapping keys join with ``.`` and zero-based sequence indexes render
    as ``[N]``, so the offending value in ``{"tasks": [{"name": ...}]}``
    is located as ``tasks[0].name``.
    """
    rendered = ""
    for element in path:
        if isinstance(element, int):
            rendered += f"[{element}]"
        elif rendered != "":
            rendered += f".{element}"
        else:
            rendered = element
    return rendered


@beartype
@contextmanager
def _literalize_errors_as_directive_errors() -> Generator[None]:
    """Convert user-facing literalizer exceptions into
    ``_DirectiveError``.

    Every public literalizer exception derives from ``LiteralizerError``
    and signals input the directive author wrote -- a bad option
    combination, a language that cannot represent the data.  Surfacing
    them as a clean ``_DirectiveError`` (rather than a traceback) lets
    the build report the offending directive's document and line and
    carry on with the rest of the build.

    A ``ParseError`` carrying a parser position reports it alongside the
    message, so a malformed data file is located by its own line and
    column rather than only by the directive that read it.

    ``ParameterCountMismatchError`` propagates unchanged: the
    ``literalizer-call`` directive catches it itself to add the
    ``:parameter-names:`` count to the message.
    """
    try:
        yield
    except ParameterCountMismatchError:
        raise
    except ParseError as exc:
        message = str(object=exc)
        # ``line`` and ``column`` are the underlying parser's one-based
        # position, set as a pair when the parser supplies one (a
        # position-less parse failure -- e.g. a duplicate JSON key -- has
        # neither).  The directive's document and line stay the reported
        # location; the parser position is appended so an author of a
        # large data file is not left bisecting it by hand.
        if exc.line is not None:
            message = (
                f"{message} (at line {exc.line}, column {exc.column} "
                "of the data file)"
            )
        raise _DirectiveError(message=message) from exc
    except RecursionError as exc:
        msg = "The input is nested too deeply to render."
        raise _DirectiveError(message=msg) from exc
    except LiteralizerError as exc:
        message = str(object=exc)
        # ``path`` locates the offending value within the input data
        # (``None`` or empty when the error concerns the whole input).
        if exc.path is not None and len(exc.path) > 0:
            locator = _format_input_path(path=exc.path)
            message = f"{message} (at input path '{locator}')"
        raise _DirectiveError(message=message) from exc


@beartype
@dataclass(frozen=True, kw_only=True)
class _CommonOptions:
    """Typed view of the directive options shared by both directives.

    Built once from ``self.options`` (``dict[str, Any]``) at the start of
    ``run()``.  Because the constructor is ``@beartype``-wrapped, every
    field is validated at this single boundary, so the rest of the module
    operates on fully-typed fields instead of ``Any``.

    ``format_options`` and ``default_type_options`` hold the options that
    are applied by iterating :data:`_FORMAT_OPTION_GETTERS` /
    :data:`_DEFAULT_TYPE_OPTIONS`; they map the present option names to
    their (string) values.  ``heterogeneous-strategy`` is excluded from
    ``format_options`` because it is supplied per build attempt (it may be
    the ``auto`` sentinel) -- the raw option value lives in
    ``heterogeneous_strategy`` instead.
    """

    language: str
    input_format: str | None
    pre_indent_level: int
    indent: int | None
    indent_char: str | None
    include_preamble: bool
    preamble_only: bool
    format_options: Mapping[str, str]
    emitter_options: Mapping[str, object]
    initial_column: int
    heterogeneous_strategy: str | None
    default_type_options: Mapping[str, str]
    module_name: str | None
    multiline_raw_string_delimiter_base: str | None
    record_struct_name_prefix: str | None
    record_shape_names: str | None
    heterogeneous_value_name: str | None
    skip_if_unrepresentable: bool
    wrap_in_file: bool
    ref_case: str | None
    ref_key: str
    collection_layout: str
    variable_name: str | None
    existing_variable: bool
    modifiers: str | None


@beartype
@dataclass(frozen=True, kw_only=True)
class _LiteralizerOptions(_CommonOptions):
    """Typed options for the ``literalizer`` directive."""

    reference_name: str | None
    include_delimiters: bool
    both_variable_forms: bool
    record_null_substitutions: Mapping[str, _JSONValue] | None


@beartype
@dataclass(frozen=True, kw_only=True)
class _LiteralizerCallOptions(_CommonOptions):
    """Typed options for the ``literalizer-call`` directive."""

    input_root_key: str | None
    target_name: str
    constructor_call: bool
    parameter_names: str
    per_element: bool
    call_transform: str | None
    zip_file: str | None
    zip_input_format: str | None
    comment_file: str | None
    consumable_refs: str | None
    omit_code: bool


class _CommonOptionArgs(TypedDict, closed=True):
    """Keyword arguments for the :class:`_CommonOptions` base.

    Mirrors the :class:`_CommonOptions` fields so the per-directive
    factories can splat the shared extraction in a type-safe way; the two
    must be kept in sync.
    """

    language: str
    input_format: str | None
    pre_indent_level: int
    indent: int | None
    indent_char: str | None
    include_preamble: bool
    preamble_only: bool
    format_options: Mapping[str, str]
    emitter_options: Mapping[str, object]
    initial_column: int
    heterogeneous_strategy: str | None
    default_type_options: Mapping[str, str]
    module_name: str | None
    multiline_raw_string_delimiter_base: str | None
    record_struct_name_prefix: str | None
    record_shape_names: str | None
    heterogeneous_value_name: str | None
    skip_if_unrepresentable: bool
    wrap_in_file: bool
    ref_case: str | None
    ref_key: str
    collection_layout: str
    variable_name: str | None
    existing_variable: bool
    modifiers: str | None


def typed_option[T](value: object, /, *, expected_type: type[T]) -> T:
    """Validate the output of a directive option converter."""
    if not isinstance(value, expected_type):
        raise _DirectiveError(
            message=f"Expected an option of type {expected_type.__name__}"
        )
    return value


def optional_option[T](
    value: object, /, *, expected_type: type[T]
) -> T | None:
    """Validate a directive option whenever it is present."""
    return (
        None
        if value is None
        else typed_option(value, expected_type=expected_type)
    )


@beartype
def _common_option_args(*, options: Mapping[str, object]) -> _CommonOptionArgs:
    """Extract the shared options from a directive's raw option
    mapping.
    """
    return _CommonOptionArgs(
        language=typed_option(options["language"], expected_type=str),
        input_format=optional_option(
            options.get("input-format"), expected_type=str
        ),
        pre_indent_level=typed_option(
            options.get("pre-indent-level", 0), expected_type=int
        ),
        indent=optional_option(options.get("indent"), expected_type=int),
        indent_char=optional_option(
            options.get("indent-char"), expected_type=str
        ),
        include_preamble="include-preamble" in options,
        preamble_only="preamble-only" in options,
        format_options={
            name: typed_option(options[name], expected_type=str)
            for name in _FORMAT_OPTION_GETTERS
            if name != "heterogeneous-strategy" and name in options
        },
        emitter_options={
            name: options[name] for name in _EMITTER_OPTIONS if name in options
        },
        initial_column=typed_option(
            options.get("initial-column", 0), expected_type=int
        ),
        heterogeneous_strategy=optional_option(
            options.get("heterogeneous-strategy"), expected_type=str
        ),
        default_type_options={
            name: typed_option(options[name], expected_type=str)
            for name in _DEFAULT_TYPE_OPTIONS
            if name in options
        },
        module_name=optional_option(
            options.get("module-name"), expected_type=str
        ),
        multiline_raw_string_delimiter_base=optional_option(
            options.get("multiline-raw-string-delimiter-base"),
            expected_type=str,
        ),
        record_struct_name_prefix=optional_option(
            options.get("record-struct-name-prefix"), expected_type=str
        ),
        record_shape_names=optional_option(
            options.get("record-shape-names"), expected_type=str
        ),
        heterogeneous_value_name=optional_option(
            options.get("heterogeneous-value-name"), expected_type=str
        ),
        skip_if_unrepresentable="skip-if-unrepresentable" in options,
        wrap_in_file="wrap-in-file" in options,
        ref_case=optional_option(options.get("ref-case"), expected_type=str),
        ref_key=typed_option(
            options.get("ref-key", "$ref"), expected_type=str
        ),
        collection_layout=typed_option(
            options.get("collection-layout", "compact"), expected_type=str
        ),
        variable_name=optional_option(
            options.get("variable-name"), expected_type=str
        ),
        existing_variable="existing-variable" in options,
        modifiers=optional_option(options.get("modifiers"), expected_type=str),
    )
