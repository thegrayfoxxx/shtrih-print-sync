from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from itertools import batched
from ssl import SSLCertVerificationError
from typing import Protocol

from python_1c_odata import Infobase

from ...domain.settings import Source
from ...domain.values import Row

DEFAULT_PAGE_SIZE = 200
PAGE_SIZE = DEFAULT_PAGE_SIZE


def open_source(source: Source, get_secret: Callable[[str], str]) -> Infobase:
    return Infobase(
        source.server,
        source.publication,
        get_secret(source.username_env),
        get_secret(source.password_env),
        timeout=20,
    )


async def _odata_response[T](request: Awaitable[T]) -> T:
    """Не передавать в интерфейс фрагменты ответа из ошибок разбора."""
    try:
        return await request
    except SSLCertVerificationError:
        # Ошибка проверки сертификата также наследует ValueError.
        raise
    except ValueError:
        raise ValueError(
            "Не удалось разобрать ответ 1С. Проверьте публикацию OData."
        ) from None


async def entity_metadata(infobase: Infobase, entity: str):
    try:
        return await _odata_response(infobase.entity_type_for_set(entity))
    except KeyError:
        raise ValueError("Нужный набор отсутствует в метаданных OData.") from None
    except AssertionError:
        raise ValueError("1С не вернула корректные метаданные OData.") from None


async def read_rows(
    infobase: Infobase,
    entity: str,
    fields: Sequence[str],
    odata_filter: str | None,
    *,
    optional_fields: Sequence[tuple[str, ...]] = (),
    page_size: int | None = None,
) -> list[Row]:
    metadata = await entity_metadata(infobase, entity)
    available = {field.name for field in metadata.properties}
    unknown = set(fields) - available
    if unknown:
        raise ValueError(
            f"{entity}: в OData отсутствуют поля {', '.join(sorted(unknown))}."
        )
    if not metadata.keys:
        raise ValueError(f"{entity}: у ресурса нет ключей для постраничного чтения.")

    extra_fields: list[str] = []
    for group in optional_fields:
        if available.issuperset(group):
            extra_fields.extend(group)
    selected = tuple(dict.fromkeys((*metadata.keys, *fields, *extra_fields)))
    order = ",".join(metadata.keys)

    async def count() -> int:
        result = await _odata_response(
            infobase.get(f"{entity}/$count", odata_filter=odata_filter)
        )
        if type(result) is not int or result < 0:
            raise ValueError(f"{entity}: 1С не вернула количество записей.")
        return result

    total = await count()

    async def read_page(offset: int) -> list[Row]:
        page = await _odata_response(
            infobase.get(
                entity,
                select=selected,
                odata_filter=odata_filter,
                orderby=order,
                skip=offset,
                top=PAGE_SIZE if page_size is None else page_size,
            )
        )
        if not isinstance(page, dict) or not isinstance(
            value := page.get("value"), list
        ):
            raise ValueError(f"{entity}: некорректный ответ 1С.")
        if not value or offset + len(value) > total:
            raise ValueError(
                f"{entity}: количество записей изменилось во время чтения."
            )
        for row in value:
            if not isinstance(row, dict) or any(field not in row for field in selected):
                raise ValueError(f"{entity}: 1С не вернула все запрошенные поля.")
        return value

    rows: list[Row] = []
    seen: set[tuple[object, ...]] = set()
    pages = 0
    while len(rows) < total:
        for row in await read_page(len(rows)):
            keys = tuple(row[key] for key in metadata.keys)
            if (
                any(type(key) not in (str, int, float, bool) for key in keys)
                or keys in seen
            ):
                raise ValueError(
                    f"{entity}: некорректный или повторяющийся ключ записи."
                )
            seen.add(keys)
            rows.append(row)
        pages += 1

    if pages <= 1:
        return rows

    # $skip может пропустить товар при замене строк без изменения $count.
    # Сравниваем по позиции в порядке ключей, независимо от размеров страниц.
    seen.clear()
    if await count() != total:
        raise ValueError(f"{entity}: количество записей изменилось во время чтения.")
    offset = 0
    while offset < total:
        for current in await read_page(offset):
            previous = rows[offset]
            if any(
                type(current[field]) is not type(previous[field])
                or current[field] != previous[field]
                for field in selected
            ):
                raise ValueError(
                    f"{entity}: данные 1С изменились во время чтения. "
                    "Повторите подготовку после завершения изменений в 1С."
                )
            offset += 1
    return rows


class RowReader(Protocol):
    async def __call__(
        self,
        infobase: Infobase,
        entity: str,
        fields: Sequence[str],
        odata_filter: str | None,
        /,
        *,
        optional_fields: Sequence[tuple[str, ...]] = (),
    ) -> list[Row]: ...


@dataclass(frozen=True)
class Queries:
    infobase: Infobase
    read: RowReader

    async def matching(
        self,
        entity: str,
        fields: Sequence[str],
        odata_filter: str | None,
        matches: Sequence[str],
        *,
        optional_fields: Sequence[tuple[str, ...]] = (),
    ) -> list[Row]:
        rows: list[Row] = []
        for batch in batched(matches, 15):
            condition = " or ".join(batch)
            if odata_filter:
                condition = f"({odata_filter}) and ({condition})"
            rows.extend(
                await self.read(
                    self.infobase,
                    entity,
                    fields,
                    condition,
                    optional_fields=optional_fields,
                )
            )
        return rows
