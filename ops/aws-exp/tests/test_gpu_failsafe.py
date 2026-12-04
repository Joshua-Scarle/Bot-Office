"""Review fix (Dec 3 2026): the GPU quota fail-safe covers every GPU family and a config without gpu_spot_vcpus."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from aws_exp import cli  # noqa: E402


class FakeCtx:
    def __init__(self, **cfg):
        self.cfg = {"types": {"gpu": ["g5.xlarge"]}, **cfg}


@pytest.mark.parametrize("t", ["gpu", "g5.xlarge", "gr6.4xlarge", "p4d.24xlarge", "vt1.3xlarge", "dl1.24xlarge"])
def test_is_gpu(t):
    assert cli.is_gpu(t)


@pytest.mark.parametrize("t", ["t3.micro", "c7a.8xlarge", "m7i.large", "cpu", "tiny"])
def test_is_not_gpu(t):
    assert not cli.is_gpu(t)


@pytest.mark.parametrize("cfg", [{}, {"gpu_spot_vcpus": 0}])
@pytest.mark.parametrize("t", ["gpu", "gr6.4xlarge", "g5.xlarge"])
def test_gpu_refused_when_quota_missing_or_zero(cfg, t):
    with pytest.raises(cli.ExpError):
        cli.check_gpu_quota(FakeCtx(**cfg), t)


def test_gpu_allowed_with_positive_quota_and_cpu_never_checked():
    cli.check_gpu_quota(FakeCtx(gpu_spot_vcpus=8), "gpu")
    cli.check_gpu_quota(FakeCtx(), "t3.micro")
