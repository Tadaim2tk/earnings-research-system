"""Read-only loading and planning for Human-owned monitor targets."""

import csv
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

from earnings_research.monitoring.stale import _business_days_until
from earnings_research.validation.validator import load_spec, validate_monitor_registry


JST = timezone(timedelta(hours=9))
# 通常日の観測は大引けの後に置く。同じ日に出た開示をその日のうちに見るため。
NORMAL_DAY_HOUR = 17


class RegistryError(ValueError):
    """Raised when Human-owned configuration is incomplete or invalid."""


def load_registry(path: Path) -> List[Dict[str, str]]:
    """Load and validate target configuration without exposing a write API."""
    path = Path(path)
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        expected = [column.name for column in load_spec("monitor_target").columns]
        if reader.fieldnames != expected:
            raise RegistryError("monitor registry columns must exactly match monitor_target schema")
        rows = list(reader)
    report = validate_monitor_registry(rows)
    if not report.ok:
        raise RegistryError("\n".join(issue.format() for issue in report.issues))
    return rows


def active_target_plan(
    rows: List[Dict[str, str]],
    *,
    planned_at: Optional[datetime] = None,
    force: bool = False,
    observed_event_dates: Optional[Dict[str, str]] = None,
    last_success_times: Optional[Dict[str, str]] = None,
) -> List[Dict[str, str]]:
    """Return only explicitly enabled, activated, approved Level 2 targets.

    ``observed_event_dates`` maps a target to the announcement date read from
    its schedule source. It takes precedence over the registry column so a date
    the company moved does not have to be retyped by hand.

    ``last_success_times`` maps a target to the ``last_success_at`` carried by
    its own committed checkpoint. It decides the normal day, so a dropped cron
    slot no longer costs the whole day. A target that is missing from it falls
    back to the clock.
    """
    active = [
        dict(row)
        for row in rows
        if row.get("enabled", "").lower() == "true"
        and row.get("activation_state") == "activated"
        and row.get("monitoring_level") == "level_2"
        and row.get("automated_access_permitted", "").lower() == "true"
    ]
    for row in active:
        observed = (observed_event_dates or {}).get(row["monitor_target_id"], "")
        if observed:
            row["event_date"] = observed
    if force or planned_at is None:
        return active
    return [
        row
        for row in active
        if _is_due(
            row,
            planned_at,
            (last_success_times or {}).get(row["monitor_target_id"], ""),
        )
    ]


def _is_due(target: Dict[str, str], planned_at: datetime, last_success: str = "") -> bool:
    if planned_at.tzinfo is None or planned_at.utcoffset() is None:
        raise RegistryError("planned_at must be timezone-aware")
    local = planned_at.astimezone(JST)
    if local.weekday() >= 5:
        return False
    if event_window_open(target, planned_at):
        return True
    # 通常日は一日一度で足りるが、**どの枠が動いたかで決めると枠が落ちた日が
    # 丸ごと消える。** 2026-08-29以降GitHubは6枠のうち4枠しか出さなくなり、
    # 落ちた枠が 17:17 JST だったので、5営業日続けて誰も観測しなかった。
    # workflow は success を返し続けた。
    #
    # だから「今日もう成功したか」で決める。まだなら大引け後のどの枠でも走る。
    # 17:17 が落ちても 21:17 が拾う。一日一度は時計ではなく事実で守る。
    observed = _local_datetime(last_success)
    if observed is None:
        # 状態が読めないときだけ従来の窓に戻す。**空文字と読めない文字列は
        # 同じ扱いにする** ——どちらも「どの日に観測できたか」を言っていない。
        # 上限のない再試行にはしないので、要求の頻度は前と変わらない。
        return NORMAL_DAY_HOUR <= local.hour < 21
    # **大引け前の成功は、その日を終わらせない。** 手動のdispatchや日付を
    # またいだ実行で午前中に成功していると、日付だけを比べる書き方では
    # 大引け後の観測が消え、15:30の開示が翌営業日まで見えなくなる。
    # 17時という条件は、それを見るために置いてある。
    #
    # **17時より前の実行は、前の営業日の大引け後が誰にも観測されていないときだけ
    # 走る（ERS-ADR-0086）。** 2026-12-01〜12-03 は GitHub が出す実行が1日1回に減り、
    # その1回が朝だったので、3営業日続けて誰も観測しなかった。「17時以降に始まる
    # 実行が毎日ある」という前提が外れた。朝の1回が、前の日のぶんを拾う。
    # 前の日が観測済みなら、いままでどおり大引けまで待つ。
    return observed < _latest_close(local)


