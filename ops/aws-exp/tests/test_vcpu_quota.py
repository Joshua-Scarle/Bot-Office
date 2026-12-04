"""Spot vCPU quota (EL/HoD addendum, Dec 3 2026, bo-runs/aws-exp-fix/addendum-vcpu.md): the account's 32 standard
Spot vCPUs are shared by MPG and MS. A launch counts running jobs' vCPUs against standard_spot_vcpus and waits for
a free slot or steps down (--step-down) instead of failing with MaxSpotInstanceCountExceeded, and never tells
anyone to ask AWS for a quota raise (only the owner can). AWS is faked (conftest.FakeAws)."""
import json
import time

import pytest
from aws_exp import alerts, cli


def launched_types(fake):
    return [c[c.index("--instance-type") + 1] for c in fake.ran("ec2", "run-instances")]


def no_quota_raise_advice(text):
    t = text.lower()
    return "request an increase" not in t and "service quotas console" not in t


@pytest.mark.parametrize("itype,n", [("c7a.4xlarge", 16), ("c7a.8xlarge", 32), ("c6a.xlarge", 4),
                                     ("t3.micro", 2), ("m7a.large", 2), ("g4dn.xlarge", 4),
                                     ("c7a.metal-48xl", None), ("", None)])
def test_type_vcpus_from_size(itype, n):
    assert cli.type_vcpus({}, itype) == n


def test_config_vcpus_override_and_default_quota():
    assert cli.type_vcpus({"vcpus": {"c7a.metal-48xl": 192}}, "c7a.metal-48xl") == 192
    assert cli.quota_vcpus({}, False) == 32  # standard_spot_vcpus default
    assert cli.quota_vcpus({"standard_spot_vcpus": 64}, False) == 64
    assert cli.quota_vcpus({}, True) is None and cli.quota_vcpus({"gpu_spot_vcpus": 0}, True) == 0


def test_used_vcpus_by_region_and_family():
    rows = [{"job": "a", "region": "us-east-1", "type": "c7a.4xlarge"},
            {"job": "b", "region": "us-west-2", "type": "c7a.4xlarge"},
            {"job": "c", "region": "us-east-1", "type": "g4dn.xlarge"},   # GPU quota, not standard
            {"job": "d", "region": "", "type": "c6a.xlarge"},             # lagging: counts everywhere
            {"job": "e", "region": "us-east-1", "type": "x9.weird"}]      # unknown size: the whole quota
    cfg = {"standard_spot_vcpus": 32}
    assert cli.used_vcpus(cfg, rows[:4], "us-east-1", False) == 16 + 4
    assert cli.used_vcpus(cfg, rows[:4], "us-west-2", False) == 16 + 4
    assert cli.used_vcpus(cfg, rows[:4], "us-east-1", True) == 4
    assert cli.used_vcpus(cfg, rows, "us-east-1", False) == 16 + 4 + 32


def test_step_down_classes_are_smaller_cpu_classes_biggest_first(fake):
    cfg = cli.Ctx().cfg
    assert cli.step_down_classes(cfg, "cpu-big") == ["cpu", "cpu-small"]
    assert cli.step_down_classes(cfg, "cpu") == ["cpu-small"]
    assert cli.step_down_classes(cfg, "cpu-small") == []  # never tiny (burstable) or a GPU class
    assert cli.step_down_classes(cfg, "c7a.8xlarge") == ["cpu", "cpu-small"]


def test_third_cpu_job_waits_instead_of_hitting_the_quota(fake, run_cli, job_dir):
    """The addendum's case: two 16-vCPU jobs fill the 32 vCPUs; max_running=4 would let a third through."""
    fake.add_instance("exp-mpg")
    fake.add_instance("exp-ms")
    rc, out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "1")
    assert rc == cli.EX_TEMPFAIL, err
    assert "32 + 16 vCPUs > the 32 vCPU standard Spot quota" in err and "Nothing was launched" in err
    assert not fake.ran("ec2", "run-instances")
    assert not [k for k in fake.objects if k.endswith("in.tar.gz")]  # uploaded source removed again
    assert no_quota_raise_advice(out + err) and "only the owner can" in err


