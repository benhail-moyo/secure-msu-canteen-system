"""Run with python -m unittest test_payment_demo."""
import unittest
from unittest.mock import patch

from app import create_app
from config import TestingConfig
from models import MenuItem, Order, PaynowPayment, Student, db


class PaymentDemoTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.object(TestingConfig, "PAYMENT_MODE", "simulation"):
            cls.app = create_app("testing")
        with cls.app.app_context():
            user = Student(student_id="demo", email="demo@example.com", password_hash="unused",
                           role="visitor", is_verified=True)
            db.session.add(user)
            db.session.commit()
            cls.user_id = user.id
            cls.item = str(MenuItem.query.filter_by(is_available=True).first().id)

    def reset_cart(self):
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session["_user_id"] = str(self.user_id)
            session["cart"] = {self.item: 1}

    def start(self, method):
        self.assertIn(b"Test mode", self.client.get("/checkout").data)
        with self.client.session_transaction() as session:
            token = session["checkout_csrf"]
        result = self.client.post("/checkout", data={"checkout_csrf": token, "method": method})
        self.assertIn("/payments/demo/", result.location)
        self.assertEqual(self.client.get(result.location).status_code, 200)
        with self.client.session_transaction() as session:
            return result.location, session["payment_demo"]["csrf"]

    def test_payment_methods(self):
        for method in ("ecocash", "innbucks", "card"):
            for outcome in ("failed", "cancelled", "paid"):
                with self.subTest(method=method, outcome=outcome):
                    self.reset_cart()
                    url, csrf = self.start(method)
                    self.app.config["TEST_PAYMENT_DECLINE"] = outcome == "failed"
                    data = {"csrf_token": csrf, "outcome": "cancelled" if outcome == "cancelled" else "confirm"}
                    result = self.client.post(url, data=data, follow_redirects=True)
                    self.assertEqual(result.status_code, 200)
                    self.assertEqual(b"Your meal ticket" in result.data, outcome == "paid")
                    if outcome == "paid":
                        for marker in (b'id="ticket-qr"', b'id="ticket-barcode"', b'TEST ONLY', b'ticket-item'):
                            self.assertIn(marker, result.data)
                        self.assertNotIn(b'id="download-ticket"', result.data)
                    self.client.post(url, data={"csrf_token": csrf, "outcome": "cancelled"})
                    with self.client.session_transaction() as session:
                        self.assertEqual(session["payment_demo"]["state"], outcome)
                        self.assertEqual("cart" in session, outcome != "paid")
        with self.app.app_context():
            self.assertEqual(Order.query.count(), 0)
            self.assertEqual(PaynowPayment.query.count(), 0)

    def test_invalid_and_expired(self):
        self.reset_cart()
        url, csrf = self.start("card")
        self.assertEqual(self.client.post(url, data={"outcome": "confirm"}).status_code, 403)
        with self.client.session_transaction() as session:
            session["payment_demo"] = dict(session["payment_demo"], expires=0)
        response = self.client.post(url, data={"csrf_token": csrf, "outcome": "confirm"}, follow_redirects=True)
        self.assertIn(b"Payment expired", response.data)

    def test_cart_changed(self):
        self.reset_cart()
        url, csrf = self.start("innbucks")
        with self.client.session_transaction() as session:
            session["cart"] = {self.item: 2}
        result = self.client.post(url, data={"csrf_token": csrf, "outcome": "confirm"}, follow_redirects=True)
        self.assertIn(b"Your cart changed", result.data)

    def test_paynow_mode_has_no_demo_route(self):
        with patch.object(TestingConfig, "PAYMENT_MODE", "paynow"):
            self.assertNotIn("demo", create_app("testing").blueprints)
