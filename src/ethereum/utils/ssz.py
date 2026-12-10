"""
Simple Serialize ([SSZ]) for specification dataclasses.

A dataclass deriving from [`SszContainer`][c] is an SSZ container whose
fields keep their Python types. Each field's SSZ type follows from its
annotation: fixed-width integers and fixed-size byte strings carry their
size, and a nested container is itself an `SszContainer`. What a Python
type cannot express (the width of an integer, the limit of a list, a
progressive list, a compatible union) rides as an `Annotated` marker.

Encoding, decoding and Merkleization are delegated to [remerkleable],
which every type here maps onto. Every type is Merkleized with SHA-256.

[SSZ]: https://github.com/ethereum/consensus-specs/blob/dev/ssz/simple-serialize.md
[c]: ref:ethereum.utils.ssz.SszContainer
[remerkleable]: https://github.com/ethereum/remerkleable
"""  # noqa: E501

from dataclasses import dataclass, fields
from typing import (
    Annotated,
    Any,
    ClassVar,
    Dict,
    Mapping,
    Tuple,
    Type,
    TypeVar,
    final,
    get_args,
    get_origin,
    get_type_hints,
)

from ethereum_types.bytes import Bytes, Bytes32, FixedBytes
from ethereum_types.numeric import FixedUnsigned, Unsigned
from remerkleable import basic as rmk_basic
from remerkleable.byte_arrays import ByteVector
from remerkleable.complex import Container
from remerkleable.complex import List as RmkList
from remerkleable.core import View
from remerkleable.progressive import (
    CompatibleUnion,
    ProgressiveByteList,
    ProgressiveContainer,
    ProgressiveList,
)


class _SszType:
    pass


@final
@dataclass(frozen=True)
class _Uint(_SszType):
    bits: int


@final
@dataclass(frozen=True)
class _ByteVector(_SszType):
    length: int


@final
@dataclass(frozen=True)
class _ProgressiveByteList(_SszType):
    pass


@final
@dataclass(frozen=True)
class _List(_SszType):
    element: _SszType
    limit: int


@final
@dataclass(frozen=True)
class _ProgressiveList(_SszType):
    element: _SszType


@final
@dataclass(frozen=True)
class _Container(_SszType):
    model: Type["SszContainer"]


@final
@dataclass(frozen=True)
class _CompatibleUnion(_SszType):
    options: Tuple[Tuple[int, Type["SszContainer"]], ...]


@final
@dataclass(frozen=True)
class _ListLimit:
    limit: int


@final
@dataclass(frozen=True)
class _ProgressiveListMarker:
    pass


def uint(bits: int) -> _SszType:
    """
    Mark an integer field with its SSZ width, for an integer type that
    does not fix its own width.
    """
    if bits not in (8, 16, 32, 64, 128, 256):
        raise ValueError(f"unsupported SSZ integer width: {bits}")
    return _Uint(bits)


def ssz_list(limit: int) -> _ListLimit:
    """
    Mark a tuple field as an SSZ list of at most `limit` elements.
    """
    return _ListLimit(limit)


def progressive_list() -> _ProgressiveListMarker:
    """
    Mark a tuple field as an SSZ progressive list ([EIP-7916]).

    [EIP-7916]: https://eips.ethereum.org/EIPS/eip-7916
    """
    return _ProgressiveListMarker()


def progressive_byte_list() -> _SszType:
    """
    Mark a byte field as an SSZ progressive byte list ([EIP-7916]).

    [EIP-7916]: https://eips.ethereum.org/EIPS/eip-7916
    """
    return _ProgressiveByteList()


def compatible_union(
    options: Mapping[int, Type["SszContainer"]],
) -> _SszType:
    """
    Mark a field as an SSZ compatible union ([EIP-8016]) of the container
    types `options`, each with its selector.

    The field's type is the union of the option types, and a value's
    selector follows from its type.

    [EIP-8016]: https://eips.ethereum.org/EIPS/eip-8016
    """
    return _CompatibleUnion(tuple(sorted(options.items())))


class SszContainer:
    """
    A dataclass that is an SSZ container.
    """


