"""Budget kill switch as an AWS Lambda: NOT deployed on the current account.

The runner key (printpilot-exp-runner) has no Lambda, SNS or IAM permissions, so `aws-exp setup` does not
create this; the live kill switch is `aws-exp reap` / `aws-exp killswitch check` from cron (cli.budget_check).
Kept for an account that later grants Lambda: wire a Budgets alarm through SNS to `handler`.

Terminates every running or pending instance tagged TAG_KEY=TAG_VALUE in every region of REGIONS, then writes s3://BUCKET/control/KILLSWITCH so `aws-exp launch`
refuses new jobs until someone runs `aws-exp killswitch reset`. Spot instances cannot be stopped, only
terminated; results already shipped to S3 are kept.
"""
import json
import os
import time

import boto3

ACTIVE = ["pending", "running", "stopping", "stopped"]


def trip(regions, tag_key, bucket, reason, session=None, tag_value="printpilot-exp"):
    """Block launches first (marker), then sweep every region; one failing region does not stop the others."""
    session = session or boto3.session.Session()
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if bucket:
        session.client("s3").put_object(Bucket=bucket, Key="control/KILLSWITCH", ContentType="application/json",
                                        Body=json.dumps({"tripped_at": stamp, "reason": reason}).encode())
    killed, errors = {}, {}
    for region in regions:
        try:
            ec2 = session.client("ec2", region_name=region)
            ids = []
            for page in ec2.get_paginator("describe_instances").paginate(Filters=[
                {"Name": f"tag:{tag_key}", "Values": [tag_value]},
                {"Name": "instance-state-name", "Values": ACTIVE},
            ]):
                for res in page["Reservations"]:
                    ids += [i["InstanceId"] for i in res["Instances"]]
            for i in range(0, len(ids), 500):
                ec2.terminate_instances(InstanceIds=ids[i:i + 500])
            killed[region] = ids
        except Exception as e:  # keep going; report at the end so Lambda retries the whole (idempotent) sweep
            errors[region] = repr(e)
    if bucket:
        session.client("s3").put_object(Bucket=bucket, Key="control/KILLSWITCH", ContentType="application/json",
                                        Body=json.dumps({"tripped_at": stamp, "reason": reason, "killed": killed,
                                                         "errors": errors}).encode())
    if errors:
        raise RuntimeError(f"kill switch sweep failed in {sorted(errors)}: {errors}")
    return killed


def handler(event, context):
    reason = "budget alarm"
    for rec in (event or {}).get("Records", []):
        reason = (rec.get("Sns") or {}).get("Subject") or reason
    regions = [r for r in os.environ.get("REGIONS", "us-east-1").split(",") if r]
    killed = trip(regions, os.environ.get("TAG_KEY", "project"), os.environ.get("BUCKET", ""), reason,
                  tag_value=os.environ.get("TAG_VALUE", "printpilot-exp"))
    print(json.dumps({"killed": killed, "reason": reason}))
    return {"killed": killed}