def test_second_cpu_job_fits(fake, run_cli, job_dir):
    fake.add_instance("exp-mpg")
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "1")
    assert rc == 0, err
    assert len(fake.ran("ec2", "run-instances")) == 1


def test_wait_then_launch_when_a_slot_frees(fake, run_cli, job_dir, monkeypatch):
    fake.add_instance("exp-mpg")
    fake.add_instance("exp-ms")
    sleeps = []

    def sleep(secs):  # only the slot wait sleeps (the lock is free); the MS job finishes meanwhile
        sleeps.append(secs)
        if len(sleeps) == 2:
            fake.instances.pop()
    monkeypatch.setattr(cli.time, "sleep", sleep)
    rc, out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "1",
                           "--quota-wait-min", "30")
    assert rc == 0, err
    assert sleeps == [cli.QUOTA_POLL_SECS] * 2
    assert out.count("waiting for a free Spot slot") == 1  # repeated only every QUOTA_NOTE_SECS
    assert len(fake.ran("ec2", "run-instances")) == 1
    # the source URL is signed at launch time, after the wait
    assert len(fake.ran("s3", "presign")) == 1


def test_wait_gives_up_with_tempfail_not_an_error(fake, run_cli, job_dir, monkeypatch):
    fake.add_instance("exp-mpg")
    fake.add_instance("exp-ms")
    clock = [1000.0]
    monkeypatch.setattr(cli.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(cli.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + 60))
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--quota-wait-min", "5")
    assert rc == cli.EX_TEMPFAIL and "after 5 min" in err and "--step-down" in err
    assert not fake.ran("ec2", "run-instances")


def test_config_quota_wait_min_is_the_default(fake, run_cli, job_dir, monkeypatch):
    text = fake.config_path.read_text()
    fake.config_path.write_text(text.replace("# quota_wait_min = 60", "quota_wait_min = 2"))
    fake.add_instance("exp-mpg")
    fake.add_instance("exp-ms")
    clock = [0.0]
    monkeypatch.setattr(cli.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(cli.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    monkeypatch.setattr(cli, "QUOTA_POLL_SECS", 30)
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu")
    assert rc == cli.EX_TEMPFAIL and "after 2 min" in err
    assert clock[0] == 120


def test_step_down_launches_a_smaller_class_that_fits(fake, run_cli, job_dir):
    fake.add_instance("exp-mpg")  # 16 of 32 vCPUs in use: cpu-big (32) cannot fit, cpu (16) can
    rc, out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu-big", "--max-hours", "1", "--step-down")
    assert rc == 0, err
    assert "stepping down" in out and "--type cpu instead" in out
    (itype,) = launched_types(fake)
    assert cli.type_vcpus({}, itype) == 16
    (key,) = [k for k in fake.objects if k.endswith("/job.json")]
    meta = json.loads(fake.objects[key])
    assert meta["type_requested"] == "cpu-big" and meta["type_class"] == "cpu" and meta["vcpus"] == 16


def test_step_down_goes_further_when_needed(fake, run_cli, job_dir):
    fake.add_instance("exp-mpg")
    fake.add_instance("exp-ms", itype="c6a.xlarge")  # 20 used: cpu (16) does not fit, cpu-small (4) does
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu-big", "--max-hours", "1",
                            "--step-down")
    assert rc == 0, err
    assert [cli.type_vcpus({}, t) for t in launched_types(fake)] == [4]


def test_without_step_down_the_class_is_never_changed(fake, run_cli, job_dir):
    fake.add_instance("exp-mpg")
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu-big", "--max-hours", "1")
    assert rc == cli.EX_TEMPFAIL and "--step-down" in err
    assert not fake.ran("ec2", "run-instances")


def test_step_down_skipped_for_an_approval_bound_to_a_type(fake, run_cli, job_dir):
    from awsexp_testlib import write_approval
    write_approval("cost-big", {"action": "launch", "max_usd": 20, "max_hours": 4, "type": "cpu-big",
                                "expires": cli.iso(time.time() + 86400)})
    fake.add_instance("exp-mpg")
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu-big", "--max-hours", "1",
                            "--step-down", "--approval", "cost-big")
    assert rc == cli.EX_TEMPFAIL, err
    assert not fake.ran("ec2", "run-instances")
    assert "control/approvals-used/cost-big" not in fake.objects  # never claimed while waiting