class ProgressiveSszContainer(SszContainer):
    """
    A dataclass that is an SSZ progressive container ([EIP-7495]).

    `ACTIVE_FIELDS` is the container's active-field bitvector. A zero
    marks a position that holds no field of this container, and the
    fields fill the positions marked one, in order.

    [EIP-7495]: https://eips.ethereum.org/EIPS/eip-7495
    """

    ACTIVE_FIELDS: ClassVar[Tuple[int, ...]]


SszValue = Any
"""
A value of any of the types this module serializes.
"""

_C = TypeVar("_C")


def encode(value: SszValue, annotation: Any = None) -> Bytes:
    """
    Serialize `value`, of the type `annotation` or else of its own type.
    """
    if annotation is None:
        annotation = type(value)
    return Bytes(_to_view(annotation, value).encode_bytes())


def decode(annotation: Type[_C], data: bytes) -> _C:
    """
    Deserialize a value of the type `annotation` from `data`.

    The serialization of an SSZ type is not unique to its value: a decoder
    can accept data whose offsets leave gaps. Callers that require the
    canonical serialization compare the value's `encode` with `data`.
    """
    view = _remerkleable_type(_resolve(annotation)).decode_bytes(data)
    return _from_view(annotation, view)


def hash_tree_root(value: SszValue, annotation: Any = None) -> Bytes32:
    """
    Compute the `hash_tree_root` of `value`, of the type `annotation` or
    else of its own type.
    """
    if annotation is None:
        annotation = type(value)
    return Bytes32(_to_view(annotation, value).hash_tree_root())


def _split_annotated(annotation: Any) -> Tuple[Any, Any]:
    """
    Split an annotation into its base type and its one SSZ marker, if any.
    """
    if get_origin(annotation) is not Annotated:
        return annotation, None
    base, *metadata = get_args(annotation)
    markers = [
        item
        for item in metadata
        if isinstance(item, (_SszType, _ListLimit, _ProgressiveListMarker))
    ]
    if len(markers) != 1:
        raise TypeError(f"expected exactly one SSZ marker: {annotation!r}")
    return base, markers[0]


def _element_annotation(annotation: Any) -> Any:
    """
    Return the element annotation of a `Tuple[T, ...]` annotation.
    """
    base, _ = _split_annotated(annotation)
    args = get_args(base)
    if get_origin(base) is not tuple or len(args) != 2 or args[1] is not ...:
        raise TypeError(f"SSZ lists are `Tuple[T, ...]`: {base!r}")
    return args[0]


def _resolve(annotation: Any) -> _SszType:
    """
    Resolve the SSZ type of an annotation.
    """
    base, marker = _split_annotated(annotation)
    if isinstance(marker, _ListLimit):
        element = _resolve(_element_annotation(annotation))
        return _List(element, marker.limit)
    if isinstance(marker, _ProgressiveListMarker):
        return _ProgressiveList(_resolve(_element_annotation(annotation)))
    if isinstance(marker, _Uint):
        if not isinstance(base, type) or not issubclass(base, Unsigned):
            raise TypeError(f"an SSZ uint is an unsigned integer: {base!r}")
        return marker
    if isinstance(marker, _ProgressiveByteList):
        if not isinstance(base, type) or not issubclass(base, bytes):
            raise TypeError(f"an SSZ byte list is bytes: {base!r}")
        return marker
    if isinstance(marker, _CompatibleUnion):
        option_types = {option for _, option in marker.options}
        if set(get_args(base) or (base,)) != option_types:
            raise TypeError(
                f"union options do not match the field type: {annotation!r}"
            )
        return marker
    if marker is not None:
        raise TypeError(f"unsupported SSZ marker: {marker!r}")

    if isinstance(base, type):
        if issubclass(base, FixedBytes):
            return _ByteVector(base.LENGTH)
        if issubclass(base, FixedUnsigned):
            return _Uint(int(base.MAX_VALUE).bit_length())
        if issubclass(base, SszContainer):
            return _Container(base)
    raise TypeError(f"no SSZ type for {annotation!r}")


_FIELDS: Dict[Type[SszContainer], Tuple[Tuple[str, Any], ...]] = {}


def _container_fields(
    model: Type[SszContainer],
) -> Tuple[Tuple[str, Any], ...]:
    """
    Return the name and annotation of each field of a container, in order.
    """
    if model not in _FIELDS:
        hints = get_type_hints(model, include_extras=True)
        model_fields = fields(model)  # type: ignore[arg-type]
        _FIELDS[model] = tuple(
            (field.name, hints[field.name]) for field in model_fields
        )
    return _FIELDS[model]


