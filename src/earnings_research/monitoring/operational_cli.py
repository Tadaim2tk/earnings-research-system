"""Operational CLI handlers kept separate from argparse wiring."""

import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Optional

from earnings_research.monitoring.github_api import GitHubAPIClient
from earnings_research.monitoring.handoff import write_research_handoff
from earnings_research.monitoring.models import OfflineSourceInput
from earnings_research.monitoring.notifications import (
    NotificationReceipt,
    build_issue_plan,
    build_workflow_failure_plan,
    deliver_issue_notification,
)
from earnings_research.monitoring.operations import execute_live_run, execute_offline_run
from earnings_research.monitoring.persistence import artifact_name, verify_bundle, verify_uploaded_bundle
from earnings_research.monitoring.registry import (
    active_target_plan,
    catches_up_a_missed_close,
    event_window_open,
    find_target,
    load_registry,
    observed_after_the_close,
    observed_event_dates,
)
from earnings_research.validation.validator import validate_monitor_bundle

JST = timezone(timedelta(hours=9))


def plan_registry(
    registry_path: Path,
    target_id: Optional[str],
    fixture_name: Optional[str],
    planned_at: Optional[str] = None,
    force: bool = False,
    previous_state_dir: Optional[Path] = None,
) -> int:
    rows = load_registry(registry_path)
    planned = _aware_datetime(planned_at, "planned_at") if planned_at else None
    observed = {}
    successes = {}
    if previous_state_dir is not None and planned is not None:
        successes = _last_success_times(Path(previous_state_dir))
        observed = observed_event_dates(
            rows,
            _published_schedules(Path(previous_state_dir)),
            planned.astimezone(JST).date(),
        )
        unresolved = sorted(
            row["monitor_target_id"]
            for row in rows
            if row.get("schedule_source_target_id", "").strip()
            and row["monitor_target_id"] not in observed
        )
        if unresolved:
            # Falling back to the registry column is the safe direction only if
            # someone can see that it happened. Planning silently from a date
            # the company already moved is how an event window fails to open.
            print(
                "schedule source unresolved, planning from the registry column: %s"
                % ", ".join(unresolved),
                file=sys.stderr,
            )
        unknown = sorted(
            row["monitor_target_id"]
            for row in active_target_plan(rows)
            if row["monitor_target_id"] not in successes
        )
        if unknown:
            # 同じ理由で、こちらも黙って戻らない。状態が読めない対象は通常日の
            # 判定が時計に戻り、**枠が落ちた日がまた見えないまま消える。**
            # 消えたことが読める状態にしておく。
            print(
                "previous state unresolved, planning the normal day from the clock: %s"
                % ", ".join(unknown),
                file=sys.stderr,
            )
    targets = active_target_plan(
        rows,
        planned_at=planned,
        force=force,
        observed_event_dates=observed,
        last_success_times=successes,
    )
    if target_id:
        targets = [target for target in targets if target.get("monitor_target_id") == target_id]
        if len(targets) != 1:
            raise ValueError("requested active monitor target was not found")
    plan = [
        {
            "monitor_target_id": target["monitor_target_id"],
            "registry": str(registry_path),
            "fixture_name": fixture_name or "",
            "source_mode": "offline" if fixture_name else "live",
            "event_date": target.get("event_date", ""),
        }
        for target in targets
    ]
    print(json.dumps(plan, ensure_ascii=False, separators=(",", ":")))
    return 0


