"""Paynow Express checkout regression tests with signed provider fixtures."""
import unittest
from unittest.mock import patch

from app import create_app
from models import MenuItem, PaynowPayment, Student, db
from payments import message_hash


class ExpressTest(unittest.TestCase):
    def setUp(self):
        app = create_app("testing")
        app.config.update(PAYNOW_INTEGRATION_ID="1", PAYNOW_INTEGRATION_KEY="fixture",
                          PAYNOW_MERCHANT_EMAIL="merchant@example.org", PAYNOW_PUBLIC_URL="https://example.org")
        context = app.app_context()
        context.push()
        self.addCleanup(context.pop)
        user = Student(student_id="test", email="user@example.org", password_hash="unused", is_verified=True)
        db.session.add(user)
        db.session.commit()
        self.client = app.test_client()
        with self.client.session_transaction() as s:
            s["_user_id"] = str(user.id)
            s["cart"] = {str(MenuItem.query.filter_by(is_available=True).first().id): 1}
        self.client.get("/checkout")
        with self.client.session_transaction() as s:
            self.token = s["checkout_csrf"]

    def checkout(self, option):
        return self.client.post("/checkout", data={"payment_option": option, "checkout_csrf": self.token})

    @staticmethod
    def signed(**data):
        fields = list(data.items())
        return fields + [("hash", message_hash(fields))]

    @patch("payments.exchange")
    def test_express(self, exchange):
        self.checkout("0770000000")
        exchange.assert_not_called()
        exchange.return_value = self.signed(status="Ok", pollurl="https://www.paynow.co.zw/poll")
        result = self.checkout("0771111111")
        url, fields = exchange.call_args.args
        self.assertTrue(url.endswith("/remotetransaction"))
        self.assertEqual(dict(fields)["method"], "ecocash")
        self.assertTrue(exchange.call_args.kwargs["signed"])
        self.client.get(result.location)
        with self.client.session_transaction() as s:
            data = {"csrf_token": s["paynow_status_csrf"]}
        payment = PaynowPayment.query.one()
        self.assertIsNone(payment.order.ticket_code)
        exchange.return_value = self.signed(status="Paid", reference=payment.reference,
                                            paynowreference="test", amount=str(payment.order.total_amount))
        response = self.client.post(result.location, data=data, follow_redirects=True)
        self.assertIn(b"Your meal ticket", response.data)
        code = payment.order.ticket_code
        self.assertTrue(code)
        self.client.post(result.location, data=data)
        self.assertEqual(payment.order.ticket_code, code)

    @patch("payments.exchange")
    def test_switch(self, exchange):
        exchange.return_value = self.signed(status="Ok", pollurl="https://www.paynow.co.zw/poll",
                                            browserurl="https://www.paynow.co.zw/pay")
        self.checkout("hosted")
        payment = PaynowPayment.query.one()
        url = "/payments/paynow/" + payment.reference
        self.client.get(url)
        with self.client.session_transaction() as s:
            data = {"csrf_token": s["paynow_status_csrf"], "action": "switch"}
        exchange.return_value = self.signed(status="Created", reference=payment.reference,
                                            paynowreference="test", amount=str(payment.order.total_amount))
        response = self.client.post(url, data=data, follow_redirects=True)
        self.assertIn(b"0771111111", response.data)
        self.assertIsNone(payment.open_student_id)
        self.assertIsNone(payment.order.ticket_code)
