import hashlib
import hmac
import json
import time
from datetime import timedelta
from unittest.mock import patch
from cryptography.fernet import Fernet
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone
from .connections import enqueue
from .models import Shop, Product, Conversation, Message, Connection, Job, WebhookEvent
from .providers import ProviderError, whatsapp_otp
from .secrets import seal
from .workflow import receive_reawap, run_job

SECRET = 'whsec-reawap-test'


@override_settings(REAWAP_API_KEY='rw_live_platform', WHATSAPP_CLOUD_TOKEN='cloud-token', GHALA_API_KEY='team-key', OTP_TTL_SECONDS=300)
class ReawapOtpTests(TestCase):
    def test_otp_goes_out_as_plain_text_and_takes_priority_over_cloud_and_ghala(self):
        with patch('shop.providers._request', return_value={'id': 'msg_1', 'status': 'queued'}) as mock_request:
            whatsapp_otp('+255712345678', '123456')
        self.assertEqual(mock_request.call_count, 1)
        provider, url, headers, payload = mock_request.call_args.args
        self.assertEqual(url, 'https://reawap.com/api/v1/messages')
        self.assertEqual(headers['Authorization'], 'Bearer rw_live_platform')
        self.assertEqual(payload['to'], '+255712345678')
        self.assertIn('123456', payload['text'])
        self.assertIn('5 minutes', payload['text'])

    def test_unconfirmed_send_is_a_clean_error(self):
        with patch('shop.providers._request', return_value={}):
            with self.assertRaises(ProviderError):
                whatsapp_otp('+255712345678', '123456')

    @override_settings(REAWAP_API_KEY='')
    def test_without_the_key_the_next_route_is_used(self):
        with patch('shop.providers._request', return_value={'messages': [{'id': 'wamid.1'}]}) as mock_request, \
                override_settings(WHATSAPP_PHONE_NUMBER_ID='1', WHATSAPP_OTP_TEMPLATE_NAME='t'):
            whatsapp_otp('+255712345678', '123456')
        self.assertIn('graph.facebook.com', mock_request.call_args.args[1])