def event_window_open(target: Dict[str, str], planned_at: datetime) -> bool:
    """Return whether the announcement window or the announcement day is open.

    The workflow fires every four hours at 01:17 through 21:17 JST, but a
    scheduled run can start hours late. Matching the hour exactly meant a
    delayed run never became due, so each cron slot owns the window that
    follows it instead.

    **一日一度の規則は通常日のものである。** 発表の窓では6枠とも走る。
    plan と、待ちが明けた後の再判定が同じ規則を見るように、ここに置く。
    """
    event_date = target.get("event_date", "")
    if not event_date:
        return False
    local = planned_at.astimezone(JST)
    parsed_event_date = datetime.fromisoformat(event_date).date()
    if local.date() == parsed_event_date:
        return True
    return (
        local.date() < parsed_event_date
        and _business_days_until(local.date(), parsed_event_date) <= 5
    )


def observed_after_the_close(last_success: str, planned_at: datetime) -> Optional[bool]:
    """いちばん新しい大引け（`_latest_close`）の後に成功しているか。分からなければ None。

    17時以降なら今日の大引け、17時より前なら前の営業日の大引けを見る。
    plan の通常日の判定と同じ規則である（ERS-ADR-0086）。

    **空文字も読めない文字列も None にする。** どちらも「どの日に観測できたか」を
    言っていない。呼ぶ側が、分からない場合をどちらへ倒すか決める。
    """
    observed = _local_datetime(last_success)
    if observed is None:
        return None
    return observed >= _latest_close(planned_at.astimezone(JST))


def catches_up_a_missed_close(planned_at: datetime) -> bool:
    """この時刻の観測が、前の営業日のぶんの拾い直しに当たるか（記録の文言を選ぶため）。"""
    local = planned_at.astimezone(JST)
    return _latest_close(local).date() != local.date()


def _latest_close(local: datetime) -> datetime:
    """``local``（JST）の時点で、観測されているべきいちばん新しい大引け後の時刻。

    営業日の17時以降なら、その日の17時。それより前（と土日）は、直前の営業日の17時。
    祝日は見ない——通常日の判定がもともと曜日だけで決めているのに合わせる。
    """
    day = local.date()
    if local.weekday() >= 5 or local.hour < NORMAL_DAY_HOUR:
        day -= timedelta(days=1)
        while day.weekday() >= 5:
            day -= timedelta(days=1)
    return datetime(day.year, day.month, day.day, NORMAL_DAY_HOUR, tzinfo=JST)


def _local_datetime(value: str) -> Optional[datetime]:
    """Return a checkpoint timestamp in Japan time, or None when it names no moment."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(JST)


def next_announcement_date(schedule: str, on_or_after: date) -> Optional[str]:
    """Return the first announced date that has not passed, or None.

    ``schedule`` is the checkpoint field written by the calendar source, for
    example ``2026-08-13=...;2026-11-13=... | 2027-02-中旬=...``. Rows whose day
    was never published carry a month part instead (``2027-02-中旬``) and fail
    the ISO parse, so they never open a window. Splitting on the separator would
    add nothing and would drop every later row if a label ever contained a pipe.
    """
    upcoming = []
    for entry in schedule.replace("|", ";").split(";"):
        candidate = entry.split("=", 1)[0].strip()
        if not candidate:
            continue
        try:
            parsed = date.fromisoformat(candidate)
        except ValueError:
            continue
        if parsed >= on_or_after:
            upcoming.append(parsed)
    return min(upcoming).isoformat() if upcoming else None


def observed_event_dates(
    rows: List[Dict[str, str]],
    schedules: Dict[str, str],
    on_or_after: date,
) -> Dict[str, str]:
    """Map each target to the announcement date its schedule source published."""
    resolved = {}
    for row in rows:
        source = row.get("schedule_source_target_id", "")
        if not source:
            continue
        announced = next_announcement_date(schedules.get(source, ""), on_or_after)
        if announced:
            resolved[row["monitor_target_id"]] = announced
    return resolved


def find_target(rows: List[Dict[str, str]], monitor_target_id: str) -> Dict[str, str]:
    matches = [row for row in rows if row.get("monitor_target_id") == monitor_target_id]
    if len(matches) != 1:
        raise RegistryError("monitor target must exist exactly once in registry")
    return dict(matches[0])
