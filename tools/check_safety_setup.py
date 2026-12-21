"""Check publishing-safety runtime configuration without making API calls."""

from __future__ import annotations

import argparse
import importlib.util
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import settings
from app.ffmpeg_util import ffmpeg_exe, ffprobe_exe
from app.stages import zhuque_client


def check(label: str, ok: bool, detail: str = "") -> bool:
    state = "OK" if ok else "MISSING"
    suffix = f" - {detail}" if detail else ""
    print(f"[{state}] {label}{suffix}")
    return ok


def executable_works(executable: str, argument: str) -> bool:
    try:
        result = subprocess.run(
            [executable, argument],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--local-only",
        action="store_true",
        help="Only verify local extraction dependencies; skip Zhuque and OSS settings.",
    )
    args = parser.parse_args()

    results = [
        check("ffmpeg", executable_works(ffmpeg_exe(), "-version"), ffmpeg_exe()),
        check("ffprobe", executable_works(ffprobe_exe(), "-version"), ffprobe_exe()),
        check("Python oss2 package", importlib.util.find_spec("oss2") is not None),
    ]

    ffmpeg_path = Path(ffmpeg_exe())
    if settings.ffmpeg_path:
        results.append(check("configured ffmpeg path", ffmpeg_path.is_file(), str(ffmpeg_path)))

    if not args.local_only:
        results.extend(
            [
                check("Zhuque enabled", settings.zhuque.enabled),
                check("Zhuque base URL", bool(settings.zhuque.base_url)),
                check("Zhuque MODEL / TOOL x-api-key", zhuque_client.configured_tool(),
                      "x-system-id=zhangshi; credential values are not displayed"),
                check("Zhuque safety task configuration", zhuque_client.configured(settings.zhuque.safety_task_code)),
                check("OSS access key ID", bool(settings.aliyun_ims.access_key_id)),
                check("OSS access key secret", bool(settings.aliyun_ims.access_key_secret)),
                check("OSS bucket", bool(settings.aliyun_ims.oss_bucket)),
                check("OSS region", bool(settings.aliyun_ims.region), settings.aliyun_ims.region),
            ]
        )

    print()
    if all(results):
        print("Safety audit setup is ready.")
        return 0
    print("Safety audit setup is incomplete. No external API request was made.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
