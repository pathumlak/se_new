import json

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import (
    Category,
    Customer,
    Product,
    SupplierOrder,
    SupplierOrderItem,
    SupplierBill,
    User,
)
from .notifications import build_notifications


@override_settings(ALLOWED_HOSTS=["testserver"], LOW_STOCK_THRESHOLD=5000)
class SupplierOrderTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            "purchasing-admin", password="test-password", role="super_admin"
        )
        self.client.force_login(self.user)
        self.supplier = Customer.objects.create(
            name="Order Supplier",
            is_supplier=True,
            balance="1250.00",
            phone="0771234567",
            address="Kandy Road",
        )
        self.order_supplier = self.supplier
        category = Category.objects.create(name="Purchase Order Test")
        self.product = Product.objects.create(
            name="Elbow", size="32mm", qty="5000", category=category
        )

    def test_low_stock_notification_at_threshold_links_to_new_order(self):
        Product.objects.create(
            name="Above threshold",
            qty="5000.001",
            category=self.product.category,
        )
        notifications, _ = build_notifications(
            self.client.session,
            low_threshold=5000,
            warning_days=3,
            order_followup_days=30,
        )
        low_stock = [item for item in notifications if item["kind"] == "low_stock"]
        self.assertEqual(len(low_stock), 1)
        self.assertEqual(
            low_stock[0]["url"],
            f"{reverse('core:supplier_order_create')}?product_id={self.product.pk}",
        )

    def test_create_and_receive_order_do_not_change_stock_or_supplier_balance(self):
        response = self.client.post(
            reverse("core:supplier_order_create"),
            {
                "supplier": self.order_supplier.pk,
                "order_date": timezone.localdate().isoformat(),
                "discount_percent": "10",
                "notes": "",
                "items_json": json.dumps(
                    [
                        {
                            "product_id": self.product.pk,
                            "qty": "2",
                            "unit": "Box",
                            "unit_price": "25",
                        }
                    ]
                ),
            },
        )
        self.assertEqual(response.status_code, 302)
        order = SupplierOrder.objects.get()
        self.assertEqual(order.supplier_id, self.supplier.pk)
        self.assertEqual(order.subtotal_amount, 50)
        self.assertEqual(order.discount_amount, 5)
        self.assertEqual(order.total_amount, 45)
        self.assertEqual(order.status, SupplierOrder.Status.PENDING)
        self.assertEqual(order.items.count(), 1)
        item = order.items.get()
        self.assertEqual(item.unit, "Box")
        self.assertEqual(item.line_total, 50)

        response = self.client.post(
            reverse(
                "core:supplier_order_set_status",
                args=[order.pk, SupplierOrder.Status.RECEIVED],
            )
        )
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        self.product.refresh_from_db()
        self.supplier.refresh_from_db()
        self.assertEqual(order.status, SupplierOrder.Status.RECEIVED)
        self.assertEqual(order.received_at, timezone.localdate())
        self.assertEqual(self.product.qty, 5000)
        self.assertEqual(self.supplier.balance, 1250)
        self.assertEqual(SupplierBill.objects.count(), 0)
        self.assertEqual(self.supplier.direct_payments.count(), 0)

    def test_discount_above_100_percent_is_rejected(self):
        response = self.client.post(
            reverse("core:supplier_order_create"),
            {
                "supplier": self.supplier.pk,
                "order_date": timezone.localdate().isoformat(),
                "discount_percent": "100.01",
                "notes": "",
                "items_json": json.dumps(
                    [
                        {
                            "product_id": self.product.pk,
                            "qty": "1",
                            "unit": "Nos",
                            "unit_price": "10",
                        }
                    ]
                ),
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(SupplierOrder.objects.count(), 0)
        self.assertContains(response, "Discount must be between 0 and 100%")

    def test_supplier_order_pages_render(self):
        response = self.client.get(reverse("core:supplier_order_list"))
        self.assertEqual(response.status_code, 200)

        response = self.client.get(reverse("core:supplier_order_create"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Current stock")
        self.assertContains(response, "Order Supplier")

        order = SupplierOrder.objects.create(
            supplier=self.order_supplier,
            order_date=timezone.localdate(),
            created_by=self.user,
        )
        response = self.client.get(reverse("core:supplier_order_list"))
        self.assertContains(response, "Actions")
        self.assertContains(response, "View")
        self.assertContains(response, "Edit")
        self.assertContains(response, "Delete")

        response = self.client.get(
            reverse("core:supplier_order_detail", args=[order.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Mark as Received")
        self.assertContains(response, "Order Supplier")
        self.assertContains(response, "Edit")
        self.assertContains(response, "Delete")

    def test_edit_order_recalculates_discount_and_preserves_received_status(self):
        order = SupplierOrder.objects.create(
            supplier=self.supplier,
            order_date=timezone.localdate(),
            created_by=self.user,
            status=SupplierOrder.Status.RECEIVED,
            received_at=timezone.localdate(),
        )
        SupplierOrderItem.objects.create(
            order=order,
            product=self.product,
            qty=1,
            unit="Nos",
            unit_price=10,
            line_total=10,
        )
        order.subtotal_amount = 10
        order.total_amount = 10
        order.save()

        response = self.client.post(
            reverse("core:supplier_order_edit", args=[order.pk]),
            {
                "supplier": self.supplier.pk,
                "order_date": timezone.localdate().isoformat(),
                "discount_percent": "5",
                "notes": "Updated request",
                "items_json": json.dumps(
                    [
                        {
                            "product_id": self.product.pk,
                            "qty": "4",
                            "unit": "Crate",
                            "unit_price": "20",
                        }
                    ]
                ),
            },
        )
        self.assertEqual(response.status_code, 302)
        order.refresh_from_db()
        item = order.items.get()
        self.assertEqual(order.supplier_id, self.supplier.pk)
        self.assertEqual(order.status, SupplierOrder.Status.RECEIVED)
        self.assertEqual(order.received_at, timezone.localdate())
        self.assertEqual(order.subtotal_amount, 80)
        self.assertEqual(order.discount_percent, 5)
        self.assertEqual(order.discount_amount, 4)
        self.assertEqual(order.total_amount, 76)
        self.assertEqual(item.unit, "Crate")
        self.assertEqual(item.qty, 4)
        self.product.refresh_from_db()
        self.supplier.refresh_from_db()
        self.assertEqual(self.product.qty, 5000)
        self.assertEqual(self.supplier.balance, 1250)

    def test_delete_order_does_not_change_stock_or_supplier_balance(self):
        order = SupplierOrder.objects.create(
            supplier=self.supplier,
            order_date=timezone.localdate(),
            created_by=self.user,
        )
        SupplierOrderItem.objects.create(
            order=order,
            product=self.product,
            qty=8,
            unit="Nos",
            unit_price=20,
            line_total=160,
        )
        response = self.client.post(
            reverse("core:supplier_order_delete", args=[order.pk])
        )
        self.assertRedirects(response, reverse("core:supplier_order_list"))
        self.assertFalse(SupplierOrder.objects.filter(pk=order.pk).exists())
        self.product.refresh_from_db()
        self.supplier.refresh_from_db()
        self.assertEqual(self.product.qty, 5000)
        self.assertEqual(self.supplier.balance, 1250)
        self.assertEqual(SupplierBill.objects.count(), 0)

    def test_order_pdf_route_returns_generated_document(self):
        order = SupplierOrder.objects.create(
            supplier=self.order_supplier,
            order_date=timezone.localdate(),
            created_by=self.user,
        )
        SupplierOrderItem.objects.create(
            order=order,
            product=self.product,
            qty=1,
            unit="Box",
            unit_price=25,
            line_total=25,
        )
        order.subtotal_amount = 25
        order.discount_percent = 10
        order.discount_amount = 2.50
        order.total_amount = 22.50
        order.save()
        response = self.client.get(
            reverse("core:supplier_order_pdf", args=[order.pk])
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            response["Content-Type"],
            {"application/pdf", "text/html; charset=utf-8"},
        )
        if response["Content-Type"].startswith("text/html"):
            self.assertContains(response, "PURCHASE ORDER")
            self.assertContains(response, "Order Supplier")
            self.assertContains(response, "Box")
            self.assertContains(response, "This is a Computer Generated Document")
