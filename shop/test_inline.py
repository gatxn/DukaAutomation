from datetime import timedelta
from unittest.mock import patch
from django.contrib.auth.models import User
from django.db import OperationalError
from django.test import TestCase
from django.utils import timezone
from . import inline, keepalive
from .connections import enqueue
from .models import Connection, Job, Order, Shop

class QuietDatabaseTests(TestCase):
    """The database may sleep (and stop costing hours) whenever nothing is due."""
    def setUp(self):
        self.shop = Shop.objects.create(owner=User.objects.create_user('quiet-owner'))
        inline._wake.clear()

    def order(self, minutes, **fields):
        return Order.objects.create(shop=self.shop, item='Kanga', unit_price=1000, total=1000, is_demo=False, payment_status='pending', status='Pending payment', reserved_until=timezone.now()+timedelta(minutes=minutes), **fields)

    def job(self, key, **fields):
        return Job.objects.create(**{'shop': self.shop, 'kind': 'send', 'key': key, 'available_at': timezone.now(), **fields})

    def test_with_nothing_due_it_sleeps_for_hours(self):
        self.job('done', status='done')
        self.assertEqual(inline.next_wait(), inline.IDLE_SECONDS)

    def test_it_wakes_for_whichever_is_due_first(self):
        self.order(60)
        self.assertAlmostEqual(inline.next_wait(), 3600, delta=5)
        stuck = self.job('stuck', status='running', locked_at=timezone.now()-timedelta(minutes=1))
        self.assertAlmostEqual(inline.next_wait(), 240, delta=5)
        stuck.delete()
        self.job('retry', available_at=timezone.now()+timedelta(seconds=90))
        self.assertAlmostEqual(inline.next_wait(), 90, delta=5)
        self.job('overdue', available_at=timezone.now()-timedelta(hours=1))
        self.assertEqual(inline.next_wait(), inline.MIN_SECONDS)

    def test_new_work_wakes_it_only_after_it_is_saved(self):
        with self.captureOnCommitCallbacks() as callbacks:
            enqueue(self.shop, 'send', 'new', {})
        self.assertFalse(inline._wake.is_set())
        callbacks[0]()
        self.assertTrue(inline._wake.is_set())

    def test_a_step_does_the_work_and_survives_a_sleeping_database(self):
        order = self.order(-1)
        with patch('shop.inline.close_old_connections'), patch('shop.inline.db_connections.close_all'):
            self.assertEqual(inline._step(), inline.IDLE_SECONDS)
            with patch('shop.inline.drain_jobs', side_effect=OperationalError('closed')), self.assertLogs('shop.inline', 'ERROR'):
                self.assertEqual(inline._step(), inline.RETRY_SECONDS)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, 'expired')

    def test_the_background_work_counts_as_a_running_worker(self):
        Connection.objects.create(shop=self.shop)
        self.client.force_login(self.shop.owner)
        self.assertEqual(self.client.get('/healthz/').json()['checks']['worker'], 'no_active_worker')
        with patch('shop.inline._started', True):
            self.assertEqual(self.client.get('/healthz/').json()['checks']['worker'], 'ok')
            self.assertTrue(self.client.get('/api/connections/').json()['worker_active'])

    def test_keeping_the_site_awake_leaves_the_database_alone(self):
        with self.assertNumQueries(0):
            self.assertEqual(self.client.head('/healthz/').status_code, 200)
        with self.assertNumQueries(0):
            self.assertEqual(self.client.get('/').status_code, 200)
        with patch('shop.keepalive.urllib.request.urlopen') as urlopen:
            keepalive._ping('https://a.onrender.com/healthz/')
        self.assertEqual(urlopen.call_args.args[0].get_method(), 'HEAD')
