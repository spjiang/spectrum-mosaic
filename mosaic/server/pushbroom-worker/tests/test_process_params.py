"""处理参数：缺省与改动前的常量一致，任务里的 process 能覆盖。"""

from pb_mosaic.geom.strips import StripParams
from pb_mosaic.mosaic.align import AlignParams
from pb_mosaic.process_params import FIELDS, ProcessParams, bind_process, proc, reset_process


def test_defaults_match_the_old_constants() -> None:
    assert ProcessParams().min_length_m == StripParams().min_length_m == 30
    assert ProcessParams().max_shift_m == AlignParams().max_shift_m == 5
    assert ProcessParams().min_overlap_m2 == 500
    names = {item.key for item in FIELDS}
    assert names == set(ProcessParams.__dataclass_fields__)


def test_job_process_overrides_the_active_value() -> None:
    token = bind_process({"min_length_m": 80})
    try:
        assert proc().min_length_m == 80
        assert proc().strip_params().min_length_m == 80
        assert proc().max_shift_m == 5
    finally:
        reset_process(token)
    assert proc().min_length_m == 30


def test_scheme_name_is_not_a_processing_param() -> None:
    from pb_mosaic.pipeline import JobParams

    params = JobParams.from_dict({"process": {"min_length_m": 80}, "process_scheme": {"id": "1", "name": "低空"}})
    assert params.process == {"min_length_m": 80}
    assert params.ignored == []


def test_out_of_range_is_rejected() -> None:
    from pb_mosaic.pipeline import PipelineError

    try:
        ProcessParams.from_dict({"min_length_m": 0})
    except PipelineError as exc:
        assert "min_length_m" in str(exc)
    else:
        raise AssertionError("应当拒绝")
