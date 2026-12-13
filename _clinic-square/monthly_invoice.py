"""Staff-operated monthly Square invoices for a single clinic workstation."""
import argparse
import getpass
import json
import os
import sqlite3
import sys
import uuid
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

JST = timezone(timedelta(hours=9))
START = date(2027, 1, 1)
PRICES = {"2.5": 11800, "5": 18900, "7.5": 28100, "10": 37400}
SQUARE_HOSTS = {"sandbox": "connect.squareupsandbox.com", "production": "connect.squareup.com"}


class ClinicError(Exception):
    pass


class Square:
    def __init__(self, mode, token, location):
        self.host = SQUARE_HOSTS[mode]
        self.token = token
        self.location = location

    def api(self, path, body=None):
        request = Request(
            f"https://{self.host}/v2/{path}",
            data=json.dumps(body, ensure_ascii=False).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {self.token}", "Square-Version": "2026-11-18",
                     "Content-Type": "application/json"},
        )
        try:
            with urlopen(request, timeout=20) as response:
                return json.load(response)
        except HTTPError as error:
            raise ClinicError(f"Squareが要求を受け付けませんでした（HTTP {error.code}）。") from None
        except (URLError, TimeoutError, ValueError):
            raise ClinicError("Squareと通信できませんでした。患者IDと用量を変えずに再実行してください。") from None

    def create_order(self, row):
        return self.api("orders", {
            "idempotency_key": f"{row['request_id']}-o",
            "order": {
                "location_id": self.location,
                "reference_id": row["request_id"],
                "line_items": [{
                    "name": f"マンジャロ {row['dose']}mg 4本（4週間分）",
                    "quantity": "1",
                    "base_price_money": {"amount": row["price"], "currency": "JPY"},
                }],
            },
        })["order"]["id"]

    def create_invoice(self, row, order_id):
        return self.api("invoices", {
            "idempotency_key": f"{row['request_id']}-i",
            "invoice": {
                "location_id": self.location,
                "order_id": order_id,
                "invoice_number": row["request_id"],
                "primary_recipient": {"customer_id": row["customer"]},
                "delivery_method": "SHARE_MANUALLY",
                "payment_requests": [{"request_type": "BALANCE", "due_date": row["due"]}],
                "accepted_payment_methods": {"card": True},
            },
        })["invoice"]

    def invoice(self, invoice_id):
        return self.api(f"invoices/{quote(invoice_id, safe='')}")["invoice"]

    def order(self, order_id):
        return self.api(f"orders/{quote(order_id, safe='')}")["order"]

    def publish(self, row, invoice):
        return self.api(f"invoices/{quote(invoice['id'], safe='')}/publish", {
            "version": invoice["version"], "idempotency_key": f"{row['request_id']}-p",
        })["invoice"]


