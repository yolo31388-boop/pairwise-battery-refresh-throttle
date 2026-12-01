import pytest
import mobile.refreshthr as mod

CASES = [
    ("rfr_inflight_merge", (1,)),
    ("rfr_monotonic_base", (1,)),
    ("rfr_seq_discard", (1,)),
    ("rfr_skeleton_reset", (1,)),
    ("rfr_user_switch", (1,)),
    ("rfr_visibility_sched", (1,)),
    ("load_refreshthr", (1,)),
    ("build_refreshthr", (1,)),
    ("render_refreshthr", (1,)),
    ("validate_refreshthr", (1,)),
    ("metrics_refreshthr", (1,)),
    ("audit_refreshthr", (1,)),
    ("fallback_refreshthr", (1,)),
    ("determinism_refreshthr", (1,)),
    ("replay_refreshthr", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
