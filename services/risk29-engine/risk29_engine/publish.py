from __future__ import annotations

import argparse
import asyncio
import logging
import os
import json
import tempfile
from pathlib import Path

import httpx

from .briefing import _core_market_health, build_material_alert, build_thai_brief
from .engine import Risk29Engine
from .models import Risk29History, Risk29Snapshot
from .sources import PublicSourceClient

logger = logging.getLogger(__name__)


async def _seed_previous(base_url: str | None, data_dir: Path) -> dict[str, str]:
    status = {"latest": "missing", "history": "missing"}
    if not base_url:
        return status

    base = base_url.rstrip("/")
    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
        for name, model in (
            ("latest.json", Risk29Snapshot),
            ("history.json", Risk29History),
        ):
            key = name.removesuffix(".json")
            try:
                response = await client.get(
                    f"{base}/{name}",
                    headers={"User-Agent": "risk29-engine/publisher"},
                )
                if response.status_code == 404:
                    continue
                response.raise_for_status()
                validated = model.model_validate_json(response.text)
            except (httpx.HTTPError, ValueError):
                status[key] = "error"
                continue
            (data_dir / name).write_text(validated.model_dump_json(indent=2))
            status[key] = "loaded"
    return status


def _signal_is_usable(signal) -> bool:
    return (
        signal.state != "unavailable"
        and signal.freshness in {"fresh", "delayed"}
        and signal.value is not None
        and signal.riskScore is not None
    )


def _unusable_signal_report(snapshot: Risk29Snapshot) -> str:
    rows: list[str] = []
    for signal in snapshot.signals:
        if _signal_is_usable(signal):
            continue
        if signal.freshness == "error":
            kind = "error"
        elif signal.freshness == "stale":
            kind = "stale"
        else:
            kind = signal.freshness
        age = (
            "none"
            if signal.ageSeconds is None
            else f"{signal.ageSeconds / 3600.0:.1f}h"
        )
        rows.append(
            f"{signal.id}: {kind} asOf={signal.asOf} age={age} "
            f"reason={signal.reason or 'none'}"
        )
    if not rows:
        return "no unusable signals listed"
    return "; ".join(rows)


def _coalesce_history(
    history: Risk29History,
    *,
    minimum_interval_seconds: int = 1800,
) -> Risk29History:
    """Collapse repeated CI/manual publishes inside the same short time window."""

    minimum_interval_ms = minimum_interval_seconds * 1000
    points = []
    for point in history.points:
        if points and point.time - points[-1].time < minimum_interval_ms:
            points[-1] = point
        else:
            points.append(point)
    return Risk29History(generatedAt=history.generatedAt, points=points)


async def publish(
    output_dir: Path,
    *,
    existing_base_url: str | None,
    minimum_available: int,
) -> Risk29Snapshot:
    output_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="risk29-publish-") as tmp:
        data_dir = Path(tmp)
        seed_status = await _seed_previous(existing_base_url, data_dir)
        if existing_base_url and "error" in seed_status.values():
            raise RuntimeError(
                "Refusing to publish because the prior durable Risk29 "
                f"publication could not be read safely: {seed_status}"
            )

        source_client = PublicSourceClient(
            timeout_seconds=float(os.getenv("RISK29_PUBLISH_HTTP_TIMEOUT_SECONDS", "20")),
            retry_attempts=int(os.getenv("RISK29_PUBLISH_RETRY_ATTEMPTS", "2")),
        )
        engine = Risk29Engine(
            source_client,
            data_dir=data_dir,
            refresh_seconds=1,
        )
        previous_history = engine.store.load_history()
        previous = previous_history.points[-1] if previous_history.points else None
        previous_snapshot = engine.store.load_latest()
        snapshot = await engine.latest(force=True)

        usable = sum(_signal_is_usable(signal) for signal in snapshot.signals)
        if snapshot.score is None or usable < minimum_available:
            report = _unusable_signal_report(snapshot)
            logger.warning("Unusable Risk29 signals before publish refusal:\n%s", report)
            print("Unusable Risk29 signals before publish refusal:")
            print(report)
            raise RuntimeError(
                "Refusing to publish low-coverage Risk29 snapshot: "
                f"usable={usable}/{snapshot.health.total}, "
                f"score={snapshot.score!r}; {report}"
            )

        history = _coalesce_history(engine.history(365))
        brief = build_thai_brief(snapshot, previous)
        alert = build_material_alert(
            snapshot,
            previous,
            previous_snapshot=previous_snapshot,
        )
        (output_dir / "latest.json").write_text(snapshot.model_dump_json(indent=2) + "\n")
        (output_dir / "history.json").write_text(history.model_dump_json(indent=2) + "\n")
        (output_dir / "brief-th.json").write_text(brief.model_dump_json(indent=2) + "\n")
        (output_dir / "alert.json").write_text(alert.model_dump_json(indent=2) + "\n")
        providers = getattr(source_client, "provider_health", {})
        oil = next((s for s in snapshot.signals if s.id == "oil_shock"), None)
        if "DCOILWTICO" in providers and oil is not None:
            providers["DCOILWTICO"]["dataFreshness"] = oil.freshness
        (output_dir / "provider-health.json").write_text(
            json.dumps({"generatedAt": str(snapshot.generatedAt), "providers": providers,
                        "coreMarketSession": _core_market_health(snapshot)}, indent=2) + "\n"
        )
        return snapshot


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Publish a validated Risk29 live snapshot")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument(
        "--existing-base-url",
        default=os.getenv("RISK29_EXISTING_BASE_URL"),
        help="Static base URL containing the previously published latest/history JSON",
    )
    parser.add_argument(
        "--minimum-available",
        type=int,
        default=int(os.getenv("RISK29_PUBLISH_MINIMUM_AVAILABLE", "7")),
    )
    return parser


async def _main() -> None:
    args = _parser().parse_args()
    snapshot = await publish(
        args.output_dir,
        existing_base_url=args.existing_base_url,
        minimum_available=args.minimum_available,
    )
    print(
        "Published Risk29 snapshot "
        f"score={snapshot.score} state={snapshot.state} "
        f"available={snapshot.health.available}/{snapshot.health.total} "
        f"generatedAt={snapshot.generatedAt}"
    )


if __name__ == "__main__":
    asyncio.run(_main())