def recheck_due(
    registry_path: Path,
    target_id: str,
    previous_dir: Optional[Path],
    at: str,
    event_date: Optional[str] = None,
) -> int:
    """待ち終わってから、**同じ日に誰かが既に観測したか**だけを見る。

    plan は同時に走っている別の実行の結果を見られない。遅れて重なった2本が
    どちらも「今日はまだ成功していない」を見ると、両方がdueになる。target ごとの
    concurrency は順番に並べるだけなので（`cancel-in-progress: false`）、
    **2本目は更新後の状態を取得しておきながら、そのまま同じ日に二度取りに行く。**

    取得元への要求は `system_policy:public-web-low-frequency-v1` の下にある。
    一日一度という境界は、待ち終わった側でも確かめる。

    **この再判定が取り消せるのは、観測があった証拠があるときだけである。**
    plan の判定をそのまま流用すると、待っている間に artifact が失効・削除されて
    状態が読めなくなった場合に、時計の fallback が働いて 21時以降は `false` に
    倒れる。**観測した証拠が無いのに「今日はもう観測した」と言うことになり、
    `state_unavailable` で止まる経路まで飛ばしてしまう。** 分からないときは
    観測する。余分に一度取ることより、取り損ねることの方が害が大きい。
    """
    reason = ""
    try:
        rows = load_registry(registry_path)
        target = find_target(rows, target_id)
        if event_date:
            target["event_date"] = event_date
        planned = _aware_datetime(at, "at")
        successes = _last_success_times(Path(previous_dir)) if previous_dir else {}
        last_success = successes.get(target_id, "")
        if event_window_open(target, planned):
            # 発表の窓では6枠とも走る。一日一度の規則は通常日のもの。
            due, reason = True, "event window open"
        else:
            observed = observed_after_the_close(last_success, planned)
            if observed is None:
                due, reason = True, "no committed state at recheck"
            elif catches_up_a_missed_close(planned):
                # 17時より前（ERS-ADR-0086）。見るのは前の営業日の大引け後。
                if observed:
                    due, reason = False, "previous business day's close already observed"
                else:
                    due, reason = True, "catching up the previous business day's close"
            elif observed:
                due, reason = False, "already observed after the close today"
            else:
                due, reason = True, "no post-close observation today"
    except (OSError, ValueError, KeyError) as exc:
        due, last_success = True, ""
        reason = "recheck failed: %s" % exc
    if not due:
        print("skipping the duplicate source request: %s" % reason, file=sys.stderr)
    elif reason != "no post-close observation today":
        # 通常の「まだ観測していない」以外は、なぜ通したのかを残す。
        print("observing anyway: %s" % reason, file=sys.stderr)
    print(
        json.dumps(
            {"due": due, "reason": reason, "last_success_at": last_success},
            ensure_ascii=False,
            separators=(",", ":"),
        )
    )
    return 0


def fetch_state(repository: str, target_id: str, output_dir: Path) -> int:
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        raise ValueError("GITHUB_TOKEN is required for artifact lookup")
    bundle = GitHubAPIClient(repository=repository, token=token).fetch_previous_bundle(
        monitor_target_id=target_id,
        output_dir=output_dir,
    )
    print(json.dumps({"state": "missing" if bundle is None else "verified"}, separators=(",", ":")))
    return 0


def run_offline(
    *,
    registry_path: Path,
    target_id: str,
    fixture_dir: Path,
    fixture_name: str,
    previous_dir: Optional[Path],
    output_dir: Path,
    run_id: str,
    started_at: str,
    finished_at: str,
    event_date_value: Optional[str],
    gap_acknowledgement_path: Optional[Path] = None,
) -> int:
    target = find_target(load_registry(registry_path), target_id)
    previous = None
    if previous_dir is not None and (previous_dir / "manifest.json").is_file():
        previous = verify_bundle(previous_dir, expected_target_id=target_id)
    started = _aware_datetime(started_at, "started_at")
    finished = _aware_datetime(finished_at, "finished_at")
    event_date = date.fromisoformat(event_date_value) if event_date_value else None
    acknowledgements = _load_gap_acknowledgement(gap_acknowledgement_path, previous, started)
    html_path = fixture_dir / (fixture_name + ".html")
    metadata_path = fixture_dir / (fixture_name + ".json")
    bundle = execute_offline_run(
        target=target,
        source_input=OfflineSourceInput(
            html_path=html_path if html_path.is_file() else None,
            metadata_path=metadata_path,
            observed_at=started,
        ),
        previous_bundle=previous,
        output_dir=output_dir,
        run_id=run_id,
        started_at=started,
        finished_at=finished,
        event_date=event_date,
        gap_acknowledgements=acknowledgements,
    )
    run_attempt_value = os.environ.get("GITHUB_RUN_ATTEMPT", "")
    run_attempt = int(run_attempt_value) if run_attempt_value else None
    print(
        json.dumps(
            {
                "artifact_name": artifact_name(bundle.manifest, run_attempt=run_attempt),
                "run_result": bundle.latest_run["run_result"],
                "target_state": bundle.checkpoint["target_state"],
                "checkpoint_version": bundle.manifest.checkpoint_version,
            },
            separators=(",", ":"),
        )
    )
    return 0


