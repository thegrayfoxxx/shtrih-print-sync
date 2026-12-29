"""Локальный замер подготовки и обмена. Рабочие настройки не читаются."""

import argparse
import asyncio
import json
from collections import Counter
from contextlib import ExitStack
from dataclasses import replace
from time import perf_counter

import pytest

from scripts.check_udp import HOST, emulator
from scripts.measurements import environment, summary
from shtrih_print_sync.application.results import PreparationError
from shtrih_print_sync.domain.settings import Profile, Scale, Settings
from shtrih_print_sync.infrastructure.jobs import prepare_upload
from shtrih_print_sync.infrastructure.odata import client
from shtrih_print_sync.infrastructure.scales.client import ScaleClient
from shtrih_print_sync.infrastructure.scales.preflight import plan_scale
from shtrih_print_sync.infrastructure.scales.upload import upload_scale
from shtrih_print_sync.infrastructure.storage.decoding import load_source
from tests.test_multisource_e2e import SHOP_PRODUCT, odata_source


def options():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--size", type=int, default=100, choices=(1, 100, 199, 200, 201, 1000, 10000)
    )
    parser.add_argument("--samples", type=int, default=5)
    parser.add_argument("--devices", type=int, choices=(1, 2, 3), default=1)
    parser.add_argument("--profiles", type=int, choices=(1, 2), default=1)
    parser.add_argument("--sources", type=int, choices=(1, 2), default=1)
    parser.add_argument("--changes", type=int, choices=(0, 10, 100), default=0)
    parser.add_argument("--descriptions", action="store_true")
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--fail-first", action="store_true")
    parser.add_argument("--delay-ms", type=int, choices=(0, 100), default=0)
    args = parser.parse_args()
    if not args.devices >= args.profiles >= args.sources:
        parser.error("Требуется устройств ≥ профилей ≥ источников.")
    if args.samples < 5:
        parser.error("Нужно минимум пять замеров.")
    if (args.size == 10000 or args.fail_first) and not args.prepare_only:
        parser.error("Для 10 000 товаров и проверки отказа нужен --prepare-only.")
    if args.prepare_only and (args.changes or args.descriptions):
        parser.error("Изменения и описания проверяются только при обмене.")
    if args.size * args.changes % 100:
        parser.error("Выберите долю изменений, дающую целое число товаров.")
    return args


def setup(stack, args):
    rows: list[dict[str, object]] = [
        dict(
            SHOP_PRODUCT,
            Ref_Key=f"00000000-0000-0000-0000-{i:012}",
            PLU=i,
            Code=10000 + i,
        )
        for i in range(1, args.size + 1)
    ]
    servers = [
        stack.enter_context(
            odata_source(rows, username="demo", password="demo", delay_ms=args.delay_ms)
        )
        for _ in range(args.sources)
    ]
    servers[0].fail = args.fail_first
    sources = {
        f"s{i}": load_source(
            {"url": server.url, "username_env": "USER", "password_env": "PASSWORD"}
        )
        for i, server in enumerate(servers)
    }
    profiles = {
        f"p{i}": Profile(
            "Catalog_Goods",
            "DeletionMark eq false",
            "PLU",
            "Code",
            "Description",
            "Price",
            None,
            None,
            source_id=f"s{i % args.sources}",
        )
        for i in range(args.profiles)
    }
    scales = {
        f"d{i}": Scale(
            f"Demo {i}",
            HOST,
            0 if args.prepare_only else stack.enter_context(emulator(layout=1)),
            0,
            "unused",
            f"p{i % args.profiles}",
            upload_descriptions=args.descriptions,
        )
        for i in range(args.devices)
    }
    return Settings(sources, profiles, scales), servers, rows


def elapsed(start):
    return (perf_counter() - start) * 1000


