"""Paynow Express checkout regression tests with signed provider fixtures."""
import unittest
from unittest.mock import patch

from app import create_app, mail
from payment_notices import send_payment_notices
from models import MenuItem, PaynowPayment, Student, db
from payments import message_hash


class ExpressTest(unittest.TestCase):
    def setUp(self):
        app = create_app("testing")
        app.config.update(MAIL_DEFAULT_SENDER="canteen@example.org", PAYNOW_INTEGRATION_ID="1", PAYNOW_INTEGRATION_KEY="fixture",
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

    @patch("payments.exchange")
    def test_current_cart_with_earlier_hosted_payment(self, exchange):
        exchange.return_value = self.signed(status="Ok", pollurl="https://www.paynow.co.zw/poll",
                                            browserurl="https://www.paynow.co.zw/pay")
        self.checkout("hosted")
        old = PaynowPayment.query.one()
        with self.client.session_transaction() as s:
            s["cart"] = {str(old.order.items[0].menu_item_id): 2}
        page = self.client.get("/checkout")
        self.assertIn(b"x2", page.data)
        self.assertIn(b"Review earlier payment", page.data)
        with self.client.session_transaction() as s:
            self.token = s["checkout_csrf"]
        self.checkout("0771111111")
        self.assertEqual(exchange.call_count, 1)
        data = dict(checkout_csrf=self.token, payment_option="0771111111", replace_hosted=old.reference)
        def status(state):
            return self.signed(status=state, reference=old.reference, paynowreference="old",
                               amount=str(old.order.total_amount))
        exchange.return_value = status("Sent")
        self.client.post("/checkout", data=data)
        self.assertEqual(PaynowPayment.query.count(), 1)
        exchange.side_effect = [status("Created"), self.signed(status="Ok", pollurl="https://www.paynow.co.zw/new")]
        self.client.post("/checkout", data=data)
        new = PaynowPayment.query.filter(PaynowPayment.open_student_id.isnot(None)).one()
        self.assertEqual(new.order.items[0].quantity, 2)
        self.assertEqual(new.order.total_amount, 2 * old.order.total_amount)
        self.assertIsNone(old.open_student_id)

    @patch("payments.exchange")
    def test_success_email_once_to_ordering_address(self, exchange):
        exchange.return_value = self.signed(status="Ok", pollurl="https://www.paynow.co.zw/poll")
        result = self.checkout("0771111111")
        payment = PaynowPayment.query.one()
        payment.order.student.email = "new@example.org"
        db.session.commit()
        self.client.get(result.location)
        with self.client.session_transaction() as s:
            data = {"csrf_token": s["paynow_status_csrf"]}
        with mail.record_messages() as outbox:
            self.assertEqual(send_payment_notices(mail), 0)
            exchange.return_value = self.signed(status="Paid", reference=payment.reference,
                paynowreference="receipt123", amount=str(payment.order.total_amount))
            for _ in range(2):
                self.client.post(result.location, data=data)
                send_payment_notices(mail)
            self.assertEqual(len(outbox), 1)
            message = outbox[0]
            self.assertEqual(message.recipients, ["user@example.org"])
            self.assertIn("successful", message.subject)
            self.assertIn(payment.order.order_number, message.body)
            self.assertIn(f"USD {payment.order.total_amount:.2f}", message.body)
            self.assertIn("receipt123", message.body)

    @patch("payments.exchange")
    def test_declined_payment_retries_after_mail_failure(self, exchange):
        exchange.return_value = [("status", "Error")]
        self.checkout("0774444444")
        payment = PaynowPayment.query.one()
        with patch.object(mail, "send", side_effect=OSError("SMTP unavailable")):
            self.assertEqual(send_payment_notices(mail), 0)
        self.assertIsNone(payment.notice.sent_at)
        self.assertEqual(payment.state, "failed")
        with mail.record_messages() as outbox:
            self.assertEqual(send_payment_notices(mail), 0)
            payment.notice.attempted_at = None
            db.session.commit()
            self.assertEqual(send_payment_notices(mail), 1)
            self.assertIn("failed", outbox[0].subject)
            self.assertEqual(outbox[0].recipients, ["user@example.org"])

    @patch("payments.exchange")
    def test_visitor_cancelled_callback(self, exchange):
        Student.query.filter_by(student_id="test").one().role = "visitor"
        db.session.commit()
        exchange.return_value = self.signed(status="Ok", pollurl="https://www.paynow.co.zw/poll")
        self.checkout("0773333333")
        payment = PaynowPayment.query.one()
        exchange.return_value = self.signed(status="Cancelled", reference=payment.reference,
            paynowreference="cancel123", amount=str(payment.order.total_amount))
        with mail.record_messages() as outbox:
            for _ in range(2):
                result = self.client.post("/payments/paynow/result", data=dict(exchange.return_value))
                self.assertEqual(result.status_code, 204)
                send_payment_notices(mail)
            self.assertEqual(len(outbox), 1)
            self.assertIn("cancelled", outbox[0].subject)
            self.assertEqual(outbox[0].recipients, ["user@example.org"])
            self.assertIsNone(payment.order.ticket_code)