def test_a_launch_that_can_never_fit_fails_at_once(fake, run_cli, job_dir, monkeypatch):
    fake.config_path.write_text(fake.config_path.read_text().replace("standard_spot_vcpus = 32",
                                                                     "standard_spot_vcpus = 16"))
    monkeypatch.setattr(cli.time, "sleep", lambda s: pytest.fail("must not wait for a slot that cannot exist"))
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu-big", "--quota-wait-min", "60")
    assert rc == 2 and "can never fit" in err and "add --step-down" in err
    assert no_quota_raise_advice(err)
    assert not fake.ran("ec2", "run-instances")


def test_recent_local_launch_counts_vcpus_while_describe_lags(fake, run_cli, job_dir):
    alerts.record_launch("exp-just-now", "bot", time.time() + 3 * 3600, itype="c7a.8xlarge")  # 32 vCPUs
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu-small", "--max-hours", "1")
    assert rc == cli.EX_TEMPFAIL and "32 + 4 vCPUs" in err
    assert not fake.ran("ec2", "run-instances")


def test_gpu_instances_do_not_use_the_standard_quota(fake, run_cli, job_dir):
    fake.add_instance("exp-gpu", itype="g4dn.xlarge")
    fake.add_instance("exp-mpg")
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "1")
    assert rc == 0, err


def test_aws_quota_error_waits_and_retries(fake, run_cli, job_dir, monkeypatch):
    """Something aws-exp cannot see (an untagged Spot instance) holds vCPUs: AWS refuses with
    MaxSpotInstanceCountExceeded. aws-exp waits and retries instead of failing."""
    fake.fail["ec2 run-instances"] = ("An error occurred (MaxSpotInstanceCountExceeded) when calling the "
                                      "RunInstances operation: Max spot instance count exceeded")
    monkeypatch.setattr(cli.time, "sleep", lambda s: fake.fail.pop("ec2 run-instances", None))
    rc, out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "1",
                           "--quota-wait-min", "10")
    assert rc == 0, err
    assert "Spot vCPU quota full" in err and "waiting for a free Spot slot" in out
    assert no_quota_raise_advice(out + err)
    assert len(fake.ran("ec2", "run-instances")) == 4 + 1  # every cpu candidate refused, then one launch


def test_aws_quota_error_with_no_wait_is_tempfail_and_gives_the_approval_back(fake, run_cli, job_dir):
    from awsexp_testlib import write_approval
    write_approval("cost-q", {"action": "launch", "max_usd": 15, "max_hours": 16,
                              "expires": cli.iso(time.time() + 86400)})
    fake.fail["ec2 run-instances"] = "An error occurred (MaxSpotInstanceCountExceeded) when calling RunInstances"
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "16",
                            "--approval", "cost-q")
    assert rc == cli.EX_TEMPFAIL, err
    assert "control/approvals-used/cost-q" not in fake.objects
    assert not [k for k in fake.objects if k.endswith("in.tar.gz")]


def test_dry_run_shows_vcpus_and_quota(fake, run_cli, job_dir):
    rc, out, _err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--dry-run")
    assert rc == 0
    plan = json.loads(out)
    assert plan["standard_spot_vcpus"] == 32 and {c["vcpus"] for c in plan["candidates"]} == {16}


def test_doctor_and_gpu_messages_never_suggest_a_quota_request(fake):
    import inspect
    src = inspect.getsource(cli)
    assert "request an increase" not in src and "ask Chief Of Staff to request" not in src
    with pytest.raises(cli.ExpError) as e:
        cli.check_gpu_quota(cli.Ctx(), "gpu")
    assert "Only the owner" in str(e.value)