def check_plan(targets, expected, metrics):
    start = perf_counter()

    def progress(_message):
        metrics.setdefault("first_plan_progress_ms", elapsed(start))

    def forbid_write(*args, **kwargs):
        raise RuntimeError("Попытка записи во время сверки")

    with pytest.MonkeyPatch.context() as patch:
        for method in (
            "upload_catalog",
            "upload_catalog_blocks",
            "upload_messages",
            "write_message_line",
            "write_extended_plu",
        ):
            patch.setattr(ScaleClient, method, forbid_write)
        for scale, products in targets:
            plan = plan_scale(scale, "30", products, on_progress=progress)
            changed = sum(row.status in {"new", "changed"} for row in plan)
            conflict = next((row for row in plan if row.status == "conflict"), None)
            if conflict:
                raise RuntimeError(conflict.reason)
            if changed != expected or len(plan) != len(products):
                raise RuntimeError(f"План: {changed}, ожидалось {expected}.")
    metrics["plan_ms"] = elapsed(start)


def exchange(settings, catalogs, expected, descriptions, metrics):
    targets = []
    for scale in settings.scales.values():
        products = catalogs[scale.profile].products
        if descriptions:
            products = [
                replace(p, description=f"Цена в копейках: {p.price_kopecks}")
                for p in products
            ]
        targets.append((scale, products))

    check_plan(targets, expected, metrics)
    start = perf_counter()
    written = lines = 0
    for scale, products in targets:
        result = upload_scale(scale, "30", products)
        written += result.written
        lines += result.verified_lines
        if (result.confirmed, result.written, result.verified_lines) != (
            len(products),
            expected,
            expected if descriptions else 0,
        ):
            raise RuntimeError(f"Неожиданный итог: {result}")
    metrics["upload_ms"] = elapsed(start)
    return written, lines


def sample(settings, servers, args, expected):
    for server in servers:
        server.paths.clear()
    response = client._odata_response
    waits = []

    async def timed_response(request):
        begin = perf_counter()
        try:
            return await response(request)
        finally:
            waits.append(elapsed(begin))

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "_odata_response", timed_response)
        start = perf_counter()
        catalogs = asyncio.run(
            prepare_upload(settings, settings.scales, lambda _: "demo")
        )
        metrics = {"prepare_ms": elapsed(start), "odata_wait_sum_ms": sum(waits)}
    failed = []
    if catalogs.keys() != settings.profiles.keys():
        raise RuntimeError("Неполный набор профилей")
    for name, result in catalogs.items():
        if isinstance(result, PreparationError):
            if not args.fail_first or settings.profiles[name].source_id != "s0":
                raise RuntimeError(result.message)
            failed.append(name)
        elif len(result.products) != args.size:
            raise RuntimeError("Неполная выборка")
    if args.fail_first and not failed:
        raise RuntimeError("Источник должен был вернуть ошибку")
    requests = Counter(
        path.split("/")[-1] for server in servers for path in server.paths
    )
    passes = 2 if args.size > 200 else 1
    if requests["Catalog_Goods"] != (args.profiles - len(failed)) * passes * (
        (args.size + 199) // 200
    ):
        raise RuntimeError(f"Неожиданное число запросов: {requests}")
    writes = (
        (0, 0)
        if args.prepare_only
        else exchange(settings, catalogs, expected, args.descriptions, metrics)
    )
    return metrics, requests, failed, writes


def run(args):
    samples = []
    changed = args.size * args.changes // 100
    with ExitStack() as stack:
        settings, servers, rows = setup(stack, args)
        _, requests, failed, _ = sample(settings, servers, args, args.size)
        for index in range(args.samples):
            for row in rows[:changed]:
                row["Price"] = "129.90" if index % 2 else "130.00"
            metrics, counts, errors, writes = sample(settings, servers, args, changed)
            if counts != requests or errors != failed:
                raise RuntimeError("Непостоянный состав запросов или ошибок")
            samples.append(metrics)
    result = {
        **vars(args),
        **environment(),
        "metrics": {
            key: summary([item[key] for item in samples]) for key in samples[0]
        },
        "requests": requests,
        "failed_profiles": failed,
        "written_plu": writes[0],
        "written_lines": writes[1],
    }
    return result


if __name__ == "__main__":
    print(json.dumps(run(options()), sort_keys=True))
