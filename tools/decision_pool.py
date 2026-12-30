"""Isolate failed offline assessments without turning them into approvals."""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

_spec = spec_from_file_location("repair_pool", Path(__file__).with_name("repair_pool.py"))
_pool = module_from_spec(_spec)
_spec.loader.exec_module(_pool)


def run(items, check, workers=2):
    """Run independent checks in input order; exceptions never leak payloads.

    Only for trusted bounded checks. This handles reported timeouts; it does
    not preempt blocked Python threads. Input errors fail the entire request.
    """
    if not callable(check):
        raise ValueError("expected a check")

    def isolated(item):
        case = item["case"]
        try:
            result = check(item)
            if (type(result) is dict and result.get("case") == case
                    and result.get("production_authorized") is False
                    and result.get("status") in ("ok", "hold")):
                return result
            error = "invalid_result"
        except TimeoutError:
            error = "timeout"
        except Exception:
            error = "check_failed"
        return dict(case=case, status="hold", production_authorized=False, error=error)

    return _pool.run_batch(items, isolated, workers)
