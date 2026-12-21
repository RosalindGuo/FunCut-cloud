"""Read-only, offline WeChat Pay configuration and X509 serial inspection.

This command never contacts WeChat, creates orders, or prints secrets/paths.
"""
import argparse
import json
from pathlib import Path
import sys

from cryptography import x509

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main(argv=None):
    parser = argparse.ArgumentParser(description="离线检查微信支付配置，不联网、不下单、不输出密钥。")
    parser.add_argument("--certificate", metavar="FILE", help="只读提取商户 apiclient_cert.pem 的证书序列号")
    args = parser.parse_args(argv)
    if args.certificate:
        try:
            certificate = x509.load_pem_x509_certificate(Path(args.certificate).read_bytes())
        except OSError:
            print(json.dumps({"ready": False, "error": "无法读取证书文件，请确认所选文件存在且可读取。"}, ensure_ascii=False))
            return 2
        except ValueError:
            print(json.dumps({"ready": False, "error": "请选择商户 X509 证书 apiclient_cert.pem；私钥文件和微信支付公钥文件都不是商户证书。"}, ensure_ascii=False))
            return 2
        print(json.dumps({"ready": True, "merchant_serial_no": format(certificate.serial_number,"X")}, ensure_ascii=False))
        return 0

    from app.config import settings
    from app.wechatpay import WeChatPayClient, WeChatPayError

    config = settings.wechatpay
    result = {"enabled": bool(config.enabled), "ready": False,
              "appid": config.appid, "mchid": config.mchid,
              "merchant_serial_no": config.merchant_serial_no,
              "wechatpay_public_key_id": config.wechatpay_public_key_id}
    try:
        client = WeChatPayClient(config, allow_disabled=True)
        result.update(ready=True, merchant_serial_no=client.serial_no)
    except WeChatPayError:
        # All details (including missing file paths) stay local and unprinted.
        pass
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ready"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