def run_live(
    *,
    registry_path: Path,
    target_id: str,
    previous_dir: Optional[Path],
    output_dir: Path,
    run_id: str,
    started_at: str,
    finished_at: str,
    gap_acknowledgement_path: Optional[Path] = None,
    event_date: Optional[str] = None,
) -> int:
    target = find_target(load_registry(registry_path), target_id)
    if event_date:
        # The plan resolved this from the schedule source. Without it the stale
        # window is computed from the registry column the plan already
        # overrode, so the announcement day would keep the 60h normal threshold
        # instead of the 12h event-day one.
        target["event_date"] = event_date
    previous = None
    if previous_dir is not None and (previous_dir / "manifest.json").is_file():
        previous = verify_bundle(previous_dir, expected_target_id=target_id)
    started = _aware_datetime(started_at, "started_at")
    finished = _aware_datetime(finished_at, "finished_at")
    acknowledgements = _load_gap_acknowledgement(gap_acknowledgement_path, previous, started)
    bundle = execute_live_run(
        target=target,
        previous_bundle=previous,
        output_dir=output_dir,
        run_id=run_id,
        started_at=started,
        finished_at=finished,
        gap_acknowledgements=acknowledgements,
    )
    run_attempt_value = os.environ.get("GITHUB_RUN_ATTEMPT", "")
    run_attempt = int(run_attempt_value) if run_attempt_value else None
    print(
        json.dumps(
            {
                "artifact_name": artifact_name(bundle.manifest, run_attempt=run_attempt),
                "run_result": bundle.latest_run["run_result"],
                "target_state": bundle.checkpoint["target_state"],
                "checkpoint_version": bundle.manifest.checkpoint_version,
            },
            separators=(",", ":"),
        )
    )
    return 0


def verify_state(bundle_dir: Path) -> int:
    bundle = verify_uploaded_bundle(bundle_dir)
    print(
        json.dumps(
            {
                "artifact_name": artifact_name(bundle.manifest),
                "run_result": bundle.latest_run["run_result"],
                "target_state": bundle.checkpoint["target_state"],
            },
            separators=(",", ":"),
        )
    )
    return 0


def build_handoff(bundle_dir: Path, output_path: Path) -> int:
    bundle = verify_bundle(bundle_dir)
    created = write_research_handoff(bundle, output_path)
    print(json.dumps({"handoff_required": created}, separators=(",", ":")))
    return 0


def _published_schedules(state_dir: Path) -> Dict[str, str]:
    """Read last_seen_schedule from every downloaded bundle.

    A missing or unreadable bundle simply contributes nothing, so planning falls
    back to the registry column instead of failing the run.
    """
    return _checkpoint_field(state_dir, "last_seen_schedule")


def _last_success_times(state_dir: Path) -> Dict[str, str]:
    """Read last_success_at from every downloaded bundle.

    A target whose bundle is missing contributes nothing, and planning falls
    back to the clock for it. That is the fail-safe direction: an unknown
    target is treated as not yet observed today.
    """
    return _checkpoint_field(state_dir, "last_success_at")


def _checkpoint_field(state_dir: Path, field: str) -> Dict[str, str]:
    """Map each committed checkpoint's target to one of its fields."""
    values = {}
    if not state_dir.is_dir():
        return values
    for checkpoint_path in sorted(state_dir.glob("**/checkpoint.json")):
        try:
            checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(checkpoint, dict):
            # A list or a bare scalar is still valid JSON. Letting it raise here
            # would fail the plan and skip every target for that slot.
            continue
        target = str(checkpoint.get("monitor_target_id", ""))
        value = str(checkpoint.get(field, ""))
        if target and value:
            values[target] = value
    return values


def notify_state(
    *,
    bundle_dir: Path,
    repository: str,
    receipt_path: Path,
    recorded_at: str,
) -> int:
    bundle = verify_bundle(bundle_dir)
    timestamp = _aware_datetime(recorded_at, "recorded_at")
    plan = build_issue_plan(bundle)
    if plan is None:
        receipt = NotificationReceipt(
            bundle.manifest.monitor_target_id,
            bundle.manifest.monitor_run_id,
            "",
            "not_required",
            0,
            None,
            None,
            None,
            timestamp.isoformat(),
        )
    else:
        token = os.environ.get("GITHUB_TOKEN", "")
        if not token:
            raise ValueError("GITHUB_TOKEN is required for Issue notification")
        receipt = deliver_issue_notification(
            client=GitHubAPIClient(repository=repository, token=token),
            plan=plan,
            target_id=bundle.manifest.monitor_target_id,
            run_id=bundle.manifest.monitor_run_id,
            recorded_at=timestamp,
        )
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt.write(receipt_path)
    print(json.dumps({"notification_status": receipt.status}, separators=(",", ":")))
    return 1 if receipt.status == "failed" else 0


