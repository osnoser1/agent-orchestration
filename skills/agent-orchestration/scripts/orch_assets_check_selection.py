"""Validation for historical selection preferences."""


def selection_preference_fields(core, assets):
    calibration = core._sibling_module("orch_calibration")
    return (
        *calibration.calibration_preference_fields(core, assets),
        ("dispatch.verify", core._preference(assets, "dispatch.verify"), core._DISPATCH_VERIFY.__contains__, "check or off"),
        ("context.refresh_tokens", core._preference(assets, "context.refresh_tokens"),
         lambda v: v == "auto" or core._POSITIVE_INT(v), "positive integer, auto, or null"),
        ("context.refresh_percent", core._preference(assets, "context.refresh_percent"), core._CONTEXT_PERCENT, "integer from 1 to 100 or null"),
        ("select.measured_cost.enabled", core._preference(assets, "select.measured_cost.enabled"), core._BOOL, "boolean"),
        ("select.measured_cost.min_items", core._preference(assets, "select.measured_cost.min_items"), core._POSITIVE_INT, "positive integer"),
        ("select.measured_cost.window_days", core._preference(assets, "select.measured_cost.window_days"), core._POSITIVE_INT, "positive integer"),
    )