@override_settings(CREDENTIAL_ENCRYPTION_KEY=Fernet.generate_key().decode(), INLINE_JOB_PROCESSING=False)
class ReawapShopTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('merchant')
        self.shop = Shop.objects.create(owner=self.user, name='Test shop', delivery=2000)
        self.product = Product.objects.create(shop=self.shop, name='Linen shirt', description='White', price=20000, stock=5)
        self.connection = Connection.objects.create(shop=self.shop, public_url='https://shop.example.com', reawap_token=seal('rw_live_shop'),
            reawap_secret=seal(SECRET), openai_key=seal('ai-example'), agent_enabled=True)
        self.client.force_login(self.user)

    def post(self, url, data):
        return self.client.post(url, json.dumps(data), content_type='application/json')

    def envelope(self, text='Habari', event_id='evt_1', **data):
        body = {'id': 'msg_in_1', 'direction': 'inbound', 'from': '255712345678', 'chatId': 'c1', 'numberId': 'n1', 'type': 'text',
            'text': text, 'status': 'received', 'contact': {'id': 'k1', 'phone': '255712345678', 'name': 'Asha'},
            'createdAt': timezone.now().isoformat().replace('+00:00', 'Z')}
        body.update(data)
        return {'id': event_id, 'type': 'message.received', 'createdAt': body['createdAt'], 'numberId': 'n1', 'data': body}

    def signed_post(self, payload, timestamp=None, secret=SECRET):
        raw = json.dumps(payload).encode()
        stamp = str(timestamp or int(time.time()))
        sig = hmac.new(secret.encode(), stamp.encode() + b'.' + raw, hashlib.sha256).hexdigest()
        return self.client.post(f'/webhooks/reawap/{self.connection.webhook_id}/', raw, content_type='application/json',
            HTTP_REAWAP_SIGNATURE=f't={stamp},v1={sig}')

    # ---- webhook ----
    def test_signed_message_is_stored_queued_and_deduplicated(self):
        payload = self.envelope()
        for _ in range(2):
            self.assertEqual(self.signed_post(payload).status_code, 200)
        self.assertEqual(WebhookEvent.objects.filter(provider='reawap').count(), 1)
        self.assertEqual(Job.objects.filter(kind='webhook').count(), 1)

    def test_bad_signature_stale_timestamp_and_garbled_header_are_rejected(self):
        payload = self.envelope()
        self.assertEqual(self.signed_post(payload, secret='wrong').status_code, 401)
        self.assertEqual(self.signed_post(payload, timestamp=int(time.time()) - 600).status_code, 401)
        bad = self.client.post(f'/webhooks/reawap/{self.connection.webhook_id}/', json.dumps(payload), content_type='application/json',
            HTTP_REAWAP_SIGNATURE='nonsense')
        self.assertEqual(bad.status_code, 401)
        self.assertEqual(WebhookEvent.objects.count(), 0)

    def test_status_and_call_events_are_acknowledged_but_not_stored(self):
        self.assertEqual(self.signed_post({'id': 'evt_9', 'type': 'message.delivered', 'data': {}}).status_code, 200)
        self.assertEqual(WebhookEvent.objects.count(), 0)

    def test_webhook_without_a_saved_secret_is_unavailable(self):
        Connection.objects.filter(pk=self.connection.pk).update(reawap_secret='')
        self.assertEqual(self.signed_post(self.envelope()).status_code, 503)

    # ---- inbound processing ----
    def run_receive(self, payload):
        event = WebhookEvent.objects.create(shop=self.shop, provider='reawap', delivery_id=payload['id'], event_type=payload['type'], payload=payload)
        receive_reawap(event, self.connection)

    def test_inbound_text_creates_a_conversation_and_queues_the_assistant(self):
        self.run_receive(self.envelope('Mna shati?'))
        conversation = Conversation.objects.get(shop=self.shop, phone='255712345678')
        self.assertEqual(conversation.name, 'Asha')
        self.assertEqual(Message.objects.get(conversation=conversation).body, 'Mna shati?')
        self.assertEqual(Job.objects.filter(kind='agent').count(), 1)

    def test_groups_media_and_outbound_events_are_ignored(self):
        self.run_receive(self.envelope(chatId='120363@g.us', event_id='e1'))
        self.run_receive(self.envelope(type='image', event_id='e2'))
        self.run_receive(self.envelope(direction='outbound', event_id='e3'))
        self.assertEqual(Conversation.objects.count(), 0)

    def test_a_non_phone_sender_is_a_visible_job_error(self):
        with self.assertRaises(ProviderError):
            self.run_receive(self.envelope(**{'from': 'not-a-number'}))

    # ---- sending ----
    def test_reply_is_sent_through_reawap_with_an_idempotency_key_even_after_24_hours(self):
        conversation = Conversation.objects.create(shop=self.shop, name='Asha', phone='255712345678', is_demo=False,
            last_inbound_at=timezone.now() - timedelta(days=3), preview='old')
        job = enqueue(self.shop, 'send', 'manual-abc', {'conversation_id': conversation.id, 'text': 'Karibu!', 'manual': True})
        with patch('shop.providers._request', return_value={'id': 'msg_out', 'status': 'queued'}) as mock_request:
            self.assertIsNone(run_job(job))
        _provider, url, headers, payload = mock_request.call_args.args
        self.assertEqual(url, 'https://reawap.com/api/v1/messages')
        self.assertEqual(headers['Authorization'], 'Bearer rw_live_shop')
        self.assertEqual(headers['Idempotency-Key'], 'manual-abc')
        self.assertEqual(payload, {'to': '+255712345678', 'text': 'Karibu!'})
        self.assertEqual(Message.objects.get(conversation=conversation).delivery_status, 'accepted')

    def test_a_rejected_send_marks_the_job_failed_with_a_readable_error(self):
        conversation = Conversation.objects.create(shop=self.shop, name='Asha', phone='255712345678', is_demo=False, last_inbound_at=timezone.now())
        job = enqueue(self.shop, 'send', 'manual-def', {'conversation_id': conversation.id, 'text': 'Hi', 'manual': True})
        with patch('shop.providers._request', side_effect=ProviderError('Reawap: The provider rejected the request.')):
            self.assertIn('rejected', run_job(job))
        job.refresh_from_db()
        self.assertEqual(job.status, 'failed')

    # ---- settings ----
    def test_saving_a_key_is_verified_against_reawap_and_enables_the_assistant(self):
        with patch('shop.providers._request', return_value={'id': 'n1', 'status': 'connected', 'phone': '255615445570'}) as mock_request:
            response = self.post('/api/connections/', {'reawap_token': 'rw_live_new', 'agent_enabled': True})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(mock_request.call_args.args[1], 'https://reawap.com/api/v1/number')
        body = response.json()
        self.assertTrue(body['configured']['reawap_token'])
        self.assertNotIn('rw_live_new', response.content.decode())
        self.assertEqual(body['webhooks']['reawap'], f'https://shop.example.com/webhooks/reawap/{self.connection.webhook_id}/')

    def test_a_key_reawap_rejects_is_not_saved(self):
        before = Connection.objects.get(pk=self.connection.pk).reawap_token
        with patch('shop.providers._request', side_effect=ProviderError('Reawap: Credential rejected.')):
            response = self.post('/api/connections/', {'reawap_token': 'rw_live_bad'})
        self.assertEqual(response.status_code, 400)
        self.assertIn('Reawap', response.json()['error'])
        self.assertEqual(Connection.objects.get(pk=self.connection.pk).reawap_token, before)

    def test_check_connection_reports_the_number_state(self):
        with patch('shop.providers._request', return_value={'id': 'n1', 'status': 'qr', 'phone': None}):
            result = self.post('/api/connections/reawap/check/', {}).json()
        self.assertEqual((result['status'], result['connected']), ('qr', False))
        with patch('shop.providers._request', return_value={'id': 'n1', 'status': 'connected', 'phone': '255615445570'}):
            result = self.post('/api/connections/reawap/check/', {}).json()
        self.assertEqual((result['connected'], result['phone']), (True, '255615445570'))
