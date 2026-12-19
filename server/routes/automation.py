"""HTTP handlers for pipeline automation and per-stage auto-start settings."""

from __future__ import annotations

from http import HTTPStatus
from typing import Any

from server.services.automation_service import (
    check_and_auto_start_handoffs,
    get_automation_snapshot,
    normalize_auto_start_stage,
    set_automation_enabled,
    set_stage_auto_start,
    set_stage_remediation_passes,
    set_waive_perf_checks,
)
from server.state import REVIEW_REMEDIATION_PASS_STAGES, _coerce_remediation_passes


def handle_get(handler: Any, path: str) -> bool:
    if path != "/api/automation":
        return False
    handler.send_json(get_automation_snapshot())
    return True


def handle_post(handler: Any, path: str, body: dict[str, Any]) -> bool:
    if path != "/api/automation":
        return False
    if "waive_perf_checks" in body and not body.get("stage") and not isinstance(body.get("stages"), dict) and not isinstance(body.get("remediation_passes"), dict) and "enabled" not in body:
        waive_val = handler._coerce_strict_bool(body.get("waive_perf_checks"))
        if waive_val is None:
            handler.send_json(
                {"error": f"Invalid boolean for waive_perf_checks: {body.get('waive_perf_checks')!r}"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return True
        status_code, resp = set_waive_perf_checks(waive_val)
        handler.send_json(resp, status=status_code)
        return True
    if body.get("stage"):
        stage_raw = str(body["stage"])
        handled = False
        if "remediation_passes" in body:
            status_code, resp = set_stage_remediation_passes(stage_raw, body.get("remediation_passes"))
            if status_code != HTTPStatus.OK:
                handler.send_json(resp, status=status_code)
                return True
            handled = True
        if "enabled" in body or not handled:
            en_val = handler._coerce_strict_bool(body.get("enabled"))
            if en_val is None:
                handler.send_json({"error": f"Invalid boolean for enabled: {body.get('enabled')!r}"}, status=HTTPStatus.BAD_REQUEST)
                return True
            status_code, resp = set_stage_auto_start(handler.config, stage_raw, en_val)
            handler.send_json(resp, status=status_code)
            return True
        handler.send_json(get_automation_snapshot())
        return True

    if isinstance(body.get("stages"), dict) or isinstance(body.get("remediation_passes"), dict):
        parsed_stages: list[tuple[str, bool]] = []
        parsed_passes: list[tuple[str, Any]] = []
        if isinstance(body.get("stages"), dict):
            for raw_st, val in body["stages"].items():
                norm = normalize_auto_start_stage(str(raw_st))
                if not norm:
                    handler.send_json({"error": f"Unsupported auto-start stage '{raw_st}'."}, status=HTTPStatus.BAD_REQUEST)
                    return True
                en_val = handler._coerce_strict_bool(val)
                if en_val is None:
                    handler.send_json({"error": f"Invalid boolean for stage '{raw_st}': {val!r}"}, status=HTTPStatus.BAD_REQUEST)
                    return True
                parsed_stages.append((norm, en_val))
        if isinstance(body.get("remediation_passes"), dict):
            for raw_st, val in body["remediation_passes"].items():
                norm = normalize_auto_start_stage(str(raw_st))
                if norm not in REVIEW_REMEDIATION_PASS_STAGES:
                    handler.send_json({"error": f"Unsupported remediation pass stage '{raw_st}'."}, status=HTTPStatus.BAD_REQUEST)
                    return True
                if _coerce_remediation_passes(val) is None:
                    handler.send_json({"error": f"Invalid remediation_passes '{val}'."}, status=HTTPStatus.BAD_REQUEST)
                    return True
                parsed_passes.append((norm, val))
        any_enabled = False
        for norm, en_val in parsed_stages:
            status_code, resp = set_stage_auto_start(handler.config, norm, en_val, trigger_handoffs=False)
            if status_code != HTTPStatus.OK:
                handler.send_json(resp, status=status_code)
                return True
            if en_val and norm != "PRODUCT-MANAGER":
                any_enabled = True
        for norm, val in parsed_passes:
            status_code, resp = set_stage_remediation_passes(norm, val)
            if status_code != HTTPStatus.OK:
                handler.send_json(resp, status=status_code)
                return True
        if any_enabled:
            check_and_auto_start_handoffs(handler.config)
        handler.send_json(get_automation_snapshot())
        return True

    en_val = handler._coerce_strict_bool(body.get("enabled"))
    if en_val is None:
        handler.send_json({"error": f"Invalid boolean for enabled: {body.get('enabled')!r}"}, status=HTTPStatus.BAD_REQUEST)
        return True
    snap = set_automation_enabled(handler.config, en_val)
    handler.send_json(snap)
    return True