def open_database(path):
    connection = sqlite3.connect(path, timeout=45, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("""
        CREATE TABLE IF NOT EXISTS monthly_invoice (
            patient TEXT NOT NULL, month TEXT NOT NULL, customer TEXT NOT NULL,
            dose TEXT NOT NULL, price INTEGER NOT NULL, due TEXT NOT NULL,
            request_id TEXT NOT NULL, location TEXT NOT NULL,
            order_id TEXT, invoice_id TEXT,
            PRIMARY KEY (patient, month)
        )
    """)
    return connection


def reserve(connection, patient, customer, dose, today, location):
    month = today.strftime("%Y-%m")
    due = today.replace(day=monthrange(today.year, today.month)[1]).isoformat()
    connection.execute("BEGIN IMMEDIATE")
    try:
        row = connection.execute(
            "SELECT * FROM monthly_invoice WHERE patient = ? ORDER BY month DESC LIMIT 1",
            (patient,),
        ).fetchone()
        if row and row["location"] != location:
            raise ClinicError("登録時と現在のSquare店舗IDが異なります。")
        if row and row["month"] == month:
            if (row["customer"], row["dose"]) != (customer, dose):
                raise ClinicError("この患者の当月の決済枠は確保済みです。別用量・別顧客への発行はできません。")
            return row, None
        if row and row["month"] > month:
            raise ClinicError("端末の日付と登録済みの請求月を確認してください。")
        if row:
            # The previous invoice must be reconciled before a new reservation.
            return None, row
        row = insert_reservation(connection, patient, customer, dose, month, due, location)
        return row, None
    finally:
        connection.commit()


def insert_reservation(connection, patient, customer, dose, month, due, location):
    return connection.execute("""
        INSERT INTO monthly_invoice (patient, month, customer, dose, price, due, request_id, location)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (patient, month) DO NOTHING
        RETURNING *
    """, (patient, month, customer, dose, PRICES[dose], due, uuid.uuid4().hex, location)).fetchone()


def issue(connection, square, patient, customer, dose, today):
    patient = patient.strip().upper()
    customer = customer.strip()
    if not patient or not customer:
        raise ClinicError("院内患者IDとSquare顧客IDを入力してください。")
    month = today.strftime("%Y-%m")
    row, previous = reserve(connection, patient, customer, dose, today, square.location)
    if previous:
        if not previous["invoice_id"]:
            raise ClinicError(f"前月以前の処理が未確定です。Squareで参照番号 {previous['request_id']} を照合してください。")
        invoice = square.invoice(previous["invoice_id"])
        status = invoice["status"]
        requests = invoice.get("payment_requests", [])
        if status == "PAID":
            closed_at = square.order(previous["order_id"]).get("closed_at")
            if not closed_at or datetime.fromisoformat(closed_at).astimezone(JST).strftime("%Y-%m") >= month:
                raise ClinicError("前回の決済が当月に完了したか、完了日を確認できません。当月の追加発行を停止しました。")
        elif status != "CANCELED" or not requests or any(
            request.get("total_completed_amount_money", {}).get("amount", 0) > 0
            for request in requests
        ):
            raise ClinicError("前回の請求が未決済または要確認です。Squareで前回の請求状態を確認してください。")
        due = today.replace(day=monthrange(today.year, today.month)[1]).isoformat()
        row = insert_reservation(connection, patient, customer, dose, month, due, square.location)
        if row is None:
            raise ClinicError("当月の決済枠は確保済みです。同じ処方内容で再実行すると既存の請求を確認できます。")

    # Serialize the API sequence on this workstation. The reservation is already durable.
    connection.execute("BEGIN IMMEDIATE")
    try:
        row = connection.execute("SELECT * FROM monthly_invoice WHERE request_id = ?", (row["request_id"],)).fetchone()
        order_id = row["order_id"]
        if not order_id:
            order_id = square.create_order(row)
            connection.execute("UPDATE monthly_invoice SET order_id = ? WHERE request_id = ?",
                               (order_id, row["request_id"]))
        if row["invoice_id"]:
            invoice = square.invoice(row["invoice_id"])
        else:
            invoice = square.create_invoice(row, order_id)
            connection.execute("UPDATE monthly_invoice SET invoice_id = ? WHERE request_id = ?",
                               (invoice["id"], row["request_id"]))
        if invoice["status"] == "DRAFT":
            invoice = square.publish(row, invoice)
        if invoice["status"] == "UNPAID":
            url = invoice.get("public_url", "")
            if urlsplit(url).scheme == "https" and urlsplit(url).hostname:
                return url
        raise ClinicError(f"新規発行は行いません。Square請求の状態は {invoice['status']} です。")
    finally:
        connection.commit()


def main():
    parser = argparse.ArgumentParser(description="マンジャロ4本分のSquare請求を月1回だけ発行します。")
    parser.add_argument("--production", action="store_true", help="Square本番環境を使用")
    args = parser.parse_args()
    mode = "production" if args.production else "sandbox"
    today = datetime.now(JST).date()
    if args.production and today < START:
        parser.error("本番での発行は2027年1月1日（日本時間）以降です。")
    os.umask(0o077)
    state = Path.home() / ".clinic-square-monthly"
    state.mkdir(mode=0o700, exist_ok=True)
    try:
        token = getpass.getpass("Squareアクセストークン（画面には表示されません）: ").strip()
        location = input("Square店舗ID: ").strip()
        patient = input("院内患者ID: ").strip()
        customer = input("Square顧客ID: ").strip()
        dose = input("診察で確定した用量（2.5 / 5 / 7.5 / 10 mg）: ").strip()
        if not token or not location or dose not in PRICES:
            raise ClinicError("アクセストークン・店舗ID・用量を確認してください。")
        print(f"{mode} | {today:%Y-%m} | {dose}mg × 4本 | ¥{PRICES[dose]:,}")
        if input("この内容で進めますか？ [y/N] ").strip().lower() != "y":
            return 0
        with open_database(state / f"{mode}.sqlite3") as connection:
            url = issue(connection, Square(mode, token, location), patient, customer, dose, today)
        print("患者本人へ個別に案内するSquare決済URL")
        print(url)
        return 0
    except (ClinicError, sqlite3.Error) as error:
        print(error, file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
