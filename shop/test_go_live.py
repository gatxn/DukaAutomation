"""The problems that used to stop Duka from going live: lost payments, stuck work, unanswered customers,
unlimited paid codes, shared lockouts, sample products on sale and a catalogue nobody could change."""
import importlib
import json
from datetime import timedelta
from unittest.mock import patch
from cryptography.fernet import Fernet
from django.apps import apps
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone
from .connections import enqueue
from .models import Shop, Product, Conversation, Message, Connection, Job, WebhookEvent, Order
from .providers import ProviderError, sales_reply
from .secrets import seal
from .seed import seed_demo
from .workflow import checkout, expire_reservations, run_job, verify_payment

@override_settings(CREDENTIAL_ENCRYPTION_KEY=Fernet.generate_key().decode(), INLINE_JOB_PROCESSING=False)
class GoLiveTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('merchant')
        self.shop = Shop.objects.create(owner=self.user, name='Test shop', delivery=2000)
        self.product = Product.objects.create(shop=self.shop, name='Linen shirt', price=20000, stock=4)
        self.connection = Connection.objects.create(shop=self.shop, public_url='https://shop.example.com', snippe_token=seal('s'),
            snippe_secret=seal('w'), openai_key=seal('a'), reawap_token=seal('r'), reawap_secret=seal('x'), agent_enabled=True)
        self.conversation = Conversation.objects.create(shop=self.shop, name='Asha', phone='255712345678', is_demo=False, last_inbound_at=timezone.now())
        self.client.force_login(self.user)

    def post(self, url, data=None):
        return self.client.post(url, json.dumps(data or {}), content_type='application/json')

    def order(self, **fields):
        # One unit is reserved: 5 on the shelf, 4 left to sell.
        return Order.objects.create(**{'shop':self.shop, 'conversation':self.conversation, 'name':'Asha', 'item':'Linen shirt', 'total':22000,
            'is_demo':False, 'product':self.product, 'checkout_reference':'sess_1', 'checkout_url':'https://pay.example.com/1',
            'reserved_until':timezone.now()+timedelta(minutes=5), **fields})

    def stock(self):
        self.product.refresh_from_db()
        return self.product.stock

    def pay(self, order):
        meta = {'order_id':str(order.id), 'shop_id':str(self.shop.id), 'payment_key':str(order.payment_key)}
        event = WebhookEvent(shop=self.shop, provider='snippe', event_type='payment.completed', payload={'data':{'reference':'pay_1','status':'completed','amount':{'value':order.total,'currency':'TZS'},'metadata':meta}})
        with patch('shop.workflow.call', return_value={'data':{'reference':'sess_1','status':'completed','amount':order.total,'currency':'TZS','metadata':meta}}):
            verify_payment(event, self.connection)
        order.refresh_from_db()

    def expire(self, order):
        Order.objects.filter(id=order.id).update(reserved_until=timezone.now()-timedelta(minutes=1))
        self.assertEqual(expire_reservations(), 1)
        self.assertEqual(self.stock(), 5)

    # ---- payments ----
    def test_the_reservation_outlasts_the_payment_link(self):
        order = self.order(checkout_reference='', checkout_url='')
        with patch('shop.workflow.call', return_value={'data':{'reference':'sess_1','checkout_url':'https://pay.example.com/1'}}) as provider:
            checkout(order, self.connection)
        order.refresh_from_db()
        self.assertGreater(order.reserved_until, timezone.now()+timedelta(seconds=provider.call_args.args[3]['expires_in']))

    def test_a_late_payment_revives_the_order_and_tells_the_customer(self):
        order = self.order()
        self.expire(order)
        self.pay(order)
        self.assertEqual((order.status, order.payment_method, order.attention, self.stock()), ('Paid', 'snippe', '', 4))
        self.assertTrue(Job.objects.filter(key=f'paid-{order.id}').exists())

    def test_a_late_payment_for_sold_out_stock_is_recorded_and_flagged(self):
        order = self.order()
        self.expire(order)
        Product.objects.update(stock=0)
        self.pay(order)
        self.assertEqual((order.payment_status, self.stock()), ('paid', 0))
        self.assertIn('stock is gone', order.attention)

    def test_cancelling_returns_stock_once_and_a_payment_after_it_asks_for_a_refund(self):
        order = self.order()
        self.assertEqual(self.post(f'/api/orders/{order.id}/cancel/').status_code, 200)
        self.post(f'/api/orders/{order.id}/cancel/')
        self.assertEqual(self.stock(), 5)
        self.assertTrue(Job.objects.filter(kind='close_checkout').exists())
        self.pay(order)
        self.assertEqual((order.status, order.payment_status, self.stock()), ('Cancelled', 'paid', 5))
        self.assertIn('Refund TZS 22,000', order.attention)
        self.assertNotIn('Payment confirmed', Job.objects.get(key=f'paid-{order.id}').payload['text'])
        self.assertEqual(self.post(f'/api/orders/{order.id}/resolve/').status_code, 400)
        self.assertEqual(self.post(f'/api/orders/{order.id}/refunded/').status_code, 200)
        order.refresh_from_db()
        self.assertEqual((order.status, order.attention), ('Refunded', ''))

    def test_cash_can_be_recorded_even_after_expiry_and_a_second_payment_is_flagged(self):
        order = self.order()
        self.expire(order)
        self.assertEqual(self.post(f'/api/orders/{order.id}/paid/', {'method':'snippe'}).status_code, 400)
        self.assertEqual(self.post(f'/api/orders/{order.id}/paid/', {'method':'cash'}).status_code, 200)
        self.assertEqual(self.post(f'/api/orders/{order.id}/paid/', {'method':'cash'}).status_code, 400)
        self.assertEqual(self.stock(), 4)
        self.assertEqual(self.post(f'/api/orders/{order.id}/ready/').status_code, 200)
        self.pay(order)
        self.assertIn('Paid twice', order.attention)
        self.assertEqual(Job.objects.filter(key=f'paid-{order.id}').count(), 1)

    # ---- queue and unanswered customers ----
    def test_manual_reply_and_retry_start_processing_at_once(self):
        with patch('shop.connections.inline.kick') as kick:
            self.post(f'/api/live/{self.conversation.id}/send/', {'text':'Karibu'})
            self.assertEqual(kick.call_count, 1)
            Job.objects.update(status='failed')
            self.post(f'/api/jobs/{Job.objects.get().id}/retry/')
            self.assertEqual(kick.call_count, 2)

    def test_an_assistant_failure_is_retried_then_reported_and_the_customer_is_answered(self):
        message = Message.objects.create(conversation=self.conversation, direction='in', body='Habari')
        job = enqueue(self.shop, 'agent', 'agent-1', {'conversation_id':self.conversation.id, 'message_id':message.id})
        with patch('shop.workflow.sales_reply', side_effect=ProviderError('down', transient=True)):
            for attempt, status in ((1,'pending'), (2,'pending'), (3,'failed')):
                Job.objects.filter(id=job.id).update(attempts=attempt)
                job.refresh_from_db()
                run_job(job)
                job.refresh_from_db()
                self.assertEqual(job.status, status)
        self.conversation.refresh_from_db()
        self.assertIn('could not answer', self.conversation.attention)
        self.assertTrue(Job.objects.filter(key=f'fallback-{job.id}').exists())
        self.post(f'/api/conversations/{self.conversation.id}/handled/')
        self.conversation.refresh_from_db()
        self.assertEqual(self.conversation.attention, '')

    def test_a_meta_send_that_may_have_gone_through_is_not_repeated(self):
        Connection.objects.update(reawap_token='', meta_token=seal('m'), meta_phone_number_id='12345')
        for number, (error, status) in enumerate(((ProviderError('timeout', transient=True), 'failed'), (ProviderError('busy', rejected=True), 'pending'))):
            job = enqueue(self.shop, 'send', f's{number}', {'conversation_id':self.conversation.id, 'text':'Hi'})
            with patch('shop.workflow.call', side_effect=error):
                run_job(job)
            job.refresh_from_db()
            self.assertEqual(job.status, status)

    # ---- codes and lockout ----
    def test_codes_are_limited_per_destination_visitor_and_day(self):
        def signup(name, phone, ip):
            page = self.client.post('/signup/', {'username':name, 'password1':'A-unique-pass-881!', 'password2':'A-unique-pass-881!', 'channel':'sms', 'phone':phone}, HTTP_CF_CONNECTING_IP=ip)
            return page.status_code == 302
        self.client.logout()
        with patch('shop.views.send_otp') as sent, override_settings(CLIENT_IP_HEADER='CF-Connecting-IP', OTP_IP_HOURLY_LIMIT=2, OTP_DAILY_LIMIT=3):
            self.assertTrue(signup('a1', '+255712345671', '41.59.1.1'))
            self.assertFalse(signup('a2', '+255712345671', '41.59.1.2')) # same number again
            self.assertTrue(signup('a3', '+255712345673', '41.59.1.1'))
            self.assertFalse(signup('a4', '+255712345674', '41.59.1.1')) # same visitor
            self.assertTrue(signup('a5', '+255712345675', '41.59.1.5'))
            self.assertFalse(signup('a6', '+255712345676', '41.59.1.6')) # platform total
            self.assertEqual(sent.call_count, 3)

    def test_a_lockout_stops_one_visitor_not_everyone(self):
        self.client.logout()
        User.objects.create_user('neighbour', password='A-unique-pass-881!')
        with override_settings(CLIENT_IP_HEADER='CF-Connecting-IP'):
            def login(name, password, ip):
                return self.client.post('/login/', {'username':name, 'password':password}, HTTP_CF_CONNECTING_IP=ip).status_code
            for _ in range(5):
                last = login('merchant', 'wrong', '41.59.1.1')
            self.assertEqual(last, 429)
            self.assertEqual(login('neighbour', 'A-unique-pass-881!', '41.59.1.1'), 302)

    # ---- products ----
    def test_samples_are_never_offered_until_the_merchant_makes_them_real(self):
        sample = Product.objects.create(shop=self.shop, name='Sample', price=1000, stock=9, is_demo=True)
        answer = {'status':'completed','output':[{'type':'message','content':[{'type':'output_text','text':json.dumps({'reply':'Sawa','intent':'offer_order','product_id':sample.id,'quantity':1,'delivery_address':'Sinza'})}]}]}
        with patch('shop.providers.call', return_value=answer) as ai:
            with self.assertRaises(ProviderError):
                sales_reply(self.connection, [])
            self.assertNotIn('Sample', ai.call_args.args[3]['instructions'])
            edit = {'name':'My shirt', 'price':1000, 'stock':9, 'stock_seen':9, 'description':'', 'sell':True}
            self.assertEqual(self.post(f'/api/products/{sample.id}/', edit).status_code, 200)
            self.assertEqual(sales_reply(self.connection, [])['product_id'], sample.id)

    def test_editing_never_undoes_a_sale_made_meanwhile(self):
        edit = {'name':'Linen shirt', 'price':25000, 'stock':10, 'stock_seen':5, 'description':'New'}
        self.assertEqual(self.post(f'/api/products/{self.product.id}/', edit).status_code, 409)
        self.assertEqual(self.post(f'/api/products/{self.product.id}/', {**edit, 'stock':5}).status_code, 200)
        self.assertEqual((self.stock(), self.product.price), (4, 25000))
        self.assertEqual(self.post(f'/api/products/{self.product.id}/', {**edit, 'stock_seen':4}).status_code, 200)
        self.assertEqual(self.stock(), 10)

    def test_a_product_with_open_orders_cannot_be_deleted(self):
        order = self.order()
        self.assertEqual(self.post(f'/api/products/{self.product.id}/delete/').status_code, 409)
        order.cancel()
        self.assertEqual(self.post(f'/api/products/{self.product.id}/delete/').status_code, 200)
        self.assertFalse(Product.objects.exists())

    # ---- what the workspace shows ----
    def test_state_carries_what_a_merchant_needs_and_costs_nothing_when_unchanged(self):
        order = self.order(quantity=2, unit_price=10000, delivery_fee=2000, delivery_address='Sinza')
        for number in range(102):
            Message.objects.create(conversation=self.conversation, direction='in', body=str(number))
        response = self.client.get('/api/state/')
        shown, contact = response.json()['orders'][0], response.json()['contacts'][0]
        self.assertEqual((shown['id'], shown['quantity'], shown['phone'], shown['delivery_address'], shown['conversation_id']), (order.id, 2, '255712345678', 'Sinza', self.conversation.id))
        self.assertEqual((len(contact['messages']), contact['messages'][0][1], contact['messages'][-1][1]), (100, '2', '101'))
        self.assertTrue(contact['last_at'])
        again = self.client.get('/api/state/', HTTP_IF_NONE_MATCH=response['ETag'])
        self.assertEqual((again.status_code, again.content), (304, b''))
        self.post(f'/api/orders/{order.id}/cancel/')
        self.assertEqual(self.client.get('/api/state/', HTTP_IF_NONE_MATCH=response['ETag']).status_code, 200)

    def test_a_new_shop_sees_that_the_shared_worker_is_running(self):
        Connection.objects.update(worker_heartbeat=timezone.now())
        newcomer = User.objects.create_user('newcomer')
        Shop.objects.create(owner=newcomer)
        self.client.force_login(newcomer)
        self.assertTrue(self.client.get('/api/connections/').json()['worker_active'])

    def test_existing_shops_are_brought_up_to_date(self):
        seed_demo(self.shop)
        Product.objects.update(is_demo=False)
        own = Product.objects.create(shop=self.shop, name='Leather sandals', price=55000, stock=1) # same name and price as a sample
        delivered = self.order(payment_status='paid', fulfillment_status='delivered', status='Ready for delivery')
        refund = self.order(payment_status='paid', fulfillment_status='cancelled', status='Cancelled')
        expired = self.order(payment_status='expired', status='Expired')
        importlib.import_module('shop.migrations.0013_backfill_live_blockers').backfill(apps, None)
        for item in (own, delivered, refund, expired):
            item.refresh_from_db()
        self.assertEqual((Product.objects.filter(is_demo=True).count(), own.is_demo), (3, False))
        self.assertEqual((delivered.status, expired.stock_released, self.stock()), ('Delivered', True, 5))
        self.assertIn('Refund TZS 22,000', refund.attention)
