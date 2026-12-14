"""The voucher admin as an importable app for real worker processes: the database
and the shared staging directory come from the environment."""

import os

from examples.admin_vouchers_import import build_voucher_import_app

app = build_voucher_import_app(
    os.environ["VOUCHERS_DB_URL"],
    secret="x" * 40,
    stage_dir=os.environ["VOUCHERS_STAGE_DIR"],
    allowed_hosts=("127.0.0.1",),
)
