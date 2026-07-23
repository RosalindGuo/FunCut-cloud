"""Probe Alibaba Cloud IMS MusicDemix without touching Clipflow's main pipeline.

Required environment variables:
  ALIYUN_ACCESS_KEY_ID
  ALIYUN_ACCESS_KEY_SECRET
  ALIYUN_OSS_BUCKET
  ALIYUN_REGION
"""
import math
import os
import time
import wave
from pathlib import Path

import oss2
from alibabacloud_ice20201109.client import Client as IceClient
from alibabacloud_ice20201109 import models as ice_models
from alibabacloud_tea_openapi import models as openapi_models


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing environment variable: {name}")
    return value


def make_test_wav(path: Path) -> None:
    sample_rate = 16000
    seconds = 3
    amplitude = 9000
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        for n in range(sample_rate * seconds):
            # Two tones are enough to validate job creation/output plumbing.
            tone = (
                math.sin(2 * math.pi * 220 * n / sample_rate)
                + 0.5 * math.sin(2 * math.pi * 440 * n / sample_rate)
            )
            wav.writeframesraw(int(amplitude * tone).to_bytes(2, "little", signed=True))


def main() -> None:
    access_key_id = require_env("ALIYUN_ACCESS_KEY_ID")
    access_key_secret = require_env("ALIYUN_ACCESS_KEY_SECRET")
    bucket_name = require_env("ALIYUN_OSS_BUCKET")
    region = require_env("ALIYUN_REGION")
    endpoint = f"https://oss-{region}.aliyuncs.com"

    root = Path(__file__).resolve().parent.parent
    work = root / "storage" / "aliyun_demix_probe"
    work.mkdir(parents=True, exist_ok=True)
    local_wav = work / "probe_input.wav"
    make_test_wav(local_wav)

    auth = oss2.Auth(access_key_id, access_key_secret)
    bucket = oss2.Bucket(auth, endpoint, bucket_name)
    ts = int(time.time())
    object_key = f"clipflow-probe/demix/input-{ts}.wav"
    bucket.put_object_from_file(object_key, str(local_wav))

    input_oss = f"oss://{bucket_name}/{object_key}"
    output_oss = f"oss://{bucket_name}/clipflow-probe/demix/output-{ts}-{{resultType}}.wav"

    client = IceClient(openapi_models.Config(
        access_key_id=access_key_id,
        access_key_secret=access_key_secret,
        region_id=region,
        endpoint=f"ice.{region}.aliyuncs.com",
    ))
    req = ice_models.SubmitIProductionJobRequest(
        name=f"clipflow-demix-probe-{ts}",
        function_name="MusicDemix",
        input=ice_models.SubmitIProductionJobRequestInput(type="OSS", media=input_oss),
        output=ice_models.SubmitIProductionJobRequestOutput(type="OSS", media=output_oss),
    )
    resp = client.submit_iproduction_job(req)
    body = resp.body
    job_id = body.job_id
    print(f"submitted job_id={job_id}")
    print(f"input={input_oss}")
    print(f"output_pattern={output_oss}")

    for _ in range(60):
        q = client.query_iproduction_job(ice_models.QueryIProductionJobRequest(job_id=job_id))
        status = str(q.body.status or "")
        print(f"status={status}")
        if status in {"Success", "Succeeded", "SUCCEEDED", "Finished", "FINISHED"}:
            print(f"output_urls={q.body.output_urls}")
            print(f"output_files={q.body.output_files}")
            print(f"result={q.body.result}")
            return
        if status.upper() in {"FAILED", "FAIL", "CANCELED"}:
            print(f"failed result={q.body.result}")
            raise RuntimeError(f"MusicDemix failed: {status}")
        time.sleep(5)
    raise RuntimeError("MusicDemix probe timed out")


if __name__ == "__main__":
    main()