_TYPES: Dict[_SszType, Type[View]] = {}


def _remerkleable_type(ssz_type: _SszType) -> Type[View]:
    """
    Return the remerkleable type of an SSZ type.
    """
    if ssz_type in _TYPES:
        return _TYPES[ssz_type]
    result: Any
    if isinstance(ssz_type, _Uint):
        result = getattr(rmk_basic, f"uint{ssz_type.bits}")
    elif isinstance(ssz_type, _ByteVector):
        result = ByteVector[ssz_type.length]
    elif isinstance(ssz_type, _ProgressiveByteList):
        result = ProgressiveByteList
    elif isinstance(ssz_type, _List):
        element = _remerkleable_type(ssz_type.element)
        result = RmkList[element, ssz_type.limit]
    elif isinstance(ssz_type, _ProgressiveList):
        result = ProgressiveList[_remerkleable_type(ssz_type.element)]
    elif isinstance(ssz_type, _CompatibleUnion):
        result = CompatibleUnion(
            {
                selector: _remerkleable_type(_Container(option))
                for selector, option in ssz_type.options
            }
        )
    elif isinstance(ssz_type, _Container):
        model = ssz_type.model
        annotations = {
            name: _remerkleable_type(_resolve(annotation))
            for name, annotation in _container_fields(model)
        }
        base: Any = Container
        if issubclass(model, ProgressiveSszContainer):
            active_fields = list(model.ACTIVE_FIELDS)
            if sum(active_fields) != len(annotations):
                raise TypeError(
                    f"{model.__name__}.ACTIVE_FIELDS does not match its "
                    f"{len(annotations)} fields"
                )
            base = ProgressiveContainer(active_fields=active_fields)
        result = type(
            f"{model.__name__}Ssz", (base,), {"__annotations__": annotations}
        )
    else:
        raise TypeError(f"unsupported SSZ type: {ssz_type!r}")
    _TYPES[ssz_type] = result
    return result


def _to_view(annotation: Any, value: SszValue) -> Any:
    """
    Convert a value of the type `annotation` to its remerkleable view.
    """
    ssz_type = _resolve(annotation)
    view_type: Any = _remerkleable_type(ssz_type)
    if isinstance(ssz_type, (_List, _ProgressiveList)):
        element = _element_annotation(annotation)
        return view_type(*(_to_view(element, item) for item in value))
    if isinstance(ssz_type, _CompatibleUnion):
        for selector, option in ssz_type.options:
            if type(value) is option:
                return view_type(
                    selector=selector, data=_to_view(option, value)
                )
        raise TypeError(f"{type(value).__name__} is no option of {ssz_type}")
    if isinstance(ssz_type, _Container):
        return view_type(
            **{
                name: _to_view(field, getattr(value, name))
                for name, field in _container_fields(ssz_type.model)
            }
        )
    if isinstance(ssz_type, _Uint):
        return view_type(int(value))
    return view_type(bytes(value))


def _from_view(annotation: Any, view: Any) -> Any:
    """
    Convert a remerkleable view to a value of the type `annotation`.
    """
    ssz_type = _resolve(annotation)
    base, _ = _split_annotated(annotation)
    if isinstance(ssz_type, (_List, _ProgressiveList)):
        element = _element_annotation(annotation)
        return tuple(_from_view(element, item) for item in view)
    if isinstance(ssz_type, _CompatibleUnion):
        option = dict(ssz_type.options)[int(view.selector())]
        return _from_view(option, view.data())
    if isinstance(ssz_type, _Container):
        model: Any = ssz_type.model
        return model(
            **{
                name: _from_view(field, getattr(view, name))
                for name, field in _container_fields(model)
            }
        )
    if isinstance(ssz_type, _Uint):
        return base(int(view))
    return base(bytes(view))


__all__ = [
    "ProgressiveSszContainer",
    "SszContainer",
    "SszValue",
    "compatible_union",
    "decode",
    "encode",
    "hash_tree_root",
    "progressive_byte_list",
    "progressive_list",
    "ssz_list",
    "uint",
]