def notify_workflow_failure(
    *,
    target_id: str,
    repository: str,
    receipt_path: Path,
    recorded_at: str,
    workflow_run_url: str = "",
    reason: str = "no_bundle",
) -> int:
    """Report a monitor job that failed before any bundle existed."""
    timestamp = _aware_datetime(recorded_at, "recorded_at")
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        raise ValueError("GITHUB_TOKEN is required for Issue notification")
    plan = build_workflow_failure_plan(
        target_id=target_id,
        workflow_run_url=workflow_run_url,
        occurred_at=timestamp,
        reason=reason,
    )
    receipt = deliver_issue_notification(
        client=GitHubAPIClient(repository=repository, token=token),
        plan=plan,
        target_id=target_id,
        run_id="",
        recorded_at=timestamp,
    )
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt.write(receipt_path)
    print(json.dumps({"notification_status": receipt.status}, separators=(",", ":")))
    return 1 if receipt.status == "failed" else 0


def record_gap_acknowledgement(
    *,
    previous_dir: Path,
    output_path: Path,
    acknowledgement_id: str,
    gap_start: str,
    gap_end: str,
    acknowledged_at: str,
    acknowledged_by: str,
    reason: str,
    supersedes_id: str = "",
) -> int:
    bundle = verify_bundle(previous_dir)
    row = {
        "acknowledgement_id": acknowledgement_id,
        "monitor_target_id": bundle.manifest.monitor_target_id,
        "acknowledged_gap_start": _aware_datetime(gap_start, "acknowledged_gap_start").isoformat(),
        "acknowledged_gap_end": _aware_datetime(gap_end, "acknowledged_gap_end").isoformat(),
        "acknowledged_at": _aware_datetime(acknowledged_at, "acknowledged_at").isoformat(),
        "acknowledged_by": acknowledged_by,
        "reason": reason,
        "supersedes_acknowledgement_id": supersedes_id,
    }
    _validate_new_gap_acknowledgement(bundle, row)
    if output_path.exists():
        raise ValueError("gap acknowledgement output already exists")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({"acknowledgement_id": acknowledgement_id}, separators=(",", ":")))
    return 0


def _load_gap_acknowledgement(
    path: Optional[Path], bundle, transition_started_at: datetime
):
    if path is None:
        return []
    if bundle is None:
        raise ValueError("gap acknowledgement requires verified previous state")
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("gap acknowledgement must be valid JSON") from exc
    if not isinstance(row, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in row.items()
    ):
        raise ValueError("gap acknowledgement must be one string record")
    _validate_new_gap_acknowledgement(bundle, row)
    if _aware_datetime(row["acknowledged_at"], "acknowledged_at") > transition_started_at:
        raise ValueError("gap acknowledgement cannot be future-dated for this run")
    return [row]


def _validate_new_gap_acknowledgement(bundle, row) -> None:
    if (
        bundle.checkpoint.get("target_state") != "stopped"
        or bundle.checkpoint.get("last_error_code") != "state_unavailable"
    ):
        raise ValueError("gap acknowledgement requires a stale stopped checkpoint")
    last_success_value = bundle.checkpoint.get("last_success_at", "")
    if not last_success_value:
        raise ValueError("last_success_at is required to acknowledge a monitoring gap")
    last_success = _aware_datetime(last_success_value, "last_success_at")
    rows = bundle.gap_acknowledgements + [row]
    report = validate_monitor_bundle(
        {
            "monitor_target": [bundle.target],
            "monitor_run": bundle.runs,
            "monitor_resolution": bundle.resolutions,
            "monitor_gap_acknowledgement": rows,
            "monitor_checkpoint": [bundle.checkpoint],
        }
    )
    if not report.ok:
        raise ValueError(
            "gap acknowledgement failed validation:\n%s"
            % "\n".join(issue.format() for issue in report.issues)
        )
    gap_end = _aware_datetime(row["acknowledged_gap_end"], "acknowledged_gap_end")
    if gap_end < last_success:
        raise ValueError("acknowledged gap was already resolved by the latest success")


def _aware_datetime(value: str, name: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("%s must be timezone-aware" % name)
    return parsed
