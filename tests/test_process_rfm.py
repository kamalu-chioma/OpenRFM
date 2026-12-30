import os
import tempfile
import unittest
from datetime import datetime, timedelta

import pandas as pd

from app import app


class ProcessRFMIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        app.config["TESTING"] = True
        self.client = app.test_client()

    def _post_process_request(self, file_path: str, cluster_size="auto"):
        response = self.client.post(
            "/process_rfm",
            json={"file_path": file_path, "cluster_size": cluster_size},
        )
        return response

    def test_csv_with_varied_headers_and_extra_columns(self):
        base_date = datetime(2023, 1, 1)
        rows = []
        for idx in range(1, 6):
            for order in range(2):
                rows.append(
                    {
                        "client_identifier": f"CUST-{idx:03d}",
                        "sale_date": base_date + timedelta(days=idx * 10 + order),
                        "gross_amount": f"$ {110 + idx * 15 + order}",
                        "engagement_score": 70 + idx,
                        "channel": "email" if order % 2 == 0 else "social",
                    }
                )
        df = pd.DataFrame(rows)

        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = os.path.join(tmpdir, "orders.csv")
            df.to_csv(file_path, index=False)

            response = self._post_process_request(file_path, cluster_size=3)

        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        payload = response.get_json()
        self.assertIn("data", payload)
        self.assertEqual(len(payload["data"]), len({row["client_identifier"] for row in rows}))
        self.assertIn("schema_mapping", payload)
        self.assertEqual(payload["schema_mapping"].get("client_identifier"), "CustomerID")
        self.assertEqual(payload["schema_mapping"].get("sale_date"), "TransactionDate")
        self.assertEqual(payload["schema_mapping"].get("gross_amount"), "TransactionAmount")
        self.assertIn("messages", payload)

    def test_xlsx_with_mixed_column_order(self):
        base_date = datetime(2023, 6, 1)
        rows = []
        for idx in range(1, 7):
            for order in range(2):
                rows.append(
                    {
                        "region": "EU" if idx % 2 == 0 else "US",
                        "purchase_timestamp": (base_date + timedelta(days=idx * 5 + order)).strftime("%Y/%m/%d"),
                        "member_code": f"MBR-{idx:02d}",
                        "net_spend": 180 + idx * 20 + order * 5,
                        "coupon_used": order % 2 == 0,
                    }
                )
        df = pd.DataFrame(rows)[["member_code", "purchase_timestamp", "net_spend", "region", "coupon_used"]]

        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = os.path.join(tmpdir, "transactions.xlsx")
            df.to_excel(file_path, index=False)

            response = self._post_process_request(file_path, cluster_size="auto")

        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        payload = response.get_json()
        self.assertEqual(payload["schema_mapping"].get("member_code"), "CustomerID")
        self.assertEqual(payload["schema_mapping"].get("purchase_timestamp"), "TransactionDate")
        self.assertEqual(payload["schema_mapping"].get("net_spend"), "TransactionAmount")
        self.assertGreater(len(payload["data"]), 0)

    def test_schema_inference_failure_returns_actionable_message(self):
        base_date = datetime(2023, 3, 1)
        rows = []
        for idx in range(1, 5):
            rows.append(
                {
                    "customer_code": f"CC-{idx:02d}",
                    "transaction_dt": base_date + timedelta(days=idx * 4),
                    "units_sold": 3 * idx,
                }
            )
        df = pd.DataFrame(rows)

        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = os.path.join(tmpdir, "missing_amount.csv")
            df.to_csv(file_path, index=False)

            response = self._post_process_request(file_path, cluster_size=2)

        self.assertEqual(response.status_code, 400)
        payload = response.get_json()
        self.assertIn("error", payload)
        self.assertIn("TransactionAmount", payload["error"])
        self.assertIn("details", payload)
        suggestions = payload["details"].get("suggestions", {})
        self.assertIn("TransactionAmount", suggestions)
        self.assertIsNotNone(suggestions["TransactionAmount"])
        self.assertIn("best_column", suggestions["TransactionAmount"])

    def _write_test_file(self, directory, extension, rows):
        path = os.path.join(directory, f"transactions.{extension}")
        frame = pd.DataFrame(rows)
        if extension == "csv":
            frame.to_csv(path, index=False)
        else:
            frame.to_excel(path, index=False)
        return path

    def _assert_field_error(self, response, field):
        self.assertEqual(response.status_code, 400, response.get_data(as_text=True))
        payload = response.get_json()
        self.assertIn("error", payload)
        message = "".join(payload["error"].lower().split())
        self.assertIn(field.lower(), message)
        return message

    def test_invalid_dates_return_actionable_errors_for_csv_and_xlsx(self):
        for extension in ("csv", "xlsx"):
            for dates in (
                ("2024-01-02", "not-a-date", "2024-01-04"),
                ("not-a-date", "31/99/2024", "invalid"),
                (1, 2, 3),
            ):
                with self.subTest(extension=extension, dates=dates):
                    rows = [
                        {
                            "CustomerID": f"CUST-{index}",
                            "TransactionDate": date,
                            "TransactionAmount": 10 + index,
                        }
                        for index, date in enumerate(dates, start=1)
                    ]
                    with tempfile.TemporaryDirectory() as tmpdir:
                        path = self._write_test_file(tmpdir, extension, rows)
                        response = self._post_process_request(path, cluster_size=2)
                    message = self._assert_field_error(response, "TransactionDate")
                    self.assertIn("yyyy-mm-dd", message)

    def test_missing_required_columns_return_field_guidance(self):
        fields = ("CustomerID", "TransactionDate", "TransactionAmount")
        rows = [
            {
                "CustomerID": f"CUST-{index}",
                "TransactionDate": f"2024-01-0{index}",
                "TransactionAmount": 10 + index,
            }
            for index in range(1, 4)
        ]
        for extension in ("csv", "xlsx"):
            for field in fields:
                with self.subTest(extension=extension, field=field):
                    incomplete = [
                        {key: value for key, value in row.items() if key != field}
                        for row in rows
                    ]
                    with tempfile.TemporaryDirectory() as tmpdir:
                        path = self._write_test_file(tmpdir, extension, incomplete)
                        response = self._post_process_request(path, cluster_size=2)
                    self._assert_field_error(response, field)


if __name__ == "__main__":
    unittest.main()
